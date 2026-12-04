"""Удалённый браузер (прототип): сессия Яндекса хранится в БД, под-воркер её получает на время задачи.

Приложение — оркестратор: забирает сессию из пода в БД после входа (`sync_from_poc`) и отдаёт свежую поду перед операцией
(`push_to_poc`), чтобы воркер всегда работал с актуальной сессией и переживал перезапуск пода. Сам blob зашифрован тем же
`TOKEN_ENCRYPTION_KEY`, что токены; приложение его не расшифровывает, только переносит. Всё под флагом `REMOTE_BROWSER`
и гейтом Т-0 (`specs/remote-browser-poc.md`).
"""

import logging
from datetime import datetime, timezone

import httpx

from app.config import settings
from app.db import AdAccount, get_session

log = logging.getLogger("shoutout.remote")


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
