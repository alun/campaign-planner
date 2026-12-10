"""VK Реклама за общим интерфейсом площадки (app/platforms/__init__.py; specs/vk-ads.md, ВК-07–ВК-15; docs/vk-ads.md).

Запросы идут токеном кабинета сервиса с `?sudo=<username>` кабинета владельца (app/vk.py), поэтому `conn` — username.
Кампания = `ad_plan`, группа = `ad_group`, объявление = `banner`. Кампания создаётся на паузе (`blocked`), объявления
при этом сразу уходят на модерацию: отдельного шага «отправить на модерацию» у VK нет (проверено 08.12.2026).
"""

import io
import math

from PIL import Image as Pil
from sqlalchemy import select

from app import direct, vk, yandex
from app.db import VkAccount, get_session
from app.errors import UserError

NAME = "vk_ads"
TITLE = "VK Реклама"
WHERE = "в VK Рекламе"
AGAIN = "Нажмите «Сохранить» ещё раз: уже созданное не задвоится."
NotFound = vk.NotFound
RESERVE = direct.RESERVE  # как в Директе: лимит — 90% утверждённого, без НДС (ВК-15)
MIN_LIMIT, STEP = 500, 100  # currencies.json, RUB, 08.12.2026: min_budget_limit и budget_limit_step
TITLE_MAX, TEXT_MAX = 40, 90
# «О рекламодателе» в объявлении: продавец при дистанционной продаже товаров (закон о рекламе), иначе модерация отклонит.
# Имя поля прочитано из объявления, заполненного в кабинете VK, 08.12.2026
ABOUT, ABOUT_MAX = "about_company_115", 115
# Радиус от точки (targetings.geo.local_geo): VK принимает 500–50 000 м, точки заменяют регионы (проверено 08.12.2026)
RADIUS_MIN, RADIUS_MAX = 500, 50_000


def _point(form: dict) -> dict | None:
    """Точка и радиус из формы плана или None, если выбраны города."""
    def one(k: str) -> str:
        return ((form.get(k) or [""])[0]).strip()
    if one("geo_mode") != "radius":
        return None
    try:
        lat, lng, km = float(one("lat")), float(one("lng")), float(one("radius_km"))
    except ValueError:
        raise UserError("Поставьте точку на карте и выберите радиус — или переключитесь на города.")
    radius = round(km * 1000)
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or not RADIUS_MIN <= radius <= RADIUS_MAX:
        raise UserError(f"Радиус — от {RADIUS_MIN / 1000:g} до {RADIUS_MAX // 1000} км.")
    return {"lat": round(lat, 6), "lng": round(lng, 6), "radius": radius, "label": " ".join(one("label").split())[:255]}


def _geo(s: dict) -> dict:
    p = s.get("point")
    if p:
        return {"local_geo": {"locations": [{k: p[k] for k in ("lat", "lng", "radius", "label")}], "visit_type": "all"}}
    return {"regions": s["regions"]}


def _same_geo(got: dict, s: dict) -> bool:
    p = s.get("point")
    if not p:
        return not got.get("local_geo") and sorted(got.get("regions") or []) == sorted(s["regions"])
    locs = (got.get("local_geo") or {}).get("locations") or []
    return not got.get("regions") and len(locs) == 1 and round(locs[0].get("lat", 0), 5) == round(p["lat"], 5) \
        and round(locs[0].get("lng", 0), 5) == round(p["lng"], 5) and int(locs[0].get("radius") or 0) == p["radius"]
