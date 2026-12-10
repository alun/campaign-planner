"""Агент (specs/agent.md, Т-2): прокси модели для Codex в поде и поды агентов пользователей.

Прокси: под ходит в модель через /agent/llm/v1 с ключом пода; приложение подставляет свой ключ модели (OPENAI_API_KEY),
пускает только AGENT_MODEL и считает токены пользователя за сутки. Ключ модели в под не попадает.
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app import mcp
from app.config import settings
from app.crypto import decrypt, encrypt
from app.db import AgentPod, AgentUsage, engine, get_session, utcnow
from app.errors import UserError
from app.web import current_user

log = logging.getLogger("shoutout.agent")
router = APIRouter()
MSK = timezone(timedelta(hours=3))


def model() -> str:
    return settings.agent_model or settings.llm_model


# --- расход токенов

def _today() -> str:
    return datetime.now(MSK).date().isoformat()


def used(user_id: int) -> int:
    with get_session() as s:
        row = s.get(AgentUsage, (user_id, _today()))
    return row.tokens if row else 0


def _spend(user_id: int, tokens: int) -> None:
    ins = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert
    stmt = ins(AgentUsage).values(user_id=user_id, day=_today(), tokens=tokens, requests=1)
    stmt = stmt.on_conflict_do_update(index_elements=["user_id", "day"],
                                      set_={"tokens": AgentUsage.tokens + tokens, "requests": AgentUsage.requests + 1})
    with get_session() as s:
        s.execute(stmt)
        s.commit()


def _tokens(usage: dict | None) -> int:
    """Все входные и выходные токены: кэшированные тоже, их стоимость ниже, но лимит — о числе запросов к модели."""
    return int((usage or {}).get("input_tokens") or 0) + int((usage or {}).get("output_tokens") or 0)


# --- прокси модели

def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "shoutout_agent"}}, status_code=status)


@router.get("/agent/llm/v1/models")
def models(request: Request):
    if not settings.agent_enabled or mcp.key_user(request, ("pod",)) is None:
        return Response(status_code=404 if not settings.agent_enabled else 401)
    return {"object": "list", "data": [{"id": model(), "object": "model", "owned_by": "shoutout"}]}


@router.post("/agent/llm/v1/responses")
async def responses(request: Request):
    if not settings.agent_enabled:
        return Response(status_code=404)
    user = mcp.key_user(request, ("pod",))
    if user is None:
        return _error(401, "Нет доступа.")
    if not settings.openai_api_key:
        return _error(503, "Языковая модель не настроена.")
    if used(user.id) >= settings.agent_user_budget:
        return _error(429, "Дневной лимит агента исчерпан. Попробуйте завтра.")
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "Неверный запрос.")
    body["model"] = model()
    headers = {"Authorization": f"Bearer {settings.openai_api_key}", "Content-Type": "application/json"}
    url = f"{settings.llm_base_url}/responses"
    client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20))
    upstream = await client.send(client.build_request("POST", url, json=body, headers=headers), stream=True)
    if not body.get("stream"):
        raw = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        try:
            _spend(user.id, _tokens(json.loads(raw).get("usage")))
        except ValueError:
            pass
        return Response(raw, status_code=upstream.status_code, media_type=upstream.headers.get("content-type"))

    async def relay():
        usage, tail = None, b""
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
                # usage приходит в событии response.completed; строки SSE могут разрезаться между кусками
                lines = (tail + chunk).split(b"\n")
                tail = lines.pop()
                for line in lines:
                    if line.startswith(b"data: ") and b'"response.completed"' in line:
                        try:
                            usage = json.loads(line[6:]).get("response", {}).get("usage")
                        except ValueError:
                            pass
        finally:
            await upstream.aclose()
            await client.aclose()
            _spend(user.id, _tokens(usage))
            log.info("agent llm user=%s tokens=%s", user.id, _tokens(usage))
    return StreamingResponse(relay(), status_code=upstream.status_code,
                             media_type=upstream.headers.get("content-type", "text/event-stream"))


# --- поды агентов

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
LABEL = "app=shoutout-agent"
READY_SECONDS = 120
POD_PORT = 8080
BUSY = "Агент ещё отвечает на прошлый вопрос. Дождитесь ответа."


def pods_on() -> bool:
    return bool(settings.agent_enabled and settings.agent_image and settings.agent_namespace and settings.agent_internal_url)


async def kube(method: str, path: str, body: dict | None = None) -> httpx.Response:
    """Запрос к API Kubernetes от сервисного аккаунта пода web (права — только в namespace агентов)."""
    host = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
    headers = {"Authorization": f"Bearer {(SA / 'token').read_text().strip()}"}
    async with httpx.AsyncClient(verify=str(SA / "ca.crt"), timeout=20) as c:
        return await c.request(method, host + path, json=body, headers=headers)


def _ns() -> str:
    return f"/api/v1/namespaces/{settings.agent_namespace}"


def pod_name(user_id: int) -> str:
    return f"agent-{user_id}"


def manifest(user_id: int) -> dict:
    """Под без токена Kubernetes, без root и с файловой системой только для чтения, кроме рабочих папок.
    Сеть ограничивает NetworkPolicy namespace агентов: вход только от web, выход только в web (MCP и прокси модели)."""
    name = pod_name(user_id)
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "labels": {"app": "shoutout-agent", "shoutout/user": str(user_id)}},
        "spec": {
            "automountServiceAccountToken": False, "enableServiceLinks": False, "restartPolicy": "Never",
            "imagePullSecrets": [{"name": "regcred"}],
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "agent", "image": settings.agent_image,
                "env": [{"name": "AGENT_KEY", "valueFrom": {"secretKeyRef": {"name": name, "key": "AGENT_KEY"}}},
                        {"name": "SHOUTOUT_URL", "value": settings.agent_internal_url},
                        {"name": "AGENT_MODEL", "value": model()}],
                "ports": [{"containerPort": POD_PORT}],
                "readinessProbe": {"httpGet": {"path": "/healthz", "port": POD_PORT}, "periodSeconds": 2},
                "resources": {"requests": {"cpu": "50m", "memory": "192Mi"}, "limits": {"memory": "768Mi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "home", "mountPath": "/home/agent"}, {"name": "tmp", "mountPath": "/tmp"}],
            }],
            "volumes": [{"name": "home", "emptyDir": {"sizeLimit": "256Mi"}}, {"name": "tmp", "emptyDir": {"sizeLimit": "256Mi"}}],
        },
    }


def _ready(pod: dict) -> str | None:
    st = pod.get("status") or {}
    if st.get("phase") != "Running" or pod.get("metadata", {}).get("deletionTimestamp"):
        return None
    ok = any(c.get("type") == "Ready" and c.get("status") == "True" for c in st.get("conditions") or [])
    return st.get("podIP") if ok else None


async def _create(user_id: int) -> None:
    listed = (await kube("GET", f"{_ns()}/pods?labelSelector={LABEL}")).json().get("items") or []
    if len(listed) >= settings.agent_max_pods:
        raise UserError("Агент сейчас занят с другими пользователями. Попробуйте через несколько минут.")
    key = mcp.issue_key(user_id, "pod", days=1)
    name = pod_name(user_id)
    await kube("DELETE", f"{_ns()}/secrets/{name}")
    r = await kube("POST", f"{_ns()}/secrets", {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                                                "metadata": {"name": name, "labels": {"app": "shoutout-agent"}},
                                                "stringData": {"AGENT_KEY": key}})
    if r.status_code >= 300:
        raise RuntimeError(f"secret {r.status_code} {r.text[:300]}")
    with get_session() as s:  # запись — до пода: чистка не примет его за оставшийся после сбоя
        s.merge(AgentPod(user_id=user_id, pod=name, key_enc=encrypt(key), thread_id=None, created_at=utcnow(), active_at=utcnow()))
        s.commit()
    r = await kube("POST", f"{_ns()}/pods", manifest(user_id))
    if r.status_code >= 300:
        raise RuntimeError(f"pod {r.status_code} {r.text[:300]}")
    log.info("agent pod %s created", name)


_locks: dict[int, asyncio.Lock] = {}


async def ensure(user_id: int) -> str:
    """IP готового пода пользователя; пода нет — создаёт и ждёт готовности. Web — одна реплика, поэтому
    блокировки в памяти хватает, чтобы две реплики одного пользователя не создали под дважды."""
    async with _locks.setdefault(user_id, asyncio.Lock()):
        return await _ensure(user_id)


async def _ensure(user_id: int) -> str:
    name = pod_name(user_id)
    created = False
    for _ in range(READY_SECONDS // 2):
        r = await kube("GET", f"{_ns()}/pods/{name}")
        if r.status_code == 404:
            if created:
                raise UserError("Агент не запустился. Попробуйте ещё раз.")
            await _create(user_id)
            created = True
        elif r.status_code == 200:
            pod = r.json()
            if ip := _ready(pod):
                return ip
            if (pod.get("status") or {}).get("phase") in ("Failed", "Succeeded"):
                await stop(user_id)
                if created:
                    raise UserError("Агент не запустился. Попробуйте ещё раз.")
                continue
        else:
            raise RuntimeError(f"pod get {r.status_code}")
        await asyncio.sleep(2)
    raise UserError("Агент запускается слишком долго. Попробуйте ещё раз через минуту.")


async def stop(user_id: int) -> None:
    name = pod_name(user_id)
    await kube("DELETE", f"{_ns()}/pods/{name}?gracePeriodSeconds=0")
    await kube("DELETE", f"{_ns()}/secrets/{name}")
    mcp.revoke_keys(user_id, "pod")
    with get_session() as s:
        s.execute(delete(AgentPod).where(AgentPod.user_id == user_id))
        s.commit()
    log.info("agent pod %s stopped", name)


async def reap() -> int:
    """Удаляет поды после AGENT_IDLE_MINUTES простоя и поды, о которых нет записи (остались после сбоя)."""
    edge = utcnow() - timedelta(minutes=settings.agent_idle_minutes)
    with get_session() as s:
        rows = s.scalars(select(AgentPod)).all()
    idle = [r.user_id for r in rows if mcp._aware(r.active_at) < edge]
    for uid in idle:
        await stop(uid)
    known = {pod_name(r.user_id) for r in rows if r.user_id not in idle}
    listed = (await kube("GET", f"{_ns()}/pods?labelSelector={LABEL}")).json().get("items") or []
    for pod in listed:
        uid = (pod["metadata"].get("labels") or {}).get("shoutout/user", "")
        if pod["metadata"]["name"] not in known and uid.isdigit():
            await stop(int(uid))
    return len(idle)


def start() -> None:
    if pods_on():
        asyncio.get_running_loop().create_task(_reaper())


async def _reaper() -> None:
    while True:
        try:
            await reap()
        except Exception:
            log.exception("agent reaper failed")
        await asyncio.sleep(60)


# --- реплика

def _touch(user_id: int, **values) -> None:
    with get_session() as s:
        s.execute(update(AgentPod).where(AgentPod.user_id == user_id).values(active_at=utcnow(), **values))
        s.commit()


def event(e: dict) -> dict | None:
    """Событие Codex → событие для чата. Остальное (служебные сообщения Codex) не показываем."""
    item = e.get("item") or {}
    if e.get("type") == "item.started" and item.get("type") == "mcp_tool_call":
        return {"type": "tool", "tool": item.get("tool"), "status": "started"}
    if e.get("type") == "item.completed" and item.get("type") == "mcp_tool_call":
        out = {"type": "tool", "tool": item.get("tool"), "status": "failed" if item.get("error") else "done"}
        if item.get("tool") == "show_chart" and not item.get("error"):
            try:
                data = json.loads((item.get("result") or {}).get("content", [{}])[0].get("text", ""))
                return {**out, "chart": {"id": data["chart_id"], "url": data["url"]}}
            except (ValueError, KeyError, IndexError, TypeError):
                pass
        return out
    if e.get("type") == "item.completed" and item.get("type") == "agent_message":
        return {"type": "message", "text": item.get("text") or ""}
    if e.get("type") == "turn.completed":
        return {"type": "done", "usage": e.get("usage")}
    if e.get("type") in ("turn.failed", "error"):
        err = e.get("error") or {}
        return {"type": "error", "message": (err.get("message") if isinstance(err, dict) else None) or e.get("message")
                or "Агент не смог ответить."}
    if e.get("type") == "exit":
        return {"type": "error", "message": "Агент прервал ответ. Попробуйте ещё раз."}
    return None


async def turn(user_id: int, message: str):
    """Реплика владельца → события ответа агента."""
    ip = await ensure(user_id)
    with get_session() as s:
        row = s.get(AgentPod, user_id)
    _touch(user_id)
    async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10)) as c:
        async with c.stream("POST", f"http://{ip}:{POD_PORT}/turn", headers={"x-agent-key": decrypt(row.key_enc)},
                            json={"message": message, "thread_id": row.thread_id}) as r:
            if r.status_code == 409:
                yield {"type": "error", "message": BUSY}
                return
            if r.status_code != 200:
                yield {"type": "error", "message": "Агент не ответил. Попробуйте ещё раз."}
                return
            async for line in r.aiter_lines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "thread.started":
                    _touch(user_id, thread_id=e.get("thread_id"))
                elif e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "error":
                    log.info("agent pod %s: %s", user_id, (e["item"].get("message") or "")[:300])
                elif out := event(e):
                    _touch(user_id)
                    yield out


@router.post("/agent/turn")
async def turn_endpoint(request: Request):
    """Реплика из чата: поток NDJSON событий ответа (specs/agent.md, Т-3)."""
    user = current_user(request)
    if not mcp.enabled_for(user) or not pods_on():
        return Response(status_code=404)
    try:
        message = str((await request.json()).get("message") or "").strip()[:4000]
    except ValueError:
        message = ""
    if not message:
        return _error(400, "Пустое сообщение.")

    async def stream():
        try:
            async for e in turn(user.id, message):
                yield json.dumps(e, ensure_ascii=False) + "\n"
        except UserError as e:
            yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"
        except Exception:
            log.exception("agent turn user=%s failed", user.id)
            yield json.dumps({"type": "error", "message": "Агент не ответил. Попробуйте ещё раз."}, ensure_ascii=False) + "\n"
    return StreamingResponse(stream(), media_type="application/x-ndjson")


@router.post("/agent/new")
def new_conversation(request: Request):
    """Новый разговор: следующая реплика начнёт разговор Codex с чистого листа."""
    user = current_user(request)
    if mcp.enabled_for(user):
        with get_session() as s:
            s.execute(update(AgentPod).where(AgentPod.user_id == user.id).values(thread_id=None))
            s.commit()
    return Response(status_code=204)
