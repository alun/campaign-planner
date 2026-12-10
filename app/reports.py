"""Статистика из отчётов Директа (Reports API). Деньги — с НДС или без, как утверждённая сумма (spec["with_vat"])."""

import asyncio
import logging
import secrets

import httpx

from app import direct
from app.errors import UserError

log = logging.getLogger("shoutout.reports")
WAIT = 300  # секунд: отчёт по запросам Директ всегда готовит в очереди


def _num(value: str) -> float:
    return 0.0 if value in ("", "--") else float(value)


def parse(tsv: str) -> list[dict]:
    """Первая строка — названия столбцов. По каждой цели Директ возвращает свой столбец Conversions_<цель>_<атрибуция>."""
    lines = [x.split("\t") for x in tsv.splitlines() if x]
    out = []
    for row in lines[1:]:
        r = dict(zip(lines[0], row))
        out.append({**r, "shows": int(_num(r.get("Impressions", ""))), "clicks": int(_num(r.get("Clicks", ""))),
                    "cost": _num(r.get("Cost", "")),
                    "conversions": int(sum(_num(v) for k, v in r.items() if k.startswith("Conversions")))})
    return out


async def fetch(token: str, kind: str, cid: int, fields: list[str], goals: list[int] = (), with_vat: bool = False) -> list[dict]:
    params = {"SelectionCriteria": {"Filter": [{"Field": "CampaignId", "Operator": "IN", "Values": [str(cid)]}]},
              "FieldNames": [*fields, "Impressions", "Clicks", "Cost", *(["Conversions"] if goals else [])],
              "ReportName": f"shoutout-{cid}-{secrets.token_hex(6)}", "ReportType": kind, "DateRangeType": "ALL_TIME",
              "Format": "TSV", "IncludeVAT": "YES" if with_vat else "NO"}
    if goals:
        params |= {"Goals": [str(g) for g in goals], "AttributionModels": ["AUTO"]}
    resp = await download(token, params)
    if resp is None:
        raise UserError("Директ не успел подготовить отчёт. Обновите позже.")
    if resp.status_code != 200:
        log.warning("report %s: %s %s", kind, resp.status_code, resp.text[:300])
        raise UserError("Директ не отдал статистику. Попробуйте позже.")
    return parse(resp.content.decode("utf-8"))


async def download(token: str, params: dict, wait: int = WAIT) -> httpx.Response | None:
    """Ждёт отчёт в очереди Директа не дольше wait секунд. Ответ 200 или ошибка Директа; None — не успел."""
    headers = {"Authorization": f"Bearer {token}", "Accept-Language": "ru", "processingMode": "auto",
               "returnMoneyInMicros": "false", "skipReportHeader": "true", "skipReportSummary": "true"}
    waited = 0
    while waited < wait:
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                resp = await client.post(f"{direct.URL}/reports", json={"params": params}, headers=headers)
        except httpx.HTTPError:
            raise UserError("Директ не ответил на запрос статистики. Попробуйте позже.")
        if resp.status_code not in (201, 202):
            return resp
        pause = resp.headers.get("retryIn", "")
        pause = min(max(int(pause) if pause.isdigit() else 5, 3), 60)
        waited += pause
        await asyncio.sleep(pause)
    return None


async def spent(token: str, cid: int) -> float:
    """Без НДС: сравнивает автопауза, переводя в единицы утверждённой суммы сама."""
    return sum(r["cost"] for r in await fetch(token, "CAMPAIGN_PERFORMANCE_REPORT", cid, ["Date"]))


async def stats(token: str, cid: int, s: dict, keep: set[str], goals: list[int]) -> dict:
    """Настоящие цифры в том же виде, что и демо: правила корректировок не знают, откуда они."""
    days = await fetch(token, "CAMPAIGN_PERFORMANCE_REPORT", cid, ["Date"], goals, s.get("with_vat", False))
    by_ad = await fetch(token, "AD_PERFORMANCE_REPORT", cid, ["AdId"], goals, s.get("with_vat", False))
    queries = await fetch(token, "SEARCH_QUERY_PERFORMANCE_REPORT", cid, ["Query"], goals, s.get("with_vat", False))
    where = {ad: place for place, ad in (await direct.ad_ids(token, cid, s)).items()}
    metrics = ("shows", "clicks", "cost", "conversions")
    ads = []
    for r in by_ad:
        n, k = where.get(int(r["AdId"]), (None, None))  # объявление могли добавить в кабинете
        ads.append({"group": n, "ad": k, "id": int(r["AdId"]), **{m: r[m] for m in metrics}})
    total: dict[str, dict] = {}
    for r in queries:
        row = total.setdefault(r["Query"], {"query": r["Query"], **dict.fromkeys(metrics, 0)})
        for m in metrics:
            row[m] += r[m]
    return {"days": [{"date": r["Date"], **{m: r[m] for m in metrics}} for r in sorted(days, key=lambda r: r["Date"])],
            "ads": ads, "queries": sorted(total.values(), key=lambda r: -r["cost"]), "keep": sorted(keep),
            "groups": [{"name": g["name"], "phrases": g["phrases"], "ads": direct.variants(g)} for g in s["groups"]]}