# пакет «Сайт», оплата за клик; номер не вписываем: у двух таких пакетов VK уже закрыл создание кампаний
PACKAGE = "or_tt_crossdevice_site_multiformat_all_cpc_conversions"
UTM = "utm_source=vk&utm_medium=cpc&utm_campaign={{ad_plan_id}}&utm_content={{banner_id}}"
ALL_RUSSIA = 188
SMALL_WIDE = True  # VK нужны оба формата у каждой картинки; _fit сам растянет до 1080×607
SIZES = {"icon_256x256": (256, 256), "image_600x600": (600, 600), "image_1080x607": (1080, 607)}
MODERATION = {"pending": "На модерации", "allowed": "Принято", "banned": "Отклонено"}
ISSUES = {"NO_MONEY": "на балансе кабинета нет денег", "ON_MODERATION": "объявления на модерации",
          "NO_ALLOWED_BANNERS": "нет одобренных объявлений", "AD_PLAN_OUT_OF_DATE_START": "дата начала ещё не наступила",
          "AD_PLAN_OUT_OF_DATE_END": "срок кампании закончился"}
_package: dict = {}


def metrika_token(user_id: int) -> str | None:
    """Метрика — через Яндекс: токен подключённого кабинета Директа (он выдан и на Метрику)."""
    from app.platforms import direct as yandex_direct
    acc = yandex_direct.account(user_id)
    return yandex_direct.conn(acc) if acc else None


def account(user_id: int) -> VkAccount | None:
    with get_session() as s:
        return s.scalar(select(VkAccount).where(VkAccount.user_id == user_id, VkAccount.status == "connected"))


def conn(acc: VkAccount) -> "str | vk.Own":
    """username для ?sudo= (доступ кабинету сервиса) или vk.Own (свои ключи владельца)."""
    return vk.conn(acc)


# --- деньги

def limit(budget: int, with_vat: bool = False) -> int:
    """Лимит кампании в VK: 90% утверждённого без НДС, вниз до шага VK."""
    return int(budget * RESERVE / direct.vat(with_vat)) // STEP * STEP


def least(days: int, with_vat: bool = False) -> int:
    """Наименьшая утверждённая сумма, при которой лимит не ниже минимума VK. Минимум VK — на весь срок, не на день."""
    budget = math.ceil(MIN_LIMIT * direct.vat(with_vat) / RESERVE)
    while limit(budget, with_vat) < MIN_LIMIT:
        budget += 1
    return budget


def fits(budget: int, days: int, with_vat: bool = False) -> bool:
    return limit(budget, with_vat) >= MIN_LIMIT  # API на паузе принимает и 0, поэтому проверяем сами (docs/vk-ads.md, 3)


# --- утверждённая версия

async def _regions(sudo: str, city: str) -> list[int]:
    """Города из описания → регионы VK. Справочник ищет по-русски, а названия отдаёт по-английски."""
    names = [c.strip() for c in city.split(",") if c.strip()]
    if not names or any(n.lower() in ("вся россия", "россия") for n in names):
        return [ALL_RUSSIA]
    found, missing = [], []
    for n in names:
        items = (await vk.call("GET", "/api/v2/regions.json", sudo=sudo, params={"_q": n})).get("items") or []
        (found.append(items[0]["id"]) if items else missing.append(n))
    if missing:
        raise UserError(f"VK не знает таких городов: {', '.join(missing)}. Поправьте город в описании бизнеса.")
    return list(dict.fromkeys(found))


def _too_long(groups: list[dict]) -> list[str]:
    return [f"«{a['title']}»" for g in groups for a in g["ads"] if len(a["title"]) > TITLE_MAX or len(a["text"]) > TEXT_MAX]


