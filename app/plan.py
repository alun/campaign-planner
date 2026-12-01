"""Экран «План»: бюджет → прогноз Директа и объявления → предпросмотр и правки."""

import logging
import secrets

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app import ads, direct, forecast, keywords, topics, yandex
from app.business import own, read_form
from app.crypto import decrypt
from app.db import AdAccount, Business, Draft, Plan, get_session
from app.errors import UserError
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.plan")
router = APIRouter()


def recover() -> None:
    with get_session() as s:
        s.execute(update(Plan).where(Plan.state == "running").values(
            state="ready", error="Обработка прервалась. Создайте план ещё раз."))
        s.execute(update(Draft).where(Draft.state == "running").values(
            state="failed", error=f"Сохранение прервалось. {direct.AGAIN}"))
        s.commit()


def _find(request: Request, plan_id: int) -> tuple[Plan, Business] | None:
    with get_session() as s:
        p = s.get(Plan, plan_id)
    b = own(request, p.business_id) if p else None
    return (p, b) if b else None


def _account(b: Business) -> AdAccount | None:
    with get_session() as s:
        return s.scalar(select(AdAccount).where(AdAccount.user_id == b.user_id))


def _draft(plan_id: int) -> Draft | None:
    with get_session() as s:
        return s.scalar(select(Draft).where(Draft.plan_id == plan_id))


def _banned(b: Business) -> str | None:
    """Описание и запросы могли появиться до проверки тематик или измениться после плана."""
    phrases = [p["phrase"] for g in b.keywords["groups"] for p in g["phrases"] if topics.forbidden(p["phrase"])]
    return topics.stop(b.profile or {}) or (
        "Уберите запросы, которые Директ не разрешает: " + ", ".join(phrases) if phrases else None)


def _no_region(b: Business) -> str | None:
    return None if b.keywords["region_ids"] else (
        "В описании бизнеса не указан город. Укажите города или всю Россию и подберите запросы заново.")


def _set_draft(draft_id: int, **values) -> None:
    with get_session() as s:
        s.execute(update(Draft).where(Draft.id == draft_id).values(**values))
        s.commit()


async def _forecast(b: Business, budget: int, days: int) -> dict:
    acc = _account(b)
    if not acc:
        return {"error": "Подключите кабинет Директа, чтобы увидеть прогноз кликов."}
    phrases = sorted((p for g in b.keywords["groups"] for p in g["phrases"]), key=lambda p: -(p["count"] or 0))
    try:
        monthly = await forecast.request(decrypt(acc.access_token_enc), [p["phrase"] for p in phrases],
                                         b.keywords["region_ids"])
    except UserError as e:
        return {"error": str(e)}
    return {"monthly": monthly, **forecast.estimate(monthly, direct.limit(budget), days)}


