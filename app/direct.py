"""Кампания в Директе (API v501). save только создаёт черновик; модерацию, запуск и паузу вызывает app/launch.py.

Каждый шаг сначала ищет уже созданное, поэтому повтор после сбоя не создаёт дубль.
"""

import asyncio
import base64
import logging
import weakref
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from app import keywords
from app.errors import UserError

log = logging.getLogger("shoutout.direct")
URL = "https://api.direct.yandex.com/json/v501"
AUTO = "---autotargeting"
MICRO = 1_000_000
# Запас 10%. Суммы в кабинете без НДС: если владелец вводит сумму с НДС (настройка в кабинете сервиса), налог вычитаем
RESERVE, TAX = 0.9, 1.22
UTM = "utm_source=yandex&utm_medium=cpc&utm_campaign={campaign_id}&utm_content={ad_id}&utm_term={keyword}"
# Автотаргетинг добавляется в группу сам и по умолчанию со всеми категориями
AUTOTARGETING = {"Categories": {"Exact": "YES", "Narrow": "YES", "Alternative": "NO", "Accessory": "NO", "Broader": "NO"},
                 "BrandOptions": {"WithoutBrands": "YES", "WithAdvertiserBrand": "YES", "WithCompetitorsBrand": "NO"}}
# По умолчанию Директ переписывает тексты и добавляет свои материалы
OFF = ("ALTERNATIVE_TEXTS_ENABLED", "AUTO_ASSETS_ENABLED")
# Организации Яндекс Бизнеса мы не привязываем, товарного фида нет: без них эти места бесполезны. По умолчанию всё включено
PLACES = {"SearchResults": "YES", "DynamicPlaces": "YES", "ProductGallery": "NO", "Maps": "NO", "SearchOrganizationList": "NO"}
MAX_FILES = 5  # картинок у одного объявления
AGAIN = "Нажмите «Сохранить» ещё раз: уже созданное не задвоится."


class NotFound(UserError):
    pass


_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()


def _client() -> httpx.AsyncClient:
    """Один клиент на цикл событий: соединение с API переиспользуется, без нового TLS на каждый запрос."""
    loop = asyncio.get_running_loop()
    c = _clients.get(loop)
    if c is None or c.is_closed:
        c = _clients[loop] = httpx.AsyncClient(timeout=60)
    return c


PARALLEL = 4  # Директ отвечает ошибкой 506, если одновременных запросов от пользователя больше пяти
_gates: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]]" = weakref.WeakKeyDictionary()


def _gate(token: str) -> asyncio.Semaphore:
    gates = _gates.setdefault(asyncio.get_running_loop(), {})
    if token not in gates:
        if len(gates) > 1000:
            gates.clear()
        gates[token] = asyncio.Semaphore(PARALLEL)
    return gates[token]


async def call(token: str, service: str, method: str, params: dict) -> dict:
    try:
        async with _gate(token):
            resp = await _client().post(f"{URL}/{service}", json={"method": method, "params": params},
                                        headers={"Authorization": f"Bearer {token}", "Accept-Language": "ru"})
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("%s.%s: %s", service, method, type(e).__name__)
        raise UserError(f"Директ не ответил. {AGAIN}")
    if "result" not in data:
        err = data.get("error") or {}
        log.warning("%s.%s: %s %s %s", service, method, err.get("error_code"), err.get("error_string"), err.get("error_detail"))
        if err.get("error_code") == 53:
            raise UserError("Директ больше не принимает доступ. Подключите кабинет заново в настройках.")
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


def vat(with_vat: bool | None) -> float:
    """Во сколько раз утверждённая сумма больше денег кабинета: 1,22, если владелец вводит бюджет с НДС."""
    return TAX if with_vat else 1.0


def limit(budget: int, with_vat: bool = False) -> int:
    """Сколько рублей записать в Директ, чтобы не выйти за утверждённую сумму."""
    return int(budget * RESERVE / vat(with_vat))


def campaign_name(url: str, marker: str, name: str | None = None) -> str:
    """Метка в конце — чтобы при повторе найти уже созданную кампанию, а не создать вторую."""
    return f"{name} · {marker}"[:255] if name else f"Shoutout · {host(url)} · {marker}"[:255]


