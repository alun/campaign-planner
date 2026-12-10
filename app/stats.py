"""Вкладка «Статистика»: настоящие цифры Директа, цели Метрики и корректировки с записью в кабинет."""

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app import adjust, direct, platforms, yandex
from app.business import read_form
from app.db import Draft, Stat, get_session
from app.errors import UserError
from app.launch import _event, _open, save_spec
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.stats")
router = APIRouter()
MAX_GOALS = 10  # в одном отчёте
FRESH = timedelta(hours=24)  # по более старым цифрам кабинет не меняем


def recover() -> None:
    with get_session() as s:
        s.execute(update(Stat).where(Stat.state != "ready").values(
            state="ready", error="Обработка прервалась. Обновите статистику; если применяли правку, сверьте её на экране кампании."))
        s.commit()


def _stat(draft_id: int) -> Stat:
    with get_session() as s:
        st = s.scalar(select(Stat).where(Stat.draft_id == draft_id))
        if st:
            return st
        try:
            s.add(Stat(draft_id=draft_id, version=1, state="ready", goals=[], log=[]))
            s.commit()
        except IntegrityError:  # второй запрос успел раньше
            s.rollback()
        return s.scalar(select(Stat).where(Stat.draft_id == draft_id))


def _take(st: Stat, version: int, state: str, **values) -> bool:
    """Занять запись: применится только одно действие и только к той версии, которую видел владелец."""
    with get_session() as s:
        n = s.execute(update(Stat).where(Stat.id == st.id, Stat.state == "ready", Stat.version == version).values(
            state=state, version=version + 1, error=None, **values)).rowcount
        s.commit()
    return bool(n)


def _set(stat_id: int, **values) -> None:
    with get_session() as s:
        s.execute(update(Stat).where(Stat.id == stat_id).values(**values))
        s.commit()


def current(spec: dict) -> dict:
    return {"minus": spec["minus"], "ceiling": spec["ceiling"], "off": spec.get("off") or []}


def net(data: dict, with_vat: bool = False) -> dict:
    """Предел цены клика в Директе без НДС, поэтому правила считают расход тоже без НДС (если отчёт с НДС — вычитаем)."""
    cut = lambda rows: [{**r, "cost": r["cost"] / direct.vat(with_vat)} for r in rows]  # noqa: E731
    return {**data, **{k: cut(data[k]) for k in ("days", "ads", "queries")}}


def advice(spec: dict, st: Stat, platform: str | None = None) -> list[dict]:
    """Без выбранных целей нельзя сказать, что обращений нет, поэтому ничего не предлагаем.
    Для VK правки пока не предлагаем: предела цены клика у него нет, запросов в отчётах тоже (ВК-23)."""
    if platform == platforms.VK:
        return []
    return adjust.recommend(current(spec), net(st.data, spec.get("with_vat", False)), st.log) if st.data and st.goals else []


async def _refresh(stat_id: int, pf, conn, d: Draft, keep: set[str], goals: list[int], metrika: str | None = None) -> None:
    try:
        values = {"data": await pf.stats(conn, d.campaign_id, d.spec, keep, goals, metrika), "fetched_at": datetime.now(timezone.utc)}
    except UserError as e:
        values = {"error": str(e)}
    except Exception:
        log.exception("stats %s", d.campaign_id)
        values = {"error": "Что-то пошло не так. Обновите ещё раз."}
    _set(stat_id, state="ready", **values)


async def _goals(token: str | None, spec: dict) -> list[dict]:
    return await yandex.metrika_goals(token, spec["counter"]) if spec.get("counter") and token else []


@router.get("/plan/{plan_id}/stats")
async def show(request: Request, plan_id: str):
    found = _open(request, plan_id)
    if not found:
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, b, d, pf, acc = found
    st, goals, problem = _stat(d.id), [], None
    metrika = pf.metrika_token(b.user_id)
    if d.spec.get("counter") and not metrika:
        problem = "Метрика читается через Яндекс: подключите кабинет Директа в настройках, чтобы видеть цели и обращения."
    try:
        goals = await _goals(metrika, d.spec)
    except Exception:
        problem = "Метрика не ответила, список целей сейчас не показать."
    ctx = {}
    if st.data:
        ctx = {"t": adjust.totals(st.data), "recs": advice(d.spec, st, p.platform), "last": (adjust.active(st.log) or [None])[-1]}
    return render(request, "stats.html", user=current_user(request), p=p, b=b, d=d, pf=pf, stat=st, goals=goals, problem=problem, approved=d.spec.get("approved") or p.budget,
                  off=d.spec.get("off") or [], describe=adjust.describe, names=adjust.NAMES, min_clicks=adjust.MIN_CLICKS, **ctx)


