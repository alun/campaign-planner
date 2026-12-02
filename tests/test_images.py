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


def png(w=1536, h=1024) -> bytes:
    buf = io.BytesIO()
    Pil.new("RGB", (w, h), (200, 120, 40)).save(buf, "PNG")
    return buf.getvalue()


IDEAS = [{"angle": "result", "idea": "Ногти с покрытием крупным планом", "prompt": "close-up of manicured nails"},
         {"angle": "offer", "idea": "Набор лаков на столе", "prompt": "nail polish set on a table"},
         {"angle": "atmosphere", "idea": "Кальян в уютном зале", "prompt": "hookah lounge"},  # запрещённая тематика
         {"angle": "convenience", "idea": "Запись за 5 минут", "prompt": "phone booking"}]  # число в идее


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
        return llm.Result({"images": IDEAS}, 0, 0, 0)

    async def image(prompt, size):
        drawn.append(prompt)
        if "nail polish" in prompt and len(drawn) < 3:
            raise UserError("Модель не нарисовала картинку")
        return png()
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(llm, "image", image)
    with TestClient(app) as c:
        uid, pid, url = _plan("img-1")
        _login(c, uid)
        c.post(f"{url}/images/invent")
        pics = images.of_plan(pid)
        assert [i.angle for i in pics] == ["result", "offer"]  # запрещённое и с числом отброшены
        assert {i.state for i in pics} == {"ready", "failed"} and all("no text" in p.lower() for p in drawn)
        bad = next(i for i in pics if i.state == "failed")
        c.post(f"{url}/images/redraw", data={"redraw": str(bad.id)})
        pics = images.of_plan(pid)
        assert {i.state for i in pics} == {"ready"}
        page = c.get(url).text
        assert "Использовать" in page and "kind=square" in page and "kind=wide" in page
        from PIL import Image as P
        sizes = {k: P.open(io.BytesIO(c.get(f"{url}/images/{pics[0].id}.jpg?kind={k}").content)).size for k in ("square", "wide")}
        assert sizes == {"square": (1024, 1024), "wide": (1536, 864)}
        c.post(f"{url}/images/choose", data={"image": [str(i.id) for i in pics]})
        page = c.get(url).text
        assert all(i.chosen for i in images.of_plan(pid)) and "Так объявление может выглядеть" in page
        assert page.count("data-preview=") == len(pics) and "hidden" not in page.split('id="previews"')[1][:20]  # пример на каждую
        fake = Fake()
        monkeypatch.setattr(direct, "call", fake)

        async def counters(token):
            return []
        monkeypatch.setattr("app.yandex.metrika_counters", counters)
        c.post(f"{url}/draft", data={"networks": "yes"})
        with get_session() as s:
            d = s.query(Draft).filter_by(plan_id=pid).one()
        assert d.state == "saved" and d.mismatches == [] and len(d.spec["image_hashes"]) == 4
        assert all(len(a["ResponsiveAd"]["AdImageHashes"]) == 4 for a in fake.db["ads"])
        assert [m for s_, m in fake.calls if s_ == "adimages"] == ["add"] * 4
        fake.db["ads"][0]["ResponsiveAd"]["AdImageHashes"] = d.spec["image_hashes"][:1]
        assert asyncio.run(direct.check("t", d.campaign_id, d.spec)) == ["картинки"]
        assert c.post(f"{url}/images/invent").status_code == 400  # после черновика картинки не меняются
    assert "выглядеть" not in TestClient(app).get(url).text  # чужому не видно


def test_limit_of_chosen(monkeypatch):
    with TestClient(app) as c:
        uid, pid, url = _plan("img-2")
        with get_session() as s:
            s.add_all([Image(plan_id=pid, n=n, angle="offer", idea="x", prompt="p", state="ready", data=png(600, 400)) for n in range(4)])
            s.commit()
        ids = [str(i.id) for i in images.of_plan(pid)]
        _login(c, uid)
        assert c.post(f"{url}/images/choose", data={"image": ids}).status_code == 400
        assert not any(i.chosen for i in images.of_plan(pid))
    assert len(images.files(images.of_plan(pid))) == 5  # не больше пяти файлов на объявление
