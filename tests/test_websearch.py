import asyncio
import base64
from types import SimpleNamespace

import httpx

from app import profile, websearch
from app.db import init_db

XML = """<?xml version="1.0" encoding="utf-8"?><yandexsearch><response><results><grouping>
<group><doc><url>https://2gis.ru/smolensk/firm/1</url><title>Салон <hlword>Лаванда</hlword>, Смоленск</title>
<passages><passage>Салон <hlword>Лаванда</hlword> делает маникюр и педикюр.</passage>
<passage>Телефон +7 900 000-00-00</passage></passages></doc></group>
<group><doc><url>https://www.lavanda.ru/price</url><title>Свой сайт</title><passages><passage>Цены</passage></passages></doc></group>
<group><doc><url>https://spb.lavanda.ru/</url><title>Поддомен</title><passages><passage>Тоже свой</passage></passages></doc></group>
<group><doc><url>https://yell.ru/x</url><title>Пусто</title></doc></group>
</grouping></results></response></yandexsearch>"""
SITE = "### https://lavanda.ru/\nСалон Лаванда в Смоленске\nМаникюр 1 500 ₽"


def _fake_post(calls, fail=False):
    async def post(self, url, json=None, headers=None):
        calls.append(json["query"]["queryText"])
        if fail:
            raise httpx.ConnectTimeout("timeout")
        raw = base64.b64encode(XML.encode()).decode()
        return httpx.Response(200, json={"rawData": raw}, request=httpx.Request("POST", url))
    return post


def test_snippets_of_other_sites_only_and_cached(monkeypatch):
    init_db()
    calls = []
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post(calls))
    docs = asyncio.run(websearch.find("https://lavanda.ru/", SITE))
    assert calls == ["Салон Лаванда в Смоленске", "lavanda.ru"]
    assert [d["url"] for d in docs] == ["https://2gis.ru/smolensk/firm/1"]
    assert docs[0]["title"] == "Салон Лаванда, Смоленск" and "маникюр и педикюр. Телефон" in docs[0]["text"]
    asyncio.run(websearch.find("https://lavanda.ru/", SITE))
    assert len(calls) == 2  # второй раз из кеша


def test_search_failure_or_no_key_means_site_only(monkeypatch):
    init_db()
    calls = []
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post(calls, fail=True))
    assert asyncio.run(websearch.find("https://other.ru/", "Другой бизнес")) == [] and calls
    monkeypatch.setattr(websearch, "settings", SimpleNamespace(wordstat_api_key="", wordstat_folder_id="f"))
    assert asyncio.run(websearch.find("https://third.ru/", "Третий")) == []
    assert profile.data("сайт", []) == "сайт"


def test_web_facts_verified_against_snippets():
    web = [{"url": "https://2gis.ru/1", "title": "Салон Лаванда", "text": "Делает маникюр и педикюр. Работает с 2010 года"}]

    def item(value, quote, source="https://2gis.ru/1", basis="web"):
        return {"value": value, "basis": basis, "quote": quote, "source": source}
    p = {**profile.empty(), "services": [item("Педикюр", "маникюр и педикюр"), item("Массаж", "массаж"),
                                         item("Маникюр", "маникюр и педикюр", "https://evil.ru/"),
                                         item("Маникюр — 1500 ₽", "Маникюр 1 500 ₽")],
         "advantages": [item("Работает с 2010 года", "Работает с 2010 года")],
         "contacts": [item("Маникюр на дому", "Делает маникюр")]}
    profile.verify(p, SITE, web)
    assert [i["basis"] for i in p["services"]] == ["web", "assumption", "assumption", "site"]
    assert p["services"][3]["source"] == "" and p["services"][1]["quote"] == ""
    assert p["advantages"][0]["basis"] == "assumption"  # числа из чужих сайтов не подтверждаем
    assert p["contacts"][0]["basis"] == "assumption"  # контакты подтверждает только сайт
    assert profile.from_form({"services": ["Педикюр"]}, p)["services"][0]["basis"] == "web"
    assert "=== Открытые источники" in profile.data(SITE, web)
