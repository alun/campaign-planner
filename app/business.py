"""Разделы «Бизнес» (сайт → профиль) и «Поисковые запросы» (фразы Вордстата). Долгие шаги выполняются в фоне."""

import logging
from urllib.parse import parse_qs

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update

from app import keywords, profile, regions, site, topics, websearch
from app.crypto import decrypt
from app.db import AdAccount, Business, get_session
from app.errors import UserError
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.business")
router = APIRouter()
PARTS = {"О бизнесе": ("name", "activity", "services", "contacts", "geography"),
         "Что сказать в рекламе": ("audience", "advantages", "offers", "goals")}


def recover() -> None:
    """После перезапуска прерванные фоновые шаги возвращаются на предыдущий экран."""
    msg = "Обработка прервалась. Запустите её ещё раз."
    with get_session() as s:
        s.execute(update(Business).where(Business.state == "profile_running").values(state="profile_ready", error=msg))
        for b in s.scalars(select(Business).where(Business.state == "keywords_running")):
            b.state, b.error = settled(b), msg
        s.commit()


def settled(b: Business) -> str:
    """Состояние вне фоновых шагов: при неудачном подборе прежние запросы остаются в силе."""
    return "keywords_ready" if b.keywords else "profile_confirmed"


def outdated(b: Business) -> str | None:
    """Что изменилось в описании после подбора: город важен всегда, остальное — повод подобрать заново."""
    kw, prof = b.keywords or {}, b.profile or {}
    if not kw:
        return None
    if prof.get("city") and kw.get("city") and prof["city"] != kw["city"]:
        return "city"
    return "profile" if kw.get("profile_text") and kw["profile_text"] != profile.as_text({"city": "", **prof}) else None


def own(request: Request, business_id: str) -> Business | None:
    user = current_user(request)
    if not user or not business_id.isalnum():
        return None
    with get_session() as s:
        return s.scalar(select(Business).where(Business.public_id == business_id, Business.user_id == user.id))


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
        text, pages = await site.read_site(url)
        result = await profile.build(text, pages, web=await websearch.find(url, text))
        return {"state": "profile_ready", "profile": result.data, "error": None}
    await _run(business_id, "profile_ready", work)


def _token(business_id: int) -> str | None:
    with get_session() as s:
        acc = s.scalar(select(AdAccount).join(Business, Business.user_id == AdAccount.user_id).where(Business.id == business_id))
    return decrypt(acc.access_token_enc) if acc else None


async def _keywords_task(business_id: int, prof: dict, previous: dict | None, fallback: str) -> None:
    async def work():
        return {"state": "keywords_ready", "keywords": await keywords.collect(prof, previous, token=_token(business_id)), "error": None}
    await _run(business_id, fallback, work)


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
    return RedirectResponse(f"/business/{b.public_id}", status_code=303)


@router.get("/business/new")
def new(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    return render(request, "new.html", user=user)


@router.get("/business/{business_id}")
def show(request: Request, business_id: str):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    return render(request, "business.html", user=current_user(request), b=b, sections=profile.SECTIONS, parts=PARTS,
                  profile=b.profile or profile.empty(), everywhere=regions.everywhere((b.profile or {}).get("city", "")),
                  warnings=topics.warnings(b.profile or {}))


@router.post("/business/{business_id}/scan")
def scan(request: Request, business_id: str, tasks: BackgroundTasks):
    """Повторить чтение сайта, если оно не удалось. Готовое описание не перезаписываем."""
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if not b.profile and not b.state.endswith("_running"):
        _save(b.id, state="profile_running", error=None)
        tasks.add_task(_profile_task, b.id, b.url)
    return RedirectResponse(f"/business/{b.public_id}", status_code=303)


@router.post("/business/{business_id}/profile")
async def confirm(request: Request, business_id: str, tasks: BackgroundTasks):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if b.state.endswith("_running"):
        return RedirectResponse(f"/business/{b.public_id}", status_code=303)
    form = await read_form(request)
    prof = profile.from_form(form, b.profile or {})
    error = None
    if "everywhere" in form:
        if regions.named(prof["city"]) and not regions.everywhere(prof["city"]):
            error = "Выберите что-то одно: города или всю Россию."
        else:
            prof["city"] = regions.ALL
    error = _problem(prof) or error
    if error:
        _save(b.id, profile=prof, state="profile_ready", error=error)
        return RedirectResponse(f"/business/{b.public_id}", status_code=303)
    b.profile = prof
    if (form.get("next") or [""])[0] == "save":
        _save(b.id, profile=prof, state=settled(b), error=None)
        return RedirectResponse(f"/business/{b.public_id}?saved=1", status_code=303)
    return _collect(b, tasks)


def _problem(prof: dict) -> str | None:
    if not prof["services"]:
        return "Добавьте хотя бы одну услугу: по ним подбираются запросы."
    return topics.stop(prof) or (None if regions.named(prof["city"]) else regions.ASK)


def _collect(b: Business, tasks: BackgroundTasks) -> RedirectResponse:
    """Прежние запросы остаются, пока не готовы новые: сбой Вордстата их не сотрёт."""
    _save(b.id, profile=b.profile, state="keywords_running", error=None)
    tasks.add_task(_keywords_task, b.id, b.profile, b.keywords, settled(b))
    return RedirectResponse(f"/business/{b.public_id}/keywords", status_code=303)


@router.post("/business/{business_id}/collect")
def collect(request: Request, business_id: str, tasks: BackgroundTasks):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if b.state.endswith("_running"):
        return RedirectResponse(f"/business/{b.public_id}/keywords", status_code=303)
    if why := _problem(b.profile or profile.empty()):
        _save(b.id, state="profile_ready", error=why)
        return RedirectResponse(f"/business/{b.public_id}", status_code=303)
    return _collect(b, tasks)


@router.get("/business/{business_id}/keywords")
def show_keywords(request: Request, business_id: str):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    return render(request, "keywords.html", user=current_user(request), b=b, outdated=outdated(b))


@router.post("/business/{business_id}/keywords")
async def save_keywords(request: Request, business_id: str):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if b.state == "keywords_ready":
        try:
            _save(b.id, keywords=keywords.from_form(await read_form(request), b.keywords), error=None)
        except UserError as e:
            return error_page(request, "Фразы не сохранены", str(e))
    return RedirectResponse(f"/business/{b.public_id}/keywords?saved=1", status_code=303)
