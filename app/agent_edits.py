"""Агент, Т-4 (specs/agent.md): правки кабинета с согласия владельца в чате.

Инструмент propose_change ничего не меняет: он записывает предложение «было → станет». Карточку с кнопками сервис
собирает из записи, а не из слов модели. Применяет правку веб-приложение по нажатию владельца или его «да» — тем же
кодом, что и ручные правки на экране кампании (app/launch.py), с записью в журнал кампании.
Править можно только кампании, созданные через сервис: у них есть утверждённая версия, с которой сверяется правка.
"""

import logging
import re

from sqlalchemy import select, update

from app import launch, mcp, platforms, telegram
from app.config import settings
from app.db import AgentProposal, Business, Draft, Plan, get_session, utcnow
from app.errors import UserError
from app.web import templates

log = logging.getLogger("shoutout.agent")
ACTIONS = {"pause": "Пауза", "launch": "Запуск показов", "minus": "Минус-слова", "ceiling": "Предел цены клика",
           "limit": "Лимит кампании"}
ONLY_DIRECT = ("minus", "ceiling")
PLATFORMS = {"direct": platforms.DIRECT, "vk": platforms.VK}
STALE = "Кампанию поменяли после предложения, правка не применена. Попросите ИИ-ассистента посмотреть заново."
REPLACED = "Есть более новое предложение для этой кампании."
DONE = ("applied", "failed", "rejected", "stale")
# короткое согласие владельца в ответ на карточку; всё прочее — обычная реплика
YES = {"да", "ага", "ок", "окей", "ok", "yes", "давай", "применяй", "примени", "применить", "подтверждаю", "согласен",
       "согласна", "делай", "конечно", "вперёд", "вперед"}
MANY = "Открыто несколько предложений — выберите кнопкой в карточке, какое применить."


class Gone(UserError):
    pass


def _campaign(uid: int, draft_id: int | None = None, platform: str | None = None, campaign_id: int | None = None):
    """План, черновик, площадка и кабинет — если кампания создана через сервис этим владельцем и кабинет подключён сейчас."""
    q = (select(Draft, Plan).join(Plan, Draft.plan_id == Plan.id).join(Business, Plan.business_id == Business.id)
         .where(Business.user_id == uid, Draft.state == "saved", Draft.campaign_id.is_not(None)))
    q = q.where(Draft.id == draft_id) if draft_id else q.where(Plan.platform == platform, Draft.campaign_id == campaign_id)
    with get_session() as s:
        row = s.execute(q.order_by(Draft.id.desc()).limit(1)).first()
    if not row:
        raise mcp.NoAccess("Править можно только кампании, созданные через сервис. Эта кампания создана не в нём — "
                           "владелец меняет её в кабинете площадки.")
    d, p = row
    pf = platforms.of(p)
    acc = pf.account(uid)
    if not acc or acc.external_id != d.account_id:
        raise UserError("Кампания в кабинете, который сейчас не подключён к сервису.")
    return p, d, pf, acc


async def _now(action: str, p: Plan, d: Draft, pf, conn):
    """Текущее значение того, что меняет правка: с ним сверяются и «было» при предложении, и проверка перед применением."""
    if action in ("pause", "launch"):
        return (await pf.status(conn, d.campaign_id))["State"]
    if action == "limit":
        return d.spec.get("approved") or p.budget
    return d.spec[action]


def _money(n) -> str:
    return f"{n:,} ₽".replace(",", " ")


def _show(action: str, value) -> str:
    if action in ("pause", "launch"):
        return {"ON": "показы идут", "SUSPENDED": "на паузе", "OFF": "показы не идут"}.get(value, str(value))
    if action == "minus":
        return ", ".join(value) or "нет"
    return _money(value)


async def _validate(uid: int, p: Plan, d: Draft, pf, acc, action: str, value: str):
    conn = pf.conn(acc)
    before = await _now(action, p, d, pf, conn)
    if action == "pause":
        if before != "ON":
            raise UserError(f"Кампания и так не показывается: {_show(action, before)}.")
        return before, "SUSPENDED"
    if action == "launch":
        if not settings.launch_enabled:
            raise UserError("Запуск показов на этом сервере выключен. Владелец запускает кампанию сам.")
        c = await pf.status(conn, d.campaign_id)
        if c["Status"] != "ACCEPTED" or before == "ON":
            raise UserError(f"Запустить сейчас нельзя, статус кампании: {pf.label(c)}.")
        return before, "ON"
    if action == "limit":
        raw = value.replace(" ", "").replace(" ", "")
        if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) < before:
            raise UserError(f"Лимит можно только снизить: целое число рублей меньше {before}. Увеличить — новым планом.")
        return before, int(raw)
    if action == "minus":
        after = launch.parse(d, "minus", " ".join([*before, value]))
        if after == before:
            raise UserError("Эти минус-слова уже есть в кампании.")
        return before, after
    after = launch.parse(d, "ceiling", value)
    if after == before:
        raise UserError("Предел цены клика уже такой.")
    return before, after


