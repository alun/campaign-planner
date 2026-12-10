import asyncio
import dataclasses
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app import agent, mcp
from app.db import AgentPod, AgentUsage, User, get_session, utcnow
from app.errors import UserError
from app.main import app
from tests.test_flow import _login


@pytest.fixture
def on(monkeypatch):
    s = dataclasses.replace(mcp.settings, agent_enabled=True, openai_api_key="sk-real", llm_base_url="http://llm/v1",
                            agent_model="agent-model", agent_image="img", agent_namespace="agents",
                            agent_internal_url="http://web.qa", agent_max_pods=2, agent_user_budget=1000)
    monkeypatch.setattr(mcp, "settings", s)
    monkeypatch.setattr(agent, "settings", s)
    monkeypatch.setattr(agent, "start", lambda: None)  # без фоновой чистки подов: её вызывают в тесте явно
    return s


def _user(name: str) -> int:
    with get_session() as s:
        u = User(yandex_id=f"agent-{name}", login=f"agent-{name}")
        s.add(u)
        s.commit()
        return u.id


def _upstream(monkeypatch, body: bytes, ctype="text/event-stream"):
    sent = []

    async def send(self, request, stream=False):
        sent.append((str(request.url), request.headers["authorization"], json.loads(request.content)))
        return httpx.Response(200, content=body, headers={"content-type": ctype})
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return sent


SSE = (b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
       b'event: response.completed\ndata: {"type":"response.completed","response":{"usage":'
       b'{"input_tokens":300,"output_tokens":20}}}\n\n')


def test_llm_proxy(on, monkeypatch):
    sent = _upstream(monkeypatch, SSE)
    with TestClient(app) as c:
        uid = _user("llm")
        pod, own = mcp.issue_key(uid, "pod"), mcp.issue_key(uid)
        post = lambda key, **body: c.post("/agent/llm/v1/responses", json={"model": "gpt-5", **body},  # noqa: E731
                                          headers={"Authorization": f"Bearer {key}"})
        assert post(own, stream=True).status_code == 401  # ключ владельца даёт только MCP, не модель
        r = post(pod, stream=True, input="x")
        assert r.status_code == 200 and b"response.completed" in r.content
        assert sent[-1] == ("http://llm/v1/responses", "Bearer sk-real", {"model": "agent-model", "stream": True, "input": "x"})
        assert agent.used(uid) == 320
        _upstream(monkeypatch, b'{"usage": {"input_tokens": 700, "output_tokens": 5}}', "application/json")
        assert post(pod).json()["usage"]["input_tokens"] == 700
        assert agent.used(uid) == 1025
        r = post(pod, stream=True)
        assert r.status_code == 429 and "лимит" in r.json()["error"]["message"]
        with get_session() as s:
            assert s.get(AgentUsage, (uid, agent._today())).requests == 2
        assert c.get("/agent/llm/v1/models", headers={"Authorization": f"Bearer {pod}"}).json()["data"][0]["id"] == "agent-model"


def test_llm_proxy_off(monkeypatch):
    with TestClient(app) as c:
        key = mcp.issue_key(_user("llm-off"), "pod")
        assert c.post("/agent/llm/v1/responses", json={}, headers={"Authorization": f"Bearer {key}"}).status_code == 404


