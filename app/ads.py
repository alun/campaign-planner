"""Объявления: тексты пишет модель, а факты, длину и запреты проверяет код."""

import re

from app import direct, keywords, llm, profile, site
from app.errors import UserError

TITLE, TEXT, CALLOUT = 56, 81, 25
MAX_WORD = 22
FACTS = ("name", "activity", "services", "geography", "contacts", "advantages", "offers")
MAX_ADS = 3  # больше трёх неархивных в группе Директ не принимает
ANGLES = {"query": "Ответ на запрос", "offer": "Цена или условие", "difference": "Отличие"}
AD = llm.obj(angle={"type": "string", "enum": list(ANGLES)}, title=llm.STR, text=llm.STR)
SCHEMA = llm.obj(groups=llm.arr(llm.obj(index=llm.INT, ads=llm.arr(AD), page=llm.INT)), callouts=llm.arr(llm.STR))
REVIEW = llm.obj(ads=llm.arr(llm.obj(index=llm.INT, ok={"type": "boolean"}, reason=llm.STR)))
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


def pair_problem(ad: dict, others: list[dict], known: str, foreign: list[str]) -> str | None:
    """Ошибки готового объявления: каждой строки, их сочетания и повторов в группе."""
    for line, limit in ((ad["title"], TITLE), (ad["text"], TEXT)):
        if why := problem(line, limit, known, foreign):
            return f"«{line}»: {why}"
    title, text = keywords.stems(ad["title"]), keywords.stems(ad["text"])
    if title and text and text <= title:
        return "текст только повторяет заголовок"
    if any(title == keywords.stems(o["title"]) or ad["text"].lower() == o["text"].lower() for o in others):
        return "повторяет другое объявление группы"
    return None


def _clean(line: str) -> str:
    return " ".join(line.split())


async def _review(known: str, kw: dict, ready: dict[int, list[dict]], urls: dict[int, str | None], model: str | None) -> dict[int, str]:
    """Вторая пара глаз: модель не видит, кто и зачем писал объявления. Возвращает причины отказа по номерам."""
    numbered = [(n, ad) for n, items in ready.items() for ad in items]
    if not numbered:
        return {}
    listing, at = "", -1
    for i, (n, ad) in enumerate(numbered):
        if n != at:
            at = n
            listing += (f"\nГруппа «{kw['groups'][n]['name']}», запросы: "
                        + ", ".join(p["phrase"] for p in kw["groups"][n]["phrases"][:12])
                        + f"\nСтраница: {urls.get(n) or 'главная'}\n")
        listing += f"{i}. {ad['title']} | {ad['text']}\n"
    answer = (await llm.ask("review", f"Факты:\n{known}\n{listing}", REVIEW, model)).data
    return {r["index"]: r["reason"] or "не прошло проверку" for r in answer["ads"]
            if not r["ok"] and 0 <= r["index"] < len(numbered)}


