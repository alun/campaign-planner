"""Яндекс Директ за общим интерфейсом площадки (app/platforms/__init__.py). Сами запросы — в app/direct.py,
app/reports.py, app/marking.py; здесь — шаги владельца поверх них, которые раньше жили в app/launch.py."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import direct, forecast, images, marking, reports, yandex
from app.crypto import decrypt
from app.db import AdAccount, get_session
from app.errors import UserError

NAME = "yandex_direct"
TITLE = "Директ"
WHERE = "в Директе"  # «… на паузу в Директе»
AGAIN = direct.AGAIN
SMALL_WIDE = False  # 16:9 только из картинки от 1080×607: растянутую Директ примет, но выглядит она плохо
NotFound = direct.NotFound


def today():
    return datetime.now(timezone(timedelta(hours=3))).date()


def account(user_id: int) -> AdAccount | None:
    with get_session() as s:
        return s.scalar(select(AdAccount).where(AdAccount.user_id == user_id))


def conn(acc: AdAccount) -> str:
    return decrypt(acc.access_token_enc)


# --- деньги

def limit(budget: int, with_vat: bool = False) -> int:
    """Сколько записать в кабинет, чтобы не выйти за утверждённую сумму."""
    return direct.limit(budget, with_vat)


def least(days: int, with_vat: bool = False) -> int:
    """Наименьшая утверждённая сумма (с запасом), которую площадка примет на этот срок."""
    return int(-(-forecast.MIN_PER_DAY * days * direct.vat(with_vat) // direct.RESERVE))


def fits(budget: int, days: int, with_vat: bool = False) -> bool:
    return limit(budget, with_vat) >= forecast.MIN_PER_DAY * days


# --- сохранение и сверка

async def _counter(token: str, url: str) -> int | None:
    try:
        found = [c for c in await yandex.metrika_counters(token) if direct.host(c.get("site") or "") == direct.host(url)]
    except Exception:
        raise UserError("Метрика не ответила, поэтому счётчик не подключить. Попробуйте ещё раз.")
    return found[0]["id"] if len(found) == 1 else None


async def spec(token: str, plan: dict, b, marker: str, form: dict, pics: list) -> dict:
    """Утверждённая версия кампании из плана; pics — выбранные готовые картинки."""
    s = direct.spec(plan, b.url, b.keywords, marker, await _counter(token, b.url),
                    networks=(form.get("networks") or ["yes"])[0] != "no")
    s["groups"] = [{**g, "images": [i.id for i in images.for_group(pics, n)]} for n, g in enumerate(s["groups"])]
    return s


async def save(token: str, s: dict, on_campaign, images=None, on_images=None) -> list[str]:
    return await direct.save(token, s, on_campaign, images, on_images)


async def check(token: str, cid: int, s: dict, geo: dict | None = None) -> list[str]:
    return await direct.check(token, cid, s, geo)


# --- состояние

async def status(token: str, cid: int) -> dict:
    return await direct.status(token, cid)


async def statuses(token: str, cids: list[int]) -> dict[int, dict]:
    return await direct.statuses(token, cids)


async def ad_statuses(token: str, cid: int) -> list[dict]:
    return await direct.ad_statuses(token, cid)


def label(c: dict) -> str:
    return yandex.campaign_label(c)


async def marking_read(token: str) -> dict | None:
    return await marking.read(token)


async def spent(token: str, cid: int) -> float:
    """Расход без НДС, как деньги кабинета."""
    return await reports.spent(token, cid)


def metrika_token(user_id: int) -> str | None:
    """Токен кабинета Директа выдан и на Метрику."""
    acc = account(user_id)
    return conn(acc) if acc else None


async def stats(token: str, cid: int, s: dict, keep: set[str], goals: list[int], metrika: str | None = None) -> dict:
    """Цели Метрики Директ отдаёт в своих отчётах сам, отдельный токен Метрики не нужен."""
    return await reports.stats(token, cid, s, keep, goals)


# --- действия владельца

async def _same(token: str, cid: int, s: dict) -> None:
    wrong = await check(token, cid, s)
    if wrong:
        raise UserError("В кабинете отличается от утверждённого: " + "; ".join(wrong) + ". Верните как было или создайте новый план.")


async def moderate(token: str, cid: int, s: dict) -> str:
    if s["start"] <= today().isoformat():
        raise UserError("Дата начала прошла или сегодня, поэтому показы могли бы пойти сразу после модерации. Создайте новый план.")
    if not await marking.read(token):
        raise UserError(marking.MISSING)
    await _same(token, cid, s)
    drafts = await direct.draft_ads(token, cid)
    if drafts:
        await direct.moderate(token, drafts)
    # черновик на паузу не ставится, поэтому пауза сразу после отправки; дата начала в будущем даёт запас времени
    await direct.switch(token, cid, "suspend")
    return f"объявлений отправлено: {len(drafts)}, кампания на паузе"


async def start(token: str, cid: int, s: dict) -> str:
    c = await direct.status(token, cid)
    if c["Status"] != "ACCEPTED":
        raise UserError(f"Запустить пока нельзя, статус кампании: {label(c)}.")
    if s["end"] < today().isoformat():
        raise UserError("Срок кампании закончился. Создайте новый план.")
    await _same(token, cid, s)
    await direct.switch(token, cid, "resume")
    return "показы разрешены"


async def suspend(token: str, cid: int) -> None:
    await direct.switch(token, cid, "suspend")


async def lower(token: str, cid: int, s: dict, approved: int, budget: int) -> dict:
    """Снижает лимит; возвращает изменённые поля утверждённой версии."""
    days = (datetime.fromisoformat(s["end"]) - datetime.fromisoformat(s["start"])).days + 1
    if not 0 < budget < approved:
        raise UserError(f"Новая сумма должна быть меньше {approved} ₽. Увеличить можно только новым планом.")
    with_vat = s.get("with_vat", False)
    if not fits(budget, days, with_vat):
        raise UserError(f"Директ не примет меньше {least(days, with_vat)} ₽ на {days} дн.")
    values = {"limit": limit(budget, with_vat), "approved": budget}
    await direct.set_limit(token, cid, {**s, **values})
    return values


async def rename(token: str, cid: int, name: str) -> None:
    await direct.rename(token, cid, name)


async def change(token: str, cid: int, old: dict, new: dict) -> None:
    """Минус-слова, предел цены клика, отключение объявлений."""
    await direct.change(token, cid, old, new)


async def balance(token: str) -> float | None:
    """Баланс кабинета перед запуском читаем только у VK; в Директе деньги на общем счёте — не проверяем."""
    return None
