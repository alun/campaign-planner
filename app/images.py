"""Картинки для показов в РСЯ: модель придумывает сюжеты по подтверждённым фактам и рисует, а ещё владелец может
загрузить свои или взять с сайта — тогда модель смотрит, что на них, и ставит к подходящей группе. Выбирает владелец.

Картинку режем из центра на два формата Директа: квадрат (тип REGULAR, от 450 px) и 16:9 (WIDE, от 1080×607).
Нарисованные — 3:2, из них выходят 1024×1024 и 1536×864. Своя картинка меньше 1080 px в ширину идёт только квадратом.
"""

import asyncio
import io
import logging
import zlib

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse, Response
from PIL import Image as Pil
from PIL import ImageOps, UnidentifiedImageError
from sqlalchemy import delete, select, update
from sqlalchemy.orm import defer

from app import ads, direct, llm, site, topics
from app.business import read_form
from app.db import Image, get_session
from app.errors import UserError
from app.web import error_page

log = logging.getLogger("shoutout.images")
router = APIRouter()
ANGLES = {"result": "Результат", "offer": "Предложение", "convenience": "Удобство", "atmosphere": "Атмосфера"}
# group — номер группы объявлений с 1, 0 — картинка подходит к любому объявлению кампании
CONCEPTS = llm.obj(images=llm.arr(llm.obj(group=llm.INT, angle={"type": "string", "enum": list(ANGLES)}, idea=llm.STR, prompt=llm.STR)))
MAX_CHOSEN = 3  # у объявления до 5 картинок: по два формата на каждую выбранную, последняя только широкая
MAX_IDEAS = 6
SIZE = "1536x1024"
PARALLEL = 2
SOURCES = {"upload": "ваша", "site": "с сайта"}
PHOTOS = llm.obj(images=llm.arr(llm.obj(n=llm.INT, group=llm.INT, angle={"type": "string", "enum": list(ANGLES)}, idea=llm.STR, problem=llm.STR)))
MIN_SIDE = 450  # квадрат Директа — от 450 px
WIDE_MIN = (1080, 607)
KEEP_SIDE = 2560  # своё храним не крупнее: в Директ всё равно уходит не больше FORMATS
FORMATS = {"square": (1.0, 1200), "wide": (16 / 9, 1920)}  # пропорция и наибольшая ширина файла для Директа
MAX_UPLOAD = 10
MAX_FILE = 15 * 2**20
MAX_SITE = 12  # сколько картинок с сайта показать владельцу
SITE_TRIES = 40  # сколько адресов картинок с сайта скачать: среди них иконки и мелочь
MAX_RATIO = 2.5  # длинные баннеры с сайта не берём: от квадрата остаётся середина
UNKNOWN = "Не получилось понять, что на картинке, поэтому она пока ко всем объявлениям. Проверьте, подходит ли."


def settle(s, *where) -> None:
    """Прерванное: нарисовать заново; своё оставить без группы; сбор с сайта — повторить."""
    running = (Image.state == "running", *where)
    s.execute(update(Image).where(*running, Image.source == "drawn").values(state="failed", error="Рисование прервалось. Нарисуйте заново."))
    s.execute(update(Image).where(*running, Image.source != "drawn", Image.data.is_not(None)).values(state="ready", error=UNKNOWN))
    s.execute(update(Image).where(*running, Image.source != "drawn").values(state="failed", error="Сбор картинок с сайта прервался. Попробуйте ещё раз."))


def recover() -> None:
    with get_session() as s:
        settle(s)
        s.commit()


def of_plan(plan_id: int) -> list[Image]:
    """Без самих файлов: для страницы и выбора они не нужны, а это мегабайты на картинку."""
    with get_session() as s:
        return list(s.scalars(select(Image).where(Image.plan_id == plan_id).order_by(Image.n).options(defer(Image.data, raiseload=True))))


def _box(w: int, h: int, ratio: float) -> tuple[int, int]:
    return min(w, round(h * ratio)), min(h, round(w / ratio))


def has_wide(im: Image) -> bool:
    """Хватает ли картинки на формат 16:9. У нарисованных размер не записан: они всегда 1536×1024."""
    if im.width is None:
        return True
    cw, ch = _box(im.width, im.height, FORMATS["wide"][0])
    return cw >= WIDE_MIN[0] and ch >= WIDE_MIN[1]


