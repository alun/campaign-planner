import dataclasses

import pytest
from fastapi.testclient import TestClient

from app import direct, telegram
from app.crypto import encrypt
from app.db import AdAccount, Business, Draft, Plan, TelegramLink, User, get_session
from app.errors import UserError
from app.main import app
from tests.test_flow import _login


@pytest.fixture
def bot(monkeypatch):
    state = {"updates": [], "sent": []}

    async def call(method, **params):
        if method == "sendMessage":
            state["sent"].append((params["chat_id"], params["text"]))
        return {"getMe": {"username": "shoutout_bot"}, "getUpdates": state["updates"]}.get(method)
    monkeypatch.setattr(telegram, "call", call)
    monkeypatch.setattr(telegram, "_bot", {})
    monkeypatch.setattr(telegram, "settings", dataclasses.replace(telegram.settings, telegram_bot_token="t"))
    return state


def test_off_without_token():
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="tg0", login="tg0")
            s.add(u)
            s.commit()
        _login(c, u.id)
        assert "пока не настроен" in c.get("/account").text


def test_only_private_chat_with_exact_code():
    msg = lambda text, kind="private": {"message": {"text": text, "chat": {"id": 1, "type": kind}}}  # noqa: E731
    assert telegram.find([msg("/start abc")], "abc")["id"] == 1
    assert not telegram.find([msg("/start abc", "group"), msg("/start"), msg("/start ab"), {"edited_message": {}}], "abc")


def test_connect_and_notify(bot, monkeypatch):
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="tg1", login="tg1", name="Анна")
            s.add(u)
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile={}, keywords={})
            s.add_all([b, AdAccount(user_id=u.id, external_id="tg9", login="x", access_token_enc=encrypt("t"))])
            s.flush()
            p = Plan(business_id=b.id, state="ready", budget=10000, days=14)
            s.add(p)
            s.flush()
            s.add(Draft(plan_id=p.id, account_id="tg9", state="saved", campaign_id=55, spec={}))
            s.commit()
        _login(c, u.id)

        async def campaigns(token):
            return []
        monkeypatch.setattr("app.yandex.direct_campaigns", campaigns)
        monkeypatch.setattr("app.yandex.metrika_counters", campaigns)
        page = c.get("/account").text
        code = page.split("?start=")[1].split('"')[0]
        assert c.get("/account").text.count(code) == 2 and "tg1" in page
        assert c.get("/account/telegram/wait").json() == {"linked": False}
        assert "Проверить подключение" not in page
        bot["updates"] = [{"message": {"text": f"/start {code}", "chat": {"id": 42, "type": "private", "username": "anna"}}}]
        assert c.get("/account/telegram/wait").json() == {"linked": True}
        assert "Подключён <b>anna" in c.get("/account").text
        assert c.get("/account/telegram/wait").json() == {"linked": True} and len(bot["sent"]) == 1
        assert bot["sent"][0][0] == 42

        async def switch(*a):
            pass
        monkeypatch.setattr(direct, "switch", switch)
        c.post(f"/plan/{p.public_id}/campaign/pause", follow_redirects=False)
        assert bot["sent"][-1] == (42, "Кампания № 55. Пауза: кампания на паузе")

        async def broken(*a):
            raise UserError("Директ не ответил.")
        monkeypatch.setattr(direct, "switch", broken)
        assert c.post(f"/plan/{p.public_id}/campaign/pause").status_code == 400
        assert "не получилось" in bot["sent"][-1][1]

        async def down(*a, **kw):
            raise UserError("Telegram не ответил.")
        monkeypatch.setattr(telegram, "call", down)
        monkeypatch.setattr(direct, "switch", switch)  # сбой Telegram не мешает паузе
        assert c.post(f"/plan/{p.public_id}/campaign/pause", follow_redirects=False).status_code == 303
        n = len(bot["sent"])
        c.post("/account/telegram/disconnect")
        with get_session() as s:
            assert not s.query(TelegramLink).filter_by(user_id=u.id).count()
        assert len(bot["sent"]) == n


def test_prefix_marks_environment(bot, monkeypatch):
    """Один бот на prod и qa: сообщения тестовой среды помечены."""
    with get_session() as s:
        u = User(yandex_id="tgp", login="tgp")
        s.add(u)
        s.flush()
        s.add(TelegramLink(user_id=u.id, chat_id=77, name="x"))
        s.commit()
    monkeypatch.setattr(telegram, "settings", dataclasses.replace(telegram.settings, telegram_prefix="[QA] "))
    import asyncio
    asyncio.run(telegram.send(u.id, "Кампания № 1."))
    assert bot["sent"] == [(77, "[QA] Кампания № 1.")]


def test_state_for_background_hint(bot, monkeypatch):
    """Подсказка «можно закрыть страницу» обещает уведомление, только если чат подключён."""
    with get_session() as s:
        u = User(yandex_id="tgs", login="tgs")
        s.add(u)
        s.commit()
    assert telegram.state(u.id) == "off"
    with get_session() as s:
        s.add(TelegramLink(user_id=u.id, chat_id=78, name="x"))
        s.commit()
    assert telegram.state(u.id) == "on"
    monkeypatch.setattr(telegram, "settings", dataclasses.replace(telegram.settings, telegram_bot_token=None))
    assert telegram.state(u.id) == "none"
