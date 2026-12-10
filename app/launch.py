"""Вкладка «Запуск и статус»: модерация → запуск → пауза, снижение лимита. Каждый шаг — отдельное действие владельца.

Состояние всегда читаем из Директа. Модерация и запуск закрыты настройкой LAUNCH_ENABLED; пауза доступна всегда.
Страница открывается сразу из нашей базы, а ответы Директа приходят отдельными блоками (`/campaign/part/...`): чтения
стартуют вместе со страницей и идут одновременно, каждый блок ждёт только свои.
"""

import asyncio
import logging
import secrets
import time
from datetime import timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app import adjust, ads, keywords, platforms, remote, telegram
from app.business import read_form
from app.config import settings
from app.db import Check, Draft, Event, get_session, utcnow
from app.errors import UserError
from app.plan import _draft, _find
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.launch")
router = APIRouter()
NAMES = {"moderate": "Отправка на модерацию", "launch": "Запуск показов", "pause": "Пауза", "limit": "Снижение лимита",
         "minus": "Минус-слова", "ceiling": "Предел цены клика", "change": "Корректировка", "guard": "Автоматическая пауза",
         "fix": "Исправление объявления", "moderated": "Итог модерации"}
ACTIONS = ("moderate", "launch", "pause", "limit", "minus", "ceiling")
MAX_CEILING = 10_000
STALE = timedelta(hours=2)  # проверка идёт раз в час


def _event(draft_id: int, action: str, result: str) -> None:
    with get_session() as s:
        s.add(Event(draft_id=draft_id, action=action, result=result[:1000]))
        s.commit()


def _events(draft_id: int) -> list[Event]:
    with get_session() as s:
        return list(s.scalars(select(Event).where(Event.draft_id == draft_id).order_by(Event.id.desc())))


def checked(draft_id: int) -> dict:
    with get_session() as s:
        row = s.get(Check, draft_id)
    at = row.at.replace(tzinfo=timezone.utc) if row and row.at else None
    return {"at": at, "error": row.error if row else None, "stale": not at or utcnow() - at > STALE}


def launched(events: list[Event]) -> bool:
    """Последнее решение владельца — показывать. events от новых к старым."""
    last = next((e for e in events if e.action in ("moderate", "launch", "pause")), None)
    return bool(last and last.action == "launch")


today = platforms.direct.today


async def lower(pf, conn, d: Draft, approved: int, budget: int) -> str:
    values = await pf.lower(conn, d.campaign_id, d.spec, approved, budget)
    save_spec(d.id, **values)
    return f"{approved} ₽ → {budget} ₽"


def save_spec(draft_id: int, **values) -> None:
    """Записываем только изменённое: соседняя правка не должна потеряться."""
    with get_session() as s:
        d = s.scalar(select(Draft).where(Draft.id == draft_id).with_for_update())
        d.spec = {**d.spec, **values}
        s.commit()


def parse(d: Draft, key: str, raw: str):
    """Новое значение минус-слов или предела цены клика из ввода, с теми же проверками для владельца и ИИ-ассистента."""
    if key == "ceiling":
        raw = raw.replace(" ", "")
        if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= MAX_CEILING:
            raise UserError(f"Введите предел целым числом рублей, от 1 до {MAX_CEILING}.")
        after = int(raw)
    else:
        after = sorted(set(keywords.WORD.findall(raw.lower())))
        mine = {w for g in d.spec["groups"] for p in g["phrases"] for w in p.lower().split()}
        # прежние слова уже прошли проверку, новые не должны отключить свои запросы
        if bad := [w for w in after if w not in d.spec["minus"] and any(adjust.same(w, m) for m in mine)]:
            raise UserError("Эти слова есть в ваших запросах, показы бы отключились: " + ", ".join(bad))
    return after