async def spec(sudo: str, plan: dict, b, marker: str, form: dict, pics: list) -> dict:
    """Утверждённая версия: тексты, картинки, города, бюджет и даты. Сохраняется у нас и больше не меняется (ВК-09)."""
    if not pics:
        raise UserError("Выберите хотя бы одну картинку: без картинки и иконки VK не примет объявление.")
    s = direct.spec(plan, b.url, b.keywords, marker, None)  # общие части: группы, тексты, даты, название
    if long := _too_long(s["groups"]):
        raise UserError(f"В VK заголовок до {TITLE_MAX} символов, текст до {TEXT_MAX}. Сократите: " + ", ".join(long[:5]))
    from app import images  # images тянет llm и сайт; здесь он нужен только при сохранении
    groups = [{"name": g["name"], "phrases": g["phrases"], "ads": [{"title": a["title"], "text": a["text"]} for a in g["ads"]],
               "url": g["url"], "images": [i.id for i in images.for_group(pics, n)] or [pics[0].id]}
              for n, g in enumerate(s["groups"])]
    city = (b.keywords or {}).get("city") or (b.profile or {}).get("city") or ""
    about = " ".join(((form.get("about") or [""])[0]).split())
    if len(about) > ABOUT_MAX:
        raise UserError(f"«О рекламодателе» — до {ABOUT_MAX} символов, сейчас {len(about)}. Сократите.")
    point = _point(form)
    counter = None  # счётчик Метрики сайта — для обращений по меткам VK; без подключённого Яндекса его нет
    if token := metrika_token(b.user_id):
        from app.platforms.direct import _counter
        try:
            counter = await _counter(token, b.url)
        except UserError:
            counter = None
    return {"name": s["name"], "marker": marker, "url": b.url, "limit": limit(plan["budget"], plan.get("with_vat")), "with_vat": s["with_vat"], "start": s["start"],
            "end": s["end"], "regions": [] if point else await _regions(sudo, city), "point": point, "minus": s["minus"], "utm": UTM,
            "icon": "business" if b.icon_from not in (None, "not_found") else pics[0].id,
            "images": [i.id for i in pics], "groups": groups, "about": about, "counter": counter}


# --- сохранение

async def package(sudo: str) -> int:
    if not _package:
        items = (await vk.call("GET", "/api/v2/packages.json", sudo=sudo,
                               params={"fields": "id,name,objective,flags,status", "limit": 50})).get("items") or []
        ok = [p for p in items if p.get("name") == PACKAGE and "site_conversions" in (p.get("objective") or [])
              and "no_create_campaigns" not in (p.get("flags") or []) and p.get("status") == "active"]
        if not ok:
            raise UserError("VK закрыл создание кампаний «Сайт» с оплатой за клик. Администратору сервиса нужно выбрать другой пакет.")
        _package["id"] = ok[-1]["id"]
    return _package["id"]


