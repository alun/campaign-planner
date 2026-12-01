"""Вкладка «Запуск и статус»: модерация → запуск → пауза, снижение лимита. Каждый шаг — отдельное действие владельца.

Состояние всегда читаем из Директа. Модерация и запуск закрыты настройкой LAUNCH_ENABLED; пауза доступна всегда.
"""

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update

from app import direct, forecast, telegram, yandex
from app.business import own, read_form
from app.config import settings
from app.crypto import decrypt
from app.db import AdAccount, Draft, Event, Plan, get_session
from app.errors import UserError
from app.plan import _account, _draft, _find
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.launch")
router = APIRouter()
NAMES = {"moderate": "Отправка на модерацию", "launch": "Запуск показов", "pause": "Пауза", "limit": "Снижение лимита"}


def _event(draft_id: int, action: str, result: str) -> None:
    with get_session() as s:
        s.add(Event(draft_id=draft_id, action=action, result=result[:1000]))
        s.commit()


def _events(draft_id: int) -> list[Event]:
    with get_session() as s:
        return list(s.scalars(select(Event).where(Event.draft_id == draft_id).order_by(Event.id.desc())))


def launched(events: list[Event]) -> bool:
    """Последнее решение владельца — показывать. events от новых к старым."""
    last = next((e for e in events if e.action in ("moderate", "launch", "pause")), None)
    return bool(last and last.action == "launch")


def today():
    return datetime.now(timezone(timedelta(hours=3))).date()


async def moderate(token: str, cid: int, s: dict) -> str:
    if s["start"] <= today().isoformat():
        raise UserError("Дата начала прошла или сегодня, поэтому показы могли бы пойти сразу после модерации. Создайте новый план.")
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
    with get_session() as s:
        s.execute(update(Draft).where(Draft.id == d.id).values(spec=new))
        s.commit()
    return f"{approved} ₽ → {budget} ₽"


def _open(request: Request, plan_id: int) -> tuple[Plan, Draft, AdAccount] | None:
    found = _find(request, plan_id)
    d = _draft(plan_id) if found else None
    acc = _account(found[1]) if found else None
    ok = d and d.state == "saved" and d.campaign_id and acc and acc.external_id == d.account_id
    return (found[0], d, acc) if ok else None


@router.get("/plan/{plan_id}/campaign")
async def show(request: Request, plan_id: int):
    found = _open(request, plan_id)
    if not found:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, d, acc = found
    b = own(request, p.business_id)
    token, ctx, events = decrypt(acc.access_token_enc), {}, _events(d.id)
    try:
        c = await direct.status(token, d.campaign_id)
        ctx = {"c": c, "label": yandex.campaign_label(c), "ads": await direct.ad_statuses(token, d.campaign_id),
               "wrong": await direct.check(token, d.campaign_id, d.spec),
               "risk": c["Status"] != "DRAFT" and c["State"] in ("ON", "OFF") and not launched(events)}
    except UserError as e:
        ctx["problem"] = str(e)
    return render(request, "campaign.html", user=current_user(request), p=p, b=b, d=d, events=events, names=NAMES,
                  enabled=settings.launch_enabled, approved=d.spec.get("approved") or p.budget, **ctx)


@router.post("/plan/{plan_id}/campaign/{action}")
async def act(request: Request, plan_id: int, action: str, tasks: BackgroundTasks):
    found = _open(request, plan_id)
    if not found or action not in NAMES:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, d, acc = found
    if action in ("moderate", "launch") and not settings.launch_enabled:
        return error_page(request, "Пока недоступно", "Модерация и запуск на этом сервере выключены.", status=403)
    form = await read_form(request)
    if action in ("moderate", "launch") and (form.get("sure") or [""])[0] != "yes":
        return error_page(request, "Нужно подтверждение", "Вернитесь и поставьте отметку, что вы согласны.")
    token = decrypt(acc.access_token_enc)

    def tell(result: str) -> None:
        tasks.add_task(telegram.send, acc.user_id, f"Кампания № {d.campaign_id}. {NAMES[action]}: {result}")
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
