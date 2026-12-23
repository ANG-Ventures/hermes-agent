"""The agent start line (t_5cacdb6f): while this host's run queue is long, every agent start waits in its own queue.

The rule itself is tested in hermes-home (scripts/tests/test_studio_agent_pause.py); here: every caller asks it."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import studio_agent_pause as sap
from hermes_cli.fleet_placement import admission
from hermes_cli.kanban_placement_reasons import PLACEMENT_WAIT_EVENT

from tests.cron.test_cron_lanes import _agent_job, _script_job, home as cron_home, vclock  # noqa: F401
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    _REAL_ALIVE, _REAL_RUN_ENTRY, _card, _claimed_entry, _resolved, _worker_close, ah, env,
)
from tests.tools.test_delegate_pool_placement import _Agent
from tests.hermes_cli.test_kanban_pause_hold import (  # noqa: F401  (fixtures + helpers of the base suite)
    _no_real_spawn, _plan, _runs, _set, _tick, home,
)

LINE = {"hold": 80, "release": 50, "start_cost": 3, "ramp_s": 180}


def _line(monkeypatch):
    value = [10.0]
    monkeypatch.setattr(admission, "_start_line", lambda root, hostname: LINE)
    monkeypatch.setattr(admission.os, "getloadavg", lambda: (value[0], 0.0, 0.0))
    return value


@pytest.fixture
def load(home, monkeypatch):
    """Set this host's load1: ``load[0] = 90``."""
    return _line(monkeypatch)


def _starts(home):
    p = home / admission.START_STATE_REL
    return len(json.loads(p.read_text(encoding="utf-8-sig"))["starts"]) if p.exists() else 0


def _cards(conn, n, body="do the thing"):
    return [kb.create_task(conn, title=f"c{i}", assignee="alpha", body=f"{body} {i}") for i in range(n)]


def _dispatch(conn):
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement.name if placement else "studio"))
        return 4242

    plan = _plan()
    plan.default_remote = True          # the live setting: kanban.placement.default: remote
    res = kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=64, spillover=plan, reconcile_orphans=False)
    return res, spawned


def test_a_pool_placed_card_is_held_by_this_hosts_load_and_keeps_its_place(home, load):
    with kb.connect_closing() as conn:
        first, second = _cards(conn, 2)
        before = dict(kb.get_task(conn, first).__dict__)
        load[0] = 90.0
        res, spawned = _dispatch(conn)
        assert spawned == [] and _starts(home) == 0
        assert all(sap.is_load_wait(res.placement_waits[t]) for t in (first, second))
        events = [(e.kind, e.payload) for e in kb.list_events(conn, first)]
        assert [p["code"] for k, p in events if k == PLACEMENT_WAIT_EVENT] == [admission.START_CODE]
        assert "load 90" in events[-1][1]["reason"]
        _dispatch(conn)
        assert len(kb.list_events(conn, first)) == len(events)                # one event per hold, not one per tick
        after = kb.get_task(conn, first).__dict__
        for k in ("status", "priority", "created_at", "consecutive_failures", "block_recurrences"):
            assert after.get(k) == before.get(k), k
        assert after["status"] == "ready" and _runs(conn, first) == 0
        assert sap.waiting_counts() == {"kanban": 2}
        load[0] = 60.0
        assert _dispatch(conn)[1] == []                                       # under hold, not yet under release
        load[0] = 49.0
        _res, spawned = _dispatch(conn)
        assert [t for t, _h in spawned] == [first, second]
        assert all(h != "studio" for _t, h in spawned) and _starts(home) == 2
        assert sap.waiting_counts() == {}


def test_one_tick_does_not_pass_a_burst_on_one_reading(home, load):
    with kb.connect_closing() as conn:
        cards = _cards(conn, 12)
        load[0] = 60.0                                       # room for (80 - 60) / 3 starts, the seventh reaches 80
        res, spawned = _dispatch(conn)
        assert len(spawned) == 7
        held = [t for t in cards if t in res.placement_waits]
        assert len(held) == 5 and all(sap.is_load_wait(res.placement_waits[t]) for t in held)


