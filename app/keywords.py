"""Подбор фраз: запросы из Вордстата, отбор и группировка моделью. Модель выбирает номера и не может придумать фразу."""

import re
from itertools import zip_longest

from app import llm, profile, regions as geo, topics, wordstat
from app.errors import UserError

MIN_COUNT = 6  # фразам с 0–5 показами Директ ставит «мало показов»
MAX_CANDIDATES = 300
MIN_CLICKS, MIN_GROUPS = 5, 2  # переходов на группу; в одну всё не сливаем: объявления перестанут отвечать на запрос
MAX_GROUPS = 5  # больше групп владельцу трудно проверить, а картинкам и объявлениям не хватит внимания
MAX_IN_GROUP = 199  # в группе Директа до 200 условий вместе с автотаргетингом
SEEDS = llm.obj(seeds=llm.arr(llm.STR))
SELECTION = llm.obj(groups=llm.arr(llm.obj(name=llm.STR, ids=llm.arr(llm.INT))), minus_words=llm.arr(llm.STR),
                    foreign_brands=llm.arr(llm.STR))
WORD = re.compile(r"[а-яёa-z0-9-]+")


def pick(lists: list[list[tuple[str, int]]]) -> list[tuple[str, int]]:
    """Кандидаты по очереди из каждой выдачи, чтобы частые темы не вытесняли остальные."""
    chosen: dict[str, int] = {}
    for rank in range(max(map(len, lists), default=0)):
        for found in lists:
            if rank < len(found) and len(chosen) < MAX_CANDIDATES:
                phrase, count = found[rank]
                if count >= MIN_COUNT and len(phrase.split()) <= 7:
                    chosen[phrase] = max(count, chosen.get(phrase, 0))
    return sorted(chosen.items(), key=lambda x: (-x[1], x[0]))


def stem(word: str) -> str:
    return word[:5]


def same_word(a: str, b: str) -> bool:
    """Формы одного слова, как их склеивает Директ: «вок» и «воков», «овощи» и «овощей», «корпусный» и «корпусных».

    Грубое правило по окончаниям: «роллы» и «ролики» оно тоже сочтёт одним словом. Годится только для сверки,
    где слово пропало в Директе, а похожее осталось; лишнее слово в Директе сверка ловит отдельно."""
    if a == b:
        return True
    n = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    short, long = sorted((len(a), len(b)))
    return n >= 3 and short - n <= 2 and long - n <= 3  # окончания, а не другое слово («пицца» и «пиццерия»)


def base_phrase(kw: str) -> str:
    """Фраза без вшитых минус-слов: ЕПК-сейв Директа дописывает «исключения запросов» (-слово) прямо в фразу.

    Для сверки с планом важна базовая фраза; минусы Директ добавляет сам при сохранении группы (и у нас, и если менять
    в интерфейсе), это не изменение фраз владельцем."""
    return " ".join(t for t in kw.split() if not t.startswith("-"))


def same_phrase(a: str, b: str) -> bool:
    """Одна фраза для Директа: те же слова с точностью до формы и порядка («доставка воков» = «вок доставка»)."""
    x, y = a.split(), b.split()
    if len(x) != len(y):
        return False
    rest = list(y)
    for w in x:
        k = next((i for i, v in enumerate(rest) if same_word(w, v)), None)
        if k is None:
            return False
        rest.pop(k)
    return True


def stems(text: str) -> set[str]:
    return {stem(w) for w in WORD.findall(text.lower()) if len(w) > 3}


def assemble(selection: dict, candidates: list[tuple[str, int]], offered: str = "") -> dict:
    own = stems(offered)
    words = {w for p, _ in candidates for w in p.lower().split()}
    brands = {b.strip().lower() for b in selection.get("foreign_brands", [])}
    brands = {b for b in brands if b in words and stem(b) not in own}
    used: set[int] = set()
    groups = []
    for g in selection["groups"]:
        ids = []
        for i in g["ids"]:
            if 0 <= i < len(candidates) and i not in used and not brands & set(candidates[i][0].lower().split()):
                used.add(i)
                ids.append(i)
        if ids:
            groups.append({"name": g["name"], "phrases": [{"phrase": candidates[i][0], "count": candidates[i][1]}
                                                         for i in ids]})
    # минус-слово, совпадающее по основе с выбранной фразой или услугой, отключило бы нужные показы
    keep = own | {stem(w) for i in used for w in candidates[i][0].lower().split()}
    minus = {m.strip().lower() for m in selection["minus_words"]} | brands
    minus = sorted(m for m in minus if re.fullmatch(r"[а-яёa-z0-9-]{2,35}", m) and m in words and stem(m) not in keep)
    return {"groups": groups, "minus_words": minus, "brands": sorted(brands)}


def _clean(seeds: list[str], seen: list[str], limit: int) -> list[str]:
    known = {frozenset(s.split()) for s in seen}
    out = []
    for s in (" ".join(WORD.findall(s.lower())) for s in seeds):
        if s and frozenset(s.split()) not in known and len(out) < limit:
            known.add(frozenset(s.split()))
            out.append(s)
    return out


def _key(phrase: str) -> frozenset[str]:
    return frozenset(WORD.findall(phrase.lower()))


