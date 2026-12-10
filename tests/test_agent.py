import asyncio
import base64
import dataclasses
import gzip
import hashlib
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app import agent, mcp
from app.db import (AgentConversation, AgentMessage, AgentPod, AgentSessionChunk, AgentUsage, User, get_session,
                    utcnow)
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
       b'{"input_tokens":300,"input_tokens_details":{"cached_tokens":200},"output_tokens":20}}}\n\n')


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
        assert sent[-1] == ("http://llm/v1/responses", "Bearer sk-real", {"model": "agent-model", "stream": True, "input": "x",
                                                                        "tools": [{"type": "web_search"}]})
        assert agent.used(uid) == 140  # 100 новых + 20 выхода + 200 из кэша с весом 0,1
        _upstream(monkeypatch, b'{"usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 100}, '
                               b'"output_tokens": 5}}', "application/json")
        assert post(pod).json()["usage"]["input_tokens"] == 1000
        assert agent.used(uid) == 140 + 900 + 5 + 10
        r = post(pod, stream=True)
        assert r.status_code == 429 and "лимит" in r.json()["error"]["message"]
        with get_session() as s:
            row = s.get(AgentUsage, (uid, agent._today()))
            assert (row.requests, row.fresh, row.cached, row.output) == (2, 1000, 300, 25)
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


def test_logout_stops_pod(on, monkeypatch):
    kube = Kube()
    monkeypatch.setattr(agent, "kube", kube)
    monkeypatch.setattr(asyncio, "sleep", _nosleep)
    with TestClient(app) as c:
        uid, other = _user("out"), _user("out-other")
        asyncio.run(agent.ensure(uid))
        asyncio.run(agent.ensure(other))
        key = kube.secrets[f"agent-{uid}"]
        _login(c, uid)
        assert c.post("/logout", follow_redirects=False).status_code == 303
        assert list(kube.pods) == [f"agent-{other}"] and f"agent-{uid}" not in kube.secrets  # чужой под не тронут
        assert mcp.key_user(_bearer(key), ("pod",)) is None
        assert c.post("/logout", follow_redirects=False).status_code == 303  # без сессии и без пода — просто выход


async def _nosleep(_):
    pass


def _bearer(key):
    return type("R", (), {"headers": {"authorization": f"Bearer {key}"}})()


def test_codex_events():
    chart = {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "show_chart", "error": None, "result": {
        "content": [{"type": "text", "text": json.dumps({"chart_id": "c1", "url": "https://x/agent/chart/c1"})}]}}}
    assert agent.event(chart) == {"type": "tool", "tool": "show_chart", "status": "done", "text": "Рисую график",
                                  "chart": {"id": "c1", "url": "https://x/agent/chart/c1"}}
    assert agent.event({"type": "item.started", "item": {"type": "mcp_tool_call", "tool": "spend"}})["text"] == "Считаю расход"
    assert agent.event({"type": "item.completed", "item": {"type": "agent_message", "text": "Привет"}}) == {
        "type": "message", "text": "Привет"}
    assert agent.event({"type": "turn.failed", "error": {"message": "лимит"}}) == {"type": "error", "message": "лимит"}
    assert agent.event({"type": "turn.started"}) is None
    search = {"type": "item.completed", "item": {"type": "web_search", "query": "site:ozhima.ru"}}
    assert agent.event(search) == {"type": "tool", "tool": "web_search", "status": "done", "text": "Ищу в интернете"}


def test_markdown_lists_after_text():
    out = agent.md("Подключены:\n- **Директ:** a\n- **VK:** b\n\nИтог:\n| A | B |\n|---|---|\n| 1 | 2 |\n1. раз\n2. два")
    assert out.count("<li>") == 4 and "<ul>" in out and "<ol>" in out and "<table>" in out


def test_markdown_is_safe():
    out = agent.md("**Итог**\n\n| Кабинет | ₽ |\n|---|---:|\n| Директ | 100 |\n\n<script>x</script> "
                   "[плохо](javascript:alert(1)) [график](https://qa/agent/chart/1)")
    assert "<strong>Итог</strong>" in out and "<table>" in out and "<script>" not in out and "&lt;script&gt;" in out
    assert 'href="#"' in out and 'href="https://qa/agent/chart/1"' in out and "javascript:" not in out.split("href")[1]


