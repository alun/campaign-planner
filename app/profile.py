"""Профиль бизнеса по сайту. Что не подтверждено цитатой с сайта, помечается предположением (договор, п. 2.2)."""

import re

from app import llm

SECTIONS = {
    "name": "Название",
    "activity": "Чем занимается",
    "services": "Услуги и товары",
    "geography": "Где работает",
    "contacts": "Адрес, телефон, часы работы",
    "audience": "Кто ваши клиенты",
    "advantages": "Преимущества",
    "offers": "Акции и спецпредложения",
    "goals": "Чего ждём от рекламы",
}
_ITEM = llm.obj(value=llm.STR, basis={"type": "string", "enum": ["site", "assumption"]}, quote=llm.STR)
SCHEMA = llm.obj(city=llm.STR, foreign_names=llm.arr(llm.STR), **{k: llm.arr(_ITEM) for k in SECTIONS})


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[\s\u00a0\u202f]+", " ", s).lower().replace("ё", "е").split())


def digits(s: str) -> set[str]:
    return set(re.findall(r"\d+", re.sub(r"(?<=\d)[\s\u00a0\u202f](?=\d{3}(?!\d))", "", s)))


def verify(profile: dict, site_text: str) -> dict:
    """Модель могла ошибиться: цитата должна быть на сайте, а числа пункта — в цитате."""
    text = _norm(site_text)
    for key in SECTIONS:
        for item in profile[key]:
            quote = _norm(item["quote"])
            confirmed = bool(quote) and quote in text and digits(item["value"]) <= digits(item["quote"])
            if item["basis"] == "site" and not confirmed:
                item["basis"], item["quote"] = "assumption", ""
    return profile


async def build(site_text: str, pages: list[dict] | None = None, model: str | None = None) -> llm.Result:
    result = await llm.ask("profile", site_text, SCHEMA, model)
    verify(result.data, site_text)
    result.data["pages"] = pages or []
    return result


def empty() -> dict:
    return {"city": "", "foreign_names": [], "pages": [], **{k: [] for k in SECTIONS}}


def from_form(form: dict[str, list[str]], old: dict) -> dict:
    """Владелец проверил профиль: пункты без правок с подтверждением сайта остаются, прочее подтверждает он сам."""
    new = {"city": (form.get("city") or [""])[0].strip()[:100],
           "foreign_names": old.get("foreign_names", []), "pages": old.get("pages", [])}
    for key in SECTIONS:
        known = {i["value"]: i for i in old.get(key, [])}
        new[key] = []
        for line in (form.get(key) or [""])[0].splitlines()[:40]:
            line = line.strip()[:300]
            if not line:
                continue
            prev = known.get(line)
            new[key].append(prev if prev and prev["basis"] == "site" else {"value": line, "basis": "owner", "quote": ""})
    return new


def as_text(profile: dict) -> str:
    lines = [f"Город: {profile['city']}"]
    for key, title in SECTIONS.items():
        lines += [f"{title}: {i['value']}" for i in profile.get(key, [])]
    return "\n".join(lines)
