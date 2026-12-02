"""Данные для маркировки рекламы: тип рекламодателя и ИНН в кабинете Директа (clients.get / clients.update, TinInfo).

Креативы в ЕРИР регистрирует и пометку «Реклама» ставит сам Директ. Сервис только проверяет, что данные рекламодателя
заполнены, и даёт заполнить их без захода в кабинет. Без них на модерацию не отправляем.
"""

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app import direct
from app.business import read_form
from app.crypto import decrypt
from app.db import AdAccount, get_session
from app.errors import UserError
from app.web import current_user, error_page

router = APIRouter()
TYPES = {"PHYSICAL": "Физическое лицо", "INDIVIDUAL": "Индивидуальный предприниматель", "LEGAL": "Юридическое лицо",
         "FOREIGN_LEGAL": "Иностранное юридическое лицо", "FOREIGN_PHYSICAL": "Иностранное физическое лицо"}
MISSING = "В кабинете не заполнены данные рекламодателя для маркировки. Заполните их в «Настройках» сервиса."


async def read(token: str) -> dict | None:
    """{"type", "tin"} или None, если не заполнено."""
    c = (await direct.call(token, "clients", "get", {"FieldNames": ["ClientId"], "TinInfoFieldNames": ["TinType", "Tin"]}))["Clients"][0]
    info = c.get("TinInfo") or {}
    return {"type": info["TinType"], "tin": info["Tin"]} if info.get("TinType") and info.get("Tin") else None


def masked(tin: str) -> str:
    return "•" * max(len(tin) - 4, 0) + tin[-4:]


def _checksum(tin: str, weights: list[int]) -> int:
    return sum(int(d) * w for d, w in zip(tin, weights)) % 11 % 10


def problem(kind: str, tin: str) -> str | None:
    """Ошибка в данных или None. Контрольные цифры ИНН ловят опечатки."""
    if kind not in TYPES:
        return "Выберите, кто рекламодатель."
    if kind.startswith("FOREIGN"):
        return None if 1 <= len(tin) <= 64 else "Укажите номер налогоплательщика в стране регистрации."
    size = 10 if kind == "LEGAL" else 12
    if not (tin.isascii() and tin.isdigit() and len(tin) == size):
        return f"ИНН {'организации' if size == 10 else 'физического лица и ИП'} — {size} цифр."
    if size == 10:
        ok = _checksum(tin, [2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(tin[9])
    else:
        ok = (_checksum(tin, [7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(tin[10])
              and _checksum(tin, [3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(tin[11]))
    return None if ok else "В ИНН ошибка: не сходятся контрольные цифры."


async def save(token: str, kind: str, tin: str) -> None:
    if why := problem(kind, tin):
        raise UserError(why)
    result = await direct.call(token, "clients", "update", {"Clients": [{"TinInfo": {"TinType": kind, "Tin": tin}}]})
    errors = [e.get("Details") or e.get("Message") or "" for r in result.get("UpdateResults", []) for e in r.get("Errors") or []]
    if errors:
        raise UserError("Директ не принял: " + "; ".join(errors) + ".")
    if await read(token) != {"type": kind, "tin": tin}:
        raise UserError("Директ принял данные, но в кабинете они не изменились. Проверьте их в Директе: Настройки → Данные рекламодателя.")


@router.post("/account/marking")
async def submit(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    with get_session() as s:
        acc = s.scalar(select(AdAccount).where(AdAccount.user_id == user.id))
    if not acc:
        return RedirectResponse("/account", status_code=303)
    form = await read_form(request)
    try:
        await save(decrypt(acc.access_token_enc), (form.get("type") or [""])[0], (form.get("tin") or [""])[0].replace(" ", ""))
    except UserError as e:
        return error_page(request, "Данные для маркировки не сохранены", str(e))
    return RedirectResponse("/account", status_code=303)
