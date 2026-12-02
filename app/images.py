"""Картинки для показов в РСЯ: модель придумывает сюжеты по подтверждённым фактам, рисует, владелец выбирает.

Картинку рисуем 3:2 и режем на два формата Директа: квадрат 1024×1024 (тип REGULAR, от 450 px) и 16:9 1536×864 (WIDE, от 1080×607).
"""

import asyncio
import io
import logging

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse, Response
from PIL import Image as Pil
from sqlalchemy import delete, select, update

from app import ads, direct, llm, topics
from app.business import read_form
from app.db import Image, get_session
from app.errors import UserError
from app.web import error_page

log = logging.getLogger("shoutout.images")
router = APIRouter()
ANGLES = {"result": "Результат", "offer": "Предложение", "convenience": "Удобство", "atmosphere": "Атмосфера"}
CONCEPTS = llm.obj(images=llm.arr(llm.obj(angle={"type": "string", "enum": list(ANGLES)}, idea=llm.STR, prompt=llm.STR)))
MAX_CHOSEN = 3  # у объявления до 5 картинок: по два формата на каждую выбранную, последняя только широкая
SIZE = "1536x1024"
PARALLEL = 2


def recover() -> None:
    with get_session() as s:
        s.execute(update(Image).where(Image.state == "running").values(state="failed", error="Рисование прервалось. Нарисуйте заново."))
        s.commit()


def of_plan(plan_id: int) -> list[Image]:
    with get_session() as s:
        return list(s.scalars(select(Image).where(Image.plan_id == plan_id).order_by(Image.n)))


def crops(data: bytes) -> dict[str, bytes]:
    """Квадрат и 16:9 из центра, в JPEG: так файл меньше, а Директ принимает до 10 МБ."""
    src = Pil.open(io.BytesIO(data)).convert("RGB")
    w, h = src.size
    out = {}
    for name, ratio in (("square", 1.0), ("wide", 16 / 9)):
        cw, ch = (min(w, round(h * ratio)), min(h, round(w / ratio)))
        box = ((w - cw) // 2, (h - ch) // 2, (w - cw) // 2 + cw, (h - ch) // 2 + ch)
        buf = io.BytesIO()
        src.crop(box).save(buf, "JPEG", quality=88)
        out[name] = buf.getvalue()
    return out


def files(images: list[Image]) -> list[tuple[str, bytes]]:
    """Файлы для Директа в порядке важности, не больше пяти: широкая и квадрат каждой выбранной."""
    out = []
    for im in images:
        c = crops(im.data)
        out += [(f"shoutout-{im.plan_id}-{im.id}-wide", c["wide"]), (f"shoutout-{im.plan_id}-{im.id}-square", c["square"])]
    return out[:5]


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
    titles = "\n".join(a["title"] for g in plan_ads["groups"] for a in direct.variants(g))
    try:
        concepts = (await llm.ask("images", f"Факты:\n{ads.facts(prof)}\n\nЗаголовки объявлений:\n{titles}", CONCEPTS)).data["images"]
        concepts = [c for c in concepts if not problem(c)][:5]
        if not concepts:
            raise UserError("Модель не придумала подходящих сюжетов. Попробуйте ещё раз.")
    except UserError as e:
        with get_session() as s:
            s.execute(update(Image).where(Image.plan_id == plan_id).values(state="failed", error=str(e)))
            s.commit()
        return
    with get_session() as s:
        s.execute(delete(Image).where(Image.plan_id == plan_id))
        rows = [Image(plan_id=plan_id, n=n, angle=c["angle"], idea=c["idea"], prompt=c["prompt"], state="running")
                for n, c in enumerate(concepts)]
        s.add_all(rows)
        s.commit()
        todo = [(r.id, r.prompt) for r in rows]
    await _draw_all(todo)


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
    form = await read_form(request)
    if action == "invent":
        with get_session() as s:  # заглушка показывает, что работа идёт, до ответа модели
            s.execute(delete(Image).where(Image.plan_id == p.id))
            s.add(Image(plan_id=p.id, n=0, angle="", idea="Придумываем сюжеты…", prompt="", state="running"))
            s.commit()
        tasks.add_task(invent, p.id, b.profile or {}, p.ads)
    elif action == "redraw":
        im = next((i for i in have if str(i.id) == (form.get("redraw") or [""])[0] and i.prompt), None)
        if im:
            with get_session() as s:
                s.execute(update(Image).where(Image.id == im.id).values(state="running", error=None, chosen=False))
                s.commit()
            tasks.add_task(_draw, im.id, im.prompt)
    elif action == "choose":
        chosen = {int(x) for x in form.get("image", []) if x.isdigit()} & {i.id for i in have if i.state == "ready"}
        if len(chosen) > MAX_CHOSEN:
            return error_page(request, "Слишком много картинок", f"Выберите не больше {MAX_CHOSEN}: у объявления в Директе до пяти файлов.")
        with get_session() as s:
            for i in have:
                s.execute(update(Image).where(Image.id == i.id).values(chosen=i.id in chosen))
            s.commit()
    return back


@router.get("/plan/{plan_id}/images/{image_id}.jpg")
def show(request: Request, plan_id: str, image_id: int, kind: str = "wide"):
    from app.plan import _find
    found = _find(request, plan_id)
    if not found:
        return Response(status_code=404)
    with get_session() as s:
        im = s.scalar(select(Image).where(Image.id == image_id, Image.plan_id == found[0].id, Image.state == "ready"))
    if not im or kind not in ("wide", "square"):
        return Response(status_code=404)
    return Response(crops(im.data)[kind], media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
