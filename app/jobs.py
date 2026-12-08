"""Очередь фоновых задач (specs/task-queue.md): переживает рестарт, выполняется отдельным воркером (`python -m app.worker`).

Пока один тип — `geo_apply` (запись «регион на карте» через под-браузер). Браузер остаётся в поде (отдельная память),
раннер лишь оркестрирует: берёт свежую сессию из БД, пушит поду, зовёт его, пишет applied-гео. Статус — в БД (`jobs`),
поэтому задача переживает перезапуск: зависшую `running` с истёкшей арендой раннер забирает снова (идемпотентно — повторная
запись той же точки безопасна).

Несколько воркеров безопасны: захват — `FOR UPDATE SKIP LOCKED` (две транзакции не возьмут одну строку), а итог пишется
только если задача всё ещё наша (номер попытки совпадает) — воркер, у которого истекла аренда и задачу забрал другой, свой
результат не запишет и уведомление не пошлёт. При остановке (SIGTERM, деплой) текущая задача сразу возвращается в очередь,
не дожидаясь конца аренды. Без отдельного воркера (локально, docker compose) раннер запускается в веб-процессе
(`JOBS_IN_WEB`, по умолчанию включено).
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, or_, select

from app import direct, direct_session, remote, telegram, vk
from app.config import settings
from app.crypto import decrypt
from app.db import AdAccount, Draft, Job, get_session

log = logging.getLogger("shoutout.jobs")
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
POLL = 2.0
VK_EVERY = 60  # проверка доступов к кабинетам VK; без ожидающих и подключённых кабинетов в VK не ходит


def _now() -> datetime:
    return datetime.now(timezone.utc)


def enqueue(type_: str, params: dict) -> int:
    with get_session() as s:
        job = Job(type=type_, params=params, status="queued")
        s.add(job)
        s.commit()
        return job.id


def status(job_id: int) -> dict | None:
    with get_session() as s:
        job = s.get(Job, job_id)
        if not job:
            return None
        return {"id": job.id, "status": job.status, "result": job.result, "error": job.error}


def _claim() -> dict | None:
    """Взять одну задачу: queued или running с истёкшей арендой (воркер умер). Пометить running + аренда."""
    now = _now()
    with get_session() as s:
        job = s.scalars(
            select(Job).where(or_(Job.status == "queued",
                                  and_(Job.status == "running", Job.lease_until < now)))
            .order_by(Job.created_at).limit(1)
            .with_for_update(skip_locked=True)  # параллельный воркер эту строку пропустит, а не возьмёт второй раз
        ).first()
        if not job:
            return None
        job.status = "running"
        job.lease_until = now + LEASE
        job.attempts += 1
        s.commit()
        return {"id": job.id, "type": job.type, "params": job.params, "attempts": job.attempts}


def _mine(s, job_id: int, attempt: int) -> Job | None:
    """Задача, если она всё ещё за этой попыткой: иначе аренда истекла и её забрал другой воркер."""
    job = s.get(Job, job_id, with_for_update=True)
    return job if job and job.status == "running" and job.attempts == attempt else None


def _finish(job_id: int, attempt: int, status_: str, result: dict | None = None, error: str | None = None) -> bool:
    """Записать итог. False — задача уже не наша (итог запишет тот, кто её забрал)."""
    with get_session() as s:
        job = _mine(s, job_id, attempt)
        if not job:
            return False
        job.status = status_
        job.result = result
        job.error = error
        job.lease_until = None
        s.commit()
        return True


def _requeue(job_id: int, attempt: int, refund: bool = False) -> None:
    """Вернуть в очередь. `refund` — попытка не по вине задачи (воркер останавливают), её не считаем."""
    with get_session() as s:
        job = _mine(s, job_id, attempt)
        if job:
            job.status = "queued"
            job.lease_until = None
            if refund:
                job.attempts -= 1
            s.commit()


def _progress(job_id: int, text: str) -> None:
    """Промежуточный статус для интерфейса (одно окно статуса на фичу) и продление аренды: воркер жив, задача идёт."""
    with get_session() as s:
        job = s.get(Job, job_id)
        if job and job.status == "running":
            job.result = {"progress": text}
            job.lease_until = _now() + LEASE
            s.commit()


async def _geo_browser(session_enc: str, p: dict) -> None:
    """Браузерный фолбэк: запись через под (надёжно, но ~минуты). Через сервис пода, не ингресс — таймаут не мешает."""
    if not remote.enabled():
        raise RuntimeError("удалённый браузер выключен")
    async with httpx.AsyncClient(timeout=280) as c:
        r = await c.post(f"{settings.poc_url}/poc/geo/apply", params={"key": settings.remote_browser_key},
                         json={"enc": session_enc, "campaign_id": p["campaign_id"], "group_ids": p["group_ids"],
                               "segments": p["segments"]})
        r.raise_for_status()
        data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"записалось не во все группы: {data.get('results')}")


async def _geo_apply(p: dict, job_id: int) -> dict:
    """Задать или убрать «регион на карте» во всех группах. Быстрый путь — httpx (один запрос), фолбэк — браузер.

    Пустой `segments` = убрать точку и вернуть обычные регионы показа из плана. Свежую сессию берём из БД на момент запуска
    (и на каждом ретрае). Идемпотентно: повтор той же точки безопасен.
    """
    clearing = not p.get("segments")
    with get_session() as s:
        acc = s.get(AdAccount, p["account_id"])
        if not acc:
            raise RuntimeError("кабинет не найден")
        session_enc, token = acc.browser_session_enc, decrypt(acc.access_token_enc)
        d = s.get(Draft, p["draft_id"])
        restore = [int(r) for r in ((d.spec or {}).get("regions") or [])] if (clearing and d) else None
    if not session_enc:
        raise RuntimeError("нет сессии")
    if clearing and not restore:
        raise RuntimeError("не нашёл регионы показа в плане, чтобы вернуть их вместо точки")
    method = "httpx"
    _progress(job_id, "Убираю регион на карте…" if clearing else "Сохраняю регион во все группы…")
    try:
        await direct_session.write_geo(session_enc, p["campaign_id"], p["group_ids"], p["segments"], restore)
    except direct_session.FastPathUnavailable as e:
        if clearing:
            raise RuntimeError(f"не удалось убрать регион на карте: {e}")  # для «убрать» браузерного фолбэка нет
        log.info("geo httpx неприменим (%s) — фолбэк на браузер", e)
        method = "browser"
    except Exception as e:
        if clearing:
            raise
        log.warning("geo httpx не удался (%s) — фолбэк на браузер", e)
        method = "browser"
    if method == "browser":
        # Мониторинг: рост частоты этой строки = httpx-шаблон сломался, нужно обновить запрос (см. specs/task-queue.md)
        log.warning("geo_fallback_to_browser job=%s campaign=%s", job_id, p["campaign_id"])
        _progress(job_id, "Быстрый способ не прошёл, записываю через браузер — это дольше…")
        await _geo_browser(session_enc, p)
    _progress(job_id, "Проверяю результат…")
    groups = await direct.items(token, "adgroups", "AdGroups",
                                {"SelectionCriteria": {"CampaignIds": [int(p["campaign_id"])]}, "FieldNames": ["RegionIds"]})
    region_ids = sorted({x for g in groups for x in (g.get("RegionIds") or [])})
    with get_session() as s:
        d = s.get(Draft, p["draft_id"])
        if d:
            d.geo = None if clearing else {"segments": p["segments"], "region_ids": region_ids,
                                           "method": method, "at": _now().isoformat()}
            s.commit()
    return {"groups": len(p["group_ids"]), "region_ids": region_ids, "method": method, "cleared": clearing}


def _geo_text(p: dict, result: dict | None, error: str | None) -> str:
    what = "Убрать регион на карте" if not p.get("segments") else "Сохранить регион на карте"
    if error:
        return f"Кампания № {p['campaign_id']}. {what} не удалось: {error}"
    done = "Регион на карте убран" if result.get("cleared") else "Регион на карте сохранён"
    return f"Кампания № {p['campaign_id']}. {done} во всех группах ({result['groups']})."


HANDLERS = {"geo_apply": _geo_apply}
TEXTS = {"geo_apply": _geo_text}  # сообщение в Telegram по итогу (specs/task-queue.md, Т-4)


async def _notify(job: dict, result: dict | None = None, error: str | None = None) -> None:
    """Сообщить владельцу итог задачи, если Telegram подключён. Сбой отправки задачу не портит."""
    user_id, text = job["params"].get("user_id"), TEXTS.get(job["type"])
    if not user_id or not text:
        return
    try:
        await telegram.send(user_id, text(job["params"], result, error))
    except Exception:
        log.exception("уведомление о задаче #%s не отправлено", job["id"])


async def _run(job: dict) -> None:
    try:
        result = await HANDLERS[job["type"]](job["params"], job["id"])
    except asyncio.CancelledError:
        log.info("воркер останавливается — задача %s #%s возвращена в очередь", job["type"], job["id"])
        _requeue(job["id"], job["attempts"], refund=True)
        raise
    except Exception as e:
        if job["attempts"] < MAX_ATTEMPTS:
            log.warning("задача %s #%s не удалась (попытка %d), вернём в очередь: %s",
                        job["type"], job["id"], job["attempts"], e)
            _requeue(job["id"], job["attempts"])
        elif _finish(job["id"], job["attempts"], "failed", error=str(e)):
            log.error("задача %s #%s провалена окончательно: %s", job["type"], job["id"], e)
            await _notify(job, error=str(e))
        return
    if _finish(job["id"], job["attempts"], "done", result=result):
        log.info("задача %s #%s готова", job["type"], job["id"])
        await _notify(job, result=result)
    else:
        log.warning("задача %s #%s выполнена, но её уже забрал другой воркер — итог не пишу", job["type"], job["id"])


async def _vk_tick() -> None:
    """Раз в минуту: принят ли доступ к кабинетам VK, которые ждут, и не отозван ли у подключённых (specs/vk-ads.md, ВК-03)."""
    try:
        await vk.tick()
    except Exception as e:
        log.warning("проверка доступов VK не удалась: %s", e)


async def loop() -> None:
    log.info("раннер задач запущен")
    vk_at = 0.0
    while True:
        try:
            if time.monotonic() - vk_at >= VK_EVERY:
                vk_at = time.monotonic()
                await _vk_tick()
            job = _claim()
            if job:
                await _run(job)
            else:
                await asyncio.sleep(POLL)
        except Exception:
            log.exception("сбой цикла раннера")
            await asyncio.sleep(5)


def start() -> None:
    asyncio.create_task(loop())