def test_a_review_run_is_held_with_a_visible_reason(home, load):
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _set(conn, tid, status="review")
        load[0] = 90.0
        res, spawned = _tick(conn, _plan())
        assert spawned == [] and sap.is_load_wait(res.placement_waits[tid])
        assert kb.get_task(conn, tid).status == "review"
        load[0] = 10.0
        assert [t for t, _h in _tick(conn, _plan())[1]] == [tid]


def test_the_kill_switch_file_lets_everything_start(home, load):
    load[0] = 500.0
    (home / "state").mkdir(exist_ok=True)
    (home / admission.START_OFF_REL).touch()
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        assert [t for t, _h in _dispatch(conn)[1]] == [tid]


def test_the_gate_state_the_board_prints_names_the_hold_and_the_waiting(home, load):
    from hermes_cli import kanban_load_gate as klg
    gate = klg.LoadGate({"enabled": True}, 32)
    load[0] = 90.0
    sap.sync_waiting("kanban", ["t_1", "t_2"])
    state = {**gate.snapshot(), "boards": {"default": {"ready": 2, "quota": 2, "starved_since": 1.0}}}
    line = klg.format_state_line(state)
    assert "New agent starts wait: studio_load (held since" in line and "waiting now: kanban 2" in line
    assert klg.format_board_starvation_lines(state) == []
    load[0] = 10.0
    assert "New agent starts wait" not in klg.format_state_line(gate.snapshot())


def test_a_delegated_child_waits_even_with_a_pool_host_free(home, load, monkeypatch):
    from tools import delegate_pool_placement as dpp
    monkeypatch.setattr(dpp, "PAUSE_POLL_S", 0.01)
    monkeypatch.setattr(dpp, "_try_place", lambda *a: pytest.fail("asked the pool while new starts wait here"))
    load[0], said, out = 90.0, [], {}
    t = threading.Thread(target=lambda: out.update(r=dpp.acquire(
        "sa-1", None, on_wait=lambda text, report: said.append((text, report)))), daemon=True)
    t.start()
    deadline = time.monotonic() + 30
    while len(said) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert t.is_alive() and sap.waiting_counts() == {"delegate": 1}
    assert said[0][0].startswith("waiting: studio_load (") and [r for _t, r in said[:3]] == [True, False, False]
    load[0] = 10.0
    t.join(30)
    lease, _note, outcome = out["r"]
    assert lease is None and outcome.reason != "cancelled" and _starts(home) == 1 and sap.waiting_counts() == {}


def test_a_waiting_child_can_be_cancelled(home, load):
    from tools import delegate_pool_placement as dpp
    load[0] = 90.0
    lease, note, outcome = dpp.acquire("sa-1", "pool", cancelled=lambda: True)
    assert lease is None and outcome.reason == "cancelled" and "cancelled" in note and _starts(home) == 0


@pytest.mark.parametrize("cancel", [False, True])
def test_a_child_that_waited_for_a_pool_host_is_checked_again(home, load, monkeypatch, cancel):
    from tools import delegate_pool_placement as dpp
    monkeypatch.setattr(dpp, "PAUSE_POLL_S", 0.01)
    lease, released, said = object(), [], []
    monkeypatch.setattr(dpp, "release", released.append)

    def place(*_a):
        assert _starts(home) == 0                                # not counted while it waits for a host
        load[0] = 90.0
        return lease, "note", dpp.Outcome("ace-ai", True)

    def on_wait(text, _report):
        said.append(text)
        if len(said) == 3:
            load[0] = 10.0

    monkeypatch.setattr(dpp, "_place", place)
    got, _note, outcome = dpp.acquire("sa-1", "pool", cancelled=lambda: cancel and load[0] == 90.0, on_wait=on_wait)
    if cancel:
        assert (got, outcome.reason, released, _starts(home)) == (None, "cancelled", [lease], 0)
    else:
        assert (got, outcome.host, released, _starts(home), len(said)) == (lease, "ace-ai", [], 1, 3)


