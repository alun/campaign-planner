"""Действия в Директе через сессию браузера по внутреннему GraphQL (httpx) — без браузера.

Быстрый путь для операций, которых нет в публичном API (пока — «регион на карте»). Браузер остаётся надёжным фолбэком
(под `poc-browser`): если httpx-запись не прошла (ошибка сети, валидация Директа, незнакомая структура группы), задача
падает на него. Схему write-payload сверяли с реальным payload интерфейса — совпадает поле в поле (см. specs/remote-browser.md,
«httpx-запись»). Сессия (storage_state) лежит в БД шифрованной тем же `TOKEN_ENCRYPTION_KEY`, что токены.

Модуль переиспользуемый: сюда добавляются другие внутренние методы (сегмент на Поиске и т.п.) по той же паре read→write.
"""

import base64
import json
import logging
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from app.config import settings

log = logging.getLogger("shoutout.direct_session")

_fernet = Fernet(settings.token_encryption_key.encode())
_GFE = json.loads((Path(__file__).parent / "direct_gfe_query.json").read_text(encoding="utf-8"))
_BASE = "https://direct.yandex.ru/web-api/grid/api"

# Мутация UpdateUnifiedAdGroups (снята с интерфейса Директа): принимает список полных входов групп.
_UPDATE_QUERY = (
    "mutation UpdateUnifiedAdGroups($unifiedUpdateInput:[GdUpdateUnifiedAdGroupItemInput!]!)"
    "{reqId:getReqId updateUnifiedAdGroups(input:{updateItems:$unifiedUpdateInput})"
    "{updatedAdGroupItems{adGroupId}validationResult{...ValidationResultFragment}}}"
    "fragment ValidationResultFragment on GdValidationResult{errors{...ValidationErrorFragment}"
    "warnings{...ValidationWarningFragment}}"
    "fragment ValidationErrorFragment on GdDefect{code params path}"
    "fragment ValidationWarningFragment on GdDefect{code params path}"
)


class FastPathUnavailable(Exception):
    """httpx-путь не применим к этой группе (незнакомая структура) — нужен браузерный фолбэк."""


async def session_valid(session_enc: str | None) -> bool:
    """Жива ли сессия Яндекса — быстро, без браузера: крошечный GraphQL-ping к внутреннему API.

    Залогиненная сессия → 200 с `reqId`; разлогиненная → 302 на passport (страница Директа редиректит даже залогиненного,
    поэтому проверяем именно API, а не страницу)."""
    if not session_enc:
        return False
    body = {"operationName": "ping", "variables": {}, "query": "query ping{reqId:getReqId}"}
    try:
        async with Grid(session_enc, timeout=15) as grid:
            r = await grid.post("ping", "query", body)
    except (httpx.HTTPError, FastPathUnavailable, ValueError):
        return False
    if r.status_code != 200:
        return False
    try:
        return bool((r.json().get("data") or {}).get("reqId"))
    except Exception:
        return False


def _session_parts(session_enc: str) -> tuple[dict, str, str]:
    """Расшифровать сессию из БД → cookies (словарь), csrf-токен, логин кабинета."""
    state = json.loads(_fernet.decrypt(base64.b64decode(session_enc)))
    cookies = {c["name"]: c["value"] for c in state["cookies"] if c["domain"].endswith("yandex.ru")}
    csrf = cookies.get("_direct_csrf_token", "")
    login = (cookies.get("yandex_login") or "").replace(".", "-").lower()
    if not csrf or not login:
        raise FastPathUnavailable("в сессии нет csrf/логина")
    return cookies, csrf, login


