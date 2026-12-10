"""Общее для экранов: текущий пользователь, шаблоны, страница ошибки."""

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sqlalchemy import func, select

from app.config import norm_login, settings
from app.db import AdAccount, Business, Plan, User, get_session

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["money"] = lambda n: f"{n:,}".replace(",", "\u00a0")
templates.env.filters["day"] = lambda iso: f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}"
templates.env.globals["vat"] = lambda with_vat: " с НДС" if with_vat else " без НДС"  # как владелец вводит бюджет
templates.env.filters["site"] = lambda url: url.split("://")[-1].removeprefix("www.").rstrip("/")


def allowed(login: str) -> bool:
    return not settings.allowed_logins or norm_login(login) in settings.allowed_logins


def current_user(request: Request) -> User | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    with get_session() as s:
        user = s.get(User, user_id)
    return user if user and allowed(user.login) else None


def current_business(request: Request, user: User) -> Business | None:
    """Сайт, с которым владелец работал последним; если не выбирал — самый новый."""
    with get_session() as s:
        found = s.scalars(select(Business).where(Business.user_id == user.id).order_by(Business.id.desc())).all()
    chosen = request.session.get("business_id")
    return next((b for b in found if b.public_id == chosen), found[0] if found else None)


def _section(path: str) -> str:
    """Какой пункт меню подсветить: по адресу, чтобы работало и на страницах ошибок."""
    parts = path.strip("/").split("/")
    if parts[0] == "plan" or parts[0] == "business" and parts[-1] in ("campaigns", "plan"):
        return "campaigns"
    if parts[0] == "agent":
        return "agent"
    if parts[0] == "account":
        return "account"
    if parts[0] == "business":
        return "keywords" if parts[-1] in ("keywords", "collect") else "" if parts[-1] == "new" else "business"
    return ""


def _nav(request: Request, user: User, b: Business | None) -> dict:
    if b:
        request.session["business_id"] = b.public_id
    b = b or current_business(request, user)
    with get_session() as s:
        sites = s.scalars(select(Business).where(Business.user_id == user.id).order_by(Business.id.desc())).all()
        acc = s.scalar(select(AdAccount).where(AdAccount.user_id == user.id))
        plans = s.scalar(select(func.count()).select_from(Plan).where(Plan.business_id == b.id)) if b else 0
    phrases = sum(len(g["phrases"]) for g in ((b.keywords or {}).get("groups") or [])) if b else 0
    from app import agent  # agent зависит от web
    return {"b": b, "sites": sites, "acc": acc, "plans": plans, "phrases": phrases, "section": _section(request.url.path),
            "agent": agent.chat_on(user)}


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    if ctx.get("user"):
        ctx["nav"] = _nav(request, ctx["user"], ctx.get("b"))
    return templates.TemplateResponse(request, name, ctx)


def error_page(request: Request, title: str, action: str, status: int = 400) -> HTMLResponse:
    """Каждое сообщение об ошибке содержит конкретное действие для владельца (раздел 3 ТЗ)."""
    resp = render(request, "error.html", title=title, action=action, user=current_user(request))
    resp.status_code = status
    return resp
