import logging
import secrets
from datetime import timedelta

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app import adjust, agent, business, images, jobs, launch, marking, mcp, plan, remote, resume, stats, telegram, vk, yandex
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
app.include_router(vk.router)
app.include_router(remote.router)
app.include_router(stats.router)
app.include_router(marking.router)
app.include_router(images.router)
app.include_router(mcp.router)
app.include_router(agent.router)


@app.on_event("startup")
async def _startup() -> None:
    init_db()
    stats.recover()
    if settings.resume:
        resume.start()
    else:
        business.recover()
        plan.recover()
        images.recover()
    agent.start()  # удаление подов агентов по простою (specs/agent.md, Т-2)
    if remote.enabled() and settings.jobs_in_web:
        jobs.start()  # раннер очереди в веб-процессе; в Kubernetes вместо него под-воркер (app/worker.py)


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if current_user(request):
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "index.html", user=None)


def _start_oauth(request: Request, purpose: str, force_confirm: bool) -> RedirectResponse:
    state = secrets.token_urlsafe(24)
    request.session["oauth"] = {"state": state, "purpose": purpose}
    return RedirectResponse(yandex.authorize_url(state, force_confirm), status_code=303)


@app.get("/auth/yandex/login")
def login(request: Request):
    return _start_oauth(request, "login", force_confirm=False)


@app.get("/account/connect")
def connect_account(request: Request):
    """Кабинет может принадлежать другому логину (Ф-01): force_confirm даёт выбрать аккаунт."""
    if not current_user(request):
        return RedirectResponse("/", status_code=303)
    return _start_oauth(request, "account", force_confirm=True)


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
        # Прав login:* у приложения нет: имя и почту Яндекс не отдаёт, прежние значения не затираем
        user.name = info.get("display_name") or info.get("real_name") or user.name
        user.email = info.get("default_email") or user.email
        user.last_login_at = utcnow()
        s.commit()
        user_id = user.id
        request.session["user_id"] = user_id
    log.info("user %s logged in", user_id)
    await _connect_on_login(user_id, token)
    return RedirectResponse("/dashboard", status_code=303)


async def _connect_on_login(user_id: int, token: dict) -> None:
    """Токен входа уже даёт доступ к Директу: если у логина есть свой кабинет, подключаем его сразу.

    Кабинет другого логина не трогаем — его подключают отдельно, с выбором аккаунта.
    Нет кабинета или он занят другим пользователем — молча пропускаем, вход от этого не зависит.
    """
    try:
        client = await yandex.direct_client(token["access_token"])
    except (yandex.YandexError, httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        log.info("no direct account on login for user %s: %s", user_id, e)
        return
    with get_session() as s:
        current = s.scalar(select(AdAccount).where(AdAccount.user_id == user_id))
        if current and current.external_id != str(client["ClientId"]):
            return
        if _store_account(s, user_id, client, token) is None:
            log.info("user %s connected direct account %s on login", user_id, client["ClientId"])


def _store_account(s, user_id: int, client: dict, token: dict) -> str | None:
    """Сохраняет кабинет за пользователем; возвращает логин кабинета, если тот уже занят другим пользователем."""
    external_id = str(client["ClientId"])
    acc = s.scalar(select(AdAccount).where(AdAccount.external_id == external_id))
    if acc and acc.user_id != user_id:
        return client["Login"]
    # В первой версии — один активный кабинет: подключение нового заменяет прежний
    for old in s.scalars(select(AdAccount).where(AdAccount.user_id == user_id)):
        if old.external_id != external_id:
            s.delete(old)
    if acc is None:
        acc = AdAccount(user_id=user_id, external_id=external_id)
        s.add(acc)
    acc.login = client["Login"]
    acc.currency = client.get("Currency")
    acc.access_token_enc = encrypt(token["access_token"])
    acc.refresh_token_enc = encrypt(token["refresh_token"]) if token.get("refresh_token") else None
    acc.token_expires_at = utcnow() + timedelta(seconds=int(token.get("expires_in", 0))) if token.get("expires_in") else None
    acc.scope = token.get("scope")
    acc.connected_at = utcnow()
    s.commit()
    return None


async def _finish_account(request: Request, token: dict):
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    try:
        client = await yandex.direct_client(token["access_token"])
    except yandex.YandexError as e:
        log.warning("direct clients.get failed for user %s: %s", user.id, e)
        return error_page(
            request,
            "Не удалось открыть кабинет Директа под выбранным логином",
            "Проверьте, что вы выбрали логин, на котором заведён рекламный кабинет, и что в Директе приняты "
            "условия использования API (Директ → Инструменты → API). Затем подключите кабинет ещё раз. "
            f"Подробности: {e}",
        )
    with get_session() as s:
        taken = _store_account(s, user.id, client, token)
    if taken:
        return error_page(
            request,
            f"Кабинет {taken} уже подключён другим пользователем сервиса",
            "Один кабинет может управляться только из одной учётной записи, иначе бюджеты будут конфликтовать. "
            "Войдите под той учётной записью или попросите её владельца отключить кабинет.",
            status=409,
        )
    log.info("user %s connected direct account %s", user.id, client["ClientId"])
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
    ctx: dict = {"user": user, "account": acc, "telegram": await telegram.view(request, user.id),
                 "vk": await vk.view(user.id)}
    ctx["remote_on"] = remote.enabled()
    if mcp.enabled_for(user):
        site = str(request.base_url).rstrip("/")
        ctx["agent"] = {"key": request.session.pop("agent_key", None), "active": mcp.active_key(user.id), "url": f"{site}/mcp"}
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


@app.post("/account/vat")
async def set_vat(request: Request):
    """Как владелец вводит бюджет: с НДС или без. Касается новых планов, у составленных режим уже записан."""
    user = current_user(request)
    if user:
        form = await business.read_form(request)
        with get_session() as s:
            s.get(User, user.id).budget_with_vat = (form.get("vat") or [""])[0] == "with"
            s.commit()
    return RedirectResponse("/account", status_code=303)


@app.post("/logout")
def logout(request: Request, tasks: BackgroundTasks):
    if user_id := request.session.get("user_id"):
        tasks.add_task(agent.logout, user_id)  # под ИИ-ассистента — сразу (specs/agent.md, Т-2)
    request.session.clear()
    return RedirectResponse("/", status_code=303)
