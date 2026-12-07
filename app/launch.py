"""Вкладка «Запуск и статус»: модерация → запуск → пауза, снижение лимита. Каждый шаг — отдельное действие владельца.

Состояние всегда читаем из Директа. Модерация и запуск закрыты настройкой LAUNCH_ENABLED; пауза доступна всегда.
Страница открывается сразу из нашей базы, а ответы Директа приходят отдельными блоками (`/campaign/part/...`): чтения
стартуют вместе со страницей и идут одновременно, каждый блок ждёт только свои.
"""

import asyncio
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app import adjust, direct, forecast, keywords, marking, remote, telegram, yandex
from app.business import read_form
from app.config import settings
from app.crypto import decrypt
from app.db import AdAccount, Business, Check, Draft, Event, Plan, get_session, utcnow
from app.errors import UserError
from app.plan import _account, _draft, _find
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.launch")
router = APIRouter()
NAMES = {"moderate": "Отправка на модерацию", "launch": "Запуск показов", "pause": "Пауза", "limit": "Снижение лимита",
         "minus": "Минус-слова", "ceiling": "Предел цены клика", "change": "Корректировка", "guard": "Автоматическая пауза"}
ACTIONS = ("moderate", "launch", "pause", "limit", "minus", "ceiling")
MAX_CEILING = 10_000
STALE = timedelta(hours=2)  # проверка идёт раз в час


def _event(draft_id: int, action: str, result: str) -> None:
    with get_session() as s:
        s.add(Event(draft_id=draft_id, action=action, result=result[:1000]))
        s.commit()


def _events(draft_id: int) -> list[Event]:
    with get_session() as s:
        return list(s.scalars(select(Event).where(Event.draft_id == draft_id).order_by(Event.id.desc())))


def checked(draft_id: int) -> dict:
    with get_session() as s:
        row = s.get(Check, draft_id)
    at = row.at.replace(tzinfo=timezone.utc) if row and row.at else None
    return {"at": at, "error": row.error if row else None, "stale": not at or utcnow() - at > STALE}


def launched(events: list[Event]) -> bool:
    """Последнее решение владельца — показывать. events от новых к старым."""
    last = next((e for e in events if e.action in ("moderate", "launch", "pause")), None)
    return bool(last and last.action == "launch")


def today():
    return datetime.now(timezone(timedelta(hours=3))).date()


async def moderate(token: str, cid: int, s: dict) -> str:
    if s["start"] <= today().isoformat():
        raise UserError("Дата начала прошла или сегодня, поэтому показы могли бы пойти сразу после модерации. Создайте новый план.")
    if not await marking.read(token):
        raise UserError(marking.MISSING)
    await _same(token, cid, s)
    drafts = await direct.draft_ads(token, cid)
    if drafts:
        await direct.moderate(token, drafts)
    # черновик на паузу не ставится, поэтому пауза сразу после отправки; дата начала в будущем даёт запас времени
    await direct.switch(token, cid, "suspend")
    return f"объявлений отправлено: {len(drafts)}, кампания на паузе"


async def start(token: str, cid: int, s: dict) -> str:
    c = await direct.status(token, cid)
    if c["Status"] != "ACCEPTED":
        raise UserError(f"Запустить пока нельзя, статус кампании: {yandex.campaign_label(c)}.")
    if s["end"] < today().isoformat():
        raise UserError("Срок кампании закончился. Создайте новый план.")
    await _same(token, cid, s)
    await direct.switch(token, cid, "resume")
    return "показы разрешены"


async def _same(token: str, cid: int, s: dict) -> None:
    wrong = await direct.check(token, cid, s)
    if wrong:
        raise UserError("В кабинете отличается от утверждённого: " + "; ".join(wrong) + ". Верните как было или создайте новый план.")