def test_pod_is_locked_down(on):
    m = agent.manifest(7)
    spec, box = m["spec"], m["spec"]["containers"][0]
    assert spec["automountServiceAccountToken"] is False and spec["securityContext"]["runAsNonRoot"]
    assert box["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                      "capabilities": {"drop": ["ALL"]}}
    env = {e["name"]: e for e in box["env"]}
    assert set(env) == {"AGENT_KEY", "SHOUTOUT_URL", "AGENT_MODEL"}  # ни токенов кабинетов, ни ключа модели
    assert env["AGENT_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "agent-7"
    assert m["metadata"]["labels"] == {"app": "shoutout-agent", "shoutout/user": "7"}


class Kube:
    """Кластер в памяти: поды становятся готовыми со второго опроса."""

    def __init__(self):
        self.pods, self.secrets, self.calls = {}, {}, []

    async def __call__(self, method, path, body=None):
        self.calls.append((method, path.split("?")[0]))
        name = path.split("?")[0].rsplit("/", 1)[-1]
        if path.endswith("/secrets") and method == "POST":
            self.secrets[body["metadata"]["name"]] = body["stringData"]["AGENT_KEY"]
            return httpx.Response(201, json={})
        if path.endswith("/pods") and method == "POST":
            self.pods[body["metadata"]["name"]] = {"metadata": body["metadata"], "status": {"phase": "Pending"}}
            return httpx.Response(201, json={})
        if "/pods?" in path:
            return httpx.Response(200, json={"items": list(self.pods.values())})
        store = self.pods if "/pods/" in path else self.secrets
        if method == "DELETE":
            return httpx.Response(200 if store.pop(name, None) is not None else 404, json={})
        if name not in store:
            return httpx.Response(404, json={})
        pod = store[name]
        if pod["status"]["phase"] == "Pending":
            pod["status"] = {"phase": "Running", "podIP": "10.0.0.9", "conditions": [{"type": "Ready", "status": "True"}]}
            return httpx.Response(200, json={**pod, "status": {"phase": "Pending"}})
        return httpx.Response(200, json=pod)


def test_pod_lifecycle(on, monkeypatch):
    kube = Kube()
    monkeypatch.setattr(agent, "kube", kube)
    monkeypatch.setattr(asyncio, "sleep", _nosleep)
    with TestClient(app):
        a, b, c = _user("pa"), _user("pb"), _user("pc")
        assert asyncio.run(agent.ensure(a)) == "10.0.0.9"
        key = kube.secrets["agent-" + str(a)]
        with get_session() as s:
            row = s.get(AgentPod, a)
        assert row.pod == f"agent-{a}" and agent.decrypt(row.key_enc) == key
        assert asyncio.run(agent.ensure(a)) == "10.0.0.9" and list(kube.pods) == [f"agent-{a}"]  # второй раз не создаёт
        asyncio.run(agent.ensure(b))
        with pytest.raises(UserError, match="занят"):  # AGENT_MAX_PODS=2
            asyncio.run(agent.ensure(c))
        kube.pods["agent-999"] = {"metadata": {"name": "agent-999", "labels": {"shoutout/user": "999"}}, "status": {}}
        with get_session() as s:
            s.execute(update(AgentPod).where(AgentPod.user_id == a).values(active_at=utcnow() - timedelta(minutes=31)))
            s.commit()
        assert asyncio.run(agent.reap()) == 1
        assert list(kube.pods) == [f"agent-{b}"]  # простаивающий и оставшийся без записи удалены
        assert f"agent-{a}" not in kube.secrets
        with get_session() as s:
            assert s.get(AgentPod, a) is None
        assert mcp.key_user(_bearer(key), ("pod",)) is None  # ключ удалённого пода больше не действует


async def _nosleep(_):
    pass


def _bearer(key):
    return type("R", (), {"headers": {"authorization": f"Bearer {key}"}})()


def test_codex_events():
    chart = {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "show_chart", "error": None, "result": {
        "content": [{"type": "text", "text": json.dumps({"chart_id": "c1", "url": "https://x/agent/chart/c1"})}]}}}
    assert agent.event(chart) == {"type": "tool", "tool": "show_chart", "status": "done",
                                  "chart": {"id": "c1", "url": "https://x/agent/chart/c1"}}
    assert agent.event({"type": "item.started", "item": {"type": "mcp_tool_call", "tool": "spend"}})["status"] == "started"
    assert agent.event({"type": "item.completed", "item": {"type": "agent_message", "text": "Привет"}}) == {
        "type": "message", "text": "Привет"}
    assert agent.event({"type": "turn.failed", "error": {"message": "лимит"}}) == {"type": "error", "message": "лимит"}
    assert agent.event({"type": "turn.started"}) is None


def test_turn_endpoint(on, monkeypatch):
    async def turn(user_id, message):
        yield {"type": "message", "text": f"{user_id}:{message}"}
        raise UserError("сбой")
    monkeypatch.setattr(agent, "turn", turn)
    with TestClient(app) as c:
        uid = _user("turn")
        assert c.post("/agent/turn", json={"message": "x"}).status_code == 404  # без входа
        _login(c, uid)
        lines = [json.loads(x) for x in c.post("/agent/turn", json={"message": " сводка "}).text.splitlines()]
        assert lines == [{"type": "message", "text": f"{uid}:сводка"}, {"type": "error", "message": "сбой"}]
        monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, agent_image=None))
        assert c.post("/agent/turn", json={"message": "x"}).status_code == 404
