"""ИИ-ассистент (specs/agent.md, Т-2): прокси модели для Codex в поде и поды агентов пользователей.

Прокси: под ходит в модель через /agent/llm/v1 с ключом пода; приложение подставляет свой ключ модели (OPENAI_API_KEY),
пускает только AGENT_MODEL и считает токены пользователя за сутки. Ключ модели в под не попадает.
"""

import asyncio
import base64
import gzip
import hashlib
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import markdown
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app import agent_edits as edits
from app import mcp
from app.config import settings
from app.crypto import decrypt, encrypt
from app.db import (AgentConversation, AgentMessage, AgentPod, AgentSessionChunk, AgentUsage, engine, get_session,
                    utcnow)
from app.errors import UserError
from app.web import current_user, render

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


LIMIT_OVER = "Дневной лимит ИИ-ассистента исчерпан. Он обновится в 00:00 по Москве."


def budget(user_id: int) -> dict:
    """Остаток дневного лимита для батарейки: процент и примерное число вопросов по среднему расходу реплики."""
    limit = settings.agent_user_budget
    spent = used(user_id)
    left = max(limit - spent, 0)
    today = datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    week = (today - timedelta(days=6)).date().isoformat()
    with get_session() as s:
        def turns(since: datetime) -> int:
            return s.scalar(select(func.count()).select_from(AgentMessage)
                            .join(AgentConversation, AgentMessage.conversation_id == AgentConversation.id)
                            .where(AgentConversation.user_id == user_id, AgentMessage.role == "user",
                                   AgentMessage.created_at >= since.astimezone(timezone.utc))) or 0
        n, tokens = turns(today), spent
        if not n:  # сегодня ещё не спрашивали — средний расход за неделю
            n = turns(today - timedelta(days=6))
            tokens = s.scalar(select(func.coalesce(func.sum(AgentUsage.tokens), 0))
                              .where(AgentUsage.user_id == user_id, AgentUsage.day >= week)) or 0
    per_turn = tokens / n if n and tokens else None
    return {"used": spent, "limit": limit, "left": left, "percent": round(100 * left / limit) if limit else 0,
            "turns": int(left // per_turn) if per_turn else None}


CACHED_WEIGHT = 0.1  # кэшированный вход у моделей OpenAI стоит десятую часть обычного


def _spend(user_id: int, usage: dict | None) -> int:
    """Записывает расход запроса к модели; возвращает, сколько он занял от лимита."""
    n = _counts(usage)
    tokens = _tokens(usage)
    ins = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert
    stmt = ins(AgentUsage).values(user_id=user_id, day=_today(), tokens=tokens, requests=1, **n)
    stmt = stmt.on_conflict_do_update(index_elements=["user_id", "day"], set_={
        "tokens": AgentUsage.tokens + tokens, "requests": AgentUsage.requests + 1,
        **{k: getattr(AgentUsage, k) + v for k, v in n.items()}})
    with get_session() as s:
        s.execute(stmt)
        s.commit()
    return tokens


def _counts(usage: dict | None) -> dict:
    """Новый вход, кэшированный вход и выход. input_tokens в Responses API включает кэшированные."""
    u = usage or {}
    total = int(u.get("input_tokens") or 0)
    cached = min(int((u.get("input_tokens_details") or {}).get("cached_tokens") or 0), total)
    return {"fresh": total - cached, "cached": cached, "output": int(u.get("output_tokens") or 0)}


def _tokens(usage: dict | None) -> int:
    """Сколько запрос занял от лимита — по цене: кэшированный вход с весом CACHED_WEIGHT, новый вход и выход целиком.
    Codex на каждом шаге заново шлёт весь разговор, и бо́льшая часть входа приходит из кэша."""
    n = _counts(usage)
    return n["fresh"] + n["output"] + round(n["cached"] * CACHED_WEIGHT)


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
        return _error(429, "Дневной лимит ИИ-ассистента исчерпан. Попробуйте завтра.")
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "Неверный запрос.")
    body["model"] = model()
    # веб-поиск OpenAI: Codex со своим провайдером его модели не передаёт (не знает, что модель умеет искать),
    # свои инструменты Codex шлёт во входе (additional_tools), поле tools свободно
    body["tools"] = [t for t in body.get("tools") or [] if t.get("type") != "web_search"] + [{"type": "web_search"}]
    headers = {"Authorization": f"Bearer {settings.openai_api_key}", "Content-Type": "application/json"}
    url = f"{settings.llm_base_url}/responses"
    client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20))
    upstream = await client.send(client.build_request("POST", url, json=body, headers=headers), stream=True)
    if not body.get("stream"):
        raw = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        try:
            _spend(user.id, json.loads(raw).get("usage"))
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
            log.info("agent llm user=%s tokens=%s %s", user.id, _spend(user.id, usage), _counts(usage))
    return StreamingResponse(relay(), status_code=upstream.status_code,
                             media_type=upstream.headers.get("content-type", "text/event-stream"))