def crops(data: bytes, small_wide: bool = False) -> dict[str, bytes]:
    """Квадрат и 16:9 из центра, в JPEG: так файл меньше, а Директ принимает до 10 МБ.
    16:9 — если хватает размера или small_wide (площадка сама растянет, как VK)."""
    src = Pil.open(io.BytesIO(data)).convert("RGB")
    w, h = src.size
    out = {}
    for name, (ratio, widest) in FORMATS.items():
        cw, ch = _box(w, h, ratio)
        if name == "wide" and not small_wide and (cw < WIDE_MIN[0] or ch < WIDE_MIN[1]):
            continue
        box = ((w - cw) // 2, (h - ch) // 2, (w - cw) // 2 + cw, (h - ch) // 2 + ch)
        part = src.crop(box)
        if cw > widest:
            part = part.resize((widest, round(widest / ratio)), Pil.LANCZOS)
        buf = io.BytesIO()
        part.save(buf, "JPEG", quality=88)
        out[name] = buf.getvalue()
    return out


def normalize(data: bytes) -> tuple[bytes, int, int]:
    """Свой файл в JPEG не крупнее KEEP_SIDE, с учётом поворота из EXIF и прозрачности на белом. Мелкое не берём."""
    try:
        src = Pil.open(io.BytesIO(data))
        src = ImageOps.exif_transpose(src)
        if src.mode in ("RGBA", "LA", "P"):
            src = src.convert("RGBA")
            bg = Pil.new("RGB", src.size, "white")
            bg.paste(src, mask=src.getchannel("A"))
            src = bg
        src = src.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Pil.DecompressionBombError):
        raise UserError("Это не картинка или файл повреждён. Подойдут JPEG, PNG и WebP.")
    if min(src.size) < MIN_SIDE:
        raise UserError(f"Картинка {src.width}×{src.height} слишком маленькая: Директу нужно от {MIN_SIDE} px по меньшей стороне.")
    src.thumbnail((KEEP_SIDE, KEEP_SIDE), Pil.LANCZOS)
    buf = io.BytesIO()
    src.save(buf, "JPEG", quality=90)
    return buf.getvalue(), src.width, src.height


def _thumb(data: bytes) -> bytes:
    """Маленькая копия для модели: чтобы понять сюжет, 512 px хватает."""
    src = Pil.open(io.BytesIO(data))
    src.thumbnail((512, 512))
    buf = io.BytesIO()
    src.convert("RGB").save(buf, "JPEG", quality=80)
    return buf.getvalue()


PREVIEW_WIDTH = 720  # на странице картинка не шире ~360 px, с запасом под ретину


_previews: dict[tuple[int, int, str], bytes] = {}


def _preview(image_id: int, crc: int, data: bytes, kind: str) -> bytes:
    """Уменьшенная копия для страницы: оригинал 1536 px в JPEG весит сотни КБ, а нарезка занимает заметное время."""
    key = (image_id, crc, kind)
    if key not in _previews:
        src = Pil.open(io.BytesIO(crops(data, small_wide=True)[kind]))  # для VK 16:9 показываем и у небольших
        src.thumbnail((PREVIEW_WIDTH, PREVIEW_WIDTH))
        buf = io.BytesIO()
        src.save(buf, "JPEG", quality=82, optimize=True, progressive=True)
        while len(_previews) >= 200:  # ~50 КБ на превью
            _previews.pop(next(iter(_previews)))
        _previews[key] = buf.getvalue()
    return _previews[key]


def files(im: Image, small_wide: bool = False) -> list[tuple[str, bytes]]:
    """Файлы одной картинки для площадки: сначала широкая, потом квадрат. Мала для 16:9 и площадка не растягивает
    (Директ) — только квадрат; VK (small_wide) всегда получает оба: его код берёт их по позициям."""
    c = crops(im.data, small_wide)
    return [(f"shoutout-{im.plan_id}-{im.id}-{k}", c[k]) for k in ("wide", "square") if k in c]


def fits(im: Image, group: int) -> bool:
    return im.ad_group is None or im.ad_group == group


def for_group(chosen: list[Image], group: int) -> list[Image]:
    """Картинки к объявлениям группы: сначала нарисованные именно для неё, потом общие."""
    return sorted((i for i in chosen if fits(i, group)), key=lambda i: (i.ad_group is None, i.n))


def ordered(pics: list[Image]) -> list[Image]:
    """Для показа владельцу: по группам, общие в конце."""
    return sorted(pics, key=lambda i: (i.ad_group is None, i.ad_group or 0, i.n))


