import asyncio
import itertools
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import vk
from app.crypto import decrypt
from app.db import User, VkAccount, get_session, utcnow
from app.main import app
from tests.test_flow import _login

SECRET = "s" * 246
_cabinets = itertools.count(1092592946)  # база общая для всех тестов: у каждого свой кабинет


@pytest.fixture
def fake(monkeypatch):
    """Кабинет VK в памяти: ключи, слоты токенов и обновление — как ответил живой API 08.12.2026."""
    state = {"tokens": [], "slots": 5, "calls": [], "user_id": next(_cabinets), "refresh_ok": True}

    async def post(path, data):
        state["calls"].append((path, data.get("grant_type")))
        if path.endswith("token/delete.json"):
            state["tokens"].clear()
            return httpx.Response(204)
        if data["client_id"] != "cid" or data["client_secret"] != SECRET:
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "Invalid client id or secret provided"})
        if data["grant_type"] == "refresh_token":
            if not state["refresh_ok"] or data["refresh_token"] not in [r for _, r in state["tokens"]]:
                return httpx.Response(401, json={"error": "invalid_grant"})
            state["tokens"] = [(f"a{len(state['calls'])}", r) if r == data["refresh_token"] else (a, r) for a, r in state["tokens"]]
            return httpx.Response(200, json={"access_token": f"a{len(state['calls'])}", "refresh_token": data["refresh_token"],
                                             "expires_in": 86400})
        if len(state["tokens"]) >= state["slots"]:
            return httpx.Response(403, json={"error": "too_many_tokens"})
        n = len(state["calls"])
        state["tokens"].append((f"a{n}", f"r{n}"))
        return httpx.Response(200, json={"access_token": f"a{n}", "refresh_token": f"r{n}", "expires_in": 86400,
                                         "tokens_left": state["slots"] - len(state["tokens"])})

    async def user(token):
        if token not in [a for a, _ in state["tokens"]]:
            raise vk.UserError("VK больше не принимает доступ сервиса. Введите ключи заново.")
        return {"id": state["user_id"], "firstname": "Анна", "lastname": "Иванова", "status": "active"}
    monkeypatch.setattr(vk, "_post", post)
    monkeypatch.setattr(vk, "user", user)
    return state


def _user(login):
    with get_session() as s:
        u = User(yandex_id=login, login=login)
        s.add(u)
        s.commit()
        return u.id


def _acc(user_id) -> VkAccount | None:
    with get_session() as s:
        return s.scalar(select(VkAccount).where(VkAccount.user_id == user_id))


def test_connect_stores_keys_encrypted(fake):
    with TestClient(app) as c:
        uid = _user("vk1")
        _login(c, uid)
        assert "Доступ к API" in c.get("/account").text
        r = c.post("/account/vk", data={"client_id": " cid ", "client_secret": SECRET}, follow_redirects=False)
        assert r.status_code == 303
        acc = _acc(uid)
        assert acc.external_id == str(fake["user_id"]) and acc.name == "Анна Иванова" and acc.client_id == "cid"
        assert SECRET not in acc.client_secret_enc and decrypt(acc.client_secret_enc) == SECRET
        assert decrypt(acc.access_token_enc) == fake["tokens"][0][0]
        page = c.get("/account").text
        assert "Анна Иванова" in page and SECRET not in page and "VK больше не принимает" not in page
        # открытие настроек не тратит слоты: токен берётся из базы
        assert len(fake["tokens"]) == 1


def test_wrong_keys_not_saved(fake):
    with TestClient(app) as c:
        uid = _user("vk2")
        _login(c, uid)
        r = c.post("/account/vk", data={"client_id": "cid", "client_secret": "wrong"})
        assert "неверный client_id или client_secret" in r.text and _acc(uid) is None
        assert "Вставьте оба ключа" in c.post("/account/vk", data={"client_id": "cid"}).text


def test_full_slots_are_freed(fake):
    fake["tokens"] = [(f"old{i}", f"rold{i}") for i in range(5)]
    with TestClient(app) as c:
        uid = _user("vk3")
        _login(c, uid)
        c.post("/account/vk", data={"client_id": "cid", "client_secret": SECRET})
        assert _acc(uid) and len(fake["tokens"]) == 1
        assert ("/api/v2/oauth2/token/delete.json", None) in fake["calls"]


def test_cabinet_of_another_user(fake):
    with TestClient(app) as c:
        first, second = _user("vk4"), _user("vk5")
        _login(c, first)
        c.post("/account/vk", data={"client_id": "cid", "client_secret": SECRET})
        _login(c, second)
        r = c.post("/account/vk", data={"client_id": "cid", "client_secret": SECRET})
        assert r.status_code == 409 and _acc(second) is None


def test_token_refreshed_before_expiry(fake):
    with TestClient(app) as c:
        uid = _user("vk6")
        _login(c, uid)
        c.post("/account/vk", data={"client_id": "cid", "client_secret": SECRET})
    assert asyncio.run(vk.token(uid)) == fake["tokens"][0][0]  # свежий — без запросов
    calls = len(fake["calls"])
    with get_session() as s:
        s.get(VkAccount, _acc(uid).id).token_expires_at = utcnow() + timedelta(minutes=5)
        s.commit()
    fresh = asyncio.run(vk.token(uid))
    assert fake["calls"][calls:] == [("/api/v2/oauth2/token.json", "refresh_token")] and len(fake["tokens"]) == 1
    assert decrypt(_acc(uid).access_token_enc) == fresh and _acc(uid).token_expires_at.replace(tzinfo=None) > utcnow().replace(tzinfo=None) + timedelta(hours=23)
    # refresh_token устарел — берём новый токен по ключам
    fake["refresh_ok"] = False
    with get_session() as s:
        s.get(VkAccount, _acc(uid).id).token_expires_at = utcnow()
        s.commit()
    assert asyncio.run(vk.token(uid)) == fake["tokens"][-1][0]
    assert asyncio.run(vk.token(_user("vk7"))) is None


def test_disconnect(fake):
    with TestClient(app) as c:
        uid = _user("vk8")
        _login(c, uid)
        c.post("/account/vk", data={"client_id": "cid", "client_secret": SECRET})
        c.post("/account/vk/disconnect")
        assert _acc(uid) is None and "Доступ к API" in c.get("/account").text