async def edit(pf, conn, d: Draft, key: str, raw: str) -> str:
    after = parse(d, key, raw)
    before = d.spec[key]
    if after == before:
        return "без изменений"
    await pf.change(conn, d.campaign_id, d.spec, {**d.spec, key: after})
    save_spec(d.id, **{key: after})
    return f"{adjust.describe(key, before, [])} → {adjust.describe(key, after, [])}"


def _open(request: Request, plan_id: str):
    """План, бизнес, черновик, площадка и доступ к кабинету — если черновик сохранён в подключённом сейчас кабинете."""
    found = _find(request, plan_id)
    d = _draft(found[0].id) if found else None
    pf = platforms.of(found[0]) if found else None
    acc = pf.account(found[1].user_id) if found else None
    ok = d and d.state == "saved" and d.campaign_id and acc and acc.external_id == d.account_id
    return (*found, d, pf, acc) if ok else None


class Reads:
    """Чтения из кабинета для одной открытой страницы. Запускаются по первому запросу и делятся между блоками."""

    def __init__(self, pf, conn, d: Draft):
        self.pf, self.conn, self.d, self.tasks, self.loop = pf, conn, d, {}, asyncio.get_running_loop()

    def get(self, name: str) -> asyncio.Task:
        if name not in self.tasks:
            cid = self.d.campaign_id
            pf, conn = self.pf, self.conn
            coro = {"status": lambda: pf.status(conn, cid), "ads": lambda: pf.ad_statuses(conn, cid),
                    "wrong": lambda: pf.check(conn, cid, self.d.spec, self.d.geo),
                    "marking": lambda: pf.marking_read(conn), "balance": lambda: pf.balance(conn)}[name]()
            task = self.tasks[name] = asyncio.create_task(coro)
            task.add_done_callback(lambda x: x.cancelled() or x.exception())  # ошибку покажет блок, а не лог «never retrieved»
        return self.tasks[name]

    async def __call__(self, *names: str) -> list:
        # shield: закрытая вкладка не отменяет чтение, которое ждёт и другой блок
        return await asyncio.gather(*(asyncio.shield(self.get(n)) for n in names))


LOADS: dict[str, tuple[float, int, Reads]] = {}
LOAD_TTL = 120
PARTS = {"status": ("status",), "check": ("wrong",), "ads": ("ads",), "actions": ("status", "ads", "wrong", "marking", "balance")}


def _remember(reads: Reads) -> str:
    now = time.monotonic()
    for key, (at, _, _) in list(LOADS.items()):
        if now - at > LOAD_TTL:
            del LOADS[key]
    key = secrets.token_urlsafe(9)
    LOADS[key] = (now, reads.d.id, reads)
    return key


@router.get("/plan/{plan_id}/campaign")
async def show(request: Request, plan_id: str):
    found = _open(request, plan_id)
    if not found:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, b, d, pf, acc = found
    reads = Reads(pf, pf.conn(acc), d)
    for name in ("status", "ads", "wrong", "marking", "balance"):
        reads.get(name)
    return render(request, "campaign.html", user=current_user(request), p=p, b=b, d=d, events=_events(d.id), names=NAMES,
                  approved=d.spec.get("approved") or p.budget, load=_remember(reads), geo_lazy=remote.enabled())


@router.get("/plan/{plan_id}/campaign/part/{part}")
async def show_part(request: Request, plan_id: str, part: str, load: str = ""):
    found = _open(request, plan_id)
    if not found or part not in PARTS:
        return Response(status_code=404)
    p, b, d, pf, acc = found
    kept = LOADS.get(load)
    fits = kept and kept[1] == d.id and kept[2].loop is asyncio.get_running_loop()
    reads = kept[2] if fits else Reads(pf, pf.conn(acc), d)  # другой процесс или старая вкладка
    ctx: dict = {}
    try:
        got = dict(zip(PARTS[part], await reads(*PARTS[part])))
        c = got.get("status")
        ctx = {"c": c, "ads": got.get("ads"), "wrong": got.get("wrong"), "unmarked": "marking" in got and not got["marking"],
               "balance": got.get("balance")}
        if c:
            events = _events(d.id)
            ctx.update(label=pf.label(c), risk=c["Status"] != "DRAFT" and c["State"] in ("ON", "OFF") and not launched(events))
    except UserError as e:
        ctx["problem"] = str(e)
    return render(request, "_campaign_part.html", part=part, p=p, d=d, guard=checked(d.id), enabled=settings.launch_enabled,
                  approved=d.spec.get("approved") or p.budget, **ctx)


