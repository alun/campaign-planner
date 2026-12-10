import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import direct, guard, reports, stats, telegram, yandex
from app.db import Check, Draft, Event, Plan, Stat, get_session
from app.errors import UserError
from app.main import app
from tests.test_direct import _page, _saved
from tests.test_flow import _login

HEAD = "Date\tImpressions\tClicks\tCost\tConversions_1_AUTO\tConversions_2_AUTO\n"
DAYS = [{"date": "2026-12-02", "shows": 1000, "clicks": 40, "cost": 1220.0, "conversions": 12}]


def test_report_is_parsed():
    row = reports.parse(HEAD + "2026-12-02\t10\t3\t12.5\t2\t--\n")[0]
    assert (row["Date"], row["shows"], row["clicks"], row["cost"], row["conversions"]) == ("2026-12-02", 10, 3, 12.5, 2)
    assert reports.parse(HEAD) == [] and reports.parse("") == []


def _answers(monkeypatch, *codes):
    sent, left = [], list(codes)

    async def post(self, url, json=None, headers=None):
        sent.append(json["params"])
        code = left.pop(0)
        return httpx.Response(code, text=HEAD + "2026-12-02\t1\t1\t5\t1\t0\n" if code == 200 else "", headers={"retryIn": "1"})

    async def sleep(_):
        pass
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sent


def test_report_waits_in_queue(monkeypatch):
    sent = _answers(monkeypatch, 201, 202, 200)
    assert asyncio.run(reports.fetch("t", "X", 5, ["Date"], [1, 2]))[0]["cost"] == 5
    assert len({p["ReportName"] for p in sent}) == 1  # иначе каждый раз заказывали бы новый отчёт
    assert sent[0]["Goals"] == ["1", "2"] and sent[0]["IncludeVAT"] == "NO"
    sent = _answers(monkeypatch, 200)
    assert asyncio.run(reports.spent("t", 5)) == 5
    assert "Goals" not in sent[0] and "Conversions" not in sent[0]["FieldNames"]
    _answers(monkeypatch, 400)
    with pytest.raises(UserError):
        asyncio.run(reports.spent("t", 5))
    _answers(monkeypatch, *[202] * 200)
    with pytest.raises(UserError, match="не успел"):
        asyncio.run(reports.spent("t", 5))


def _reports(monkeypatch, fake, queries=(), asked=None):
    """Отчёты: сильное и слабое объявление первой группы, чужое объявление, запросы. asked — с НДС ли просили каждый."""
    asked = [] if asked is None else asked
    ids = [a["Id"] for a in fake.db["ads"]]

    async def fetch(token, kind, cid, fields, goals=(), with_vat=False):
        asked.append(with_vat)
        rows = {"CAMPAIGN_PERFORMANCE_REPORT": [{"Date": d["date"], **d} for d in DAYS],
                "AD_PERFORMANCE_REPORT": [
                    {"AdId": str(ids[0]), "shows": 500, "clicks": 35, "cost": 1000.0, "conversions": 12},
                    {"AdId": str(ids[1]), "shows": 500, "clicks": 5, "cost": 220.0, "conversions": 0},
                    {"AdId": "999999", "shows": 9, "clicks": 0, "cost": 0.0, "conversions": 0}],
                "SEARCH_QUERY_PERFORMANCE_REPORT": [
                    {"Query": "маникюр вакансии", "shows": 20, "clicks": 4, "cost": 200.0, "conversions": 0},
                    {"Query": "маникюр вакансии", "shows": 20, "clicks": 4, "cost": 100.0, "conversions": 0}]}[kind]
        return [dict(r) for r in rows]

    async def goals(token, counter):
        return [{"id": 1, "name": "Звонок"}, {"id": 2, "name": "Заявка"}]
    monkeypatch.setattr(reports, "fetch", fetch)
    monkeypatch.setattr(yandex, "metrika_goals", goals)


