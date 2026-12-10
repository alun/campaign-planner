import dataclasses
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app import direct, mcp, reports, vk, yandex
from app.crypto import encrypt
from app.db import AdAccount, AgentKey, Business, Draft, Plan, User, VkAccount, get_session, utcnow
from app.main import app
from app.platforms import direct as yandex_direct
from tests.test_flow import _login


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(mcp, "settings", dataclasses.replace(mcp.settings, agent_enabled=True))


def _user(name: str, token: str, campaign_id: int | None = None) -> int:
    with get_session() as s:
        u = User(yandex_id=f"mcp-{name}", login=f"mcp-{name}")
        s.add(u)
        s.commit()
        s.add(AdAccount(user_id=u.id, external_id=f"mcp-{name}", login=name, access_token_enc=encrypt(token)))
        if campaign_id:
            b = Business(user_id=u.id, url=f"https://{name}.ru/", state="keywords_ready")
            s.add(b)
            s.commit()
            p = Plan(business_id=b.id, state="ready", budget=30000, days=30)
            s.add(p)
            s.commit()
            s.add(Draft(plan_id=p.id, account_id=f"mcp-{name}", state="saved", campaign_id=campaign_id,
                        spec={"start": "2026-12-01", "end": "2026-12-30"}))
        s.commit()
        return u.id