@router.post("/plan/{plan_id}/campaign/{action}")
async def act(request: Request, plan_id: str, action: str, tasks: BackgroundTasks):
    found = _open(request, plan_id)
    if not found or action not in ACTIONS:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, _, d, pf, acc = found
    if action in ("moderate", "launch") and not settings.launch_enabled:
        return error_page(request, "Пока недоступно", "Модерация и запуск на этом сервере выключены.", status=403)
    form = await read_form(request)
    if action in ("moderate", "launch") and (form.get("sure") or [""])[0] != "yes":
        return error_page(request, "Нужно подтверждение", "Вернитесь и поставьте отметку, что вы согласны.")
    conn = pf.conn(acc)

    def tell(result: str) -> None:
        tasks.add_task(telegram.send, acc.user_id, f"Кампания{f' «{p.name}»' if p.name else ''} № {d.campaign_id}. {NAMES[action]}: {result}")
    if action == "launch":  # решение записываем до запроса: ответ может потеряться
        _event(d.id, action, "запрошен")
    try:
        if action == "moderate":
            result = await pf.moderate(conn, d.campaign_id, d.spec)
        elif action == "launch":
            result = await pf.start(conn, d.campaign_id, d.spec)
        elif action == "pause":
            await pf.suspend(conn, d.campaign_id)
            result = "кампания на паузе"
        elif action in ("minus", "ceiling"):
            result = await edit(pf, conn, d, action, (form.get(action) or [""])[0])
        else:
            raw = (form.get("budget") or [""])[0].replace(" ", "")
            if not raw.isascii() or not raw.isdigit():
                raise UserError("Введите сумму целым числом рублей.")
            result = await lower(pf, conn, d, d.spec.get("approved") or p.budget, int(raw))
    except UserError as e:
        # неудачный запуск — не решение показывать; неудачная пауза не должна его отменять
        _event(d.id, "launch_failed" if action == "launch" else f"{action}_failed", str(e))
        if action == "launch":
            await _undo_launch(pf, conn, d)
        tell(f"не получилось. {e}")
        return error_page(request, f"{NAMES[action]}: не получилось", str(e))
    _event(d.id, action, result)
    tell(result)
    return RedirectResponse(f"/plan/{plan_id}/campaign", status_code=303)


async def _undo_launch(pf, conn, d: Draft) -> None:
    """После сбоя сверяемся с кабинетом: если показы всё-таки не включились, решение о запуске снимаем."""
    try:
        if (await pf.status(conn, d.campaign_id))["State"] != "ON":
            _event(d.id, "pause", "показы не включились")
    except UserError as e:
        log.warning("campaign %s: состояние после сбоя неизвестно: %s", d.campaign_id, e)


def _place(spec: dict, title: str, text: str) -> tuple[int, int] | None:
    """Где объявление в утверждённой версии: (группа, номер) по паре заголовок–текст."""
    return next(((n, k) for n, g in enumerate(spec["groups"]) for k, a in enumerate(g["ads"])
                 if (a["title"], a["text"]) == (title, text)), None)


