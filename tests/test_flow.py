import asyncio
import base64
import json

import itsdangerous
import pytest
from fastapi.testclient import TestClient

from app import web
from app import ads, direct, forecast, keywords, llm, profile, regions, site, topics, websearch, wordstat
from app.config import settings
from app.db import Business, Plan, User, get_session
from app.errors import UserError
from app.main import app

SITE = "Маникюр с покрытием 2 000 ₽. Москва, ул. Мира, 5. " * 10


def prof(**kw):
    return {**profile.empty(), **kw}


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://10.0.0.1/", "http://169.254.169.254/", "http://localhost/",
                                 "http://[::1]/", "http://[::ffff:127.0.0.1]/"])
def test_internal_addresses_blocked(url):
    with pytest.raises(UserError):
        asyncio.run(site.read_site(url))


@pytest.mark.parametrize("url", ["ftp://a.ru", "http://a.ru:5432/", "http://u:p@a.ru", "", "http://a.ru:bad"])
def test_bad_urls(url):
    with pytest.raises(UserError):
        site.normalize_url(url)


def test_html_skips_scripts():
    text, links = site.parse_html("<p>Цены</p><script>x()</script><a href='/price'>Прайс</a>")
    assert "x()" not in text and links == [["/price", " Прайс"]]


def test_unconfirmed_facts_become_assumptions():
    item = lambda v, q: {"value": v, "basis": "site", "quote": q}
    p = profile.verify(prof(services=[item("Маникюр — 2000 ₽", "Маникюр с покрытием 2 000 ₽"),
                                      item("Маникюр — 1500 ₽", "Маникюр с покрытием 2 000 ₽"),
                                      item("Педикюр", "педикюр")]), SITE)
    assert [i["basis"] for i in p["services"]] == ["site", "assumption", "assumption"]


def test_owner_edits():
    old = prof(services=[{"value": "A", "basis": "site", "quote": "A"}, {"value": "B", "basis": "assumption", "quote": ""}])
    new = profile.from_form({"services": ["A\r\nB\r\n\r\nC"]}, old)
    assert [i["basis"] for i in new["services"]] == ["site", "owner", "owner"]


def test_selection_is_safe():
    r = keywords.assemble({"groups": [{"name": "g", "ids": [0, 0, 99, -1]}], "minus_words": ["маникюра", "Курсы", "a b"]},
                          [("маникюр цена", 10), ("курсы маникюра", 9)])
    assert r["groups"][0]["phrases"] == [{"phrase": "маникюр цена", "count": 10}]
    assert r["minus_words"] == ["курсы"]


def test_minus_words_spare_services():
    r = keywords.assemble({"groups": [{"name": "g", "ids": [0]}], "minus_words": ["ресниц", "курсы"]},
                          [("маникюр", 10), ("ламинирование ресниц курсы", 9)], "Услуги для ресниц")
    assert r["minus_words"] == ["курсы"]


def test_pick_is_fair_and_region_by_part():
    assert [p for p, _ in keywords.pick([[("a", 999), ("b", 998)], [("c", 10), ("d", 3)]])] == ["a", "b", "c"]
    tree = [{"id": "10174", "label": "Санкт-Петербург и Ленинградская область", "children": [{"id": "2", "label": "Санкт-Петербург"}]}]
    assert wordstat.find_region(tree, "Ленинградская область", part=True) == ["10174"]
    assert wordstat.find_region(tree, "Санкт-Петербург") == ["2"]


def test_region_must_be_unambiguous():
    tree = [{"id": "1", "label": "Россия", "children": [{"id": "2", "label": "Киров"}, {"id": "3", "label": "Киров"}]}]
    assert wordstat.find_region(tree, "киров") == ["2", "3"] and wordstat.find_region(tree, "Россия") == ["1"]


def test_several_cities(monkeypatch):
    async def call(method, body):
        return {"regions": [{"id": "213", "label": "Москва"}, {"id": "2", "label": "Санкт-Петербург"}]}
    monkeypatch.setattr(wordstat, "_call", call)
    assert asyncio.run(wordstat.region_ids("Москва , Питер, Нарния")) == (["213", "2"], ["Нарния"])


def test_small_towns_come_from_direct(monkeypatch):
    rows = [(225, "Россия", "Country", None), (10174, "Область", "Federation subject", 225), (2, "Санкт-Петербург", "City", 10174),
            (7, "Мурино", "City", 10174), (8, "Бугры", "Village", 10174), (9, "Другая", "Federation subject", 225),
            (10, "Бугры", "Village", 9), (11, "Парголово", "Village", 2)]

    async def call(method, body):
        return {"regions": [{"id": "10174", "label": "Область", "children": [{"id": "2", "label": "Санкт-Петербург"}]}]}

    async def dictionaries(token, service, method, params):
        return {"GeoRegions": [dict(zip(("GeoRegionId", "GeoRegionName", "GeoRegionType", "ParentId"), r)) for r in rows]}
    monkeypatch.setattr(wordstat, "_call", call)
    monkeypatch.setattr(regions.direct, "call", dictionaries)
    monkeypatch.setattr(regions, "_geo", {})
    ask = lambda cities, token="t": asyncio.run(regions.resolve(cities, token))  # noqa: E731
    # тёзка из другой области отброшен, посёлок внутри выбранного города не повторяем
    assert ask("Санкт-Петербург, Мурино, Бугры, Парголово") == (["2", "7", "8"], ["2"])
    assert ask("Мурино") == (["7"], ["10174"])  # частоты по ближайшей территории
    for cities, token in (("Бугры", "t"), ("Нарния", "t"), ("Мурино", None)):
        with pytest.raises(UserError):
            ask(cities, token)


def test_llm_refusal_and_incomplete():
    with pytest.raises(UserError):
        llm.extract({"status": "incomplete"})
    with pytest.raises(UserError):
        llm.extract({"status": "completed", "output": [{"content": [{"type": "refusal", "refusal": "no"}]}]})
    assert llm.extract({"status": "completed", "output": [{"type": "reasoning"}, {
        "content": [{"type": "output_text", "text": '{"a": 1}'}]}]}) == {"a": 1}


def _login(client, user_id):
    raw = base64.b64encode(json.dumps({"user_id": user_id}).encode())
    client.cookies.set("session", itsdangerous.TimestampSigner(settings.session_secret).sign(raw).decode())


