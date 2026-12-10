"""MCP-сервер агента (specs/agent.md, Т-1): чтение Метрики и кабинетов Директа и VK от имени владельца ключа.

Протокол — MCP по streamable HTTP без сессий: каждый POST несёт один запрос JSON-RPC, ответ — обычный JSON.
Токены кабинетов не покидают приложение: инструмент берёт их по пользователю, к которому привязан ключ агента.
Параметра «чей кабинет» у инструментов нет. Выключено, пока не задано AGENT_ENABLED=1: тогда /mcp отвечает 404.
"""

import hashlib
import inspect
import json
import logging
import math
import re
import secrets
from datetime import date, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select, update

from app import direct, reports, vk, yandex
from app.config import norm_login, settings
from app.db import AgentChart, AgentKey, Business, Draft, Plan, User, get_session, utcnow
from app.errors import UserError
from app.platforms import direct as yandex_direct
from app.platforms import vk as vk_ads
from app.web import allowed, current_user, render, templates

log = logging.getLogger("shoutout.mcp")
router = APIRouter()

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
KEY_DAYS = 30
REPORT_WAIT = 40  # секунд: с запасом до таймаута ингресса и клиента MCP; повтор с теми же параметрами заберёт готовый отчёт
MAX_ROWS = 500
INSTRUCTIONS = ("Данные рекламных кабинетов (Яндекс Директ, VK Реклама) и Яндекс Метрики владельца. Только чтение. "
                "Начните с accounts: какие кабинеты и счётчики подключены, в чём считаются деньги и какое сегодня число.")


class NoAccess(UserError):
    pass


# --- включение и ключи

def enabled_for(user: User | None) -> bool:
    return bool(settings.agent_enabled and user and allowed(user.login)
                and (not settings.agent_logins or norm_login(user.login) in settings.agent_logins))


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def issue_key(user_id: int, purpose: str = "user", days: int = KEY_DAYS) -> str:
    """Новый ключ отзывает прежние того же назначения: у пользователя один ключ для своего Codex и один у пода.
    Сам ключ не хранится."""
    key = "shk_" + secrets.token_urlsafe(32)
    with get_session() as s:
        s.execute(update(AgentKey).where(AgentKey.user_id == user_id, AgentKey.purpose == purpose,
                                         AgentKey.revoked_at.is_(None)).values(revoked_at=utcnow()))
        s.add(AgentKey(user_id=user_id, key_hash=_hash(key), purpose=purpose, expires_at=utcnow() + timedelta(days=days)))
        s.commit()
    return key


def revoke_keys(user_id: int, purpose: str = "user") -> None:
    with get_session() as s:
        s.execute(update(AgentKey).where(AgentKey.user_id == user_id, AgentKey.purpose == purpose,
                                         AgentKey.revoked_at.is_(None)).values(revoked_at=utcnow()))
        s.commit()


def active_key(user_id: int) -> AgentKey | None:
    with get_session() as s:
        return s.scalar(select(AgentKey).where(AgentKey.user_id == user_id, AgentKey.purpose == "user",
                                               AgentKey.revoked_at.is_(None), AgentKey.expires_at > utcnow()))


def key_user(request: Request, purposes: tuple[str, ...] = ("user", "pod")) -> User | None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    with get_session() as s:
        row = s.scalar(select(AgentKey).where(AgentKey.key_hash == _hash(auth[7:].strip()), AgentKey.revoked_at.is_(None)))
        if row is None or row.purpose not in purposes or _aware(row.expires_at) <= utcnow():
            return None
        user = s.get(User, row.user_id)
    return user if enabled_for(user) else None


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --- инструменты

TOOLS: dict[str, dict] = {}


def tool(description: str, write: bool = False, **props):
    """Регистрирует инструмент. Обязательные аргументы — параметры функции без значения по умолчанию.
    write — предложение правки (Т-4): виден только с AGENT_WRITE=1 и только поду агента, где есть чат с карточкой."""
    def wrap(fn):
        sig = inspect.signature(fn)
        required = [n for n, p in sig.parameters.items() if n != "uid" and p.default is inspect.Parameter.empty]
        TOOLS[fn.__name__] = {"fn": fn, "write": write, "spec": {
            "name": fn.__name__, "description": description,
            "inputSchema": {"type": "object", "properties": props, "required": required, "additionalProperties": False},
            # кабинеты не меняются (и предложение правки тоже их не меняет): Codex вызывает без отдельного подтверждения
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}}}
        return fn
    return wrap


DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$", "description": "ГГГГ-ММ-ДД"}
IDS = {"type": "array", "items": {"type": "integer"}}
LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "description": f"Сколько строк вернуть, до {MAX_ROWS}"}


def _with_vat(uid: int) -> bool:
    """Деньги в ответах — как владелец вводит бюджет (настройка в «Настройках»): с НДС или без."""
    with get_session() as s:
        return bool(s.get(User, uid).budget_with_vat)


def money(uid: int) -> str:
    return "рубли с НДС" if _with_vat(uid) else "рубли без НДС"


def _period(date_from: str, date_to: str) -> tuple[str, str]:
    try:
        a, b = date.fromisoformat(date_from), date.fromisoformat(date_to)
    except ValueError:
        raise UserError("Даты — в виде ГГГГ-ММ-ДД.")
    if a > b:
        raise UserError("Начало периода позже конца.")
    return a.isoformat(), min(b, yandex_direct.today()).isoformat()


def _direct_token(uid: int) -> str:
    acc = yandex_direct.account(uid)
    if not acc:
        raise UserError("Кабинет Директа не подключён: его подключают в сервисе, «Настройки».")
    return yandex_direct.conn(acc)


def _vk_conn(uid: int):
    acc = vk_ads.account(uid)
    if not acc:
        raise UserError("Кабинет VK Рекламы не подключён или ещё ждёт доступа.")
    return vk_ads.conn(acc)


def _rates(row: dict) -> dict:
    shows, clicks, cost = row.get("shows") or 0, row.get("clicks") or 0, row.get("cost") or 0
    out = {**row, "cost": round(cost, 2), "ctr": round(100 * clicks / shows, 2) if shows else None,
           "cpc": round(cost / clicks, 2) if clicks else None}
    if "conversions" in row:
        out["cpa"] = round(cost / row["conversions"], 2) if row["conversions"] else None
    return out


def _service_campaigns(uid: int) -> dict[tuple[str, int], dict]:
    """Кампании, созданные через сервис: утверждённый бюджет и срок."""
    with get_session() as s:
        rows = s.execute(select(Draft, Plan, Business).join(Plan, Draft.plan_id == Plan.id)
                         .join(Business, Plan.business_id == Business.id)
                         .where(Business.user_id == uid, Draft.campaign_id.is_not(None))).all()
    base = _site()
    return {(p.platform, d.campaign_id): {"site": b.url, "budget": d.spec.get("approved") or p.budget, "cabinet_limit": d.spec.get("limit"),
                                          "days": p.days,
                                          "start": d.spec.get("start"), "end": d.spec.get("end"),
                                          "url": f"{base}/plan/{p.public_id}/campaign", "stats_url": f"{base}/plan/{p.public_id}/stats"}
            for d, p, b in rows}


def _site() -> str:
    """Адрес сервиса для ссылок владельцу — тот же, что у входа через Яндекс."""
    site = urlsplit(settings.yandex_redirect_uri)
    return f"{site.scheme}://{site.netloc}"


@tool("Подключённые кабинеты Директа и VK, счётчики Метрики, единицы денег и сегодняшняя дата (Москва).")
async def accounts(uid: int) -> dict:
    out: dict = {"today": yandex_direct.today().isoformat(), "money": money(uid), "direct": None, "vk": None, "metrika_counters": []}
    acc = yandex_direct.account(uid)
    if acc:
        out["direct"] = {"login": acc.login, "currency": acc.currency}
        try:
            out["metrika_counters"] = [{"id": c["id"], "name": c.get("name"), "site": c.get("site")}
                                       for c in await yandex.metrika_counters(yandex_direct.conn(acc))]
        except (yandex.YandexError, httpx.HTTPError) as e:
            out["metrika_error"] = str(e) or "Метрика не ответила"
    v = vk_ads.account(uid)
    if v:
        out["vk"] = {"id": v.external_id, "name": v.name}
    return out


@tool("Кампании в кабинетах: статус, даты, бюджет. service — кампания создана через сервис: утверждённый владельцем бюджет "
      "(рубли за весь срок), cabinet_limit — сколько сервис записал в кабинет: бюджет минус запас 10% (и НДС, если бюджет "
      "с НДС); на нём площадка остановит показы, поэтому «хватит ли бюджета» считай по cabinet_limit; "
      "срок, url — страница кампании в сервисе, stats_url — её статистика в сервисе. "
      "service: null — кампания создана не через сервис (или другим пользователем сервиса): ссылки на неё в сервисе нет. "
      "Деньги VK — без НДС, как в кабинете VK.",
      platform={"type": "string", "enum": ["direct", "vk", "all"]})
