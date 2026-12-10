import asyncio
import itertools
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import ads, direct, forecast, yandex
from app.crypto import encrypt
from app.db import AdAccount, Business, Draft, Plan, User, get_session
from app.errors import UserError
from app.main import app
from tests.test_flow import _login

KW = {"groups": [{"name": "Маникюр", "phrases": [{"phrase": "маникюр цена", "count": 9}]},
                 {"name": "Педикюр", "phrases": [{"phrase": "педикюр", "count": 8}]}],
      "region_ids": ["213"], "minus_words": ["курсы"]}
ADS = {"groups": [{"name": n, "ads": [{"angle": "query", "title": n, "text": "Запишитесь"},
                                          {"angle": "offer", "title": n + " за час", "text": "Ждём вас"}]} for n in ("Маникюр", "Педикюр")],
       "callouts": ["Онлайн-запись"],
       "sitelinks": [{"title": t, "text": "", "url": f"https://example.com/{n}"} for n, t in enumerate(["Цены", "Запись", "Мастера", "Адрес"])]}
PLAN = {"ads": ADS, "forecast": {"cpc": 100}, "budget": 10000, "days": 14}


class Fake:
    """Кабинет в памяти. fail — номер вызова, ответ на который «теряется» уже после выполнения."""

    def __init__(self, fail=None):
        self.db = {"campaigns": [], "adgroups": [], "keywords": [], "ads": [], "adextensions": [], "sitelinks": []}
        self.next, self.fail, self.calls = itertools.count(100), fail, []
        self.tin = {"TinType": "PHYSICAL", "Tin": "500100732259"}  # данные для маркировки

    KEYS = {"campaigns": "Campaigns", "adgroups": "AdGroups", "keywords": "Keywords", "ads": "Ads",
            "adextensions": "AdExtensions", "sitelinks": "SitelinksSets"}

    async def __call__(self, token, service, method, params):
        self.calls.append((service, method))
        result = getattr(self, method)(service, params)
        if len(self.calls) == self.fail:
            raise UserError("Директ не ответил")
        return result

    def add(self, service, params):
        if service == "adimages":  # одинаковый файл — тот же номер
            import hashlib
            return {"AddResults": [{"AdImageHash": hashlib.md5(x["ImageData"].encode()).hexdigest()[:22]} for x in params["AdImages"]]}
        out = []
        for x in params[self.KEYS[service]]:
            x = {"Id": next(self.next), **x}
            if service == "campaigns":
                x["Status"] = "DRAFT"
            if service == "ads":
                ad = x["ResponsiveAd"]
                x["ResponsiveAd"] = {**ad, "Titles": [{"Title": t} for t in ad["Titles"]], "Texts": [{"Text": t} for t in ad["Texts"]]}
            if service == "adgroups":
                self.db["keywords"].append({"Id": next(self.next), "AdGroupId": x["Id"], "Keyword": direct.AUTO})
            self.db[service].append(x)
            out.append({"Id": x["Id"]})
        return {"AddResults": out}

    def update(self, service, params):
        if service == "clients":
            self.tin = params["Clients"][0]["TinInfo"]
            return {"UpdateResults": [{"ClientId": 1}]}
        for new in params[self.KEYS[service]]:
            old = next(x for x in self.db[service] if x["Id"] == new["Id"])
            old.update(new)
        return {"UpdateResults": [{"Id": n["Id"]} for n in params[self.KEYS[service]]]}

    def get(self, service, params):
        if service == "clients":
            return {"Clients": [{"ClientId": 1, **({"TinInfo": self.tin} if self.tin else {})}]}
        crit = params.get("SelectionCriteria", {})
        rows = self.db[service]
        if "AdGroupIds" in crit:
            rows = [x for x in rows if x["AdGroupId"] in crit["AdGroupIds"]]
        if "Ids" in crit:
            rows = [x for x in rows if x["Id"] in crit["Ids"]]
        if service == "ads":  # в ответе уточнения приходят объектами AdExtensions, картинки — в AdImages
            rows = [{**x, "ResponsiveAd": {**x["ResponsiveAd"], "AdImages": {"Items": [{"ImageHash": h, "Status": "ACCEPTED"} for h in x["ResponsiveAd"].get("AdImageHashes", [])]} if x["ResponsiveAd"].get("AdImageHashes") else None, "AdExtensions": [
                {"AdExtensionId": i, "Type": "CALLOUT"} for i in x["ResponsiveAd"].get("AdExtensionIds", [])]}} for x in rows]
        return {self.KEYS[service]: list(rows)}


