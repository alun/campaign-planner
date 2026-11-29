"""Подбор фраз: запросы из Вордстата, отбор и группировка моделью. Модель выбирает номера и не может придумать фразу."""

import re

from app import llm, profile, wordstat
from app.errors import UserError

MIN_COUNT = 6  # фразам с 0–5 показами Директ ставит «мало показов»
MAX_CANDIDATES = 300
SEEDS = llm.obj(seeds=llm.arr(llm.STR))
SELECTION = llm.obj(groups=llm.arr(llm.obj(name=llm.STR, ids=llm.arr(llm.INT))), minus_words=llm.arr(llm.STR))


def pick(lists: list[list[tuple[str, int]]]) -> list[tuple[str, int]]:
    """Кандидаты по очереди из каждой выдачи, чтобы частые темы не вытесняли остальные."""
    chosen: dict[str, int] = {}
    for rank in range(max(map(len, lists), default=0)):
        for found in lists:
            if rank < len(found) and len(chosen) < MAX_CANDIDATES:
                phrase, count = found[rank]
                if count >= MIN_COUNT and len(phrase.split()) <= 7:
                    chosen[phrase] = max(count, chosen.get(phrase, 0))
    return sorted(chosen.items(), key=lambda x: -x[1])


def _stem(word: str) -> str:
    return word[:5]


def assemble(selection: dict, candidates: list[tuple[str, int]], offered: str = "") -> dict:
    used: set[int] = set()
    groups = []
    for g in selection["groups"]:
        ids = []
        for i in g["ids"]:
            if 0 <= i < len(candidates) and i not in used:
                used.add(i)
                ids.append(i)
        if ids:
            groups.append({"name": g["name"], "phrases": [{"phrase": candidates[i][0], "count": candidates[i][1]}
                                                         for i in ids]})
    stems = {_stem(w) for i in used for w in candidates[i][0].lower().split()}
    stems |= {_stem(w) for w in re.findall(r"[а-яёa-z0-9-]+", offered.lower()) if len(w) > 3}
    minus = sorted({m.strip().lower() for m in selection["minus_words"]})
    words = {w for p, _ in candidates for w in p.lower().split()}
    # минус-слово, совпадающее по основе с выбранной фразой, отключило бы её показы
    minus = [m for m in minus if re.fullmatch(r"[а-яёa-z0-9-]{2,35}", m) and m in words and _stem(m) not in stems]
    return {"groups": groups, "minus_words": minus}


async def collect(prof: dict, model: str | None = None) -> dict:
    regions, unknown = await wordstat.region_ids(prof["city"])
    if unknown:
        raise UserError(f"Не удалось определить город: {', '.join(unknown)}. Проверьте название или укажите регион.")
    text = profile.as_text(prof)
    seeds = (await llm.ask("seeds", text, SEEDS, model)).data["seeds"]
    seeds = list(dict.fromkeys(s.strip().lower() for s in seeds if s.strip()))[:12]
    lists = [await wordstat.top(seed[:400], regions) for seed in seeds]
    candidates = pick(lists)
    if not candidates:
        raise UserError("Вордстат не нашёл запросов по этим услугам. Уточните услуги в описании и повторите подбор.")
    listing = "\n".join(f"{i}. {p} — {c}" for i, (p, c) in enumerate(candidates))
    selection = (await llm.ask("keywords", f"{text}\n\nЗапросы:\n{listing}", SELECTION, model)).data
    result = assemble(selection, candidates, " ".join(i["value"] for k in ("activity", "services") for i in prof[k]))
    if not result["groups"]:
        raise UserError("Не нашлось подходящих запросов. Уточните услуги в описании и повторите подбор.")
    return {**result, "region_ids": regions, "city": prof["city"], "collected": len(candidates)}