def _groups_text(plan_ads: dict) -> str:
    rows = []
    for n, g in enumerate(plan_ads["groups"], 1):
        titles = "; ".join(a["title"] for a in direct.variants(g))
        rows.append(f"{n}. {g['name']}" + (f" — заголовки: {titles}" if titles else ""))
    return "\n".join(rows)


def problem(c: dict) -> str | None:
    if why := topics.forbidden(f"{c['idea']} {c['prompt']}"):
        return f"запрещённая тематика: {why}"
    if any(ch.isdigit() for ch in c["idea"]):
        return "в идее есть числа"
    return None


async def _draw(image_id: int, prompt: str) -> None:
    try:
        data = await llm.image(f"{prompt}\n\nPhotorealistic. No text, no letters, no digits, no logos, no watermarks.", SIZE)
        crops(data)  # проверка, что это картинка
        values = {"state": "ready", "data": data, "error": None}
    except UserError as e:
        values = {"state": "failed", "error": str(e)}
    except Exception:
        log.exception("image %s failed", image_id)
        values = {"state": "failed", "error": "Не получилось нарисовать. Попробуйте ещё раз."}
    with get_session() as s:
        s.execute(update(Image).where(Image.id == image_id).values(**values))
        s.commit()


async def _draw_all(ids_prompts: list[tuple[int, str]]) -> None:
    gate = asyncio.Semaphore(PARALLEL)

    async def one(i: int, prompt: str) -> None:
        async with gate:
            await _draw(i, prompt)
    await asyncio.gather(*(one(i, p) for i, p in ids_prompts))


async def invent(plan_id: int, prof: dict, plan_ads: dict) -> None:
    """Придумать сюжеты и нарисовать. Ошибка сюжетов записывается одной строкой-заглушкой."""
    count = len(plan_ads["groups"])
    try:
        concepts = (await llm.ask("images", f"Факты:\n{ads.facts(prof)}\n\nГруппы объявлений:\n{_groups_text(plan_ads)}", CONCEPTS)).data["images"]
        concepts = [c for c in concepts if not problem(c)][:MAX_IDEAS]
        if not concepts:
            raise UserError("Модель не придумала подходящих сюжетов. Попробуйте ещё раз.")
    except UserError as e:
        with get_session() as s:
            s.execute(update(Image).where(Image.plan_id == plan_id, Image.source == "drawn").values(state="failed", error=str(e)))
            s.commit()
        return
    with get_session() as s:
        s.execute(delete(Image).where(Image.plan_id == plan_id, Image.source == "drawn"))
        rows = [Image(plan_id=plan_id, n=n, angle=c["angle"], idea=c["idea"], prompt=c["prompt"], state="running",
                      ad_group=c["group"] - 1 if 1 <= (c.get("group") or 0) <= count else None)
                for n, c in enumerate(concepts)]
        s.add_all(rows)
        s.commit()
        todo = [(r.id, r.prompt) for r in rows]
    await _draw_all(todo)


def _group(c: dict, count: int) -> int | None:
    return c["group"] - 1 if 1 <= (c.get("group") or 0) <= count else None


async def classify(plan_id: int, ids: list[int], prof: dict, plan_ads: dict) -> None:
    """Посмотреть свои картинки и поставить каждую к подходящей группе. С сайта негодное (иконки, баннеры) убираем,
    своё оставляем с предупреждением: решает владелец. Если модель не ответила, картинка остаётся ко всем объявлениям."""
    with get_session() as s:
        rows = list(s.scalars(select(Image).where(Image.id.in_(ids), Image.data.is_not(None)).order_by(Image.n)))
    if not rows:
        return
    count = len(plan_ads["groups"])
    try:
        thumbs = await asyncio.to_thread(lambda: [_thumb(r.data) for r in rows])
        text = (f"Факты:\n{ads.facts(prof)}\n\nГруппы объявлений:\n{_groups_text(plan_ads)}\n\n"
                f"Картинок: {len(rows)}, номера от 1 до {len(rows)} по порядку.")
        found = {c["n"]: c for c in (await llm.ask("photos", text, PHOTOS, pictures=thumbs)).data["images"]}
    except UserError:
        found = {}
    except Exception:
        log.exception("classify %s failed", ids)
        found = {}
    with get_session() as s:
        for n, r in enumerate(rows, 1):
            c = found.get(n)
            if not c:
                s.execute(update(Image).where(Image.id == r.id).values(state="ready", error=UNKNOWN, idea=r.idea or "Своя картинка"))
                continue
            why = c["problem"].strip() or (f"Запрещённая тематика: {w}" if (w := topics.forbidden(c["idea"])) else "")
            if why and r.source == "site":
                s.execute(delete(Image).where(Image.id == r.id))
                continue
            s.execute(update(Image).where(Image.id == r.id).values(
                state="ready", ad_group=_group(c, count), angle=c["angle"], idea=c["idea"], error=why or None))
        s.commit()