async def campaigns(uid: int, platform: str = "all") -> dict:
    ours = _service_campaigns(uid)
    out: dict = {}
    if platform in ("direct", "all") and yandex_direct.account(uid):
        rows = await direct.items(_direct_token(uid), "campaigns", "Campaigns", {
            "SelectionCriteria": {}, "FieldNames": ["Id", "Name", "Type", "State", "Status", "StartDate", "EndDate"]})
        out["direct"] = [{"id": c["Id"], "name": c["Name"], "type": c.get("Type"), "status": yandex.campaign_label(c),
                          "start": c.get("StartDate"), "end": c.get("EndDate"),
                          "service": ours.get(("yandex_direct", c["Id"]))} for c in rows]
    if platform in ("vk", "all") and vk_ads.account(uid):
        items = (await vk.call("GET", "/api/v2/ad_plans.json", sudo=_vk_conn(uid), params={
            "fields": "id,name,status,budget_limit,budget_limit_day,date_start,date_end", "limit": 250})).get("items") or []
        out["vk"] = [{"id": p["id"], "name": p.get("name"), "status": p.get("status"), "start": p.get("date_start"),
                      "end": p.get("date_end"), "budget_limit": p.get("budget_limit"), "budget_limit_day": p.get("budget_limit_day"),
                      "service": ours.get(("vk_ads", p["id"]))} for p in items if p.get("status") != "deleted"]
    if not out:
        raise UserError("Нет подключённых кабинетов.")
    return out


DIRECT_DIMS = {"date": ["Date"], "campaign": ["CampaignId", "CampaignName"], "group": ["AdGroupId", "AdGroupName"],
               "ad": ["AdId"], "keyword": ["Criterion"], "query": ["Query"], "network": ["AdNetworkType"],
               "device": ["Device"], "placement": ["Placement"], "region": ["LocationOfPresenceName"],
               "gender": ["Gender"], "age": ["Age"]}
COLUMNS = {"Date": "date", "CampaignId": "campaign_id", "CampaignName": "campaign", "AdGroupId": "group_id",
           "AdGroupName": "group", "AdId": "ad_id", "Criterion": "keyword", "Query": "query", "AdNetworkType": "network",
           "Device": "device", "Placement": "placement", "LocationOfPresenceName": "region", "Gender": "gender", "Age": "age"}


@tool("Отчёт Директа за период: показы, клики, расход, CTR, цена клика; с goal_ids — конверсии по целям Метрики и цена "
      "конверсии. group_by — разрезы: date, campaign, group, ad, keyword, query (поисковые запросы), network (поиск/сети), "
      "device, placement (площадки РСЯ), region, gender, age. Строки отсортированы по расходу (по дате, если есть date). "
      "Если Директ ещё готовит отчёт — повторите тот же вызов через минуту.",
      date_from=DATE, date_to=DATE, group_by={"type": "array", "items": {"type": "string", "enum": list(DIRECT_DIMS)}, "minItems": 1},
      campaign_ids=IDS, goal_ids={**IDS, "description": "Цели Метрики (metrika_goals), до 10"}, limit=LIMIT)