def spec(plan: dict, url: str, kw: dict, marker: str, counter: int | None, today: date | None = None,
         networks: bool = True) -> dict:
    """Утверждённая версия кампании: сохраняется у нас и больше не меняется."""
    today = today or datetime.now(timezone(timedelta(hours=3))).date()
    start = today + timedelta(days=1)
    kw = keywords.arrange(kw, plan["ads"].get("layout"))
    groups = [{"name": f"{n + 1}. {g['name']}"[:255], "phrases": [p["phrase"] for p in g["phrases"]],
               "ads": variants(a), "url": a.get("url") or url}
              for n, (g, a) in enumerate(zip(kw["groups"], plan["ads"]["groups"]))]
    cpc = (plan["forecast"] or {}).get("cpc")
    return {"name": campaign_name(url, marker, plan.get("name")), "marker": marker, "url": url, "limit": limit(plan["budget"], plan.get("with_vat")),
            "with_vat": bool(plan.get("with_vat")), "ceiling": round(cpc * 1.5) if cpc else None, "start": start.isoformat(),
            "end": (start + timedelta(days=plan["days"] - 1)).isoformat(), "regions": [int(r) for r in kw["region_ids"]],
            "minus": kw["minus_words"], "counter": counter, "callouts": plan["ads"]["callouts"],
            "sitelinks": plan["ads"].get("sitelinks", []), "networks": networks, "places": PLACES,
            "groups": groups}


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
    if s.get("places"):
        side = unified["BiddingStrategy"]
        side["Search"]["PlacementTypes"] = s["places"]
        side["Network"]["PlacementTypes"] = {"Network": "YES" if s.get("networks", True) else "NO", "Maps": s["places"]["Maps"]}
    if s["counter"]:
        unified["CounterIds"] = {"Items": [s["counter"]]}
    body = {"Name": s["name"], "StartDate": s["start"], "EndDate": s["end"], "TimeZone": "Europe/Moscow",
            "UnifiedCampaign": unified}
    if s["minus"]:
        body["NegativeKeywords"] = {"Items": s["minus"]}
    return body


async def _callouts(token: str, texts: list[str], create: bool = True) -> list[int]:
    if not texts:
        return []
    async def known() -> dict[str, int]:
        found = await items(token, "adextensions", "AdExtensions", {
            "SelectionCriteria": {"Types": ["CALLOUT"]}, "FieldNames": ["Id", "State"], "CalloutFieldNames": ["CalloutText"]})
        return {x["Callout"]["CalloutText"]: x["Id"] for x in found if x.get("State") != "DELETED"}
    have = await known()
    missing = [t for t in texts if t not in have]
    if missing and create:
        new = ids(await call(token, "adextensions", "add",
                             {"AdExtensions": [{"Callout": {"CalloutText": t}} for t in missing]}))
        have.update(zip(missing, new))
    return [have[t] for t in texts if t in have]


async def _sitelinks(token: str, links: list[dict]) -> list[int]:
    """Наборы быстрых ссылок в кабинете с таким же содержанием. Набор в Директе не редактируется."""
    def key(rows: list[dict]) -> list[tuple]:
        return [(x["Title"], x.get("Description") or "", (x.get("Href") or "").rstrip("/")) for x in rows]
    want = key(sitelink_rows(links))
    found = await items(token, "sitelinks", "SitelinksSets", {
        "FieldNames": ["Id"], "SitelinkFieldNames": ["Title", "Href", "Description"]})
    return [x["Id"] for x in found if key(x["Sitelinks"]) == want]


def sitelink_rows(links: list[dict]) -> list[dict]:
    return [{"Title": x["title"], "Href": x["url"], **({"Description": x["text"]} if x["text"] else {})} for x in links]


async def _sitelink_set(token: str, links: list[dict]) -> int | None:
    if not links:
        return None
    have = await _sitelinks(token, links)
    return have[0] if have else ids(await call(token, "sitelinks", "add", {
        "SitelinksSets": [{"Sitelinks": sitelink_rows(links)}]}))[0]


