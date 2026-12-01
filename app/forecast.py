"""Прогноз Директа (API v4 Live, бесплатно). Только Поиск, цифры за месяц по данным прошлого месяца."""

import asyncio
import logging
from math import ceil

import httpx

from app.errors import UserError

log = logging.getLogger("shoutout.forecast")
URL = "https://api.direct.yandex.ru/live/v4/json/"
MAX_PHRASES = 100  # в одном прогнозе
MAX_DAYS = 90
ENOUGH = 0.9  # если Поиск потратит меньше этой доли суммы, спроса не хватает
FEW_CLICKS = 2  # при стольких переходах в месяц цена запроса ненадёжна
MIN_PER_DAY = 300  # ₽, MinDailyBudgetForPeriod из справочника Currencies


async def _call(token: str, method: str, param=None):
    body = {"method": method, "token": token, "locale": "ru"}
    if param is not None:
        body["param"] = param
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            data = (await client.post(URL, json=body)).json()
    except (httpx.HTTPError, ValueError):
        raise UserError("Директ не ответил на запрос прогноза. Попробуйте позже.")
    if "data" not in data:
        log.warning("forecast %s: %s %s", method, data.get("error_code"), data.get("error_str"))
        if data.get("error_code") == 31:
            raise UserError("В Директе уже пять незабранных прогнозов. Повторите через несколько минут.")
        raise UserError("Директ не смог составить прогноз. Попробуйте позже.")
    return data["data"]


def _phrase(p: dict) -> dict:
    """Прогноз по одному запросу. В Phrases PremiumMin — цена клика, а в Common — расход на все клики."""
    clicks, cpc = int(p.get("PremiumClicks") or 0), float(p.get("PremiumMin") or 0)
    return {"phrase": p["Phrase"], "shows": int(p.get("Shows") or 0), "clicks": clicks, "cpc": round(cpc) if clicks and cpc else None}


async def request(token: str, phrases: list[str], regions: list[str]) -> dict:
    """Итог по спецразмещению. Отчёт удаляется: на кабинет хранится не больше пяти."""
    fid = await _call(token, "CreateNewForecast", {"Phrases": phrases[:MAX_PHRASES], "Currency": "RUB",
                                                  "GeoID": [int(r) for r in regions]})
    try:
        for pause in (3, 4, 5, 8, 10, 15, 20, 25):
            await asyncio.sleep(pause)
            status = next((f["StatusForecast"] for f in await _call(token, "GetForecastList")
                           if f["ForecastID"] == fid), None)
            if status == "Done":
                data = await _call(token, "GetForecast", fid)
                common = data["Common"]
                return {"shows": int(common["Shows"]), "clicks": int(common["PremiumClicks"]),
                        "cost": float(common["PremiumMin"]), "asked": len(phrases),
                        "phrases": [_phrase(p) for p in data.get("Phrases") or []]}
            if status == "Failed":
                break
        raise UserError("Директ не успел составить прогноз. Попробуйте позже.")
    finally:
        try:
            await _call(token, "DeleteForecastReport", fid)
        except UserError:
            pass


def estimate(monthly: dict, limit: int, days: int) -> dict:
    """Сколько показов и кликов даст сумма, которая уйдёт в Директ, и хватит ли спроса, чтобы её потратить."""
    if not monthly["clicks"] or not monthly["cost"]:
        return {"clicks": 0, "cpc": 0, "spend": 0, "shows": 0, "ctr": 0, "full_days": None, "level": "nodata"}
    cpc = monthly["cost"] / monthly["clicks"]
    by_demand, by_budget = monthly["clicks"] * days / 30, limit / cpc
    clicks = min(by_demand, by_budget)
    level = "demand" if clicks * cpc < ENOUGH * limit else "few" if clicks < 20 else "ok"
    return {"clicks": round(clicks), "cpc": round(cpc), "spend": round(clicks * cpc), "level": level,
            "full_days": ceil(30 * limit / monthly["cost"]),  # за сколько дней Поиск потратит всю сумму
            "shows": round(monthly["shows"] * clicks / monthly["clicks"]),
            "ctr": round(100 * monthly["clicks"] / monthly["shows"], 1) if monthly["shows"] else 0}


def view(saved: dict | None, limit: int, days: int) -> dict | None:
    """Прогноз для показа. Пересчитывается из месячных цифр, чтобы старые планы тоже считались от реальной суммы."""
    if not saved or not saved.get("monthly"):
        return saved
    monthly = saved["monthly"]
    rows = sorted(monthly.get("phrases") or [], key=lambda p: (-(p["cpc"] or 0), p["phrase"]))
    return {**saved, **estimate(monthly, limit, days), "phrases": rows, "asked": monthly.get("asked", 0)}