def test_full_flow(monkeypatch):
    async def read(url):
        return SITE, [{"url": "https://example.com/manicure", "label": "Маникюр"}]

    async def ask(name, user, schema, model=None):
        data = {"profile": prof(city="Москва", services=[{"value": "Маникюр — 2000 ₽", "basis": "site",
                                                         "quote": "Маникюр с покрытием 2 000 ₽"}],
                                audience=[{"value": "Женщины", "basis": "assumption", "quote": ""}],
                                advantages=[{"value": "Мастера со стажем", "basis": "web", "quote": "мастера со стажем",
                                             "source": "https://2gis.ru/moscow/firm/1"}]),
                "seeds": {"seeds": ["маникюр"]}, "more_seeds": {"seeds": ["ногти"]},
                "keywords": {"groups": [{"name": "Маникюр", "ids": [0]}], "minus_words": ["курсы"], "foreign_brands": []},
                "ads": {"groups": [{"index": 0, "ads": [
                    {"angle": "offer", "title": "Маникюр за 2000 ₽", "text": "Запись на удобное время."},
                    {"angle": "offer", "title": "Маникюр за 999 ₽", "text": "Запишитесь сегодня."},
                    {"angle": "query", "title": "Маникюр в Москве", "text": "Лучший маникюр города"},
                    {"angle": "difference", "title": "Запись на маникюр", "text": "Текст о другом бизнесе."}], "page": 0}],
                        "callouts": ["Онлайн-запись"]},
                "review": {"ads": [{"index": 0, "ok": True, "reason": ""}, {"index": 1, "ok": False, "reason": "не по теме"}]}}[name]
        return llm.Result(data, 0, 0, 0)

    async def call(method, body):
        if method == "getRegionsTree":
            return {"regions": [{"id": "213", "label": "Москва"}]}
        assert body["regions"] == ["213"]
        return {"results": [{"phrase": "маникюр цена", "count": "120"}, {"phrase": "редкая", "count": "2"}, {"phrase": "курсы", "count": "50"}]}

    async def opens(url):
        return True

    async def find(url, text):
        return [{"url": "https://2gis.ru/moscow/firm/1", "title": "Салон", "text": "Мастера со стажем"}]

    monkeypatch.setattr(websearch, "find", find)
    monkeypatch.setattr(site, "read_site", read)
    monkeypatch.setattr(site, "opens", opens)
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(wordstat, "_call", call)
    with TestClient(app) as c:
        with get_session() as s:
            u, other = User(yandex_id="1", login="a"), User(yandex_id="2", login="b")
            s.add_all([u, other])
            s.commit()
        _login(c, u.id)
        assert "moy-salon" in c.get("/dashboard").text
        page = c.post("/business", data={"url": "example.com"})
        assert "Маникюр — 2000 ₽" in page.text and "предположение" in page.text
        assert "из открытых источников: <a href=\"https://2gis.ru/moscow/firm/1\"" in page.text
        with get_session() as s:
            b = s.query(Business).filter_by(user_id=u.id).one()
        page = c.post(f"/business/{b.public_id}/profile", data={"city": "Москва", "services": "Маникюр — 2000 ₽"})
        assert "маникюр цена" in page.text and "редкая" not in page.text and "курсы" in page.text
        page = c.post(f"/business/{b.public_id}/keywords", data={"g0": "маникюр цена\nманикюр рядом", "minus": "курсы, маникюр"})
        assert "добавлен вами" in page.text
        assert c.post(f"/business/{b.public_id}/plan", data={"budget": "100", "days": "7"}).status_code == 400
        page = c.post(f"/business/{b.public_id}/plan", data={"budget": "10 000", "days": "7"})
        assert "Маникюр за 2000 ₽" in page.text and "999" not in page.text and "Лучший" not in page.text
        assert "о другом бизнесе" not in page.text
        assert "Подключите кабинет" in page.text and "https://example.com/manicure" in page.text
        plan_url = page.url.path
        assert c.post(plan_url + "/ads", data={"t0_0": "а" * 60, "x0_0": "Текст"}).status_code == 400
        assert c.post(plan_url + "/ads", data={"t0_0": "Т", "x0_0": "Текст", "u0": "https://evil.ru/a"}).status_code == 400
        assert "Новый заголовок" in c.post(plan_url + "/ads", data={"t0_0": "Новый заголовок", "x0_0": "Текст"}).text
        assert "Бюджет без НДС" in c.get(f"/business/{b.public_id}/campaigns").text
        c.post("/account/vat", data={"vat": "with"}, follow_redirects=False)  # настройка владельца — только для новых планов
        assert "Бюджет с НДС" in c.get(f"/business/{b.public_id}/campaigns").text
        taxed = c.post(f"/business/{b.public_id}/plan", data={"budget": "10 000", "days": "7"}).url.path
        assert "10000 ₽ с НДС минус НДС и запас" in c.get(taxed).text and "10000 ₽ без НДС минус запас" in c.get(plan_url).text
        with get_session() as s:
            assert [p.budget_with_vat for p in s.query(Plan).filter_by(business_id=b.id).order_by(Plan.id)] == [False, True]
        c.cookies.clear()
        _login(c, other.id)
        for path in ("", "/keywords", "/campaigns"):
            page = c.get(f"/business/{b.public_id}{path}")
            assert "маникюр цена" not in page.text and "example.com" not in page.text and page.url.path == "/business/new"
        for path in ("scan", "collect"):
            c.post(f"/business/{b.public_id}/{path}")
        with get_session() as s:
            assert s.get(Business, b.id).state == "keywords_ready"
        assert "Новый заголовок" not in c.get(plan_url).text


def test_foreign_brands_removed():
    cands = [("доставка яндекс", 50), ("доставка северяне", 40), ("доставка", 30)]
    r = keywords.assemble({"groups": [{"name": "g", "ids": [0, 1, 2]}], "minus_words": [],
                           "foreign_brands": ["яндекс", "северяне", "нету"]}, cands, "Ресторан Северяне")
    assert [p["phrase"] for p in r["groups"][0]["phrases"]] == ["доставка северяне", "доставка"]
    assert r["minus_words"] == ["яндекс"]