async def _group(token: str, cid: int, gid: int, g: dict, s: dict, callouts: list[int], links: int | None) -> None:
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
    have_ads = {_pair(a) for a in await _ads(token, {"AdGroupIds": [gid]})}
    href, extra = g.get("url") or s["url"], {"AdExtensionIds": callouts} if callouts else {}
    if links:
        extra["SitelinkSetId"] = links
    if hashes := group_hashes(s, g):
        extra["AdImageHashes"] = hashes
    # один заголовок и один текст: Директу нечего комбинировать, показывается то, что утвердил владелец
    missing = [{"AdGroupId": gid, "ResponsiveAd": {"Titles": [a["title"]], "Texts": [a["text"]], "Href": href, **extra}}
               for a in variants(g) if (a["title"], a["text"], href.rstrip("/")) not in have_ads]
    if missing:
        ids(await call(token, "ads", "add", {"Ads": missing}))


async def _ads(token: str, crit: dict) -> list[dict]:
    found = await items(token, "ads", "Ads", {"SelectionCriteria": crit, "FieldNames": ["Id", "AdGroupId", "State"],
                                              "ResponsiveAdFieldNames": ["Titles", "Texts", "Href", "AdExtensions", "SitelinkSetId", "AdImages"]})
    if any(not a.get("ResponsiveAd") for a in found):
        raise UserError("Директ не показал содержание объявлений.")
    return found


def _pair(a: dict) -> tuple[str, str, str]:
    """Заголовок, текст и ссылка; несколько строк склеиваются и с планом не совпадут."""
    ad = a["ResponsiveAd"]
    return (" / ".join(x["Title"] for x in ad.get("Titles") or []), " / ".join(x["Text"] for x in ad.get("Texts") or []),
            (ad.get("Href") or "").rstrip("/"))


async def find(token: str, name: str) -> dict | None:
    found = await items(token, "campaigns", "Campaigns", {"SelectionCriteria": {}, "FieldNames": ["Id", "Name", "Status"]})
    return next((c for c in found if c["Name"] == name), None)


async def upload(token: str, images: list[tuple[str, bytes]]) -> list[str]:
    """Картинки в кабинет. Одинаковый файл Директ хранит один раз, поэтому повтор после сбоя не плодит копий."""
    hashes = []
    for name, data in images:  # Директ советует не больше трёх за вызов; по одной проще понять, какая не прошла
        r = (await call(token, "adimages", "add", {"AdImages": [{"ImageData": base64.b64encode(data).decode(), "Name": name[:255]}]}))
        r = (r.get("AddResults") or [{}])[0]
        if r.get("Errors") or not r.get("AdImageHash"):
            raise UserError("Директ не принял картинку: " + "; ".join(e.get("Details") or e.get("Message") or "" for e in r.get("Errors") or [{}]) + ".")
        hashes.append(r["AdImageHash"])
    return hashes


def group_hashes(s: dict, g: dict) -> list[str]:
    """Картинки группы. В черновиках до привязки к группам был один список на всю кампанию."""
    return g["image_hashes"] if "image_hashes" in g else s.get("image_hashes") or []


def image_hashes(ad: dict) -> set[str]:
    """Хеши картинок объявления. Директ отдаёт их как {"Items": [{"ImageHash": …}]}."""
    found = ad["ResponsiveAd"].get("AdImages") or []
    if isinstance(found, dict):
        found = found.get("Items") or []
    return {x.get("ImageHash") or x.get("AdImageHash") if isinstance(x, dict) else x for x in found}


async def save(token: str, s: dict, on_campaign, images: dict[int, list[tuple[str, bytes]]] | None = None,
               on_images=None) -> list[str]:
    """Создаёт недостающее и возвращает расхождения с утверждённой версией. on_campaign сохраняет номер сразу.
    images — файлы картинок по их номерам, а в группах spec["groups"][i]["images"] — какие из них к этой группе.
    on_images получает загруженные картинки каждой группы: по ним потом сверяем объявления."""
    old = await find(token, s["name"])
    if old and old["Status"] != "DRAFT":
        raise UserError("Кампанию уже отправили на модерацию в кабинете Директа. Сервис её больше не меняет.")
    cid = old["Id"] if old else ids(await call(token, "campaigns", "add", {"Campaigns": [campaign(s)]}))[0]
    on_campaign(cid)
    if images:
        uploaded = {i: await upload(token, f) for i, f in images.items()}
        s = {**s, "groups": [{**g, "image_hashes": [h for i in g.get("images") or [] for h in uploaded.get(i, [])][:MAX_FILES]}
                             for g in s["groups"]]}
        if on_images:
            on_images([g["image_hashes"] for g in s["groups"]])
    have = {g["Name"]: g["Id"] for g in await items(token, "adgroups", "AdGroups", {
        "SelectionCriteria": {"CampaignIds": [cid]}, "FieldNames": ["Id", "Name"]})}
    callouts = await _callouts(token, s["callouts"])
    links = await _sitelink_set(token, s.get("sitelinks") or [])
    for g in s["groups"]:
        gid = have.get(g["name"]) or ids(await call(token, "adgroups", "add", {"AdGroups": [{
            "Name": g["name"], "CampaignId": cid, "RegionIds": s["regions"], "TrackingParams": UTM,
            "UnifiedAdGroup": {"OfferRetargeting": "NO"}}]}))[0]
        await _group(token, cid, gid, g, s, callouts, links)
    return await check(token, cid, s)