# --- поды агентов

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
LABEL = "app=shoutout-agent"
READY_SECONDS = 120
POD_PORT = 8080
BUSY = "ИИ-ассистент ещё отвечает на прошлый вопрос. Дождитесь ответа."
QUEUED = "ИИ-ассистент отвечает в другом разговоре — вопрос в очереди и уйдёт сам."
# реплики одного пользователя идут в его под по очереди: под отвечает на одну за раз (web — один процесс)
_turns: dict[int, asyncio.Lock] = {}
BUSY_POLL = 2
BUSY_WAIT = 660  # дольше предела реплики в поде (TURN_SECONDS = 600): дольше под занят не бывает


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
                "resources": {"requests": {"cpu": "50m", "memory": "256Mi"}, "limits": {"memory": "768Mi"}},  # пик ~235 МБ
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
        raise UserError("ИИ-ассистент сейчас занят с другими пользователями. Попробуйте через несколько минут.")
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
                raise UserError("ИИ-ассистент не запустился. Попробуйте ещё раз.")
            await _create(user_id)
            created = True
        elif r.status_code == 200:
            pod = r.json()
            if ip := _ready(pod):
                return ip
            if (pod.get("status") or {}).get("phase") in ("Failed", "Succeeded"):
                await stop(user_id)
                if created:
                    raise UserError("ИИ-ассистент не запустился. Попробуйте ещё раз.")
                continue
        else:
            raise RuntimeError(f"pod get {r.status_code}")
        await asyncio.sleep(2)
    raise UserError("ИИ-ассистент запускается слишком долго. Попробуйте ещё раз через минуту.")


async def stop(user_id: int) -> None:
    name = pod_name(user_id)
    await kube("DELETE", f"{_ns()}/pods/{name}?gracePeriodSeconds=0")
    await kube("DELETE", f"{_ns()}/secrets/{name}")
    mcp.revoke_keys(user_id, "pod")
    with get_session() as s:
        s.execute(delete(AgentPod).where(AgentPod.user_id == user_id))
        s.commit()
    log.info("agent pod %s stopped", name)


async def logout(user_id: int) -> None:
    """Владелец вышел из сервиса: его под и ключ пода больше не нужны — удаляем сразу, не дожидаясь простоя."""
    if not pods_on():
        return
    with get_session() as s:
        if s.get(AgentPod, user_id) is None:
            return
    try:
        await stop(user_id)
    except Exception:
        log.exception("agent pod of user %s not stopped on logout; the reaper will remove it", user_id)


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
            forget_old()
        except Exception:
            log.exception("agent reaper failed")
        await asyncio.sleep(60)


# --- разговоры и реплика

def _touch(user_id: int) -> None:
    """Под жив, пока к нему обращаются: от active_at считается простой."""
    with get_session() as s:
        s.execute(update(AgentPod).where(AgentPod.user_id == user_id).values(active_at=utcnow()))
        s.commit()


TOOLS = {"accounts": "Смотрю подключённые кабинеты", "campaigns": "Смотрю кампании", "direct_report": "Собираю отчёт Директа",
         "vk_report": "Собираю статистику VK", "spend": "Считаю расход", "metrika_goals": "Смотрю цели Метрики",
         "metrika_report": "Собираю отчёт Метрики", "show_chart": "Рисую график", "propose_change": "Готовлю предложение правки",
         "web_search": "Ищу в интернете"}
