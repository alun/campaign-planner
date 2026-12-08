"""VK Реклама: подключение кабинетов владельцев (specs/vk-ads.md, ВК-01–ВК-04; docs/vk-ads.md). Два способа.

1. Доступ кабинету сервиса. У сервиса свой кабинет VK Рекламы, его ключи — VK_CLIENT_ID и VK_CLIENT_SECRET в .env.
   Владелец в своём кабинете VK выдаёт доступ «Другому кабинету» кабинету сервиса и сообщает сервису ID своего кабинета.
   Администратор принимает приглашение в интерфейсе VK (через API нельзя). Сервис раз в минуту, пока кто-то ждёт, читает
   user/access.json и, найдя кабинет, работает в нём с ?sudo=<username>. Непринятые приглашения API не показывает,
   поэтому без ID от владельца сервис не узнает, кого ждать.
2. Свои ключи API кабинета владельца (VK_OWN_KEYS, по умолчанию включено; ключи сервиса не нужны). Ключи проверяются
   сразу при вводе; запросы идут токеном этого кабинета без sudo. Секрет хранится зашифрованным, показать его нельзя.

Проверено на живом API 08.12.2026.
"""

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from datetime import timedelta, timezone
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select

from app import telegram
from app.business import read_form
from app.config import settings
from app.crypto import decrypt, encrypt
from app.db import User, VkAccount, VkService, get_session, utcnow
from app.errors import UserError
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.vk")
router = APIRouter()
EARLY = timedelta(minutes=10)  # обновляем токен заранее, чтобы он не истёк посреди запроса
REMIND = timedelta(days=3)  # столько ждём принятия доступа, потом напоминаем администратору и подсказываем владельцу
RECHECK = 3600  # подключённые кабинеты (не отозван ли доступ) проверяем раз в час, ожидающие — на каждом шаге (раз в минуту)
FULL = "full_access"
ACCESS_URL = "https://ads.vk.ru/hq/settings/access"
KEYS_URL = "https://ads.vk.ru/hq/settings"  # «Общие» → блок «Доступ к API»: client_id виден, секрет VK показывает один раз
_checked = {"at": 0.0}


class LimitReached(UserError):
    pass


class AccessLost(UserError):
    pass


def enabled() -> bool:
    """Заданы ключи кабинета сервиса: доступен способ «доступ кабинету сервиса»."""
    return bool(settings.vk_client_id and settings.vk_client_secret)


def own_keys() -> bool:
    """Владелец может подключить кабинет своими ключами API."""
    return settings.vk_own_keys


def available() -> bool:
    return enabled() or own_keys()


@dataclass(frozen=True)
class Own:
    """Кабинет владельца, подключённый его ключами API: запросы его токеном, без sudo. acc_id — строка vk_accounts."""
    acc_id: int


SERVICE_KEYS = "ключи кабинета сервиса (VK_CLIENT_ID, VK_CLIENT_SECRET)"
OWN_KEYS = "ключи API вашего кабинета"