def layout(kw: dict, monthly: dict, clicks: int | None) -> list[list[int]] | None:
    """Какие группы объединить, чтобы каждой досталось хотя бы MIN_CLICKS переходов и групп было не больше MAX_GROUPS.
    Без прогноза переходов (clicks — None) только ограничиваем число групп. None — объединять не нужно."""
    groups = kw["groups"]
    want = MAX_GROUPS if clicks is None else min(MAX_GROUPS, max(MIN_GROUPS, clicks // MIN_CLICKS))
    by_phrase = {_key(p["phrase"]): p["clicks"] for p in monthly.get("phrases") or []}
    parts = [{"ids": [n], "size": len(g["phrases"]), "clicks": sum(by_phrase.get(_key(p["phrase"]), 0) for p in g["phrases"]),
              "stems": stems(" ".join(p["phrase"] for p in g["phrases"]))} for n, g in enumerate(groups)]

    def near(a: dict, b: dict) -> float:
        return len(a["stems"] & b["stems"]) / (len(a["stems"] | b["stems"]) or 1)

    while len(parts) > want:
        pairs = [(weak, other) for weak in sorted(parts, key=lambda x: x["clicks"]) for other in parts
                 if other is not weak and weak["size"] + other["size"] <= MAX_IN_GROUP]
        if not pairs:
            break
        weak = pairs[0][0]  # самую слабую группу присоединяем к самой похожей
        other = max((o for w, o in pairs if w is weak), key=lambda o: (near(weak, o), -o["clicks"]))
        other.update(ids=sorted(other["ids"] + weak["ids"]), size=other["size"] + weak["size"],
                     clicks=other["clicks"] + weak["clicks"], stems=other["stems"] | weak["stems"])
        parts.remove(weak)
    return sorted(p["ids"] for p in parts) if len(parts) < len(groups) else None


def arrange(kw: dict, parts: list[list[int]] | None) -> dict:
    """Запросы с объединёнными группами плана. Если группы с тех пор изменились, возвращаем как есть."""
    groups = kw["groups"]
    if not parts or sorted(n for ids in parts for n in ids) != list(range(len(groups))):
        return kw
    merged = []
    for ids in parts:
        rows = zip_longest(*(groups[n]["phrases"] for n in ids))  # по очереди, чтобы модель видела все темы
        merged.append({"name": " + ".join(groups[n]["name"] for n in ids), "phrases": [p for row in rows for p in row if p]})
    return {**kw, "groups": merged}


async def collect(prof: dict, previous: dict | None = None, model: str | None = None,
                  token: str | None = None) -> dict:
    """previous — прошлый подбор: при том же профиле исходные запросы не меняются, результат повторяем."""
    show, regions = await geo.resolve(prof["city"], token)
    text = profile.as_text(prof)
    if previous and previous.get("profile_text") == text and previous.get("seeds"):
        seeds = previous["seeds"]
        lists = [await wordstat.top(s, regions) for s in seeds]
    else:
        seeds = _clean((await llm.ask("seeds", text, SEEDS, model)).data["seeds"], [], 10)
        lists = [await wordstat.top(s, regions) for s in seeds]
        found = "\n".join(p for p, _ in pick(lists)[:80])
        more = await llm.ask("more_seeds", f"{text}\n\nИспользованы: {', '.join(seeds)}\n\nНайдено:\n{found}", SEEDS, model)
        extra = _clean(more.data["seeds"], seeds, 6)
        lists += [await wordstat.top(s, regions) for s in extra]
        seeds = seeds + extra
    candidates = [(p, n) for p, n in pick(lists) if not topics.forbidden(p)]
    if not candidates:
        raise UserError("Вордстат не нашёл запросов по этим услугам. Уточните услуги в описании и повторите подбор.")
    listing = "\n".join(f"{i}. {p} — {c}" for i, (p, c) in enumerate(candidates))
    selection = (await llm.ask("keywords", f"{text}\n\nЗапросы:\n{listing}", SELECTION, model)).data
    offered = " ".join(i["value"] for k in ("name", "activity", "services") for i in prof[k])
    offered += " " + " ".join(seeds)  # слова исходных запросов — предмет бизнеса, а не чужой бренд
    result = assemble(selection, candidates, offered)
    if not result["groups"]:
        raise UserError("Не нашлось подходящих запросов. Уточните услуги в описании и повторите подбор.")
    return {**result, "region_ids": show, "stat_ids": regions, "city": prof["city"], "collected": len(candidates), "seeds": seeds,
            "profile_text": text}


def from_form(form: dict[str, list[str]], old: dict) -> dict:
    """Владелец правит фразы: по одной в поле или в строке. Удалённая строка — удалённая фраза."""
    counts = {p["phrase"]: p["count"] for g in old["groups"] for p in g["phrases"]}
    groups, seen = [], set()
    for n, g in enumerate(old["groups"]):
        phrases = []
        for line in "\n".join(form.get(f"g{n}") or []).splitlines()[:100]:
            phrase = " ".join(WORD.findall(line.lower()))
            if phrase and len(phrase.split()) <= 7 and phrase not in seen:
                seen.add(phrase)
                phrases.append({"phrase": phrase, "count": counts.get(phrase)})
        if phrases:
            groups.append({"name": g["name"], "phrases": phrases})
    if bad := [p for p in seen if topics.forbidden(p)]:
        raise UserError("Директ не разрешает такие запросы: " + ", ".join(sorted(bad)) + ".")
    if not groups:
        raise UserError("Оставьте хотя бы одну фразу.")
    used = {w for p in seen for w in p.split()}
    minus = sorted(set(WORD.findall(" ".join(form.get("minus") or []).lower())) - used)
    return {**old, "groups": groups, "minus_words": minus}
