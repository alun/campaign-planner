"""Объявления: тексты пишет модель, а факты, длину и запреты проверяет код."""

import re

from app import direct, keywords, llm, profile, site
from app.errors import UserError

TITLE, TEXT, CALLOUT = 56, 81, 25
MAX_WORD = 22
FACTS = ("name", "activity", "services", "geography", "contacts", "advantages", "offers")
SCHEMA = llm.obj(groups=llm.arr(llm.obj(index=llm.INT, titles=llm.arr(llm.STR), texts=llm.arr(llm.STR), page=llm.INT)),
                 callouts=llm.arr(llm.STR))
BOAST = re.compile(r"\b(лучш\w+|сам(ый|ая|ое|ые)|гарант\w+)\b|№\s*1\b|номер один", re.I)


def facts(prof: dict) -> str:
    """Только подтверждённое сайтом или владельцем."""
    return "\n".join(f"{profile.SECTIONS[k]}: {i['value']}" for k in FACTS for i in prof.get(k, []) if i["basis"] != "assumption")


def problem(line: str, limit: int, known: str, foreign: list[str]) -> str | None:
    """Почему строку нельзя показать в рекламе. None — всё в порядке."""
    if not line:
        return "пустая строка"
    if len(line) > limit:
        return f"длиннее {limit} символов"
    if any(len(w) > MAX_WORD for w in line.split()):
        return f"слово длиннее {MAX_WORD} символов"
    if re.search(r"\+?\d[\d\s()-]{8,}\d|https?:|www\.", line):
        return "телефон или ссылка в тексте запрещены"
    extra = profile.digits(line) - profile.digits(known)
    if extra:
        return f"числа нет в описании бизнеса: {', '.join(sorted(extra))}"
    if BOAST.search(line):
        return "превосходная степень или гарантия требуют подтверждения"
    if line.count("!") > 1 or re.search(r"\b[А-ЯЁ]{6,}\b", line) or re.search(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", line):
        return "лишние восклицательные знаки, капс или эмодзи"
    words = {keywords.stem(w) for w in keywords.WORD.findall(line.lower())}
    for name in foreign:
        parts = [keywords.stem(w) for w in keywords.WORD.findall(name.lower())]
        if parts and all(p in words for p in parts):
            return f"чужое название: {name}"
    return None


def _split(lines: list[str], limit: int, count: int, known: str, foreign: list[str]) -> tuple[list[str], list[str]]:
    good, bad = [], []
    for line in dict.fromkeys(" ".join(x.split()) for x in lines):
        why = problem(line, limit, known, foreign)
        if why:
            bad.append(f"«{line}» — {why}")
        elif len(good) < count:
            good.append(line)
    return good, bad


async def write(prof: dict, kw: dict, model: str | None = None) -> dict:
    known, foreign = facts(prof), prof.get("foreign_names", []) + kw.get("brands", [])
    audience = "\n".join(i["value"] for i in prof["audience"])
    result: dict[int, dict] = {}
    callouts: list[str] = []
    pages, chosen = prof.get("pages", []), {}
    listed = "\n".join(f"{n}. {p['label']} — {p['url']}" for n, p in enumerate(pages)) or "нет"
    todo, notes = list(range(len(kw["groups"]))), ""
    for _ in range(2):  # вторая попытка — с объяснением, что отклонено
        listing = "\n".join(f"Группа {n}. {kw['groups'][n]['name']}: "
                            + ", ".join(p["phrase"] for p in kw["groups"][n]["phrases"][:12]) for n in todo)
        answer = (await llm.ask("ads", f"Факты:\n{known}\n\nПокупатели:\n{audience}\n\nСтраницы сайта:\n{listed}\n\n{listing}{notes}", SCHEMA, model)).data
        rejected = []
        for g in answer["groups"]:
            if g["index"] in todo:
                titles, bad1 = _split(g["titles"], TITLE, 7, known, foreign)
                texts, bad2 = _split(g["texts"], TEXT, 3, known, foreign)
                old = result.get(g["index"], {"titles": [], "texts": []})
                result[g["index"]] = {"titles": list(dict.fromkeys(old["titles"] + titles))[:7],
                                      "texts": list(dict.fromkeys(old["texts"] + texts))[:3]}
                rejected += bad1 + bad2
                if 0 <= g.get("page", -1) < len(pages):
                    chosen.setdefault(g["index"], pages[g["page"]]["url"])
        if not callouts:
            callouts = _split(answer["callouts"], CALLOUT, 4, known, foreign)[0]
        todo = [n for n in todo if len(result.get(n, {}).get("titles", [])) < 3 or len(result.get(n, {}).get("texts", [])) < 2]
        if not todo:
            break
        notes = "\n\nЭти строки отклонены, напиши другие:\n" + "\n".join(rejected[:40])
    # модель выбирает из ссылок сайта; страница, которая не открылась, в рекламу не идёт
    alive = {u for u in set(chosen.values()) if await site.opens(u)}
    groups = [{"name": g["name"], "url": chosen[n] if chosen.get(n) in alive else None,
               **result.get(n, {"titles": [], "texts": []})} for n, g in enumerate(kw["groups"])]
    return {"groups": groups, "callouts": callouts}


def from_form(form: dict[str, list[str]], old: dict, base: str) -> tuple[dict, list[str]]:
    """Правки владельца. Числа и названия он подтверждает сам, поэтому проверяются только правила площадки."""
    def lines(name: str) -> list[str]:
        raw = (form.get(name) or [""])[0].splitlines()
        return list(dict.fromkeys(" ".join(x.split()) for x in raw if x.strip()))

    errors, groups = [], []
    for n, g in enumerate(old["groups"]):
        titles, texts = lines(f"t{n}"), lines(f"x{n}")
        for items, limit in ((titles, TITLE), (texts, TEXT)):
            errors += [f"«{x}»: {why}" for x in items if (why := problem(x, limit, x, []))]
        if not 1 <= len(titles) <= 7 or not 1 <= len(texts) <= 3:
            errors.append(f"{g['name']}: нужно от 1 до 7 заголовков и от 1 до 3 текстов")
        url = (form.get(f"u{n}") or [""])[0].strip() or None
        if url:
            try:
                url = site.normalize_url(url)
                if direct.host(url) != direct.host(base):
                    errors.append(f"{g['name']}: страница должна быть на вашем сайте {direct.host(base)}")
            except UserError as e:
                errors.append(f"{g['name']}: {e}")
        groups.append({"name": g["name"], "url": url, "titles": titles, "texts": texts})
    callouts = lines("callouts")
    errors += [f"«{x}»: {why}" for x in callouts if (why := problem(x, CALLOUT, x, []))]
    return {"groups": groups, "callouts": callouts}, errors
