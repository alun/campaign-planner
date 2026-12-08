"""Объявления: тексты пишет модель, а факты, длину и запреты проверяет код."""

import logging
import re
from urllib.parse import urldefrag

from app import direct, keywords, llm, profile, site, topics
from app.errors import UserError

log = logging.getLogger("shoutout.ads")
TITLE, TEXT, CALLOUT = 56, 81, 25
# длина заголовка и текста по площадкам; в VK объявление читают в ленте, а не в ответ на запрос (ВК-05)
LIMITS = {"yandex_direct": (TITLE, TEXT), "vk_ads": (40, 90)}
PROMPTS = {"yandex_direct": "ads", "vk_ads": "vk_ads"}
MAX_WORD = 22
LINK_TITLE, LINK_TEXT = 30, 60
LINKS, LINK_ROW, LINK_SUM = (4, 8), 4, 66  # от 4 до 8; 66 символов на каждые четыре заголовка
FACTS = ("name", "activity", "services", "geography", "contacts", "advantages", "offers")
MAX_ADS = 3  # больше трёх неархивных в группе Директ не принимает
ANGLES = {"query": "Ответ на запрос", "offer": "Цена или условие", "difference": "Отличие"}
AD = llm.obj(angle={"type": "string", "enum": list(ANGLES)}, title=llm.STR, text=llm.STR)
SCHEMA = llm.obj(groups=llm.arr(llm.obj(index=llm.INT, ads=llm.arr(AD), page=llm.INT)), callouts=llm.arr(llm.STR),
                 sitelinks=llm.arr(llm.obj(page=llm.INT, title=llm.STR, text=llm.STR)))
REVIEW = llm.obj(ads=llm.arr(llm.obj(index=llm.INT, ok={"type": "boolean"}, reason=llm.STR)))
BOAST = re.compile(r"\b((наи)?лучш\w+|крупнейш\w+|сам(ый|ая|ое|ые)|гарант\w+)\b|(№|\bномер)\s*1\b|номер один", re.I)
CAPS = re.compile(r"\b[А-ЯЁ]{4,}\b")
# капс разрешён только сокращениям и брендам
ABBR = {"ГОСТ", "ОСАГО", "КАСКО", "НДФЛ", "ЕГРН", "ЕГРЮЛ", "ЕГРИП", "СНИЛС", "ОГРН", "СПБГУ"}


def own_caps(prof: dict) -> set[str]:
    """Собственное название, которое бизнес пишет заглавными."""
    return {w for i in prof.get("name", []) for w in CAPS.findall(i["value"])}


def facts(prof: dict) -> str:
    """Только подтверждённое сайтом, открытым источником (без чисел и контактов, см. profile.verify) или владельцем."""
    return "\n".join(f"{profile.SECTIONS[k]}: {i['value']}" for k in FACTS for i in prof.get(k, []) if i["basis"] != "assumption")