COMPACTED = "ИИ-ассистент сократил старую часть разговора, чтобы уместить её в память модели."


def links(user_id: int) -> dict[str, str]:
    """Номер кампании, созданной через сервис → её страница в сервисе: такие номера в ответе становятся ссылками."""
    return {str(cid): v["url"] for (_, cid), v in mcp._service_campaigns(user_id).items()}


def _linked(html_: str, known: dict[str, str]) -> str:
    """Номера кампаний сервиса в тексте ответа — ссылки; внутри готовых ссылок и тегов не трогаем."""
    if not known:
        return html_
    pattern = re.compile(r"(?<![\w/.=-])(" + "|".join(map(re.escape, known)) + r")(?![\w/])")
    parts = re.split(r"(<a\b.*?</a>|<[^>]+>)", html_, flags=re.S)
    return "".join(x if i % 2 else pattern.sub(lambda m: f'<a href="{known[m[1]]}">{m[1]}</a>', x) for i, x in enumerate(parts))


def md(text: str, known: dict[str, str] | None = None) -> str:
    """Markdown ответа агента → HTML. Свой HTML модели не пропускаем: экранируем до разметки; ссылки — только http(s)."""
    text = re.sub(r"(?<=\d) (?=\d{3}(?!\d))", "\u00a0", text)  # 8 830 ₽ не разрывается между разрядами
    # модель ставит список или таблицу сразу после строки текста; Markdown без пустой строки склеил бы их в абзац
    text = re.sub(r"(?m)^(?![ \t]*(?:[-*+] |\d+[.)] |\|))(.*\S.*)\n(?=[ \t]*(?:[-*+] |\d+[.)] |\|))", r"\1\n\n", text)
    text = re.sub(r"(?m)^(\|.*)\n(?=[ \t]*[^|\s])", r"\1\n\n", text)  # и текст сразу после таблицы
    out = markdown.markdown(html.escape(text, quote=False), extensions=["tables", "sane_lists"])
    out = _linked(out, known or {})
    return re.sub(r'<a href="(?!https?://)[^"]*"', '<a href="#"', out).replace("<a href=", '<a target="_blank" rel="noopener" href=')


def conversations(user_id: int) -> list[AgentConversation]:
    with get_session() as s:
        return s.scalars(select(AgentConversation).where(AgentConversation.user_id == user_id)
                         .order_by(AgentConversation.updated_at.desc()).limit(50)).all()


def conversation(user_id: int, public_id: str | None) -> AgentConversation | None:
    if not public_id:
        return None
    with get_session() as s:
        return s.scalar(select(AgentConversation).where(AgentConversation.public_id == public_id,
                                                        AgentConversation.user_id == user_id))


def messages(conv_id: int) -> list[AgentMessage]:
    with get_session() as s:
        return s.scalars(select(AgentMessage).where(AgentMessage.conversation_id == conv_id).order_by(AgentMessage.id)).all()


def _add(conv_id: int, role: str, text: str, data: dict | None = None) -> None:
    with get_session() as s:
        s.add(AgentMessage(conversation_id=conv_id, role=role, text=text, data=data))
        s.execute(update(AgentConversation).where(AgentConversation.id == conv_id).values(updated_at=utcnow()))
        s.commit()


def _set(conv_id: int, **values) -> None:
    with get_session() as s:
        s.execute(update(AgentConversation).where(AgentConversation.id == conv_id).values(**values))
        s.commit()


def remove(conv_id: int) -> None:
    with get_session() as s:
        for model_ in (AgentSessionChunk, AgentMessage):
            s.execute(delete(model_).where(model_.conversation_id == conv_id))
        s.execute(delete(AgentConversation).where(AgentConversation.id == conv_id))
        s.commit()