class Grid:
    """Единственный вход во внутренний API Директа (web-api/grid). Все запросы — только через него.

    `_direct_csrf_token` в сохранённой сессии — кука на время сессии браузера: через какое-то время API отвечает
    403 «Invalid CSRF token», хотя вход жив (проверено 2026-12-07). Поэтому при открытии берём свежий токен со страницы
    кампаний (у залогиненного она отдаёт 200 и токен в Set-Cookie), а на 403 обновляем ещё раз и повторяем запрос.

        async with Grid(session_enc) as grid:
            data = await grid.query("GroupsForEdit", "query", body)
    """

    def __init__(self, session_enc: str, timeout: float = 30):
        self.cookies, self.csrf, self.login = _session_parts(session_enc)
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    async def __aenter__(self) -> "Grid":
        await self._refresh()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def _refresh(self) -> None:
        try:
            r = await self._client.get(f"https://direct.yandex.ru/dna/grid/campaigns/?ulogin={self.login}",
                                       cookies=self.cookies, timeout=15)
            new = r.cookies.get("_direct_csrf_token")
        except httpx.HTTPError:
            new = None
        if new:  # не отдала — остаётся прежний
            self.cookies, self.csrf = {**self.cookies, "_direct_csrf_token": new}, new

    async def _send(self, op: str, op_type: str, body: dict) -> httpx.Response:
        headers = {"content-type": "application/json", "x-csrf-token": self.csrf, "x-operation-name": op,
                   "x-operation-transport": "graphql", "x-direct-api": "1", "x-operation-type": op_type}
        return await self._client.post(f"{_BASE}?operationName={op}&ulogin={self.login}", headers=headers,
                                       cookies=self.cookies, content=json.dumps(body))

    async def post(self, op: str, op_type: str, body: dict) -> httpx.Response:
        """Сырой ответ (статус смотрит вызывающий). На 403 — новый токен и один повтор."""
        r = await self._send(op, op_type, body)
        if r.status_code == 403:
            await self._refresh()
            r = await self._send(op, op_type, body)
        return r

    async def query(self, op: str, op_type: str, body: dict) -> dict:
        """JSON ответа; ошибка HTTP или GraphQL — исключение."""
        r = await self.post(op, op_type, body)
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            raise FastPathUnavailable(f"{op} вернул ошибки: {data['errors']}")
        return data


def _phrase(k: dict) -> str:
    """Фраза для write = базовое слово + встроенные минус-слова (как их склеивает интерфейс при сохранении)."""
    return k.get("keyword", "") + "".join(" -" + m for m in (k.get("minusKeywords") or []))


def _build_input(g: dict, keywords: list[dict], segs: list[dict], region_ids: list[int] | None) -> dict:
    """Собрать GdUpdateUnifiedAdGroupItemInput из прочитанной группы, подменив только регион показа.

    Задать точку на карте: `segs` = точки, `region_ids` = None. Убрать точку: `segs` = [], `region_ids` = обычные регионы
    показа (вернуть таргетинг по регионам). Поддерживаем только унифицированные группы без ретаргетингов (сверено
    поле-в-поле). Всё остальное → фолбэк на браузер, чтобы не затереть незнакомые поля.
    """
    if g.get("__typename") != "GdUnifiedAdGroup":
        raise FastPathUnavailable(f"тип группы {g.get('__typename')} не поддержан httpx")
    rm = g.get("relevanceMatch") or {}
    offer = g.get("offerRetargeting") or {}
    return {
        "adGroupId": str(g["id"]),
        "adGroupName": g.get("name"),
        "adGroupMinusKeywords": g.get("minusKeywords") or [],
        "bidModifiers": g.get("bidModifiers") or {},
        "libraryMinusKeywordsIds": [p["id"] for p in (g.get("libraryMinusKeywordsPacks") or [])],
        "regionIds": region_ids,
        "hyperlocalGeoSegments": segs,
        "audienceTargeting": g.get("audienceTargeting"),
        "contentTypeShowSettings": g.get("contentTypeShowSettings"),
        "keywords": [{"id": k["id"], "phrase": _phrase(k)} for k in keywords],
        "retargetingCondition": None,
        "caRetargetingCondition": None,
        "retargetings": [],
        "searchRetargetings": [],
        "offerRetargeting": {"isActive": offer.get("isActive", False), "id": offer.get("id")},
        "relevanceMatch": {"isActive": rm.get("isActive"), "id": rm.get("id"), "mode": rm.get("mode"),
                           "relevanceMatchCategories": rm.get("relevanceMatchCategories"),
                           "autotargetingBrandSettings": rm.get("autotargetingBrandSettings")},
        "promoExtensionInheritancePolicy": g.get("promoExtensionInheritancePolicy"),
        "inheritableCallouts": {"policy": (g.get("inheritableCallouts") or {}).get("policy")},
        "inheritableSitelinkSet": {"policy": (g.get("inheritableSitelinkSet") or {}).get("policy")},
        "generalPrice": None,
        "trackingParams": g.get("trackingParams"),
        "contentLanguage": g.get("contentLanguage"),
        "useBidModifiers": True,
    }


def _segments(segments: list[dict]) -> list[dict]:
    return [{
        "segmentType": "REGULAR",
        "points": [{"latitude": float(s["lat"]), "longitude": float(s["lon"])}],
        "radius": str(int(s["radius_m"])),
        "name": s.get("name") or "Точка на карте",
    } for s in segments]