def _next_n(plan_id: int) -> int:
    with get_session() as s:
        return max(s.scalars(select(Image.n).where(Image.plan_id == plan_id)).all(), default=-1) + 1


async def _download(urls: list[str]) -> list[tuple[bytes, int, int]]:
    """Скачать и проверить картинки: мелкие, битые и повторы отбрасываются. Порядок как на сайте."""
    gate = asyncio.Semaphore(4)

    async def one(u: str):
        async with gate:
            try:
                return await asyncio.to_thread(normalize, await site.read_image(u))
            except Exception:  # иконка, 404, не картинка — просто пропускаем
                return None
    seen, out = set(), []
    for got in await asyncio.gather(*(one(u) for u in urls[:SITE_TRIES])):
        if got and max(got[1], got[2]) / min(got[1], got[2]) <= MAX_RATIO and zlib.crc32(got[0]) not in seen:
            seen.add(zlib.crc32(got[0]))
            out.append(got)
    return out


async def collect(plan_id: int, holder_id: int, url: str, prof: dict, plan_ads: dict) -> None:
    """Картинки с сайта бизнеса: собрать, оставить фотографии и разложить по группам. Пока идёт — строка-заглушка."""
    try:
        got = (await _download(await site.image_urls(url, MIN_SIDE)))[:MAX_SITE * 2]  # с запасом: часть модель отбракует
        if not got:
            raise UserError(f"На сайте не нашлось картинок от {MIN_SIDE} px по меньшей стороне. Загрузите свои.")
    except UserError as e:
        values = {"state": "failed", "error": str(e)}
    except Exception:
        log.exception("site images %s failed", plan_id)
        values = {"state": "failed", "error": "Не получилось собрать картинки с сайта. Попробуйте ещё раз."}
    else:
        values = None
    with get_session() as s:
        if values:
            s.execute(update(Image).where(Image.id == holder_id).values(**values))
            s.commit()
            return
        s.execute(delete(Image).where(Image.id == holder_id))
        first = _next_n(plan_id)
        rows = [Image(plan_id=plan_id, n=first + k, source="site", angle="", idea="Смотрим, что на картинке…", prompt="",
                      state="running", data=d, width=w, height=h) for k, (d, w, h) in enumerate(got)]
        s.add_all(rows)
        s.commit()
        ids = [r.id for r in rows]
    await classify(plan_id, ids, prof, plan_ads)
    with get_session() as s:  # после отбраковки оставляем первые MAX_SITE
        extra = s.scalars(select(Image.id).where(Image.id.in_(ids)).order_by(Image.n).offset(MAX_SITE)).all()
        s.execute(delete(Image).where(Image.id.in_(extra)))
        s.commit()


async def _uploads(request: Request) -> list[tuple[str, bytes]]:
    form = await request.form()
    out = []
    for f in form.getlist("file"):
        if hasattr(f, "read") and f.filename:
            out.append((f.filename, await f.read(MAX_FILE + 1)))
    return out


def _plan(request: Request, plan_id: str):
    from app.plan import _draft, _find  # plan показывает картинки, поэтому импорт здесь
    found = _find(request, plan_id)
    if not found:
        return None, None, "Не найдено"
    p, b = found
    if _draft(p.id):
        return p, b, "План уже сохранён в Директе. Чтобы поменять картинки, создайте новый план."
    if p.state != "ready" or not p.ads:
        return p, b, "Сначала дождитесь объявлений."
    return p, b, None