@mcp.tool("Предложить владельцу правку кампании, созданной через сервис (service в campaigns не пустой). Кабинет НЕ меняется: "
          "владелец увидит в чате карточку «было → станет» и сам нажмёт «Применить» или ответит «да». Пока не пришло "
          "сообщение сервиса об итоге, не говори, что правка сделана. action: pause — пауза; launch — запуск показов; "
          "minus — добавить минус-слова (value — слова через пробел, только Директ); ceiling — предел цены клика в рублях "
          "(только Директ); limit — снизить общий лимит кампании в рублях (увеличить нельзя). why — коротко, почему: "
          "владелец прочтёт это на карточке. Одно предложение на одну правку.", write=True,
          platform={"type": "string", "enum": ["direct", "vk"]}, campaign_id={"type": "integer"},
          action={"type": "string", "enum": list(ACTIONS)}, why={"type": "string", "maxLength": 500},
          value={"type": "string", "description": "Для minus, ceiling, limit"})
async def propose_change(uid: int, platform: str, campaign_id: int, action: str, why: str, value: str = "") -> dict:
    if action not in ACTIONS or platform not in PLATFORMS:
        raise UserError("Неизвестная правка или площадка.")
    if action in ONLY_DIRECT and platform != "direct":
        raise UserError("Эту правку для VK Рекламы сервис пока не делает: владелец вносит её в кабинете VK.")
    p, d, pf, acc = _campaign(uid, platform=PLATFORMS[platform], campaign_id=campaign_id)
    before, after = await _validate(uid, p, d, pf, acc, action, str(value or "").strip())
    with get_session() as s:
        # предложение живёт до следующего предложения той же правки этой кампании
        s.execute(update(AgentProposal).where(AgentProposal.draft_id == d.id, AgentProposal.action == action,
                                              AgentProposal.state == "open")
                  .values(state="stale", result=REPLACED, decided_at=utcnow(), told=True))
        pr = AgentProposal(user_id=uid, draft_id=d.id, action=action, before={"value": before}, after={"value": after},
                           why=" ".join(str(why).split())[:500], state="open")
        s.add(pr)
        s.commit()
        pid = pr.public_id
    return {"proposal_id": pid, "status": "ждёт решения владельца, кабинет не изменён",
            "card": f"{ACTIONS[action]}: {_show(action, before)} → {_show(action, after)}"}


# --- лента чата

def attach(uid: int, conv_id: int, public_id: str) -> AgentProposal | None:
    """Показывает предложение в разговоре, в ходе которого агент его сделал. Чужое или уже показанное — нет."""
    with get_session() as s:
        n = s.execute(update(AgentProposal).where(AgentProposal.public_id == public_id, AgentProposal.user_id == uid,
                                                  AgentProposal.conversation_id.is_(None))
                      .values(conversation_id=conv_id)).rowcount
        s.commit()
        return s.scalar(select(AgentProposal).where(AgentProposal.public_id == public_id)) if n else None


def card(pr: AgentProposal) -> dict:
    with get_session() as s:
        d, p = s.execute(select(Draft, Plan).join(Plan, Draft.plan_id == Plan.id).where(Draft.id == pr.draft_id)).one()
    pf = platforms.of(p)
    before, after = pr.before["value"], pr.after["value"]
    if pr.action == "minus":  # длинный список минус-слов: на карточке — что добавится
        added = [w for w in after if w not in before]
        before, after = f"слов: {len(before)}", f"+ {', '.join(added)}"
    else:
        before, after = _show(pr.action, before), _show(pr.action, after)
    return {"id": pr.public_id, "title": ACTIONS[pr.action], "platform": pf.TITLE, "campaign": p.name or f"№ {d.campaign_id}",
            "number": d.campaign_id, "url": f"/plan/{p.public_id}/campaign", "before": before, "after": after, "why": pr.why,
            "state": pr.state, "result": pr.result}


def html(pr: AgentProposal) -> str:
    return templates.get_template("_agent_proposal.html").render(pr=card(pr))