async def check(token: str, cid: int, s: dict, geo: dict | None = None) -> list[str]:
    """Читаем кампанию обратно: что в кабинете отличается от утверждённого.

    geo — «регион на карте», заданный через сервис (`drafts.geo`): если задан, регион сверяем с ним (с регионом точки),
    а не с городами плана. Так настройка радиуса, сделанная нами, не считается расхождением; изменение в Директе отдельно —
    считается (RegionIds станут другими)."""
    crit = {"SelectionCriteria": {"CampaignIds": [cid]}}
    # чтения друг от друга не зависят: идут одновременно, страница ждёт самое долгое, а не сумму
    found, groups, phrases = await asyncio.gather(
        items(token, "campaigns", "Campaigns", {
            "SelectionCriteria": {"Ids": [cid]}, "FieldNames": ["Id", "Status", "NegativeKeywords"],
            "UnifiedCampaignFieldNames": ["BiddingStrategy", "CounterIds", "Settings"],
            "UnifiedCampaignSearchStrategyPlacementTypesFieldNames": list(PLACES)}),
        items(token, "adgroups", "AdGroups", {**crit, "FieldNames": ["Id", "Name", "RegionIds"]}),
        items(token, "keywords", "Keywords", {**crit, "FieldNames": ["Id", "Keyword"]}))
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
    places = search.get("PlacementTypes") or {}
    if any(places.get(k) != v for k, v in (s.get("places") or {}).items()):
        out.append("места показа в Поиске")
    if got.get("BidCeiling") != need.get("BidCeiling"):
        out.append("предел цены клика")
    if s["counter"] not in ((u.get("CounterIds") or {}).get("Items") or []) + [None]:
        out.append("счётчик Метрики")
    # Директ сам оставляет одну форму слова («бесплатный» и «бесплатно»), это не расхождение
    minus = set((c.get("NegativeKeywords") or {}).get("Items") or [])
    if minus - set(s["minus"]) or any(not any(keywords.same_word(w, m) for m in minus) for w in s["minus"]):
        out.append("минус-слова")
    settings = {x["Option"]: x["Value"] for x in u.get("Settings") or []}
    if settings.get(OFF[0]) != "NO":
        out.append("Директ может переписывать тексты")
    if settings.get(OFF[1]) == "YES":
        out.append("Директ может добавлять свои заголовки и картинки")
    if {g["Name"] for g in groups} != {g["name"] for g in s["groups"]}:
        out.append("группы")
    want_regions = set((geo or {}).get("region_ids") or s["regions"])
    if any(set(g["RegionIds"]) != want_regions for g in groups):
        out.append("регионы показа")
    # повтор с теми же словами в другой форме или порядке («доставка воков» при «вок доставка») Директ не создаёт.
    # Минусы, вшитые в фразу при сейве группы (ЕПК-«исключения запросов»), для сверки отбрасываем — важна базовая фраза.
    have = {keywords.base_phrase(k["Keyword"]) for k in phrases} - {AUTO, ""}
    want = {p for g in s["groups"] for p in g["phrases"]}
    if have - want or any(not any(keywords.same_phrase(p, h) for h in have) for p in want - have):
        out.append("фразы")
    # черновик уже создан: если содержание не прочиталось, говорим об этом, а не считаем сохранение сорванным
    checks = ((_check_ads, "тексты объявлений прочитать не удалось"), (_check_auto, "настройки автотаргетинга прочитать не удалось"))
    for (_, unread), got in zip(checks, await asyncio.gather(*(f(token, crit, groups, s) for f, _ in checks), return_exceptions=True)):
        if isinstance(got, UserError):
            log.warning("campaign %s: %s: %s", cid, unread, got)
            out.append(unread)
        elif isinstance(got, BaseException):
            raise got
        else:
            out += got
    return out


