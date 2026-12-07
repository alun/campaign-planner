"""Воркер очереди задач на отдельном поде (specs/task-queue.md, Т-2): python -m app.worker.

Тот же раннер, что в `app/jobs.py`, но вне веб-процесса: свой под, своя память, перезапускается отдельно. Миграции не
применяет — это делает веб-под. По SIGTERM (деплой, удаление пода) текущая задача сразу возвращается в очередь.
"""

import asyncio
import logging
import signal

from app import jobs

log = logging.getLogger("shoutout.worker")


async def main() -> None:
    task = asyncio.create_task(jobs.loop())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        log.info("воркер остановлен")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main())