def test_a_child_no_pool_host_took_is_not_a_start(home, load, monkeypatch):
    """``delegation.pool_placement: default`` fails such a child instead of running it here."""
    from tools import delegate_pool_placement as dpp
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_DEFAULT)
    monkeypatch.setattr(dpp, "_wait_for_pool", lambda *_a: (None, "Not started", dpp.Outcome(dpp.NOT_STARTED, True, "x")))
    assert dpp.acquire("sa-1", "pool")[2].host == dpp.NOT_STARTED and _starts(home) == 0


def test_a_background_unit_waits_as_queued_not_stalled_and_a_cancel_ends_the_wait(home, load, monkeypatch):
    from tools import async_delegation as ad
    monkeypatch.setattr(ad, "_START_POLL_S", 0.01)
    rec = {"delegation_id": "d1", "status": "running", "_started": True, "progress_fn": lambda: (1, False),
           "_progress_token": 1, "_progress_ts": 0.0}
    monkeypatch.setattr(ad, "_records", {"d1": rec})
    for end in ("load", "cancel"):
        rec.update(status="running", _started=True)
        load[0] = 90.0
        t = threading.Thread(target=ad._wait_for_start, args=("d1",), daemon=True)
        t.start()
        deadline = time.monotonic() + 30
        while rec["_started"] and time.monotonic() < deadline:
            time.sleep(0.01)
        with ad._records_lock:
            assert ad._sweep_stale_locked(time.time())[0] == []
        assert t.is_alive() and sap.waiting_counts() == {"delegate": 1}
        if end == "load":
            load[0] = 10.0
        else:
            rec["status"] = "cancelled"
        t.join(30)
        assert not t.is_alive() and sap.waiting_counts() == {}
    assert _starts(home) == 0                                # the children count themselves


def test_review_forks_wait_in_the_idle_queue(home, load):
    from agent.review_idle_queue import ReviewIdleQueue
    q = ReviewIdleQueue()
    q._ensure_thread = lambda: None
    q.enqueue(object(), "s1", {}, studio_paused=True)
    load[0] = 90.0
    assert q._pop_dispatchable() is None and sap.waiting_counts() == {"review": 1}
    load[0] = 10.0
    assert q._pop_dispatchable().session_key == "s1" and _starts(home) == 1 and sap.waiting_counts() == {}


@pytest.mark.parametrize("value, queued", [(90.0, True), (10.0, False)])
def test_a_finished_turn_queues_its_review_while_starts_wait(home, load, monkeypatch, value, queued):
    import run_agent
    from agent import review_idle_queue as riq
    load[0], sent, now = value, [], []
    monkeypatch.setattr(riq.QUEUE, "enqueue", lambda agent, key, kwargs, studio_paused=False: sent.append(studio_paused))
    agent = object.__new__(run_agent.AIAgent)
    agent.session_id = "s"
    monkeypatch.setattr(run_agent.AIAgent, "_spawn_background_review_now", lambda self, **kw: now.append(kw))
    agent._spawn_background_review([], focus="x", explicit=True)
    assert (sent, len(now), _starts(home)) == (([True], 0, 0) if queued else ([], 1, 1))


def test_curator_asks_too(home, load, monkeypatch):
    from agent import curator
    monkeypatch.setattr(curator, "is_enabled", lambda: True)
    monkeypatch.setattr(curator, "is_paused", lambda: False)
    monkeypatch.setattr(curator, "load_state", lambda: pytest.fail("read past the start line"))
    load[0] = 90.0
    assert curator.should_run_now() is False
    assert sap.is_load_wait(sap.start_wait())


def test_a_held_tick_is_not_a_stuck_dispatcher(home, load):
    from gateway import kanban_watchers as kw
    load[0] = 90.0
    with kb.connect_closing() as conn:
        _cards(conn, 2)
        res, spawned = _dispatch(conn)
    assert spawned == [] and kw._held_by_start_line(res)
    assert not kw._stall_streak_is_bad(True, False, [("default", res)])
    res.spawn_failed = ["t_1"]
    assert kw._stall_streak_is_bad(True, False, [("default", res)])                 # a real fault still counts