def test_same_profile_reuses_seeds(monkeypatch):
    calls = []

    async def ask(name, user, schema, model=None):
        calls.append(name)
        return llm.Result({"groups": [{"name": "g", "ids": [0]}], "minus_words": [], "foreign_brands": [],
                           "seeds": ["a b"]}, 0, 0, 0)

    async def top(phrase, regions):
        return [(phrase + " x", 10)]
    monkeypatch.setattr(llm, "ask", ask)

    async def tree(method, body):
        return {"regions": [{"id": "213", "label": "Москва"}]}
    monkeypatch.setattr(wordstat, "_call", tree)
    monkeypatch.setattr(wordstat, "top", top)
    p = prof(city="Москва", services=[{"value": "A", "basis": "site", "quote": "A"}])
    first = asyncio.run(keywords.collect(p))
    assert calls == ["seeds", "more_seeds", "keywords"]
    second = asyncio.run(keywords.collect(p, first))
    assert calls[3:] == ["keywords"] and second["seeds"] == first["seeds"]


@pytest.mark.parametrize("line", ["Цена 1500 ₽", "Кейс для Черкизово", "Лучший семинар", "Звоните +7 983 525-13-13",
                                  "СКИДКИ СЕГОДНЯ", "Ура!!", "а" * 57, "Гарантия результата"])
def test_bad_ad_lines(line):
    assert ads.problem(line, 56, "Семинар 4 часа", ["Черкизово"])


@pytest.mark.parametrize("line, own, ok", [
    ("АКЦИЯ на роллы", "", False), ("СУШИ с доставкой", "", False), ("Монтаж по ГОСТ", "", True),
    ("Обеды в КЛЁН", "Ресторан КЛЁН", True), ("Обеды в КЛЁН", "Ресторан Клён", False),
    ("Крупнейший выбор роллов", "", False), ("Наилучшие роллы", "", False), ("Школа номер 1", "", False),
    ("Роллы и суши на самовывоз", "", True), ("Кафе в самом центре", "", True)])
def test_caps_and_superlatives(line, own, ok):
    names = ads.own_caps({"name": [{"value": own}]})
    assert (ads.problem(line, 56, "1", [], names) is None) is ok


def test_good_ad_line():
    assert ads.problem("Семинар по ИИ за 4 часа", 56, "Семинар 4 часа", ["Черкизово"]) is None


def test_estimate():
    m = {"shows": 3073, "clicks": 156, "cost": 188000.0}
    assert forecast.estimate(m, 10000, 7)["level"] == "few"
    assert forecast.estimate(m, 384000, 30)["level"] == "demand"
    assert forecast.estimate({"shows": 5, "clicks": 0, "cost": 0.0}, 5000, 7)["level"] == "nodata"


def test_forecast_deletes_report(monkeypatch):
    calls = []

    async def call(token, method, param=None):
        calls.append(method)
        return {"CreateNewForecast": 7, "GetForecastList": [{"ForecastID": 7, "StatusForecast": "Done"}],
                "GetForecast": {"Common": {"Shows": 1, "PremiumClicks": 2, "PremiumMin": 3.5}, "Phrases": [
                    {"Phrase": "a", "Shows": 1, "PremiumClicks": 2, "PremiumMin": 1.75},
                    {"Phrase": "b", "Shows": 0, "PremiumClicks": 0, "PremiumMin": 9}]}}.get(method, 1)

    async def sleep(_):
        pass
    monkeypatch.setattr(forecast, "_call", call)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    assert asyncio.run(forecast.request("t", ["a"], ["213"])) == {
        "shows": 1, "clicks": 2, "cost": 3.5, "asked": 1, "phrases": [{"phrase": "a", "shows": 1, "clicks": 2, "cpc": 2},
                                                                     {"phrase": "b", "shows": 0, "clicks": 0, "cpc": None}]}
    assert calls[-1] == "DeleteForecastReport"


def test_login_connects_own_cabinet(monkeypatch):
    """Прав login:* нет: вход по id и логину из /info, кабинет того же логина подключается сам."""
    from urllib.parse import parse_qs, urlparse

    from app import yandex
    from app.db import AdAccount
    cabinets = {"tok-own": {"ClientId": 950501, "Login": "own-login", "Currency": "RUB"}}

    async def exchange(code):
        return {"access_token": code, "refresh_token": "r", "expires_in": 3600, "scope": "direct:api audience:use"}

    async def info(token):
        return {"id": "9001", "login": "own-login", "client_id": "x", "psuid": "p"}

    async def client(token):
        if token not in cabinets:
            raise yandex.YandexError("нет кабинета")
        return cabinets[token]

    monkeypatch.setattr(yandex, "exchange_code", exchange)
    monkeypatch.setattr(yandex, "user_info", info)
    monkeypatch.setattr(yandex, "direct_client", client)

    def sign_in(c, code):
        query = parse_qs(urlparse(c.get("/auth/yandex/login", follow_redirects=False).headers["location"]).query)
        assert "scope" not in query and "force_confirm" not in query  # все права приложения, без выбора аккаунта
        return c.get("/auth/yandex/callback", params={"code": code, "state": query["state"][0]}, follow_redirects=False)

    with TestClient(app) as c:
        assert sign_in(c, "tok-none").headers["location"] == "/dashboard"  # кабинета нет — вход всё равно проходит
        with get_session() as s:
            user = s.query(User).filter_by(yandex_id="9001").one()
            assert user.login == "own-login" and s.query(AdAccount).filter_by(user_id=user.id).count() == 0
            user.name, user.email = "Алексей", "a@example.com"
            s.commit()
        sign_in(c, "tok-own")
        with get_session() as s:
            user = s.query(User).filter_by(yandex_id="9001").one()
            acc = s.query(AdAccount).filter_by(user_id=user.id).one()
            assert (user.name, user.email) == ("Алексей", "a@example.com")  # без login:* не затираем
            assert acc.login == "own-login" and acc.scope == "direct:api audience:use"
            acc.external_id, acc.login = "950777", "other-login"  # кабинет другого логина, подключённый вручную
            s.commit()
        sign_in(c, "tok-own")
        with get_session() as s:
            assert s.query(AdAccount).filter_by(user_id=user.id).one().login == "other-login"
        query = parse_qs(urlparse(c.get("/account/connect", follow_redirects=False).headers["location"]).query)
        assert "scope" not in query and query["force_confirm"] == ["yes"]