def problem(line: str, limit: int, known: str, foreign: list[str], own: set[str] = frozenset()) -> str | None:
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
    if topic := topics.forbidden(line):
        return f"нельзя упоминать в рекламе: {topic}"
    if BOAST.search(line):
        return "превосходная степень или гарантия требуют подтверждения"
    if line.count("!") > 1 or set(CAPS.findall(line)) - ABBR - own or re.search(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", line):
        return "лишние восклицательные знаки, капс или эмодзи"
    words = {keywords.stem(w) for w in keywords.WORD.findall(line.lower())}
    for name in foreign:
        parts = [keywords.stem(w) for w in keywords.WORD.findall(name.lower())]
        if parts and all(p in words for p in parts):
            return f"чужое название: {name}"
    return None


def elsewhere(ad: dict, groups: list[list[dict]]) -> bool:
    """Такой же заголовок или текст уже есть в другой группе."""
    title = keywords.stems(ad["title"])
    return any((title and title == keywords.stems(o["title"])) or ad["text"].lower() == o["text"].lower() for g in groups for o in g)


def pair_problem(ad: dict, others: list[dict], known: str, foreign: list[str], own: set[str] = frozenset(),
                 limits: tuple[int, int] = (TITLE, TEXT)) -> str | None:
    """Ошибки готового объявления: каждой строки, их сочетания и повторов в группе."""
    for line, limit in ((ad["title"], limits[0]), (ad["text"], limits[1])):
        if why := problem(line, limit, known, foreign, own):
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


def link_problem(x: dict, before: list[dict], known: str, foreign: list[str], own: set[str] = frozenset()) -> str | None:
    """Почему быстрая ссылка не подходит. before — уже принятые ссылки."""
    for line, limit in ((x["title"], LINK_TITLE), (x["text"], LINK_TEXT)):
        if line and re.search(r"[!?\[\]]", line):
            return "в быстрых ссылках нельзя ! ? [ ]"
        if (line or limit == LINK_TITLE) and (why := problem(line, limit, known, foreign, own)):
            return why
    if x["title"].lower() in {b["title"].lower() for b in before}:
        return "такой заголовок уже есть"
    if x["text"] and x["text"].lower() in {b["text"].lower() for b in before}:
        return "такое описание уже есть"
    if x["url"].rstrip("/") in {b["url"].rstrip("/") for b in before}:
        return "эта страница уже есть в другой ссылке"
    row = before[len(before) // LINK_ROW * LINK_ROW:]
    if sum(len(b["title"]) for b in row) + len(x["title"]) > LINK_SUM:
        return f"заголовки ссылок 1–4 и 5–8 вместе не длиннее {LINK_SUM} символов"
    return None


async def _links(raw: list[dict], pages: list[dict], known: str, foreign: list[str], own: set[str]) -> tuple[list[dict], list[str]]:
    """Страницу модель выбирает по номеру. Меньше четырёх ссылок не показываем совсем. Второй список — что отклонено и почему."""
    good: list[dict] = []
    refused: list[str] = []
    for r in raw[:16]:
        if len(good) == LINKS[1]:
            break
        if not 0 <= r["page"] < len(pages):
            refused.append(f"{r['title']}: такой страницы нет в списке")
            continue
        x = {"title": " ".join(r["title"].split()), "text": " ".join(r["text"].split()), "url": pages[r["page"]]["url"]}
        if x["text"] and link_problem({**x, "title": "."}, [], known, foreign, own):
            x["text"] = ""  # описание необязательно
        why = link_problem(x, good, known, foreign, own)
        if not why and not await site.opens(x["url"]):
            why = "страница или раздел не открылись"
        if why:
            refused.append(f"{x['title']}: {why}")
        else:
            good.append(x)
    log.info("sitelinks: страниц %s, предложено %s, принято %s, отклонено: %s", len(pages), len(raw), len(good), "; ".join(refused) or "нет")
    return (good if len(good) >= LINKS[0] else []), refused


async def write(prof: dict, kw: dict, model: str | None = None, platform: str = "yandex_direct") -> dict:
    limits, vk = LIMITS[platform], platform != "yandex_direct"  # у VK нет уточнений и быстрых ссылок
    known, foreign = facts(prof), prof.get("foreign_names", []) + kw.get("brands", [])
    own = own_caps(prof)
    audience = "\n".join(i["value"] for i in prof["audience"])
    done: dict[int, list[dict]] = {n: [] for n in range(len(kw["groups"]))}
    callouts: list[str] = []
    pages, urls, links = [p for p in prof.get("pages", []) if topics.page_ok(p)], {}, []
    listed = "\n".join(f"{n}. {p['label']} — {p['url']}" for n, p in enumerate(pages)) or "нет"
    todo, notes = list(done), ""
    refused: set[tuple[str, str]] = set()  # отклонённое проверкой нельзя прислать второй раз без изменений
    for attempt in range(2):  # вторая попытка — с объяснением, что отклонено
        listing = "\n".join(f"Группа {n}. {kw['groups'][n]['name']}: "
                            + ", ".join(p["phrase"] for p in kw["groups"][n]["phrases"][:12]) for n in todo)
        answer = (await llm.ask(PROMPTS[platform], f"Факты:\n{known}\n\nПокупатели:\n{audience}\n\nСтраницы сайта:\n{listed}\n\n{listing}{notes}", SCHEMA, model)).data
        rejected, ready = [], {}
        for g in answer["groups"]:
            n = g["index"]
            if n not in todo:
                continue
            if n not in urls:  # модель выбирает из ссылок сайта; страница, которая не открылась, в рекламу не идёт
                url = pages[g["page"]]["url"] if 0 <= g.get("page", -1) < len(pages) else None
                if url and "#" in url:  # раздел главной годится только для быстрой ссылки
                    url = None
                urls[n] = url if url and await site.opens(url) else None
            for ad in g["ads"]:
                ad = {"angle": ad["angle"], "title": _clean(ad["title"]), "text": _clean(ad["text"])}
                taken = done[n] + ready.get(n, [])
                if len(taken) >= MAX_ADS:
                    break
                if (ad["title"], ad["text"]) in refused:
                    continue
                if why := pair_problem(ad, taken, known, foreign, own, limits):
                    rejected.append(f"Группа {n}: {ad['title']} | {ad['text']} — {why}")
                # пустой группу не оставляем: в последней попытке первое объявление может повторить чужое
                elif (taken or not attempt) and elsewhere(ad, [done[m] + ready.get(m, []) for m in done if m != n]):
                    rejected.append(f"Группа {n}: {ad['title']} | {ad['text']} — заголовок или текст уже есть в другой группе")
                else:
                    ready.setdefault(n, []).append(ad)
        bad = await _review(known, kw, ready, urls, model)
        for i, (n, ad) in enumerate((n, ad) for n, items in ready.items() for ad in items):
            if i in bad:
                refused.add((ad["title"], ad["text"]))
                rejected.append(f"Группа {n}: {ad['title']} | {ad['text']} — {bad[i]}")
            else:
                done[n].append(ad)
        if not callouts and not vk:
            callouts = [c for c in dict.fromkeys(map(_clean, answer["callouts"])) if not problem(c, CALLOUT, known, foreign, own)][:4]
        links = links or ([] if vk else answer.get("sitelinks", []))
        todo = [n for n in todo if len(done[n]) < MAX_ADS]
        if not todo:
            break
        kept = "\n".join(f"Группа {n}: {a['title']} | {a['text']}" for n in done for a in done[n])
        notes = (f"\n\nУже приняты, не повторяй ни в одной группе. Допиши недостающие до трёх:\n{kept or 'нет'}"
                 "\n\nОтклонены, напиши другие:\n" + "\n".join(rejected[:40]))
    groups = [{"name": g["name"], "url": urls.get(n), "ads": done[n]} for n, g in enumerate(kw["groups"])]
    good, refused = await _links(links, pages, known, foreign, own)
    return {"groups": groups, "callouts": callouts, "sitelinks": good, "sitelinks_refused": refused}


def from_form(form: dict[str, list[str]], old: dict, base: str,
              own: set[str] = frozenset(), limits: tuple[int, int] = (TITLE, TEXT)) -> tuple[dict, list[str]]:
    """Правки владельца. Числа и названия он подтверждает сам, поэтому проверяются только правила площадки."""
    def lines(name: str) -> list[str]:
        raw = "\n".join(form.get(name) or []).splitlines()
        return list(dict.fromkeys(" ".join(x.split()) for x in raw if x.strip()))

    def page(raw: str, where: str, section: bool = False) -> str:
        try:
            url = site.normalize_url(raw)
            frag = urldefrag(raw.strip())[1]
            if section and frag and " " not in frag:
                url += f"#{frag}"
            if direct.host(url) != direct.host(base):
                errors.append(f"{where}: страница должна быть на вашем сайте {direct.host(base)}")
            return url
        except UserError as e:
            errors.append(f"{where}: {e}")
            return raw

    errors, groups = [], []
    for n, g in enumerate(old["groups"]):
        old_ads, new = direct.variants(g), []
        for k in range(MAX_ADS):
            title, text = (_clean((form.get(f"{x}{n}_{k}") or [""])[0]) for x in ("t", "x"))
            if not title and not text:  # пустая пара — объявление удалено
                continue
            ad = {"angle": old_ads[k].get("angle") if k < len(old_ads) else None, "title": title, "text": text}
            if why := pair_problem(ad, new, f"{title} {text}", [], own, limits):
                errors.append(f"{g['name']}: {why}")
            new.append(ad)
        if not new:
            errors.append(f"{g['name']}: нужно хотя бы одно объявление")
        url = (form.get(f"u{n}") or [""])[0].strip() or None
        if url:
            url = page(url, g["name"])
        groups.append({"name": g["name"], "url": url, "ads": new})
    callouts = lines("callouts")
    errors += [f"«{x}»: {why}" for x in callouts if (why := problem(x, CALLOUT, x, [], own))]
    links: list[dict] = []
    # ссылки приходят тремя полями на строку (правка в карточке) или строкой «заголовок | описание | адрес»
    rows = [" | ".join(x) for x in zip(*(form.get(k) or [] for k in ("st", "sx", "su"))) if any(v.strip() for v in x)]
    for line in rows or lines("sitelinks"):
        parts = [x.strip() for x in line.split("|")]
        if len(parts) != 3:
            errors.append(f"«{line}»: нужно «заголовок | описание | адрес страницы»")
            continue
        x = {"title": parts[0], "text": parts[1], "url": page(parts[2], f"«{parts[0]}»", section=True)}
        if why := link_problem(x, links, " ".join(parts[:2]), [], own):
            errors.append(f"«{line}»: {why}")
        links.append(x)
    if links and not LINKS[0] <= len(links) <= LINKS[1]:
        errors.append(f"быстрых ссылок нужно от {LINKS[0]} до {LINKS[1]} или ни одной")
    return {"groups": groups, "callouts": callouts, "sitelinks": links}, errors


FIX = llm.obj(title=llm.STR, text=llm.STR, why=llm.STR, owner_action=llm.STR)


async def fix(prof: dict, kw: dict, ad: dict, others: list[dict], reasons: str, platform: str = "vk_ads") -> dict:
    """Исправленный вариант отклонённого объявления (specs/vk-ads.md, ВК-14): {title, text, why, owner_action, problem}.
    problem — что не так с предложением по правилам площадки; владелец всё равно может поправить его сам."""
    known, foreign = facts(prof), prof.get("foreign_names", []) + kw.get("brands", [])
    listing = "\n".join(f"- {o['title']} — {o['text']}" for o in others) or "нет"
    answer = (await llm.ask("vk_fix", f"Факты:\n{known}\n\nОтклонённое объявление:\nЗаголовок: {ad['title']}\nТекст: {ad['text']}\n\n"
                                      f"Причины отклонения:\n{reasons or 'VK не указал'}\n\nДругие объявления группы:\n{listing}", FIX)).data
    new = {"title": _clean(answer["title"]), "text": _clean(answer["text"])}
    why = None if answer["owner_action"].strip() else pair_problem(new, others, known, foreign, own_caps(prof), LIMITS[platform])
    return {**new, "why": answer["why"].strip(), "owner_action": answer["owner_action"].strip(), "problem": why}
