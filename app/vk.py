"""VK Реклама: кабинет по ключам API владельца (specs/vk-ads.md). Пока только подключение и проверка доступа.

Ключи владелец получает в своём кабинете: «Настройки → Доступ к API». Они дают доступ только к его кабинету
(client_credentials), поэтому хранятся у пользователя в базе, а не в конфигурации сервера.
Проверено на живом API 08.12.2026: токен живёт сутки, каждый новый занимает один из 5 слотов (tokens_left),
refresh_token продлевает токен без нового слота, token/delete.json с ключами приложения освобождает все слоты.
"""

import logging
from datetime import timedelta, timezone

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select

from app.business import read_form
from app.config import settings
from app.crypto import decrypt, encrypt
from app.db import VkAccount, get_session, utcnow
from app.errors import UserError
from app.web import current_user, error_page

log = logging.getLogger("shoutout.vk")
router = APIRouter()
EARLY = timedelta(minutes=10)  # обновляем токен заранее, чтобы он не истёк посреди запроса
WHERE = "Ключи — в кабинете VK Рекламы: «Настройки → Доступ к API»."


async def _post(path: str, data: dict) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            return await client.post(f"{settings.vk_api_url}{path}", data=data)
    except httpx.HTTPError as e:
        log.warning("%s: %s", path, type(e).__name__)
        raise UserError("VK Реклама не ответила. Попробуйте ещё раз.")


async def _token(data: dict) -> dict:
    resp = await _post("/api/v2/oauth2/token.json", data)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code == 200 and body.get("access_token"):
        return body
    code = body.get("error") or f"HTTP {resp.status_code}"
    log.warning("vk token %s: %s", data["grant_type"], code)  # без ключей и токенов
    if code == "invalid_client":
        raise UserError(f"VK не принял ключи: неверный client_id или client_secret. {WHERE}")
    if resp.status_code == 403:
        raise LimitReached("У ключей занято 5 токенов VK — больше VK не выдаёт.")
    raise UserError(f"VK Реклама не выдала доступ ({code}). Попробуйте ещё раз.")


class LimitReached(UserError):
    pass


async def issue(client_id: str, secret: str) -> dict:
    """Новый токен. Если слоты заняты — освобождаем их и пробуем ещё раз: старые токены этих ключей перестанут работать."""
    data = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}
    try:
        return await _token(data)
    except LimitReached:
        resp = await _post("/api/v2/oauth2/token/delete.json", {"client_id": client_id, "client_secret": secret})
        if resp.status_code not in (200, 204):
            raise UserError("У ключей занято 5 токенов VK, освободить их не вышло. Попробуйте позже.")
        log.info("vk: tokens of client %s deleted to free a slot", client_id[:4])
        return await _token(data)


async def user(token: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(f"{settings.vk_api_url}/api/v2/user.json", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        raise UserError("VK Реклама не ответила. Обновите страницу.")
    if resp.status_code == 401:
        raise UserError("VK больше не принимает доступ сервиса. Введите ключи заново.")
    if resp.status_code != 200:
        raise UserError(f"VK Реклама не ответила (HTTP {resp.status_code}). Обновите страницу.")
    return resp.json()


def _store(acc: VkAccount, t: dict) -> None:
    acc.access_token_enc = encrypt(t["access_token"])
    acc.refresh_token_enc = encrypt(t["refresh_token"]) if t.get("refresh_token") else acc.refresh_token_enc
    acc.token_expires_at = utcnow() + timedelta(seconds=int(t.get("expires_in") or 86400))


async def token(user_id: int) -> str | None:
    """Рабочий токен кабинета; None — кабинет не подключён.

    Обновление под блокировкой строки: при refresh старый токен перестаёт работать, и два процесса (веб, воркер,
    автопауза) не должны обновлять одновременно.
    """
    with get_session() as s:
        acc = s.scalar(select(VkAccount).where(VkAccount.user_id == user_id).with_for_update())
        if not acc:
            return None
        if acc.token_expires_at.replace(tzinfo=timezone.utc) - utcnow() > EARLY:  # SQLite отдаёт время без пояса
            return decrypt(acc.access_token_enc)
        secret = decrypt(acc.client_secret_enc)
        try:
            t = await _token({"grant_type": "refresh_token", "refresh_token": decrypt(acc.refresh_token_enc),
                              "client_id": acc.client_id, "client_secret": secret})
        except UserError:
            t = await issue(acc.client_id, secret)  # refresh_token мог устареть: VK удаляет неиспользуемые месяц
        _store(acc, t)
        s.commit()
        return t["access_token"]


def _name(u: dict) -> str:
    full = " ".join(x for x in (u.get("firstname"), u.get("lastname")) if x)
    return (full or u.get("email") or f"№ {u['id']}")[:255]


async def view(user_id: int) -> dict:
    """Что показать в настройках."""
    with get_session() as s:
        acc = s.scalar(select(VkAccount).where(VkAccount.user_id == user_id))
    if not acc:
        return {}
    out = {"account": acc}
    try:
        u = await user(await token(user_id))
        out["status"] = u.get("status")
    except UserError as e:
        out["error"] = str(e)
    return out


@router.post("/account/vk")
async def connect(request: Request):
    me = current_user(request)
    if not me:
        return RedirectResponse("/", status_code=303)
    form = await read_form(request)
    client_id = (form.get("client_id") or [""])[0].strip()
    secret = (form.get("client_secret") or [""])[0].strip()
    if not client_id or not secret or len(client_id) > 64 or len(secret) > 1000:
        return error_page(request, "VK Реклама не подключена", f"Вставьте оба ключа: client_id и client_secret. {WHERE}")
    try:
        t = await issue(client_id, secret)
        u = await user(t["access_token"])
    except UserError as e:
        return error_page(request, "VK Реклама не подключена", str(e))
    external_id = str(u["id"])
    with get_session() as s:
        other = s.scalar(select(VkAccount).where(VkAccount.external_id == external_id, VkAccount.user_id != me.id))
        if other:
            return error_page(request, "Кабинет VK Рекламы уже подключён другим пользователем сервиса",
                              "Один кабинет может управляться только из одной учётной записи, иначе бюджеты будут "
                              "конфликтовать. Войдите под той учётной записью или попросите её владельца отключить кабинет.",
                              status=409)
        acc = s.scalar(select(VkAccount).where(VkAccount.user_id == me.id)) or VkAccount(user_id=me.id)
        acc.external_id, acc.name, acc.client_id = external_id, _name(u), client_id
        acc.client_secret_enc = encrypt(secret)
        acc.connected_at = utcnow()
        _store(acc, t)
        s.add(acc)
        s.commit()
    log.info("user %s connected vk account %s", me.id, external_id)
    return RedirectResponse("/account", status_code=303)


@router.post("/account/vk/disconnect")
def disconnect(request: Request):
    """Ключи и токены удаляются из базы. Сами ключи в VK продолжают действовать — отозвать их можно в кабинете VK."""
    me = current_user(request)
    if me:
        with get_session() as s:
            s.execute(delete(VkAccount).where(VkAccount.user_id == me.id))
            s.commit()
    return RedirectResponse("/account", status_code=303)
