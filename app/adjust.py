"""Вкладка «Статистика (демо)»: правила на статистике и их применение с журналом «было — стало».

Здесь демо: статистику строит сервис, а правки меняют только демо-копию плана. К Директу этот модуль не обращается,
настоящие цифры и запись в кабинет — в app/stats.py. Правила (recommend) не знают, демо это или настоящие данные.
"""

import random
import secrets
from datetime import date, datetime, timedelta, timezone
from math import ceil

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app import direct, keywords
from app.business import read_form
from app.db import Business, Demo, Plan, get_session
from app.plan import _draft, _find
from app.web import current_user, error_page, render

router = APIRouter()
MIN_CLICKS, MIN_CONVERSIONS = 30, 10  # меньше кликов — мало данных; меньше обращений — только гипотеза
STEP = 0.2  # за один раз ставку меняем не больше чем на 20%
QUERY_CLICKS, QUERY_SHARE = 5, 0.05  # запрос без обращений: от 5 кликов и заметной доли расхода
MIN_SHOWS = 300
BUSY_CPC = 25  # условная цена клика второго сценария
NAMES = {"minus": "Минус-слова", "off": "Отключённые объявления", "ceiling": "Предел цены клика"}
SCENARIOS = {"plan": "По прогнозу этого плана", "busy": f"Активная кампания: условный клик до {BUSY_CPC} ₽"}
JUNK = ("бесплатно", "вакансии", "своими руками", "скачать", "реферат")


def same(a: str, b: str) -> bool:
    """Формы одного слова: «цена» и «цены». Для минус-слов лучше перестраховаться, чем отключить своё."""
    n = max(3, min(5, len(a) - 1, len(b) - 1))
    return a[:n] == b[:n]


def protected(groups: list[dict], text: str = "") -> set[str]:
    """Слова запросов и описания бизнеса: минус-словами не станут."""
    return {w for x in [text, *(p for g in groups for p in g["phrases"])] for w in keywords.WORD.findall(x.lower()) if len(w) > 2}


def _groups(plan: Plan, kw: dict) -> list[dict]:
    return [{"name": g["name"], "phrases": [p["phrase"] for p in g["phrases"]],
             "ads": [{"title": a["title"], "text": a["text"]} for a in direct.variants(x)]}
            for g, x in zip(keywords.arrange(kw, plan.ads.get("layout"))["groups"], plan.ads["groups"])]


def demo_state(plan: Plan, kw: dict, scenario: str) -> dict:
    """Демо-копия настроек. Только её и меняют корректировки."""
    cpc = (plan.forecast or {}).get("cpc") or BUSY_CPC
    if scenario == "busy":
        cpc = min(cpc, BUSY_CPC)
    return {"minus": sorted(kw["minus_words"]), "ceiling": ceil(cpc * 1.5), "off": []}


def demo_stats(plan: Plan, kw: dict, scenario: str, seed: int, today: date) -> dict:
    """Выдуманная статистика: один и тот же seed даёт одни и те же цифры."""
    rng = random.Random(seed)
    groups = _groups(plan, kw)
    cpc = (plan.forecast or {}).get("cpc") or BUSY_CPC
    if scenario == "busy":
        cpc = min(cpc, BUSY_CPC)
    days = min(plan.days, 30)
    by_day = [{"date": (today - timedelta(days=days - n)).isoformat(), "clicks": 0, "cost": 0.0, "conversions": 0} for n in range(days)]
    # первое объявление первой группы, где их несколько, делаем слабым, чтобы было что отключать
    weak = next((n for n, g in enumerate(groups) if len(g["ads"]) > 1), None)
    rows = [{"group": n, "ad": k, "ctr": 0.02 if (n, k) == (weak, 0) else rng.uniform(0.07, 0.09), "shows": 0, "clicks": 0,
             "cost": 0.0, "conversions": 0} for n, g in enumerate(groups) for k in range(len(g["ads"]))]
    keep = protected(groups, kw.get("profile_text", ""))
    known = keep | set(kw["minus_words"])
    junk = [j for j in JUNK if not any(same(w, k) for w in j.split() for k in known)][:2]
    real = [(n, p) for n, g in enumerate(groups) if g["ads"] for p in g["phrases"]]
    queries: dict[str, dict] = {}
    spend = direct.limit(plan.budget, plan.budget_with_vat) * 0.8
    for _ in range(int(spend / cpc) if real else 0):
        n, phrase = rng.choice(real)
        bad = bool(junk) and rng.random() < 0.25
        if bad:
            n, phrase = real[0][0], f"{real[0][1]} {rng.choice(junk)}"
        own = [r for r in rows if r["group"] == n]
        row = rng.choices(own, weights=[r["ctr"] for r in own])[0]
        hit = int(not bad and rng.random() < 0.08)
        cost = cpc * rng.uniform(0.75, 1.2)
        q = queries.setdefault(phrase, {"query": phrase, "clicks": 0, "cost": 0.0, "conversions": 0})
        for x in (rng.choice(by_day), row, q):
            x["clicks"] += 1
            x["cost"] += cost
            x["conversions"] += hit
    for r in rows:
        r["shows"] = round(r["clicks"] / r.pop("ctr"))
    for x in (*by_day, *rows, *queries.values()):
        x["cost"] = round(x["cost"], 2)
    return {"groups": groups, "keep": sorted(keep), "days": by_day, "ads": rows, "queries": sorted(queries.values(), key=lambda q: -q["cost"])}


