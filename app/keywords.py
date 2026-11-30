"""Подбор фраз: запросы из Вордстата, отбор и группировка моделью. Модель выбирает номера и не может придумать фразу."""

import re

from app import llm, profile, topics, wordstat
from app.errors import UserError

MIN_COUNT = 6  # фразам с 0–5 показами Директ ставит «мало показов»
MAX_CANDIDATES = 300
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


async def collect(prof: dict, previous: dict | None = None, model: str | None = None) -> dict:
    """previous — прошлый подбор: при том же профиле исходные запросы не меняются, результат повторяем."""
    regions, unknown = await wordstat.region_ids(prof["city"])
    if unknown:
        raise UserError(f"Не удалось определить город: {', '.join(unknown)}. Проверьте название или укажите регион.")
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
    return {**result, "region_ids": regions, "city": prof["city"], "collected": len(candidates), "seeds": seeds,
            "profile_text": text}


def from_form(form: dict[str, list[str]], old: dict) -> dict:
    """Владелец правит фразы: по одной в строке. Удалённая строка — удалённая фраза."""
    counts = {p["phrase"]: p["count"] for g in old["groups"] for p in g["phrases"]}
    groups, seen = [], set()
    for n, g in enumerate(old["groups"]):
        phrases = []
        for line in (form.get(f"g{n}") or [""])[0].splitlines()[:100]:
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
    minus = sorted(set(WORD.findall((form.get("minus") or [""])[0].lower())) - used)
    return {**old, "groups": groups, "minus_words": minus}