async def lower(token: str, d: Draft, approved: int, budget: int) -> str:
    days = (datetime.fromisoformat(d.spec["end"]) - datetime.fromisoformat(d.spec["start"])).days + 1
    if not 0 < budget < approved:
        raise UserError(f"Новая сумма должна быть меньше {approved} ₽. Увеличить можно только новым планом.")
    if direct.limit(budget) < forecast.MIN_PER_DAY * days:
        raise UserError(f"Директ не примет меньше {int(-(-forecast.MIN_PER_DAY * days * direct.VAT // direct.RESERVE))} ₽ на {days} дн.")
    new = {**d.spec, "limit": direct.limit(budget), "approved": budget}
    await direct.set_limit(token, d.campaign_id, new)
    save_spec(d.id, limit=new["limit"], approved=budget)
    return f"{approved} ₽ → {budget} ₽"


def save_spec(draft_id: int, **values) -> None:
    """Записываем только изменённое: соседняя правка не должна потеряться."""
    with get_session() as s:
        d = s.scalar(select(Draft).where(Draft.id == draft_id).with_for_update())
        d.spec = {**d.spec, **values}
        s.commit()


async def edit(token: str, d: Draft, key: str, raw: str) -> str:
    if key == "ceiling":
        raw = raw.replace(" ", "")
        if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= MAX_CEILING:
            raise UserError(f"Введите предел целым числом рублей, от 1 до {MAX_CEILING}.")
        after = int(raw)
    else:
        after = sorted(set(keywords.WORD.findall(raw.lower())))
        mine = {w for g in d.spec["groups"] for p in g["phrases"] for w in p.lower().split()}
        # прежние слова уже прошли проверку, новые не должны отключить свои запросы
        if bad := [w for w in after if w not in d.spec["minus"] and any(adjust.same(w, m) for m in mine)]:
            raise UserError("Эти слова есть в ваших запросах, показы бы отключились: " + ", ".join(bad))
    before = d.spec[key]
    if after == before:
        return "без изменений"
    await direct.change(token, d.campaign_id, d.spec, {**d.spec, key: after})
    save_spec(d.id, **{key: after})
    return f"{adjust.describe(key, before, [])} → {adjust.describe(key, after, [])}"


def _open(request: Request, plan_id: str) -> tuple[Plan, Business, Draft, AdAccount] | None:
    found = _find(request, plan_id)
    d = _draft(found[0].id) if found else None
    acc = _account(found[1]) if found else None
    ok = d and d.state == "saved" and d.campaign_id and acc and acc.external_id == d.account_id
    return (*found, d, acc) if ok else None


class Reads:
    """Чтения из Директа для одной открытой страницы. Запускаются по первому запросу и делятся между блоками."""

    def __init__(self, token: str, d: Draft):
        self.token, self.d, self.tasks, self.loop = token, d, {}, asyncio.get_running_loop()

    def get(self, name: str) -> asyncio.Task:
        if name not in self.tasks:
            cid = self.d.campaign_id
            coro = {"status": lambda: direct.status(self.token, cid), "ads": lambda: direct.ad_statuses(self.token, cid),
                    "wrong": lambda: direct.check(self.token, cid, self.d.spec, self.d.geo),
                    "marking": lambda: marking.read(self.token)}[name]()
            task = self.tasks[name] = asyncio.create_task(coro)
            task.add_done_callback(lambda x: x.cancelled() or x.exception())  # ошибку покажет блок, а не лог «never retrieved»
        return self.tasks[name]

    async def __call__(self, *names: str) -> list:
        # shield: закрытая вкладка не отменяет чтение, которое ждёт и другой блок
        return await asyncio.gather(*(asyncio.shield(self.get(n)) for n in names))


LOADS: dict[str, tuple[float, int, Reads]] = {}
LOAD_TTL = 120
PARTS = {"status": ("status",), "check": ("wrong",), "ads": ("ads",), "actions": ("status", "ads", "wrong", "marking")}


def _remember(reads: Reads) -> str:
    now = time.monotonic()
    for key, (at, _, _) in list(LOADS.items()):
        if now - at > LOAD_TTL:
            del LOADS[key]
    key = secrets.token_urlsafe(9)
    LOADS[key] = (now, reads.d.id, reads)
    return key


@router.get("/plan/{plan_id}/campaign")
async def show(request: Request, plan_id: str):
    found = _open(request, plan_id)
    if not found:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, b, d, acc = found
    reads = Reads(decrypt(acc.access_token_enc), d)
    for name in ("status", "ads", "wrong", "marking"):
        reads.get(name)
    return render(request, "campaign.html", user=current_user(request), p=p, b=b, d=d, events=_events(d.id), names=NAMES,
                  approved=d.spec.get("approved") or p.budget, load=_remember(reads), geo_lazy=remote.enabled())


