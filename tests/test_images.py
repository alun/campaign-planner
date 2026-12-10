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


def jpeg_with_exif_rotation(w, h) -> bytes:
    buf = io.BytesIO()
    im = Pil.new("RGB", (w, h), (10, 200, 30))
    exif = im.getexif()
    exif[0x0112] = 6  # снято повёрнутым: показывать с поворотом на 90°
    im.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def test_upload_own_images_sorted_into_groups(monkeypatch):
    seen = {}

    async def ask(name, user, schema, model=None, pictures=None):
        assert name == "photos" and "1. Маникюр" in user and "2. Педикюр" in user
        seen["pictures"] = len(pictures)
        assert all(max(Pil.open(io.BytesIO(p)).size) <= 512 for p in pictures)  # модели — маленькие копии
        return llm.Result({"images": [
            {"n": 1, "group": 2, "angle": "result", "idea": "Ухоженные стопы", "problem": ""},
            {"n": 2, "group": 0, "angle": "atmosphere", "idea": "Зал салона", "problem": ""},
            {"n": 3, "group": 1, "angle": "offer", "idea": "Прайс-лист на стене", "problem": "Главное на картинке — текст и цены"},
        ]}, 0, 0, 0)
    monkeypatch.setattr(llm, "ask", ask)
    with TestClient(app) as c:
        uid, pid, url = _plan("img-own")
        _login(c, uid)
        files = [("file", ("feet.png", png(1600, 1000), "image/png")),
                 ("file", ("hall.jpg", jpeg_with_exif_rotation(1200, 800), "image/jpeg")),
                 ("file", ("price.png", png(900, 900), "image/png")),
                 ("file", ("tiny.png", png(300, 200), "image/png")),
                 ("file", ("notes.txt", b"hello", "text/plain"))]
        assert c.post(f"{url}/images/upload", files=files).status_code == 200
        pics = sorted(images.of_plan(pid), key=lambda i: i.n)
        assert seen["pictures"] == 3  # мелкое и не картинку модели не отправляем
        assert [(i.source, i.state, i.ad_group) for i in pics] == [
            ("upload", "ready", 1), ("upload", "ready", None), ("upload", "ready", 0), ("upload", "failed", None), ("upload", "failed", None)]
        assert (pics[1].width, pics[1].height) == (800, 1200)  # поворот из EXIF учтён
        assert "текст" in pics[2].error and "маленькая" in pics[3].error and "не картинка" in pics[4].error
        assert [images.has_wide(i) for i in pics[:3]] == [True, False, False]
        with get_session() as s:
            small = s.get(Image, pics[1].id)
            assert [n for n, _ in images.files(small)] == [f"shoutout-{pid}-{pics[1].id}-square"]  # Директу мала для 16:9 — только квадрат
            vk = images.files(small, small_wide=True)  # VK нужны оба формата по позициям, растянет сам
            assert [n.rsplit("-", 1)[1] for n, _ in vk] == ["wide", "square"]
        page = c.get(url).text
        assert "к группе «Педикюр»" in page and "Только квадрат" in page and "ваша" in page and "Главное на картинке" in page
        c.post(f"{url}/images/remove", data={"remove": str(pics[4].id)})
        assert len(images.of_plan(pid)) == 4
        c.post(f"{url}/images/choose", data={"image": [str(pics[0].id), str(pics[2].id)]})  # с предупреждением тоже можно
        assert {i.id for i in images.of_plan(pid) if i.chosen} == {pics[0].id, pics[2].id}


def test_invent_keeps_own_images(monkeypatch):
    async def ask(name, user, schema, model=None, pictures=None):
        if name == "photos":
            raise UserError("Модель не отвечает")
        return llm.Result({"images": IDEAS[:2]}, 0, 0, 0)

    async def image(prompt, size):
        return png(shade=len(prompt) % 50)
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(llm, "image", image)
    with TestClient(app) as c:
        uid, pid, url = _plan("img-keep")
        _login(c, uid)
        c.post(f"{url}/images/upload", files=[("file", ("a.png", png(1200, 700), "image/png"))])
        own = images.of_plan(pid)[0]
        assert own.state == "ready" and own.ad_group is None and own.error == images.UNKNOWN  # без модели — ко всем
        c.post(f"{url}/images/invent")
        c.post(f"{url}/images/invent")
        pics = images.of_plan(pid)
        assert sorted(i.source for i in pics) == ["drawn", "drawn", "upload"] and own.id in {i.id for i in pics}


