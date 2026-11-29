"""Общее для экранов: текущий пользователь, шаблоны, страница ошибки."""

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import norm_login, settings
from app.db import User, get_session

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def allowed(login: str) -> bool:
    return not settings.allowed_logins or norm_login(login) in settings.allowed_logins


def current_user(request: Request) -> User | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    with get_session() as s:
        user = s.get(User, user_id)
    return user if user and allowed(user.login) else None


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, ctx)


def error_page(request: Request, title: str, action: str, status: int = 400) -> HTMLResponse:
    """Каждое сообщение об ошибке содержит конкретное действие для владельца (раздел 3 ТЗ)."""
    resp = render(request, "error.html", title=title, action=action, user=current_user(request))
    resp.status_code = status
    return resp