def test_allowed_logins(monkeypatch):
    from types import SimpleNamespace
    assert web.allowed("anyone")
    monkeypatch.setattr(web, "settings", SimpleNamespace(allowed_logins=frozenset({"alexey-l"})))
    assert web.allowed("Alexey.L") and not web.allowed("other")


def test_landing_links_and_old_profiles(monkeypatch):
    links = [["/rolls", "Роллы"], ["https://other.ru/a", "Чужой"], ["/", "Главная"], ["tel:+7", "Звонок"], ["/pizza", ""]]
    assert site.inner_links("https://a.ru/", links) == [{"url": "https://a.ru/rolls", "label": "Роллы"}]
    old = prof(services=[{"value": "Роллы", "basis": "site", "quote": "Роллы"}])
    del old["offers"], old["pages"]  # профиль, сохранённый до появления полей
    assert "Роллы" in ads.facts(old) and "Роллы" in profile.as_text(old)
    assert profile.from_form({"offers": ["Скидка 20% по будням"]}, old)["offers"][0]["basis"] == "owner"

    async def ask(name, user, schema, model=None):
        return llm.Result({"groups": [{"index": 0, "ads": [{"angle": "query", "title": "Роллы", "text": "Доставка"}],
                                       "page": 0}], "callouts": [], "ads": []}, 0, 0, 0)

    async def dead(url):
        return False
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(site, "opens", dead)
    page = {"url": "https://a.ru/rolls", "label": "Роллы"}
    kw = {"groups": [{"name": "Роллы", "phrases": [{"phrase": "роллы", "count": 9}]}]}
    assert asyncio.run(ads.write(prof(pages=[page]), kw))["groups"][0]["url"] is None


def test_redirect_to_home_is_not_a_landing(monkeypatch):
    async def get(url):
        return "https://a.ru/", ""
    monkeypatch.setattr(site, "_get", get)
    assert not asyncio.run(site.opens("https://a.ru/rolls"))


def test_landing_check_retries_once(monkeypatch):
    calls = []

    async def get(url):
        calls.append(url)
        if len(calls) == 1:
            raise UserError("сбой")
        return url, ""
    monkeypatch.setattr(site, "_get", get)
    assert asyncio.run(site.opens("https://a.ru/rolls")) and len(calls) == 2

    async def broken(url):
        raise UserError("404")
    monkeypatch.setattr(site, "_get", broken)
    assert not asyncio.run(site.opens("https://a.ru/rolls"))


@pytest.mark.parametrize("ad, why", [
    ({"title": "Семинар по ИИ для команды", "text": "Семинар по ИИ для команды"}, "повторяет заголовок"),
    ({"title": "Обучение ИИ", "text": "Цена 1500 ₽"}, "числа нет"),
    ({"title": "Семинар по ИИ", "text": "Другой текст"}, "другое объявление")])
def test_bad_pairs(ad, why):
    assert why in ads.pair_problem(ad, [{"title": "Семинар по ИИ", "text": "Очно"}], "Семинар 4 часа", [])


def test_rejected_ad_is_rewritten_once(monkeypatch):
    asked = []

    async def ask(name, user, schema, model=None):
        asked.append((name, user))
        n = sum(x == "ads" for x, _ in asked)
        if name == "ads":
            items = [("Роллы с доставкой", "Привезём домой"), ("Сеты роллов", "Выберите в меню"), ("Роллы на ужин", "Закажите на сайте")]
            return llm.Result({"groups": [{"index": 0, "page": -1, "ads": [
                {"angle": "query", "title": t if n == 1 else t + " сегодня", "text": x} for t, x in items]}], "callouts": []}, 0, 0, 0)
        return llm.Result({"ads": [{"index": 1, "ok": n > 1, "reason": "непонятно"}]}, 0, 0, 0)
    monkeypatch.setattr(llm, "ask", ask)
    got = asyncio.run(ads.write(prof(), {"groups": [{"name": "Роллы", "phrases": [{"phrase": "роллы", "count": 9}]}]}))["groups"][0]["ads"]
    assert [x for x, _ in asked] == ["ads", "review", "ads", "review"]
    assert "непонятно" in asked[2][1] and "Уже приняты" in asked[2][1]
    assert len(got) == 3 and "Сеты роллов" not in [a["title"] for a in got]


def _facts(**kw):
    return prof(**{k: [{"value": x, "basis": "owner", "quote": ""} for x in v] for k, v in kw.items()})


@pytest.mark.parametrize("text, topic", [
    ("Вино и пиво", "алкоголь"), ("Винная карта", "алкоголь"), ("Бокал вина", "алкоголь"), ("Кальян-бар", "табак и кальяны"),
    ("Онлайн-казино", "азартные игры"), ("Винегрет и виноград", None), ("Винтажная мебель", None), ("Ромашковый чай", None),
    ("Молочный коктейль", None), ("Безалкогольный мохито", None), ("Табурет", None), ("Мидии в винном соусе", None)])
def test_forbidden_words(text, topic):
    assert topics.forbidden(text) == topic
    assert bool(ads.problem(text, 56, "", [])) is bool(topic)


def test_topics_stop_and_warn():
    cafe = _facts(activity=["Ресторан и винный бар"], services=["Ужины", "Вино"])
    assert topics.stop(cafe) is None and "алкоголь" in topics.warnings(cafe)[0]
    assert "алкоголь" in topics.stop(_facts(activity=["Магазин напитков"], services=["Вино", "Пиво"]))
    assert "табак" in topics.stop(_facts(activity=["Табачная лавка"], services=["Подарки"]))
    assert topics.stop(_facts(activity=["Доставка роллов"], services=["Роллы"])) is None
    assert topics.stop(prof()) is None and topics.warnings({}) == []
    assert "лицензию" in topics.warnings(_facts(services=["Стоматология"]))[0]
    assert topics.warnings(_facts(services=["Роллы", "Бадминтон"])) == []


def test_forbidden_phrases_are_not_saved():
    old = {"groups": [{"name": "g", "phrases": [{"phrase": "ужин", "count": 9}]}], "minus_words": []}
    with pytest.raises(UserError, match="пиво"):
        keywords.from_form({"g0": ["ужин\nпиво с доставкой"]}, old)