class Pod:
    """Под в памяти: файл разговора Codex только дописывается, как у настоящего; reset() — под пересоздан."""

    def __init__(self):
        self.files, self.turns, self.puts, self.n = {}, [], [], 0

    def reset(self):
        self.files = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.path == "/healthz":
            return httpx.Response(200, json={"busy": False})
        if url.path == "/session":
            thread = url.params["thread"]
            if request.method == "PUT":
                self.files[thread] = gzip.decompress(request.content)
                self.puts.append(thread)
                return httpx.Response(200, json={})
            raw = self.files.get(thread)
            if raw is None:
                return httpx.Response(404)
            off = int(url.params.get("offset", 0))
            same = 0 < off <= len(raw) and hashlib.sha256(raw[:off]).hexdigest() == url.params.get("hash")
            part = raw[off:] if same else raw
            return httpx.Response(200, json={"mode": "append" if same else "full", "path": f"sessions/2026/12/10/rollout-x-{thread}.jsonl",
                                             "size": len(raw), "hash": hashlib.sha256(raw).hexdigest(),
                                             "data": base64.b64encode(gzip.compress(part)).decode()})
        body = json.loads(request.content)
        self.turns.append(body)
        thread = body["thread_id"]
        events = []
        if thread is None or thread not in self.files:
            self.n += 1
            thread = f"0000000{self.n}-aaaa"
            self.files[thread] = b""
            events.append({"type": "thread.started", "thread_id": thread})
        line = {"type": "response_item", "text": body["message"]}
        self.files[thread] += (json.dumps(line, ensure_ascii=False) + "\n").encode()
        if "сожми" in body["message"]:
            self.files[thread] += (json.dumps({"type": "compacted", "payload": {"message": "Вводная.\n## Контекст\nпекарня"}},
                                              ensure_ascii=False) + "\n").encode()
        events += [{"type": "turn.started"},
                   {"type": "item.started", "item": {"type": "mcp_tool_call", "tool": "show_chart"}},
                   {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "show_chart", "error": None, "result": {
                       "content": [{"type": "text", "text": json.dumps({"chart_id": "ch1", "url": "u"})}]}}},
                   {"type": "item.completed", "item": {"type": "agent_message", "text": f"Ответ на: {body['message'][-20:]}"}},
                   {"type": "turn.completed", "usage": {"input_tokens": 1}}]
        return httpx.Response(200, content="".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode())


def _chat(c, text, conversation=None):
    r = c.post("/agent/turn", json={"message": text, "conversation": conversation})
    return [json.loads(x) for x in r.text.splitlines()]


def test_chat_history_and_restore(on, monkeypatch):
    pod = Pod()
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(pod.handler), **kw))

    async def ensure(user_id):
        return "10.0.0.9"
    monkeypatch.setattr(agent, "ensure", ensure)
    with TestClient(app) as c:
        uid, other = _user("chat"), _user("chat-other")
        with get_session() as s:
            s.merge(AgentPod(user_id=uid, pod=f"agent-{uid}", key_enc=agent.encrypt("k"), created_at=utcnow(), active_at=utcnow()))
            s.commit()
        _login(c, uid)
        ev = _chat(c, "Как дела?")
        conv_id = ev[0]["id"]
        assert [e["type"] for e in ev] == ["conversation", "tool", "tool", "message", "done", "budget"] and ev[2]["chart"]["id"] == "ch1"
        conv = agent.conversation(uid, conv_id)
        assert conv.thread_id == "00000001-aaaa" and conv.title == "Как дела?" and conv.session_size == len(pod.files[conv.thread_id])
        assert [m.role for m in agent.messages(conv.id)] == ["user", "tool", "chart", "agent"]

        ev = _chat(c, "сожми разговор", conv_id)  # Codex сжал разговор: изложение сохраняется, в ленте — служебная строка
        assert ev[-2] == {"type": "note", "text": agent.COMPACTED} and ev[-1]["type"] == "budget"
        conv = agent.conversation(uid, conv_id)
        assert conv.summary == "## Контекст\nпекарня" and pod.turns[-1]["thread_id"] == "00000001-aaaa"
        with get_session() as s:
            assert len(s.scalars(select(AgentSessionChunk).where(AgentSessionChunk.conversation_id == conv.id)).all()) == 2

        saved = pod.files[conv.thread_id]
        pod.reset()  # под пересоздан: файл разговора кладётся обратно целиком, разговор Codex тот же
        _chat(c, "и что дальше?", conv_id)
        assert pod.puts == ["00000001-aaaa"] and pod.turns[-1]["thread_id"] == "00000001-aaaa"
        assert pod.files[conv.thread_id].startswith(saved)

        page = c.get(f"/agent?c={conv_id}").text
        assert "Как дела?" in page and "Ответ на:" in page and "Удалить разговор" in page and "ИИ-ассистент" in page
        r = c.get("/agent", follow_redirects=False)  # вход в чат — последний разговор
        assert r.status_code == 303 and r.headers["location"] == f"/agent?c={conv_id}"
        assert "Ответ на:" not in c.get("/agent?new=1").text
        _login(c, other)  # чужой разговор не открывается
        page = c.get(f"/agent?c={conv_id}").text
        assert "Как дела?" not in page and "Удалить разговор" not in page
        assert c.post(f"/agent/c/{conv_id}/delete", follow_redirects=False).status_code == 303
        assert agent.conversation(uid, conv_id) is not None
        _login(c, uid)
        c.post(f"/agent/c/{conv_id}/delete")
        assert agent.conversation(uid, conv_id) is None


