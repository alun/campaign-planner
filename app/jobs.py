"""Очередь фоновых задач (specs/task-queue.md): переживает рестарт, выполняется раннером в процессе приложения.

Пока один тип — `geo_apply` (запись «регион на карте» через под-браузер). Браузер остаётся в поде (отдельная память),
раннер лишь оркестрирует: берёт свежую сессию из БД, пушит поду, зовёт его, пишет applied-гео. Статус — в БД (`jobs`),
поэтому задача переживает перезапуск: зависшую `running` с истёкшей арендой раннер забирает снова (идемпотентно — повторная
запись той же точки безопасна). Один раннер (web replicas=1); для нескольких воркеров — `FOR UPDATE SKIP LOCKED`.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, or_, select

from app import direct, direct_session, remote
from app.config import settings
from app.crypto import decrypt
from app.db import AdAccount, Draft, Job, get_session

log = logging.getLogger("shoutout.jobs")
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
POLL = 2.0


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
        ).first()
        if not job:
            return None
        job.status = "running"
        job.lease_until = now + LEASE
        job.attempts += 1
        s.commit()
        return {"id": job.id, "type": job.type, "params": job.params, "attempts": job.attempts}


def _finish(job_id: int, status_: str, result: dict | None = None, error: str | None = None) -> None:
    with get_session() as s:
        job = s.get(Job, job_id)
        if not job:
            return
        job.status = status_
        job.result = result
        job.error = error
        job.lease_until = None
        s.commit()


def _requeue(job_id: int) -> None:
    with get_session() as s:
        job = s.get(Job, job_id)
        if job:
            job.status = "queued"
            job.lease_until = None
            s.commit()


def _progress(job_id: int, text: str) -> None:
    """Промежуточный статус для интерфейса (одно окно статуса на фичу). Итог перезапишет result в _finish."""
    with get_session() as s:
        job = s.get(Job, job_id)
        if job and job.status == "running":
            job.result = {"progress": text}
            s.commit()


async def _geo_browser(session_enc: str, p: dict) -> None:
    """Браузерный фолбэк: запись через под (надёжно, но ~минуты). Через сервис пода, не ингресс — таймаут не мешает."""
    if not await remote.push_to_poc(session_enc):
        raise RuntimeError("нет сессии")
    async with httpx.AsyncClient(timeout=280) as c:
        r = await c.post(f"{settings.poc_url}/poc/geo/apply", params={"key": settings.remote_browser_key},
                         json={"campaign_id": p["campaign_id"], "group_ids": p["group_ids"], "segments": p["segments"]})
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


HANDLERS = {"geo_apply": _geo_apply}


async def _run(job: dict) -> None:
    try:
        result = await HANDLERS[job["type"]](job["params"], job["id"])
        _finish(job["id"], "done", result=result)
        log.info("задача %s #%s готова", job["type"], job["id"])
    except Exception as e:
        if job["attempts"] < MAX_ATTEMPTS:
            log.warning("задача %s #%s не удалась (попытка %d), вернём в очередь: %s",
                        job["type"], job["id"], job["attempts"], e)
            _requeue(job["id"])
        else:
            log.exception("задача %s #%s провалена окончательно", job["type"], job["id"])
            _finish(job["id"], "failed", error=str(e))


async def _loop() -> None:
    log.info("раннер задач запущен")
    while True:
        try:
            job = _claim()
            if job:
                await _run(job)
            else:
                await asyncio.sleep(POLL)
        except Exception:
            log.exception("сбой цикла раннера")
            await asyncio.sleep(5)


def start() -> None:
    asyncio.create_task(_loop())