def test_keywords_from_inline_fields():
    """Правка прямо в таблице: каждый запрос и минус-слово отдельным полем, пустые поля — удалённые."""
    old = {"groups": [{"name": "g", "phrases": [{"phrase": "ужин", "count": 9}, {"phrase": "обед", "count": 5}]},
                      {"name": "h", "phrases": [{"phrase": "завтрак", "count": 3}]}], "minus_words": ["рецепт"]}
    new = keywords.from_form({"g0": ["Ужин", "", "ужин на дом"], "g1": [""], "minus": ["рецепт", "бесплатно", "ужин"]}, old)
    assert new["groups"] == [{"name": "g", "phrases": [{"phrase": "ужин", "count": 9}, {"phrase": "ужин на дом", "count": None}]}]
    assert new["minus_words"] == ["бесплатно", "рецепт"]


def test_stopped_topic_gets_no_keywords(monkeypatch):
    async def ask(*a, **kw):
        raise AssertionError("модель не нужна")
    monkeypatch.setattr(llm, "ask", ask)
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="t1", login="t")
            s.add(u)
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="profile_ready", profile=prof())
            ready = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile=prof(), keywords={
                "groups": [{"name": "g", "phrases": [{"phrase": "пиво", "count": 9}]}], "minus_words": [], "region_ids": [],
                "collected": 1, "city": ""})
            s.add_all([b, ready])
            s.commit()
        _login(c, u.id)
        assert "не разрешает рекламу" in c.post(f"/business/{b.public_id}/profile", data={"services": "Кальяны"}).text
        page = c.post(f"/business/{ready.public_id}/plan", data={"budget": "10000", "days": "7"})
        assert page.status_code == 400 and "пиво" in page.text


def test_sitelinks_from_model(monkeypatch):
    pages = [{"url": f"https://a.ru/p{n}", "label": f"Раздел {n}"} for n in range(5)] + [
        {"url": "https://a.ru/vino", "label": "Напитки"}]

    def answer(sitelinks):
        async def ask(name, user, schema, model=None):
            assert "a.ru/vino" not in user
            return llm.Result({"groups": [{"index": 0, "ads": [], "page": -1}],
                               "callouts": ["Е"], "sitelinks": sitelinks}, 0, 0, 0)
        return ask

    async def opens(url):
        return not url.endswith("p4")
    monkeypatch.setattr(site, "opens", opens)
    kw = {"groups": [{"name": "Роллы", "phrases": [{"phrase": "роллы", "count": 9}]}]}
    link = lambda page, title, text="": {"page": page, "title": title, "text": text}
    good = [link(0, "Меню", "Скидка 99%"), link(1, "Цены", "Все цены"), link(2, "Доставка"), link(3, "Контакты")]
    bad = [link(4, "Не откроется"), link(5, "Вино"), link(9, "Нет страницы"), link(0, "Меню ещё"), link(1, "ц" * 31)]
    monkeypatch.setattr(llm, "ask", answer(bad + good))
    made = asyncio.run(ads.write(prof(pages=pages), kw))["sitelinks"]
    assert len({x["url"] for x in made}) == 4 and "Скидка 99%" not in str(made)
    monkeypatch.setattr(llm, "ask", answer(good[:3]))
    assert asyncio.run(ads.write(prof(pages=pages), kw))["sitelinks"] == []


def test_sitelink_title_sum_counts_each_four():
    rows = [{"title": f"{n}" * 16, "text": "", "url": f"https://a.ru/{n}"} for n in range(4)]
    x = lambda title: {"title": title, "text": "", "url": "https://a.ru/x"}
    assert ads.link_problem(x("а" * 19), rows[:3], "", [])
    assert ads.link_problem(x("а" * 18), rows[:3], "", []) is None
    assert ads.link_problem(x("а" * 20), rows, "", []) is None  # пятая ссылка — новый ряд


def test_sitelinks_from_owner():
    old = {"groups": []}
    row = "Меню{0} | Описание {0} | https://a.ru/{0}"
    new, errors = ads.from_form({"sitelinks": ["\n".join(row.format(n) for n in range(4))]}, old, "https://a.ru/")
    assert errors == [] and len(new["sitelinks"]) == 4
    assert ads.from_form({}, old, "https://a.ru/") == ({"groups": [], "callouts": [], "sitelinks": []}, [])
    for text in (row.format(1), "Меню", "\n".join(row.format(n) for n in range(3)) + "\nЕщё | x | https://evil.ru/"):
        assert ads.from_form({"sitelinks": [text]}, old, "https://a.ru/")[1]


def test_ads_edited_in_cards():
    """Правка в карточках: ссылка — три поля в строке, уточнение — отдельное поле, пустые строки и поля пропускаются."""
    form = {"st": ["Меню0", "Меню1", "", "Меню2", "Меню3"], "sx": ["О меню", "", "", "", ""],
            "su": ["https://a.ru/0", "https://a.ru/1", "", "https://a.ru/2", "https://a.ru/#цены"],
            "callouts": ["Доставка 24/7", "", "Оплата картой"]}
    new, errors = ads.from_form(form, {"groups": []}, "https://a.ru/")
    assert errors == [] and [x["title"] for x in new["sitelinks"]] == ["Меню0", "Меню1", "Меню2", "Меню3"]
    assert new["sitelinks"][0]["text"] == "О меню" and new["sitelinks"][3]["url"] == "https://a.ru/#цены"
    assert new["callouts"] == ["Доставка 24/7", "Оплата картой"]


def test_sections_of_one_page_site(monkeypatch):
    html = ("<a href='#'>Лого</a><a href='#price'>Цены</a><a href='/#case'>Кейс</a><a href='#price'>Смотреть цены</a>"
            "<a href='#/route'>Маршрут</a><a href='#none'>Нет раздела</a><a href='/menu#price'>Другая</a>"
            "<a href='#%D1%86'>Ц</a><section id='price'></section><a name='case'></a><p id='ц'></p>")
    assert site.sections("https://a.ru/", site.parse_html(html)[1], site.section_ids(html)) == [
        {"url": "https://a.ru/#price", "label": "Цены"}, {"url": "https://a.ru/#case", "label": "Кейс"},
        {"url": "https://a.ru/#%D1%86", "label": "Ц"}]

    async def get(url):
        return "https://a.ru/", html
    monkeypatch.setattr(site, "_get", get)
    assert asyncio.run(site.opens("https://a.ru/#price")) and asyncio.run(site.opens("https://a.ru/#%D1%86"))
    assert not asyncio.run(site.opens("https://a.ru/#gone"))
    assert not topics.page_ok({"url": "https://a.ru/#vino", "label": "Напитки"})