def test_chat_continues_from_summary_when_file_is_lost(on, monkeypatch):
    pod = Pod()
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(pod.handler), **kw))

    async def ensure(user_id):
        return "10.0.0.9"
    monkeypatch.setattr(agent, "ensure", ensure)
    with TestClient(app) as c:
        uid = _user("seed")
        with get_session() as s:
            s.merge(AgentPod(user_id=uid, pod=f"agent-{uid}", key_enc=agent.encrypt("k"), created_at=utcnow(), active_at=utcnow()))
            s.commit()
        _login(c, uid)
        conv_id = _chat(c, "Мой бизнес — пекарня")[0]["id"]
        _chat(c, "сожми", conv_id)
        _chat(c, "после сжатия", conv_id)
        conv = agent.conversation(uid, conv_id)
        with get_session() as s:  # сохранённый файл испорчен (или не подходит новой версии Codex)
            s.execute(update(AgentSessionChunk).where(AgentSessionChunk.conversation_id == conv.id).values(data=gzip.compress(b"x")))
            s.commit()
        pod.reset()
        _chat(c, "Что с бюджетом?", conv_id)
        sent = pod.turns[-1]
        assert sent["thread_id"] is None and "## Контекст\nпекарня" in sent["message"] and "после сжатия" in sent["message"]
        assert "Мой бизнес — пекарня" not in sent["message"]  # до изложения — только изложение
        assert sent["message"].endswith("Что с бюджетом?")
        conv = agent.conversation(uid, conv_id)
        assert conv.thread_id == "00000002-aaaa" and conv.session_size == len(pod.files["00000002-aaaa"])


def test_old_conversations_are_forgotten(on):
    with TestClient(app):
        uid = _user("old")
        with get_session() as s:
            old = AgentConversation(user_id=uid, title="old", updated_at=utcnow() - timedelta(days=91))
            new = AgentConversation(user_id=uid, title="new")
            s.add_all([old, new])
            s.commit()
            s.add(AgentMessage(conversation_id=old.id, role="user", text="x"))
            s.commit()
        assert agent.forget_old() >= 1
        assert [x.title for x in agent.conversations(uid)] == ["new"]


def test_budget_battery(on, monkeypatch):
    with TestClient(app) as c:
        uid = _user("battery")
        _login(c, uid)
        assert agent.budget(uid) == {"used": 0, "limit": 1000, "left": 1000, "percent": 100, "turns": None}
        page = c.get("/agent").text
        assert 'id="battery"' in page and "100%" in page and 'id="over" hidden' in page
        agent._spend(uid, {"input_tokens": 300})
        with get_session() as s:
            conv = AgentConversation(user_id=uid, title="t")
            s.add(conv)
            s.commit()
            s.add_all([AgentMessage(conversation_id=conv.id, role="user", text="a"),
                       AgentMessage(conversation_id=conv.id, role="user", text="b")])
            s.commit()
        assert agent.budget(uid) == {"used": 300, "limit": 1000, "left": 700, "percent": 70, "turns": 4}  # по 150 на вопрос
        agent._spend(uid, {"input_tokens": 800})  # реплика вышла за лимит: остаток 0, не минус
        b = agent.budget(uid)
        assert (b["left"], b["percent"]) == (0, 0)
        page = c.get("/agent").text
        assert 'id="over" hidden' not in page and agent.LIMIT_OVER in page
        called = []
        monkeypatch.setattr(agent, "turn", lambda *a: called.append(a))
        lines = [json.loads(x) for x in c.post("/agent/turn", json={"message": "ещё"}).text.splitlines()]
        assert lines[0] == {"type": "error", "message": agent.LIMIT_OVER} and lines[1]["type"] == "budget"
        assert not called and agent.conversations(uid)[0].title == "t"  # под не будим, разговор не создаём