def make(marker="abc"):
    return direct.spec(PLAN, "https://example.com/", KW, marker, 5, date(2026, 12, 1))


def test_spec_stays_within_approved_sum():
    s = make()
    assert s["limit"] <= PLAN["budget"] and not s["with_vat"] and (s["start"], s["end"]) == ("2026-12-02", "2026-12-15")
    taxed = direct.spec({**PLAN, "with_vat": True}, "https://example.com/", KW, "abc", 5, date(2026, 12, 1))
    assert taxed["with_vat"] and taxed["limit"] == int(PLAN["budget"] * 0.9 / 1.22)  # с НДС: налог вычитаем
    body = direct.campaign(s)["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]
    assert body["CustomPeriodBudget"]["AutoContinue"] == "NO" and body["BidCeiling"] == 150_000_000


def test_lost_answers_do_not_duplicate(monkeypatch):
    clean = Fake()
    monkeypatch.setattr(direct, "call", clean)
    assert asyncio.run(direct.save("t", make(), lambda c: None)) == []
    assert not {m for _, m in clean.calls} - {"add", "update", "get"}  # ни модерации, ни запуска
    auto = [k for k in clean.db["keywords"] if k["Keyword"] == direct.AUTO]
    assert all(k["AutotargetingSettings"]["Categories"]["Broader"] == "NO" for k in auto)
    size = {k: len(v) for k, v in clean.db.items()}
    assert size == {"campaigns": 1, "adgroups": 2, "keywords": 4, "ads": 4, "adextensions": 1, "sitelinks": 1}
    for n in range(1, len(clean.calls) + 1):  # сбой на любом шаге и повтор дают то же самое
        fake = Fake(n)
        monkeypatch.setattr(direct, "call", fake)
        try:
            asyncio.run(direct.save("t", make(), lambda c: None))
        except UserError:
            pass
        assert asyncio.run(direct.save("t", make(), lambda c: None)) == []
        assert {k: len(v) for k, v in fake.db.items()} == size


def test_changed_budget_is_reported(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    asyncio.run(direct.save("t", make(), lambda c: None))
    strategy = fake.db["campaigns"][0]["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]
    strategy["CustomPeriodBudget"] = {**strategy["CustomPeriodBudget"], "SpendLimit": 1}
    assert asyncio.run(direct.check("t", fake.db["campaigns"][0]["Id"], make())) == ["бюджет или срок"]


@pytest.mark.parametrize("change, message", [
    (lambda db: db["ads"][0]["ResponsiveAd"].update(Titles=[{"Title": "Чужой"}]), "объявления"),
    (lambda db: db["ads"][0]["ResponsiveAd"].update(Texts=[{"Text": "Чужой"}]), "объявления"),
    (lambda db: db["ads"][0]["ResponsiveAd"].update(Href="https://other.ru/"), "объявления"),
    (lambda db: db["ads"][0]["ResponsiveAd"].update(AdExtensionIds=[]), "уточнения"),
    (lambda db: db["ads"][0]["ResponsiveAd"].update(SitelinkSetId=None), "быстрые ссылки"),
    (lambda db: db["sitelinks"][0]["Sitelinks"][0].update(Title="Чужая"), "быстрые ссылки"),
    (lambda db: next(k for k in db["keywords"] if k["Keyword"] == direct.AUTO).update(AutotargetingSettings={
        **direct.AUTOTARGETING, "BrandOptions": {**direct.AUTOTARGETING["BrandOptions"], "WithCompetitorsBrand": "YES"}}),
     "автотаргетинг шире, чем задано"),
    (lambda db: next(k for k in db["keywords"] if k["Keyword"] == direct.AUTO).pop("AutotargetingSettings"),
     "настройки автотаргетинга прочитать не удалось"),
])
def test_changed_content_is_reported(monkeypatch, change, message):
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    asyncio.run(direct.save("t", make(), lambda c: None))
    change(fake.db)
    assert asyncio.run(direct.check("t", fake.db["campaigns"][0]["Id"], make())) == [message]


def test_unread_content_is_reported(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    asyncio.run(direct.save("t", make(), lambda c: None))

    async def call(token, service, method, params):
        if "ResponsiveAdFieldNames" in params:
            raise UserError("Директ отклонил запрос")
        return await fake(token, service, method, params)
    monkeypatch.setattr(direct, "call", call)
    assert asyncio.run(direct.check("t", fake.db["campaigns"][0]["Id"], make())) == ["тексты объявлений прочитать не удалось"]
    with pytest.raises(UserError):  # не видим готовые объявления — новые не создаём, чтобы не задвоить
        asyncio.run(direct.save("t", make(), lambda c: None))
    assert len(fake.db["ads"]) == 4


def test_moderated_campaign_is_not_touched(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    asyncio.run(direct.save("t", make(), lambda c: None))
    fake.db["campaigns"][0]["Status"], fake.calls = "MODERATION", []
    with pytest.raises(UserError):
        asyncio.run(direct.save("t", make(), lambda c: None))
    assert fake.calls == [("campaigns", "get")]


def test_item_errors_are_shown():
    with pytest.raises(UserError, match="нельзя"):
        direct.ids({"AddResults": [{"Errors": [{"Code": 1, "Message": "m", "Details": "нельзя"}]}]})


def test_draft_screen(monkeypatch):
    fake = Fake(fail=5)

    async def counters(token):
        return [{"id": 5, "site": "www.example.com"}]
    monkeypatch.setattr(direct, "call", fake)
    monkeypatch.setattr(yandex, "metrika_counters", counters)
    async def campaigns(token):
        return []
    monkeypatch.setattr(yandex, "direct_campaigns", campaigns)
    with TestClient(app) as c:
        with get_session() as s:
            u, other = User(yandex_id="d1", login="d"), User(yandex_id="d2", login="e")
            s.add_all([u, other])
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", keywords=KW, profile={})
            s.add(b)
            s.add(AdAccount(user_id=u.id, external_id="777", login="d", access_token_enc=encrypt("t")))
            s.flush()
            p = Plan(business_id=b.id, state="ready", budget=10000, days=14, ads=ADS, forecast={"cpc": 100, "level": "ok"})
            s.add(p)
            s.commit()
        url = f"/plan/{p.public_id}"
        _login(c, other.id)
        c.post(url + "/draft")
        assert not fake.calls
        c.cookies.clear()
        _login(c, u.id)
        assert "Сохранить черновик" in _page(c, url)
        assert "не сохранён в Директе" in c.get("/dashboard").text
        assert "Директ не ответил" in c.post(url + "/draft").text
        page = c.post(url + "/draft").text
        assert "Сохранено в кабинете" in page and "совпали с планом" in page
        page = c.get("/dashboard").text
        assert f"№ {fake.db['campaigns'][0]['Id']}" in page and "Черновик</span>" in page  # состояние прочитано из Директа

        async def down(*a):
            raise UserError(f"Директ не ответил. {direct.AGAIN}")
        with monkeypatch.context() as m:
            m.setattr(direct, "call", down)
            page = c.get(f"/business/{b.public_id}/campaigns").text
            assert "состояние неизвестно" in page and "Составить план" in page and "не задвоится" not in page
        assert c.get("/account").status_code == 200
        c.post(url + "/draft")
        assert len(fake.db["campaigns"]) == 1
        assert c.post(url + "/ads", data={"t0_0": "Новый", "x0_0": "Текст"}).status_code == 400
        with get_session() as s:
            assert s.query(Draft).one().campaign_id == fake.db["campaigns"][0]["Id"]


def test_group_landing_page(monkeypatch):
    plan = {**PLAN, "ads": {**ADS, "groups": [{**ADS["groups"][0], "url": "https://example.com/m"}, ADS["groups"][1]]}}
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    asyncio.run(direct.save("t", direct.spec(plan, "https://example.com/", KW, "m", 5, date(2026, 12, 1)), lambda c: None))
    assert [a["ResponsiveAd"]["Href"] for a in fake.db["ads"]] == ["https://example.com/m"] * 2 + ["https://example.com/"] * 2


def test_search_only(monkeypatch):
    s = direct.spec(PLAN, "https://example.com/", KW, "x", None, date(2026, 12, 1), networks=False)
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    assert asyncio.run(direct.save("t", s, lambda c: None)) == []
    strategy = fake.db["campaigns"][0]["UnifiedCampaign"]["BiddingStrategy"]
    assert strategy["Network"] == {"BiddingStrategyType": "SERVING_OFF", "PlacementTypes": {"Network": "NO", "Maps": "NO"}}
    strategy["Network"] = {"BiddingStrategyType": "NETWORK_DEFAULT"}
    assert asyncio.run(direct.check("t", fake.db["campaigns"][0]["Id"], s)) == ["показы на сайтах-партнёрах"]


def test_maps_are_off_and_checked(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    assert asyncio.run(direct.save("t", make(), lambda c: None)) == []
    camp = fake.db["campaigns"][0]
    side = camp["UnifiedCampaign"]["BiddingStrategy"]
    assert side["Network"]["PlacementTypes"] == {"Network": "YES", "Maps": "NO"}
    side["Search"]["PlacementTypes"] = {**direct.PLACES, "Maps": "YES"}
    assert asyncio.run(direct.check("t", camp["Id"], make())) == ["места показа в Поиске"]
    old = {k: v for k, v in make().items() if k != "places"}  # старый черновик: места не задавали и не сверяем
    assert "PlacementTypes" not in direct.campaign(old)["UnifiedCampaign"]["BiddingStrategy"]["Search"]
    assert asyncio.run(direct.check("t", camp["Id"], old)) == []


class Live(Fake):
    """Кабинет с модерацией и паузой. stuck — пауза принята, но не сработала."""

    stuck = False

    def add(self, service, params):
        out = super().add(service, params)
        for x in self.db["campaigns"]:
            x.setdefault("State", "OFF")
        for x in self.db["ads"]:
            x.setdefault("Status", "DRAFT")
        return out

    def moderate(self, service, params):
        for a in self.db["ads"]:
            if a["Id"] in params["SelectionCriteria"]["Ids"]:
                a["Status"] = "MODERATION"
        self.db["campaigns"][0]["Status"] = "MODERATION"
        return {"ModerateResults": [{"Id": i} for i in params["SelectionCriteria"]["Ids"]]}

    def _ads_state(self, params, state, key):
        for a in self.db["ads"]:
            if a["Id"] in params["SelectionCriteria"]["Ids"]:
                a["State"] = state
        return {key: [{"Id": i} for i in params["SelectionCriteria"]["Ids"]]}

    def suspend(self, service, params):
        if service == "ads":
            return self._ads_state(params, "SUSPENDED", "SuspendResults")
        c = self.db["campaigns"][0]
        if c["Status"] == "DRAFT":
            return {"SuspendResults": [{"Errors": [{"Code": 8300, "Details": "черновик"}]}]}
        if not self.stuck:
            c["State"] = "SUSPENDED"
        return {"SuspendResults": [{"Id": c["Id"]}]}

    def resume(self, service, params):
        if service == "ads":
            return self._ads_state(params, "ON", "ResumeResults")
        self.db["campaigns"][0]["State"] = "ON"
        return {"ResumeResults": [{"Id": self.db["campaigns"][0]["Id"]}]}

    def update(self, service, params):
        if service == "campaigns":
            new = params["Campaigns"][0]
            self.db["campaigns"][0]["UnifiedCampaign"].update(new.get("UnifiedCampaign", {}))
            if "NegativeKeywords" in new:
                self.db["campaigns"][0]["NegativeKeywords"] = new["NegativeKeywords"]
            if "Name" in new:
                self.db["campaigns"][0]["Name"] = new["Name"]
            return {"UpdateResults": [{"Id": params["Campaigns"][0]["Id"]}]}
        return super().update(service, params)


def _saved(monkeypatch, uid):
    """Владелец с сохранённым черновиком; возвращает кабинет и адрес плана."""
    from datetime import timedelta

    from app import launch
    fake = Live()
    monkeypatch.setattr(direct, "call", fake)
    s = direct.spec(PLAN, "https://example.com/", KW, uid, None, launch.today() + timedelta(days=3))
    asyncio.run(direct.save("t", s, lambda c: None))
    with get_session() as db:
        u = User(yandex_id=uid, login=uid)
        db.add(u)
        db.flush()
        b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile={}, keywords=KW)
        db.add_all([b, AdAccount(user_id=u.id, external_id=uid, login=uid, access_token_enc=encrypt("t"))])
        db.flush()
        p = Plan(business_id=b.id, state="ready", budget=10000, days=14, ads=ADS)
        db.add(p)
        db.flush()
        db.add(Draft(plan_id=p.id, account_id=uid, state="saved", spec=s, campaign_id=fake.db["campaigns"][0]["Id"]))
        db.commit()
        return fake, u.id, f"/plan/{p.public_id}/campaign"


def _page(c, url: str) -> str:
    """Страница вместе с блоками, которые браузер подгружает отдельно (data-part)."""
    html = c.get(url).text
    return html + "".join(c.get(u.replace("&amp;", "&")).text for u in re.findall(r'data-part="([^"]+)"', html))


def _allow(monkeypatch):
    import dataclasses

    from app import launch
    monkeypatch.setattr(launch, "settings", dataclasses.replace(launch.settings, launch_enabled=True))


def test_campaign_name(monkeypatch):
    """Своё название видно в списке, уходит в новый черновик и переименовывает уже сохранённую кампанию."""
    assert direct.spec({**PLAN, "name": "Маникюр зима"}, "https://example.com/", KW, "ab12", None)["name"] == "Маникюр зима · ab12"
    assert direct.spec(PLAN, "https://example.com/", KW, "ab12", None)["name"] == "Shoutout · example.com · ab12"
    fake, uid, url = _saved(monkeypatch, "rename")
    plan_url = url.removesuffix("/campaign")
    with TestClient(app) as c:
        _login(c, uid)
        page = c.post(plan_url + "/name", data={"name": "  Маникюр   к Новому году "})
        assert "Маникюр к Новому году" in page.text and "10\u00a0000 ₽ на 14 дн." in page.text
        assert fake.db["campaigns"][0]["Name"] == "Маникюр к Новому году · rename"
        with get_session() as db:
            p = db.scalar(select(Plan).where(Plan.public_id == plan_url.split("/")[-1]))
            assert db.scalar(select(Draft).where(Draft.plan_id == p.id)).spec["name"] == "Маникюр к Новому году · rename"
            b = db.get(Business, p.business_id)
        assert "Маникюр к Новому году" in c.get(f"/business/{b.public_id}/campaigns").text
        c.post(plan_url + "/name", data={"name": ""})
        assert fake.db["campaigns"][0]["Name"] == "Shoutout · example.com · rename"
        monkeypatch.setattr(direct, "rename", _refuse)
        page = c.post(plan_url + "/name", data={"name": "Другое"})
        assert page.status_code == 400 and "Директ не ответил" in page.text
        assert "Другое" not in c.get(plan_url).text


async def _refuse(*a):
    raise UserError("Директ не ответил")


def test_campaign_page_loads_direct_in_parts(monkeypatch):
    """Страница открывается из базы, ответы Директа приходят блоками; блок работает и без общей загрузки страницы."""
    fake, uid, url = _saved(monkeypatch, "parts")
    with TestClient(app) as c:
        _login(c, uid)
        shell = c.get(url).text
        parts = re.findall(r'data-part="([^"]+)"', shell)
        assert {u.split("/part/")[1].split("?")[0] for u in parts} == {"status", "check", "ads", "actions"}
        assert "Всё совпадает" not in shell and "Читаем состояние" in shell
        assert "Всё совпадает" in c.get(f"{url}/part/check?load=old").text  # вкладка пережила рестарт
        assert c.get(f"{url}/part/nope").status_code == 404
        monkeypatch.setattr(direct, "status", _refuse)
        assert "Директ не ответил" in c.get(f"{url}/part/status").text
        assert "Поставить на паузу" in c.get(f"{url}/part/actions").text  # пауза доступна, даже если состояние неизвестно


def test_launch_is_closed_by_default(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "launch-off")
    with TestClient(app) as c:
        _login(c, uid)
        assert "выключены" in _page(c, url)
        for action in ("moderate", "launch"):
            assert c.post(f"{url}/{action}", data={"sure": "yes"}).status_code == 403
    assert not {m for _, m in fake.calls} & {"moderate", "resume", "suspend"}


def test_moderation_launch_pause(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "launch-on")
    _allow(monkeypatch)
    camp = fake.db["campaigns"][0]
    with TestClient(app) as c:
        _login(c, uid)
        assert c.post(f"{url}/moderate").status_code == 400  # без отметки
        c.post(f"{url}/moderate", data={"sure": "yes"})
        assert (camp["Status"], camp["State"]) == ("MODERATION", "SUSPENDED")
        assert c.post(f"{url}/launch", data={"sure": "yes"}).status_code == 400 and camp["State"] == "SUSPENDED"
        camp["Status"] = "ACCEPTED"
        strategy = camp["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]
        right = strategy["CustomPeriodBudget"]
        strategy["CustomPeriodBudget"] = {**right, "SpendLimit": right["SpendLimit"] * 2}
        assert c.post(f"{url}/launch", data={"sure": "yes"}).status_code == 400 and camp["State"] == "SUSPENDED"
        strategy["CustomPeriodBudget"] = right
        assert "/campaign/launch" in _page(c, url)
        c.post(f"{url}/launch", data={"sure": "yes"})
        assert camp["State"] == "ON" and "не подтверждали" not in _page(c, url)
        camp["State"] = "OFF"  # сразу после запуска до даты начала Директ отдаёт OFF: кнопки запуска быть не должно
        page = _page(c, url)
        assert "/campaign/launch" not in page and "/campaign/pause" in page
        camp["State"] = "ON"
        c.post(f"{url}/pause")
        assert camp["State"] == "SUSPENDED"
        camp["State"] = "ON"  # включили в кабинете
        assert "не подтверждали" in _page(c, url)


def test_no_moderation_without_marking_data(monkeypatch):
    from app import marking
    fake, uid, url = _saved(monkeypatch, "launch-mark")
    _allow(monkeypatch)
    fake.tin = None
    with TestClient(app) as c:
        _login(c, uid)
        assert "Заполнить в настройках" in _page(c, url)
        page = c.post(f"{url}/moderate", data={"sure": "yes"})
        assert page.status_code == 400 and "маркировки" in page.text
        assert ("ads", "moderate") not in fake.calls
        assert "Не заполнено" in c.get("/account").text
        for kind, tin in (("LEGAL", "123"), ("PHYSICAL", "500100732258"), ("NOPE", "500100732259")):
            assert c.post("/account/marking", data={"type": kind, "tin": tin}).status_code == 400
        assert fake.tin is None
        c.post("/account/marking", data={"type": "INDIVIDUAL", "tin": "5001 0073 2259"})
        assert fake.tin == {"TinType": "INDIVIDUAL", "Tin": "500100732259"}
        assert "••••••••2259" in c.get("/account").text
        c.post(f"{url}/moderate", data={"sure": "yes"})
        assert fake.db["campaigns"][0]["Status"] == "MODERATION"
    assert marking.problem("LEGAL", "7707083893") is None and marking.problem("FOREIGN_LEGAL", "DE123") is None


def test_failed_pause_after_moderation_is_visible(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "launch-stuck")
    _allow(monkeypatch)
    fake.stuck = True
    with TestClient(app) as c:
        _login(c, uid)
        assert c.post(f"{url}/moderate", data={"sure": "yes"}).status_code == 400
        assert "не подтверждали" in _page(c, url)
        fake.stuck = False
        c.post(f"{url}/moderate", data={"sure": "yes"})  # повтор не отправляет второй раз, но ставит паузу
        assert fake.db["campaigns"][0]["State"] == "SUSPENDED"
    assert [m for _, m in fake.calls].count("moderate") == 1


def test_limit_only_goes_down(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "launch-limit")
    with TestClient(app) as c:
        _login(c, uid)
        for bad in ("12000", "10000", "100", "много", ""):
            assert c.post(f"{url}/limit", data={"budget": bad}).status_code == 400
        c.post(f"{url}/limit", data={"budget": "8 000"})
        budget = fake.db["campaigns"][0]["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]["CustomPeriodBudget"]
        assert budget["SpendLimit"] == direct.limit(8000) * direct.MICRO and budget["AutoContinue"] == "NO"
        page = _page(c, url)
        assert "8000 ₽" in page and "Всё совпадает" in page
        assert c.post(f"{url}/limit", data={"budget": "9000"}).status_code == 400  # обратно не поднять


def test_stranger_cannot_touch_campaign(monkeypatch):
    fake, _, url = _saved(monkeypatch, "launch-own")
    _, other, _ = _saved(monkeypatch, "launch-other")
    monkeypatch.setattr(direct, "call", fake)
    fake.calls.clear()
    with TestClient(app) as c:
        _login(c, other)
        c.post(f"{url}/pause", follow_redirects=False)
        assert fake.calls == []


def test_campaign_labels():
    assert yandex.campaign_label({"Status": "DRAFT", "State": "OFF"}) == "Черновик"
    assert yandex.campaign_label({"Status": "ACCEPTED", "State": "SUSPENDED"}) == "На паузе"
    assert yandex.campaign_label({"Status": "DRAFT", "State": "ARCHIVED"}) == "В архиве"


def test_word_forms_of_minus_words_are_not_a_mismatch(monkeypatch):
    s = direct.spec(PLAN, "https://example.com/", {**KW, "minus_words": ["бесплатно", "бесплатный", "курсы"]}, "x", None)
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    assert asyncio.run(direct.save("t", s, lambda c: None)) == []
    camp = fake.db["campaigns"][0]
    camp["NegativeKeywords"] = {"Items": ["бесплатно", "курсы"]}
    assert asyncio.run(direct.check("t", camp["Id"], s)) == []
    camp["NegativeKeywords"] = {"Items": ["бесплатно"]}
    assert "минус-слова" in asyncio.run(direct.check("t", camp["Id"], s))


def test_each_ad_is_a_fixed_pair(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    asyncio.run(direct.save("t", make(), lambda c: None))
    assert all(len(a["ResponsiveAd"]["Titles"]) == len(a["ResponsiveAd"]["Texts"]) == 1 for a in fake.db["ads"])
    fake.db["ads"][0]["ResponsiveAd"]["Titles"] = [{"Title": "Подменили"}]
    auto = next(k for k in fake.db["keywords"] if k["Keyword"] == direct.AUTO)
    auto["AutotargetingSettings"] = {**direct.AUTOTARGETING, "Categories": {**direct.AUTOTARGETING["Categories"], "Broader": "YES"}}
    assert asyncio.run(direct.check("t", fake.db["campaigns"][0]["Id"], make())) == ["объявления", "автотаргетинг шире, чем задано"]


def test_old_plans_become_pairs():
    assert direct.variants({"titles": ["А", "Б", "В"], "texts": ["Г", "Д"]}) == [
        {"angle": None, "title": "А", "text": "Г"}, {"angle": None, "title": "Б", "text": "Д"}]


def test_old_spec_without_sitelinks(monkeypatch):
    s = make()
    del s["sitelinks"]  # черновик, утверждённый до появления быстрых ссылок
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    assert asyncio.run(direct.save("t", s, lambda c: None)) == [] and not fake.db["sitelinks"]


def test_merged_groups_reach_the_draft(monkeypatch):
    fake = Fake()

    async def counters(token):
        return []

    async def monthly(token, phrases, regions):
        return {"shows": 900, "clicks": 30, "cost": 30000.0, "asked": 3, "phrases": [
            {"phrase": "маникюр цена", "shows": 600, "clicks": 25, "cpc": 900}, {"phrase": "педикюр", "shows": 200, "clicks": 4, "cpc": 1500},
            {"phrase": "педикюр цена", "shows": 100, "clicks": 1, "cpc": 2000}]}

    async def write(prof, kw, model=None):
        return {"groups": [{"name": g["name"], "url": None, "ads": [{"angle": "query", "title": g["name"][:50], "text": "Запишитесь"}]}
                           for g in kw["groups"]], "callouts": [], "sitelinks": [], "sitelinks_refused": ["Цены: длинно"]}
    monkeypatch.setattr(direct, "call", fake)
    monkeypatch.setattr(yandex, "metrika_counters", counters)
    monkeypatch.setattr(ads, "write", write)
    monkeypatch.setattr(forecast, "request", monthly)
    kw = {**KW, "collected": 3, "city": "Москва", "groups": [*KW["groups"], {"name": "Цены", "phrases": [{"phrase": "педикюр цена", "count": 3}]}]}
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="m1", login="m")
            s.add(u)
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", keywords=kw, profile={})
            s.add_all([b, AdAccount(user_id=u.id, external_id="778", login="m", access_token_enc=encrypt("t"))])
            s.commit()
        _login(c, u.id)
        page = c.post(f"/business/{b.public_id}/plan", data={"budget": "10000", "days": "14"})
        url = page.url.path
        assert "Часть похожих групп объединена" in page.text and "2000 ₽" in page.text and "Цены: длинно" in page.text
        assert page.text.index("педикюр цена</td>") < page.text.index("маникюр цена</td>")
        c.post(url + "/ads", data={"t0_0": "Маникюр", "x0_0": "Ждём", "t1_0": "Педикюр", "x1_0": "Запись"})
        assert f'href="{url}/demo"' in _page(c, url) and c.get(url + "/demo").status_code == 200
        assert "совпали с планом" in c.post(url + "/draft").text
    assert [g["Name"] for g in fake.db["adgroups"]] == ["1. Маникюр", "2. Педикюр + Цены"]
    assert len([k for k in fake.db["keywords"] if k["Keyword"] != direct.AUTO]) == 3


def test_direct_collapses_word_forms_and_repeated_phrases(monkeypatch):
    """Как в кабинете 2026-12-02: «овощи»/«овощей» — одно минус-слово, «доставка воков» не создаётся рядом с «вок доставка»."""
    kw = {**KW, "minus_words": ["овощи", "овощей", "корпусный", "корпусных", "курсы"]}
    s = direct.spec(PLAN, "https://example.com/", kw, "x", None)
    s["groups"][0]["phrases"] = s["groups"][0]["phrases"] + ["вок доставка", "доставка воков"]
    fake = Fake()
    monkeypatch.setattr(direct, "call", fake)
    assert asyncio.run(direct.save("t", s, lambda c: None)) == []
    camp = fake.db["campaigns"][0]
    camp["NegativeKeywords"] = {"Items": ["овощей", "корпусных", "курсы"]}
    fake.db["keywords"] = [k for k in fake.db["keywords"] if k["Keyword"] != "доставка воков"]
    assert asyncio.run(direct.check("t", camp["Id"], s)) == []
    fake.db["keywords"] = [k for k in fake.db["keywords"] if k["Keyword"] != "вок доставка"]
    assert "фразы" in asyncio.run(direct.check("t", camp["Id"], s))
    camp["NegativeKeywords"] = {"Items": ["овощей", "курсы"]}
    assert "минус-слова" in asyncio.run(direct.check("t", camp["Id"], s))


def test_same_word():
    from app import keywords
    assert keywords.same_word("вок", "воков") and keywords.same_word("овощи", "овощей")
    assert keywords.same_word("ингредиенты", "ингредиентов")
    assert not keywords.same_word("пицца", "пиццерия") and not keywords.same_word("суп", "сушеный")
