"""Автопауза: не вышел ли расход за утверждённое и не поменяли ли бюджет в кабинете. Может только поставить на паузу.

Запускается раз в час отдельно от веб-приложения: python -m app.guard (CronJob в Kubernetes или обычный cron).
"""

import asyncio
import logging
import sys

from sqlalchemy import select

from app import direct, reports, telegram
from app.crypto import decrypt
from app.db import AdAccount, Business, Check, Draft, Plan, get_session, utcnow
from app.errors import UserError
from app.launch import _event

log = logging.getLogger("shoutout.guard")
STOP = 0.95  # лимит в Директе — 90% утверждённого, поэтому 95% означает, что он не сработал; остаток — на задержку статистики
MONEY = {"бюджет или срок", "предел цены клика", "показы на сайтах-партнёрах"}


async def why_stop(token: str, d: Draft, approved: int) -> str | None:
    """Почему кампанию нужно остановить. Невключённые не проверяем."""
    if (await direct.status(token, d.campaign_id))["State"] != "ON":
        return None
    spent = await reports.spent(token, d.campaign_id)
    if spent >= approved * STOP:
        return f"потрачено {spent:.0f} ₽ из {approved} ₽"
    changed = MONEY & set(await direct.check(token, d.campaign_id, d.spec, d.geo))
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
        rows = s.execute(select(Draft, Plan.budget, AdAccount.access_token_enc, AdAccount.user_id).join(Plan, Plan.id == Draft.plan_id)
                         .join(Business, Business.id == Plan.business_id)
                         .join(AdAccount, (AdAccount.user_id == Business.user_id) & (AdAccount.external_id == Draft.account_id))
                         .where(Draft.state == "saved", Draft.campaign_id.is_not(None))).all()
    for d, budget, enc, user_id in rows:
        why, error = None, None
        try:
            token = decrypt(enc)
            why = await why_stop(token, d, d.spec.get("approved") or budget)
            if why:
                await direct.switch(token, d.campaign_id, "suspend")
                _event(d.id, "guard", f"кампания на паузе: {why}")
                log.warning("guard %s: пауза, %s", d.campaign_id, why)
                await telegram.send(user_id, f"Кампания № {d.campaign_id} поставлена на паузу: {why}.")
        except direct.NotFound:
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
                                         "Поставьте её на паузу в Директе.")
        _done(d.id, error)
        failed += bool(error)
    log.info("guard: кампаний %s, с ошибкой %s", len(rows), failed)
    return failed


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    sys.exit(1 if asyncio.run(tick()) else 0)  # ненулевой код виден в истории запусков
