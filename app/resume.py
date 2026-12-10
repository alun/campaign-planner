"""После перезапуска сервера прерванные фоновые шаги запускаются заново сами.

Только один раз: шаг помечается MARK. Если он прервётся и при следующем запуске, завершаем его как раньше (recover),
и владелец повторяет кнопкой. Иначе шаг, на котором падает сервер, перезапускал бы его по кругу.
Во время выкладки старая копия ещё может доделывать тот же шаг: тогда он посчитается дважды, сохранится последний результат.
Статистику не продолжаем: её запись в кабинет владелец сверяет сам (stats.recover).
"""

import asyncio
import logging

from sqlalchemy import select, update

from app import business, direct, images, plan
from app.crypto import decrypt
from app.db import AdAccount, Business, Draft, Image, Plan, get_session

log = logging.getLogger("shoutout.resume")
MARK = "Сервер перезапускался, продолжаем с этого шага…"
_tasks: set[asyncio.Task] = set()  # ссылки, чтобы задачи не собрал сборщик мусора


def give_up() -> None:
    """Шаги, прерванные второй раз подряд: завершаем, как без автоповтора."""
    again = "Обработка прервалась ещё раз. Запустите её сами."
    with get_session() as s:
        for b in s.scalars(select(Business).where(Business.state.in_(("profile_running", "keywords_running")), Business.error == MARK)):
            b.state, b.error = ("profile_ready" if b.state == "profile_running" else business.settled(b)), again
        s.execute(update(Plan).where(Plan.state == "running", Plan.error == MARK).values(state="ready", error=again))
        s.execute(update(Draft).where(Draft.state == "running", Draft.error == MARK).values(
            state="failed", error=f"Сохранение прервалось. {direct.AGAIN}"))
        images.settle(s, Image.error == MARK)
        s.commit()


def jobs() -> list:
    """Сопрограммы для прерванных шагов. Повторно прерванные завершаем через recover."""
    out = []
    with get_session() as s:
        for b in s.scalars(select(Business).where(Business.state.in_(("profile_running", "keywords_running")),
                                                 Business.error.is_distinct_from(MARK))):
            b.error = MARK
            out.append(business._profile_task(b.id, b.url) if b.state == "profile_running"
                       else business._keywords_task(b.id, b.profile, b.keywords, business.settled(b)))
        for p in s.scalars(select(Plan).where(Plan.state == "running", Plan.error.is_distinct_from(MARK))):
            p.error = MARK
            out.append(plan._task(p.id, s.get(Business, p.business_id), p.budget, p.days))
        for d in s.scalars(select(Draft).where(Draft.state == "running", Draft.error.is_distinct_from(MARK))):
            owner = s.get(Business, s.get(Plan, d.plan_id).business_id).user_id
            acc = s.scalar(select(AdAccount).where(AdAccount.user_id == owner, AdAccount.external_id == d.account_id))
            if acc:
                d.error = MARK
                out.append(plan._save_draft(d, decrypt(acc.access_token_enc)))
            else:  # кабинет отключили: повторить нельзя
                d.state, d.error = "failed", "Сохранение прервалось, а кабинет отключён. Подключите его и сохраните ещё раз."
        pending = s.scalars(select(Image).where(Image.state == "running", Image.error.is_distinct_from(MARK))).all()
        drawn = [i for i in pending if i.source == "drawn"]
        for plan_id in {i.plan_id for i in drawn if not i.prompt}:  # сюжеты ещё не придуманы
            p = s.get(Plan, plan_id)
            out.append(images.invent(plan_id, s.get(Business, p.business_id).profile or {}, p.ads))
        own: dict[int, list[Image]] = {}  # свои и с сайта: распознать заново или заново собрать с сайта
        for i in pending:
            if i.source != "drawn":
                own.setdefault(i.plan_id, []).append(i)
        for plan_id, found in own.items():
            p = s.get(Plan, plan_id)
            b = s.get(Business, p.business_id)
            if ready := [i.id for i in found if i.data is not None]:
                out.append(images.classify(plan_id, ready, b.profile or {}, p.ads))
            for holder in (i for i in found if i.data is None):
                out.append(images.collect(plan_id, holder.id, b.url, b.profile or {}, p.ads))
        for i in pending:
            i.error = MARK
            if i.prompt:
                out.append(images._draw(i.id, i.prompt))
        s.commit()  # expire_on_commit выключен: объекты можно отдать задачам
    return out


def start() -> int:
    """Вызывается при старте приложения внутри его цикла событий."""
    give_up()
    found = jobs()
    for job in found:
        t = asyncio.get_running_loop().create_task(job)
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    if found:
        log.info("продолжаем прерванных шагов: %s", len(found))
    return len(found)