def forget_old() -> int:
    """Разговоры старше AGENT_HISTORY_DAYS по последнему сообщению удаляются вместе с лентой и файлом Codex."""
    edge = utcnow() - timedelta(days=settings.agent_history_days)
    with get_session() as s:
        ids = s.scalars(select(AgentConversation.id).where(AgentConversation.updated_at < edge)).all()
    for i in ids:
        remove(i)
    return len(ids)


def _summary(raw: bytes) -> str | None:
    """Последнее изложение из строк файла разговора Codex (запись compacted), без вводной фразы Codex."""
    found = None
    for line in raw.splitlines():
        if b'"compacted"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "compacted" and (e.get("payload") or {}).get("message"):
            msg = e["payload"]["message"]
            found = msg[msg.index("##"):] if "##" in msg else msg
    return found


async def _pod(c: httpx.AsyncClient, ip: str, key: str, method: str, path: str, **kw) -> httpx.Response:
    return await c.request(method, f"http://{ip}:{POD_PORT}{path}", headers={"x-agent-key": key}, **kw)


async def _restore(c, ip: str, key: str, conv: AgentConversation) -> bool:
    """Файла разговора нет в поде (под пересоздан) — кладём сохранённый. False — восстановить нечего."""
    if not conv.thread_id or not conv.session_size or not conv.session_path:
        return False
    r = await _pod(c, ip, key, "GET", "/session", params={"thread": conv.thread_id, "offset": conv.session_size,
                                                         "hash": conv.session_hash or ""})
    if r.status_code == 200:
        return True
    with get_session() as s:
        chunks = s.scalars(select(AgentSessionChunk.data).where(AgentSessionChunk.conversation_id == conv.id)
                           .order_by(AgentSessionChunk.seq)).all()
    raw = b"".join(gzip.decompress(x) for x in chunks)
    if len(raw) != conv.session_size or hashlib.sha256(raw).hexdigest() != conv.session_hash:
        log.warning("agent conversation %s: saved session is broken", conv.id)
        return False
    r = await _pod(c, ip, key, "PUT", "/session", params={"thread": conv.thread_id, "path": conv.session_path},
                   content=gzip.compress(raw))
    log.info("agent conversation %s: session restored, %s bytes, pod answered %s", conv.id, len(raw), r.status_code)
    return r.status_code == 200


async def _save(c, ip: str, key: str, conv_id: int) -> str | None:
    """Забирает у пода новые строки файла разговора и дописывает их куском; возвращает новое изложение, если было сжатие."""
    with get_session() as s:
        conv = s.get(AgentConversation, conv_id)
    if not conv.thread_id:
        return None
    r = await _pod(c, ip, key, "GET", "/session", params={"thread": conv.thread_id, "offset": conv.session_size,
                                                         "hash": conv.session_hash or ""})
    if r.status_code != 200:
        log.warning("agent conversation %s: session not saved, pod answered %s", conv_id, r.status_code)
        return None
    got = r.json()
    raw = base64.b64decode(got["data"])
    part = gzip.decompress(raw)
    with get_session() as s:
        if got["mode"] == "full":  # начало файла не совпало с сохранённым: заменяем целиком
            s.execute(delete(AgentSessionChunk).where(AgentSessionChunk.conversation_id == conv_id))
        seq = s.scalar(select(func.coalesce(func.max(AgentSessionChunk.seq), 0))
                       .where(AgentSessionChunk.conversation_id == conv_id)) + 1
        if part:
            s.add(AgentSessionChunk(conversation_id=conv_id, seq=seq, data=raw))
        summary = _summary(part)
        values = {"session_size": got["size"], "session_hash": got["hash"], "session_path": got["path"]}
        if summary:
            values["summary"] = summary
        s.execute(update(AgentConversation).where(AgentConversation.id == conv_id).values(**values))
        s.commit()
    return summary


