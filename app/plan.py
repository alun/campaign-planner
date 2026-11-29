"""Экран «План»: бюджет → прогноз Директа и объявления → предпросмотр и правки."""

import logging

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update

from app import ads, forecast
from app.business import own, read_form
from app.crypto import decrypt
from app.db import AdAccount, Business, Plan, get_session
from app.errors import UserError
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.plan")
router = APIRouter()


def recover() -> None:
    with get_session() as s:
        s.execute(update(Plan).where(Plan.state == "running").values(
            state="ready", error="Обработка прервалась. Создайте план ещё раз."))
        s.commit()


def _find(request: Request, plan_id: int) -> tuple[Plan, Business] | None:
    with get_session() as s:
        p = s.get(Plan, plan_id)
    b = own(request, p.business_id) if p else None
    return (p, b) if b else None


async def _forecast(b: Business, budget: int, days: int) -> dict:
    with get_session() as s:
        acc = s.scalar(select(AdAccount).where(AdAccount.user_id == b.user_id))
    if not acc:
        return {"error": "Подключите кабинет Директа, чтобы увидеть прогноз кликов."}
    phrases = sorted((p for g in b.keywords["groups"] for p in g["phrases"]), key=lambda p: -(p["count"] or 0))
    try:
        monthly = await forecast.request(decrypt(acc.access_token_enc), [p["phrase"] for p in phrases],
                                         b.keywords["region_ids"])
    except UserError as e:
        return {"error": str(e)}
    return {"monthly": monthly, **forecast.estimate(monthly, budget, days)}


async def _task(plan_id: int, b: Business, budget: int, days: int) -> None:
    values: dict = {"state": "ready"}
    try:
        values["forecast"] = await _forecast(b, budget, days)
        values["ads"] = await ads.write(b.profile, b.keywords)
    except UserError as e:
        values["error"] = str(e)
    except Exception:
        log.exception("plan %s failed", plan_id)
        values["error"] = "Что-то пошло не так. Создайте план ещё раз."
    with get_session() as s:
        s.execute(update(Plan).where(Plan.id == plan_id).values(**values))
        s.commit()


@router.post("/business/{business_id}/plan")
async def create(request: Request, business_id: int, tasks: BackgroundTasks):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if b.state != "keywords_ready":
        return RedirectResponse(f"/business/{b.id}", status_code=303)
    form = await read_form(request)
    try:
        budget, days = int(form["budget"][0].replace(" ", "")), int(form["days"][0])
    except (KeyError, ValueError):
        return error_page(request, "Не поняли сумму или срок", "Введите целые числа: сумму в рублях и число дней.")
    if not 7 <= days <= 90 or not forecast.MIN_PER_DAY * days <= budget <= 1_000_000:
        return error_page(request, "Такой бюджет Директ не примет",
                          f"Срок — от 7 до 90 дней, бюджет — не меньше {forecast.MIN_PER_DAY} ₽ в день "
                          f"(для {max(days, 7)} дней это {forecast.MIN_PER_DAY * max(days, 7)} ₽) и не больше 1 000 000 ₽.")
    with get_session() as s:
        p = Plan(business_id=b.id, state="running", budget=budget, days=days)
        s.add(p)
        s.commit()
    tasks.add_task(_task, p.id, b, budget, days)
    return RedirectResponse(f"/plan/{p.id}", status_code=303)


@router.get("/plan/{plan_id}")
def show(request: Request, plan_id: int):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    return render(request, "plan.html", user=current_user(request), p=p, b=b, running=p.state == "running")


@router.post("/plan/{plan_id}/ads")
async def save_ads(request: Request, plan_id: int):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    if p.ads and p.state == "ready":
        new, errors = ads.from_form(await read_form(request), p.ads, b.profile, b.keywords)
        if errors:
            return error_page(request, "Объявления не сохранены", "Вернитесь назад и поправьте: " + "; ".join(errors))
        with get_session() as s:
            s.execute(update(Plan).where(Plan.id == p.id).values(ads=new))
            s.commit()
    return RedirectResponse(f"/plan/{p.id}", status_code=303)
