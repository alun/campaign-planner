import asyncio
import io

from fastapi.testclient import TestClient
from PIL import Image as Pil

from app import direct, images, llm
from app.crypto import encrypt
from app.db import AdAccount, Business, Draft, Image, Plan, User, get_session
from app.errors import UserError
from app.main import app
from tests.test_direct import ADS, KW, Fake
from tests.test_flow import _login


def png(w=1536, h=1024, shade=0) -> bytes:
    buf = io.BytesIO()
    Pil.new("RGB", (w, h), (200, 120, 40 + shade)).save(buf, "PNG")
    return buf.getvalue()


IDEAS = [{"group": 1, "angle": "result", "idea": "Ногти с покрытием крупным планом", "prompt": "close-up of manicured nails"},
         {"group": 0, "angle": "offer", "idea": "Набор лаков на столе", "prompt": "nail polish set on a table"},
         {"group": 2, "angle": "atmosphere", "idea": "Кальян в уютном зале", "prompt": "hookah lounge"},  # запрещённая тематика
         {"group": 2, "angle": "convenience", "idea": "Запись за 5 минут", "prompt": "phone booking"}]  # число в идее


def _plan(uid: str):
    with get_session() as s:
        u = User(yandex_id=uid, login=uid)
        s.add(u)
        s.flush()
        b = Business(user_id=u.id, url="https://example.com/", state="keywords_ready", profile={"city": "Москва"}, keywords=KW)
        s.add_all([b, AdAccount(user_id=u.id, external_id=uid, login=uid, access_token_enc=encrypt("t"))])
        s.flush()
        p = Plan(business_id=b.id, state="ready", budget=10000, days=14, ads=ADS, forecast={"cpc": 100})
        s.add(p)
        s.commit()
        return u.id, p.id, f"/plan/{p.public_id}"


def test_crops_fit_direct_formats():
    c = images.crops(png())
    sizes = {k: Pil.open(io.BytesIO(v)).size for k, v in c.items()}
    assert sizes == {"square": (1024, 1024), "wide": (1536, 864)}
    assert sizes["wide"][0] >= 1080 and sizes["wide"][1] >= 607 and all(len(v) < 10 * 2**20 for v in c.values())