def _seed(conv: AgentConversation, message: str) -> str:
    """Запасной путь, когда файл разговора не восстановить: изложение и сообщения после него — первой репликой."""
    rows = [m for m in messages(conv.id) if m.role in ("user", "agent")]
    if conv.summary:
        note = next((i for i, m in reversed(list(enumerate(messages(conv.id)))) if m.role == "note"), None)
        after = [m for m in messages(conv.id)[note + 1:] if m.role in ("user", "agent")] if note is not None else rows[-20:]
        past = f"Изложение прежней части разговора:\n{conv.summary}\n\n" + "\n\n".join(
            f"{'Владелец' if m.role == 'user' else 'Ты'}: {m.text}" for m in after)
    else:
        past = "\n\n".join(f"{'Владелец' if m.role == 'user' else 'Ты'}: {m.text}" for m in rows[-20:])
    if not past.strip():
        return message
    return (f"Это продолжение разговора с владельцем; данные из прошлых ответов могли устареть — цифры бери заново "
            f"из инструментов.\n\n{past}\n\nНовая реплика владельца:\n{message}")


def event(e: dict) -> dict | None:
    """Событие Codex → событие для чата. Остальное (служебные сообщения Codex) не показываем."""
    item = e.get("item") or {}
    if e.get("type") == "item.started" and item.get("type") == "mcp_tool_call":
        return {"type": "tool", "tool": item.get("tool"), "status": "started", "text": TOOLS.get(item.get("tool"), "Работаю")}
    if e.get("type") == "item.completed" and item.get("type") == "mcp_tool_call":
        out = {"type": "tool", "tool": item.get("tool"), "status": "failed" if item.get("error") else "done",
               "text": TOOLS.get(item.get("tool"), "Работаю")}
        if item.get("tool") in ("show_chart", "propose_change") and not item.get("error"):
            try:
                data = json.loads((item.get("result") or {}).get("content", [{}])[0].get("text", ""))
                if item["tool"] == "propose_change":
                    return {**out, "proposal": str(data["proposal_id"])}
                return {**out, "chart": {"id": data["chart_id"], "url": data["url"]}}
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                pass
        return out
    if e.get("type") in ("item.started", "item.completed") and item.get("type") == "web_search":
        return {"type": "tool", "tool": "web_search", "status": "started" if e["type"] == "item.started" else "done",
                "text": TOOLS["web_search"]}
    if e.get("type") == "item.completed" and item.get("type") == "agent_message":
        return {"type": "message", "text": item.get("text") or ""}
    if e.get("type") == "turn.completed":
        return {"type": "done", "usage": e.get("usage")}
    if e.get("type") in ("turn.failed", "error"):
        err = e.get("error") or {}
        return {"type": "error", "message": (err.get("message") if isinstance(err, dict) else None) or e.get("message")
                or "ИИ-ассистент не смог ответить."}
    if e.get("type") == "exit":
        return {"type": "error", "message": "ИИ-ассистент прервал ответ. Попробуйте ещё раз."}
    return None


async def turn(user_id: int, conv_id: int, message: str | None, prompt: str | None = None):
    """Реплика владельца в разговоре → события ответа агента. Всё, что видно в чате, пишется в ленту разговора.
    message — что видно в ленте (None — реплики нет: сервис сам сообщает агенту итог правки), prompt — что получит Codex."""
    lost = _undelivered(conv_id)
    if lost and (prompt or message):
        prompt = ("Раньше владелец написал, но из-за сбоя ты этого не получил:\n" + "\n".join(f"- {x}" for x in lost)
                  + f"\n\nНовая реплика:\n{prompt or message}")
    if message is not None:
        _add(conv_id, "user", message)
    lock = _turns.setdefault(user_id, asyncio.Lock())
    if lock.locked():
        yield {"type": "queued", "text": QUEUED}
    async with lock:
        async for e in _turn(user_id, conv_id, prompt or message):
            yield e


def _undelivered(conv_id: int) -> list[str]:
    """Реплики владельца в конце ленты, после которых только ошибки: до агента они не дошли (под отказал, сбой)."""
    out = []
    for m in reversed(messages(conv_id)):
        if m.role == "user":
            out.append(m.text)
        elif m.role != "error":
            break
    return out[::-1] if any(m.role == "error" for m in messages(conv_id)[-1:]) else []


