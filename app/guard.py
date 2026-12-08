"""Автопауза: не вышел ли расход за утверждённое и не поменяли ли бюджет в кабинете. Может только поставить на паузу.

Запускается раз в час отдельно от веб-приложения: python -m app.guard (CronJob в Kubernetes или обычный cron).
"""

import asyncio
import logging
import sys

from sqlalchemy import select

from app import platforms, telegram
from app.db import Business, Check, Draft, Plan, get_session, utcnow
from app.errors import UserError
from app.launch import _event

log = logging.getLogger("shoutout.guard")
STOP = 0.95  # лимит в кабинете — 90% утверждённого, поэтому 95% означает, что он не сработал; остаток — на задержку статистики
MONEY = {"бюджет или срок", "предел цены клика", "показы на сайтах-партнёрах"}


async def why_stop(pf, conn, d: Draft, approved: int) -> str | None:
    """Почему кампанию нужно остановить. Невключённые не проверяем."""
    if (await pf.status(conn, d.campaign_id))["State"] != "ON":
        return None
    spent = await pf.spent(conn, d.campaign_id)
    if spent >= approved * STOP:
        return f"потрачено {spent:.0f} ₽ из {approved} ₽"
    changed = MONEY & set(await pf.check(conn, d.campaign_id, d.spec, d.geo))
    return "в кабинете изменили: " + ", ".join(sorted(changed)) if changed else None


def _done(draft_id: int, error: str | None) -> None:
    """Отметка о проверке. После ошибки время последней удачной не меняем."""
    with get_session() as s:
        row = s.get(Check, draft_id) or Check(draft_id=draft_id)
        row.error = error
        if not error:
            row.at = utcnow()
        s.add(row)
        s.commit()


async def tick() -> int:
    """Возвращает число кампаний, которые не удалось проверить или остановить."""
    failed = 0
    with get_session() as s:
        found = s.execute(select(Draft, Plan.budget, Plan.platform, Business.user_id).join(Plan, Plan.id == Draft.plan_id)
                          .join(Business, Business.id == Plan.business_id)
                          .where(Draft.state == "saved", Draft.campaign_id.is_not(None))).all()
        broken_before = {c.draft_id for c in s.scalars(select(Check).where(Check.error.is_not(None)))}
    rows = []
    for d, budget, platform, user_id in found:  # только в подключённом сейчас кабинете: в чужой доступа нет
        pf = platforms.get(platform)
        acc = pf.account(user_id)
        if acc and acc.external_id == d.account_id:
            rows.append((d, budget, pf, acc, user_id))
    lost: dict[int, list[str]] = {}  # владелец → кампании, которые автопауза только что перестала проверять
    for d, budget, pf, acc, user_id in rows:
        why, error = None, None
        try:
            conn = pf.conn(acc)
            why = await why_stop(pf, conn, d, d.spec.get("approved") or budget)
            if why:
                await pf.suspend(conn, d.campaign_id)
                _event(d.id, "guard", f"кампания на паузе: {why}")
                log.warning("guard %s: пауза, %s", d.campaign_id, why)
                await telegram.send(user_id, f"Кампания № {d.campaign_id} поставлена на паузу: {why}.")
        except pf.NotFound:
            log.info("guard %s: кампании нет в кабинете, останавливать нечего", d.campaign_id)
        except UserError as e:
            error = str(e)
            log.warning("guard %s: %s", d.campaign_id, e)
        except Exception:
            error = "Внутренняя ошибка проверки."
            log.exception("guard %s", d.campaign_id)
        if error and why:
            _event(d.id, "guard_failed", f"{why}. {error}")
            # остановить нужно, а не вышло: владелец должен узнать сразу, не открывая сервис
            await telegram.send(user_id, f"Кампанию № {d.campaign_id} нужно остановить ({why}), но пауза не прошла: {error} "
                                         f"Поставьте её на паузу {pf.WHERE}.")
        elif error and d.id not in broken_before:
            lost.setdefault(user_id, []).append(f"№ {d.campaign_id}: {error}")
        _done(d.id, error)
        failed += bool(error)
    for user_id, items in lost.items():
        # Один раз при переходе «проверялась → не проверяется», а не каждый час: иначе владелец не узнает, что защиты нет
        await telegram.send(user_id, "Автопауза не может проверить кампании, пока это так — не остановит их при перерасходе.\n"
                            + "\n".join(items))
    log.info("guard: кампаний %s, с ошибкой %s", len(rows), failed)
    return failed


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    sys.exit(1 if asyncio.run(tick()) else 0)  # ненулевой код виден в истории запусков