@router.get("/plan/{plan_id}/campaign/part/{part}")
async def show_part(request: Request, plan_id: str, part: str, load: str = ""):
    found = _open(request, plan_id)
    if not found or part not in PARTS:
        return Response(status_code=404)
    p, b, d, acc = found
    kept = LOADS.get(load)
    fits = kept and kept[1] == d.id and kept[2].loop is asyncio.get_running_loop()
    reads = kept[2] if fits else Reads(decrypt(acc.access_token_enc), d)  # другой процесс или старая вкладка
    ctx: dict = {}
    try:
        got = dict(zip(PARTS[part], await reads(*PARTS[part])))
        c = got.get("status")
        ctx = {"c": c, "ads": got.get("ads"), "wrong": got.get("wrong"), "unmarked": "marking" in got and not got["marking"]}
        if c:
            events = _events(d.id)
            ctx.update(label=yandex.campaign_label(c), risk=c["Status"] != "DRAFT" and c["State"] in ("ON", "OFF") and not launched(events))
    except UserError as e:
        ctx["problem"] = str(e)
    return render(request, "_campaign_part.html", part=part, p=p, d=d, guard=checked(d.id), enabled=settings.launch_enabled,
                  approved=d.spec.get("approved") or p.budget, **ctx)


@router.post("/plan/{plan_id}/campaign/{action}")
async def act(request: Request, plan_id: str, action: str, tasks: BackgroundTasks):
    found = _open(request, plan_id)
    if not found or action not in ACTIONS:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, _, d, acc = found
    if action in ("moderate", "launch") and not settings.launch_enabled:
        return error_page(request, "Пока недоступно", "Модерация и запуск на этом сервере выключены.", status=403)
    form = await read_form(request)
    if action in ("moderate", "launch") and (form.get("sure") or [""])[0] != "yes":
        return error_page(request, "Нужно подтверждение", "Вернитесь и поставьте отметку, что вы согласны.")
    token = decrypt(acc.access_token_enc)

    def tell(result: str) -> None:
        tasks.add_task(telegram.send, acc.user_id, f"Кампания{f' «{p.name}»' if p.name else ''} № {d.campaign_id}. {NAMES[action]}: {result}")
    if action == "launch":  # решение записываем до запроса: ответ может потеряться
        _event(d.id, action, "запрошен")
    try:
        if action == "moderate":
            result = await moderate(token, d.campaign_id, d.spec)
        elif action == "launch":
            result = await start(token, d.campaign_id, d.spec)
        elif action == "pause":
            await direct.switch(token, d.campaign_id, "suspend")
            result = "кампания на паузе"
        elif action in ("minus", "ceiling"):
            result = await edit(token, d, action, (form.get(action) or [""])[0])
        else:
            raw = (form.get("budget") or [""])[0].replace(" ", "")
            if not raw.isascii() or not raw.isdigit():
                raise UserError("Введите сумму целым числом рублей.")
            result = await lower(token, d, d.spec.get("approved") or p.budget, int(raw))
    except UserError as e:
        # неудачный запуск — не решение показывать; неудачная пауза не должна его отменять
        _event(d.id, "launch_failed" if action == "launch" else f"{action}_failed", str(e))
        if action == "launch":
            await _undo_launch(token, d)
        tell(f"не получилось. {e}")
        return error_page(request, f"{NAMES[action]}: не получилось", str(e))
    _event(d.id, action, result)
    tell(result)
    return RedirectResponse(f"/plan/{plan_id}/campaign", status_code=303)


async def _undo_launch(token: str, d: Draft) -> None:
    """После сбоя сверяемся с Директом: если показы всё-таки не включились, решение о запуске снимаем."""
    try:
        if (await direct.status(token, d.campaign_id))["State"] != "ON":
            _event(d.id, "pause", "показы не включились")
    except UserError as e:
        log.warning("campaign %s: состояние после сбоя неизвестно: %s", d.campaign_id, e)
