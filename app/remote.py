"""Удалённый браузер: сессия Яндекса хранится в БД, под-воркер её получает на время задачи.

Браузер владельца к поду не ходит и ключа пода (`POC_KEY`) не знает: страницы входа и карты отдаёт приложение под обычным
входом в сервис, а к поду обращается сервер — по внутреннему адресу кластера, снаружи под не опубликован. Живой экран
входа по QR приложение пробрасывает в под через свой WebSocket.

Приложение — оркестратор: забирает сессию из пода в БД после входа (`sync_from_poc`) и отдаёт свежую поду перед операцией
(`push_to_poc`), чтобы воркер всегда работал с актуальной сессией и переживал перезапуск пода. Сам blob зашифрован тем же
`TOKEN_ENCRYPTION_KEY`, что токены; приложение его не расшифровывает, только переносит. Всё под флагом `REMOTE_BROWSER`
и гейтом Т-0 (`specs/remote-browser.md`).
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import websockets
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select

from app import direct_session
from app.config import settings
from app.db import AdAccount, get_session
from app.web import current_user

log = logging.getLogger("shoutout.remote")
router = APIRouter()
_PAGES = Path(__file__).parent / "remote_pages"


def enabled() -> bool:
    return bool(settings.remote_browser and settings.remote_browser_key)


def _url(path: str) -> str:
    return f"{settings.poc_url}{path}"


async def sync_from_poc(account_id: int) -> bool:
    """Забрать текущую сессию из пода в БД. Возвращает True, если сессия есть."""
    if not enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(_url("/poc/session/export"), params={"key": settings.remote_browser_key})
            r.raise_for_status()
            enc = r.json().get("enc")
    except httpx.HTTPError as e:
        log.warning("sync_from_poc: под недоступен: %s", type(e).__name__)
        return False
    if not enc:
        return False
    with get_session() as s:
        acc = s.get(AdAccount, account_id)
        if not acc:
            return False
        acc.browser_session_enc = enc
        acc.browser_session_at = datetime.now(timezone.utc)
        s.commit()
    return True


async def push_to_poc(enc: str | None) -> bool:
    """Отдать поду свежую сессию из БД перед операцией. True, если было что отдать и под принял."""
    if not (enabled() and enc):
        return False
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(_url("/poc/session/import"), params={"key": settings.remote_browser_key}, json={"enc": enc})
            r.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("push_to_poc: под недоступен: %s", type(e).__name__)
        return False
    return True


async def logout_on_poc(enc: str | None) -> bool:
    """Выйти из Яндекса браузером пода (закрыть сессию на стороне Яндекса) и стереть её в поде."""
    if not enabled():
        return False
    await push_to_poc(enc)
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(_url("/poc/logout"), params={"key": settings.remote_browser_key})
    except httpx.HTTPError as e:
        log.warning("logout_on_poc: под недоступен: %s", type(e).__name__)
        return False
    return r.status_code == 200


def _account(conn) -> AdAccount | None:
    """Кабинет вошедшего владельца; None — не вошёл, фича выключена или Директ не подключён."""
    user = current_user(conn)
    if not (user and enabled()):
        return None
    with get_session() as s:
        return s.scalar(select(AdAccount).where(AdAccount.user_id == user.id))


def _page(name: str) -> Response:
    return HTMLResponse((_PAGES / name).read_text(encoding="utf-8"))


@router.get("/yandex/login")
async def login_page(request: Request, mode: str | None = None):
    """Окно входа в Яндекс: по QR-коду или (mode=full) трансляция браузера с мышью и клавиатурой."""
    if not _account(request):
        return Response("Not found", status_code=404)
    return _page("login.html" if mode == "full" else "qr.html")


@router.get("/geo/map")
async def geo_map(request: Request):
    """Карта «регион на карте» (iframe на вкладке кампании). Данные она берёт из /geo/current, /geo/apply, /geo/job."""
    if not _account(request):
        return Response("Not found", status_code=404)
    return _page("geo.html")


@router.get("/yandex/status")
async def status(request: Request):
    acc = _account(request)
    if not acc:
        return JSONResponse({"error": "no auth"}, status_code=403)
    at = acc.browser_session_at
    return {"saved": bool(acc.browser_session_enc), "saved_at": at.strftime("%d.%m.%Y %H:%M") + " UTC" if at else None}


@router.post("/yandex/check")
async def check(request: Request):
    """Жив ли вход в Яндекс — быстрый запрос к Директу с сохранённой сессией, без браузера."""
    acc = _account(request)
    if not acc:
        return JSONResponse({"error": "no auth"}, status_code=403)
    if not acc.browser_session_enc:
        return {"result": "нет сессии"}
    ok = await direct_session.session_valid(acc.browser_session_enc)
    return {"result": "активна" if ok else "вход истёк — войдите заново",
            "checked_at": datetime.now(timezone.utc).strftime("%H:%M:%S") + " UTC"}


@router.post("/yandex/sync")
async def sync(request: Request):
    """После входа забрать сессию из пода в БД. Обычно это делает сам проброс экрана входа; кнопка — на всякий случай."""
    acc = _account(request)
    if not acc:
        return JSONResponse({"error": "no auth"}, status_code=403)
    return {"saved": await sync_from_poc(acc.id)}


@router.post("/yandex/logout")
async def logout(request: Request):
    """Выйти из Яндекса и удалить сессию — и в поде, и в БД (иначе приложение снова отдало бы её поду)."""
    acc = _account(request)
    if not acc:
        return JSONResponse({"error": "no auth"}, status_code=403)
    if acc.browser_session_enc:
        await logout_on_poc(acc.browser_session_enc)  # не вышло на стороне Яндекса — сессию всё равно забываем
    with get_session() as s:
        row = s.get(AdAccount, acc.id)
        row.browser_session_enc = None
        row.browser_session_at = None
        s.commit()
    return {"ok": True}


@router.websocket("/yandex/ws")
async def login_ws(ws: WebSocket):
    """Экран входа: пробрасываем сообщения между браузером владельца и подом. Ключ пода подставляет сервер."""
    acc = _account(ws)
    if not acc:
        await ws.close(code=4403)
        return
    await ws.accept()
    url = settings.poc_url.replace("http", "ws", 1) + "/poc/ws?key=" + settings.remote_browser_key
    try:
        async with websockets.connect(url, max_size=None, open_timeout=15) as pod:
            async def to_owner():
                async for m in pod:
                    await (ws.send_text(m) if isinstance(m, str) else ws.send_bytes(m))
                    if isinstance(m, str) and '"done"' in m and json.loads(m).get("t") == "done":
                        await sync_from_poc(acc.id)  # под уже сохранил сессию — сразу в БД

            async def to_pod():
                while True:
                    m = await ws.receive()
                    if m["type"] == "websocket.disconnect":
                        return
                    if m.get("text") is not None:
                        await pod.send(m["text"])
                    elif m.get("bytes") is not None:
                        await pod.send(m["bytes"])

            tasks = [asyncio.create_task(to_owner()), asyncio.create_task(to_pod())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except (OSError, websockets.WebSocketException) as e:
        log.warning("экран входа: под недоступен: %s", type(e).__name__)
        try:
            await ws.send_text(json.dumps({"t": "status", "text": "Сервис входа недоступен. Попробуйте позже.", "final": True}))
        except Exception:
            pass
    try:
        await ws.close()
    except Exception:
        pass