async def _gfe(grid: Grid, campaign_id: str, group_ids: list[str]) -> dict:
    """Внутренний GroupsForEdit: группы кампании со всеми полями, как их видит форма редактирования."""
    body = json.loads(json.dumps(_GFE))
    for k in ("adGroupsInput", "adGroupAccessInput", "interestsInput", "retargetingsInput", "showConditionsInput"):
        body["variables"][k]["filter"]["adGroupIdIn"] = group_ids
        body["variables"][k]["filter"]["campaignIdIn"] = [campaign_id]
    body["variables"]["login"] = grid.login
    data = await grid.query("GroupsForEdit", "query", body)
    return (data.get("data") or {}).get("client") or {}


async def read_geo(session_enc: str, campaign_id: str, group_ids: list[str]) -> list[dict]:
    """Текущие точки «регион на карте» по группам — для карты."""
    async with Grid(session_enc) as grid:
        data = await _gfe(grid, campaign_id, group_ids)
    out = []
    for g in ((data.get("adGroups") or {}).get("rowset")) or []:
        segs = []
        for seg in g.get("hyperlocalGeoSegments") or []:
            pt = (seg.get("points") or [{}])[0]
            segs.append({"name": seg.get("name"), "radius_m": int(seg.get("radius") or 0),
                         "lat": pt.get("latitude"), "lon": pt.get("longitude")})
        out.append({"group": str(g.get("id")), "segments": segs})
    return out


async def _read_groups(grid: Grid, campaign_id: str, group_ids: list[str]) -> tuple[list[dict], dict[str, list[dict]]]:
    client_data = await _gfe(grid, campaign_id, group_ids)
    groups = ((client_data.get("adGroups") or {}).get("rowset")) or []
    # Непустые ретаргетинги нельзя безопасно собрать (структура не сверена) → фолбэк
    for name in ("retargetings", "searchRetargetings"):
        if ((client_data.get(name) or {}).get("rowset")):
            raise FastPathUnavailable(f"в группах есть {name} — httpx-сборка не сверена")
    kw_by_group: dict[str, list[dict]] = {}
    for row in ((client_data.get("showConditions") or {}).get("rowset")) or []:
        if row.get("__typename") == "GdKeyword":
            kw_by_group.setdefault(str(row["adGroupId"]), []).append(row)
    return groups, kw_by_group


async def write_geo(session_enc: str, campaign_id: str, group_ids: list[str], segments: list[dict],
                    restore_region_ids: list[int] | None = None) -> dict:
    """Задать/убрать «регион на карте» во все группы одним запросом (httpx). Пустой `segments` = убрать точку и вернуть
    обычные регионы показа `restore_region_ids`. Бросает исключение, если быстрый путь не прошёл — вызывающий (очередь)
    падает на браузерный фолбэк (для записи точки; для «убрать» фолбэка нет)."""
    clearing = not segments
    if clearing and not restore_region_ids:
        raise RuntimeError("убрать регион на карте нельзя без регионов показа для возврата")
    # Директ требует hyperlocalGeoSegments = null (не пустой список) при очистке, иначе ошибка NonEmptyList.
    segs = None if clearing else _segments(segments)
    region_ids = [int(x) for x in restore_region_ids] if clearing else None
    async with Grid(session_enc, timeout=60) as grid:
        groups, kw_by_group = await _read_groups(grid, campaign_id, group_ids)
        if not groups:
            raise FastPathUnavailable("группы не прочитались")
        found = {str(g["id"]) for g in groups}
        missing = [gid for gid in group_ids if gid not in found]
        if missing:
            raise FastPathUnavailable(f"не прочитались группы: {missing}")
        inputs = [_build_input(g, kw_by_group.get(str(g["id"]), []), segs, region_ids) for g in groups]
        body = {"operationName": "UpdateUnifiedAdGroups",
                "variables": {"unifiedUpdateInput": inputs}, "query": _UPDATE_QUERY}
        res = await grid.query("UpdateUnifiedAdGroups", "mutation", body)
    upd = ((res.get("data") or {}).get("updateUnifiedAdGroups")) or {}
    vr = upd.get("validationResult") or {}
    if vr.get("errors"):
        raise RuntimeError(f"Директ отклонил запись (не применено): {vr['errors']}")
    updated = {str(x["adGroupId"]) for x in (upd.get("updatedAdGroupItems") or [])}
    if not updated >= set(group_ids):
        raise RuntimeError(f"записались не все группы: {sorted(updated)} из {group_ids}")
    log.info("httpx-%s региона: %d групп за один запрос", "очистка" if clearing else "запись", len(group_ids))
    return {"ok": True, "groups": len(group_ids), "cleared": clearing}