async def _busy(c: httpx.AsyncClient, ip: str) -> bool:
    """Под ещё дорабатывает реплику, которую web уже не ждёт (перезапуск web, закрытая вкладка)."""
    try:
        return bool((await c.get(f"http://{ip}:{POD_PORT}/healthz")).json().get("busy"))
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


async def _turn(user_id: int, conv_id: int, message: str):
    ip = await ensure(user_id)
    with get_session() as s:
        key = decrypt(s.get(AgentPod, user_id).key_enc)
        conv = s.get(AgentConversation, conv_id)
    _touch(user_id)
    async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10)) as c:
        until, told = time.monotonic() + BUSY_WAIT, False
        while time.monotonic() < until and await _busy(c, ip):
            if not told:
                yield {"type": "queued", "text": QUEUED}
                told = True
            await asyncio.sleep(BUSY_POLL)
        thread, prompt = conv.thread_id, message
        if thread and not await _restore(c, ip, key, conv):
            thread, prompt = None, _seed(conv, message)  # файл разговора не восстановить: продолжаем по изложению
            log.info("agent conversation %s: continue from summary", conv_id)
        async with c.stream("POST", f"http://{ip}:{POD_PORT}/turn", headers={"x-agent-key": key},
                            json={"message": prompt, "thread_id": thread}) as r:
            if r.status_code != 200:
                text = BUSY if r.status_code == 409 else "ИИ-ассистент не ответил. Попробуйте ещё раз."
                _add(conv_id, "error", text)
                yield {"type": "error", "message": text}
                return
            async for line in r.aiter_lines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "thread.started":
                    if e.get("thread_id") != conv.thread_id:  # новый разговор Codex: прежний файл больше не нужен
                        with get_session() as s:
                            s.execute(delete(AgentSessionChunk).where(AgentSessionChunk.conversation_id == conv_id))
                            s.commit()
                        _set(conv_id, thread_id=e.get("thread_id"), session_size=0, session_hash=None, session_path=None)
                    continue
                if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "error":
                    log.info("agent pod %s: %s", user_id, (e["item"].get("message") or "")[:300])
                    continue
                out = event(e)
                if out is None:
                    continue
                _touch(user_id)
                if out["type"] == "message":
                    _add(conv_id, "agent", out["text"])
                    out["html"] = md(out["text"], links(user_id))
                elif out["type"] == "tool" and out["status"] != "started":
                    _add(conv_id, "tool", out["text"], {"tool": out["tool"], "status": out["status"]})
                    if "chart" in out:
                        _add(conv_id, "chart", "", out["chart"])
                    if out.get("proposal") and (pr := edits.attach(user_id, conv_id, out.pop("proposal"))):
                        _add(conv_id, "proposal", "", {"id": pr.public_id})
                        yield out
                        out = {"type": "proposal", "id": pr.public_id, "html": edits.html(pr)}
                elif out["type"] == "error":
                    _add(conv_id, "error", out["message"])
                yield out
        if await _save(c, ip, key, conv_id):
            _add(conv_id, "note", COMPACTED)
            yield {"type": "note", "text": COMPACTED}


# --- страницы

def chat_on(user) -> bool:
    return mcp.enabled_for(user) and pods_on()


@router.get("/agent", response_class=HTMLResponse)
def page(request: Request, c: str | None = None, new: int = 0):
    """Без ?c= открывается последний разговор; новый — по ?new=1 («Новый разговор»)."""
    user = current_user(request)
    if not chat_on(user):
        return RedirectResponse("/", status_code=303)
    convs = conversations(user.id)
    if not c and not new and convs:
        return RedirectResponse(f"/agent?c={convs[0].public_id}", status_code=303)
    conv = conversation(user.id, c)
    feed = messages(conv.id) if conv else []
    shown = mcp.charts(user.id, [m.data["id"] for m in feed if m.role == "chart" and m.data])
    proposals = edits.cards(user.id, [m.data["id"] for m in feed if m.role == "proposal" and m.data])
    known = links(user.id)
    return render(request, "agent.html", user=user, conv=conv, convs=convs, known=known, feed=feed, md=md, charts=shown,
                  proposals=proposals, budget=budget(user.id), limit_over=LIMIT_OVER, write=settings.agent_write,
                  msk=lambda dt: mcp._aware(dt).astimezone(MSK).strftime("%d.%m %H:%M"))