async def _send(method: str, path: str, token: str | None = None, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            return await client.request(method, f"{settings.vk_api_url}{path}", headers=headers, **kw)
    except httpx.HTTPError as e:
        log.warning("%s %s: %s", method, path, type(e).__name__)
        raise UserError("VK Реклама не ответила. Попробуйте ещё раз.")


def _body(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {"items": body}


def _code(body: dict) -> str | None:
    err = body.get("error")
    return (err.get("code") if isinstance(err, dict) else err) or body.get("code")


async def _token(data: dict, who: str = SERVICE_KEYS) -> dict:
    resp = await _send("POST", "/api/v2/oauth2/token.json", data=data)
    body = _body(resp)
    if resp.status_code == 200 and body.get("access_token"):
        return body
    code = _code(body) or f"HTTP {resp.status_code}"
    log.warning("vk token %s: %s", data["grant_type"], code)  # без ключей и токенов
    if code == "invalid_client":
        raise (AccessLost if who == OWN_KEYS else UserError)(f"VK не принял {who}: проверьте Client ID и Client secret.")
    if resp.status_code == 403:
        raise LimitReached(f"У {who.replace('ключи', 'ключей', 1)} заняты все 5 токенов VK."
                           + (" Их держат другие программы с этими ключами: создайте в VK новые ключи для сервиса."
                              if who == OWN_KEYS else ""))
    raise UserError(f"VK Реклама не выдала доступ ({code}). Попробуйте ещё раз.")


async def _issue(cid: str, secret: str, who: str) -> dict:
    """Новый токен. Если слоты ключей сервиса заняты — освобождаем их: токены этих ключей есть только у сервиса.
    Чужие слоты не трогаем: ключами владельца могут пользоваться и другие его программы."""
    data = {"grant_type": "client_credentials", "client_id": cid, "client_secret": secret}
    try:
        return await _token(data, who)
    except LimitReached:
        if who != SERVICE_KEYS:
            raise
        resp = await _send("POST", "/api/v2/oauth2/token/delete.json", data={"client_id": cid, "client_secret": secret})
        if resp.status_code not in (200, 204):
            raise UserError("У ключей кабинета сервиса заняты все 5 токенов VK, освободить их не вышло.")
        log.info("vk: токены кабинета сервиса удалены, чтобы освободить слот")
        return await _token(data, who)


def _aware(dt):
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt  # SQLite отдаёт время без пояса


def _keep(row, t: dict) -> None:
    row.access_token_enc = encrypt(t["access_token"])
    if t.get("refresh_token"):
        row.refresh_token_enc = encrypt(t["refresh_token"])
    row.token_expires_at = utcnow() + timedelta(seconds=int(t.get("expires_in") or 86400))


async def _fresh(model, row_id: int, force: bool, keys) -> str:
    """Токен из строки model (VkService или VkAccount). Обновление — под блокировкой строки: после refresh старый токен
    перестаёт работать, а веб, воркер и автопауза не должны обновлять одновременно. keys(row) → (client_id, secret, who)."""
    with get_session() as s:
        row = s.get(model, row_id, with_for_update=True)
        if row is None:
            raise AccessLost("Кабинет VK Рекламы отключён от сервиса.")
        if not force and row.access_token_enc and row.token_expires_at and _aware(row.token_expires_at) - utcnow() > EARLY:
            return decrypt(row.access_token_enc)
        cid, secret, who = keys(row)
        t = None
        if row.refresh_token_enc:
            try:
                t = await _token({"grant_type": "refresh_token", "refresh_token": decrypt(row.refresh_token_enc),
                                  "client_id": cid, "client_secret": secret}, who)
            except LimitReached:
                raise
            except UserError:
                t = None  # refresh_token мог устареть: VK удаляет неиспользуемые через месяц
        t = t or await _issue(cid, secret, who)
        _keep(row, t)
        s.commit()
        return t["access_token"]


async def token(force: bool = False) -> str:
    """Токен кабинета сервиса."""
    if not enabled():
        raise UserError("VK Реклама на этом сервере не настроена.")
    return await _fresh(VkService, 1, force, lambda _: (settings.vk_client_id, settings.vk_client_secret, SERVICE_KEYS))


def _own_keys(row: VkAccount) -> tuple[str, str, str]:
    if not (row.client_id and row.client_secret_enc):
        raise AccessLost("Кабинет VK Рекламы подключён не ключами API. Подключите его заново в настройках.")
    return row.client_id, decrypt(row.client_secret_enc), OWN_KEYS


async def own_token(acc_id: int, force: bool = False) -> str:
    """Токен кабинета владельца по его ключам."""
    return await _fresh(VkAccount, acc_id, force, _own_keys)


ORD = ("VK не создаёт объявления, пока в кабинете не заполнены реквизиты рекламодателя для маркировки. Заполните их "
       "в кабинете VK Рекламы в разделе «Реквизиты и документы» (у физлица — ФИО и ИНН) и сохраните ещё раз.")


class NotFound(UserError):
    pass


def codes(body) -> list[str]:
    """Все коды ошибок ответа, включая вложенные по полям: {"error": {"fields": {"banners": {"items": [...]}}}}."""
    if isinstance(body, dict):
        return ([body["code"]] if isinstance(body.get("code"), str) else []) + [c for v in body.values() for c in codes(v)]
    if isinstance(body, list):
        return [c for v in body for c in codes(v)]
    return []


async def call(method: str, path: str, sudo: "str | Own | None" = None, params: dict | None = None,
               json: dict | None = None, files: dict | None = None):
    """Запрос к API. sudo — кабинет владельца: username (доступ кабинету сервиса, запрос с ?sudo=) или Own (свои ключи
    владельца, запрос его токеном). Без sudo — от имени кабинета сервиса."""
    own = sudo if isinstance(sudo, Own) else None
    get = (lambda force=False: own_token(own.acc_id, force)) if own else token
    params = {**(params or {}), **({"sudo": sudo} if sudo and not own else {})}
    kw = {"files": files} if files else {"json": json}
    resp = await _send(method, path, await get(), params=params, **kw)
    if resp.status_code == 401:  # токен отозван раньше срока — один раз берём новый
        resp = await _send(method, path, await get(force=True), params=params, **kw)
    body = _body(resp)
    code = _code(body)
    if resp.status_code == 403 and code in ("sudo_access_denied", "sudo_unknown_user"):
        raise AccessLost("Кабинет VK Рекламы больше не даёт доступ сервису. Выдайте доступ заново.")
    if resp.status_code >= 400:
        found = codes(body)
        log.warning("%s %s: HTTP %s %s", method, path, resp.status_code, ",".join(dict.fromkeys(found)) or code)
        if "ord_data_required" in found:
            raise UserError(ORD)
        if resp.status_code == 404:
            raise NotFound("Не нашли это в кабинете VK Рекламы: его могли удалить.")
        raise UserError(f"VK Реклама ответила ошибкой ({code or resp.status_code}). Попробуйте ещё раз.")
    return body


async def service_cabinet() -> str:
    """ID кабинета сервиса: берём у VK по своему токену, в настройках его нет."""
    with get_session() as s:
        cached = s.get(VkService, 1).cabinet_id
    if cached:
        return cached
    cabinet = str((await call("GET", "/api/v2/user.json", params={"fields": "id"}))["id"])
    with get_session() as s:
        s.get(VkService, 1).cabinet_id = cabinet
        s.commit()
    return cabinet


async def grants() -> dict[str, dict]:
    """Принятые доступы к кабинету сервиса: ID кабинета владельца → запись user/access.json."""
    items = (await call("GET", "/api/v2/user/access.json")).get("items") or []
    return {str(i["user"]["id"]): i for i in items if (i.get("user") or {}).get("id")}


def _name(u: dict) -> str:
    return " ".join(x for x in (u.get("firstname"), u.get("lastname")) if x) or f"№ {u['id']}"


async def _found(acc: VkAccount, grant: dict) -> None:
    """Кабинет появился в доступах: проверяем, что sudo ведёт именно в него, и сообщаем владельцу."""
    rights = grant.get("sudo_type") or []
    username = grant["user"].get("username")
    info = await call("GET", "/api/v2/user.json", sudo=username, params={"fields": "id,firstname,lastname"})
    if str(info.get("id")) != acc.external_id:
        log.error("vk: sudo %s привёл в кабинет %s вместо %s", username, info.get("id"), acc.external_id)
        return
    status = "connected" if FULL in rights else "limited"
    with get_session() as s:
        row = s.get(VkAccount, acc.id)
        if not row or row.status == status:
            return
        row.status, row.username, row.rights = status, username, ",".join(rights)
        row.name = (grant.get("cabinet_name") or _name(info))[:255]
        row.connected_at = utcnow() if status == "connected" else None
        s.commit()
    log.info("vk: кабинет %s пользователя %s — %s", acc.external_id, acc.user_id, status)
    if status == "connected":
        await telegram.send(acc.user_id, f"Кабинет VK Рекламы № {acc.external_id} подключён к сервису.")
    else:
        await telegram.send(acc.user_id, f"Доступ к кабинету VK Рекламы № {acc.external_id} выдан не полностью. "
                                         f"Выдайте полный доступ (кампании и финансы): {ACCESS_URL}")


async def _remind(acc: VkAccount) -> None:
    cabinet = await service_cabinet()
    await telegram.admin(f"VK Реклама: доступ кабинета № {acc.external_id} ждёт уже {REMIND.days} дня. "
                         f"Примите его под кабинетом сервиса № {cabinet}: {ACCESS_URL}",
                         [("Приглашения нет", _missing_url(acc))])
    await telegram.send(acc.user_id, f"Сервис пока не видит доступа к кабинету VK № {acc.external_id}. Проверьте ID и "
                                     f"что доступ выдан через «Выдать доступ → Другому кабинету» кабинету № {cabinet}.")
    with get_session() as s:
        s.get(VkAccount, acc.id).reminded_at = utcnow()
        s.commit()


async def tick() -> None:
    """Шаг фоновой проверки (раз в минуту из app/jobs.py). Без ожидающих и подключённых кабинетов в VK не ходит."""
    if not enabled():
        return
    with get_session() as s:
        accounts = list(s.scalars(select(VkAccount)))
    accounts = [a for a in accounts if not a.client_id]  # по своим ключам — не через доступы кабинета сервиса
    waiting = [a for a in accounts if a.status in ("pending", "limited", "missing")]  # missing: вдруг выдаст без кнопки
    hourly = time.monotonic() - _checked["at"] >= RECHECK
    watched = [a for a in accounts if a.status in ("connected", "lost")] if hourly else []
    if not waiting and not watched:
        return
    found = await grants()
    if hourly:
        _checked["at"] = time.monotonic()
    for acc in waiting + watched:
        grant = found.get(acc.external_id)
        if grant:
            await _found(acc, grant)
        elif acc.status == "connected":
            with get_session() as s:
                s.get(VkAccount, acc.id).status = "lost"
                s.commit()
            log.info("vk: кабинет %s отозвал доступ", acc.external_id)
            await telegram.send(acc.user_id, f"Кабинет VK Рекламы № {acc.external_id} отозвал доступ у сервиса. "
                                             f"Выдайте доступ заново: {ACCESS_URL}")
        elif acc.status == "pending" and not acc.reminded_at and utcnow() - _aware(acc.requested_at) > REMIND:
            await _remind(acc)


def conn(acc: VkAccount) -> "str | Own":
    """Чем адресовать кабинет владельца в call()."""
    return Own(acc.id) if acc.client_id else acc.username


async def view(user_id: int) -> dict:
    """Что показать в настройках."""
    if not available():
        return {"off": True}
    out: dict = {"access_url": ACCESS_URL, "grant": enabled(), "own": own_keys(), "keys_url": KEYS_URL}
    if enabled():
        try:
            out["service"] = await service_cabinet()
        except UserError as e:
            out["error"] = str(e)
    with get_session() as s:
        out["account"] = s.scalar(select(VkAccount).where(VkAccount.user_id == user_id))
    acc = out["account"]
    if acc and acc.status == "connected":
        try:
            info = await call("GET", "/api/v2/user.json", sudo=conn(acc), params={"fields": "id,account"})
            out["balance"] = (info.get("account") or {}).get("balance")
            out["type"] = {"physical": "физлицо", "juridical": "юрлицо или ИП"}.get((info.get("account") or {}).get("type"))
        except UserError as e:
            out["error"] = str(e)
    return out


@router.post("/account/vk")
async def requested(request: Request):
    """Владелец сообщил, что выдал доступ: запоминаем ID его кабинета и просим администратора принять доступ."""
    me = current_user(request)
    if not me:
        return RedirectResponse("/", status_code=303)
    if not enabled():
        return error_page(request, "VK Реклама не подключена", "VK Реклама на этом сервере не настроена.")
    cabinet = ((await read_form(request)).get("cabinet_id") or [""])[0].strip().lstrip("№").strip()
    if not cabinet.isdigit() or len(cabinet) > 20:
        return error_page(request, "VK Реклама не подключена",
                          "Укажите ID своего кабинета VK Рекламы — число из «Настройки → Общие» в кабинете VK.")
    try:
        service = await service_cabinet()
    except UserError as e:
        return error_page(request, "VK Реклама не подключена", str(e))
    if cabinet == service:
        return error_page(request, "VK Реклама не подключена",
                          "Это ID кабинета сервиса. Укажите ID своего кабинета из «Настройки → Общие» в VK Рекламе.")
    with get_session() as s:
        if _taken(s, cabinet, me.id):
            return error_page(request, "Кабинет VK Рекламы уже подключён другим пользователем сервиса", TAKEN, status=409)
        acc = s.scalar(select(VkAccount).where(VkAccount.user_id == me.id)) or VkAccount(user_id=me.id)
        if acc.external_id == cabinet and acc.status == "connected":
            return RedirectResponse("/account", status_code=303)
        acc.external_id, acc.status, acc.username, acc.rights, acc.name = cabinet, "pending", None, None, None
        acc.requested_at, acc.reminded_at, acc.connected_at = utcnow(), None, None
        _forget_keys(acc)
        s.add(acc)
        s.commit()
        login = s.get(User, me.id).login
    log.info("user %s: выдал доступ кабинету сервиса из кабинета vk %s", me.id, cabinet)
    await telegram.admin(f"VK Реклама: {login} выдал доступ кабинету сервиса из кабинета № {cabinet}. "
                         f"Примите доступ под кабинетом сервиса № {service}: {ACCESS_URL}\n"
                         f"Если приглашения от этого кабинета нет — нажмите «Приглашения нет», владелец получит подсказку.",
                         [("Приглашения нет", _missing_url(acc))])
    try:
        await tick()  # доступ могли принять раньше, чем владелец нажал кнопку
    except UserError as e:
        log.warning("vk tick: %s", e)
    return RedirectResponse("/account", status_code=303)


def _forget_keys(acc: VkAccount) -> None:
    acc.client_id = acc.client_secret_enc = acc.access_token_enc = acc.refresh_token_enc = None
    acc.token_expires_at = None


def _taken(s, cabinet: str, user_id: int) -> bool:
    return bool(s.scalar(select(VkAccount).where(VkAccount.external_id == cabinet, VkAccount.user_id != user_id)))


TAKEN = ("Один кабинет может управляться только из одной учётной записи, иначе бюджеты будут конфликтовать. "
         "Войдите под той учётной записью или попросите её владельца отключить кабинет.")


@router.post("/account/vk/keys")
async def keys(request: Request):
    """Подключение своими ключами API кабинета. Ключи проверяются сразу: получаем токен и читаем кабинет. Пустой секрет —
    оставить сохранённый (только для того же Client ID): так проверяют подключение заново, не вводя секрет."""
    me = current_user(request)
    if not me:
        return RedirectResponse("/", status_code=303)
    title = "VK Реклама не подключена"
    if not own_keys():
        return error_page(request, title, "Подключение своими ключами на этом сервере выключено.")
    form = await read_form(request)
    cid = (form.get("client_id") or [""])[0].strip()
    secret = (form.get("client_secret") or [""])[0].strip()
    if not cid or len(cid) > 255 or any(c.isspace() for c in cid) or len(secret) > 1000:
        return error_page(request, title, "Укажите Client ID из блока «Доступ к API» в «Настройки → Общие» кабинета VK Рекламы.")
    with get_session() as s:
        acc = s.scalar(select(VkAccount).where(VkAccount.user_id == me.id))
        stored = decrypt(acc.client_secret_enc) if acc and acc.client_id == cid and acc.client_secret_enc else None
        acc_id = acc.id if acc else None
    if not (secret or stored):
        return error_page(request, title, "Укажите Client secret — он в VK там же, рядом с Client ID.")
    fields = {"fields": "id,firstname,lastname,account"}
    t = None
    try:
        if secret:  # новые ключи — новый токен
            t = await _issue(cid, secret, OWN_KEYS)
            resp = await _send("GET", "/api/v2/user.json", t["access_token"], params=fields)
            info = _body(resp)
            if resp.status_code != 200:
                raise UserError(f"VK Реклама не показала кабинет по этим ключам ({_code(info) or resp.status_code}).")
        else:  # проверка сохранённых — сохранённым токеном, не занимая новый слот (их у ключей пять)
            info = await call("GET", "/api/v2/user.json", sudo=Own(acc_id), params=fields)
        if not info.get("id"):
            raise UserError("VK Реклама не показала кабинет по этим ключам.")
        cabinet = str(info["id"])
        if enabled() and cabinet == await service_cabinet():
            raise UserError("Это ключи кабинета сервиса. Укажите ключи своего кабинета VK Рекламы.")
    except UserError as e:
        log.info("user %s: ключи vk не подошли: %s", me.id, e)
        return error_page(request, title, str(e))
    with get_session() as s:
        if _taken(s, cabinet, me.id):
            return error_page(request, "Кабинет VK Рекламы уже подключён другим пользователем сервиса", TAKEN, status=409)
        acc = s.scalar(select(VkAccount).where(VkAccount.user_id == me.id)) or VkAccount(user_id=me.id)
        acc.external_id, acc.status, acc.username, acc.rights = cabinet, "connected", None, None
        acc.name = _name(info)[:255]
        acc.requested_at, acc.reminded_at, acc.connected_at = utcnow(), None, utcnow()
        if t:
            acc.client_id, acc.client_secret_enc = cid, encrypt(secret)
            acc.refresh_token_enc = None
            _keep(acc, t)
        s.add(acc)
        s.commit()
    log.info("user %s: кабинет vk %s подключён своими ключами", me.id, cabinet)
    return RedirectResponse("/account#vk", status_code=303)


@router.post("/account/vk/disconnect")
def disconnect(request: Request):
    """Сервис забывает кабинет. Сам доступ в VK владелец удаляет у себя: ads.vk.ru/hq/settings/access."""
    me = current_user(request)
    if me:
        with get_session() as s:
            s.execute(delete(VkAccount).where(VkAccount.user_id == me.id))
            s.commit()
    return RedirectResponse("/account", status_code=303)


def _sign(acc: VkAccount) -> str:
    """Подпись ссылки «Приглашения нет»: только для этой заявки — после повторного «Я выдал доступ» старая не действует."""
    msg = f"vk-missing:{acc.id}:{acc.external_id}:{_aware(acc.requested_at).isoformat()}".encode()
    return hmac.new(settings.session_secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def _missing_url(acc: VkAccount) -> str:
    base = urlsplit(settings.yandex_redirect_uri)
    return f"{base.scheme}://{base.netloc}/vk/missing/{acc.id}?t={_sign(acc)}"


def _signed(acc_id: int, t: str) -> VkAccount | None:
    with get_session() as s:
        acc = s.get(VkAccount, acc_id)
    return acc if acc and t and hmac.compare_digest(_sign(acc), t) else None


@router.get("/vk/missing/{acc_id}", response_class=HTMLResponse)
def missing_page(request: Request, acc_id: int, t: str = ""):
    """Страница из кнопки в Telegram администратора. Ссылку открывают без входа, поэтому действие — только по подписи
    и только после подтверждения (GET ничего не меняет: ссылку может открыть и предпросмотр)."""
    acc = _signed(acc_id, t)
    if not acc:
        return error_page(request, "Ссылка устарела", "Владелец уже отправил заявку заново или отключил кабинет — "
                                                       "смотрите последнее сообщение о нём.", status=404)
    return render(request, "vk_missing.html", acc=acc, t=t, access_url=ACCESS_URL, user=current_user(request))


@router.post("/vk/missing/{acc_id}")
async def missing(request: Request, acc_id: int):
    """Администратор не нашёл приглашения: просим владельца проверить ID и выдать доступ ещё раз."""
    t = ((await read_form(request)).get("t") or [""])[0]
    acc = _signed(acc_id, t)
    if not acc:
        return error_page(request, "Ссылка устарела", "Владелец уже отправил заявку заново или отключил кабинет.", status=404)
    if acc.status == "pending":
        with get_session() as s:
            s.get(VkAccount, acc.id).status = "missing"
            s.commit()
        log.info("vk: приглашения от кабинета %s нет", acc.external_id)
        cabinet = await service_cabinet()
        await telegram.send(acc.user_id, f"Приглашение от кабинета VK Рекламы № {acc.external_id} не пришло. Проверьте ID и "
                                         f"выдайте доступ «Другому кабинету» кабинету № {cabinet} ({ACCESS_URL}), "
                                         f"затем снова нажмите «Я выдал доступ» в настройках сервиса.")
    return render(request, "vk_missing.html", acc=_signed(acc_id, t), t=t, access_url=ACCESS_URL, user=current_user(request))