def test_invent_choose_and_save_with_images(monkeypatch):
    drawn = []

    async def ask(name, user, schema, model=None):
        assert name == "images" and "Ногти" not in user  # в модель идут факты, а не чужие идеи
        assert "1. Маникюр" in user and "2. Педикюр" in user  # и группы: картинка будет только у своей
        return llm.Result({"images": IDEAS}, 0, 0, 0)

    async def image(prompt, size):
        drawn.append(prompt)
        if "nail polish" in prompt and len(drawn) < 3:
            raise UserError("Модель не нарисовала картинку")
        return png(shade=len(drawn) * 40)  # разные файлы: у одинаковых в Директе один номер
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(llm, "image", image)
    with TestClient(app) as c:
        uid, pid, url = _plan("img-1")
        _login(c, uid)
        c.post(f"{url}/images/invent")
        pics = images.of_plan(pid)
        assert [(i.angle, i.ad_group) for i in pics] == [("result", 0), ("offer", None)]  # запрещённое и с числом отброшены
        assert {i.state for i in pics} == {"ready", "failed"} and all("no text" in p.lower() for p in drawn)
        bad = next(i for i in pics if i.state == "failed")
        c.post(f"{url}/images/redraw", data={"redraw": str(bad.id)})
        pics = images.of_plan(pid)
        assert {i.state for i in pics} == {"ready"}
        page = c.get(url).text
        assert "Использовать" in page and "kind=square" in page and "kind=wide" in page
        from PIL import Image as P
        sizes = {k: P.open(io.BytesIO(c.get(f"{url}/images/{pics[0].id}.jpg?kind={k}").content)).size for k in ("square", "wide")}
        assert sizes == {"square": (720, 720), "wide": (720, 405)}  # на странице превью, в Директ уходит полный размер
        with get_session() as s:
            full = images.crops(s.get(images.Image, pics[0].id).data)
        assert {k: P.open(io.BytesIO(v)).size for k, v in full.items()} == {"square": (1024, 1024), "wide": (1536, 864)}
        tag = c.get(f"{url}/images/{pics[0].id}.jpg?kind=wide").headers["etag"]
        assert c.get(f"{url}/images/{pics[0].id}.jpg?kind=wide", headers={"If-None-Match": tag}).status_code == 304
        c.post(f"{url}/images/choose", data={"image": [str(i.id) for i in pics]})
        page = c.get(url).text
        assert all(i.chosen for i in images.of_plan(pid)) and "Так объявление может выглядеть" in page
        assert page.count("data-preview=") == len(pics) and "hidden" not in page.split('id="previews"')[1][:20]  # пример на каждую
        assert "к группе «Маникюр»" in page and "ко всем объявлениям" in page
        fake = Fake()
        monkeypatch.setattr(direct, "call", fake)

        async def counters(token):
            return []
        monkeypatch.setattr("app.yandex.metrika_counters", counters)
        c.post(f"{url}/draft", data={"networks": "yes"})
        with get_session() as s:
            d = s.query(Draft).filter_by(plan_id=pid).one()
        assert d.state == "saved" and d.mismatches == []
        own, common = [i.id for i in pics if i.ad_group == 0], [i.id for i in pics if i.ad_group is None]
        assert [g["images"] for g in d.spec["groups"]] == [own + common, common]  # своя первой, общая ко всем
        assert [len(g["image_hashes"]) for g in d.spec["groups"]] == [4, 2]
        names = {g["Id"]: g["Name"] for g in fake.db["adgroups"]}
        for a in fake.db["ads"]:  # педикюру — только общая картинка
            want = next(g["image_hashes"] for g in d.spec["groups"] if g["name"] == names[a["AdGroupId"]])
            assert a["ResponsiveAd"]["AdImageHashes"] == want
        assert [m for s_, m in fake.calls if s_ == "adimages"] == ["add"] * 4
        fake.db["ads"][-1]["ResponsiveAd"]["AdImageHashes"] = d.spec["groups"][0]["image_hashes"]
        assert asyncio.run(direct.check("t", d.campaign_id, d.spec)) == ["картинки"]
        assert c.post(f"{url}/images/invent").status_code == 400  # после черновика картинки не меняются
    assert "выглядеть" not in TestClient(app).get(url).text  # чужому не видно


def test_limit_of_chosen_is_per_group(monkeypatch):
    with TestClient(app) as c:
        uid, pid, url = _plan("img-2")
        with get_session() as s:  # по три своих на каждую группу и одна общая
            s.add_all([Image(plan_id=pid, n=n, angle="offer", idea="x", prompt="p", state="ready", data=png(600, 400),
                             ad_group=[0, 0, 0, 1, 1, 1, None][n]) for n in range(7)])
            s.commit()
        pics = images.of_plan(pid)
        _login(c, uid)
        page = c.post(f"{url}/images/choose", data={"image": [str(i.id) for i in pics]})
        assert page.status_code == 400 and "Маникюр, Педикюр" in page.text
        assert not any(i.chosen for i in images.of_plan(pid))
        assert c.post(f"{url}/images/choose", data={"image": [str(i.id) for i in pics[:6]]}).status_code == 200
        assert sum(i.chosen for i in images.of_plan(pid)) == 6  # шесть на кампанию, но по три на группу


def test_files_per_ad_and_old_drafts(monkeypatch):
    monkeypatch.setattr(direct, "call", Fake())
    s = direct.spec({"ads": ADS, "forecast": {"cpc": 100}, "budget": 10000, "days": 14}, "https://example.com/", KW, "m", None)
    s["groups"] = [{**s["groups"][0], "images": [1, 2, 3]}, {**s["groups"][1], "images": []}]
    kept = []
    files = {i: [(f"{i}-wide", png(600 + i, 400)), (f"{i}-square", png(400, 400 + i))] for i in (1, 2, 3)}
    assert asyncio.run(direct.save("t", s, lambda c: None, files, kept.append)) == []
    assert [len(h) for h in kept[0]] == [direct.MAX_FILES, 0]  # у объявления не больше пяти файлов
    old = {"image_hashes": ["a", "b"]}  # черновик до привязки к группам: один список на кампанию
    assert direct.group_hashes(old, {"name": "x"}) == ["a", "b"] and direct.group_hashes(old, {"image_hashes": []}) == []