async def _rejected(request: Request, plan_id: str, raw: str):
    """Отклонённое объявление VK кампании этого плана и где оно в утверждённой версии — или страница ошибки."""
    found = _open(request, plan_id)
    if not found or not hasattr(found[3], "fix_ad"):
        return None, RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, b, d, pf, acc = found
    if not raw.isdigit():
        return None, RedirectResponse(f"/plan/{plan_id}/campaign", status_code=303)
    try:
        ad = await pf.banner(pf.conn(acc), d.campaign_id, int(raw))
    except UserError as e:
        return None, error_page(request, "Объявление не открылось", str(e))
    if not ad["rejected"]:
        return None, error_page(request, "Объявление не отклонено", "Исправлять нужно только отклонённые модерацией объявления.")
    place = _place(d.spec, ad["title"], ad["text"])
    if not place:
        return None, error_page(request, "Объявление изменили в кабинете",
                                "Его текст не совпадает с планом. Исправьте его в кабинете VK или создайте новый план.")
    return (p, b, d, pf, acc, ad, place), None


@router.post("/plan/{plan_id}/fix")
async def fix_propose(request: Request, plan_id: str):
    """Предложение исправить отклонённое объявление VK с учётом причины (specs/vk-ads.md, ВК-14). Ничего не меняет."""
    got, page = await _rejected(request, plan_id, ((await read_form(request)).get("banner") or [""])[0])
    if page:
        return page
    p, b, d, pf, acc, ad, (n, k) = got
    others = [a for i, a in enumerate(d.spec["groups"][n]["ads"]) if i != k]
    try:
        proposal = await ads.fix(b.profile or {}, b.keywords or {}, ad, others, ad["reasons"])
    except UserError as e:
        proposal = {"title": ad["title"], "text": ad["text"], "why": "", "owner_action": "", "problem": str(e)}
    return render(request, "vk_fix.html", user=current_user(request), p=p, b=b, d=d, ad=ad, fix=proposal, group=d.spec["groups"][n]["name"],
                  limits=ads.LIMITS[p.platform])


@router.post("/plan/{plan_id}/fix/apply")
async def fix_apply(request: Request, plan_id: str, tasks: BackgroundTasks):
    """Владелец подтвердил новый текст: правим объявление в VK (оно снова уходит на модерацию) и утверждённую версию."""
    form = await read_form(request)
    got, page = await _rejected(request, plan_id, (form.get("banner") or [""])[0])
    if page:
        return page
    p, b, d, pf, acc, ad, (n, k) = got
    new = {"title": " ".join((form.get("title") or [""])[0].split()), "text": " ".join((form.get("text") or [""])[0].split())}
    others = [a for i, a in enumerate(d.spec["groups"][n]["ads"]) if i != k]
    # текст подтверждает владелец, поэтому числа и названия в нём не сверяем с фактами — только правила площадки
    if why := ads.pair_problem(new, others, f"{new['title']} {new['text']}", [], ads.own_caps(b.profile or {}), ads.LIMITS[p.platform]):
        return error_page(request, "Объявление не исправлено", f"{why}. Вернитесь и поправьте текст.")
    if (new["title"], new["text"]) == (ad["title"], ad["text"]):
        return error_page(request, "Текст не изменился", "Поправьте заголовок или текст — иначе VK отклонит объявление снова.")
    try:
        await pf.fix_ad(pf.conn(acc), d.campaign_id, ad["id"], new["title"], new["text"])
    except UserError as e:
        _event(d.id, "fix_failed", str(e))
        return error_page(request, "Объявление не исправлено", str(e))
    groups = [dict(g, ads=[dict(a) for a in g["ads"]]) for g in d.spec["groups"]]
    groups[n]["ads"][k] = {**groups[n]["ads"][k], **new}
    save_spec(d.id, groups=groups)
    result = f"«{ad['title']}» → «{new['title']}», снова на модерации"
    _event(d.id, "fix", result)
    tasks.add_task(telegram.send, acc.user_id, f"Кампания № {d.campaign_id}. {NAMES['fix']}: {result}")
    return RedirectResponse(f"/plan/{plan_id}/campaign", status_code=303)