async def direct_report(uid: int, date_from: str, date_to: str, group_by: list[str], campaign_ids: list[int] = (),
                        goal_ids: list[int] = (), limit: int = 100) -> dict:
    token = _direct_token(uid)
    date_from, date_to = _period(date_from, date_to)
    if not group_by or any(g not in DIRECT_DIMS for g in group_by):
        raise UserError(f"group_by — из списка: {', '.join(DIRECT_DIMS)}.")
    if len(goal_ids) > 10:
        raise UserError("Не больше 10 целей в одном отчёте.")
    fields = [f for g in dict.fromkeys(group_by) for f in DIRECT_DIMS[g]]
    params = {"SelectionCriteria": {"DateFrom": date_from, "DateTo": date_to},
              "FieldNames": [*fields, "Impressions", "Clicks", "Cost", *(["Conversions"] if goal_ids else [])],
              "ReportType": "SEARCH_QUERY_PERFORMANCE_REPORT" if "query" in group_by else "CUSTOM_REPORT",
              "DateRangeType": "CUSTOM_DATE", "Format": "TSV", "IncludeVAT": "YES" if _with_vat(uid) else "NO"}
    if campaign_ids:
        params["SelectionCriteria"]["Filter"] = [{"Field": "CampaignId", "Operator": "IN", "Values": [str(c) for c in campaign_ids]}]
    if goal_ids:
        params |= {"Goals": [str(g) for g in goal_ids], "AttributionModels": ["AUTO"]}
    # Одинаковые параметры в течение часа — одно имя: повтор забирает отчёт, который Директ уже приготовил
    stamp = json.dumps([params, utcnow().strftime("%Y%m%d%H")], sort_keys=True)
    params["ReportName"] = "agent-" + hashlib.sha256(stamp.encode()).hexdigest()[:24]
    resp = await reports.download(token, params, REPORT_WAIT)
    if resp is None:
        return {"pending": True, "message": "Директ готовит отчёт в очереди. Повторите тот же вызов через минуту."}
    if resp.status_code != 200:
        try:
            err = resp.json().get("error") or {}
        except ValueError:
            err = {}
        raise UserError(f"Директ отклонил отчёт: {err.get('error_detail') or err.get('error_string') or resp.status_code}")
    rows = []
    for r in reports.parse(resp.content.decode("utf-8")):
        row = {COLUMNS[f]: r.get(f) for f in fields}
        row |= {"shows": r["shows"], "clicks": r["clicks"], "cost": r["cost"]}
        if goal_ids:
            row["conversions"] = r["conversions"]
        rows.append(row)
    return _table(uid, rows, "date" in group_by, limit)


def _table(uid: int, rows: list[dict], by_date: bool, limit: int) -> dict:
    total: dict = {}
    for r in rows:
        for m in ("shows", "clicks", "cost", "conversions"):
            if m in r:
                total[m] = total.get(m, 0) + r[m]
    rows.sort(key=(lambda r: str(r.get("date"))) if by_date else (lambda r: -r["cost"]))
    limit = max(1, min(limit, MAX_ROWS))
    return {"money": money(uid), "total": _rates(total) if total else {}, "rows_total": len(rows),
            "truncated": len(rows) > limit, "rows": [_rates(r) for r in rows[:limit]]}


@tool("Статистика VK Рекламы за период: показы, клики, расход по дням или по кампаниям. Конверсий у VK здесь нет: "
      "их считают по Метрике — визиты с utm_source=vk и utm_campaign=<id кампании VK> (metrika_report).",
      date_from=DATE, date_to=DATE, by={"type": "string", "enum": ["day", "campaign"]}, campaign_ids=IDS, limit=LIMIT)
async def vk_report(uid: int, date_from: str, date_to: str, by: str = "day", campaign_ids: list[int] = (), limit: int = 100) -> dict:
    sudo = _vk_conn(uid)
    date_from, date_to = _period(date_from, date_to)
    plans = (await vk.call("GET", "/api/v2/ad_plans.json", sudo=sudo, params={"fields": "id,name,status", "limit": 250})).get("items") or []
    names = {p["id"]: p.get("name") for p in plans if p.get("status") != "deleted"}
    ids = [c for c in campaign_ids if c in names] if campaign_ids else list(names)
    if campaign_ids and len(ids) < len(set(campaign_ids)):
        raise NoAccess("Таких кампаний нет в подключённом кабинете VK.")
    if not ids:
        return _table(uid, [], by == "day", limit)
    items = (await vk.call("GET", "/api/v2/statistics/ad_plans/day.json", sudo=sudo, params={
        "id": ",".join(map(str, ids)), "date_from": date_from, "date_to": date_to, "metrics": "base"})).get("items") or []
    acc: dict = {}
    k = direct.vat(_with_vat(uid))  # VK отдаёт расход без НДС, а деньги в ответах — как владелец вводит бюджет
    for item in items:
        for row in item.get("rows") or []:
            base = row.get("base") or {}
            key = row["date"] if by == "day" else item["id"]
            r = acc.setdefault(key, {"date": key} if by == "day" else {"campaign_id": key, "campaign": names.get(item["id"])})
            r["shows"] = r.get("shows", 0) + int(base.get("shows") or 0)
            r["clicks"] = r.get("clicks", 0) + int(base.get("clicks") or 0)
            r["cost"] = r.get("cost", 0) + float(base.get("spent") or 0) * k
    rows = [r for r in acc.values() if r["shows"] or r["clicks"] or r["cost"]]
    return _table(uid, rows, by == "day", limit)


