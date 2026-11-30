"""Экраны «Бизнес»: сайт → профиль → ключевые фразы. Долгие шаги выполняются в фоне."""

import logging
from urllib.parse import parse_qs

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update

from app import keywords, profile, regions, site, topics
from app.crypto import decrypt
from app.db import AdAccount, Business, Plan, get_session
from app.errors import UserError
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.business")
router = APIRouter()


def recover() -> None:
    """После перезапуска прерванные фоновые шаги возвращаются на предыдущий экран."""
    msg = "Обработка прервалась. Запустите её ещё раз."
    with get_session() as s:
        s.execute(update(Business).where(Business.state == "profile_running").values(state="profile_ready", error=msg))
        s.execute(update(Business).where(Business.state == "keywords_running").values(state="profile_confirmed", error=msg))
        s.commit()


def own(request: Request, business_id: int) -> Business | None:
    user = current_user(request)
    if not user:
        return None
    with get_session() as s:
        return s.scalar(select(Business).where(Business.id == business_id, Business.user_id == user.id))


def _save(business_id: int, **values) -> None:
    with get_session() as s:
        s.execute(update(Business).where(Business.id == business_id).values(**values))
        s.commit()


async def read_form(request: Request) -> dict[str, list[str]]:
    return parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)


async def _run(business_id: int, fallback: str, work) -> None:
    try:
        values = await work()
    except UserError as e:
        values = {"state": fallback, "error": str(e)}
    except Exception:
        log.exception("business %s failed", business_id)
        values = {"state": fallback, "error": "Что-то пошло не так. Попробуйте ещё раз."}
    _save(business_id, **values)


async def _profile_task(business_id: int, url: str) -> None:
    async def work():
        result = await profile.build(*await site.read_site(url))
        return {"state": "profile_ready", "profile": result.data, "error": None}
    await _run(business_id, "profile_ready", work)


def _token(business_id: int) -> str | None:
    with get_session() as s:
        acc = s.scalar(select(AdAccount).join(Business, Business.user_id == AdAccount.user_id).where(Business.id == business_id))
    return decrypt(acc.access_token_enc) if acc else None


async def _keywords_task(business_id: int, prof: dict, previous: dict | None) -> None:
    async def work():
        return {"state": "keywords_ready", "keywords": await keywords.collect(prof, previous, token=_token(business_id)), "error": None}
    await _run(business_id, "profile_confirmed", work)


@router.post("/business")
async def create(request: Request, tasks: BackgroundTasks):
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    try:
        url = site.normalize_url(((await read_form(request)).get("url") or [""])[0])
    except UserError as e:
        return error_page(request, "Не получилось открыть сайт", str(e))
    with get_session() as s:
        b = Business(user_id=user.id, url=url, state="profile_running")
        s.add(b)
        s.commit()
    tasks.add_task(_profile_task, b.id, url)
    return RedirectResponse(f"/business/{b.id}", status_code=303)


@router.get("/business/{business_id}")
def show(request: Request, business_id: int):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    with get_session() as s:
        plans = s.scalars(select(Plan).where(Plan.business_id == b.id).order_by(Plan.id.desc())).all()
    return render(request, "business.html", plans=plans, user=current_user(request), b=b, sections=profile.SECTIONS,
                  profile=b.profile or profile.empty(),
                  everywhere=regions.everywhere((b.profile or {}).get("city", "")), warnings=topics.warnings(b.profile or {}), running=b.state.endswith("_running"))


@router.post("/business/{business_id}/profile")
async def confirm(request: Request, business_id: int, tasks: BackgroundTasks):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if not b.state.endswith("_running"):
        form = await read_form(request)
        prof = profile.from_form(form, b.profile or {})
        everywhere, both = "everywhere" in form, False
        if everywhere:
            both = regions.named(prof["city"]) and not regions.everywhere(prof["city"])
            prof["city"] = prof["city"] if both else regions.ALL
        if not prof["services"]:
            _save(b.id, profile=prof, state="profile_ready", keywords=None,
                  error="Добавьте хотя бы одну услугу: по ним подбираются запросы.")
        elif why := topics.stop(prof):
            _save(b.id, profile=prof, state="profile_ready", keywords=None, error=why)
        elif both or not regions.named(prof["city"]):
            _save(b.id, profile=prof, state="profile_ready", keywords=None,
                  error="Выберите что-то одно: города или всю Россию." if both else regions.ASK)
        else:
            _save(b.id, profile=prof, state="keywords_running", keywords=None, error=None)
            tasks.add_task(_keywords_task, b.id, prof, b.keywords)
    return RedirectResponse(f"/business/{b.id}", status_code=303)


@router.post("/business/{business_id}/keywords")
async def save_keywords(request: Request, business_id: int):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if b.state == "keywords_ready":
        try:
            _save(b.id, keywords=keywords.from_form(await read_form(request), b.keywords))
        except UserError as e:
            return error_page(request, "Фразы не сохранены", str(e))
    return RedirectResponse(f"/business/{b.id}", status_code=303)