def _fit(data: bytes, w: int, h: int) -> bytes:
    """Центр картинки в точном размере формата VK."""
    src = Pil.open(io.BytesIO(data)).convert("RGB")
    k = max(w / src.width, h / src.height)
    src = src.resize((math.ceil(src.width * k), math.ceil(src.height * k)), Pil.LANCZOS)
    left, top = (src.width - w) // 2, (src.height - h) // 2
    buf = io.BytesIO()
    src.crop((left, top, left + w, top + h)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


async def _upload(sudo: str, name: str, data: bytes, role: str) -> int:
    w, h = SIZES[role]
    body = await vk.call("POST", "/api/v2/content/static.json", sudo=sudo, files={
        "file": (f"{name}-{w}x{h}.jpg", _fit(data, w, h), "image/jpeg"), "data": (None, f'{{"width": {w}, "height": {h}}}')})
    return body["id"]


async def _content(sudo: str, s: dict, images: dict[int, list[tuple[str, bytes]]]) -> dict[int, dict]:
    """Картинка плана → номера её форматов в VK. Файлы от app/images.files: сначала широкая, потом квадрат."""
    out = {}
    for i, files in images.items():
        if i == "business":  # иконка бизнеса — только иконкой
            continue
        (wide_name, wide), (square_name, square) = files[0], files[1]
        out[i] = {"image_1080x607": await _upload(sudo, wide_name, wide, "image_1080x607"),
                  "image_600x600": await _upload(sudo, square_name, square, "image_600x600")}
    icon = images[s["icon"]][1]
    out["icon"] = {"icon_256x256": await _upload(sudo, f"{icon[0]}-icon", icon[1], "icon_256x256")}
    return out


async def _url(sudo: str, url: str) -> int:
    return (await vk.call("POST", "/api/v2/urls.json", sudo=sudo, json={"url": url}))["id"]


async def _segment(sudo: str, name: str, phrases: list[str], minus: list[str]) -> int:
    """Фразы группы → список фраз → сегмент: группа подключает сегмент, а не фразы (docs/vk-ads.md, 4)."""
    segments = (await vk.call("GET", "/api/v2/remarketing/segments.json", sudo=sudo, params={"limit": 100})).get("items") or []
    if found := next((x["id"] for x in segments if x.get("name") == name), None):
        return found
    lists = (await vk.call("GET", "/api/v3/search_phrases.json", sudo=sudo)).get("items") or []
    source = next((x["id"] for x in lists if x.get("name") == name), None)
    if not source:
        source = (await vk.call("POST", "/api/v3/search_phrases.json", sudo=sudo, json={
            "name": name, "phrases": phrases, **({"stop_phrases": minus} if minus else {})}))["id"]
    return (await vk.call("POST", "/api/v2/remarketing/segments.json", sudo=sudo, json={
        "name": name, "pass_condition": 1,
        "relations": [{"object_type": "remarketing_search_phrases", "params": {"source_id": source, "type": "positive"}}]}))["id"]


def _banners(g: dict, url_id: int, content: dict[int, dict], about: str = "") -> list[dict]:
    pics = g["images"]
    extra = {ABOUT: {"text": about}} if about else {}
    return [{"name": f"{n + 1}. {a['title']}"[:255], "urls": {"primary": {"id": url_id}},
             "content": {k: {"id": v} for k, v in {**content["icon"], **content[pics[n % len(pics)]]}.items()},
             "textblocks": {"title_40_vkads": {"text": a["title"]}, "text_90": {"text": a["text"]},
                            "cta_sites_full": {"text": "visitSite"}, **extra}}
            for n, a in enumerate(g["ads"])]


async def _group(sudo: str, s: dict, n: int, g: dict, pkg: int) -> dict:
    seg = await _segment(sudo, f"{s['name']} · {n + 1}"[:255], g["phrases"], s["minus"])
    return {"name": g["name"], "package_id": pkg, "utm": s["utm"], "enable_utm": True,
            "targetings": {"geo": _geo(s), "segments": [seg]}}


def _plan_body(s: dict) -> dict:
    return {"name": s["name"], "status": "blocked", "objective": "site_conversions", "date_start": s["start"],
            "date_end": s["end"], "budget_limit": str(s["limit"]), "autobidding_mode": "max_goals"}


async def find(sudo: str, s: dict) -> dict | None:
    """Кампания с меткой из утверждённой версии: при повторе сохранения не создаём вторую (ВК-11)."""
    items = (await vk.call("GET", "/api/v2/ad_plans.json", sudo=sudo,
                           params={"_q": s["marker"], "fields": "id,name,status"})).get("items") or []
    return next((p for p in items if p.get("name") == s["name"] and p.get("status") != "deleted"), None)


async def _groups(sudo: str, cid: int) -> list[dict]:
    return (await vk.call("GET", "/api/v2/ad_groups.json", sudo=sudo, params={
        "_ad_plan_id": cid, "_status__ne": "deleted", "fields": "id,name,status,targetings,utm,package_id", "limit": 200})).get("items") or []


async def _banner_rows(sudo: str, cid: int) -> list[dict]:
    return (await vk.call("GET", "/api/v2/banners.json", sudo=sudo, params={
        "_ad_group__ad_plan_id": cid, "_status__ne": "deleted", "limit": 200,
        "fields": "id,ad_group_id,status,moderation_status,moderation_reasons,textblocks,ord_marker"})).get("items") or []


async def save(sudo: str, s: dict, on_campaign, images: dict | None = None, on_images=None) -> list[str]:
    """Создаёт недостающее и возвращает расхождения с утверждённой версией. on_campaign сохраняет номер сразу:
    кампания и группы создаются, даже если объявления VK не принял (например, без данных для маркировки)."""
    if not images:
        raise UserError("Выберите хотя бы одну картинку: без неё VK не примет объявление.")
    pkg = await package(sudo)
    old = await find(sudo, s)
    if old and old["status"] == "active":
        raise UserError("Кампания уже запущена в кабинете VK. Сервис её больше не меняет.")
    content = await _content(sudo, s, images)
    urls = {u: await _url(sudo, u) for u in dict.fromkeys(g["url"] for g in s["groups"])}
    if not old:
        groups = [await _group(sudo, s, n, g, pkg) for n, g in enumerate(s["groups"])]
        body = {**_plan_body(s), "ad_groups": [{**x, "banners": _banners(g, urls[g["url"]], content, s.get("about") or "")}
                                               for x, g in zip(groups, s["groups"])]}
        try:
            cid = (await vk.call("POST", "/api/v2/ad_plans.json", sudo=sudo, json=body))["id"]
        except UserError:
            found = await find(sudo, s)  # VK мог создать кампанию и группы без объявлений
            if found:
                on_campaign(found["id"])
            raise
        on_campaign(cid)
        return await check(sudo, cid, s)
    cid = old["id"]
    on_campaign(cid)
    have = {g["name"]: g["id"] for g in await _groups(sudo, cid)}
    with_banners = {b["ad_group_id"] for b in await _banner_rows(sudo, cid)}
    for n, g in enumerate(s["groups"]):
        banners = _banners(g, urls[g["url"]], content, s.get("about") or "")
        if g["name"] not in have:
            await vk.call("POST", "/api/v2/ad_groups.json", sudo=sudo, json={
                **await _group(sudo, s, n, g, pkg), "ad_plan_id": cid, "banners": banners})
        elif have[g["name"]] not in with_banners:
            await vk.call("POST", f"/api/v2/ad_groups/{have[g['name']]}.json", sudo=sudo, json={"banners": banners})
    return await check(sudo, cid, s)


async def check(sudo: str, cid: int, s: dict, geo: dict | None = None) -> list[str]:
    """Читаем кампанию обратно: что в кабинете отличается от утверждённого (ВК-12)."""
    plans = (await vk.call("GET", "/api/v2/ad_plans.json", sudo=sudo, params={
        "_id": cid, "fields": "id,status,budget_limit,budget_limit_day,date_start,date_end,autobidding_mode"})).get("items") or []
    if not plans or plans[0].get("status") == "deleted":
        return ["кампания не найдена в кабинете"]
    p, out = plans[0], []
    if (float(p.get("budget_limit") or 0) != s["limit"] or p.get("budget_limit_day") or p.get("date_start") != s["start"]
            or p.get("date_end") != s["end"]):
        out.append("бюджет или срок")
    if p.get("autobidding_mode") != "max_goals":
        out.append("стратегия")
    groups = await _groups(sudo, cid)
    if sorted(g["name"] for g in groups) != sorted(g["name"] for g in s["groups"]):
        out.append("группы объявлений")
    if any(not _same_geo((g.get("targetings") or {}).get("geo") or {}, s) for g in groups):
        out.append("география")
    if any(g.get("utm") != s["utm"] for g in groups):
        out.append("метки UTM")
    rows = await _banner_rows(sudo, cid)
    texts = sorted((((b.get("textblocks") or {}).get("title_40_vkads") or {}).get("text"),
                    ((b.get("textblocks") or {}).get("text_90") or {}).get("text")) for b in rows)
    if texts != sorted((a["title"], a["text"]) for g in s["groups"] for a in g["ads"]):
        out.append("объявления")
    if any((((b.get("textblocks") or {}).get(ABOUT) or {}).get("text") or "") != (s.get("about") or "") for b in rows):
        out.append("«О рекламодателе»")
    return out


# --- состояние

def _status(p: dict, banners: list[dict]) -> dict:
    """Кампания VK в словаре статусов Директа (app/platforms/__init__.py)."""
    mod = [b.get("moderation_status") for b in banners]
    status = ("DRAFT" if not mod else "MODERATION" if "pending" in mod else "ACCEPTED" if "allowed" in mod else "REJECTED")
    state = {"active": "ON", "blocked": "SUSPENDED", "deleted": "ARCHIVED"}.get(p.get("status"), "OFF")
    why = [ISSUES[i["code"]] for i in p.get("issues") or [] if i.get("code") in ISSUES]
    return {"Id": p["id"], "Status": status, "State": state, "StatusClarification": "; ".join(why).capitalize()}


async def statuses(sudo: str, cids: list[int]) -> dict[int, dict]:
    plans = (await vk.call("GET", "/api/v2/ad_plans.json", sudo=sudo, params={
        "_id__in": ",".join(map(str, cids)), "fields": "id,status,issues", "limit": 200})).get("items") or []
    return {p["id"]: _status(p, await _banner_rows(sudo, p["id"])) for p in plans}


async def status(sudo: str, cid: int) -> dict:
    found = await statuses(sudo, [cid])
    if cid not in found:
        raise NotFound("Кампанию не нашли в кабинете VK Рекламы: её могли удалить.")
    return found[cid]


def label(c: dict) -> str:
    return yandex.campaign_label(c)


async def ad_statuses(sudo: str, cid: int) -> list[dict]:
    """erid — маркер ОРД (ERID): VK присваивает его объявлению после одобрения (ord_marker, проверено 10.12.2026)."""
    return [{"id": b["id"], "rejected": b.get("moderation_status") == "banned", "erid": b.get("ord_marker") or "",
             "title": ((b.get("textblocks") or {}).get("title_40_vkads") or {}).get("text") or f"№ {b['id']}",
             "label": MODERATION.get(b.get("moderation_status"), b.get("moderation_status") or "—"),
             "why": "; ".join(str(r.get("text") or r.get("name") or r) if isinstance(r, dict) else str(r)
                              for r in b.get("moderation_reasons") or [])}
            for b in await _banner_rows(sudo, cid)]


async def marking_read(sudo: str) -> dict:
    """Данные для маркировки. Без реквизитов в кабинете («Реквизиты и документы»: ФИО и ИНН физлица, данные ИП
    или юрлица) VK не создаёт объявления (ord_data_required), значит у созданной кампании они есть.
    ord_user.json их не показывает: 404 и после заполнения формы (проверено 08.12.2026)."""
    return {"filled": True}


async def spent(sudo: str, cid: int) -> float:
    """Расход без НДС, как в кабинете VK и в Директе (reports.spent)."""
    items = (await vk.call("GET", "/api/v2/statistics/ad_plans/summary.json", sudo=sudo, params={"id": cid})).get("items") or []
    base = ((items[0].get("total") or {}).get("base") or {}) if items else {}
    return float(base.get("spent") or 0)


def _where(s: dict, groups: list[dict], banners: list[dict]) -> dict[int, tuple[int, int]]:
    """Номер объявления VK → (группа, объявление) плана: по имени группы и паре заголовок–текст."""
    names = {g["id"]: g.get("name") for g in groups}
    out = {}
    for b in banners:
        tb = b.get("textblocks") or {}
        pair = ((tb.get("title_40_vkads") or {}).get("text"), (tb.get("text_90") or {}).get("text"))
        for n, g in enumerate(s["groups"]):
            if g["name"] != names.get(b.get("ad_group_id")):
                continue
            k = next((k for k, a in enumerate(g["ads"]) if (a["title"], a["text"]) == pair), None)
            if k is not None:
                out[b["id"]] = (n, k)
    return out


async def stats(sudo: str, cid: int, s: dict, keep: set[str], goals: list[int], metrika: str | None = None) -> dict:
    """Цифры в том же виде, что у Директа (app/reports.py). Показы, клики, расход — статистика VK по дням и объявлениям
    (расход — как утверждённая сумма, с НДС или без); обращения — цели Метрики по визитам с utm_source=vk этой кампании, по объявлениям — через
    utm_content={{banner_id}} (ВК-20, ВК-21). Запросов, как в Директе, у VK нет."""
    from app.platforms.direct import today
    end = min(today().isoformat(), s["end"])
    banners = await _banner_rows(sudo, cid)
    metrics = ("shows", "clicks", "cost", "conversions")
    zero = dict.fromkeys(metrics, 0)
    days: dict[str, dict] = {}
    by_ad: dict[int, dict] = {b["id"]: {**zero} for b in banners}
    if banners and s["start"] <= end:
        items = (await vk.call("GET", "/api/v2/statistics/banners/day.json", sudo=sudo, params={
            "id": ",".join(str(b["id"]) for b in banners), "date_from": s["start"], "date_to": end, "metrics": "base"})).get("items") or []
        for item in items:
            for row in item.get("rows") or []:
                base = row.get("base") or {}
                got = {"shows": int(base.get("shows") or 0), "clicks": int(base.get("clicks") or 0),
                       "cost": float(base.get("spent") or 0) * direct.vat(s.get("with_vat"))}
                if not any(got.values()):  # VK отдаёт и дни без показов — как у Директа, их не показываем
                    continue
                day = days.setdefault(row["date"], {"date": row["date"], **zero})
                ad = by_ad.setdefault(int(item["id"]), {**zero})
                for m, v in got.items():
                    day[m] += v
                    ad[m] += v
    if goals and metrika and s.get("counter") and s["start"] <= end:
        try:
            reached = await yandex.metrika_utm(metrika, s["counter"], goals, "vk", str(cid), s["start"], end)
        except Exception:
            raise UserError("Метрика не отдала обращения по VK. Попробуйте обновить позже.")
        for r in reached:
            days.setdefault(r["date"], {"date": r["date"], **zero})["conversions"] += r["conversions"]
            if r["content"].isdigit() and int(r["content"]) in by_ad:
                by_ad[int(r["content"])]["conversions"] += r["conversions"]
    where = _where(s, await _groups(sudo, cid), banners)
    ads = [{"group": where.get(bid, (None, None))[0], "ad": where.get(bid, (None, None))[1], "id": bid, **row}
           for bid, row in by_ad.items()]
    return {"days": sorted(days.values(), key=lambda r: r["date"]), "ads": ads, "queries": [], "keep": sorted(keep),
            "groups": [{"name": g["name"], "phrases": g["phrases"], "ads": g["ads"]} for g in s["groups"]]}


# --- действия владельца

async def banner(sudo: str, cid: int, banner_id: int) -> dict:
    """Объявление кампании с текстами и причинами отклонения."""
    rows = await _banner_rows(sudo, cid)
    found = next((b for b in rows if b["id"] == banner_id), None)
    if not found:
        raise NotFound("Объявления нет в кампании: его могли удалить.")
    tb = found.get("textblocks") or {}
    return {"id": banner_id, "title": (tb.get("title_40_vkads") or {}).get("text") or "", "text": (tb.get("text_90") or {}).get("text") or "",
            "rejected": found.get("moderation_status") == "banned", "group_id": found.get("ad_group_id"),
            "reasons": "; ".join(str(r.get("text") or r.get("name") or r) if isinstance(r, dict) else str(r)
                                 for r in found.get("moderation_reasons") or [])}


async def fix_ad(sudo: str, cid: int, banner_id: int, title: str, text: str) -> None:
    """Новый заголовок и текст объявления — VK заново отправляет его на модерацию. Объявление уходит целиком: картинки
    и все текстовые блоки, иначе VK не узнаёт шаблон («At least one pattern must be in package's settings», проверено 08.12.2026)."""
    rows = (await vk.call("GET", "/api/v2/banners.json", sudo=sudo, params={
        "_ad_group__ad_plan_id": cid, "fields": "id,content,textblocks", "limit": 200})).get("items") or []
    b = next((x for x in rows if x["id"] == banner_id), None)
    if not b:
        raise NotFound("Объявления нет в кампании: его могли удалить.")
    blocks = {k: {"text": v.get("text")} for k, v in (b.get("textblocks") or {}).items() if isinstance(v, dict)}
    blocks |= {"title_40_vkads": {"text": title}, "text_90": {"text": text}}
    content = {k: {"id": v["id"]} for k, v in (b.get("content") or {}).items() if isinstance(v, dict) and v.get("id")}
    await vk.call("POST", f"/api/v2/banners/{banner_id}.json", sudo=sudo, json={"content": content, "textblocks": blocks})

async def _same(sudo: str, cid: int, s: dict) -> None:
    wrong = await check(sudo, cid, s)
    if wrong:
        raise UserError("В кабинете отличается от утверждённого: " + "; ".join(wrong) + ". Верните как было или создайте новый план.")


async def _set(sudo: str, cid: int, values: dict) -> None:
    await vk.call("POST", f"/api/v2/ad_plans/{cid}.json", sudo=sudo, json=values)


async def rename(sudo: str, cid: int, name: str) -> None:
    await _set(sudo, cid, {"name": name})


async def moderate(sudo: str, cid: int, s: dict) -> str:
    raise UserError("В VK объявления уходят на модерацию сразу при сохранении, отдельно отправлять не нужно.")


BUDGET_URL = "https://ads.vk.ru/hq/budget"


async def balance(sudo: str) -> float | None:
    """Баланс кабинета, ₽ без НДС (ВК-19): НДС VK удерживает при пополнении."""
    info = await vk.call("GET", "/api/v2/user.json", sudo=sudo, params={"fields": "id,account"})
    value = (info.get("account") or {}).get("balance")
    return float(value) if value not in (None, "") else None


async def start(sudo: str, cid: int, s: dict) -> str:
    from app.platforms.direct import today
    c = await status(sudo, cid)
    if c["Status"] != "ACCEPTED":
        raise UserError(f"Запустить пока нельзя, статус кампании: {label(c)}.")
    if s["end"] < today().isoformat():
        raise UserError("Срок кампании закончился. Создайте новый план.")
    money = await balance(sudo)
    if money is not None and money <= 0:
        raise UserError(f"На балансе кабинета VK 0 ₽ — показов не будет. Пополните баланс: {BUDGET_URL}")
    await _same(sudo, cid, s)
    await _set(sudo, cid, {"status": "active"})
    return "показы разрешены"


async def suspend(sudo: str, cid: int) -> None:
    await _set(sudo, cid, {"status": "blocked"})


async def lower(sudo: str, cid: int, s: dict, approved: int, budget: int) -> dict:
    if not 0 < budget < approved:
        raise UserError(f"Новая сумма должна быть меньше {approved} ₽. Увеличить можно только новым планом.")
    with_vat = s.get("with_vat", False)
    if not fits(budget, 0, with_vat):
        raise UserError(f"VK не примет меньше {least(0, with_vat)} ₽ на кампанию.")
    values = {"limit": limit(budget, with_vat), "approved": budget}
    await _set(sudo, cid, {"budget_limit": str(values["limit"])})
    return values


async def change(sudo: str, cid: int, old: dict, new: dict) -> None:
    raise UserError("Для VK Рекламы эта правка в сервисе пока недоступна: внесите её в кабинете VK.")
