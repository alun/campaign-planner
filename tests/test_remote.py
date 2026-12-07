"""Браузер владельца не знает ключа пода: страницы входа и карты, статус, выход и экран входа идут через приложение."""

import asyncio
import dataclasses
import json
import socket
import threading
import time

import pytest
import websockets
from fastapi.testclient import TestClient

from app import direct_session, marking, remote, yandex
from app.crypto import encrypt
from app.db import AdAccount, User, get_session
from app.main import app
from tests.test_flow import _login

KEY = "secret-pod-key"


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def pod(monkeypatch):
    """Поддельный под: WebSocket экрана входа (эхо + «done») и HTTP-ручки, которые зовёт приложение."""
    port = _port()
    seen = {"keys": [], "calls": []}
    loop = asyncio.new_event_loop()

    async def handler(conn):
        seen["keys"].append(conn.request.path)
        async for m in conn:
            if json.loads(m).get("t") == "finish":
                await conn.send(json.dumps({"t": "done", "file": "x.enc"}))
            else:
                await conn.send(m)

    async def start():
        return await websockets.serve(handler, "127.0.0.1", port)

    server = loop.run_until_complete(start())
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def sync(account_id):
        seen["calls"].append(("sync", account_id))
        return True

    async def logout(enc):
        seen["calls"].append(("logout", enc))
        return True

    monkeypatch.setattr(remote, "settings", dataclasses.replace(
        remote.settings, remote_browser=True, remote_browser_key=KEY, poc_url=f"http://127.0.0.1:{port}"))
    monkeypatch.setattr(remote, "sync_from_poc", sync)
    monkeypatch.setattr(remote, "logout_on_poc", logout)
    yield seen
    loop.call_soon_threadsafe(server.close)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=2)


def _owner(login: str, session: str | None = "enc") -> int:
    with get_session() as s:
        u = User(yandex_id=login, login=login)
        s.add(u)
        s.flush()
        s.add(AdAccount(user_id=u.id, external_id=login, login=login, access_token_enc=encrypt("t"), browser_session_enc=session))
        s.commit()
        return u.id


def _account_id(uid: int) -> int:
    with get_session() as s:
        return s.query(AdAccount).filter_by(user_id=uid).one().id


def test_key_never_reaches_browser(pod, monkeypatch):
    async def nothing(*a, **k):
        return []
    monkeypatch.setattr(yandex, "direct_campaigns", nothing)
    monkeypatch.setattr(yandex, "metrika_counters", nothing)
    monkeypatch.setattr(marking, "read", nothing)
    with TestClient(app) as c:
        uid = _owner("rk1")
        _login(c, uid)
        page = c.get("/account").text
        assert 'id="rb-card"' in page and KEY not in page
        for path in ("/yandex/login", "/yandex/login?mode=full", "/geo/map"):
            r = c.get(path)
            assert r.status_code == 200 and KEY not in r.text and "/poc/" not in r.text


def test_pages_need_login(pod):
    with TestClient(app) as c:
        for path in ("/yandex/login", "/geo/map", "/yandex/status"):
            assert c.get(path).status_code in (403, 404)
        assert c.post("/yandex/logout").status_code == 403


def test_status_check_and_logout_use_db(pod, monkeypatch):
    async def valid(enc):
        return enc == "enc"
    monkeypatch.setattr(direct_session, "session_valid", valid)
    with TestClient(app) as c:
        uid = _owner("rk2")
        _login(c, uid)
        assert c.get("/yandex/status").json()["saved"] is True
        assert c.post("/yandex/check").json()["result"] == "активна"
        assert c.post("/yandex/logout").json() == {"ok": True}
        assert ("logout", "enc") in pod["calls"]
        assert c.get("/yandex/status").json()["saved"] is False  # иначе приложение снова отдало бы сессию поду
    with get_session() as s:
        assert s.query(AdAccount).filter_by(user_id=uid).one().browser_session_enc is None


def test_login_screen_is_proxied_with_server_side_key(pod):
    with TestClient(app) as c:
        uid = _owner("rk3", session=None)
        _login(c, uid)
        with c.websocket_connect("/yandex/ws") as ws:
            ws.send_text(json.dumps({"t": "resize", "w": 1, "h": 1}))
            assert json.loads(ws.receive_text())["t"] == "resize"
            ws.send_text(json.dumps({"t": "finish"}))
            assert json.loads(ws.receive_text())["t"] == "done"
    assert pod["keys"] == [f"/poc/ws?key={KEY}"]
    acc = _account_id(uid)
    for _ in range(50):  # сессию в БД забирает сам проброс, сразу после «done» от пода
        if ("sync", acc) in pod["calls"]:
            break
        time.sleep(0.02)
    assert ("sync", acc) in pod["calls"]


def test_login_screen_refuses_strangers(pod):
    with TestClient(app) as c:
        with pytest.raises(Exception):
            with c.websocket_connect("/yandex/ws") as ws:
                ws.receive_text()
    assert pod["keys"] == []
