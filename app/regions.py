"""Города из описания → регионы. Сначала справочник Вордстата; мелких городов в нём нет, их ищем в справочнике Директа."""

import asyncio

from app import direct, wordstat
from app.errors import UserError

ALL = "Вся Россия"
ASK = "Укажите города показа через запятую или отметьте «Показывать по всей России»: без этого реклама пошла бы на всю страну."

_geo: dict[int, dict] = {}
_lock = asyncio.Lock()


async def _directory(token: str) -> dict[int, dict]:
    async with _lock:
        if not _geo:
            found = (await direct.call(token, "dictionaries", "get", {"DictionaryNames": ["GeoRegions"]}))["GeoRegions"]
            _geo.update({r["GeoRegionId"]: {"name": _norm(r["GeoRegionName"]), "type": r["GeoRegionType"],
                                            "parent": r["ParentId"]} for r in found})
    return _geo


def _norm(name: str) -> str:
    return name.strip().lower().replace("ё", "е")


def _parents(geo: dict[int, dict], rid: int) -> list[int]:
    """Регионы, внутри которых лежит этот, от ближнего к дальнему."""
    out: list[int] = []
    while (rid := (geo.get(rid) or {}).get("parent")) and rid not in out:
        out.append(rid)
    return out


def _subject(geo: dict[int, dict], rid: int) -> set[int]:
    return {r for r in [rid, *_parents(geo, rid)] if (geo.get(r) or {}).get("type") == "Federation subject"}


def pick(geo: dict[int, dict], name: str, near: list[int]) -> int | None:
    """Один регион по названию. Из тёзок берём того, кто в той же области, что и остальные города, иначе город, а не село."""
    found = [r for r, g in geo.items() if g["name"] == _norm(name)]
    areas = set().union(*(_subject(geo, r) for r in near)) if near else set()
    for part in ([r for r in found if _subject(geo, r) & areas], found):
        towns = [r for r in part if geo[r]["type"] == "City"]
        if len(part) == 1 or len(towns) == 1:
            return (part if len(part) == 1 else towns)[0]
    return None


def named(cities: str) -> bool:
    return any(c.strip() for c in cities.split(","))


def everywhere(cities: str) -> bool:
    return _norm(cities) in ("россия", _norm(ALL))


async def resolve(cities: str, token: str | None) -> tuple[list[str], list[str]]:
    """(регионы показа, регионы для частот Вордстата). Если город не нашёлся, показывать рекламу некуда: останавливаемся."""
    if not named(cities):
        raise UserError(ASK)
    known, unknown = await wordstat.region_ids(cities)
    if not unknown:
        return known, known
    if not token:
        raise UserError(f"Не удалось определить город: {', '.join(unknown)}. Проверьте название или подключите кабинет Директа: "
                        "в его справочнике есть небольшие города.")
    geo = await _directory(token)
    show, lost = [int(r) for r in known], []
    for name in unknown:
        rid = pick(geo, name, show)
        lost.append(name) if rid is None else show.append(rid)
    if lost:
        raise UserError(f"Не удалось определить город: {', '.join(lost)}. Проверьте название, укажите регион или уберите из списка.")
    show = [r for r in dict.fromkeys(show) if not set(_parents(geo, r)) & set(show)]  # район внутри выбранного города
    if known:
        return [str(r) for r in show], known
    tree = wordstat.all_ids((await wordstat.tree()))
    near = [next((str(p) for p in _parents(geo, r) if str(p) in tree), None) for r in show]
    return [str(r) for r in show], list(dict.fromkeys(r for r in near if r))
