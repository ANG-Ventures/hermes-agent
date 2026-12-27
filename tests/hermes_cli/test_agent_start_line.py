"""The agent start line (t_5cacdb6f): while this host's run queue is long, kanban workers wait in their own queue,
and recurring agent cron jobs do when studio_agent_pause.hold_cron_jobs is on. Nothing else asks it.

The rule itself is tested in hermes-home (scripts/tests/test_studio_agent_pause.py)."""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import studio_agent_pause as sap
from hermes_cli.fleet_placement import admission
from hermes_cli.kanban_placement_reasons import PLACEMENT_WAIT_EVENT

from tests.cron.test_cron_lanes import _agent_job, _script_job, home as cron_home, vclock  # noqa: F401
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
    from hermes_cli.config import get_config_path
    load, (clock, control) = _line(monkeypatch), vclock
    exempt = _agent_job("listed")["id"]
    with get_config_path().open("a", encoding="utf-8") as fh:   # vclock's home here is the kanban suite's
        fh.write(f'studio_agent_pause:\n  hold_cron_jobs: true\n  exempt_cron_jobs: ["{exempt}"]\n')
    _script_job("s")
    _agent_job("a")
    clock.advance(301)

    def started():
        return sorted(r["name"] for r in map(json.loads, control.runs.read_text(encoding="utf-8-sig").splitlines())
                      if r["event"] == "start")

    load[0] = 90.0
    tick(verbose=False, sync=True)
    assert started() == ["listed", "s"]
    load[0] = 10.0
    tick(verbose=False, sync=True)
    assert started() == ["a", "listed", "s"]


# -- recording mode (t_f906ef9e) ----------------------------------------------------

def _record(root, **extra):
    p = root / "state" / sap.MARKER_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"reason": "filming", "by": "ace", "at": 0, "until": None, "mode": "recording", **extra}))
    return p


def test_a_recording_holds_a_pool_placed_card_at_any_load_until_its_end_time(home, load):
    import time
    from gateway import kanban_watchers as kw
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _record(home, until=time.time() + 3600)
        res, spawned = _dispatch(conn)
        assert spawned == [] and sap.is_wait(res.placement_waits[tid]) and _starts(home) == 0
        assert not sap.is_load_wait(res.placement_waits[tid])   # no "start it now with admit" wake while he films
        assert kw._held_by_start_line(res)
        _record(home, until=time.time() - 1)                    # nobody removed the file: the time ends it
        _res, spawned = _dispatch(conn)
        assert [t for t, _h in spawned] == [tid] and spawned[0][1] != "studio"


def test_a_manual_pause_still_lets_a_pool_placed_card_start(home, load):
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _record(home, mode="manual", cron_hold=["x"])
        assert sap.held_cron_jobs() == frozenset()
        _res, spawned = _dispatch(conn)
        assert [t for t, _h in spawned] == [tid]


def test_a_listed_cron_job_skips_its_slots_and_is_not_caught_up(cron_home, vclock):
    from cron.scheduler import tick
    clock, control = vclock
    held = _script_job("held")
    _script_job("other")

    def started():
        if not control.runs.exists():
            return []
        return sorted(r["name"] for r in map(json.loads, control.runs.read_text(encoding="utf-8-sig").splitlines())
                      if r["event"] == "start")

    marker = _record(sap.marker_path().parent.parent, cron_hold=[held["id"]])
    clock.advance(301)
    tick(verbose=False, sync=True)
    assert started() == ["other"]
    marker.unlink()
    tick(verbose=False, sync=True)
    assert started() == ["other"]                               # the skipped slot is gone
    clock.advance(301)
    tick(verbose=False, sync=True)
    assert started() == ["held", "other", "other"]


def test_a_start_without_a_durable_queue_is_never_held(home, load, monkeypatch):
    """Operator ruling 12-23: a gateway restart would lose a held child, wake or review for good."""
    import run_agent
    from agent.review_idle_queue import ReviewIdleQueue
    from tools import delegate_pool_placement as dpp
    load[0], now = 500.0, []
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    assert dpp.acquire("sa-1", None, cancelled=lambda: True)[2].reason != "cancelled"
    q = ReviewIdleQueue()
    q._ensure_thread = lambda: None
    q.enqueue(object(), "s1", {}, studio_paused=True)
    assert q._pop_dispatchable().session_key == "s1"
    agent = object.__new__(run_agent.AIAgent)
    agent.session_id = "s"
    monkeypatch.setattr(run_agent.AIAgent, "_spawn_background_review_now", lambda self, **kw: now.append(kw))
    agent._spawn_background_review([], focus="x", explicit=True)
    assert len(now) == 1 and _starts(home) == 0 and sap.waiting_counts() == {}