@router.post("/agent/turn")
async def turn_endpoint(request: Request):
    """Реплика из чата: поток NDJSON событий ответа. Первое событие — разговор, в который она записана."""
    user = current_user(request)
    if not chat_on(user):
        return Response(status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    message = str(body.get("message") or "").strip()[:4000]
    conv = conversation(user.id, body.get("conversation"))
    # «продолжи» без реплики: владелец решил по карточке, агент узнаёт итог от сервиса
    if not message and not (conv and body.get("continue")):
        return _error(400, "Пустое сообщение.")
    if used(user.id) >= settings.agent_user_budget:  # под не будим: прокси всё равно откажет
        lines = [{"type": "error", "message": LIMIT_OVER}, {"type": "budget", **budget(user.id)}]
        return StreamingResponse(iter([json.dumps(x, ensure_ascii=False) + "\n" for x in lines]), media_type="application/x-ndjson")
    if conv is None:
        with get_session() as s:
            conv = AgentConversation(user_id=user.id, title=message[:80])
            s.add(conv)
            s.commit()

    async def stream():
        yield json.dumps({"type": "conversation", "id": conv.public_id, "title": conv.title}, ensure_ascii=False) + "\n"
        try:
            shown, prompt = message or None, None
            waiting = edits.opened(conv.id) if message and settings.agent_write and edits.consent(message) else []
            if len(waiting) > 1:  # короткое «да» не выбирает между предложениями
                _add(conv.id, "user", message)
                _add(conv.id, "note", edits.MANY)
                yield json.dumps({"type": "note", "text": edits.MANY}, ensure_ascii=False) + "\n"
                return
            if waiting:  # «да» при одном открытом предложении — то же, что кнопка «Применить»
                _add(conv.id, "user", message)
                shown = None
                try:
                    pr = await edits.apply(user.id, waiting[0].public_id)
                    yield json.dumps({"type": "proposal", "id": pr.public_id, "html": edits.html(pr)}, ensure_ascii=False) + "\n"
                except edits.Gone:
                    pass
            told = edits.outcomes(conv.id)
            if not message and not told:
                return
            if told:
                prompt = f"{told}\n\n" + (f"Реплика владельца:\n{message}" if message else
                                           "Коротко скажи владельцу, что получилось, и что делать дальше.")
            async for e in turn(user.id, conv.id, shown, prompt):
                yield json.dumps(e, ensure_ascii=False) + "\n"
        except UserError as e:
            _add(conv.id, "error", str(e))
            yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"
        except Exception:
            log.exception("agent turn user=%s failed", user.id)
            _add(conv.id, "error", "ИИ-ассистент не ответил. Попробуйте ещё раз.")
            yield json.dumps({"type": "error", "message": "ИИ-ассистент не ответил. Попробуйте ещё раз."}, ensure_ascii=False) + "\n"
        yield json.dumps({"type": "budget", **budget(user.id)}, ensure_ascii=False) + "\n"
    return StreamingResponse(stream(), media_type="application/x-ndjson")


@router.post("/agent/p/{public_id}/{decision}")
async def decide(request: Request, public_id: str, decision: str):
    """Кнопка на карточке предложения. Решает только владелец разговора; применяет приложение, не модель."""
    user = current_user(request)
    if not chat_on(user) or not settings.agent_write or decision not in ("apply", "reject"):
        return Response(status_code=404)
    try:
        pr = await edits.apply(user.id, public_id) if decision == "apply" else edits.reject(user.id, public_id)
    except edits.Gone as e:
        return _error(409, str(e))
    return JSONResponse({"state": pr.state, "html": edits.html(pr), "continue": pr.state != "rejected"})


@router.post("/agent/c/{public_id}/delete")
def delete_conversation(request: Request, public_id: str):
    user = current_user(request)
    if chat_on(user) and (conv := conversation(user.id, public_id)):
        remove(conv.id)
    return RedirectResponse("/agent", status_code=303)
