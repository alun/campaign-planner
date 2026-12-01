from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import adjust, direct
from app.db import Business, Demo, Plan, User, get_session
from app.main import app
from tests.test_direct import ADS, KW
from tests.test_flow import _login


def stats(clicks=100, conversions=20, cpc=10, queries=(), ads=None):
    groups = [{"name": "Г", "phrases": ["маникюр цена"], "ads": [{"title": "А", "text": "а"}, {"title": "Б", "text": "б"}]}]
    ads = ads or [(1000, clicks // 2, conversions), (1000, clicks - clicks // 2, 0)]
    return {"groups": groups, "keep": sorted(adjust.protected(groups, "Делаем педикюр")), "queries": list(queries),
            "days": [{"date": "2026-11-01", "clicks": clicks, "cost": clicks * cpc, "conversions": conversions}],
            "ads": [{"group": 0, "ad": k, "shows": s, "clicks": c, "cost": 0, "conversions": v} for k, (s, c, v) in enumerate(ads)]}


STATE = {"minus": ["курсы"], "ceiling": 15, "off": []}
Q = {"query": "маникюр вакансии", "clicks": 5, "cost": 50, "conversions": 0}


def keys(*args):
    return [r.get("key") for r in adjust.recommend(*args)]


def test_few_clicks_change_nothing():
    assert adjust.recommend(STATE, stats(clicks=29, queries=[Q]), []) == []
    assert adjust.recommend(STATE, stats(clicks=30, queries=[Q]), [])


@pytest.mark.parametrize("change, proposed", [
    ({}, True), ({"clicks": 4}, False), ({"cost": 49}, False), ({"conversions": 1}, False),
    ({"query": "маникюр цена"}, False), ({"query": "маникюр курсы"}, False), ({"query": "маникюра цены"}, False), ({"query": "маникюр педикюра"}, False)])
def test_minus_rule(change, proposed):
    assert ("minus" in keys(STATE, stats(queries=[{**Q, **change}]), [])) is proposed


def test_ceiling_step_and_hypothesis():
    rec = next(r for r in adjust.recommend(STATE, stats(), []) if r["id"] == "ceiling")
    assert (rec["before"], rec["after"]) == (15, 12)  # не больше 20% за раз
    assert keys(STATE, stats(conversions=9), []) == [None]  # мало обращений — только гипотеза
    assert "ceiling" not in keys({**STATE, "ceiling": 14}, stats(), [])
    done = {"key": "ceiling", "undone": None}
    assert "ceiling" not in keys({**STATE, "ceiling": 100}, stats(), [done])
    assert "ceiling" in keys({**STATE, "ceiling": 100}, stats(), [{**done, "undone": "x"}])


@pytest.mark.parametrize("ads, off, proposed", [
    ([(1000, 80, 5), (1000, 40, 5)], [], True), ([(1000, 80, 5), (1000, 41, 5)], [], False),
    ([(1000, 80, 5), (1000, 40, 6)], [], False), ([(1000, 80, 5), (299, 2, 0)], [], False),
    ([(1000, 80, 5), (1000, 40, 5)], [[0, 1]], False)])
def test_weak_ad_rule(ads, off, proposed):
    assert ("off" in keys({**STATE, "off": off}, stats(ads=ads), [])) is proposed


def test_group_without_conversions_is_a_hypothesis():
    recs = adjust.recommend(STATE, stats(conversions=0), [])
    assert any(r["id"] == "group:0" for r in recs) and not any("key" in r for r in recs)


def plan(**kw):
    return Plan(**{"budget": 10000, "days": 14, "ads": ADS, "forecast": {"cpc": 1000}, "state": "ready", **kw})


def test_demo_stats_are_repeatable_and_within_limit():
    a, b = (adjust.demo_stats(plan(), KW, "busy", 7, date(2026, 12, 1)) for _ in range(2))
    t = adjust.totals(a)
    assert a == b and t["cost"] <= direct.limit(10000) and t["clicks"] == sum(x["clicks"] for x in a["ads"])
    assert t["clicks"] == sum(q["clicks"] for q in a["queries"]) >= adjust.MIN_CLICKS
    assert a["days"][-1]["date"] == "2026-11-30"
    few = adjust.demo_stats(plan(), KW, "plan", 7, date(2026, 12, 1))
    assert adjust.totals(few)["clicks"] < adjust.MIN_CLICKS
    assert adjust.recommend(adjust.demo_state(plan(), KW, "plan"), few, []) == []
    assert adjust.totals(adjust.demo_stats(plan(forecast=None), KW, "plan", 1, date(2026, 12, 1)))["clicks"]


@pytest.mark.parametrize("seed", range(20))
def test_busy_demo_always_has_something_to_apply(seed):
    s = adjust.demo_stats(plan(), KW, "busy", seed, date(2026, 12, 1))
    assert "minus" in keys(adjust.demo_state(plan(), KW, "busy"), s, [])


def test_demo_screen(monkeypatch):
    async def call(*a, **kw):
        raise AssertionError("демо не обращается к Директу")
    monkeypatch.setattr(direct, "call", call)
    monkeypatch.setattr(adjust.secrets, "randbelow", lambda n: 7)
    with TestClient(app) as c:
        with get_session() as s:
            u, other = User(yandex_id="a1", login="a1"), User(yandex_id="a2", login="a2")
            s.add_all([u, other])
            s.flush()
            b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", keywords=KW, profile={})
            s.add(b)
            s.flush()
            p = plan(business_id=b.id)
            s.add(p)
            s.commit()
        url = f"/plan/{p.public_id}/demo"

        def demo():
            with get_session() as s:
                return s.query(Demo).filter_by(plan_id=p.id).one()
        _login(c, other.id)
        c.post(url, data={"scenario": "busy"})
        with get_session() as s:
            assert not s.query(Demo).filter_by(plan_id=p.id).count()
        c.cookies.clear()
        _login(c, u.id)
        assert f'href="{url}"' in c.get(f"/plan/{p.public_id}").text
        assert c.post(url, data={"scenario": "x"}).status_code == 400
        page = c.post(url, data={"scenario": "busy"}).text
        assert "Применить к демо" in page and "Цифры придуманы" in page
        d = demo()
        rec = next(r for r in adjust.recommend(d.state, d.stats, d.log) if r.get("key") == "minus")
        form = {"id": rec["id"], "version": str(d.version)}
        c.cookies.clear()
        _login(c, other.id)
        c.post(url + "/apply", data=form)
        assert demo().log == []
        c.cookies.clear()
        _login(c, u.id)
        assert "Журнал правок" in c.post(url + "/apply", data=form).text
        assert demo().state["minus"] == rec["after"]
        assert c.post(url + "/apply", data=form).status_code == 400  # второе нажатие
        assert c.post(url + "/apply", data={"id": "нет", "version": str(demo().version)}).status_code == 400
        assert len(demo().log) == 1
        assert "отменено" in c.post(url + "/undo", data={"version": str(demo().version)}).text
        assert demo().state == d.state
        with get_session() as s:
            assert s.get(Plan, p.id).ads == ADS and s.get(Business, b.id).keywords == KW  # план не изменился
        assert "Мало данных" in c.post(url, data={"scenario": "plan"}).text and demo().log == []
