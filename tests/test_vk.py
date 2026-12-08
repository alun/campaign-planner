import asyncio
import dataclasses
import itertools
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import telegram, vk
from app.crypto import decrypt
from app.db import User, VkAccount, VkService, get_session, utcnow
from app.main import app
from tests.test_flow import _login

SERVICE = "1092592946"
_cabinets = itertools.count(1092594996)  # база общая для всех тестов: у каждого свой кабинет владельца
_tokens = itertools.count(1)  # и токен сервиса в ней один на все тесты; точки нет в шифротексте Fernet — проверка «токен не лежит открыто» не ложная


@pytest.fixture
def fake(monkeypatch):
    """VK в памяти — как ответил живой API 08.12.2026: доступы в user/access.json появляются только после принятия,
    ?sudo=<username> ведёт в кабинет владельца, после отзыва — 403 sudo_access_denied."""
    state = {"grants": {}, "calls": [], "refresh_ok": True, "reject": set(), "msgs": [], "admin": []}
    monkeypatch.setattr(vk, "settings", dataclasses.replace(vk.settings, vk_client_id="cid", vk_client_secret="sec"))
    monkeypatch.setitem(vk._checked, "at", 0.0)

    async def send(method, path, token=None, **kw):
        state["calls"].append(path)
        data, params = kw.get("data") or {}, kw.get("params") or {}
        if path.endswith("token/delete.json"):
            return httpx.Response(204)
        if path.endswith("token.json"):
            state["calls"][-1] = f"token:{data['grant_type']}"
            if data["grant_type"] == "refresh_token" and not state["refresh_ok"]:
                return httpx.Response(401, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": f"tok.{next(_tokens)}", "refresh_token": "r", "expires_in": 86400})
        if token in state["reject"]:
            return httpx.Response(401, json={"error": "invalid_token"})
        if path == "/api/v2/user/access.json":
            return httpx.Response(200, json={"items": [
                {"id": i, "sudo_type": g["rights"], "name": "", "status_access": None, "cabinet_name": None,
                 "user": {"id": int(cab), "username": f"vkads_{cab}@vk@1"}} for i, (cab, g) in enumerate(state["grants"].items())]})
        if path == "/api/v2/user.json":
            sudo = params.get("sudo")
            if not sudo:
                return httpx.Response(200, json={"id": int(SERVICE)})
            cab = sudo.removeprefix("vkads_").split("@")[0]
            if cab not in state["grants"]:
                return httpx.Response(403, json={"message": "Access denied", "code": "sudo_access_denied"})
            return httpx.Response(200, json={"id": int(cab), "firstname": "Анна", "lastname": "Иванова",
                                             "account": {"balance": "1500", "type": "physical"}})
        return httpx.Response(404, text="Not found")

    async def to_user(user_id, text):
        state["msgs"].append((user_id, text))

    async def to_admin(text, buttons=()):
        state["admin"].append(text)
        state["buttons"] = list(buttons)
        return True
    monkeypatch.setattr(vk, "_send", send)
    monkeypatch.setattr(telegram, "send", to_user)
    monkeypatch.setattr(telegram, "admin", to_admin)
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


def _tick():
    asyncio.run(vk.tick())


def test_hidden_without_service_keys(monkeypatch):
    monkeypatch.setattr(vk, "settings", dataclasses.replace(vk.settings, vk_client_id=None, vk_client_secret=None, vk_own_keys=False))
    with TestClient(app) as c:
        uid = _user("vk0")
        _login(c, uid)
        assert "Кабинет VK Рекламы" not in c.get("/account").text
        assert "не настроена" in c.post("/account/vk", data={"cabinet_id": "123"}).text
        assert "выключено" in c.post("/account/vk/keys", data={"client_id": "a", "client_secret": "b"}).text


def test_own_keys_without_service_keys(fake, monkeypatch):
    """Свои ключи владельца: работают и без ключей кабинета сервиса, проверяются сразу, секрет не показывается."""
    monkeypatch.setattr(vk, "settings", dataclasses.replace(vk.settings, vk_client_id=None, vk_client_secret=None))
    cab, other = str(next(_cabinets)), str(next(_cabinets))
    keys = {"own-id": ("own-secret", cab), "new-id": ("new-secret", cab), "other-id": ("other-secret", other)}
    issued, owned = [], {}
    service_send = vk._send

    async def send(method, path, token=None, **kw):
        data, params = kw.get("data") or {}, kw.get("params") or {}
        if path.endswith("token.json") and data.get("client_id") in keys:
            if keys[data["client_id"]][0] != data["client_secret"]:
                return httpx.Response(401, json={"error": "invalid_client"})
            t = f"own{len(issued)}"
            issued.append(t)
            owned[t] = keys[data["client_id"]][1]
            return httpx.Response(200, json={"access_token": t, "refresh_token": "r", "expires_in": 86400})
        if token in owned:
            assert "sudo" not in params  # свой кабинет — без sudo
            if path == "/api/v2/user.json":
                return httpx.Response(200, json={"id": int(owned[token]), "firstname": "Пётр", "lastname": "Сидоров",
                                                 "account": {"balance": "700", "type": "physical"}})
        return await service_send(method, path, token, **kw)
    monkeypatch.setattr(vk, "_send", send)
    with TestClient(app) as c:
        uid = _user("vk11")
        _login(c, uid)
        page = c.get("/account").text
        assert "Кабинет VK Рекламы" in page and "Client secret" in page and "Я выдал доступ" not in page
        assert "не принял" in c.post("/account/vk/keys", data={"client_id": "own-id", "client_secret": "wrong"}).text
        assert _acc(uid) is None
        assert "Укажите Client secret" in c.post("/account/vk/keys", data={"client_id": "own-id", "client_secret": ""}).text
        r = c.post("/account/vk/keys", data={"client_id": " own-id ", "client_secret": "own-secret"}, follow_redirects=False)
        acc = _acc(uid)
        assert r.status_code == 303 and acc.status == "connected" and acc.external_id == cab and acc.name == "Пётр Сидоров"
        assert acc.client_id == "own-id" and "own-secret" not in acc.client_secret_enc and decrypt(acc.client_secret_enc) == "own-secret"
        page = c.get("/account").text
        assert "Подключён кабинет" in page and "700 ₽" in page and "секрет сохранён" in page and "own-secret" not in page
        assert "Заменить ключи" in page and "только заменить" in page
        before = len(issued)
        c.post("/account/vk/keys", data={"client_id": "own-id", "client_secret": ""})  # проверить с сохранённым
        assert len(issued) == before and _acc(uid).status == "connected"  # без нового токена
        assert "Укажите Client secret" in c.post("/account/vk/keys", data={"client_id": "new-id", "client_secret": ""}).text
        c.post("/account/vk/keys", data={"client_id": "new-id", "client_secret": "new-secret"})  # заменить
        acc = _acc(uid)
        assert acc.client_id == "new-id" and decrypt(acc.client_secret_enc) == "new-secret"
        # запросы площадки идут токеном кабинета, без sudo; фоновая проверка доступов такой кабинет не трогает
        from app.platforms import vk as pvk
        conn = pvk.conn(acc)
        assert isinstance(conn, vk.Own) and asyncio.run(vk.call("GET", "/api/v2/user.json", sudo=conn))["id"] == int(cab)
        vk._checked["at"] = 0.0
        monkeypatch.setattr(vk, "settings", dataclasses.replace(vk.settings, vk_client_id="cid", vk_client_secret="sec"))
        _tick()
        assert _acc(uid).status == "connected"
        second = _user("vk12")
        _login(c, second)
        r = c.post("/account/vk/keys", data={"client_id": "own-id", "client_secret": "own-secret"})
        assert r.status_code == 409 and _acc(second) is None  # кабинет уже у другого пользователя
        _login(c, uid)
        c.post("/account/vk/disconnect")
        assert _acc(uid) is None


def test_grant_accept_connect(fake):
    cab = str(next(_cabinets))
    with TestClient(app) as c:
        uid = _user("vk1")
        _login(c, uid)
        page = c.get("/account").text
        assert SERVICE in page and "Другому кабинету" in page and "hq/settings/access" in page
        r = c.post("/account/vk", data={"cabinet_id": f" № {cab} "}, follow_redirects=False)
        assert r.status_code == 303 and _acc(uid).status == "pending"
        assert cab in fake["admin"][0] and SERVICE in fake["admin"][0] and "vk1" in fake["admin"][0]
        assert "Ждём подтверждения" in c.get("/account").text
        _tick()  # администратор ещё не принял
        assert _acc(uid).status == "pending" and not fake["msgs"]
        fake["grants"][cab] = {"rights": ["full_access"]}  # принял
        _tick()
        acc = _acc(uid)
        assert acc.status == "connected" and acc.username == f"vkads_{cab}@vk@1" and acc.name == "Анна Иванова"
        assert fake["msgs"] == [(uid, f"Кабинет VK Рекламы № {cab} подключён к сервису.")]
        page = c.get("/account").text
        assert "Подключён кабинет" in page and "1500 ₽" in page and "Физлицо" in page
        _tick()  # повторно не сообщаем
        assert len(fake["msgs"]) == 1


def test_already_accepted_connects_on_button(fake):
    cab = str(next(_cabinets))
    fake["grants"][cab] = {"rights": ["full_access"]}
    with TestClient(app) as c:
        uid = _user("vk2")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
        assert _acc(uid).status == "connected"


def test_revoked_and_granted_again(fake):
    cab = str(next(_cabinets))
    fake["grants"][cab] = {"rights": ["full_access"]}
    with TestClient(app) as c:
        uid = _user("vk3")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
        del fake["grants"][cab]
        assert "больше не даёт доступ" in c.get("/account").text  # sudo_access_denied
        vk._checked["at"] = 0.0
        _tick()
        assert _acc(uid).status == "lost" and "отозвал доступ" in fake["msgs"][-1][1]
        assert "отозвал доступ" in c.get("/account").text
        fake["grants"][cab] = {"rights": ["full_access"]}
        vk._checked["at"] = 0.0
        _tick()
        assert _acc(uid).status == "connected"


def test_connected_checked_hourly_not_every_minute(fake):
    cab = str(next(_cabinets))
    fake["grants"][cab] = {"rights": ["full_access"]}
    with TestClient(app) as c:
        uid = _user("vk4")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
    with get_session() as s:  # в общей базе могли остаться ожидающие из других тестов
        s.query(VkAccount).filter(VkAccount.status != "connected").delete()
        s.commit()
    vk._checked["at"] = 0.0
    _tick()
    calls = len(fake["calls"])
    _tick()  # прошла минута, не час: подключённые не проверяем
    assert len(fake["calls"]) == calls


def test_limited_rights(fake):
    cab = str(next(_cabinets))
    fake["grants"][cab] = {"rights": ["read_only"]}
    with TestClient(app) as c:
        uid = _user("vk5")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
        assert _acc(uid).status == "limited" and "не полностью" in c.get("/account").text
        fake["grants"][cab] = {"rights": ["full_access"]}
        _tick()
        assert _acc(uid).status == "connected"


def test_wrong_input_and_cabinet_of_another_user(fake):
    cab = str(next(_cabinets))
    with TestClient(app) as c:
        first, second = _user("vk6"), _user("vk7")
        _login(c, first)
        assert "Укажите ID" in c.post("/account/vk", data={"cabinet_id": "abc"}).text
        assert "Это ID кабинета сервиса" in c.post("/account/vk", data={"cabinet_id": SERVICE}).text
        c.post("/account/vk", data={"cabinet_id": cab})
        _login(c, second)
        r = c.post("/account/vk", data={"cabinet_id": cab})
        assert r.status_code == 409 and _acc(second) is None
        _login(c, first)
        c.post("/account/vk/disconnect")
        assert _acc(first) is None


def test_reminder_after_three_days(fake):
    cab = str(next(_cabinets))
    with TestClient(app) as c:
        uid = _user("vk8")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
    with get_session() as s:
        s.get(VkAccount, _acc(uid).id).requested_at = utcnow() - timedelta(days=4)
        s.commit()
    _tick()
    _tick()
    assert sum(cab in t and "ждёт уже" in t for t in fake["admin"]) == 1  # напоминание одно
    assert any(u == uid and "Проверьте ID" in t for u, t in fake["msgs"])


def test_service_token_refreshed_before_expiry(fake):
    first = asyncio.run(vk.token())
    calls = list(fake["calls"])
    assert asyncio.run(vk.token()) == first and fake["calls"] == calls  # свежий — без запросов
    with get_session() as s:
        s.get(VkService, 1).token_expires_at = utcnow() + timedelta(minutes=5)
        s.commit()
    fresh = asyncio.run(vk.token())
    assert fake["calls"][len(calls):] == ["token:refresh_token"] and fresh != first
    with get_session() as s:
        row = s.get(VkService, 1)
        assert decrypt(row.access_token_enc) == fresh and fresh not in row.access_token_enc
        row.token_expires_at = utcnow()
        s.commit()
    fake["refresh_ok"] = False  # refresh_token устарел — новый токен по ключам
    asyncio.run(vk.token())
    assert fake["calls"][-2:] == ["token:refresh_token", "token:client_credentials"]
    fake["reject"].add(asyncio.run(vk.token()))  # отозван раньше срока — один раз берём новый
    assert asyncio.run(vk.call("GET", "/api/v2/user.json"))["id"] == int(SERVICE)


def test_admin_reports_missing_invitation(fake):
    cab = str(next(_cabinets))
    with TestClient(app) as c:
        uid = _user("vk9")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
        (label, url), = fake["buttons"]
        assert label == "Приглашения нет"
        path, t = url.split("://", 1)[1].split("/", 1)[1].split("?t=")
        c.cookies.clear()  # администратор открывает ссылку без входа в сервис
        assert c.get(f"/{path}?t=bad").status_code == 404
        assert c.post(f"/{path}", data={"t": "bad"}).status_code == 404 and _acc(uid).status == "pending"
        assert "Приглашения нет" in c.get(f"/{path}?t={t}").text and _acc(uid).status == "pending"  # GET ничего не меняет
        assert "отправлена подсказка" in c.post(f"/{path}", data={"t": t}).text
        assert _acc(uid).status == "missing" and "не пришло" in fake["msgs"][-1][1] and fake["msgs"][-1][0] == uid
        _login(c, uid)
        assert "не пришло" in c.get("/account").text
        fake["grants"][cab] = {"rights": ["full_access"]}  # выдал заново и сразу нажал кнопку
        c.post("/account/vk", data={"cabinet_id": cab})
        assert _acc(uid).status == "connected"
        c.cookies.clear()
        assert c.get(f"/{path}?t={t}").status_code == 404  # ссылка была для прошлой заявки


def test_missing_then_accepted_without_button(fake):
    cab = str(next(_cabinets))
    with TestClient(app) as c:
        uid = _user("vk10")
        _login(c, uid)
        c.post("/account/vk", data={"cabinet_id": cab})
        path, t = fake["buttons"][0][1].split("://", 1)[1].split("/", 1)[1].split("?t=")
        c.post(f"/{path}", data={"t": t})
    fake["grants"][cab] = {"rights": ["full_access"]}
    _tick()
    assert _acc(uid).status == "connected"
