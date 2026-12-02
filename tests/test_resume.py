import asyncio

from fastapi.testclient import TestClient

from app import business, images, plan, resume
from app.crypto import encrypt
from app.db import AdAccount, Business, Draft, Image, Plan, User, get_session
from app.main import app


def test_interrupted_steps_restart_once(monkeypatch):
    calls = []

    def fake(name):
        async def run(*args):
            calls.append((name, args[0]))
        return run
    for mod, name in ((business, "_profile_task"), (business, "_keywords_task"), (plan, "_task"), (plan, "_save_draft"),
                      (images, "invent"), (images, "_draw")):
        monkeypatch.setattr(mod, name, fake(name))
    with TestClient(app):  # создаёт таблицы; в тестах автоповтор при старте выключен
        with get_session() as s:
            u = User(yandex_id="resume", login="resume")
            s.add(u)
            s.flush()
            s.add(AdAccount(user_id=u.id, external_id="acc", login="resume", access_token_enc=encrypt("t")))
            site = Business(user_id=u.id, url="https://a.ru/", state="profile_running")
            words = Business(user_id=u.id, url="https://b.ru/", state="keywords_running", profile={"city": "Москва"})
            again = Business(user_id=u.id, url="https://c.ru/", state="profile_running", error=resume.MARK)
            s.add_all([site, words, again])
            s.flush()
            p = Plan(business_id=words.id, state="running", budget=10000, days=14)
            p2 = Plan(business_id=words.id, state="ready", budget=10000, days=14, ads={"groups": []})
            p3 = Plan(business_id=words.id, state="ready", budget=10000, days=14, ads={"groups": []})
            s.add_all([p, p2, p3])
            s.flush()
            d = Draft(plan_id=p2.id, account_id="acc", state="running", spec={})
            lost = Draft(plan_id=p3.id, account_id="other", state="running", spec={})
            pic = Image(plan_id=p2.id, n=0, angle="offer", idea="x", prompt="photo", state="running")
            idea = Image(plan_id=p3.id, n=0, angle="", idea="Придумываем…", prompt="", state="running")
            s.add_all([d, lost, pic, idea])
            s.commit()
            ids = {k: v.id for k, v in dict(site=site, words=words, again=again, p=p, d=d, lost=lost, pic=pic).items()}

        async def boot():
            n = resume.start()
            await asyncio.gather(*resume._tasks)
            return n
        assert asyncio.run(boot()) == 6
        got = {(name, arg.id if isinstance(arg, Draft) else arg) for name, arg in calls}
        assert got == {("_profile_task", ids["site"]), ("_keywords_task", ids["words"]), ("_task", ids["p"]),
                       ("_draw", ids["pic"]), ("invent", p3.id), ("_save_draft", ids["d"])}
        with get_session() as s:
            assert s.get(Business, ids["again"]).state == "profile_ready"  # второй раз не повторяем
            assert s.get(Draft, ids["lost"]).state == "failed"  # кабинета нет
            assert s.get(Plan, ids["p"]).error == resume.MARK  # шаг помечен: если прервётся ещё раз, не повторим
        calls.clear()
        asyncio.run(boot())  # «сервер снова упал»: помеченные шаги завершаются, а не запускаются
        assert calls == []
        with get_session() as s:
            assert (s.get(Plan, ids["p"]).state, s.get(Business, ids["site"]).state) == ("ready", "profile_ready")
            assert s.get(Image, ids["pic"]).state == "failed" and s.get(Draft, ids["d"]).state == "failed"