async def _task(plan_id: int, b: Business, budget: int, days: int) -> None:
    values: dict = {"state": "ready"}
    try:
        values["forecast"] = await _forecast(b, budget, days)
        f, parts = values["forecast"], None
        if f.get("clicks"):
            parts = keywords.layout(b.keywords, f["monthly"], f["clicks"])
        values["ads"] = {**await ads.write(b.profile, keywords.arrange(b.keywords, parts)), "layout": parts}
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
    if why := _banned(b):
        return error_page(request, "Директ не примет такую рекламу", why)
    if why := _no_region(b):
        return error_page(request, "Не указано, где показывать", why)
    form = await read_form(request)
    try:
        budget, days = int(form["budget"][0].replace(" ", "")), int(form["days"][0])
    except (KeyError, ValueError):
        return error_page(request, "Не поняли сумму или срок", "Введите целые числа: сумму в рублях и число дней.")
    # минимум Директа относится к сумме без НДС и без запаса
    least = -(-forecast.MIN_PER_DAY * max(days, 7) * direct.VAT // direct.RESERVE)
    if not 7 <= days <= forecast.MAX_DAYS or budget > 1_000_000 or direct.limit(budget) < forecast.MIN_PER_DAY * days:
        return error_page(request, "Такой бюджет Директ не примет",
                          f"Срок — от 7 до 90 дней, бюджет — не меньше {least:.0f} ₽ для {max(days, 7)} дней "
                          "(с НДС и запасом) и не больше 1 000 000 ₽.")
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
    return render(request, "plan.html", user=current_user(request), p=p, b=b, f=forecast.view(p.forecast, direct.limit(p.budget), p.days),
                  max_days=forecast.MAX_DAYS, few_clicks=forecast.FEW_CLICKS,
                  d=_draft(p.id), variants=direct.variants, angles=ads.ANGLES,
                  warnings=topics.warnings(b.profile or {}), limit=direct.limit(p.budget), running=p.state == "running")


@router.post("/plan/{plan_id}/ads")
async def save_ads(request: Request, plan_id: int):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    if _draft(p.id):
        return error_page(request, "План уже сохранён в Директе", "Чтобы изменить объявления, создайте новый план.")
    if p.ads and p.state == "ready":
        new, errors = ads.from_form(await read_form(request), p.ads, b.url, ads.own_caps(b.profile or {}))
        if errors:
            return error_page(request, "Объявления не сохранены", "Вернитесь назад и поправьте: " + "; ".join(errors))
        with get_session() as s:
            s.execute(update(Plan).where(Plan.id == p.id).values(ads={**p.ads, **new}))
            s.commit()
    return RedirectResponse(f"/plan/{p.id}", status_code=303)


async def _save_draft(d: Draft, token: str) -> None:
    try:
        wrong = await direct.save(token, d.spec, lambda cid: _set_draft(d.id, campaign_id=cid))
        values = {"state": "saved", "error": None, "mismatches": wrong}
    except UserError as e:
        values = {"state": "failed", "error": str(e)}
    except Exception:
        log.exception("draft %s failed", d.id)
        values = {"state": "failed", "error": f"Что-то пошло не так. {direct.AGAIN}"}
    _set_draft(d.id, **values)


async def _counter(token: str, url: str) -> int | None:
    try:
        found = [c for c in await yandex.metrika_counters(token) if direct.host(c.get("site") or "") == direct.host(url)]
    except Exception:
        raise UserError("Метрика не ответила, поэтому счётчик не подключить. Попробуйте ещё раз.")
    return found[0]["id"] if len(found) == 1 else None


@router.post("/plan/{plan_id}/draft")
async def save_draft(request: Request, plan_id: int, tasks: BackgroundTasks):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    form = await read_form(request)
    back = RedirectResponse(f"/plan/{p.id}", status_code=303)
    acc, d = _account(b), _draft(p.id)
    if not acc:
        return error_page(request, "Кабинет не подключён", "Подключите кабинет Директа на главной странице.")
    if p.state != "ready" or not p.ads or (d and d.state != "failed"):
        return back
    if d and d.account_id != acc.external_id:
        return error_page(request, "Подключён другой кабинет", "Черновик начат в другом кабинете. Подключите его или создайте новый план.")
    if not d:
        if b.state != "keywords_ready" or [g["name"] for g in keywords.arrange(b.keywords, p.ads.get("layout"))["groups"]] != [g["name"] for g in p.ads["groups"]]:
            return error_page(request, "Запросы изменились", "После создания плана вы поменяли запросы. Создайте новый план.")
        if why := _banned(b):
            return error_page(request, "Директ не примет такую рекламу", why)
        if why := _no_region(b):
            return error_page(request, "Не указано, где показывать", why)
        empty = [g["name"] for g in p.ads["groups"] if not direct.variants(g)]
        if empty:
            return error_page(request, "Не хватает объявлений", "Напишите хотя бы одно объявление для групп: " + ", ".join(empty))
        token = decrypt(acc.access_token_enc)
        try:
            counter = await _counter(token, b.url)
        except UserError as e:
            return error_page(request, "Черновик не сохранён", str(e))
        plan = {"ads": p.ads, "forecast": p.forecast, "budget": p.budget, "days": p.days}
        d = Draft(plan_id=p.id, account_id=acc.external_id, state="running",
                  spec=direct.spec(plan, b.url, b.keywords, secrets.token_hex(3), counter,
                                   networks=(form.get("networks") or ["yes"])[0] != "no"))
        try:
            with get_session() as s:
                s.add(d)
                s.commit()
        except IntegrityError:  # второе нажатие
            return back
    else:
        with get_session() as s:
            n = s.execute(update(Draft).where(Draft.id == d.id, Draft.state == "failed").values(
                state="running", error=None)).rowcount
            s.commit()
        if not n:
            return back
    tasks.add_task(_save_draft, d, decrypt(acc.access_token_enc))
    return back