@router.post("/plan/{plan_id}/images/{action}")
async def act(request: Request, plan_id: str, action: str, tasks: BackgroundTasks):
    p, b, why = _plan(request, plan_id)
    if not p:
        return RedirectResponse("/", status_code=303)
    if why:
        return error_page(request, "Картинки не изменены", why)
    back = RedirectResponse(f"/plan/{p.public_id}#images", status_code=303)
    have = of_plan(p.id)
    if any(i.state == "running" for i in have):
        return back
    if action == "upload":
        got = await _uploads(request)
        if not got:
            return error_page(request, "Картинки не загружены", "Выберите файлы JPEG, PNG или WebP.")
        if len(got) > MAX_UPLOAD:
            return error_page(request, "Слишком много файлов", f"За раз — не больше {MAX_UPLOAD} картинок.")
        first, rows = _next_n(p.id), []
        for k, (name, raw) in enumerate(got):
            try:
                if len(raw) > MAX_FILE:
                    raise UserError(f"Файл больше {MAX_FILE // 2**20} МБ.")
                data, w, h = await asyncio.to_thread(normalize, raw)
                rows.append(Image(plan_id=p.id, n=first + k, source="upload", angle="", idea=name[:200], prompt="",
                                  state="running", data=data, width=w, height=h))
            except UserError as e:
                rows.append(Image(plan_id=p.id, n=first + k, source="upload", angle="", idea=name[:200], prompt="",
                                  state="failed", error=str(e)))
        with get_session() as s:
            s.add_all(rows)
            s.commit()
            ids = [r.id for r in rows if r.state == "running"]
        if ids:
            tasks.add_task(classify, p.id, ids, b.profile or {}, p.ads)
        return back
    form = await read_form(request)
    if action == "invent":
        with get_session() as s:  # заглушка показывает, что работа идёт, до ответа модели
            s.execute(delete(Image).where(Image.plan_id == p.id, Image.source == "drawn"))
            s.add(Image(plan_id=p.id, n=0, angle="", idea="Придумываем сюжеты…", prompt="", state="running"))
            s.commit()
        tasks.add_task(invent, p.id, b.profile or {}, p.ads)
    elif action == "site":
        with get_session() as s:  # новые с сайта заменяют прежние с сайта
            s.execute(delete(Image).where(Image.plan_id == p.id, Image.source == "site"))
            holder = Image(plan_id=p.id, n=_next_n(p.id), source="site", angle="", idea="Собираем картинки с сайта…", prompt="", state="running")
            s.add(holder)
            s.commit()
            tasks.add_task(collect, p.id, holder.id, b.url, b.profile or {}, p.ads)
    elif action == "remove":
        wanted = (form.get("remove") or [""])[0]
        if im := next((i for i in have if str(i.id) == wanted and i.source != "drawn"), None):
            with get_session() as s:
                s.execute(delete(Image).where(Image.id == im.id))
                s.commit()
    elif action == "redraw":
        im = next((i for i in have if str(i.id) == (form.get("redraw") or [""])[0] and i.prompt), None)
        if im:
            with get_session() as s:
                s.execute(update(Image).where(Image.id == im.id).values(state="running", error=None, chosen=False))
                s.commit()
            tasks.add_task(_draw, im.id, im.prompt)
    elif action == "choose":
        chosen = {int(x) for x in form.get("image", []) if x.isdigit()} & {i.id for i in have if i.state == "ready"}
        picked = [i for i in have if i.id in chosen]
        # у объявления в Директе до пяти файлов; в VK у объявления одна картинка, лишние просто не войдут
        crowded = [] if p.platform == "vk_ads" else [g["name"] for n, g in enumerate(p.ads["groups"]) if len(for_group(picked, n)) > MAX_CHOSEN]
        if crowded:
            return error_page(request, "Слишком много картинок", f"У объявления в Директе до пяти файлов, поэтому к каждой группе — "
                              f"не больше {MAX_CHOSEN} картинок вместе с общими. Многовато для: " + ", ".join(crowded) + ".")
        with get_session() as s:
            for i in have:
                s.execute(update(Image).where(Image.id == i.id).values(chosen=i.id in chosen))
            s.commit()
    return back


@router.get("/plan/{plan_id}/images/{image_id}.jpg")
async def show(request: Request, plan_id: str, image_id: int, kind: str = "wide"):
    from app.plan import _find
    found = _find(request, plan_id)
    if not found:
        return Response(status_code=404)
    if kind not in FORMATS:
        return Response(status_code=404)
    with get_session() as s:
        data = s.scalar(select(Image.data).where(Image.id == image_id, Image.plan_id == found[0].id, Image.state == "ready"))
    if not data:
        return Response(status_code=404)
    crc = zlib.crc32(data)  # «нарисовать заново» меняет файл под тем же id
    tag = f'"{image_id}-{crc:x}-{kind}"'
    headers = {"Cache-Control": "private, max-age=86400", "ETag": tag}
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    return Response(await asyncio.to_thread(_preview, image_id, crc, data, kind), media_type="image/jpeg", headers=headers)