@tool("Расход по всем подключённым кабинетам по дням за период: Директ и VK отдельно и вместе.", date_from=DATE, date_to=DATE)
async def spend(uid: int, date_from: str, date_to: str) -> dict:
    days: dict[str, dict] = {}
    out: dict = {"money": money(uid)}
    for name, get in (("direct", lambda: direct_report(uid, date_from, date_to, ["date"], limit=MAX_ROWS)),
                      ("vk", lambda: vk_report(uid, date_from, date_to, "day", limit=MAX_ROWS))):
        if not (yandex_direct.account(uid) if name == "direct" else vk_ads.account(uid)):
            continue
        got = await get()
        if got.get("pending"):
            return got
        for r in got["rows"]:
            d = days.setdefault(r["date"], {"date": r["date"], "direct": 0, "vk": 0})
            d[name] = round(d[name] + r["cost"], 2)
        out[name] = got["total"].get("cost", 0)
    out["days"] = [{**d, "total": round(d["direct"] + d["vk"], 2)} for d in sorted(days.values(), key=lambda d: d["date"])]
    out["total"] = round(sum(d["total"] for d in out["days"]), 2)
    return out


async def _counter(uid: int, counter_id: int) -> str:
    token = yandex_direct.metrika_token(uid)
    if not token:
        raise UserError("Метрика доступна через кабинет Директа, а он не подключён.")
    if counter_id not in {c["id"] for c in await yandex.metrika_counters(token)}:
        raise NoAccess("Нет доступа к этому счётчику: его нет среди счётчиков подключённого логина.")
    return token


@tool("Цели счётчика Метрики: id и название.", counter_id={"type": "integer"})
async def metrika_goals(uid: int, counter_id: int) -> dict:
    return {"goals": await yandex.metrika_goals(await _counter(uid, counter_id), counter_id)}


YM = re.compile(r"^ym:(s|pv):[A-Za-z0-9_]+$")