def _rpc(c, key, method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id_ is not None:
        body["id"] = id_
    return c.post("/mcp", json=body, headers={"Authorization": f"Bearer {key}"})


def _tool(c, key, name, **args) -> tuple[bool, object]:
    res = _rpc(c, key, "tools/call", {"name": name, "arguments": args}).json()["result"]
    text = res["content"][0]["text"]
    return bool(res.get("isError")), (text if res.get("isError") else json.loads(text))


def test_off_by_default():
    with TestClient(app) as c:
        uid = _user("off", "t-off")
        key = mcp.issue_key(uid)
        assert _rpc(c, key, "initialize").status_code == 404
        assert c.get("/mcp").status_code == 404
        _login(c, uid)
        assert 'id="agent"' not in c.get("/account").text
        assert c.post("/agent/key", follow_redirects=False).headers["location"] == "/"


def test_key_is_required_and_revocable(on, monkeypatch):
    with TestClient(app) as c:
        uid = _user("keys", "t-keys")
        assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
        assert _rpc(c, "shk_wrong", "ping").status_code == 401
        old = mcp.issue_key(uid)
        key = mcp.issue_key(uid)
        assert _rpc(c, old, "ping").status_code == 401  # новый ключ отменяет прежний
        assert _rpc(c, key, "ping").json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
        with get_session() as s:
            assert all(len(k.key_hash) == 64 and k.key_hash != key for k in s.query(AgentKey).filter_by(user_id=uid))
            s.execute(update(AgentKey).where(AgentKey.user_id == uid).values(expires_at=utcnow() - timedelta(minutes=1)))
            s.commit()
        assert _rpc(c, key, "ping").status_code == 401
        key = mcp.issue_key(uid)
        monkeypatch.setattr(mcp, "settings", dataclasses.replace(mcp.settings, agent_logins=frozenset({"someone-else"})))
        assert _rpc(c, key, "ping").status_code == 401
        monkeypatch.setattr(mcp, "settings", dataclasses.replace(mcp.settings, agent_logins=frozenset()))
        mcp.revoke_keys(uid)
        assert _rpc(c, key, "ping").status_code == 401


def test_protocol(on):
    with TestClient(app) as c:
        key = mcp.issue_key(_user("proto", "t-proto"))
        r = _rpc(c, key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}).json()
        assert r["result"]["protocolVersion"] == "2025-06-18" and "tools" in r["result"]["capabilities"]
        assert _rpc(c, key, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == mcp.PROTOCOLS[0]
        assert _rpc(c, key, "notifications/initialized", id_=None).status_code == 202
        tools = {t["name"]: t for t in _rpc(c, key, "tools/list").json()["result"]["tools"]}
        assert set(tools) == {"accounts", "campaigns", "direct_report", "vk_report", "spend", "metrika_goals",
                              "metrika_report", "show_chart"}
        assert all("uid" not in t["inputSchema"]["properties"] for t in tools.values())  # «чей кабинет» не передаётся
        assert tools["direct_report"]["inputSchema"]["required"] == ["date_from", "date_to", "group_by"]
        assert _rpc(c, key, "nope").json()["error"]["code"] == -32601
        assert c.get("/mcp").status_code == 405
        bad, text = _tool(c, key, "accounts", user_id=1)
        assert bad and "аргумент" in text


def test_user_sees_only_own_cabinet(on, monkeypatch):
    """Ключ A: токен A, счётчики A, кампании из сервиса — только A. Счётчик B — «нет доступа»."""
    tokens = []

    async def counters(token):
        tokens.append(token)
        return [{"id": 1 if token == "t-a" else 2, "name": "c", "site": "s"}]

    async def goals(token, counter):
        return [{"id": 9, "name": "Заявка"}]

    async def items(token, service, key, params):
        tokens.append(token)
        return [{"Id": 501, "Name": "A", "State": "ON", "Status": "ACCEPTED"},
                {"Id": 502, "Name": "B?", "State": "ON", "Status": "ACCEPTED"}]
    monkeypatch.setattr(yandex, "metrika_counters", counters)
    monkeypatch.setattr(yandex, "metrika_goals", goals)
    monkeypatch.setattr(direct, "items", items)
    with TestClient(app) as c:
        a, _ = _user("a", "t-a", campaign_id=501), _user("b", "t-b", campaign_id=502)
        key = mcp.issue_key(a)
        bad, acc = _tool(c, key, "accounts")
        assert not bad and acc["direct"]["login"] == "a" and acc["metrika_counters"][0]["id"] == 1
        assert _tool(c, key, "metrika_goals", counter_id=1) == (False, {"goals": [{"id": 9, "name": "Заявка"}]})
        bad, text = _tool(c, key, "metrika_goals", counter_id=2)
        assert bad and "Нет доступа" in text
        bad, got = _tool(c, key, "campaigns", platform="direct")
        service = {x["id"]: x["service"] for x in got["direct"]}
        assert service[501]["budget"] == 30000 and service[501]["site"] == "https://a.ru/" and service[502] is None
        assert service[501]["url"].startswith("http://localhost/plan/") and service[501]["url"].endswith("/campaign")
        assert service[501]["stats_url"] == service[501]["url"].replace("/campaign", "/stats")
        assert set(tokens) == {"t-a"}


def test_direct_report(on, monkeypatch):
    sent = []

    async def download(token, params, wait=0):
        sent.append(params)
        if len(sent) == 1:
            return None
        return httpx.Response(200, text="Date\tCampaignId\tCampaignName\tImpressions\tClicks\tCost\tConversions_9_AUTO\n"
                                        "2026-12-02\t501\tA\t100\t10\t500\t2\n2026-12-01\t501\tA\t50\t0\t0\t0\n")
    monkeypatch.setattr(reports, "download", download)
    with TestClient(app) as c:
        key = mcp.issue_key(_user("rep", "t-rep"))
        args = dict(date_from="2026-12-01", date_to="2026-12-07", group_by=["date", "campaign"], goal_ids=[9])
        assert _tool(c, key, "direct_report", **args)[1]["pending"] is True
        bad, got = _tool(c, key, "direct_report", **args)
        assert not bad and sent[0]["ReportName"] == sent[1]["ReportName"]  # повтор забирает тот же отчёт
        assert sent[1]["SelectionCriteria"]["DateFrom"] == "2026-12-01" and sent[1]["Goals"] == ["9"]
        assert [r["date"] for r in got["rows"]] == ["2026-12-01", "2026-12-02"]
        assert got["rows"][1] | {} == {"date": "2026-12-02", "campaign_id": "501", "campaign": "A", "shows": 100,
                                       "clicks": 10, "cost": 500.0, "conversions": 2, "ctr": 10.0, "cpc": 50.0, "cpa": 250.0}
        assert got["total"]["cost"] == 500.0 and got["rows"][0]["cpc"] is None
        bad, text = _tool(c, key, "direct_report", date_from="2026-12-07", date_to="2026-12-01", group_by=["date"])
        assert bad and "позже" in text


def test_chart_is_owners_only(on):
    with TestClient(app) as c:
        a, b = _user("ca", "t-ca"), _user("cb", "t-cb")
        key = mcp.issue_key(a)
        bad, got = _tool(c, key, "show_chart", title="Расход по дням", kind="line", y_unit="₽",
                         series=[{"name": "Директ", "points": [{"x": "01.12", "y": 100}, {"x": "02.12", "y": 250.5}]},
                                 {"name": "VK", "points": [{"x": "01.12", "y": 40}, {"x": "02.12", "y": 60}]}])
        assert not bad and got["url"].endswith(f"/agent/chart/{got['chart_id']}")
        _login(c, a)
        page = c.get(f"/agent/chart/{got['chart_id']}").text
        assert "Расход по дням" in page and "<polyline" in page and "Директ" in page and "250.5 ₽" in page
        _login(c, b)
        assert c.get(f"/agent/chart/{got['chart_id']}", follow_redirects=False).headers["location"] == "/"
        bad, text = _tool(c, key, "show_chart", title="x", kind="pie", series=[{"name": "a", "points": [{"x": "1", "y": 1}]}])
        assert bad


def test_key_on_account_page(on, monkeypatch):
    async def campaigns(token):
        return []

    async def counters(token):
        return []
    monkeypatch.setattr(yandex, "direct_campaigns", campaigns)
    monkeypatch.setattr(yandex, "metrika_counters", counters)
    monkeypatch.setattr("app.marking.read", lambda token: _none())
    with TestClient(app) as c:
        uid = _user("page", "t-page")
        _login(c, uid)
        assert "Выпустить ключ" in c.get("/account").text
        page = c.post("/agent/key").text
        key = page.split('<pre class="key" id="agent-key">')[1].split("<")[0]
        assert key.startswith("shk_") and "bearer_token_env_var" in page
        assert _rpc(c, key, "ping").status_code == 200
        page = c.get("/account").text
        assert key not in page and "Ключ действует до" in page  # ключ показан один раз
        c.post("/agent/key/revoke")
        assert _rpc(c, key, "ping").status_code == 401


async def _none():
    return None


def test_vk_report_and_spend(on, monkeypatch):
    """Расход VK — без НДС, как в кабинете; владельцу, который вводит бюджет с НДС, — с НДС, как и Директ."""
    async def call(method, path, sudo=None, params=None, **kw):
        assert sudo == "vkads_mcp@vk@1"
        if path == "/api/v2/ad_plans.json":
            return {"items": [{"id": 46, "name": "Маникюр", "status": "active"}, {"id": 47, "name": "Старая", "status": "deleted"}]}
        assert params["id"] == "46"
        return {"items": [{"id": 46, "rows": [
            {"date": "2026-12-09", "base": {"shows": 1000, "clicks": 20, "spent": "100.00"}},
            {"date": "2026-12-10", "base": {"shows": 0, "clicks": 0, "spent": "0"}}]}]}
    monkeypatch.setattr(vk, "call", call)
    with TestClient(app) as c:
        uid = _user("vkrep", "t-vkrep")
        with get_session() as s:
            s.add(VkAccount(user_id=uid, external_id="mcp-vk-1", status="connected", username="vkads_mcp@vk@1"))
            s.commit()
        key = mcp.issue_key(uid)
        bad, got = _tool(c, key, "vk_report", date_from="2026-12-01", date_to="2026-12-10")
        assert not bad and got["rows"] == [{"date": "2026-12-09", "shows": 1000, "clicks": 20, "cost": 100.0, "ctr": 2.0, "cpc": 5.0}]
        assert got["money"] == "рубли без НДС"
        assert _tool(c, key, "vk_report", date_from="2026-12-01", date_to="2026-12-10", campaign_ids=[47])[0]  # удалённая — нет
        with get_session() as s:
            s.execute(update(User).where(User.id == uid).values(budget_with_vat=True))
            s.commit()
        monkeypatch.setattr(yandex_direct, "account", lambda uid: None)  # только VK
        bad, got = _tool(c, key, "spend", date_from="2026-12-01", date_to="2026-12-10")
        assert not bad and got["money"] == "рубли с НДС" and got["vk"] == 122.0
        assert got["days"] == [{"date": "2026-12-09", "direct": 0, "vk": 122.0, "total": 122.0}]
