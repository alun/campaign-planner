import logging
import secrets
from datetime import timedelta

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app import adjust, business, images, launch, marking, plan, stats, telegram, yandex
from app.config import settings
from app.crypto import decrypt, encrypt
from app.db import AdAccount, User, get_session, init_db, utcnow
from app.errors import UserError
from app.web import allowed, current_business, current_user, error_page, render

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("shoutout")

app = FastAPI(title="Shoutout", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    https_only=settings.secure_cookies,
    same_site="lax",
    max_age=60 * 60 * 24 * 30,
)
app.include_router(business.router)
app.include_router(plan.router)
app.include_router(launch.router)
app.include_router(adjust.router)
app.include_router(telegram.router)
app.include_router(stats.router)
app.include_router(marking.router)
app.include_router(images.router)


@app.on_event("startup")
def _startup() -> None:
    init_db()
    business.recover()
    plan.recover()
    stats.recover()
    images.recover()


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if current_user(request):
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "index.html", user=None)


def _start_oauth(request: Request, purpose: str, scope: str, force_confirm: bool) -> RedirectResponse:
    state = secrets.token_urlsafe(24)
    request.session["oauth"] = {"state": state, "purpose": purpose}
    return RedirectResponse(yandex.authorize_url(state, scope, force_confirm), status_code=303)


@app.get("/auth/yandex/login")
def login(request: Request):
    return _start_oauth(request, "login", yandex.LOGIN_SCOPE, force_confirm=False)


@app.get("/account/connect")
def connect_account(request: Request):
    if not current_user(request):
        return RedirectResponse("/", status_code=303)
    return _start_oauth(request, "account", yandex.ACCOUNT_SCOPE, force_confirm=True)


@app.get("/auth/yandex/callback")
async def oauth_callback(request: Request, code: str | None = None, state: str | None = None,
                         error: str | None = None, error_description: str | None = None):
    pending = request.session.pop("oauth", None)
    if error:
        if error == "access_denied":
            return error_page(request, "Вы отменили доступ в Яндексе",
                              "Нажмите кнопку ещё раз и разрешите доступ, чтобы продолжить.")
        return error_page(request, f"Яндекс вернул ошибку: {error_description or error}",
                          "Попробуйте ещё раз. Если ошибка повторится, напишите в поддержку.")
    if not pending or not state or not secrets.compare_digest(pending["state"], state) or not code:
        return error_page(request, "Ссылка входа устарела или открыта в другом браузере",
                          "Вернитесь на главную страницу и нажмите кнопку входа ещё раз.")
    try:
        token = await yandex.exchange_code(code)
    except yandex.YandexError as e:
        log.warning("token exchange failed: %s", e)
        return error_page(request, "Не удалось получить доступ от Яндекса", "Попробуйте войти ещё раз.")

    if pending["purpose"] == "login":
        return await _finish_login(request, token)
    return await _finish_account(request, token)


async def _finish_login(request: Request, token: dict):
    info = await yandex.user_info(token["access_token"])
    if not allowed(info.get("login", "")):
        return error_page(request, "Сервис пока открыт не для всех",
                          "Попросите владельца сервиса добавить ваш логин Яндекса в список доступа.", status=403)
    with get_session() as s:
        user = s.scalar(select(User).where(User.yandex_id == str(info["id"])))
        if user is None:
            user = User(yandex_id=str(info["id"]))
            s.add(user)
        user.login = info.get("login", "")
        user.name = info.get("display_name") or info.get("real_name")
        user.email = info.get("default_email")
        user.last_login_at = utcnow()
        s.commit()
        request.session["user_id"] = user.id
    log.info("user %s logged in", user.id)
    return RedirectResponse("/dashboard", status_code=303)


async def _finish_account(request: Request, token: dict):
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    access = token["access_token"]
    try:
        client = await yandex.direct_client(access)
    except yandex.YandexError as e:
        log.warning("direct clients.get failed for user %s: %s", user.id, e)
        return error_page(
            request,
            "Не удалось открыть кабинет Директа под выбранным логином",
            "Проверьте, что вы выбрали логин, на котором заведён рекламный кабинет, и что в Директе приняты "
            "условия использования API (Директ → Инструменты → API). Затем подключите кабинет ещё раз. "
            f"Подробности: {e}",
        )
    external_id = str(client["ClientId"])
    with get_session() as s:
        acc = s.scalar(select(AdAccount).where(AdAccount.external_id == external_id))
        if acc and acc.user_id != user.id:
            return error_page(
                request,
                f"Кабинет {client['Login']} уже подключён другим пользователем сервиса",
                "Один кабинет может управляться только из одной учётной записи, иначе бюджеты будут конфликтовать. "
                "Войдите под той учётной записью или попросите её владельца отключить кабинет.",
                status=409,
            )
        # В первой версии — один активный кабинет: подключение нового заменяет прежний
        for old in s.scalars(select(AdAccount).where(AdAccount.user_id == user.id)):
            if old.external_id != external_id:
                s.delete(old)
        if acc is None:
            acc = AdAccount(user_id=user.id, external_id=external_id)
            s.add(acc)
        acc.login = client["Login"]
        acc.currency = client.get("Currency")
        acc.access_token_enc = encrypt(access)
        acc.refresh_token_enc = encrypt(token["refresh_token"]) if token.get("refresh_token") else None
        acc.token_expires_at = utcnow() + timedelta(seconds=int(token.get("expires_in", 0))) if token.get("expires_in") else None
        acc.scope = token.get("scope")
        acc.connected_at = utcnow()
        s.commit()
    log.info("user %s connected direct account %s", user.id, external_id)
    return RedirectResponse("/account", status_code=303)


@app.get("/dashboard")
def dashboard(request: Request):
    """Вход в сервис: сразу открываем раздел, где владелец остановился."""
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    b = current_business(request, user)
    if not b:
        return RedirectResponse("/business/new", status_code=303)
    step = {"keywords_ready": "/campaigns", "keywords_running": "/keywords", "profile_confirmed": "/keywords"}.get(b.state, "")
    return RedirectResponse(f"/business/{b.public_id}{step}", status_code=303)


@app.get("/account", response_class=HTMLResponse)
async def account(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    with get_session() as s:
        acc = s.scalar(select(AdAccount).where(AdAccount.user_id == user.id))
    ctx: dict = {"user": user, "account": acc, "telegram": await telegram.view(request, user.id)}
    if acc:
        token = decrypt(acc.access_token_enc)
        try:
            ctx["campaigns"] = await yandex.direct_campaigns(token)
        except (yandex.YandexError, httpx.HTTPError, ValueError) as e:
            ctx["direct_error"] = str(e) if isinstance(e, yandex.YandexError) else "Директ не ответил. Обновите страницу."
        try:
            ctx["counters"] = await yandex.metrika_counters(token)
        except (yandex.YandexError, httpx.HTTPError, ValueError) as e:
            ctx["metrika_error"] = str(e) if isinstance(e, yandex.YandexError) else "Метрика не ответила. Обновите страницу."
        try:
            ctx["marking"] = await marking.read(token) or {}
        except UserError as e:
            ctx["marking_error"] = str(e)
    return render(request, "account.html", types=marking.TYPES, masked=marking.masked, **ctx)


@app.post("/account/disconnect")
def disconnect_account(request: Request):
    user = current_user(request)
    if user:
        with get_session() as s:
            for acc in s.scalars(select(AdAccount).where(AdAccount.user_id == user.id)):
                s.delete(acc)
            s.commit()
    return RedirectResponse("/account", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)