@tool("Отчёт Метрики (Reports API, stat/v1/data) за период. Метрики, например: ym:s:visits, ym:s:users, ym:s:bounceRate, "
      "ym:s:avgVisitDurationSeconds, ym:s:goal<ID>reaches, ym:s:goal<ID>conversionRate, ym:s:sumGoalReachesAny. "
      "Группировки: ym:s:date, ym:s:lastsignTrafficSource, ym:s:lastsignSourceEngine, ym:s:UTMSource, ym:s:UTMCampaign, "
      "ym:s:UTMContent, ym:s:UTMTerm, ym:s:startURL, ym:s:deviceCategory, ym:s:regionCity. "
      "filters — синтаксис Метрики, например ym:s:UTMSource=='vk'. sort — например -ym:s:visits.",
      counter_id={"type": "integer"}, date_from=DATE, date_to=DATE,
      metrics={"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
      dimensions={"type": "array", "items": {"type": "string"}, "maxItems": 10},
      filters={"type": "string"}, sort={"type": "string"}, limit=LIMIT)
async def metrika_report(uid: int, counter_id: int, date_from: str, date_to: str, metrics: list[str],
                         dimensions: list[str] = (), filters: str = "", sort: str = "", limit: int = 100) -> dict:
    token = await _counter(uid, counter_id)
    date_from, date_to = _period(date_from, date_to)
    if not metrics or any(not YM.match(x) for x in [*metrics, *dimensions]):
        raise UserError("Метрики и группировки — имена Метрики вида ym:s:visits.")
    params = {"ids": counter_id, "date1": date_from, "date2": date_to, "metrics": ",".join(metrics),
              "limit": max(1, min(limit, MAX_ROWS)), "accuracy": "full"}
    if dimensions:
        params["dimensions"] = ",".join(dimensions)
    if filters:
        params["filters"] = filters
    if sort:
        params["sort"] = sort
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(f"{yandex.METRIKA_API}/stat/v1/data", params=params, headers={"Authorization": f"OAuth {token}"})
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code != 200:
        raise UserError(f"Метрика отклонила отчёт: {data.get('message') or resp.status_code}")
    rows = [{**{d: (x.get("name") if isinstance(x, dict) else x) for d, x in zip(dimensions, r["dimensions"])},
             **dict(zip(metrics, r["metrics"]))} for r in data.get("data", [])]
    return {"rows_total": data.get("total_rows"), "sampled": data.get("sampled"), "totals": dict(zip(metrics, data.get("totals") or [])),
            "rows": rows}


PALETTE = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")  # порядок цветов рядов не меняется


@tool("Показать владельцу график: линии (динамика по дням) или столбцы (сравнение). Одна ось Y — ряды в одних единицах; "
      "разные единицы — разные графики. До 6 рядов, до 400 точек в ряду. Возвращает ссылку на график.",
      title={"type": "string", "maxLength": 200}, kind={"type": "string", "enum": ["line", "bar"]},
      y_unit={"type": "string", "maxLength": 20, "description": "Например ₽, клики, %"},
      series={"type": "array", "minItems": 1, "maxItems": len(PALETTE), "items": {
          "type": "object", "required": ["name", "points"], "additionalProperties": False, "properties": {
              "name": {"type": "string", "maxLength": 80},
              "points": {"type": "array", "minItems": 1, "maxItems": 400, "items": {
                  "type": "object", "required": ["x", "y"], "additionalProperties": False,
                  "properties": {"x": {"type": "string", "maxLength": 40}, "y": {"type": "number"}}}}}}})
async def show_chart(uid: int, title: str, kind: str, series: list[dict], y_unit: str = "") -> dict:
    if kind not in ("line", "bar") or not 1 <= len(series) <= len(PALETTE):
        raise UserError(f"kind — line или bar, рядов от 1 до {len(PALETTE)}.")
    clean = []
    for sr in series:
        pts = sr.get("points") or []
        if not 1 <= len(pts) <= 400 or not all(isinstance(p.get("y"), (int, float)) for p in pts):
            raise UserError("В ряду от 1 до 400 точек, y — число.")
        clean.append({"name": str(sr.get("name", ""))[:80], "points": [{"x": str(p.get("x", ""))[:40], "y": float(p["y"])} for p in pts]})
    spec = {"title": str(title)[:200], "kind": kind, "y_unit": str(y_unit)[:20], "series": clean}
    with get_session() as s:
        c = AgentChart(user_id=uid, spec=spec)
        s.add(c)
        s.commit()
    return {"chart_id": c.public_id, "url": f"{_site()}/agent/chart/{c.public_id}"}


# --- протокол

def _rpc(id_, result=None, error: tuple[int, str] | None = None) -> JSONResponse:
    body = {"jsonrpc": "2.0", "id": id_}
    body |= {"error": {"code": error[0], "message": error[1]}} if error else {"result": result}
    return JSONResponse(body)


def _tools(writes: bool) -> list[dict]:
    return [t for t in TOOLS.values() if writes or not t["write"]]


async def _call(user: User, params: dict, writes: bool = False) -> dict:
    name, args = params.get("name"), params.get("arguments") or {}
    t = TOOLS.get(name)
    if t is None or (t["write"] and not writes) or not isinstance(args, dict):
        return {"content": [{"type": "text", "text": f"Нет инструмента {name}."}], "isError": True}
    log.info("agent tool user=%s %s %s", user.id, name, sorted(args))
    try:
        data = await t["fn"](user.id, **args)
    except TypeError as e:
        log.info("agent tool %s bad args: %s", name, e)
        return {"content": [{"type": "text", "text": f"Неверные аргументы: {e}"}], "isError": True}
    except (UserError, yandex.YandexError) as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception:
        log.exception("agent tool %s failed", name)
        return {"content": [{"type": "text", "text": "Внутренняя ошибка сервиса. Попробуйте ещё раз позже."}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, default=str)}]}


@router.post("/mcp")
async def endpoint(request: Request):
    if not settings.agent_enabled:
        return Response(status_code=404)
    user = key_user(request)
    if user is None:
        return Response(status_code=401, headers={"WWW-Authenticate": 'Bearer realm="shoutout"'})
    try:
        msg = await request.json()
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}, status_code=400)
    if "id" not in msg:  # уведомление или ответ клиента: подтверждаем без тела
        return Response(status_code=202)
    method, params, id_ = msg.get("method"), msg.get("params") or {}, msg["id"]
    writes = settings.agent_write and key_user(request, ("pod",)) is not None
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _rpc(id_, {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "shoutout", "version": "1"}, "instructions": INSTRUCTIONS})
    if method == "ping":
        return _rpc(id_, {})
    if method == "tools/list":
        return _rpc(id_, {"tools": [t["spec"] for t in _tools(writes)]})
    if method == "tools/call":
        return _rpc(id_, await _call(user, params, writes))
    return _rpc(id_, error=(-32601, f"Method not found: {method}"))


