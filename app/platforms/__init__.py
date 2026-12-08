"""Площадки: Директ и VK Реклама за одним набором операций (specs/vk-ads.md, раздел 9, Т-2).

Модуль площадки (`app/platforms/direct.py`, позже `vk.py`) даёт одинаковые функции; вызывающий код — план, запуск,
автопауза — выбирает модуль по `plans.platform` и не знает, с какой площадкой работает.

Первый аргумент операций — `conn`, доступ к кабинету: у Директа это токен владельца, у VK — `username` для `?sudo=`.
Получают его из записи кабинета: `pf.conn(pf.account(user_id))`.

Статус кампании у всех площадок в словаре Директа: `Status` — DRAFT | MODERATION | ACCEPTED | REJECTED,
`State` — ON | OFF | SUSPENDED | ENDED | ARCHIVED; `StatusClarification` — пояснение площадки.
"""

from types import ModuleType

from app.platforms import direct, vk

DIRECT, VK = "yandex_direct", "vk_ads"
_ALL: dict[str, ModuleType] = {DIRECT: direct, VK: vk}


def get(name: str | None) -> ModuleType:
    """Модуль площадки. План без площадки — из Директа: так было до появления поля."""
    return _ALL[name or DIRECT]


def of(plan) -> ModuleType:
    return get(getattr(plan, "platform", None))