def cards(uid: int, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    with get_session() as s:
        rows = s.scalars(select(AgentProposal).where(AgentProposal.user_id == uid, AgentProposal.public_id.in_(ids))).all()
    return {r.public_id: card(r) for r in rows}


def opened(conv_id: int) -> list[AgentProposal]:
    with get_session() as s:
        return s.scalars(select(AgentProposal).where(AgentProposal.conversation_id == conv_id,
                                                     AgentProposal.state == "open")).all()


def consent(text: str) -> bool:
    words = re.findall(r"[\wё]+", text.lower())
    return 0 < len(words) <= 3 and all(w in YES for w in words)


def outcomes(conv_id: int) -> str:
    """Итоги решений владельца, которых агент ещё не знает, — служебной строкой к следующей реплике."""
    with get_session() as s:
        rows = s.scalars(select(AgentProposal).where(AgentProposal.conversation_id == conv_id, AgentProposal.told.is_(False),
                                                     AgentProposal.state.in_(DONE)).order_by(AgentProposal.id)).all()
        s.execute(update(AgentProposal).where(AgentProposal.id.in_([r.id for r in rows])).values(told=True))
        s.commit()
    said = {"applied": "владелец применил, кабинет изменён", "failed": "владелец применил, но площадка отказала",
            "rejected": "владелец отклонил, ничего не менялось", "stale": "не применено: кампанию поменяли после предложения"}
    lines = []
    for r in rows:
        c = card(r)
        lines.append(f"- {c['title']} ({c['platform']}, кампания {c['number']}): {c['before']} → {c['after']} — {said[r.state]}"
                     + (f". {r.result}" if r.result else ""))
    return "Сообщение сервиса об итогах твоих предложений:\n" + "\n".join(lines) if lines else ""


# --- решение владельца

def _finish(pr_id: int, state: str, result: str | None) -> None:
    with get_session() as s:
        s.execute(update(AgentProposal).where(AgentProposal.id == pr_id).values(state=state, result=result, decided_at=utcnow()))
        s.commit()


def _take(uid: int, public_id: str, state: str) -> AgentProposal:
    """Занять открытое предложение: решение принимается один раз, второе нажатие ничего не делает."""
    with get_session() as s:
        pr = s.scalar(select(AgentProposal).where(AgentProposal.public_id == public_id, AgentProposal.user_id == uid,
                                                  AgentProposal.conversation_id.is_not(None)))
        if pr is None:
            raise Gone("Предложение не найдено.")
        n = s.execute(update(AgentProposal).where(AgentProposal.id == pr.id, AgentProposal.state == "open")
                      .values(state=state, decided_at=utcnow())).rowcount
        s.commit()
    if not n:
        raise Gone("По этому предложению уже есть решение.")
    return pr


def reject(uid: int, public_id: str) -> AgentProposal:
    pr = _take(uid, public_id, "rejected")
    return _get(pr.id)


def _get(pr_id: int) -> AgentProposal:
    with get_session() as s:
        return s.get(AgentProposal, pr_id)


async def _do(pr: AgentProposal, p: Plan, d: Draft, pf, conn) -> str:
    after = pr.after["value"]
    if pr.action == "pause":
        await pf.suspend(conn, d.campaign_id)
        return "кампания на паузе"
    if pr.action == "launch":
        if not settings.launch_enabled:
            raise UserError("Запуск показов на этом сервере выключен.")
        launch._event(d.id, "launch", "запрошен")  # решение записываем до запроса: ответ может потеряться
        try:
            return await pf.start(conn, d.campaign_id, d.spec)
        except UserError:
            await launch._undo_launch(pf, conn, d)
            raise
    if pr.action == "limit":
        return await launch.lower(pf, conn, d, pr.before["value"], after)
    if pr.action == "minus":  # весь список «было → стало» на карточке и в журнале нечитаем: пишем, что добавилось
        await launch.edit(pf, conn, d, "minus", " ".join(after))
        return "добавлено: " + ", ".join(w for w in after if w not in pr.before["value"])
    return await launch.edit(pf, conn, d, pr.action, str(after))


async def apply(uid: int, public_id: str) -> AgentProposal:
    """Применяет предложение по решению владельца. Устаревшее (кампанию поменяли) не применяется."""
    pr = _take(uid, public_id, "applying")
    name, d = ACTIONS[pr.action], None
    try:
        p, d, pf, acc = _campaign(uid, draft_id=pr.draft_id)
        conn = pf.conn(acc)
        if await _now(pr.action, p, d, pf, conn) != pr.before["value"]:
            _finish(pr.id, "stale", STALE)
            return _get(pr.id)
        result = await _do(pr, p, d, pf, conn)
    except UserError as e:
        if d is not None:
            launch._event(d.id, f"{pr.action}_failed", f"{e} (по предложению ИИ-ассистента)")
        _finish(pr.id, "failed", str(e))
        return _get(pr.id)
    except Exception:
        log.exception("agent proposal %s failed", pr.id)
        _finish(pr.id, "failed", "Что-то пошло не так. Сверьте настройки на экране кампании.")
        return _get(pr.id)
    launch._event(d.id, pr.action, f"{result} (по предложению ИИ-ассистента)")
    _finish(pr.id, "applied", result)
    try:
        await telegram.send(uid, f"Кампания{f' «{p.name}»' if p.name else ''} № {d.campaign_id}. {name}: {result}")
    except Exception:
        log.exception("telegram after agent proposal %s", pr.id)
    return _get(pr.id)