def test_one_page_site_gets_sitelinks(monkeypatch):
    pages = [{"url": f"https://a.ru/#s{n}", "label": f"Раздел {n}"} for n in range(4)]

    async def ask(name, user, schema, model=None):
        return llm.Result({"groups": [{"index": 0, "page": 1, "ads": []}], "callouts": [], "sitelinks": [
            {"page": n, "title": f"Раздел {n}", "text": ""} for n in range(4)]}, 0, 0, 0)

    async def opens(url):
        return True
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(site, "opens", opens)
    # числа в подписях должны быть в фактах
    p = {**_facts(services=["Раздел 0 1 2 3"]), "pages": pages}
    made = asyncio.run(ads.write(p, {"groups": [{"name": "g", "phrases": []}]}))
    assert [x["url"] for x in made["sitelinks"]] == [x["url"] for x in pages]
    assert made["groups"][0]["url"] is None  # посадочной раздел не становится
    form = {"sitelinks": ["\n".join(f"{x['title']} | | {x['url']}" for x in made["sitelinks"])]}
    new, errors = ads.from_form(form, {"groups": []}, "https://a.ru/")
    assert errors == [] and new["sitelinks"] == made["sitelinks"]


def test_groups_do_not_repeat_each_other(monkeypatch):
    rows = [("Роллы с доставкой", "Привезём домой"), ("Сеты на ужин", "Выберите в меню")]
    asked = []

    async def ask(name, user, schema, model=None):
        asked.append((name, user))
        if name == "review":
            return llm.Result({"ads": []}, 0, 0, 0)
        make = lambda items: [{"angle": "query", "title": t, "text": x} for t, x in items]
        return llm.Result({"groups": [{"index": 0, "page": -1, "ads": make(rows)}, {"index": 1, "page": -1, "ads": make(rows)}],
                           "callouts": []}, 0, 0, 0)
    monkeypatch.setattr(llm, "ask", ask)
    kw = {"groups": [{"name": n, "phrases": [{"phrase": n, "count": 9}]} for n in ("роллы", "сеты")]}
    first, second = asyncio.run(ads.write(prof(), kw))["groups"]
    assert len(first["ads"]) == 2 and len(second["ads"]) == 1  # одно объявление остаётся, чтобы группа не была пустой
    assert "уже есть в другой группе" in [u for n, u in asked if n == "ads"][1]


def test_forecast_view_counts_from_real_sum():
    # цифры плана 6: 10 000 ₽ на 14 дней, в Директ уходит 7377 ₽
    saved = {"monthly": {"shows": 12543, "clicks": 337, "cost": 421436.34}, "clicks": 8, "cpc": 1251, "level": "few"}
    f = forecast.view(saved, 7377, 14)
    assert (f["clicks"], f["shows"], f["cpc"], f["ctr"], f["phrases"]) == (6, 220, 1251, 2.7, [])
    assert forecast.view(None, 1, 1) is None and forecast.view({"error": "x"}, 1, 1) == {"error": "x"}
    saved["monthly"]["phrases"] = [{"phrase": p, "shows": 1, "clicks": 1, "cpc": c} for p, c in (("a", None), ("b", 5), ("c", 9))]
    assert [p["phrase"] for p in forecast.view(saved, 7377, 14)["phrases"]] == ["c", "b", "a"]


def _groups_kw(*groups):
    return {"groups": [{"name": n, "phrases": [{"phrase": p, "count": 9} for p in ps]} for n, *ps in groups]}


def test_weak_groups_are_merged():
    kw = _groups_kw(("Пицца", "пицца на дом", "пицца с доставкой"), ("Роллы", "роллы цена"), ("Сеты", "роллы сеты"))
    monthly = {"phrases": [{"phrase": "пицца на дом", "clicks": 90}, {"phrase": "роллы цена", "clicks": 40},
                           {"phrase": "сеты роллы", "clicks": 3}]}
    assert keywords.layout(kw, monthly, 15) is None  # хватает на три группы
    parts = keywords.layout(kw, monthly, 6)
    assert parts == [[0], [1, 2]]  # слабая группа уходит к похожей
    made = keywords.arrange(kw, parts)["groups"]
    assert [g["name"] for g in made] == ["Пицца", "Роллы + Сеты"]
    assert [p["phrase"] for p in made[1]["phrases"]] == ["роллы цена", "роллы сеты"]
    assert keywords.arrange({"groups": kw["groups"][:2]}, parts)["groups"] == kw["groups"][:2]  # группу с тех пор удалили
    big = _groups_kw(*((n, *(f"{n}{k}" for k in range(150))) for n in "абв"))
    assert keywords.layout(big, {}, 1) is None  # в группу Директа столько не войдёт
    seven = _groups_kw(*((n, f"{n} цена") for n in ("пицца", "роллы", "сеты", "вок", "супы", "десерты", "напитки")))
    lots = {"phrases": [{"phrase": f"{g['name']} цена", "clicks": 100} for g in seven["groups"]]}
    for clicks in (10_000, None):  # переходов хватает на всех или прогноза нет — всё равно не больше пяти групп
        parts = keywords.layout(seven, lots, clicks)
        assert len(parts) == keywords.MAX_GROUPS and sorted(n for ids in parts for n in ids) == list(range(7))
    assert keywords.layout(_groups_kw(("а", "а"), ("б", "б")), {}, None) is None


