"""Telegram: подключение чата через бота и сообщения о действиях с кампанией. Без TELEGRAM_BOT_TOKEN выключено.

Вебхук не нужен: владелец открывает бота по ссылке с кодом и нажимает «Старт». Страница настроек тем временем
спрашивает сервис, и он находит код в последних сообщениях бота.
"""

import logging
import secrets

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import delete, select

from app.config import settings
from app.db import TelegramLink, get_session
from app.errors import UserError
from app.web import current_user

log = logging.getLogger("shoutout.telegram")
logging.getLogger("httpx").setLevel(logging.WARNING)  # пишет в журнал адрес запроса, а в нём токен бота
router = APIRouter()
_bot: dict = {}


async def call(method: str, **params):
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            data = (await client.post(f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}", json=params)).json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("%s: %s", method, type(e).__name__)
        raise UserError("Telegram не ответил. Попробуйте ещё раз.")
    if not data.get("ok"):
        log.warning("%s: %s %s", method, data.get("error_code"), data.get("description"))
        raise UserError("Telegram отклонил запрос. Попробуйте ещё раз.")
    return data["result"]


def link(user_id: int) -> TelegramLink | None:
    with get_session() as s:
        return s.scalar(select(TelegramLink).where(TelegramLink.user_id == user_id))


def state(user_id: int) -> str:
    """Придёт ли сообщение: on — чат подключён, off — можно подключить в настройках, none — бота на сервере нет."""
    if not settings.telegram_bot_token:
        return "none"
    return "on" if link(user_id) else "off"


async def view(request: Request, user_id: int) -> dict:
    """Что показать в настройках."""
    if not settings.telegram_bot_token:
        return {"off": True}
    found = link(user_id)
    if found:
        return {"link": found}
    try:
        if not _bot:
            _bot.update(await call("getMe"))
    except UserError as e:
        return {"error": str(e)}
    code = request.session.setdefault("telegram_code", secrets.token_urlsafe(16))
    return {"url": f"https://t.me/{_bot['username']}?start={code}", "bot": _bot["username"]}


def find(updates: list[dict], code: str) -> dict | None:
    """Чат, приславший код. Только личный: в группе сообщения увидели бы посторонние."""
    for u in reversed(updates):
        m = u.get("message") or {}
        chat = m.get("chat") or {}
        if chat.get("type") == "private" and secrets.compare_digest(m.get("text", "").encode(), f"/start {code}".encode()):
            return chat
    return None


async def send(user_id: int, text: str) -> None:
    """Сообщение не должно мешать действию, о котором сообщает."""
    found = link(user_id) if settings.telegram_bot_token else None
    if found:
        try:
            await call("sendMessage", chat_id=found.chat_id, text=(settings.telegram_prefix + text)[:4000])
        except UserError:
            pass


async def admin(text: str, buttons: list[tuple[str, str]] = ()) -> bool:
    """Сообщение администратору сервиса (TELEGRAM_ADMIN_CHAT_ID). Без чата — в журнал, чтобы просьба не потерялась.
    Кнопки — ссылки (подпись, адрес): бот сообщений не принимает, действие подтверждается на странице сервиса."""
    if settings.telegram_bot_token and settings.telegram_admin_chat_id:
        extra = {"reply_markup": {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}} if buttons else {}
        try:
            await call("sendMessage", chat_id=settings.telegram_admin_chat_id,
                       text=(settings.telegram_prefix + text)[:4000], **extra)
            return True
        except UserError:
            pass
    log.warning("администратору: %s %s", text, " ".join(f"{t}: {u}" for t, u in buttons))
    return False


@router.get("/account/telegram/wait")
async def wait(request: Request):
    """Страница настроек спрашивает раз в несколько секунд, пока владелец жмёт «Старт» в боте: кнопка «Проверить» не нужна."""
    user = current_user(request)
    if not user:
        return JSONResponse({"linked": False}, status_code=401)
    if link(user.id):
        return {"linked": True}
    code = request.session.get("telegram_code")
    if not settings.telegram_bot_token or not code:
        return {"linked": False}
    try:
        chat = find(await call("getUpdates", offset=-100, limit=100, allowed_updates=["message"]), code)
    except UserError:
        return {"linked": False}
    if not chat:
        return {"linked": False}
    with get_session() as s:
        s.execute(delete(TelegramLink).where(TelegramLink.user_id == user.id))
        s.add(TelegramLink(user_id=user.id, chat_id=chat["id"], name=(chat.get("username") or chat.get("first_name") or "")[:255]))
        s.commit()
    request.session.pop("telegram_code")
    await send(user.id, "Подключено. Сюда будут приходить сообщения о запуске, модерации, паузе и бюджете кампаний.")
    return {"linked": True}


@router.post("/account/telegram/disconnect")
def disconnect(request: Request):
    user = current_user(request)
    if user:
        with get_session() as s:
            s.execute(delete(TelegramLink).where(TelegramLink.user_id == user.id))
            s.commit()
    return RedirectResponse("/account", status_code=303)
