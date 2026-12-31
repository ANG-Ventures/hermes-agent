"""One real kanban notifier tick, and turns that ran, for the boomerang-wake tests, on the ``env`` of ``test_kanban_boomerang_wake_dispatch``."""
from __future__ import annotations

import asyncio

from gateway import kanban_boomerang_wake as ah
from hermes_constants import get_hermes_home
from hermes_state import SessionDB
from tests.waiting import async_wait_until


def tick(env) -> list:
    """One tick, then until each wake it took up has begun its child, waits for a slot or is over; the turns so far.

    A redispatched wake first reads its card again on a thread. ``asyncio.run`` ending with the tick would cancel it
    there, where a live gateway's loop goes on."""
    runner, mp = env["runner"], env["monkeypatch"]
    runner._running = True
    real_sleep, run_entry = asyncio.sleep, ah.run_entry
    begun: set = set()

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    async def begin(_runner, entry, state):
        begun.add(entry["key"])
        await run_entry(_runner, entry, state)

    def settled() -> bool:
        waiting = {t.entry["key"] for t in ah.wake_queue.QUEUE._waiting}
        return all(task.done() or key in begun | waiting for key, task in ah._INFLIGHT.items())

    async def go():
        await runner._kanban_notifier_watcher(interval=1)
        mp.setattr(asyncio, "sleep", real_sleep)
        await async_wait_until(settled, what="the tick's wakes to begin")

    mp.setattr(asyncio, "sleep", fake_sleep)
    mp.setattr(ah, "run_entry", begin)
    try:
        asyncio.run(go())
    finally:
        mp.setattr(asyncio, "sleep", real_sleep)
        mp.setattr(ah, "run_entry", run_entry)
    return env["adapter"].handled


def ran(env) -> None:
    """The home session ran every turn it took: its transcript has their text."""
    db = SessionDB(db_path=get_hermes_home() / "state.db")
    try:
        for turn in env["adapter"].handled:
            sid, key = (turn.metadata[k] for k in ("gateway_session_id", "gateway_session_key"))
            db.create_session(sid, source="discord", session_key=key)
            db.append_message(sid, "user", f"[Wed 08:12] {turn.text}")
    finally:
        db.close()
