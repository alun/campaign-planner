"""Открытые источники: сниппеты поиска Яндекса о бизнесе (Yandex Cloud Search API v2, ключ Вордстата).

Берём только заголовок, отрывки и адрес из выдачи, чужие страницы не открываем. Каждый запрос платный, поэтому
их два на бизнес и кеш на неделю. Любой сбой — работаем только по сайту.
"""

import base64
import hashlib
import json
import logging
import xml.etree.ElementTree as ET
from datetime import timedelta, timezone
from urllib.parse import urlsplit

import httpx

from app.config import settings
from app.db import WordstatCache, get_session, utcnow

log = logging.getLogger("shoutout.websearch")
URL = "https://searchapi.api.cloud.yandex.net/v2/web/search"
CACHE_DAYS = 7
MAX_SNIPPETS = 15
MAX_TEXT = 500


def _text(el) -> str:
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def parse(xml: str) -> list[dict]:
    out = []
    for doc in ET.fromstring(xml).iter("doc"):
        parts = [_text(doc.find("headline"))] + [_text(p) for p in doc.iter("passage")]
        out.append({"url": _text(doc.find("url")), "title": _text(doc.find("title")),
                    "text": " ".join(p for p in parts if p)[:MAX_TEXT]})
    return out


async def _search(query: str) -> list[dict]:
    key = hashlib.sha256(json.dumps(["web", query], ensure_ascii=False).encode()).hexdigest()
    with get_session() as s:
        hit = s.get(WordstatCache, key)
        if hit and hit.fetched_at.replace(tzinfo=timezone.utc) > utcnow() - timedelta(days=CACHE_DAYS):
            return hit.data["docs"]
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(URL, headers={"Authorization": f"Api-Key {settings.wordstat_api_key}"}, json={
            "query": {"searchType": "SEARCH_TYPE_RU", "queryText": query}, "folderId": settings.wordstat_folder_id,
            "responseFormat": "FORMAT_XML", "groupSpec": {"groupsOnPage": "10"}})
    resp.raise_for_status()
    docs = parse(base64.b64decode(resp.json()["rawData"]).decode("utf-8", "replace"))
    with get_session() as s:
        s.merge(WordstatCache(key=key, data={"docs": docs}, fetched_at=utcnow()))
        s.commit()
    return docs


def host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def same_site(a: str, b: str) -> bool:
    """Тот же сайт или его поддомен: ai.ozhima.ru и ozhima.ru."""
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def queries(url: str, site_text: str) -> list[str]:
    """Заголовок главной (обычно название и занятие) и адрес сайта."""
    lines = [x for x in site_text.splitlines() if x.strip() and not x.startswith("### ")]
    title = " ".join(lines[0].split()[:12]) if lines else ""
    return [q for q in (title, host(url)) if q]


async def find(url: str, site_text: str) -> list[dict]:
    """Сниппеты чужих сайтов. Пустой список, если ключа нет или поиск не ответил."""
    if not settings.wordstat_api_key or not settings.wordstat_folder_id:
        return []
    own, found = host(url), {}
    for q in queries(url, site_text):
        try:
            docs = await _search(q)
        except (httpx.HTTPError, ValueError, KeyError, ET.ParseError) as e:
            log.warning("web search failed: %s", type(e).__name__)
            continue
        for d in docs:
            if d["url"].startswith(("http://", "https://")) and d["text"] and not same_site(host(d["url"]), own):
                found.setdefault(d["url"], d)
    return list(found.values())[:MAX_SNIPPETS]


def as_text(docs: list[dict]) -> str:
    return "\n\n".join(f"### {d['url']}\n{d['title']}\n{d['text']}" for d in docs)