def test_region_is_required(monkeypatch):
    async def collect(prof, previous=None, model=None, token=None):
        return {**_groups_kw(("g", "роллы")), "minus_words": [], "region_ids": ["225"], "collected": 1, "city": prof["city"]}

    async def tree(method, body):
        return {"regions": [{"id": "225", "label": "Россия"}]}
    monkeypatch.setattr(wordstat, "_call", tree)
    for empty in ("", " , "):
        with pytest.raises(UserError, match="по всей России"):
            asyncio.run(regions.resolve(empty, None))
    assert asyncio.run(regions.resolve("Вся Россия", None))[0] == ["225"]
    monkeypatch.setattr(keywords, "collect", collect)
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="r1", login="r")
            s.add(u)
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="profile_ready", profile=prof())
            old = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile=prof(), keywords={
                **_groups_kw(("g", "роллы")), "minus_words": [], "region_ids": [], "collected": 1, "city": ""})
            s.add_all([b, old])
            s.commit()
        _login(c, u.id)
        send = lambda **kw: c.post(f"/business/{b.public_id}/profile", data={"services": "Роллы", **kw}).text  # noqa: E731
        assert "Укажите города показа" in send(city=" , ")
        assert "что-то одно" in send(city="Москва", everywhere="yes")
        page = send(everywhere="yes")
        assert "Регион:\n    Вся Россия" in page
        page = c.get(f"/business/{b.public_id}").text
        assert "checked" in page and 'name="city" value=""' in page
        assert "план составить нельзя" in c.get(f"/business/{old.public_id}/keywords").text
        r = c.post(f"/business/{old.public_id}/plan", data={"budget": "10000", "days": "7"})
        assert r.status_code == 400 and "не указан город" in r.text


def test_refused_sitelinks_are_explained(monkeypatch):
    async def opens(url):
        return not url.endswith("1")
    monkeypatch.setattr(site, "opens", opens)
    pages = [{"url": f"https://a.ru/{n}", "label": "x"} for n in range(2)]
    raw = [{"page": n, "title": t, "text": ""} for n, t in ((0, "Меню"), (1, "Цены"), (7, "Нет"), (0, "Ещё"))]
    good, refused = asyncio.run(ads._links(raw, pages, "", [], set()))
    assert good == [] and [x.split(":")[0] for x in refused] == ["Цены", "Нет", "Ещё"]
    assert "не открылись" in refused[0]


