"""Прогноз Директа (API v4 Live, бесплатно). Только Поиск, цифры за месяц по данным прошлого месяца."""

import asyncio
import logging

import httpx

from app.errors import UserError

log = logging.getLogger("shoutout.forecast")
URL = "https://api.direct.yandex.ru/live/v4/json/"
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


async def request(token: str, phrases: list[str], regions: list[str]) -> dict:
    """Итог по спецразмещению. Отчёт удаляется: на кабинет хранится не больше пяти."""
    fid = await _call(token, "CreateNewForecast", {"Phrases": phrases[:100], "Currency": "RUB",
                                                  "GeoID": [int(r) for r in regions] or [225]})
    try:
        for pause in (3, 4, 5, 8, 10, 15, 20, 25):
            await asyncio.sleep(pause)
            status = next((f["StatusForecast"] for f in await _call(token, "GetForecastList")
                           if f["ForecastID"] == fid), None)
            if status == "Done":
                common = (await _call(token, "GetForecast", fid))["Common"]
                return {"shows": int(common["Shows"]), "clicks": int(common["PremiumClicks"]),
                        "cost": float(common["PremiumMin"])}
            if status == "Failed":
                break
        raise UserError("Директ не успел составить прогноз. Попробуйте позже.")
    finally:
        try:
            await _call(token, "DeleteForecastReport", fid)
        except UserError:
            pass


def estimate(monthly: dict, budget: int, days: int) -> dict:
    """Сколько кликов даст бюджет и хватит ли спроса, чтобы его потратить."""
    if not monthly["clicks"] or not monthly["cost"]:
        return {"clicks": 0, "cpc": 0, "spend": 0, "level": "nodata"}
    cpc = monthly["cost"] / monthly["clicks"]
    by_demand, by_budget = monthly["clicks"] * days / 30, budget / cpc
    clicks = min(by_demand, by_budget)
    level = "demand" if clicks * cpc < 0.7 * budget else "few" if clicks < 20 else "ok"
    return {"clicks": round(clicks), "cpc": round(cpc), "spend": round(clicks * cpc), "level": level}