def _off(s: dict) -> set[tuple[str, str, str]]:
    """Объявления, которые владелец отключил: группа, заголовок, текст."""
    return {(s["groups"][n]["name"], ad["title"], ad["text"]) for n, k in s.get("off") or [] for ad in [variants(s["groups"][n])[k]]}


async def ad_ids(token: str, cid: int, s: dict) -> dict[tuple[int, int], int]:
    """Номера объявлений в кабинете по месту в плане: (группа, объявление)."""
    crit = {"CampaignIds": [cid]}
    groups = {g["Id"]: g["Name"] for g in await items(token, "adgroups", "AdGroups", {"SelectionCriteria": crit, "FieldNames": ["Id", "Name"]})}
    place = {(g["name"], a["title"], a["text"]): (n, k) for n, g in enumerate(s["groups"]) for k, a in enumerate(variants(g))}
    found = {(groups.get(a["AdGroupId"]), *_pair(a)[:2]): a["Id"] for a in await _ads(token, crit)}
    return {place[key]: found[key] for key in found if key in place}


async def change(token: str, cid: int, old: dict, new: dict) -> None:
    """Внести правку в кабинет: минус-слова, предел цены клика, отключённые объявления. Верим не ответу, а прочитанному."""
    wrong = await check(token, cid, old)
    if wrong and await check(token, cid, new):  # совпало с новой версией — прошлая попытка дошла, но ответ потерялся
        raise UserError("В кабинете отличается от утверждённого: " + "; ".join(wrong) + ". Верните как было или создайте новый план.")
    body: dict = {}
    if new["minus"] != old["minus"]:
        body["NegativeKeywords"] = {"Items": new["minus"]} if new["minus"] else None
    if new["ceiling"] != old["ceiling"]:
        body["UnifiedCampaign"] = {"BiddingStrategy": campaign(new)["UnifiedCampaign"]["BiddingStrategy"]}
    if body:
        ids(await call(token, "campaigns", "update", {"Campaigns": [{"Id": cid, **body}]}), "UpdateResults")
    was, now = ({tuple(x) for x in s.get("off") or []} for s in (old, new))
    if was != now:
        have = await ad_ids(token, cid, new)
        for method, places in (("suspend", now - was), ("resume", was - now)):
            if places:
                if places - set(have):
                    raise UserError("Объявление не нашлось в кабинете.")
                ids(await call(token, "ads", method, {"SelectionCriteria": {"Ids": [have[x] for x in sorted(places)]}}),
                    {"suspend": "SuspendResults", "resume": "ResumeResults"}[method])
    wrong = await check(token, cid, new)
    if wrong:
        raise UserError("Директ принял правку, но в кабинете отличается: " + "; ".join(wrong) + ".")


async def _check_ads(token: str, crit: dict, groups: list[dict], s: dict) -> list[str]:
    names, out = {g["Id"]: g["Name"] for g in groups}, []
    links = s.get("sitelinks") or []
    found, callouts, sets = await asyncio.gather(_ads(token, crit["SelectionCriteria"]), _callouts(token, s["callouts"], create=False),
                                                 _sitelinks(token, links) if links else asyncio.sleep(0, [None]))
    callouts = set(callouts)
    want = sorted((g["name"], a["title"], a["text"], (g.get("url") or s["url"]).rstrip("/")) for g in s["groups"] for a in variants(g))
    if sorted((names.get(a["AdGroupId"], ""), *_pair(a)) for a in found) != want:
        out.append("объявления")
    if any((a.get("State") == "SUSPENDED") != ((names.get(a["AdGroupId"], ""), *_pair(a)[:2]) in _off(s)) for a in found):
        out.append("отключённые объявления")
    if len(callouts) != len(set(s["callouts"])) or any(
            {x["AdExtensionId"] for x in a["ResponsiveAd"].get("AdExtensions") or []} != callouts for a in found):
        out.append("уточнения")
    if any(a["ResponsiveAd"].get("SitelinkSetId") not in sets for a in found):
        out.append("быстрые ссылки")
    if "image_hashes" in s or any("image_hashes" in g for g in s["groups"]):
        want = {g["name"]: set(group_hashes(s, g)) for g in s["groups"]}
        if any(image_hashes(a) != want.get(names.get(a["AdGroupId"], ""), set()) for a in found):
            out.append("картинки")
    return out


