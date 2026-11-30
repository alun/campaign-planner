"""Черновик кампании в Директе (API v501). Здесь нет отправки на модерацию и запуска: черновик не показывается.

Каждый шаг сначала ищет уже созданное, поэтому повтор после сбоя не создаёт дубль.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from app import keywords
from app.errors import UserError

log = logging.getLogger("shoutout.direct")
URL = "https://api.direct.yandex.com/json/v501"
AUTO = "---autotargeting"
MICRO = 1_000_000
RESERVE, VAT = 0.9, 1.22  # запас 10%; суммы в API считаем без НДС, чтобы с налогом не выйти за утверждённую
UTM = "utm_source=yandex&utm_medium=cpc&utm_campaign={campaign_id}&utm_content={ad_id}&utm_term={keyword}"
# Автотаргетинг добавляется в группу сам и по умолчанию со всеми категориями
AUTOTARGETING = {"Categories": {"Exact": "YES", "Narrow": "YES", "Alternative": "NO", "Accessory": "NO", "Broader": "NO"},
                 "BrandOptions": {"WithoutBrands": "YES", "WithAdvertiserBrand": "YES", "WithCompetitorsBrand": "NO"}}
# По умолчанию Директ переписывает тексты и добавляет свои материалы
OFF = ("ALTERNATIVE_TEXTS_ENABLED", "AUTO_ASSETS_ENABLED")
# Настройки нет в документации, на запись API её не меняет (проверено 2026-11-30), поэтому только предупреждаем
AREA = ("реклама может показываться людям из других регионов, которые интересуются вашим городом "
        "(через API не выключается, проверьте настройку региона в кабинете)")
AGAIN = "Нажмите «Сохранить» ещё раз: уже созданное не задвоится."


async def call(token: str, service: str, method: str, params: dict) -> dict:
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(f"{URL}/{service}", json={"method": method, "params": params},
                                     headers={"Authorization": f"Bearer {token}", "Accept-Language": "ru"})
            data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("%s.%s: %s", service, method, type(e).__name__)
        raise UserError(f"Директ не ответил. {AGAIN}")
    if "result" not in data:
        err = data.get("error") or {}
        log.warning("%s.%s: %s %s %s", service, method, err.get("error_code"), err.get("error_string"), err.get("error_detail"))
        if err.get("error_code") == 53:
            raise UserError("Директ больше не принимает доступ. Подключите кабинет заново на главной странице.")
        raise UserError(f"Директ отклонил запрос: {err.get('error_detail') or err.get('error_string') or resp.status_code}.")
    return data["result"]


def ids(result: dict, key: str = "AddResults") -> list[int]:
    out, errors = [], []
    for r in result.get(key, []):
        if r.get("Errors") or "Id" not in r:
            errors += [e.get("Details") or e.get("Message") or "неизвестная ошибка" for e in r.get("Errors") or [{}]]
        else:
            out.append(r["Id"])
    if errors:
        raise UserError("Директ не принял: " + "; ".join(dict.fromkeys(errors)) + ".")
    return out


async def items(token: str, service: str, key: str, params: dict) -> list[dict]:
    out: list[dict] = []
    while True:
        page = await call(token, service, "get", {**params, "Page": {"Limit": 10000, "Offset": len(out)}})
        out += page.get(key, [])
        if "LimitedBy" not in page or not page.get(key):
            return out


def host(url: str) -> str:
    return (urlsplit(url if "//" in url else f"//{url}").hostname or "").removeprefix("www.")


def variants(g: dict) -> list[dict]:
    """Готовые объявления группы. В старых планах заголовки и тексты лежали отдельно."""
    if "ads" in g:
        return g["ads"]
    return [{"angle": None, "title": a, "text": b} for a, b in zip(g["titles"], g["texts"])][:3]


def limit(budget: int) -> int:
    """Сколько рублей записать в Директ, чтобы вместе с НДС не выйти за утверждённую сумму."""
    return int(budget * RESERVE / VAT)


def spec(plan: dict, url: str, kw: dict, marker: str, counter: int | None, today: date | None = None,
         networks: bool = True) -> dict:
    """Утверждённая версия кампании: сохраняется у нас и больше не меняется."""
    today = today or datetime.now(timezone(timedelta(hours=3))).date()
    start = today + timedelta(days=1)
    groups = [{"name": f"{n + 1}. {g['name']}"[:255], "phrases": [p["phrase"] for p in g["phrases"]],
               "ads": variants(a), "url": a.get("url") or url}
              for n, (g, a) in enumerate(zip(kw["groups"], plan["ads"]["groups"]))]
    cpc = (plan["forecast"] or {}).get("cpc")
    return {"name": f"Shoutout · {host(url)} · {marker}"[:255], "url": url, "limit": limit(plan["budget"]),
            "ceiling": round(cpc * 1.5) if cpc else None, "start": start.isoformat(),
            "end": (start + timedelta(days=plan["days"] - 1)).isoformat(), "regions": [int(r) for r in kw["region_ids"]],
            "minus": kw["minus_words"], "counter": counter, "callouts": plan["ads"]["callouts"], "networks": networks, "groups": groups}


def network(s: dict) -> str:
    return "NETWORK_DEFAULT" if s.get("networks", True) else "SERVING_OFF"


def campaign(s: dict) -> dict:
    strategy = {"CustomPeriodBudget": {"SpendLimit": s["limit"] * MICRO, "StartDate": s["start"], "EndDate": s["end"],
                                       "AutoContinue": "NO"}}
    if s["ceiling"]:
        strategy["BidCeiling"] = s["ceiling"] * MICRO
    unified = {"BiddingStrategy": {"Search": {"BiddingStrategyType": "WB_MAXIMUM_CLICKS", "WbMaximumClicks": strategy},
                                   "Network": {"BiddingStrategyType": network(s)}},
               "Settings": [{"Option": OFF[0], "Value": "NO"}], "AttributionModel": "AUTO"}
    if s["counter"]:
        unified["CounterIds"] = {"Items": [s["counter"]]}
    body = {"Name": s["name"], "StartDate": s["start"], "EndDate": s["end"], "TimeZone": "Europe/Moscow",
            "UnifiedCampaign": unified}
    if s["minus"]:
        body["NegativeKeywords"] = {"Items": s["minus"]}
    return body


async def _callouts(token: str, texts: list[str]) -> list[int]:
    if not texts:
        return []
    async def known() -> dict[str, int]:
        found = await items(token, "adextensions", "AdExtensions", {
            "SelectionCriteria": {"Types": ["CALLOUT"]}, "FieldNames": ["Id", "State"], "CalloutFieldNames": ["CalloutText"]})
        return {x["Callout"]["CalloutText"]: x["Id"] for x in found if x.get("State") != "DELETED"}
    have = await known()
    missing = [t for t in texts if t not in have]
    if missing:
        new = ids(await call(token, "adextensions", "add",
                             {"AdExtensions": [{"Callout": {"CalloutText": t}} for t in missing]}))
        have.update(zip(missing, new))
    return [have[t] for t in texts]


async def _group(token: str, cid: int, gid: int, g: dict, s: dict, callouts: list[int]) -> None:
    sel = {"SelectionCriteria": {"AdGroupIds": [gid]}}

    async def phrases() -> list[dict]:
        return await items(token, "keywords", "Keywords", {**sel, "FieldNames": ["Id", "Keyword"]})
    have = {k["Keyword"] for k in await phrases()}
    new = [p for p in g["phrases"] if p not in have]
    if new:
        ids(await call(token, "keywords", "add", {"Keywords": [{"AdGroupId": gid, "Keyword": p} for p in new]}))
    auto = next((k["Id"] for k in await phrases() if k["Keyword"] == AUTO), None)
    if auto:
        ids(await call(token, "keywords", "update", {"Keywords": [{"Id": auto, "AutotargetingSettings": AUTOTARGETING}]}),
            "UpdateResults")
    else:
        ids(await call(token, "keywords", "add", {"Keywords": [
            {"AdGroupId": gid, "Keyword": AUTO, "AutotargetingSettings": AUTOTARGETING}]}))
    have_ads = {tuple(rest) for _, *rest in await _ads(token, {"AdGroupIds": [gid]})}
    href, extra = g.get("url") or s["url"], {"AdExtensionIds": callouts} if callouts else {}
    # один заголовок и один текст: Директу нечего комбинировать, показывается то, что утвердил владелец
    missing = [{"AdGroupId": gid, "ResponsiveAd": {"Titles": [a["title"]], "Texts": [a["text"]], "Href": href, **extra}}
               for a in variants(g) if (a["title"], a["text"], href) not in have_ads]
    if missing:
        ids(await call(token, "ads", "add", {"Ads": missing}))


async def _ads(token: str, crit: dict) -> list[tuple]:
    """Группа, заголовки, тексты и ссылка каждого объявления; несколько строк склеиваются и с планом не совпадут."""
    found = await items(token, "ads", "Ads", {"SelectionCriteria": crit, "FieldNames": ["Id", "AdGroupId"],
                                              "ResponsiveAdFieldNames": ["Titles", "Texts", "Href"]})
    return [(a["AdGroupId"], " / ".join(x["Title"] for x in a["ResponsiveAd"]["Titles"]),
             " / ".join(x["Text"] for x in a["ResponsiveAd"]["Texts"]), a["ResponsiveAd"].get("Href")) for a in found]


async def find(token: str, name: str) -> dict | None:
    found = await items(token, "campaigns", "Campaigns", {"SelectionCriteria": {}, "FieldNames": ["Id", "Name", "Status"]})
    return next((c for c in found if c["Name"] == name), None)


async def save(token: str, s: dict, on_campaign) -> list[str]:
    """Создаёт недостающее и возвращает расхождения с утверждённой версией. on_campaign сохраняет номер сразу."""
    old = await find(token, s["name"])
    if old and old["Status"] != "DRAFT":
        raise UserError("Кампанию уже отправили на модерацию в кабинете Директа. Сервис её больше не меняет.")
    cid = old["Id"] if old else ids(await call(token, "campaigns", "add", {"Campaigns": [campaign(s)]}))[0]
    on_campaign(cid)
    have = {g["Name"]: g["Id"] for g in await items(token, "adgroups", "AdGroups", {
        "SelectionCriteria": {"CampaignIds": [cid]}, "FieldNames": ["Id", "Name"]})}
    callouts = await _callouts(token, s["callouts"])
    for g in s["groups"]:
        gid = have.get(g["name"]) or ids(await call(token, "adgroups", "add", {"AdGroups": [{
            "Name": g["name"], "CampaignId": cid, "RegionIds": s["regions"], "TrackingParams": UTM,
            "UnifiedAdGroup": {"OfferRetargeting": "NO"}}]}))[0]
        await _group(token, cid, gid, g, s, callouts)
    return await check(token, cid, s)


async def check(token: str, cid: int, s: dict) -> list[str]:
    """Читаем кампанию обратно: что в кабинете отличается от утверждённого."""
    crit = {"SelectionCriteria": {"CampaignIds": [cid]}}
    found = await items(token, "campaigns", "Campaigns", {
        "SelectionCriteria": {"Ids": [cid]}, "FieldNames": ["Id", "Status", "NegativeKeywords"],
        "UnifiedCampaignFieldNames": ["BiddingStrategy", "CounterIds", "Settings"]})
    if not found:
        return ["кампания не найдена в кабинете"]
    c, want, out = found[0], campaign(s), []
    u = c.get("UnifiedCampaign") or {}
    search = (u.get("BiddingStrategy") or {}).get("Search") or {}
    got = search.get("WbMaximumClicks") or {}
    need = want["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]
    if search.get("BiddingStrategyType") != "WB_MAXIMUM_CLICKS" or got.get("CustomPeriodBudget") != need["CustomPeriodBudget"]:
        out.append("бюджет или срок")
    if ((u.get("BiddingStrategy") or {}).get("Network") or {}).get("BiddingStrategyType") != network(s):
        out.append("показы на сайтах-партнёрах")
    if got.get("BidCeiling") != need.get("BidCeiling"):
        out.append("предел цены клика")
    if s["counter"] not in ((u.get("CounterIds") or {}).get("Items") or []) + [None]:
        out.append("счётчик Метрики")
    # Директ сам оставляет одну форму слова («бесплатный» и «бесплатно»), это не расхождение
    minus = set((c.get("NegativeKeywords") or {}).get("Items") or [])
    if minus - set(s["minus"]) or {keywords.stem(w) for w in minus} != {keywords.stem(w) for w in s["minus"]}:
        out.append("минус-слова")
    settings = {x["Option"]: x["Value"] for x in u.get("Settings") or []}
    if settings.get(OFF[0]) != "NO":
        out.append("Директ может переписывать тексты")
    if settings.get(OFF[1]) == "YES":
        out.append("Директ может добавлять свои заголовки и картинки")
    if settings.get("ENABLE_AREA_OF_INTEREST_TARGETING") == "YES":
        out.append(AREA)
    groups = await items(token, "adgroups", "AdGroups", {**crit, "FieldNames": ["Id", "Name", "RegionIds"]})
    if {g["Name"] for g in groups} != {g["name"] for g in s["groups"]}:
        out.append("группы")
    if any(set(g["RegionIds"]) != set(s["regions"]) for g in groups):
        out.append("регионы показа")
    phrases = await items(token, "keywords", "Keywords", {
        **crit, "FieldNames": ["Id", "Keyword", "AutotargetingCategories"]})
    if {k["Keyword"] for k in phrases} - {AUTO} != {p for g in s["groups"] for p in g["phrases"]}:
        out.append("фразы")
    names = {g["Id"]: g["Name"] for g in groups}
    got_ads = sorted((names.get(gid), *rest) for gid, *rest in await _ads(token, {"CampaignIds": [cid]}))
    if got_ads != sorted((g["name"], a["title"], a["text"], g.get("url") or s["url"]) for g in s["groups"] for a in variants(g)):
        out.append("объявления")
    auto = [k for k in phrases if k["Keyword"] == AUTO]
    if len(auto) != len(groups) or any({x["Category"] for x in (k.get("AutotargetingCategories") or {}).get("Items", [])
                                        if x["Value"] == "YES"} - {"EXACT"} for k in auto):
        out.append("автотаргетинг шире, чем задано")
    return out
