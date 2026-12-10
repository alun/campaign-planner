"""Кампания VK из плана: создание на паузе, повтор без дублей, сверка, запуск и пауза (specs/vk-ads.md, ВК-07–ВК-15).
VK — в памяти, по форматам живого API 08.12.2026 (docs/vk-ads.md)."""

import asyncio
import dataclasses
import io
import itertools
import json

from fastapi.testclient import TestClient
from PIL import Image as Pil
from sqlalchemy import select

from app import ads, guard, icons, vk
from app.db import Business, Draft, Image, Plan, User, VkAccount, get_session
from app.errors import UserError
from app.main import app
from app.platforms import vk as pvk
from tests.test_flow import _login

KW = {"groups": [{"name": "Маникюр", "phrases": [{"phrase": "маникюр цена", "count": 9}]},
                 {"name": "Педикюр", "phrases": [{"phrase": "педикюр", "count": 8}]}],
      "region_ids": ["213"], "minus_words": ["курсы"], "city": "Москва", "collected": 2}
_ids = itertools.count(1000)
_cabinets = itertools.count(2092594996)


def _jpeg(w=1536, h=1024) -> bytes:
    buf = io.BytesIO()
    Pil.new("RGB", (w, h), (200, 80, 40)).save(buf, "JPEG")
    return buf.getvalue()


class FakeVK:
    """ad_plans → ad_groups → banners одного кабинета. ord=False — как у физлица без данных для маркировки:
    кампания и группы создаются, объявления — нет (ord_data_required)."""

    def __init__(self):
        self.plans, self.groups, self.banners, self.calls = {}, {}, {}, []
        self.ord, self.uploads, self.segments, self.lists = True, [], [], []
        self.balance = "1500.5"
        self.days, self.stat_params = {}, None

    def _banners(self, gid, items):
        if not self.ord:
            raise UserError(vk.ORD)
        for b in items:
            bid = next(_ids)
            self.banners[bid] = {**b, "id": bid, "ad_group_id": gid, "status": "active", "moderation_status": "pending"}

    def _group(self, pid, g):
        gid = next(_ids)
        self.groups[gid] = {**{k: v for k, v in g.items() if k != "banners"}, "id": gid, "ad_plan_id": pid, "status": "active",
                            "budget_limit": float(self.plans[pid]["budget_limit"])}
        return gid

    async def __call__(self, method, path, sudo=None, params=None, json=None, files=None):
        params = params or {}
        self.calls.append((method, path))
        assert sudo == "vkads_owner@vk@1"
        if path == "/api/v2/packages.json":
            return {"items": [{"id": 3218, "name": pvk.PACKAGE, "objective": ["site_conversions"], "flags": ["no_create_campaigns"], "status": "active"},
                              {"id": 3232, "name": pvk.PACKAGE, "objective": ["site_conversions"], "flags": [], "status": "active"}]}
        if path == "/api/v2/regions.json":
            return {"items": [{"id": 5506, "name": "Moscow"}] if params["_q"] == "Москва" else []}
        if path == "/api/v2/content/static.json":
            data = __import__("json").loads(files["data"][1])
            got = Pil.open(io.BytesIO(files["file"][1]))
            assert got.size == (data["width"], data["height"])  # точный размер формата VK
            self.uploads.append(got.size)
            return {"id": next(_ids)}
        if path == "/api/v2/urls.json":
            return {"id": 77}
        if path == "/api/v2/remarketing/segments.json":
            if method == "GET":
                return {"items": self.segments}
            self.segments.append({"id": next(_ids), "name": json["name"]})
            return {"id": self.segments[-1]["id"]}
        if path == "/api/v3/search_phrases.json":
            if method == "GET":
                return {"items": self.lists}
            self.lists.append({"id": next(_ids), **json})
            return {"id": self.lists[-1]["id"]}
        if path == "/api/v2/ad_plans.json" and method == "POST":
            pid = next(_ids)
            self.plans[pid] = {**{k: v for k, v in json.items() if k != "ad_groups"}, "id": pid, "issues": []}
            gids = [self._group(pid, g) for g in json["ad_groups"]]
            for gid, g in zip(gids, json["ad_groups"]):
                self._banners(gid, g["banners"])  # VK отвечает ошибкой, но кампания и группы остаются
            return {"id": pid}
        if path == "/api/v2/ad_plans.json":
            if "_q" in params:
                return {"items": [p for p in self.plans.values() if params["_q"] in p["name"]]}
            ids = [int(x) for x in str(params.get("_id__in") or params.get("_id")).split(",")]
            return {"items": [p for p in self.plans.values() if p["id"] in ids]}
        if path.startswith("/api/v2/ad_plans/"):
            self.plans[int(path.split("/")[-1].removesuffix(".json"))].update(json)
            return {}
        if path == "/api/v2/ad_groups.json" and method == "POST":
            gid = self._group(json["ad_plan_id"], json)
            self._banners(gid, json["banners"])
            return {"id": gid}
        if path == "/api/v2/ad_groups.json":
            return {"items": [g for g in self.groups.values() if g["ad_plan_id"] == params["_ad_plan_id"]]}
        if path.startswith("/api/v2/ad_groups/"):
            self._banners(int(path.split("/")[-1].removesuffix(".json")), json["banners"])
            return {}
        if path.startswith("/api/v2/banners/") and method == "POST":  # правка объявления: VK требует его целиком
            bid = int(path.split("/")[-1].removesuffix(".json"))
            assert set(json) == {"content", "textblocks"} and json["content"] and "cta_sites_full" in json["textblocks"]
            self.banners[bid].update(json, moderation_status="pending", moderation_reasons=[])
            return {}
        if path == "/api/v2/banners.json":
            pid = params["_ad_group__ad_plan_id"]
            return {"items": [b for b in self.banners.values() if self.groups[b["ad_group_id"]]["ad_plan_id"] == pid]}
        if path == "/api/v2/user.json":
            return {"id": 1, "account": {"type": "juridical", "balance": self.balance}}
        if path == "/api/v2/statistics/ad_plans/summary.json":
            return {"items": [{"id": params["id"], "total": {"base": {"spent": "9600"}}}]}
        if path == "/api/v2/statistics/banners/day.json":  # формат проверен вживую 08.12.2026 (без показов)
            self.stat_params = params
            return {"items": [{"id": int(i), "rows": self.days.get(int(i), [])} for i in params["id"].split(",")]}
        raise AssertionError(f"неожиданный запрос {method} {path}")