def test_demand_warning_suggests_days(monkeypatch):
    # цифры плана 7: на 7 дней в Директ уходит 29 508 ₽
    monthly = {"shows": 1803, "clicks": 90, "cost": 95201.06}
    f = forecast.estimate(monthly, 29508, 7)
    assert (f["level"], f["full_days"], f["spend"]) == ("demand", 10, 22214)
    assert forecast.estimate(monthly, 29508, 10)["level"] == "ok"
    assert forecast.estimate(monthly, 900000, 90)["full_days"] > forecast.MAX_DAYS
    phrases = [{"phrase": "дорогой", "shows": 9, "clicks": 2, "cpc": 1612}, {"phrase": "обычный", "shows": 9, "clicks": 8, "cpc": 1500}]
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="f1", login="f")
            s.add(u)
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile=prof(), keywords={})
            s.add(b)
            s.flush()
            plans = [Plan(business_id=b.id, state="ready", budget=n, days=d, forecast={"monthly": {**monthly, "phrases": phrases}})
                     for n, d in ((-int(-29508.5 // direct.RESERVE), 7), (40000, 14), (1000000, 90))]
            s.add_all(plans)
            s.commit()
        _login(c, u.id)
        short, ok, rich = (c.get(f"/plan/{p.public_id}").text for p in plans)
    assert "10 дн.</b>" in short and "переходов, скорее всего, станет меньше" in short
    assert short.count("ненадёжно</span>") == 1
    assert "измените запросы" in ok and "не потратит" not in ok
    assert "Даже за 90 дн." in rich


def test_profile_edit_keeps_keywords(monkeypatch):
    async def collect(prof, previous=None, model=None, token=None):
        if fail:
            raise UserError("Вордстат не ответил.")
        return {**_groups_kw(("g", "новые")), "minus_words": [], "region_ids": ["2"], "collected": 1, "city": prof["city"],
                "profile_text": profile.as_text(prof)}
    monkeypatch.setattr(keywords, "collect", collect)
    fail = True
    start = prof(city="Москва", services=[{"value": "Роллы", "basis": "owner", "quote": ""}])
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="k1", login="k")
            s.add(u)
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile=start, keywords={
                **_groups_kw(("g", "мои правки")), "minus_words": [], "region_ids": ["213"], "collected": 1, "city": "Москва",
                "profile_text": profile.as_text(start)})
            s.add(b)
            s.commit()
        _login(c, u.id)

        def state():
            with get_session() as s:
                x = s.get(Business, b.id)
                return x.state, x.keywords["groups"][0]["phrases"][0]["phrase"]
        base = f"/business/{b.public_id}"
        send = lambda **kw: c.post(base + "/profile", data={"services": "Роллы", "city": "Москва", **kw})  # noqa: E731
        plan = lambda: c.post(base + "/plan", data={"budget": "10000", "days": "14"}, follow_redirects=False)  # noqa: E731
        r = send(next="save")
        assert r.url.path == base and "Описание сохранено" in r.text and state() == ("keywords_ready", "мои правки")
        assert "Описание изменилось" not in c.get(base + "/keywords").text
        send(next="save", offers="Скидка 10%")
        assert "Описание изменилось" in c.get(base + "/keywords").text and "Составить план" in c.get(base + "/campaigns").text
        # другой город: реклама ушла бы в прежний
        send(next="save", city="Казань")
        assert "подобраны для «Москва»" in c.get(base + "/keywords").text and "Составить план" not in c.get(base + "/campaigns").text
        assert plan().status_code == 400
        # неверное описание закрывает кампании, но запросы не стирает
        assert "хотя бы одну услугу" in send(next="save", services="").text
        assert state() == ("profile_ready", "мои правки") and plan().status_code == 303
        # сбой подбора не стирает прежние запросы
        r = send(next="collect", city="Казань")
        assert r.url.path == base + "/keywords" and "Вордстат не ответил" in r.text
        assert state() == ("keywords_ready", "мои правки") and plan().status_code == 400
        fail = False
        assert "новые" in c.post(base + "/collect").text and "Составить план" in c.get(base + "/campaigns").text


def test_interrupted_collect_and_failed_scan(monkeypatch):
    async def read(url):
        return SITE, []

    async def build(*a, **kw):
        return llm.Result(prof(city="Москва", services=[{"value": "Роллы", "basis": "owner", "quote": ""}]), 0, 0, 0)
    monkeypatch.setattr(site, "read_site", read)
    monkeypatch.setattr(profile, "build", build)
    with get_session() as s:
        u = User(yandex_id="i1", login="i")
        s.add(u)
        s.flush()
        rows = [Business(user_id=u.id, url="https://example.com/", state="keywords_running", profile=prof(), keywords=k)
                for k in (None, _groups_kw(("g", "роллы")))]
        empty = Business(user_id=u.id, url="https://example.com/", state="profile_ready", error="Сайт не открылся")
        s.add_all([*rows, empty])
        s.commit()
    with TestClient(app) as c:  # запуск вызывает recover
        with get_session() as s:
            assert [s.get(Business, b.id).state for b in rows] == ["profile_confirmed", "keywords_ready"]
        _login(c, u.id)
        assert "Прочитать сайт ещё раз" in c.get(f"/business/{empty.public_id}").text
        assert "Роллы" in c.post(f"/business/{empty.public_id}/scan").text
        c.post(f"/business/{rows[1].public_id}/scan")  # готовое описание не перезаписываем
        with get_session() as s:
            assert s.get(Business, rows[1].id).profile == prof()
        # меню помнит сайт, с которым работали
        c.get(f"/business/{rows[0].public_id}")
        assert c.get("/dashboard").url.path == f"/business/{rows[0].public_id}/keywords"


def test_failed_plan_can_be_retried(monkeypatch):
    runs = []

    async def write(prof_, kw):
        runs.append(1)
        if fail:
            raise UserError("Языковая модель не отвечает.")
        return {"groups": [{"name": g["name"], "url": None, "ads": [{"angle": "query", "title": "Роллы", "text": "Закажите"}]}
                           for g in kw["groups"]], "callouts": [], "sitelinks": []}
    monkeypatch.setattr(ads, "write", write)
    fail = True
    with TestClient(app) as c:
        with get_session() as s:
            u, other = User(yandex_id="y1", login="y"), User(yandex_id="y2", login="z")
            s.add_all([u, other])
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile=prof(city="Москва"), keywords={
                **_groups_kw(("g", "роллы")), "minus_words": [], "region_ids": ["213"], "collected": 1, "city": "Москва"})
            s.add(b)
            s.commit()
        _login(c, u.id)
        page = c.post(f"/business/{b.public_id}/plan", data={"budget": "10000", "days": "14"})
        url = page.url.path
        assert "не отвечает" in page.text and "Попробовать ещё раз" in page.text
        assert "не отвечает" in c.post(url + "/retry").text and len(runs) == 2
        c.cookies.clear()
        _login(c, other.id)
        c.post(url + "/retry")
        c.cookies.clear()
        _login(c, u.id)
        with get_session() as s:
            s.get(Business, b.id).state = "profile_ready"
            s.commit()
        assert c.post(url + "/retry").status_code == 400 and len(runs) == 2
        with get_session() as s:
            s.get(Business, b.id).state = "keywords_ready"
            s.commit()
        fail = False
        page = c.post(url + "/retry").text
        assert "Закажите" in page and "не отвечает" not in page and "Попробовать ещё раз" not in page
        c.post(url + "/retry")  # готовое не переписываем
        assert len(runs) == 3


def test_site_proxy_fallback(monkeypatch):
    import dataclasses
    calls = []

    async def fetch(url, proxy, image=False):
        calls.append((urlsplit(url).hostname, proxy))
        host = urlsplit(url).hostname
        if host == "missing.ru":
            raise UserError("Сайт ответил кодом 404")
        if proxy is None and host != "open.ru":
            raise site.Refused("код 403") if host == "blocked.ru" else httpx.ConnectTimeout("timeout")
        if proxy and host == "dead.ru":
            raise httpx.ProxyError("нет")
        return url, "<html>ok</html>"
    from urllib.parse import urlsplit

    import httpx
    monkeypatch.setattr(site, "_fetch", fetch)
    monkeypatch.setattr(site, "_via_proxy", set())
    monkeypatch.setattr(site, "settings", dataclasses.replace(site.settings, site_proxy=None))
    with pytest.raises(site.Refused):  # без прокси — прежняя ошибка
        asyncio.run(site._get("https://blocked.ru/"))
    monkeypatch.setattr(site, "settings", dataclasses.replace(site.settings, site_proxy="socks5://u:p@proxy:1080"))
    calls.clear()
    assert asyncio.run(site._get("https://open.ru/"))[1] == "<html>ok</html>" and calls == [("open.ru", None)]
    assert asyncio.run(site._get("https://blocked.ru/"))[1] == "<html>ok</html>"
    asyncio.run(site._get("https://blocked.ru/menu"))  # дальше сразу через прокси
    assert calls[1:] == [("blocked.ru", None), ("blocked.ru", "socks5://u:p@proxy:1080"), ("blocked.ru", "socks5://u:p@proxy:1080")]
    assert asyncio.run(site._get("https://slow.ru/"))[1] == "<html>ok</html>"
    calls.clear()
    with pytest.raises(UserError, match="404"):  # «нет страницы» — не блокировка, прокси не пробуем
        asyncio.run(site._get("https://missing.ru/"))
    assert calls == [("missing.ru", None)]
    with pytest.raises(httpx.ConnectTimeout):  # прокси не помог — показываем исходную ошибку
        asyncio.run(site._get("https://dead.ru/"))


def test_dns_fallback_over_https(monkeypatch):
    async def doh(host):
        return {"shop.invalid": ["178.248.235.113"], "inner.invalid": ["10.0.0.5"]}.get(host, [])
    monkeypatch.setattr(site, "_doh", doh)
    assert asyncio.run(site._public_ip("shop.invalid")) == "178.248.235.113"  # обычный DNS не ответил
    for host, why in (("inner.invalid", "недоступен из интернета"), ("none.invalid", "не найден")):
        with pytest.raises(UserError, match=why):
            asyncio.run(site._public_ip(host))


def test_doh_answer_parsing(monkeypatch):
    import httpx

    class Resp:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data
    answers = iter([httpx.ConnectError("down"), {"Answer": [{"type": 5, "data": "x.ru."}, {"type": 1, "data": "1.2.3.4"}]}])

    async def get(self, url, **kw):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return Resp(a)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert asyncio.run(site._doh("x.ru")) == ["1.2.3.4"]  # первый сервис не ответил, взяли второй
