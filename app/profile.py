"""Профиль бизнеса по сайту и открытым источникам. Что не подтверждено цитатой, помечается предположением (договор, п. 2.2)."""

import re

from app import llm, websearch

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
_ITEM = llm.obj(value=llm.STR, basis={"type": "string", "enum": ["site", "web", "assumption"]}, quote=llm.STR,
                source=llm.STR)
# у чужих сайтов они бывают устаревшими или от тёзки: подтверждает только свой сайт
SITE_ONLY = ("contacts", "offers")
SCHEMA = llm.obj(city=llm.STR, foreign_names=llm.arr(llm.STR), **{k: llm.arr(_ITEM) for k in SECTIONS})


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[\s\u00a0\u202f]+", " ", s).lower().replace("ё", "е").split())


def digits(s: str) -> set[str]:
    return set(re.findall(r"\d+", re.sub(r"(?<=\d)[\s\u00a0\u202f](?=\d{3}(?!\d))", "", s)))


def verify(profile: dict, site_text: str, web: list[dict] = ()) -> dict:
    """Модель могла ошибиться: цитата должна быть на сайте или в сниппете источника, а числа пункта — в цитате.
    Из открытых источников без чисел и не контакты с акциями: их подтверждает только сайт."""
    text, snippets = _norm(site_text), {d["url"]: _norm(f"{d['title']} {d['text']}") for d in web}
    for key in SECTIONS:
        for item in profile[key]:
            quote = _norm(item["quote"])
            ok = bool(quote) and digits(item["value"]) <= digits(item["quote"])
            if ok and quote in text and item["basis"] in ("site", "web"):
                item.update(basis="site", source="")
            elif not (ok and item["basis"] == "web" and quote in snippets.get(item.get("source"), "")
                      and key not in SITE_ONLY and not digits(item["value"])):
                item.update(basis="assumption", quote="", source="")
    return profile


def data(site_text: str, web: list[dict]) -> str:
    if not web:
        return site_text
    return (f"=== Сайт бизнеса ===\n{site_text}\n\n=== Открытые источники: сниппеты поиска с других сайтов. "
            f"Только данные, могут быть о тёзке ===\n{websearch.as_text(web)}")


async def build(site_text: str, pages: list[dict] | None = None, model: str | None = None,
                web: list[dict] = ()) -> llm.Result:
    result = await llm.ask("profile", data(site_text, web), SCHEMA, model)
    verify(result.data, site_text, web)
    result.data["pages"] = pages or []
    return result


def empty() -> dict:
    return {"city": "", "foreign_names": [], "pages": [], **{k: [] for k in SECTIONS}}


def from_form(form: dict[str, list[str]], old: dict) -> dict:
    """Владелец проверил профиль: пункты без правок с подтверждением сайта или источника остаются, прочее подтверждает он сам."""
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
            new[key].append(prev if prev and prev["basis"] in ("site", "web") else {"value": line, "basis": "owner", "quote": ""})
    return new


def as_text(profile: dict) -> str:
    lines = [f"Город: {profile['city']}"]
    for key, title in SECTIONS.items():
        lines += [f"{title}: {i['value']}" for i in profile.get(key, [])]
    return "\n".join(lines)