def _edit_spec(url, **values):
    with get_session() as s:
        d = s.query(Draft).join(Plan, Plan.id == Draft.plan_id).filter(Plan.public_id == url.split("/")[2]).one()
        d.spec = {**d.spec, **values}
        s.commit()
        return d.id


def test_real_stats_and_corrections(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "stats-1")
    asked = []
    _reports(monkeypatch, fake, asked=asked)
    draft_id = _edit_spec(url, counter=5, with_vat=True)  # план с НДС: отчёт просим с НДС, правила вычитают его сами
    camp = fake.db["campaigns"][0]
    camp["UnifiedCampaign"]["CounterIds"] = {"Items": [5]}
    page_url = url.replace("/campaign", "/stats")

    def stat():
        with get_session() as s:
            return s.query(Stat).filter_by(draft_id=draft_id).one()

    def spec():
        with get_session() as s:
            return s.get(Draft, draft_id).spec
    with TestClient(app) as c:
        _login(c, uid)
        assert "Запросить статистику" in c.get(page_url).text
        page = c.post(f"{page_url}/refresh").text
        assert asked and all(asked)
        assert "1220 ₽" in page and "Не из плана, № 999999" in page and "Выберите цели" in page and "Внести в Директ" not in page
        page = c.post(f"{page_url}/goals", data={"goal": ["1", "77"]}).text
        assert stat().goals == [1]  # чужая цель не принимается
        assert "за обращение" in page and "вакансии" in page and "Внести в Директ" in page
        assert next(q for q in stat().data["queries"])["clicks"] == 8
        with get_session() as s:
            s.query(Stat).filter_by(draft_id=draft_id).update({"state": "running"})
            s.commit()
        page = c.get(page_url).text
        assert 'class="loading">Ждём отчёт Директа' in page and "1220 ₽" in page  # старые цифры видны, пока ждём новые
        with get_session() as s:
            s.query(Stat).filter_by(draft_id=draft_id).update({"state": "ready"})
            s.commit()
        # минус-слово
        before = camp["NegativeKeywords"]
        post = lambda action, **kw: c.post(f"{page_url}/{action}", data={"version": stat().version, **kw})  # noqa: E731
        assert c.post(f"{page_url}/apply", data={"id": "minus:маникюр вакансии", "version": 1}).status_code == 400
        post("apply", id="minus:маникюр вакансии")
        assert camp["NegativeKeywords"]["Items"] == ["вакансии", "курсы"] == spec()["minus"]
        # объявление
        weak = fake.db["ads"][1]
        page = post("apply", id="off:0:1")
        assert page.status_code == 200 and weak["State"] == "SUSPENDED" and spec()["off"] == [[0, 1]]
        assert "Всё совпадает" in _page(c, url)
        post("undo")
        assert weak["State"] == "ON" and spec()["off"] == []
        post("undo")
        assert camp["NegativeKeywords"] == before and spec()["minus"] == ["курсы"]
        # предел цены: 1220 ₽ с НДС за 40 кликов — это 25 ₽ без НДС
        strategy = lambda: camp["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]  # noqa: E731
        _edit_spec(url, ceiling=50)
        strategy()["BidCeiling"] = 50_000_000
        limit = dict(strategy()["CustomPeriodBudget"])
        post("apply", id="ceiling")
        assert strategy()["BidCeiling"] == 40_000_000 and strategy()["CustomPeriodBudget"] == limit
        assert post("apply", id="ceiling").status_code == 400  # второй раз на тех же правках нельзя
        with get_session() as s:
            assert s.query(Event).filter_by(draft_id=draft_id, action="change").count() == 5


def test_correction_is_refused(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "stats-2")
    _reports(monkeypatch, fake)
    draft_id = _edit_spec(url, counter=5)
    camp, page_url = fake.db["campaigns"][0], url.replace("/campaign", "/stats")
    with TestClient(app) as c:
        _login(c, uid)
        c.post(f"{page_url}/goals", data={"goal": "1"})

        def apply():
            with get_session() as s:
                v = s.query(Stat).filter_by(draft_id=draft_id).one().version
            return c.post(f"{page_url}/apply", data={"id": "minus:маникюр вакансии", "version": v})
        assert "отличается" in apply().text and camp["NegativeKeywords"] == {"Items": ["курсы"]}  # нет счётчика в кабинете
        camp["UnifiedCampaign"]["CounterIds"] = {"Items": [5]}
        with get_session() as s:
            st = s.query(Stat).filter_by(draft_id=draft_id).one()
            assert st.state == "ready" and st.log == []
            st.fetched_at = datetime.now(timezone.utc) - timedelta(hours=25)
            s.commit()
        assert "устарели" in apply().text
        c.post(f"{page_url}/refresh")
        # ответ потерялся после записи: повтор должен дойти до конца
        original, lost = fake.update, []

        def update(service, params):
            result = original(service, params)
            if not lost:
                lost.append(1)
                raise UserError("Директ не ответил")
            return result
        fake.update = update
        assert apply().status_code == 400 and camp["NegativeKeywords"]["Items"] == ["вакансии", "курсы"]
        assert apply().status_code == 200
        with get_session() as s:
            assert s.get(Draft, draft_id).spec["minus"] == ["вакансии", "курсы"]


def test_stats_belong_to_owner(monkeypatch):
    fake, _, url = _saved(monkeypatch, "stats-3")
    _, other, _ = _saved(monkeypatch, "stats-4")
    monkeypatch.setattr(direct, "call", fake)
    fake.calls.clear()
    with TestClient(app) as c:
        _login(c, other)
        for action in ("refresh", "apply", "undo", "goals"):
            c.post(url.replace("/campaign", f"/stats/{action}"), follow_redirects=False)
        assert fake.calls == []


def test_manual_settings(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "stats-5")
    camp = fake.db["campaigns"][0]
    with TestClient(app) as c:
        _login(c, uid)
        c.post(f"{url}/minus", data={"minus": "курсы, Вакансии"})
        assert camp["NegativeKeywords"]["Items"] == ["вакансии", "курсы"]
        assert c.post(f"{url}/minus", data={"minus": "педикюра"}).status_code == 400  # отключило бы свой запрос
        c.post(f"{url}/minus", data={"minus": ""})
        assert camp["NegativeKeywords"] is None
        for bad in ("", "0", "-5", "много", "99999"):
            assert c.post(f"{url}/ceiling", data={"ceiling": bad}).status_code == 400
        c.post(f"{url}/ceiling", data={"ceiling": "90"})
        assert camp["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]["BidCeiling"] == 90_000_000
        assert c.post(f"{url}/guard").url.path.startswith("/plan/")
        assert "Всё совпадает" in _page(c, url)


def _telegram(monkeypatch):
    sent = []

    async def send(user_id, text):
        sent.append((user_id, text))
    monkeypatch.setattr(telegram, "send", send)
    return sent


@pytest.mark.parametrize("state, spent, limit, stopped", [
    ("ON", 100.0, None, False), ("ON", 9600.0, None, True), ("ON", 100.0, 1, True), ("SUSPENDED", 99999.0, None, False),
    ("OFF", 99999.0, None, False)])
def test_guard(monkeypatch, state, spent, limit, stopped):
    fake, uid, url = _saved(monkeypatch, f"guard-{state}-{spent}-{limit}")
    camp = fake.db["campaigns"][0]
    camp["Status"], camp["State"] = "ACCEPTED", state
    if limit:
        strategy = camp["UnifiedCampaign"]["BiddingStrategy"]["Search"]["WbMaximumClicks"]
        strategy["CustomPeriodBudget"] = {**strategy["CustomPeriodBudget"], "SpendLimit": limit}

    async def cost(token, cid):
        return spent
    monkeypatch.setattr(reports, "spent", cost)
    with get_session() as s:
        d = s.query(Draft).join(Plan, Plan.id == Draft.plan_id).filter(Plan.public_id == url.split("/")[2]).one()
        # в общей базе тестов лежат и чужие черновики, их кабинеты здесь не существуют
        for other in s.query(Draft).filter(Draft.id != d.id):
            other.state = "failed"
        s.add(Event(draft_id=d.id, action="launch", result="показы включены"))  # запущенная кампания: итог модерации не нужен
        s.commit()
    sent = _telegram(monkeypatch)
    assert asyncio.run(guard.tick()) == 0
    assert len(sent) == int(stopped) and all(u == uid and "на паузу" in m for u, m in sent)
    with TestClient(app) as c:
        _login(c, uid)
        assert "Автопауза проверила" in _page(c, url)
    assert (camp["State"] == "SUSPENDED" and state == "ON") is stopped
    with get_session() as s:
        assert s.query(Event).filter_by(draft_id=d.id, action="guard").count() == int(stopped)
        assert s.get(Plan, d.plan_id).budget == 10000


def test_guard_failure_is_recorded(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "guard-stuck")
    camp = fake.db["campaigns"][0]
    camp["Status"], camp["State"], fake.stuck = "ACCEPTED", "ON", True

    async def cost(token, cid):
        return 10000.0
    monkeypatch.setattr(reports, "spent", cost)
    with get_session() as s:
        d = s.query(Draft).join(Plan, Plan.id == Draft.plan_id).filter(Plan.public_id == url.split("/")[2]).one()
        for other in s.query(Draft).filter(Draft.id != d.id):
            other.state = "failed"
        s.add(Event(draft_id=d.id, action="launch", result="показы включены"))  # запущенная кампания: итог модерации не нужен
        s.commit()
    with TestClient(app) as c:
        _login(c, uid)
        assert "ещё не проверяла" in _page(c, url)
        sent = _telegram(monkeypatch)
        assert asyncio.run(guard.tick()) == 1
        assert len(sent) == 1 and "пауза не прошла" in sent[0][1]
        page = _page(c, url)
        assert "Последняя проверка автопаузы не удалась" in page and "ещё не проверяла" in page
    with get_session() as s:
        assert s.query(Event).filter_by(draft_id=d.id, action="guard_failed").count() == 1
        fake.stuck = False
    assert asyncio.run(guard.tick()) == 0 and camp["State"] == "SUSPENDED"
    with get_session() as s:
        row = s.get(Check, d.id)
        assert row.error is None and row.at
        row.at = datetime.now(timezone.utc) - timedelta(hours=3)
        s.commit()
    with TestClient(app) as c:
        _login(c, uid)
        assert "не проверяла кампанию с" in _page(c, url)
    fake.db["campaigns"].clear()  # удалили в кабинете
    assert asyncio.run(guard.tick()) == 0


def test_guard_tells_owner_once_when_it_cannot_check(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "guard-noauth")
    camp = fake.db["campaigns"][0]
    camp["Status"], camp["State"] = "ACCEPTED", "ON"
    with get_session() as s:
        d = s.query(Draft).join(Plan, Plan.id == Draft.plan_id).filter(Plan.public_id == url.split("/")[2]).one()
        for other in s.query(Draft).filter(Draft.id != d.id):
            other.state = "failed"
        s.add(Event(draft_id=d.id, action="launch", result="показы включены"))  # запущенная кампания: итог модерации не нужен
        s.commit()

    async def revoked(token, cid):
        raise UserError("Директ больше не принимает доступ.")
    monkeypatch.setattr(direct, "status", revoked)
    sent = _telegram(monkeypatch)
    assert asyncio.run(guard.tick()) == 1
    assert len(sent) == 1 and sent[0][0] == uid and "не может проверить" in sent[0][1] and f"№ {d.campaign_id}" in sent[0][1]
    assert asyncio.run(guard.tick()) == 1 and len(sent) == 1  # следующий час — без повтора


def test_interrupted_work_is_released():
    with get_session() as s:
        s.add(Stat(draft_id=987654, version=1, state="applying", goals=[], log=[]))
        s.commit()
    stats.recover()
    with get_session() as s:
        st = s.query(Stat).filter_by(draft_id=987654).one()
        assert st.state == "ready" and "сверьте" in st.error


def test_guard_tells_moderation_result_once(monkeypatch):
    fake, uid, url = _saved(monkeypatch, "guard-moderated")
    camp, ads = fake.db["campaigns"][0], fake.db["ads"]
    camp["Status"], camp["State"] = "MODERATION", "SUSPENDED"
    for a in ads:
        a["Status"] = "MODERATION"
    with get_session() as s:
        d = s.query(Draft).join(Plan, Plan.id == Draft.plan_id).filter(Plan.public_id == url.split("/")[2]).one()
        for other in s.query(Draft).filter(Draft.id != d.id):
            other.state = "failed"
        s.add(Event(draft_id=d.id, action="moderate", result="объявлений отправлено"))
        s.commit()
    sent = _telegram(monkeypatch)
    assert asyncio.run(guard.tick()) == 0 and sent == []  # модерация идёт — молчим
    camp["Status"] = "ACCEPTED"
    for a in ads:
        a["Status"] = "ACCEPTED"
    ads[0].update(Status="REJECTED", StatusClarification="Нет подтверждения на сайте")
    assert asyncio.run(guard.tick()) == 0
    assert len(sent) == 1 and sent[0][0] == uid
    text = sent[0][1]
    assert f"№ {d.campaign_id} прошла модерацию" in text and f"принято объявлений {len(ads) - 1} из {len(ads)}" in text
    assert "Отклонено 1" in text and "Нет подтверждения на сайте" in text and text.endswith(url)
    assert asyncio.run(guard.tick()) == 0 and len(sent) == 1  # итог — один раз
    with TestClient(app) as c:
        _login(c, uid)
        page = _page(c, url)
    assert "Итог модерации" in page and "moderated: не получилось" not in page
    with get_session() as s:
        s.add(Event(draft_id=d.id, action="fix", result="снова на модерации"))  # исправили — ждём новый итог
        s.commit()
    assert asyncio.run(guard.tick()) == 0 and len(sent) == 2


def test_guard_tells_moderation_without_moderate_event(monkeypatch):
    """VK сам отправляет на модерацию при сохранении: события moderate нет, итог всё равно сообщаем."""
    fake, uid, url = _saved(monkeypatch, "guard-automod")
    camp = fake.db["campaigns"][0]
    camp["Status"], camp["State"] = "ACCEPTED", "SUSPENDED"
    for a in fake.db["ads"]:
        a["Status"] = "ACCEPTED"
    with get_session() as s:
        d = s.query(Draft).join(Plan, Plan.id == Draft.plan_id).filter(Plan.public_id == url.split("/")[2]).one()
        for other in s.query(Draft).filter(Draft.id != d.id):
            other.state = "failed"
        s.commit()
    sent = _telegram(monkeypatch)
    assert asyncio.run(guard.tick()) == 0 and len(sent) == 1 and "прошла модерацию" in sent[0][1]
    assert asyncio.run(guard.tick()) == 0 and len(sent) == 1


@pytest.mark.parametrize("with_vat, stopped", [(False, False), (True, True)])
def test_guard_counts_spend_in_approved_units(with_vat, stopped):
    """Кабинет отдаёт расход без НДС. 8000 ₽ из 10 000 ₽ без НДС — норма, а с НДС это 9760 ₽ из 10 000 ₽ — пора остановить."""
    class Pf:
        async def status(self, conn, cid):
            return {"State": "ON"}

        async def spent(self, conn, cid):
            return 8000.0

        async def check(self, conn, cid, spec, geo):
            return []
    d = Draft(campaign_id=1, spec={"with_vat": with_vat}, geo=None)
    assert bool(asyncio.run(guard.why_stop(Pf(), "t", d, 10000))) is stopped