def totals(stats: dict) -> dict:
    out = {k: sum(d[k] for d in stats["days"]) for k in ("clicks", "cost", "conversions")}
    out["shows"] = sum(a["shows"] for a in stats["ads"])
    out["cpc"] = out["cost"] / out["clicks"] if out["clicks"] else 0
    return out


def active(log: list[dict]) -> list[dict]:
    return [x for x in log if not x["undone"]]


def recommend(state: dict, stats: dict, log: list[dict]) -> list[dict]:
    """Что поменять. key/before/after — точная правка; у гипотез её нет, применить их нельзя."""
    t, out = totals(stats), []
    if t["clicks"] < MIN_CLICKS:
        return []
    groups = stats["groups"]
    phrases = {p for g in groups for p in g["phrases"]}
    for q in stats["queries"]:
        words = [w for w in q["query"].split() if len(w) > 3 and not any(same(w, k) for k in stats["keep"])]
        if (q["query"] in phrases or q["conversions"] or q["clicks"] < QUERY_CLICKS or q["cost"] < t["cost"] * QUERY_SHARE
                or not words or any(same(w, m) for w in words for m in state["minus"])):
            continue
        out.append({"id": f"minus:{q['query']}", "title": f"Не показывать по слову «{words[0]}»",
                    "why": f"Запрос «{q['query']}»: кликов {q['clicks']}, расход {q['cost']:.0f} ₽, обращений нет.",
                    "key": "minus", "before": state["minus"], "after": sorted({*state["minus"], words[0]})})
    for n, g in enumerate(groups):
        rows = [a for a in stats["ads"] if a["group"] == n and [n, a["ad"]] not in state["off"]]
        clicks, hits = sum(a["clicks"] for a in rows), sum(a["conversions"] for a in rows)
        if clicks >= MIN_CLICKS and not hits:
            out.append({"id": f"group:{n}", "title": f"Проверьте страницу группы «{g['name']}»",
                        "why": f"Кликов: {clicks}, обращений нет. Причина может быть в странице или в запросах."})
        shown = [a for a in rows if a["shows"] >= MIN_SHOWS]
        if clicks < MIN_CLICKS or len(shown) < 2:
            continue
        best = max(shown, key=lambda a: a["clicks"] / a["shows"])
        for a in shown:
            if a["clicks"] / a["shows"] <= best["clicks"] / best["shows"] / 2 and a["conversions"] <= best["conversions"]:
                out.append({"id": f"off:{n}:{a['ad']}", "title": f"Отключить объявление «{g['ads'][a['ad']]['title']}»",
                            "why": f"Кликают в {a['clicks'] / a['shows']:.1%} показов, у лучшего в группе {best['clicks'] / best['shows']:.1%}.",
                            "key": "off", "before": state["off"], "after": sorted([*state["off"], [n, a["ad"]]])})
    if not state["ceiling"]:  # прогноза не было, предел не задан
        return out
    after = max(ceil(state["ceiling"] * (1 - STEP)), ceil(t["cpc"] * 1.1))
    # на одних данных предел снижаем один раз: иначе шаги по 20% складывались бы
    if t["cpc"] <= state["ceiling"] * 0.7 and after < state["ceiling"] and not any(x["key"] == "ceiling" for x in active(log)):
        rec = {"id": "ceiling", "title": f"Снизить предел цены клика: {state['ceiling']} → {after} ₽",
               "why": f"Средний клик стоит {t['cpc']:.0f} ₽, предел заметно выше. Снижение убережёт от дорогих кликов."}
        if t["conversions"] >= MIN_CONVERSIONS:
            rec.update(key="ceiling", before=state["ceiling"], after=after)
        else:
            rec["why"] += f" Но обращений всего {t['conversions']}: ставку меняем от {MIN_CONVERSIONS}."
        out.append(rec)
    return out