async def write(prof: dict, kw: dict, model: str | None = None) -> dict:
    known, foreign = facts(prof), prof.get("foreign_names", []) + kw.get("brands", [])
    audience = "\n".join(i["value"] for i in prof["audience"])
    done: dict[int, list[dict]] = {n: [] for n in range(len(kw["groups"]))}
    callouts: list[str] = []
    pages, urls = prof.get("pages", []), {}
    listed = "\n".join(f"{n}. {p['label']} — {p['url']}" for n, p in enumerate(pages)) or "нет"
    todo, notes = list(done), ""
    refused: set[tuple[str, str]] = set()  # отклонённое проверкой нельзя прислать второй раз без изменений
    for _ in range(2):  # вторая попытка — с объяснением, что отклонено
        listing = "\n".join(f"Группа {n}. {kw['groups'][n]['name']}: "
                            + ", ".join(p["phrase"] for p in kw["groups"][n]["phrases"][:12]) for n in todo)
        answer = (await llm.ask("ads", f"Факты:\n{known}\n\nПокупатели:\n{audience}\n\nСтраницы сайта:\n{listed}\n\n{listing}{notes}", SCHEMA, model)).data
        rejected, ready = [], {}
        for g in answer["groups"]:
            n = g["index"]
            if n not in todo:
                continue
            if n not in urls:  # модель выбирает из ссылок сайта; страница, которая не открылась, в рекламу не идёт
                url = pages[g["page"]]["url"] if 0 <= g.get("page", -1) < len(pages) else None
                urls[n] = url if url and await site.opens(url) else None
            for ad in g["ads"]:
                ad = {"angle": ad["angle"], "title": _clean(ad["title"]), "text": _clean(ad["text"])}
                taken = done[n] + ready.get(n, [])
                if len(taken) >= MAX_ADS:
                    break
                if (ad["title"], ad["text"]) in refused:
                    continue
                if why := pair_problem(ad, taken, known, foreign):
                    rejected.append(f"Группа {n}: {ad['title']} | {ad['text']} — {why}")
                else:
                    ready.setdefault(n, []).append(ad)
        bad = await _review(known, kw, ready, urls, model)
        for i, (n, ad) in enumerate((n, ad) for n, items in ready.items() for ad in items):
            if i in bad:
                refused.add((ad["title"], ad["text"]))
                rejected.append(f"Группа {n}: {ad['title']} | {ad['text']} — {bad[i]}")
            else:
                done[n].append(ad)
        if not callouts:
            callouts = [c for c in dict.fromkeys(map(_clean, answer["callouts"])) if not problem(c, CALLOUT, known, foreign)][:4]
        todo = [n for n in todo if len(done[n]) < MAX_ADS]
        if not todo:
            break
        kept = "\n".join(f"Группа {n}: {a['title']} | {a['text']}" for n in todo for a in done[n])
        notes = (f"\n\nУже приняты, не повторяй, допиши недостающие до трёх:\n{kept or 'нет'}"
                 "\n\nОтклонены, напиши другие:\n" + "\n".join(rejected[:40]))
    groups = [{"name": g["name"], "url": urls.get(n), "ads": done[n]} for n, g in enumerate(kw["groups"])]
    return {"groups": groups, "callouts": callouts}


def from_form(form: dict[str, list[str]], old: dict, base: str) -> tuple[dict, list[str]]:
    """Правки владельца. Числа и названия он подтверждает сам, поэтому проверяются только правила площадки."""
    def lines(name: str) -> list[str]:
        raw = (form.get(name) or [""])[0].splitlines()
        return list(dict.fromkeys(" ".join(x.split()) for x in raw if x.strip()))

    errors, groups = [], []
    for n, g in enumerate(old["groups"]):
        old_ads, new = direct.variants(g), []
        for k in range(MAX_ADS):
            title, text = (_clean((form.get(f"{x}{n}_{k}") or [""])[0]) for x in ("t", "x"))
            if not title and not text:  # пустая пара — объявление удалено
                continue
            ad = {"angle": old_ads[k].get("angle") if k < len(old_ads) else None, "title": title, "text": text}
            if why := pair_problem(ad, new, f"{title} {text}", []):
                errors.append(f"{g['name']}: {why}")
            new.append(ad)
        if not new:
            errors.append(f"{g['name']}: нужно хотя бы одно объявление")
        url = (form.get(f"u{n}") or [""])[0].strip() or None
        if url:
            try:
                url = site.normalize_url(url)
                if direct.host(url) != direct.host(base):
                    errors.append(f"{g['name']}: страница должна быть на вашем сайте {direct.host(base)}")
            except UserError as e:
                errors.append(f"{g['name']}: {e}")
        groups.append({"name": g["name"], "url": url, "ads": new})
    callouts = lines("callouts")
    errors += [f"«{x}»: {why}" for x in callouts if (why := problem(x, CALLOUT, x, []))]
    return {"groups": groups, "callouts": callouts}, errors