def test_site_images(monkeypatch):
    from app import site
    big = {f"https://example.com/{n}.jpg": png(1400 + n, 900) for n in range(3)}
    big["https://cdn.example.com/dup.jpg"] = big["https://example.com/0.jpg"]
    big["https://example.com/icon.png"] = png(64, 64)

    async def urls(u, min_side=0):
        assert u == "https://example.com/"
        return list(big) + ["https://example.com/404.jpg"]

    async def get_image(u):
        if u not in big:
            raise UserError("404")
        return big[u]

    async def ask(name, user, schema, model=None, pictures=None):
        assert len(pictures) == 3  # повтор, иконка и битая ссылка отброшены
        return llm.Result({"images": [
            {"n": 1, "group": 1, "angle": "result", "idea": "Маникюр крупно", "problem": ""},
            {"n": 2, "group": 0, "angle": "offer", "idea": "Логотип салона", "problem": "Это логотип"},
            {"n": 3, "group": 7, "angle": "atmosphere", "idea": "Зал", "problem": ""},  # нет такой группы — ко всем
        ]}, 0, 0, 0)
    monkeypatch.setattr(site, "image_urls", urls)
    monkeypatch.setattr(site, "read_image", get_image)
    monkeypatch.setattr(llm, "ask", ask)
    with TestClient(app) as c:
        uid, pid, url = _plan("img-site")
        _login(c, uid)
        c.post(f"{url}/images/site")
        pics = images.of_plan(pid)
        assert [(i.source, i.idea, i.ad_group) for i in pics] == [("site", "Маникюр крупно", 0), ("site", "Зал", None)]  # логотип убран
        assert "с сайта" in c.get(url).text
        c.post(f"{url}/images/site")  # заново — заменяет прежние с сайта
        assert len(images.of_plan(pid)) == 2


def test_site_without_images(monkeypatch):
    from app import site

    async def urls(u, min_side=0):
        return []
    monkeypatch.setattr(site, "image_urls", urls)
    with TestClient(app) as c:
        uid, pid, url = _plan("img-site-empty")
        _login(c, uid)
        c.post(f"{url}/images/site")
        [holder] = images.of_plan(pid)
        assert holder.state == "failed" and "не нашлось" in holder.error


def test_image_urls_from_html():
    from app import site
    p = site._Parser()
    p.feed('<meta property="og:image" content="/og.jpg"><img src="a.jpg" srcset="s.jpg 480w, l.jpg 1200w">'
           '<img data-src="lazy.webp" src="data:image/gif;base64,R0"><div style="background-image: url(\'/bg.jpg\')"></div>'
           '<picture><source srcset="p1.webp 1x, p2.webp 2x"></picture>')
    assert p.images == ["/og.jpg", "l.jpg", "a.jpg", "lazy.webp", "/bg.jpg", "p2.webp"]


def test_interrupted_own_images_are_kept(monkeypatch):
    with TestClient(app):
        uid, pid, url = _plan("img-recover")
        with get_session() as s:
            s.add_all([Image(plan_id=pid, n=0, source="upload", angle="", idea="a.jpg", prompt="", state="running", data=png(600, 600)),
                       Image(plan_id=pid, n=1, source="site", angle="", idea="Собираем…", prompt="", state="running"),
                       Image(plan_id=pid, n=2, angle="offer", idea="x", prompt="p", state="running")])
            s.commit()
        images.recover()
        assert [(i.state, i.error[:12]) for i in images.of_plan(pid)] == [
            ("ready", images.UNKNOWN[:12]), ("failed", "Сбор картино"), ("failed", "Рисование пр")]


def test_pick_largest_variant_from_cdn_names():
    from app import site
    found = ["https://cdn.ru/1-180x180@2x.webp", "https://cdn.ru/1-450x325@2x.jpeg", "https://cdn.ru/1-450x325@2x.webp",
             "https://cdn.ru/1-350x253.jpeg", "https://cdn.ru/2-200x200.jpeg", "https://a.ru/hero.jpg", "https://a.ru/hero-300x200.jpg"]
    assert site.pick_images(found, 450) == ["https://cdn.ru/1-450x325@2x.jpeg", "https://a.ru/hero.jpg"]