def describe(key: str, value, groups: list[dict]) -> str:
    if key == "ceiling":
        return f"{value} ₽" if value else "не задан"
    if key == "off":
        return "; ".join(f"«{groups[n]['ads'][k]['title']}»" for n, k in value) or "ничего не отключено"
    return ", ".join(value) or "нет минус-слов"


def _ready(b: Business, p: Plan) -> bool:
    return bool(p.state == "ready" and p.ads and b.keywords and
                [g["name"] for g in keywords.arrange(b.keywords, p.ads.get("layout"))["groups"]] == [g["name"] for g in p.ads["groups"]])


@router.get("/plan/{plan_id}/demo")
def show(request: Request, plan_id: str):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    with get_session() as s:
        d = s.scalar(select(Demo).where(Demo.plan_id == p.id))
    ctx = {}
    if d:
        recs = recommend(d.state, d.stats, d.log)
        ctx = {"t": totals(d.stats), "recs": recs, "last": (active(d.log) or [None])[-1]}
    return render(request, "demo.html", user=current_user(request), p=p, b=b, d=_draft(p.id), demo=d, ready=_ready(b, p), scenarios=SCENARIOS,
                  describe=describe, names=NAMES,
                  min_clicks=MIN_CLICKS, min_conversions=MIN_CONVERSIONS, **ctx)


@router.post("/plan/{plan_id}/demo")
async def create(request: Request, plan_id: str):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    scenario = ((await read_form(request)).get("scenario") or [""])[0]
    if scenario not in SCENARIOS or not _ready(b, p):
        return error_page(request, "Демо не построить", "Нужен готовый план с объявлениями для тех же запросов. Создайте новый план.")
    seed = secrets.randbelow(10**9)
    values = {"scenario": scenario, "state": demo_state(p, b.keywords, scenario), "log": [],
              "stats": demo_stats(p, b.keywords, scenario, seed, datetime.now(timezone(timedelta(hours=3))).date())}
    with get_session() as s:
        d = s.scalar(select(Demo).where(Demo.plan_id == p.id).with_for_update())
        if d:
            for k, v in values.items():
                setattr(d, k, v)
            d.version += 1
        else:
            s.add(Demo(plan_id=p.id, version=1, **values))
        s.commit()
    return RedirectResponse(f"/plan/{p.public_id}/demo", status_code=303)


@router.post("/plan/{plan_id}/demo/{action}")
async def act(request: Request, plan_id: str, action: str):
    found = _find(request, plan_id)
    if not found or action not in ("apply", "undo"):
        return RedirectResponse("/", status_code=303)
    p, _ = found
    form = await read_form(request)
    back = RedirectResponse(f"/plan/{plan_id}/demo", status_code=303)
    with get_session() as s:
        d = s.scalar(select(Demo).where(Demo.plan_id == p.id).with_for_update())
        if not d:
            return back
        # владелец подтверждает то, что видел: если настройки с тех пор изменились, правку не применяем
        if (form.get("version") or [""])[0] != str(d.version):
            return error_page(request, "Данные обновились", "Вернитесь на страницу корректировок и посмотрите свежие предложения.")
        now = datetime.now(timezone.utc).strftime("%d.%m %H:%M UTC")
        if action == "undo":
            done = active(d.log)
            if not done:
                return back
            last = done[-1]
            d.state = {**d.state, last["key"]: last["before"]}
            d.log = [{**x, "undone": now} if x is last else x for x in d.log]
        else:
            wanted = (form.get("id") or [""])[0]
            rec = next((r for r in recommend(d.state, d.stats, d.log) if r["id"] == wanted and "key" in r), None)
            if not rec:
                return error_page(request, "Правку применить нельзя", "Её больше нет в предложениях. Вернитесь и обновите страницу.")
            d.state = {**d.state, rec["key"]: rec["after"]}
            d.log = [*d.log, {"at": now, "undone": None, **{k: rec[k] for k in ("title", "why", "key", "before", "after")}}]
        d.version += 1
        s.commit()
    return back
