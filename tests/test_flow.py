import asyncio
import base64
import json

import itsdangerous
import pytest
from fastapi.testclient import TestClient

from app import keywords, llm, profile, site, wordstat
from app.config import settings
from app.db import Business, User, get_session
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
        return SITE

    async def ask(name, user, schema, model=None):
        data = {"profile": prof(city="Москва", services=[{"value": "Маникюр — 2000 ₽", "basis": "site",
                                                         "quote": "Маникюр с покрытием 2 000 ₽"}],
                                audience=[{"value": "Женщины", "basis": "assumption", "quote": ""}]),
                "seeds": {"seeds": ["маникюр"]},
                "keywords": {"groups": [{"name": "Маникюр", "ids": [0]}], "minus_words": ["курсы"]}}[name]
        return llm.Result(data, 0, 0, 0)

    async def call(method, body):
        if method == "getRegionsTree":
            return {"regions": [{"id": "213", "label": "Москва"}]}
        assert body["regions"] == ["213"]
        return {"results": [{"phrase": "маникюр цена", "count": "120"}, {"phrase": "редкая", "count": "2"}, {"phrase": "курсы", "count": "50"}]}

    monkeypatch.setattr(site, "read_site", read)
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
        with get_session() as s:
            b = s.query(Business).one()
        page = c.post(f"/business/{b.id}/profile", data={"city": "Москва", "services": "Маникюр — 2000 ₽"})
        assert "маникюр цена" in page.text and "редкая" not in page.text and "курсы" in page.text
        c.cookies.clear()
        _login(c, other.id)
        assert "маникюр цена" not in c.get(f"/business/{b.id}").text