def test_turns_of_one_user_queue(on, monkeypatch):
    """Две реплики одного пользователя в разных разговорах: вторая ждёт очереди, под ни разу не получает две сразу."""
    state = {"now": 0, "max": 0, "turns": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"busy": False})
        if request.url.path == "/session":
            return httpx.Response(404)
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        await asyncio.sleep(0.05)
        state["now"] -= 1
        state["turns"] += 1
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "ок"}}, {"type": "turn.completed", "usage": {}}]
        return httpx.Response(200, content="".join(json.dumps(e) + "\n" for e in events).encode())
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def ensure(user_id):
        return "10.0.0.9"
    monkeypatch.setattr(agent, "ensure", ensure)
    with TestClient(app):
        uid = _user("queue")
        with get_session() as s:
            s.merge(AgentPod(user_id=uid, pod=f"agent-{uid}", key_enc=agent.encrypt("k"), created_at=utcnow(), active_at=utcnow()))
            convs = [AgentConversation(user_id=uid, title=f"р{i}") for i in range(2)]
            s.add_all(convs)
            s.commit()
            ids = [c.id for c in convs]

        async def run(conv_id, text):
            return [e async for e in agent.turn(uid, conv_id, text)]

        async def both():
            return await asyncio.gather(run(ids[0], "первый"), run(ids[1], "второй"))
        first, second = asyncio.run(both())
    assert state == {"now": 0, "max": 1, "turns": 2}
    assert [e["type"] for e in first] == ["message", "done"]
    assert [e["type"] for e in second] == ["queued", "message", "done"] and second[0]["text"] == agent.QUEUED
    assert [m.role for m in agent.messages(ids[1])] == ["user", "agent"]  # реплика в ленте сразу, ещё до очереди


def test_service_campaign_numbers_become_links():
    known = {"717284637": "https://s/plan/a/campaign", "46503900": "https://s/plan/b/campaign"}
    out = agent.md("- Директ, [кампания 717284637](https://s/plan/a/campaign): 1\n- VK, кампания 46503900: 1\n"
                   "- чужая 99999999, сумма 1717284637 ₽, `46503900`", known)
    assert out.count('href="https://s/plan/a/campaign"') == 1  # уже ссылка — вторую не ставим
    assert 'href="https://s/plan/b/campaign">46503900</a>' in out and out.count("plan/b") == 2  # и в тексте, и в коде
    assert "99999999</" not in out and "1717284637" in out and "plan/a/campaign\">1717284637" not in out


def test_turn_waits_while_pod_finishes_orphaned_turn(on, monkeypatch):
    """Под дорабатывает реплику, которую web уже не ждёт (перезапуск web): новая реплика ждёт, а не получает «занят»."""
    busy = [True, True]
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True, "busy": busy.pop(0) if busy else False})
        if request.url.path == "/session":
            return httpx.Response(404)
        seen.append(len(busy))
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "ок"}}, {"type": "turn.completed", "usage": {}}]
        return httpx.Response(200, content="".join(json.dumps(e) + "\n" for e in events).encode())
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(agent, "BUSY_POLL", 0)

    async def ensure(user_id):
        return "10.0.0.9"
    monkeypatch.setattr(agent, "ensure", ensure)
    with TestClient(app):
        uid = _user("orphan")
        with get_session() as s:
            s.merge(AgentPod(user_id=uid, pod=f"agent-{uid}", key_enc=agent.encrypt("k"), created_at=utcnow(), active_at=utcnow()))
            conv = AgentConversation(user_id=uid, title="р")
            s.add(conv)
            s.commit()
            cid = conv.id

        async def run():
            return [e async for e in agent.turn(uid, cid, "вопрос")]
        got = asyncio.run(run())
    assert [e["type"] for e in got] == ["queued", "message", "done"] and seen == [0]  # реплика ушла, когда под освободился


def test_lost_question_is_resent(on, monkeypatch):
    """Вопрос, который под отклонил (в ленте только ошибка после него), уходит агенту вместе со следующей репликой."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"busy": False})
        if request.url.path == "/session":
            return httpx.Response(404)
        sent.append(json.loads(request.content)["message"])
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "ок"}}, {"type": "turn.completed", "usage": {}}]
        return httpx.Response(200, content="".join(json.dumps(e) + "\n" for e in events).encode())
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def ensure(user_id):
        return "10.0.0.9"
    monkeypatch.setattr(agent, "ensure", ensure)
    with TestClient(app):
        uid = _user("lost")
        with get_session() as s:
            s.merge(AgentPod(user_id=uid, pod=f"agent-{uid}", key_enc=agent.encrypt("k"), created_at=utcnow(), active_at=utcnow()))
            conv = AgentConversation(user_id=uid, title="р")
            s.add(conv)
            s.commit()
            s.add_all([AgentMessage(conversation_id=conv.id, role="user", text="Какие запросы дали расход?"),
                       AgentMessage(conversation_id=conv.id, role="error", text=agent.BUSY)])
            s.commit()
            cid = conv.id

        async def run(text):
            return [e async for e in agent.turn(uid, cid, text)]
        asyncio.run(run("жду"))
        asyncio.run(run("спасибо"))
    assert "Какие запросы дали расход?" in sent[0] and sent[0].endswith("Новая реплика:\nжду")
    assert sent[1] == "спасибо"  # дошедшее второй раз не повторяется
