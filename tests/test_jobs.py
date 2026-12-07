import asyncio
from datetime import timedelta

import pytest

from app import jobs
from app.db import Job, get_session, init_db


@pytest.fixture
def queue(monkeypatch):
    """Пустая очередь, подменённый обработчик и Telegram: проверяем раннер, а не запись в Директ."""
    init_db()
    with get_session() as s:
        s.query(Job).delete()
        s.commit()
    state = {"sent": [], "run": None}

    async def handler(p, job_id):
        return await state["run"](p, job_id)

    async def send(user_id, text):
        state["sent"].append((user_id, text))
    monkeypatch.setitem(jobs.HANDLERS, "t", handler)
    monkeypatch.setitem(jobs.TEXTS, "t", lambda p, result, error: f"ошибка: {error}" if error else f"готово: {result}")
    monkeypatch.setattr(jobs.telegram, "send", send)
    return state


def _expire(job_id):
    with get_session() as s:
        s.get(Job, job_id).lease_until = jobs._now() - timedelta(seconds=1)
        s.commit()


def test_done_notifies_owner(queue):
    async def ok(p, job_id):
        return {"n": 1}
    queue["run"] = ok
    job_id = jobs.enqueue("t", {"user_id": 7})
    asyncio.run(jobs._run(jobs._claim()))
    assert jobs.status(job_id)["status"] == "done"
    assert queue["sent"] == [(7, "готово: {'n': 1}")]
    assert jobs._claim() is None


def test_failed_after_retries_notifies_once(queue):
    async def bad(p, job_id):
        raise RuntimeError("сломалось")
    queue["run"] = bad
    job_id = jobs.enqueue("t", {"user_id": 7})
    for _ in range(jobs.MAX_ATTEMPTS):
        asyncio.run(jobs._run(jobs._claim()))
    st = jobs.status(job_id)
    assert (st["status"], st["error"]) == ("failed", "сломалось")
    assert queue["sent"] == [(7, "ошибка: сломалось")]


def test_no_user_no_message(queue):
    async def ok(p, job_id):
        return {}
    queue["run"] = ok
    jobs.enqueue("t", {})
    asyncio.run(jobs._run(jobs._claim()))
    assert queue["sent"] == []


def test_stale_worker_does_not_overwrite(queue):
    """Аренда истекла, задачу забрал второй воркер: первый, досчитав, итог не пишет и не уведомляет."""
    job_id = jobs.enqueue("t", {"user_id": 7})
    first = jobs._claim()
    _expire(job_id)
    second = jobs._claim()
    assert second["id"] == job_id and second["attempts"] == first["attempts"] + 1

    async def late(p, jid):
        return {"by": "first"}
    queue["run"] = late
    asyncio.run(jobs._run(first))
    assert jobs.status(job_id)["status"] == "running" and queue["sent"] == []

    async def fresh(p, jid):
        return {"by": "second"}
    queue["run"] = fresh
    asyncio.run(jobs._run(second))
    assert jobs.status(job_id)["result"] == {"by": "second"}
    assert len(queue["sent"]) == 1


def test_stop_returns_job_without_spending_attempt(queue):
    """SIGTERM посреди задачи: задача сразу снова в очереди, попытка не списана."""
    started = asyncio.Event()

    async def slow(p, job_id):
        started.set()
        await asyncio.sleep(60)
    queue["run"] = slow
    job_id = jobs.enqueue("t", {"user_id": 7})

    async def scenario():
        task = asyncio.create_task(jobs._run(jobs._claim()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    with get_session() as s:
        job = s.get(Job, job_id)
        assert (job.status, job.attempts, job.lease_until) == ("queued", 0, None)
    assert queue["sent"] == []


def test_geo_text():
    p = {"campaign_id": "55", "segments": [{"x": 1}]}
    assert jobs._geo_text(p, {"groups": 3, "cleared": False}, None) == \
        "Кампания № 55. Регион на карте сохранён во всех группах (3)."
    assert jobs._geo_text({"campaign_id": "55", "segments": []}, {"groups": 3, "cleared": True}, None) == \
        "Кампания № 55. Регион на карте убран во всех группах (3)."
    assert jobs._geo_text(p, None, "нет сессии") == "Кампания № 55. Сохранить регион на карте не удалось: нет сессии"