def _png(w, h, color=(10, 120, 200, 255)) -> bytes:
    buf = io.BytesIO()
    Pil.new("RGBA", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def _setup(c, monkeypatch, fake, icon: bytes | None = None):
    async def write(prof, kw, model=None, platform="yandex_direct"):
        assert platform == "vk_ads"
        return {"groups": [{"name": g["name"], "url": None, "ads": [
            {"angle": "query", "title": f"{g['name']} у дома", "text": "Запишитесь онлайн"},
            {"angle": "offer", "title": f"{g['name']} за час", "text": "Ждём вас без очереди"}]} for g in kw["groups"]],
            "callouts": [], "sitelinks": [], "sitelinks_refused": []}
    async def find(url):  # сайт в тестах не читаем: иконка — та, что передал тест
        return (icons.square(icon), url + "apple-touch-icon.png") if icon else None
    monkeypatch.setattr(ads, "write", write)
    monkeypatch.setattr(icons, "find", find)
    monkeypatch.setattr(vk, "call", fake)
    monkeypatch.setattr(vk, "settings", dataclasses.replace(vk.settings, vk_client_id="c", vk_client_secret="s"))
    pvk._package.clear()
    with get_session() as s:
        u = User(yandex_id=f"vkc{next(_ids)}", login="vkc")
        s.add(u)
        s.flush()
        b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", keywords=KW, profile={"city": "Москва"})
        s.add_all([b, VkAccount(user_id=u.id, external_id=str(next(_cabinets)), status="connected", username="vkads_owner@vk@1")])
        s.commit()
    _login(c, u.id)
    page = c.post(f"/business/{b.public_id}/plan", data={"budget": "10000", "days": "14", "platform": "vk_ads"})
    url = page.url.path
    with get_session() as s:
        p = s.scalar(select(Plan).where(Plan.public_id == url.split("/")[-1]))
        s.add(Image(plan_id=p.id, n=0, angle="offer", idea="x", prompt="p", state="ready", data=_jpeg(), chosen=True))
        s.commit()
    return url, p, page


def plan_about(p) -> str:
    from app.plan import _last_about
    return _last_about(p.business_id)


def _draft(plan_id) -> Draft:
    with get_session() as s:
        return s.scalar(select(Draft).where(Draft.plan_id == plan_id))


def test_vk_plan_saved_paused_and_checked(monkeypatch):
    fake = FakeVK()
    with TestClient(app) as c:
        url, p, page = _setup(c, monkeypatch, fake)
        assert p.platform == "vk_ads" and "Прогноза для VK Рекламы нет" in page.text and "Сохранить в VK Рекламе" in page.text
        assert f"{pvk.limit(10000)} ₽" in page.text  # 10 000 × 0,9 (÷ 1,22 с НДС) → вниз до 100
        before = c.get(url).text
        assert "в VK" in before and "формата VK" in before and "Директ" not in before.split('id="images"')[1]
        preview = before.split('id="previews"')[1]
        assert preview.count('class="vk-ad') == 7 and "Нативный блок" in preview and "Перейти" in preview and "data-vk-icon" in preview and "kind=square" in preview
        assert "О рекламодателе" in before and "дистанционно" in before
        assert "до 115 символов" in c.post(url + "/draft", data={"about": "x" * 116}).text and not _draft(p.id)
        assert "совпали с планом" in c.post(url + "/draft", data={"about": " ИП Иванов  И. И., ОГРНИП 304540000000000 "}).text
        c.post(url + "/name", data={"name": "Весна"})
    (plan,) = fake.plans.values()
    assert plan["name"].startswith("Весна · ")
    assert plan["status"] == "blocked" and plan["budget_limit"] == str(pvk.limit(10000)) and plan["autobidding_mode"] == "max_goals"
    assert plan["date_end"] > plan["date_start"] and "budget_limit_day" not in plan
    groups = list(fake.groups.values())
    assert [g["package_id"] for g in groups] == [3232, 3232]  # 3218 закрыт для новых кампаний
    assert all(g["targetings"]["geo"] == {"regions": [5506]} and len(g["targetings"]["segments"]) == 1 for g in groups)
    assert all(g["utm"] == pvk.UTM for g in groups) and fake.lists[0]["stop_phrases"] == ["курсы"]
    assert len(fake.banners) == 4 and sorted(fake.uploads) == [(256, 256), (600, 600), (1080, 607)]
    b = next(iter(fake.banners.values()))
    assert set(b["content"]) == {"icon_256x256", "image_600x600", "image_1080x607"}
    assert b["textblocks"]["cta_sites_full"] == {"text": "visitSite"} and len(b["textblocks"]["title_40_vkads"]["text"]) <= 40
    assert all(x["textblocks"]["about_company_115"] == {"text": "ИП Иванов И. И., ОГРНИП 304540000000000"} for x in fake.banners.values())
    d = _draft(p.id)
    assert d.campaign_id == plan["id"] and d.account_id and d.spec["regions"] == [5506]
    # изменили в кабинете — сверка видит
    plan["budget_limit"] = 20000.0
    assert asyncio.run(pvk.check("vkads_owner@vk@1", d.campaign_id, d.spec)) == ["бюджет или срок"]
    b["textblocks"]["about_company_115"] = {"text": "другое"}
    assert "«О рекламодателе»" in asyncio.run(pvk.check("vkads_owner@vk@1", d.campaign_id, d.spec))
    assert plan_about(p) == "ИП Иванов И. И., ОГРНИП 304540000000000"  # следующий план VK этого бизнеса — с тем же текстом


def test_vk_retry_after_missing_marking_data_does_not_duplicate(monkeypatch):
    fake = FakeVK()
    fake.ord = False
    with TestClient(app) as c:
        url, p, _ = _setup(c, monkeypatch, fake)
        page = c.post(url + "/draft").text
        assert "Реквизиты и документы" in page and "уже есть в кабинете" in page
        assert len(fake.plans) == 1 and len(fake.groups) == 2 and not fake.banners
        fake.ord = True  # владелец заполнил данные в VK
        assert "совпали с планом" in c.post(url + "/draft").text
    assert len(fake.plans) == 1 and len(fake.groups) == 2 and len(fake.banners) == 4 and len(fake.segments) == 2


def test_vk_launch_pause_and_guard(monkeypatch):
    fake = FakeVK()
    monkeypatch.setattr("app.launch.settings", dataclasses.replace(vk.settings, launch_enabled=True))
    with TestClient(app) as c:
        url, p, _ = _setup(c, monkeypatch, fake)
        c.post(url + "/draft")
        page = c.get(url + "/campaign")
        assert page.status_code == 200 and "Кампания №" in page.text
        status, actions = c.get(url + "/campaign/part/status").text, c.get(url + "/campaign/part/actions").text
        assert "На модерации" in status and "Кампания на паузе" in status and "Поставить на паузу" not in actions
        assert "проверяет включённые кампании" in status  # ещё не проверяла, но и не запущена — без тревоги
        r = c.post(url + "/campaign/launch", data={"sure": "yes"})
        assert "статус кампании: На модерации" in r.text  # до одобрения не запускаем
        for b in fake.banners.values():
            b.update(moderation_status="allowed", ord_marker=f"2Vtz{b['id']}")  # ERID — после одобрения
        assert "ERID 2Vtz" in c.get(url + "/campaign/part/ads").text
        fake.balance = "0"  # без денег — не запускаем: показов не будет
        assert "Пополнить баланс" in c.get(url + "/campaign/part/actions").text
        assert "0 ₽" in c.post(url + "/campaign/launch", data={"sure": "yes"}).text and next(iter(fake.plans.values()))["status"] == "blocked"
        fake.balance = "1500.5"
        assert "Баланс кабинета VK: 1\u00a0500 ₽" in c.get(url + "/campaign/part/actions").text
        c.post(url + "/campaign/launch", data={"sure": "yes"})
        (plan,) = fake.plans.values()
        assert plan["status"] == "active"
        # потрачено 9600 без НДС ≥ 95% от 10 000 (с НДС тем более) — автопауза
        asyncio.run(guard.tick())
        assert plan["status"] == "blocked"
        c.post(url + "/campaign/launch", data={"sure": "yes"})
        c.post(url + "/campaign/pause")
        assert plan["status"] == "blocked"


def test_vk_radius_from_point(monkeypatch):
    """Радиус от точки вместо городов (ВК-07): local_geo в каждой группе, сверка точки и радиуса."""
    fake = FakeVK()
    with TestClient(app) as c:
        url, p, _ = _setup(c, monkeypatch, fake)
        page = c.get(url).text
        assert "Радиус от точки" in page and "Города из описания: Москва" in page
        geo = {"geo_mode": "radius", "lat": "55.757000", "lng": "37.615000", "label": " Тверская,  1 "}
        assert "от 0.5 до 50 км" in c.post(url + "/draft", data={**geo, "radius_km": "51"}).text and not _draft(p.id)
        assert "Поставьте точку" in c.post(url + "/draft", data={**geo, "lat": "", "radius_km": "3"}).text
        assert "совпали с планом" in c.post(url + "/draft", data={**geo, "radius_km": "42.5"}).text
        assert "радиус 42,5 км от точки «Тверская, 1»" in c.get(url).text
    d = _draft(p.id)
    assert d.spec["point"] == {"lat": 55.757, "lng": 37.615, "radius": 42500, "label": "Тверская, 1"} and d.spec["regions"] == []
    loc = {"lat": 55.757, "lng": 37.615, "radius": 42500, "label": "Тверская, 1"}
    assert all(g["targetings"]["geo"] == {"local_geo": {"locations": [loc], "visit_type": "all"}} for g in fake.groups.values())
    g = next(iter(fake.groups.values()))
    g["targetings"]["geo"]["local_geo"]["locations"][0] = {**loc, "radius": 3000, "address": ""}  # поменяли в кабинете
    assert asyncio.run(pvk.check("vkads_owner@vk@1", d.campaign_id, d.spec)) == ["география"]
    g["targetings"]["geo"] = {"regions": [5506]}
    assert asyncio.run(pvk.check("vkads_owner@vk@1", d.campaign_id, d.spec)) == ["география"]


def test_icon_candidates_and_square(monkeypatch):
    html = ('<link rel="icon" href="/f16.png" sizes="16x16"><link rel="apple-touch-icon" href="t.png">'
            '<link rel="icon" type="image/svg+xml" href="/i.svg"><link rel="icon" href="/big.png" sizes="192x192">')
    assert icons.candidates("https://a.ru/x/", html) == [
        "https://a.ru/big.png", "https://a.ru/x/t.png", "https://a.ru/f16.png", "https://a.ru/apple-touch-icon.png", "https://a.ru/favicon.ico"]
    wide = Pil.open(io.BytesIO(icons.square(_png(300, 150, (0, 0, 255, 0)))))  # прозрачное — на белом, вытянутое — с полями
    assert wide.size == (256, 256) and wide.getpixel((5, 5)) == (255, 255, 255) and wide.getpixel((128, 128)) == (255, 255, 255)
    assert Pil.open(io.BytesIO(icons.square(_png(300, 150)))).getpixel((128, 5)) == (255, 255, 255)
    ico = io.BytesIO()
    Pil.new("RGB", (256, 256), "red").save(ico, "ICO", sizes=[(16, 16), (32, 32), (256, 256)])
    assert Pil.open(io.BytesIO(icons.square(ico.getvalue()))).getpixel((128, 128)) == (255, 0, 0)
    for bad in (_png(48, 48), b"not an image"):
        try:
            icons.square(bad)
            raise AssertionError("приняли плохую иконку")
        except UserError:
            pass
    files = {"https://a.ru/big.png": _png(32, 32), "https://a.ru/x/t.png": _png(180, 180)}

    async def page(url):
        return "https://a.ru/x/", html

    async def image(url):
        if url not in files:
            raise UserError("нет")
        return files[url]
    monkeypatch.setattr(icons.site, "read_page", page)
    monkeypatch.setattr(icons.site, "read_image", image)
    png, src = asyncio.run(icons.find("https://a.ru/x/"))
    assert src == "https://a.ru/x/t.png" and Pil.open(io.BytesIO(png)).size == (256, 256)  # заявлен 192 px, а файл 32 px — пропустили


def test_vk_icon_from_site_and_upload(monkeypatch):
    fake = FakeVK()
    with TestClient(app) as c:
        url, p, page = _setup(c, monkeypatch, fake, icon=_png(180, 180, (200, 0, 0, 255)))
        page = c.get(url).text
        assert "Взята с сайта" in page and f"{url}/icon.png" in page and "логотип бизнеса" in page
        got = Pil.open(io.BytesIO(c.get(url + "/icon.png").content))
        assert got.size == (256, 256) and got.getpixel((128, 128)) == (200, 0, 0)
        r = c.post(url + "/icon", content=_png(40, 40), headers={"Content-Type": "image/png"})
        assert r.status_code == 400 and "мелкая" in r.json()["error"]
        assert c.post(url + "/icon", content=_png(512, 512, (0, 150, 0, 255)), headers={"Content-Type": "image/png"}).json() == {"ok": True}
        assert "Своя, загружена вами" in c.get(url).text
        assert "совпали с планом" in c.post(url + "/draft").text
    d = _draft(p.id)
    assert d.spec["icon"] == "business" and (256, 256) in fake.uploads
    with TestClient(app) as c:
        _login(c, 999999)
        assert c.get(url + "/icon.png").status_code == 404  # чужая иконка не отдаётся


def test_vk_stats(monkeypatch):
    """Статистика VK вслепую (ВК-20, ВК-21): цифры по дням и объявлениям из VK, обращения — из Метрики по меткам VK."""
    from app import stats as stats_mod
    from app import yandex
    fake = FakeVK()
    with TestClient(app) as c:
        url, p, _ = _setup(c, monkeypatch, fake)
        c.post(url + "/draft")
        d = _draft(p.id)
        with get_session() as s:
            row = s.get(Draft, d.id)
            row.spec = {**row.spec, "start": "2026-12-01", "end": "2026-12-20", "counter": 555}
            s.commit()
        first, second = sorted(fake.banners)[:2]
        fake.days = {first: [{"date": "2026-12-02", "base": {"shows": 100, "clicks": 10, "spent": "100"}},
                             {"date": "2026-12-03", "base": {"shows": 50, "clicks": 5, "spent": "50"}}],
                     second: [{"date": "2026-12-02", "base": {"shows": 30, "clicks": 1, "spent": "10"}},
                              {"date": "2026-12-04", "base": {"shows": 0, "clicks": 0, "spent": "0"}}]}  # пустые дни VK тоже отдаёт
        asked = {}

        async def utm(token, counter, goals, source, campaign, date1, date2):
            asked.update(token=token, counter=counter, goals=goals, source=source, campaign=campaign, date1=date1)
            return [{"date": "2026-12-02", "content": str(first), "conversions": 2}, {"date": "2026-12-03", "content": "", "conversions": 1}]

        async def goals(token, counter):
            return [{"id": 7, "name": "Заявка"}]
        monkeypatch.setattr(pvk, "metrika_token", lambda user_id: "mtok")
        monkeypatch.setattr(yandex, "metrika_utm", utm)
        monkeypatch.setattr(stats_mod.yandex, "metrika_goals", goals)
        monkeypatch.setattr("app.platforms.direct.today", lambda: __import__("datetime").date(2026, 12, 5))
        c.post(url + "/stats/goals", data={"goal": "7"})
        page = c.get(url + "/stats").text
    assert fake.stat_params["date_from"] == "2026-12-01" and fake.stat_params["date_to"] == "2026-12-05"
    assert asked == {"token": "mtok", "counter": 555, "goals": [7], "source": "vk", "campaign": str(d.campaign_id), "date1": "2026-12-01"}
    assert "Данные VK Рекламы" in page and "<b>180</b>показов" in page and "<b>16</b>кликов" in page and "<b>3</b>обращений" in page
    assert "160 ₽" in page and "Суммы без НДС" in page  # VK отдаёт расход без НДС, план без НДС
    assert "04.12" not in page  # день без показов не показываем
    assert "Маникюр у дома" in page and "Запрос" not in page and "Внести в Директ" not in page and "пока не предлагает" in page


def test_vk_fix_rejected_ad(monkeypatch):
    """Отклонённое объявление: предложение с учётом причины, правка владельца, повторная модерация (ВК-14)."""
    from app import llm
    fake = FakeVK()
    asked = []

    async def ask(name, user, schema, model=None):
        asked.append((name, user))
        if "Нужна лицензия" in user:
            return llm.Result({"title": "x", "text": "y", "why": "Нужен документ.", "owner_action": "Загрузите лицензию в кабинете VK."}, 0, 0, 0)
        return llm.Result({"title": "Маникюр рядом с домом", "text": "Запишитесь онлайн на удобное время",
                           "why": "Убрали обещание, которого нет в фактах.", "owner_action": ""}, 0, 0, 0)
    monkeypatch.setattr(llm, "ask", ask)
    with TestClient(app) as c:
        url, p, _ = _setup(c, monkeypatch, fake)
        c.post(url + "/draft", data={"about": "ИП Иванов"})
        d = _draft(p.id)
        bid = next(b for b, x in fake.banners.items() if x["textblocks"]["title_40_vkads"]["text"] == "Маникюр у дома")
        other = next(b for b in fake.banners if b != bid)
        assert "Предложить исправление" not in c.get(url + "/campaign/part/ads").text
        assert "не отклонено" in c.post(url + "/fix", data={"banner": str(bid)}).text
        fake.banners[bid].update(moderation_status="banned", moderation_reasons=[{"text": "Преувеличение в тексте"}])
        assert "Предложить исправление" in c.get(url + "/campaign/part/ads").text
        page = c.post(url + "/fix", data={"banner": str(bid)}).text
        assert "Преувеличение в тексте" in page and "Маникюр рядом с домом" in page and "Убрали обещание" in page
        assert asked[-1][0] == "vk_fix" and "Маникюр у дома" in asked[-1][1] and "Маникюр за час" in asked[-1][1]  # и соседи по группе
        apply = lambda **kw: c.post(url + "/fix/apply", data={"banner": str(bid), **kw}).text  # noqa: E731
        assert "длиннее" in apply(title="М" * 41, text="Запишитесь онлайн")
        assert "не изменился" in apply(title="Маникюр у дома", text="Запишитесь онлайн")
        apply(title="Маникюр  рядом с домом", text="Запишитесь онлайн на удобное время")
        b = fake.banners[bid]
        assert b["moderation_status"] == "pending" and b["textblocks"]["title_40_vkads"]["text"] == "Маникюр рядом с домом"
        assert b["textblocks"]["about_company_115"] == {"text": "ИП Иванов"} and b["content"]["icon_256x256"]  # остальное не потерялось
        assert asyncio.run(pvk.check("vkads_owner@vk@1", d.campaign_id, _draft(p.id).spec)) == []  # сверка видит новый текст
        assert "Исправление объявления" in c.get(url + "/campaign").text
        fake.banners[other].update(moderation_status="banned", moderation_reasons=[{"text": "Нужна лицензия"}])
        page = c.post(url + "/fix", data={"banner": str(other)}).text
        assert "Текстом не исправить" in page and "Загрузите лицензию" in page


def test_vk_rules():
    assert pvk.limit(10000) == 9000 and pvk.least(14) == 556
    assert pvk.limit(556) == 500 and not pvk.fits(555, 14)
    assert pvk.limit(10000, True) == 7300 and pvk.least(14, True) == 678  # бюджет с НДС: ÷ 1,22
    assert pvk.limit(678, True) == 500 and not pvk.fits(677, 14, True)
    forty = "Маникюр и педикюр в салоне у дома, запись"[:40]
    assert len(forty) == 40 and not ads.pair_problem({"title": forty, "text": "Текст объявления"}, [], "", [], limits=ads.LIMITS["vk_ads"])
    assert ads.pair_problem({"title": forty + "ь", "text": "Текст объявления"}, [], "", [], limits=ads.LIMITS["vk_ads"])
    assert ads.pair_problem({"title": "Маникюр 💅", "text": "Текст объявления"}, [], "", [], limits=ads.LIMITS["vk_ads"])
    assert json.dumps(pvk._status({"id": 1, "status": "blocked", "issues": [{"code": "NO_MONEY"}]}, [{"moderation_status": "banned"}]),
                      ensure_ascii=False) == json.dumps({"Id": 1, "Status": "REJECTED", "State": "SUSPENDED",
                                                         "StatusClarification": "На балансе кабинета нет денег"}, ensure_ascii=False)
