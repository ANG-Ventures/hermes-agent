"""Wake children that wait for their start leave the gateway's own threads free (t_5cacdb6f)."""

from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor

from hermes_cli import studio_agent_pause as sap
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    _REAL_ALIVE, _REAL_RUN_ENTRY, _card, _claimed_entry, _resolved, _worker_close, ah, env,
)
from tests.tools.test_delegate_pool_placement import _Agent


def test_wake_children_held_by_the_studio_pause_leave_the_gateways_threads_free(env, monkeypatch):
    from tools import delegate_pool_placement as dpp
    from agent.subagents import spawn as dt
    waits, tell_wait = [], dpp._tell_wait
    monkeypatch.setattr(dpp, "PAUSE_POLL_S", 0.01)
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    monkeypatch.setattr(dpp, "_try_place", lambda *_a: dpp.Refusal("no_capacity", "full"))
    monkeypatch.setattr(dpp, "_tell_wait", lambda *a: waits.append(1) or tell_wait(*a))
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    parent = _Agent(None, depth=0)
    agent = _Agent("sa-wake", parent=parent,
                   behavior=lambda _self: {"final_response": "x", "completed": True, "api_calls": 1})

    def child(_parent, goal, _mode):
        out = dt._run_single_child(0, goal, agent, parent)
        return out["status"], str(out.get("summary") or out.get("error"))

    monkeypatch.setattr(ah, "_alive", _REAL_ALIVE)
    monkeypatch.setattr(ah, "parent_resolver", lambda *_a, **_k: _resolved())
    monkeypatch.setattr(ah, "run_child", child)
    pause = sap.marker_path()
    pause.parent.mkdir(parents=True, exist_ok=True)
    pause.write_text(json.dumps({"reason": "t", "by": "t", "at": 0, "until": None, "mode": "manual"}), encoding="utf-8")

    async def go():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        run = asyncio.ensure_future(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
        ah._INFLIGHT[entry["key"]] = run
        try:
            deadline = time.monotonic() + 30
            while not waits:
                assert time.monotonic() < deadline and not run.done()
                await asyncio.sleep(0.01)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 5) == "free"
        finally:
            pause.unlink()
            await run

    asyncio.run(go())