@router.get("/mcp")
@router.delete("/mcp")
def no_stream():
    """Потока событий от сервера нет: всё — ответами на POST."""
    return Response(status_code=405 if settings.agent_enabled else 404, headers={"Allow": "POST"})


# --- страницы владельца

@router.post("/agent/key")
def new_key(request: Request):
    user = current_user(request)
    if not enabled_for(user):
        return RedirectResponse("/", status_code=303)
    request.session["agent_key"] = issue_key(user.id)  # показываем один раз на странице настроек
    return RedirectResponse("/account#agent", status_code=303)


@router.post("/agent/key/revoke")
def drop_key(request: Request):
    user = current_user(request)
    if enabled_for(user):
        revoke_keys(user.id)
    return RedirectResponse("/account#agent", status_code=303)


def charts(user_id: int, ids: list[str]) -> dict[str, dict]:
    """Графики владельца по public_id → всё, что нужно шаблону _agent_chart.html."""
    if not ids:
        return {}
    with get_session() as s:
        rows = s.scalars(select(AgentChart).where(AgentChart.public_id.in_(ids), AgentChart.user_id == user_id)).all()
    return {c.public_id: {"chart": c.spec, "svg": svg(c.spec), "palette": PALETTE, "chart_id": c.public_id} for c in rows}


@router.get("/agent/chart/{public_id}", response_class=HTMLResponse)
def chart_page(request: Request, public_id: str, embed: int = 0):
    """Страница графика; embed=1 — только карточка, для ленты чата."""
    user = current_user(request)
    if not enabled_for(user):
        return RedirectResponse("/", status_code=303)
    found = charts(user.id, [public_id]).get(public_id)
    if found is None:
        return RedirectResponse("/", status_code=303) if not embed else Response(status_code=404)
    if embed:
        return templates.TemplateResponse(request, "_agent_chart.html", found)
    return render(request, "agent_chart.html", user=user, **found)


def _nice(step: float) -> float:
    """Шаг сетки 1, 2, 2,5 или 5 на степень десяти, не меньше нужного."""
    base = 10 ** math.floor(math.log10(step))
    return next(m * base for m in (1, 2, 2.5, 5, 10) if m * base >= step)


def svg(spec: dict) -> dict:
    """Геометрия графика: общая ось X по порядку первых появлений x, одна ось Y от нуля."""
    xs = list(dict.fromkeys(p["x"] for sr in spec["series"] for p in sr["points"]))
    ys = [p["y"] for sr in spec["series"] for p in sr["points"]]
    lo, hi = min(0.0, min(ys)), max(0.0, max(ys))
    tick = _nice(((hi - lo) or 1) / 4)
    lo, hi = math.floor(lo / tick) * tick, math.ceil(hi / tick) * tick
    w, h, left, top, bottom = 720, 260, 56, 12, 28
    pw, ph = w - left - 8, h - top - bottom
    step = pw / max(len(xs), 1)
    x_at = {x: left + step * (i + 0.5) for i, x in enumerate(xs)}
    y_of = lambda v: top + ph * (hi - v) / (hi - lo)  # noqa: E731
    n = len(spec["series"])
    bar = max(min(step * 0.8 / n - 2, 28), 1)
    series = []
    for k, sr in enumerate(spec["series"]):
        pts = [{"x": p["x"], "y": p["y"], "cx": round(x_at[p["x"]], 1), "cy": round(y_of(p["y"]), 1),
                "bx": round(x_at[p["x"]] - n * (bar + 2) / 2 + k * (bar + 2) + 1, 1)} for p in sr["points"]]
        series.append({"name": sr["name"], "points": pts, "path": " ".join(f"{p['cx']},{p['cy']}" for p in pts)})
    ticks = [{"v": v, "y": round(y_of(v), 1)} for v in (lo + tick * i for i in range(round((hi - lo) / tick) + 1))]
    every = max(1, len(xs) // 8)
    return {"w": w, "h": h, "left": left, "zero": round(y_of(0), 1), "bar": round(bar, 1), "series": series, "ticks": ticks,
            "labels": [{"x": x, "cx": round(x_at[x], 1)} for i, x in enumerate(xs) if i % every == 0], "bottom": h - 8,
            "all_x": xs}