@router.post("/plan/{plan_id}/stats/{action}")
async def act(request: Request, plan_id: str, action: str, tasks: BackgroundTasks):
    found = _open(request, plan_id)
    if not found or action not in ("refresh", "goals", "apply", "undo"):
        return RedirectResponse(f"/plan/{plan_id}", status_code=303)
    p, b, d, pf, acc = found
    token, form, st = pf.conn(acc), await read_form(request), _stat(d.id)
    back = RedirectResponse(f"/plan/{plan_id}/stats", status_code=303)
    if action in ("refresh", "goals"):
        goals = st.goals
        if action == "goals":
            try:
                known = {g["id"] for g in await _goals(pf.metrika_token(b.user_id), d.spec)}
            except Exception:
                return error_page(request, "Метрика не ответила", "Попробуйте выбрать цели позже.")
            goals = sorted(known & {int(x) for x in form.get("goal", []) if x.isascii() and x.isdigit()})
            if len(goals) > MAX_GOALS:
                return error_page(request, "Слишком много целей", f"Выберите не больше {MAX_GOALS}.")
        # цифры по прежним целям к новым не относятся
        if _take(st, st.version, "running", goals=goals, **({"data": None} if goals != st.goals else {})):
            tasks.add_task(_refresh, st.id, pf, token, d, adjust.protected(d.spec["groups"], (b.keywords or {}).get("profile_text", "")), goals,
                           pf.metrika_token(b.user_id))
        return back
    if (form.get("version") or [""])[0] != str(st.version):
        return error_page(request, "Данные обновились", "Вернитесь к статистике и посмотрите свежие предложения.")
    if action == "undo":
        done = adjust.active(st.log)
        if not done:
            return back
        rec = {**done[-1], "before": done[-1]["after"], "after": done[-1]["before"], "title": f"Отмена: {done[-1]['title']}"}
    else:
        fetched = st.fetched_at and st.fetched_at.replace(tzinfo=timezone.utc)
        if not fetched or datetime.now(timezone.utc) - fetched > FRESH:
            return error_page(request, "Цифры устарели", "Обновите статистику и посмотрите предложения ещё раз.")
        wanted = (form.get("id") or [""])[0]
        rec = next((r for r in advice(d.spec, st, p.platform) if r["id"] == wanted and "key" in r), None)
        if not rec:
            return error_page(request, "Правку применить нельзя", "Её больше нет в предложениях. Обновите страницу.")
    if current(d.spec)[rec["key"]] != rec["before"]:
        return error_page(request, "Настройки изменились", "После этой правки настройку меняли ещё раз. Поправьте её на экране кампании.")
    if not _take(st, st.version, "applying"):
        return error_page(request, "Данные обновились", "Вернитесь к статистике и попробуйте ещё раз.")
    now = datetime.now(timezone.utc).strftime("%d.%m %H:%M UTC")
    journal, error = st.log, None
    try:
        await pf.change(token, d.campaign_id, d.spec, {**d.spec, rec["key"]: rec["after"]})
        save_spec(d.id, **{rec["key"]: rec["after"]})
        if action == "undo":
            journal = [{**x, "undone": now} if x is done[-1] else x for x in st.log]
        else:
            journal = [*st.log, {"at": now, "undone": None, **{k: rec[k] for k in ("title", "why", "key", "before", "after")}}]
        _event(d.id, "change", rec["title"])
    except UserError as e:
        error = str(e)
        _event(d.id, "change_failed", f"{rec['title']}. {e}")
    except Exception:
        log.exception("change %s", d.campaign_id)
        error = "Что-то пошло не так. Сверьте настройки на экране кампании."
    _set(st.id, state="ready", log=journal)
    return error_page(request, "Корректировка: не получилось", error) if error else back