def test_a_recurring_agent_cron_job_waits_and_fires_on_release(cron_home, vclock, monkeypatch):
    from cron.scheduler import tick
    load, (clock, control) = _line(monkeypatch), vclock
    _script_job("s")
    _agent_job("a")
    clock.advance(301)

    def started():
        return sorted(r["name"] for r in map(json.loads, control.runs.read_text(encoding="utf-8-sig").splitlines())
                      if r["event"] == "start")

    load[0] = 90.0
    tick(verbose=False, sync=True)
    assert started() == ["s"]
    load[0] = 10.0
    tick(verbose=False, sync=True)
    assert started() == ["a", "s"]


# -- a boomerang wake child that waits ------------------------------------------------------

def _wake(env, monkeypatch, behavior):
    """A claimed handback whose child takes the real ``_run_single_child``: ``(entry, load, start, its agent)``."""
    from tools import delegate_pool_placement as dpp
    from tools import delegate_tool as dt
    load = _line(monkeypatch)
    monkeypatch.setattr(dpp, "PAUSE_POLL_S", 0.01)
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    parent = _Agent(None, depth=0)
    agent = _Agent("sa-wake", parent=parent, behavior=behavior)

    def child(_parent, goal, _mode):
        out = dt._run_single_child(0, goal, agent, parent)
        return out["status"], str(out.get("summary") or out.get("error"))

    monkeypatch.setattr(ah, "_alive", _REAL_ALIVE)
    monkeypatch.setattr(ah, "parent_resolver", lambda *_a, **_k: _resolved())
    monkeypatch.setattr(ah, "run_child", child)

    def start():
        ah._INFLIGHT[entry["key"]] = asyncio.ensure_future(
            _REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))

    return entry, load, start, agent


async def _until(cond):
    deadline = time.monotonic() + 30
    while not cond():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)


def test_a_held_handback_child_spends_no_budget_until_it_starts(env, monkeypatch):
    """A hold longer than the 45 minutes cancelled the child as lost and woke the home chat on the busy host."""
    started, finish, cancelled = threading.Event(), threading.Event(), []

    def behavior(_self):
        started.set()
        finish.wait(30)
        return {"final_response": "x", "completed": True, "api_calls": 1}

    entry, load, start, agent = _wake(env, monkeypatch, behavior)
    state = ah.BoomerangWakeState()
    state.update_claim(entry["key"], claimed_at=time.time() - 5 * 3600)
    monkeypatch.setattr(ah, "cancel_child", lambda e: cancelled.append(1) or finish.set() or True)

    async def go():
        load[0] = 190.0
        start()
        await _until(lambda: getattr(agent, "_start_waited_at", None))
        assert await ah.reconcile(env["runner"], cancel_wait_s=5) == 0
        claim = state.get_claim(entry["key"])
        assert claim["state"] == ah.STATE_RUNNING and not started.is_set() and env["adapter"].handled == []
        assert ah._restart_refusal(claim, state, time.time()) is None       # a restart in the hold redispatches it
        load[0] = 10.0
        await _until(started.is_set)
        now = time.time()
        assert await ah.reconcile(env["runner"], now=now + 44 * 60, cancel_wait_s=5) == 0 and cancelled == []
        assert await ah.reconcile(env["runner"], now=now + 46 * 60, cancel_wait_s=5) == 1   # a hung child still ends
        await ah._INFLIGHT[entry["key"] + "#cancel"]
        await ah._INFLIGHT[entry["key"]]

    asyncio.run(go())
    claim = state.get_claim(entry["key"])
    assert cancelled == [1] and (claim["outcome"], claim["reason"]) == ("lost", "timeout")


def test_held_handback_children_leave_the_gateways_threads_free(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    entry, load, start, agent = _wake(
        env, monkeypatch, lambda _self: {"final_response": "x", "completed": True, "api_calls": 1})

    async def go():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        load[0] = 190.0
        start()
        try:
            await _until(lambda: getattr(agent, "_start_waited_at", None))
            assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 5) == "free"
        finally:
            load[0] = 10.0
        await ah._INFLIGHT[entry["key"]]

    asyncio.run(go())