async def _check_auto(token: str, crit: dict, groups: list[dict], s: dict) -> list[str]:
    found = await items(token, "keywords", "Keywords", {
        **crit, "FieldNames": ["Id", "Keyword", "AdGroupId"],
        "AutotargetingSettingsCategoriesFieldNames": list(AUTOTARGETING["Categories"]),
        "AutotargetingSettingsBrandOptionsFieldNames": list(AUTOTARGETING["BrandOptions"])})
    auto = [k for k in found if k["Keyword"] == AUTO]
    if any(not k.get("AutotargetingSettings") for k in auto):
        raise UserError("В ответе нет настроек автотаргетинга.")
    wide = any((k["AutotargetingSettings"].get(part) or {}).get(name) != "NO"
               for k in auto for part, options in AUTOTARGETING.items() for name, value in options.items() if value == "NO")
    return ["автотаргетинг шире, чем задано"] if wide or len(auto) != len(groups) else []


async def status(token: str, cid: int) -> dict:
    found = await items(token, "campaigns", "Campaigns", {
        "SelectionCriteria": {"Ids": [cid]}, "FieldNames": ["Id", "Status", "State", "StatusClarification"]})
    if not found:
        raise NotFound("Кампания не найдена в кабинете.")
    return found[0]


async def statuses(token: str, cids: list[int]) -> dict[int, dict]:
    """Статусы кампаний для списка одним запросом. Удалённых в кабинете в ответе нет."""
    found = await items(token, "campaigns", "Campaigns", {
        "SelectionCriteria": {"Ids": cids}, "FieldNames": ["Id", "Status", "State"]}) if cids else []
    return {c["Id"]: c for c in found}


AD_STATUS = {"DRAFT": "Черновик", "MODERATION": "На модерации", "PREACCEPTED": "Допущено, проверка продолжается",
             "ACCEPTED": "Принято", "REJECTED": "Отклонено"}


async def _statuses(token: str, cid: int) -> list[dict]:
    return await items(token, "ads", "Ads", {"SelectionCriteria": {"CampaignIds": [cid]}, "FieldNames": ["Id", "Status", "StatusClarification"],
                                             "ResponsiveAdFieldNames": ["Titles", "Texts", "Href"]})


async def ad_statuses(token: str, cid: int) -> list[dict]:
    return [{"title": _pair(a)[0] if a.get("ResponsiveAd") else f"№ {a['Id']}", "label": AD_STATUS.get(a["Status"], "Неизвестно"),
             "why": a.get("StatusClarification") if a["Status"] == "REJECTED" else None} for a in await _statuses(token, cid)]


async def draft_ads(token: str, cid: int) -> list[int]:
    return [a["Id"] for a in await _statuses(token, cid) if a["Status"] == "DRAFT"]


async def moderate(token: str, ad_ids: list[int]) -> None:
    ids(await call(token, "ads", "moderate", {"SelectionCriteria": {"Ids": ad_ids}}), "ModerateResults")


async def switch(token: str, cid: int, method: str) -> None:
    """suspend или resume. Верим не ответу, а прочитанному состоянию."""
    key = {"suspend": "SuspendResults", "resume": "ResumeResults"}[method]
    ids(await call(token, "campaigns", method, {"SelectionCriteria": {"Ids": [cid]}}), key)
    if ((await status(token, cid))["State"] == "SUSPENDED") != (method == "suspend"):
        raise UserError("Директ принял команду, но состояние кампании не изменилось. Проверьте её в кабинете.")


async def rename(token: str, cid: int, name: str) -> None:
    ids(await call(token, "campaigns", "update", {"Campaigns": [{"Id": cid, "Name": name}]}), "UpdateResults")


async def set_limit(token: str, cid: int, s: dict) -> None:
    side = campaign(s)["UnifiedCampaign"]["BiddingStrategy"]
    ids(await call(token, "campaigns", "update", {"Campaigns": [{"Id": cid, "UnifiedCampaign": {"BiddingStrategy": side}}]}),
        "UpdateResults")
    if "бюджет или срок" in await check(token, cid, s):
        raise UserError("Директ принял новую сумму, но в кабинете она не изменилась.")
