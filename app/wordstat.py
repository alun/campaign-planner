"""Вордстат через Yandex Cloud Search API v2 (официальный доступ)."""

import asyncio
import hashlib
import json
import logging
from datetime import timedelta, timezone

import httpx

from app.config import settings
from app.db import WordstatCache, get_session, utcnow
from app.errors import UserError

log = logging.getLogger("shoutout.wordstat")
BASE = "https://searchapi.api.cloud.yandex.net/v2/wordstat"
CACHE_DAYS = 7


async def _call(method: str, body: dict) -> dict:
    if not settings.wordstat_api_key or not settings.wordstat_folder_id:
        raise UserError("Не подключён Яндекс Вордстат. Администратору сервиса нужно задать WORDSTAT_API_KEY "
                        "и WORDSTAT_FOLDER_ID.")
    key = hashlib.sha256(json.dumps([method, body], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with get_session() as s:
        hit = s.get(WordstatCache, key)
        if hit and hit.fetched_at.replace(tzinfo=timezone.utc) > utcnow() - timedelta(days=CACHE_DAYS):
            return hit.data
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{BASE}/{method}",
                json={**body, "folderId": settings.wordstat_folder_id},
                headers={"Authorization": f"Api-Key {settings.wordstat_api_key}"},
            )
    except httpx.HTTPError:
        raise UserError("Вордстат не отвечает. Попробуйте через несколько минут.")
    if resp.status_code == 429:
        raise UserError("Исчерпан часовой лимит запросов к Вордстату. Попробуйте через час.")
    if resp.status_code != 200:
        log.warning("wordstat %s http %s: %s", method, resp.status_code, resp.text[:300])
        raise UserError("Вордстат вернул ошибку. Попробуйте позже или сообщите администратору сервиса.")
    data = resp.json()
    with get_session() as s:
        s.merge(WordstatCache(key=key, data=data, fetched_at=utcnow()))
        s.commit()
    return data


async def top(phrase: str, regions: list[str]) -> list[tuple[str, int]]:
    body: dict = {"phrase": phrase, "numPhrases": 100}
    if regions:
        body["regions"] = regions
    data = await _call("topRequests", body)
    await asyncio.sleep(0.15)  # квота 10 запросов в секунду
    # «Похожие» (associations) не берём: в них много случайных запросов. int64 приходит строкой
    return [(r["phrase"], int(r.get("count", 0))) for r in data.get("results", [])]


def find_region(nodes: list[dict], city: str, part: bool = False) -> list[str]:
    found = []
    for n in nodes:
        label, want = (x.strip().lower().replace("ё", "е") for x in (n.get("label", ""), city))
        if label == want or (part and want in label.split(" и ")):  # «Санкт-Петербург и Ленинградская область»
            found.append(str(n["id"]))
        found += find_region(n.get("children") or [], city, part)
    return found


ALIASES = {"питер": "санкт-петербург", "спб": "санкт-петербург", "мск": "москва", "вся россия": "россия"}


async def tree() -> list[dict]:
    return (await _call("getRegionsTree", {})).get("regions", [])


def all_ids(nodes: list[dict]) -> set[str]:
    return {str(n["id"]) for n in nodes} | {i for n in nodes for i in all_ids(n.get("children") or [])}


async def region_ids(cities: str) -> tuple[list[str], list[str]]:
    """Регионы по названиям через запятую. Второй список — названия, которые не нашлись или неоднозначны."""
    names = [c.strip() for c in cities.split(",") if c.strip()]
    if not names:
        return [], []
    nodes = await tree()
    ids, unknown = [], []
    for name in names:
        wanted = ALIASES.get(name.lower(), name)
        found = find_region(nodes, wanted) or find_region(nodes, wanted, part=True)
        ids.append(found[0]) if len(found) == 1 else unknown.append(name)
    return list(dict.fromkeys(ids)), unknown
