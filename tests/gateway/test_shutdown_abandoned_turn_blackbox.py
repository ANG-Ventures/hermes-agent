"""Gateway shutdown must leave a blackbox ``turns`` row for turns it abandons.

When the restart drain and the post-interrupt settle window both expire, a
turn blocked in a provider stream or a tool never returns from
``run_conversation`` before the process exits. Neither ``finalize_turn`` nor
the ``run_agent`` backstop fires, so Blackbox kept ``turn_api_calls`` rows with
no parent ``turns`` row (blackbox-orphan-guard, 2026-09-27 13:00:57 /
19:01:53 / 23:57:50 and 2026-09-28 07:27:41: every default-profile orphan
lines up with a ``Gateway drain timed out`` restart; t_8a327955).

Shutdown fires ``on_turn_abandoned`` (observers only), never ``on_session_end``
(whose consumers tear things down). Blackbox writes a provisional interrupted
row from its own per-call ledger; a real row written later supersedes it.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent.usage_pricing import CanonicalUsage
from gateway.run import GatewayRunner
from plugins import blackbox
from plugins.blackbox import orphans, store

HOOKS: list = []


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: {
        "enabled": True, "alerts_enabled": False, "record_subagents": True,
        "retention_days": 3650,
    })
    store._connect().close()
    monkeypatch.setattr(blackbox, "_provisional_turns", {})
    HOOKS.clear()

    from hermes_cli import lifecycle

    def invoke_hook(name, **kwargs):  # like the real one: non-None callback results
        HOOKS.append(name)
        result = None
        if name == "on_session_end":
            result = blackbox._on_session_end(**kwargs)
        elif name == "on_turn_abandoned":
            result = blackbox._on_turn_abandoned(**kwargs)
        return [] if result is None else [result]

    monkeypatch.setattr(lifecycle, "invoke_hook", invoke_hook)
    return store._db_path()


def _agent(turn_id, *, children=()):
    return SimpleNamespace(
        session_id=turn_id.split(":")[0], _current_turn_id=turn_id,
        _current_task_id=turn_id.split(":")[1], model="claude-opus-5-5",
        platform="discord", provider="claude-bpr", context_compressor=None,
        _blackbox_turn_calls=(turn_id, []), _session_messages=None,
        _chat_id="chan-1",
        _active_children=list(children), _active_children_lock=threading.Lock(),
    )


def _in_flight_call(turn_id, http_status=None, *, seq=0, input_tokens=10):
    blackbox._on_session_start(session_id=turn_id.split(":")[0])
    blackbox.record_api_call(
        turn_id=turn_id, seq=seq, ts=100.0 + seq, provider="claude-bpr",
        model="claude-opus-5-5",
        usage=CanonicalUsage(input_tokens=input_tokens, output_tokens=5),
        api_mode="anthropic_messages", sub_key=None, attribution="wire",
        http_status=http_status, relay_synthetic=False, route_id=None,
    )


def _orphan_ids(db):
    with sqlite3.connect(db) as conn:
        return sorted(t for t, _ts, _e in orphans.orphan_turns(conn, since=0, settle_before=1e12))


def _row(db, turn_id, cols):
    with sqlite3.connect(db) as conn:
        return conn.execute(f"SELECT {cols} FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()


def _runner(monkeypatch, *, restart=True):
    async def _noop(self, *a, **k):
        return None

    monkeypatch.setattr(GatewayRunner, "_finalize_session_off_loop", _noop)
    monkeypatch.setattr(GatewayRunner, "_cleanup_agent_resources_off_loop", _noop)
    runner = object.__new__(GatewayRunner)
    runner._restart_requested = restart
    runner.adapters = {}
    return runner


def _shutdown(runner, active):
    asyncio.run(runner._finalize_shutdown_agents(active))


def test_abandoned_turns_and_subagents_get_interrupted_turn_rows(ledger, monkeypatch):
    parent_tid = "20260921_002254_3f4af45e:0284cf38:5bd9a12b"
    child_tid = "20260921_002254_3f4af45e:sa-0-e6d1a4a8:2dce5ec3"
    _in_flight_call(parent_tid)
    _in_flight_call(child_tid, http_status=200)
    child = _agent(child_tid)
    parent = _agent(parent_tid, children=[child])
    assert _orphan_ids(ledger) == sorted([parent_tid, child_tid]), "precondition"

    _shutdown(_runner(monkeypatch), {"k": parent})

    assert _orphan_ids(ledger) == []
    assert _row(ledger, parent_tid, "interrupted")[0] == 1
    assert _row(ledger, child_tid, "interrupted")[0] == 1
    # Provisional: the real per-turn marker stays unset so a late unwind wins.
    assert getattr(parent, "_session_end_emitted_turn_id", None) is None


def test_shutdown_never_fires_on_session_end_for_a_live_turn(ledger, monkeypatch):
    """on_session_end consumers tear down (disk-cleanup, meet hangup)."""
    tid = "20260927_181411_30304c67:3f8c4d10:55b7f62b"
    _in_flight_call(tid, http_status=200)
    _shutdown(_runner(monkeypatch), {"k": _agent(tid)})
    assert HOOKS == ["on_turn_abandoned"]


def test_row_usage_comes_from_the_per_call_ledger(ledger, monkeypatch):
    """Billed calls the loop never accepted are in turn_api_calls; count them."""
    tid = "20260928_113709_739608:4fad7ed1:abea944d"
    _in_flight_call(tid, http_status=200, seq=0, input_tokens=10)
    _in_flight_call(tid, http_status=200, seq=1, input_tokens=32)
    agent = _agent(tid)
    agent._billed_unaccounted = parked = [{"turn_id": tid}]

    _shutdown(_runner(monkeypatch), {"k": agent})

    assert _row(ledger, tid, "api_calls, input_tokens, output_tokens") == (2, 42, 10)
    assert parked == [{"turn_id": tid}], "the live turn still owns the parked list"


def test_subagent_attribution_survives_without_accumulated_calls(ledger, monkeypatch):
    tid = "20260926_015422_37a3b5:sa-1-adeeffc8:856809be"
    _in_flight_call(tid, http_status=200)
    child = _agent(tid)
    child._blackbox_is_subagent = True
    child._blackbox_parent_turn_id = "parent:turn:1"
    child._blackbox_depth = 1

    _shutdown(_runner(monkeypatch), {"k": child})

    assert _row(ledger, tid, "is_subagent, parent_turn_id, depth, api_calls") == (
        1, "parent:turn:1", 1, 1)


def test_provisional_row_keeps_the_channel_latest_turn_pointer(ledger, monkeypatch):
    new_tid = "20260927_183134_b6f8858a:new:00000001"
    blackbox._on_session_start(session_id="20260927_183134_b6f8858a")
    blackbox._on_session_end(session_id="20260927_183134_b6f8858a", turn_id=new_tid,
                             model="m", platform="discord", provider="p",
                             chat_id="chan-1", user_message="u", final_response="f",
                             turn_usage=None)
    old_tid = "20260927_183134_b6f8858a:old:00000000"
    _in_flight_call(old_tid, http_status=200)

    _shutdown(_runner(monkeypatch), {"k": _agent(old_tid)})

    assert _orphan_ids(ledger) == []
    with sqlite3.connect(ledger) as conn:
        assert conn.execute(
            "SELECT turn_id FROM last_turn WHERE platform = ? AND chat_id = ?",
            ("discord", "chan-1")).fetchone() == (new_tid,)


def test_provisional_row_never_replaces_an_existing_real_row(ledger, monkeypatch):
    sid = "20260927_164646_25b828"
    tid = sid + ":4560194f:30f202b5"
    blackbox._on_session_start(session_id=sid)
    blackbox._on_session_end(session_id=sid, turn_id=tid, interrupted=False,
                             model="m", platform="discord", provider="p",
                             user_message="u", final_response="done", turn_usage=None)
    blackbox._on_turn_abandoned(session_id=sid, turn_id=tid, reason="gateway_restart",
                                model="m", platform="discord", provider="p")
    assert _row(ledger, tid, "interrupted, final_text") == (0, "done")


def test_turn_that_already_emitted_is_not_re_emitted(ledger, monkeypatch):
    tid = "20260927_135358_92971ac4:2ba7799a:dc65d5fb"
    done = _agent(tid)
    done._session_end_emitted_turn_id = tid
    idle = _agent(tid)
    idle._current_turn_id = None

    _shutdown(_runner(monkeypatch), {"a": done, "b": idle})

    assert HOOKS == []


def test_turn_that_unwinds_after_shutdown_emit_supersedes_it(ledger, monkeypatch):
    from agent.turn_finalizer import emit_unfinalized_session_end

    tid = "20260927_181411_30304c67:3f8c4d10:55b7f62b"
    _in_flight_call(tid, http_status=200)
    agent = _agent(tid)
    _shutdown(_runner(monkeypatch), {"k": agent})
    # A second shutdown pass does not re-emit the same provisional row.
    HOOKS.clear()
    _shutdown(_runner(monkeypatch), {"k": agent})
    assert HOOKS == []

    # The turn then unwinds through an early return: the run_agent backstop
    # must still fire and replace the provisional interrupted row.
    assert emit_unfinalized_session_end(
        agent, tid, result={"completed": True, "final_response": "done"}
    ) is True
    assert _row(ledger, tid, "interrupted")[0] == 0
    assert agent._session_end_done_turn_id == tid  # set once on_session_end returned (aa4da913768d)


def test_the_exit_still_names_a_turn_whose_own_row_the_store_refused(ledger, monkeypatch):
    """Its on_session_end returned, but the late retry waits 5 s and the process may be gone by then."""
    from agent.turn_finalizer import emit_unfinalized_session_end
    from gateway import run_exit_backstop as backstop

    tid = "20260927_181411_30304c67:3f8c4d10:55b7f62c"
    _in_flight_call(tid, http_status=200)
    agent, insert, refuse = _agent(tid), store.insert_turn, [True]
    monkeypatch.setattr(store, "insert_turn", lambda *a, **k: False if refuse else insert(*a, **k))
    monkeypatch.setattr(blackbox, "_insert_turn_late", lambda _record: None)
    monkeypatch.setattr(backstop, "_turn_records", None)
    _shutdown(_runner(monkeypatch), {"k": agent})
    _future, missing = backstop._turn_records
    finished = {"completed": True, "final_response": "done"}
    assert emit_unfinalized_session_end(agent, tid, result=finished) is True
    assert agent._session_end_done_turn_id == tid
    assert missing() == [tid]

    refuse.clear()
    agent._session_end_emitted_turn_id = None
    assert emit_unfinalized_session_end(agent, tid, result=finished) is True
    assert missing() == []


def test_provisional_blackbox_record_keeps_live_session_state(ledger, monkeypatch):
    sid = "20260927_164338_fe9027"
    tid = sid + ":91e688c1:3cf9fd87"
    _in_flight_call(tid, http_status=200)
    blackbox._session_state(sid)["tools"].append("terminal")
    blackbox._on_turn_abandoned(session_id=sid, turn_id=tid, reason="gateway_restart",
                                model="m", platform="discord", provider="p")
    assert blackbox._sessions[sid]["tools"] == ["terminal"]


def test_abandoned_emit_does_not_settle_billed_responses_of_a_live_turn(ledger, monkeypatch):
    import agent.conversation_loop as loop

    settled = []
    monkeypatch.setattr(loop, "_settle_unaccepted_billed_responses",
                        lambda *a, **k: settled.append(a))
    tid = "20260924_121319_7e96dd9c:7ca4180a:45a30131"
    _in_flight_call(tid)
    _shutdown(_runner(monkeypatch), {"k": _agent(tid)})
    assert settled == []
    assert _orphan_ids(ledger) == []


def test_agent_started_after_drain_snapshot_is_covered(ledger, monkeypatch):
    tid = "20260927_135358_92971ac4:2ba7799a:dc65d5fb"
    _in_flight_call(tid, http_status=200)
    runner = _runner(monkeypatch)
    late = _agent(tid)
    runner._snapshot_running_agents = lambda: {"late": late}

    _shutdown(runner, {})

    assert _orphan_ids(ledger) == []


@pytest.mark.parametrize("registry", ["_active_run_agents", "_shutdown_interruptible_agents"])
def test_api_server_agents_are_covered(ledger, monkeypatch, registry):
    from gateway.config import Platform

    tid = "20260928_094807_1b51c4:fb588fe4:b677bdac"
    _in_flight_call(tid, http_status=200)
    runner = _runner(monkeypatch, restart=False)
    agent = _agent(tid)
    regs = {"_active_run_agents": {}, "_shutdown_interruptible_agents": {}}
    regs[registry] = {id(agent): agent}
    runner.adapters = {Platform.API_SERVER: SimpleNamespace(**regs)}

    _shutdown(runner, {})

    assert _orphan_ids(ledger) == []


def test_in_flight_cron_agents_are_covered(ledger, monkeypatch):
    from cron import scheduler

    tid = "cron_20e2aab221f3_20260925_223621:b9b2a2fd:bd018edd"
    _in_flight_call(tid, http_status=200)
    agent = _agent(tid)
    monkeypatch.setitem(scheduler._live_cron_agents, id(agent), agent)

    _shutdown(_runner(monkeypatch), {})

    assert _orphan_ids(ledger) == []


def test_in_flight_background_review_of_an_idle_parent_is_covered(ledger, monkeypatch):
    """2026-09-29 14:04: review fork ``...:c8656124`` of the idle #apollo agent
    was mid-turn at SIGTERM; its parent was in no running map, so the fork's
    calls orphaned (t_ab2f510b)."""
    from agent import background_review as br

    tid = "20260927_135034_52aefa:1e881602-d57f-47b0-9ed1-5dc4e5ad213f:c8656124"
    _in_flight_call(tid, http_status=200)
    fork = _agent(tid)
    monkeypatch.setitem(br._live_review_agents, id(fork), fork)

    _shutdown(_runner(monkeypatch), {})

    assert _orphan_ids(ledger) == []
    assert _row(ledger, tid, "interrupted")[0] == 1
    assert HOOKS == ["on_turn_abandoned"]


def test_provisional_emit_waiting_on_a_real_finalize_stands_down(ledger, monkeypatch):
    """Real finalize holds the per-agent emit lock; the shutdown emit must
    block, then see the real marker and write nothing after the real row."""
    from agent import turn_finalizer as tf

    tid = "20260927_164338_fe9027:91e688c1:3cf9fd87"
    agent = _agent(tid)
    lock = tf._session_end_lock(agent)
    result = {}
    with lock:
        t = threading.Thread(target=lambda: result.setdefault(
            "r", tf.emit_abandoned_session_ends([agent], "gateway_restart")))
        t.start()
        t.join(0.3)
        assert t.is_alive(), "provisional emit must wait on the lock"
        # Real finalize, mid-flight: marker set before its hook returns.
        agent._session_end_emitted_turn_id = tid
    t.join(5)
    assert result["r"] == 0
    assert HOOKS == []
    assert getattr(agent, "_session_end_abandoned_turn_id", None) is None


def test_provisional_emit_skips_when_agent_moved_to_a_newer_turn(ledger, monkeypatch):
    from agent import turn_finalizer as tf

    old = "20260927_233124_398b4d:ad3f5e38:2af4faa5"
    agent = _agent(old)
    agent._current_turn_id = old + "-next"
    assert tf.emit_session_end(
        agent, turn_id=old, effective_task_id="t", completed=False, failed=False,
        interrupted=True, turn_exit_reason="gateway_restart",
        original_user_message=None, final_response="", provisional=True,
    ) is False
    assert HOOKS == []


def test_abandoned_turn_is_written_to_the_profile_it_ran_in(ledger, tmp_path, monkeypatch):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    prof = tmp_path / "profiles" / "p1"
    prof.mkdir(parents=True)
    tid = "20260927_122252_9388b5:4a38b91b:1cdf366b"
    tok = set_hermes_home_override(str(prof))
    try:
        store._connect().close()
        prof_db = store._db_path()
        _in_flight_call(tid, http_status=200)
    finally:
        reset_hermes_home_override(tok)
    assert _orphan_ids(prof_db) == [tid], "precondition"
    agent = _agent(tid)
    agent._turn_home = (tid, str(prof))

    _shutdown(_runner(monkeypatch), {"k": agent})

    assert _orphan_ids(prof_db) == []
    assert _row(ledger, tid, "1") is None


def _raw_call(db, turn_id, seq, *, inp, out, lane_family=None, parent_call_id=None):
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO turn_api_calls (turn_id, seq, ts, provider, model, input_tokens, "
            "output_tokens, cache_read, cache_write, reasoning, http_status, lane_family, "
            "parent_call_id) VALUES (?, ?, ?, 'claude-bpr', 'claude-opus-5-5', ?, ?, ?, ?, 0, 200, ?, ?)",
            (turn_id, seq, 100.0 + seq, inp, out, None if inp is None else 0,
             None if inp is None else 0, lane_family, parent_call_id),
        )


def test_ledger_rollup_is_main_lane_only_and_null_is_unknown(ledger, monkeypatch):
    tid = "20260925_184925_583448ba:20260925_184925_583448ba:5ce1d232"
    _raw_call(ledger, tid, 0, inp=10, out=1)
    _raw_call(ledger, tid, 1, inp=500, out=50, lane_family="aux")
    _raw_call(ledger, tid, 2, inp=700, out=70, parent_call_id=1)
    usage = store.ledger_turn_usage(tid)
    assert (usage["api_calls"], usage["input_tokens"], usage["usage_unknown"]) == (1, 10, False)

    _raw_call(ledger, tid, 3, inp=None, out=None)
    usage = store.ledger_turn_usage(tid)
    assert usage["api_calls"] == 2
    assert usage["usage_unknown"] is True and usage["input_tokens_unknown"] is True


def test_call_landing_after_the_provisional_row_refreshes_it(ledger, monkeypatch):
    tid = "20260926_015422_041c59:20260926_015422_041c59:6c20bf72"
    _in_flight_call(tid, http_status=200, seq=0, input_tokens=10)
    _shutdown(_runner(monkeypatch), {"k": _agent(tid)})
    assert _row(ledger, tid, "api_calls, input_tokens") == (1, 10)

    _in_flight_call(tid, http_status=200, seq=1, input_tokens=32)

    assert _row(ledger, tid, "api_calls, input_tokens, interrupted") == (2, 42, 1)


def test_late_call_after_the_real_row_does_not_resurrect_the_provisional_one(ledger, monkeypatch):
    sid = "20260926_015422_3238d7"
    tid = sid + ":sa-2-88858c9a:bde67363"
    _in_flight_call(tid, http_status=200)
    _shutdown(_runner(monkeypatch), {"k": _agent(tid)})
    blackbox._on_session_end(session_id=sid, turn_id=tid, interrupted=False,
                             model="m", platform="discord", provider="p",
                             user_message="u", final_response="done", turn_usage=None)
    assert tid not in blackbox._provisional_turns

    _in_flight_call(tid, http_status=200, seq=1)

    assert _row(ledger, tid, "interrupted, final_text") == (0, "done")


def test_loop_liveness_watchdog_exit_records_in_flight_turns(ledger, monkeypatch, caplog):
    """r31 G: Apollo 2026-10-01 23:38:35 -- the loop-liveness watchdog
    os._exit'd mid-turn (no drain), leaving ...:b8249399 with calls and no
    turns row. The watchdog pre-exit hook records it without the event loop."""
    tid = "20260927_135034_52aefa:1ad2ec88-e1ec-4391-affd-e0198584cd45:b8249399"
    _in_flight_call(tid, http_status=200)
    runner = _runner(monkeypatch)
    live = _agent(tid)
    runner._snapshot_running_agents = lambda: {"k": live}
    assert _orphan_ids(ledger) == [tid], "precondition"

    from agent import background_review as br

    monkeypatch.setattr(br, "_review_exit_fence", threading.Event())
    monkeypatch.setattr(br, "_live_review_agents", {})
    caplog.set_level(logging.WARNING, logger="gateway.run")
    runner._record_abandoned_turns_before_watchdog_exit()

    assert _orphan_ids(ledger) == []
    assert _row(ledger, tid, "interrupted")[0] == 1
    assert HOOKS == ["on_turn_abandoned"]
    # t_7bc6400c: the hook says what it did, success included.
    assert f"PHASE=watchdog_pre_exit recording 1 in-flight turn(s): {tid}" in caplog.text
    assert "PHASE=watchdog_pre_exit recorded 1 of 1 in-flight turn(s); not recorded: none" in caplog.text
    # Prism #1631 P1: the watchdog snapshot fences review startup too.
    assert br.background_reviews_fenced()


def test_liveness_exit_with_turns_db_write_locked_says_what_it_did_not_record(ledger, monkeypatch, caplog):
    """t_7bc6400c, 2026-12-18 02:13:52 / 02:23:21 / 02:31:13: three watchdog exits,
    23 turns in flight, 0 provisional rows and not one log line. Reproduced with
    another writer holding turns.db: the insert waits on sqlite's 30 s timeout, the
    10 s join expires, and the old code exited in silence. Now the exit stays inside
    the bound and one line names the count, the unrecorded ids and where it is stuck."""
    from agent import background_review as br
    from gateway import shutdown_watchdog as wd

    tids = [
        "20261218_021300_aaaaaa:11111111:0000000a",
        "20261218_021300_bbbbbb:sa-0-22222222:0000000b",
    ]
    for tid in tids:
        _in_flight_call(tid, http_status=200)
    runner = _runner(monkeypatch)
    live = {f"k{i}": _agent(t) for i, t in enumerate(tids)}
    runner._snapshot_running_agents = lambda: dict(live)
    monkeypatch.setattr(br, "_review_exit_fence", threading.Event())
    monkeypatch.setattr(br, "_live_review_agents", {})
    events: list = []
    exited = threading.Event()
    monkeypatch.setattr(wd, "_hard_exit", lambda code: (events.append("exit"), exited.set()))
    monkeypatch.setattr(wd, "_mark_exited_quietly", lambda *a, **k: None)
    import hermes_logging

    monkeypatch.setattr(hermes_logging, "drain_log_queue", lambda timeout=1.0: events.append(("drain", timeout)))
    caplog.set_level(logging.WARNING)

    holder = sqlite3.connect(ledger, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # a concurrent writer owns turns.db
    handle = None
    try:
        loop = asyncio.new_event_loop()  # never run: wedged
        t0 = time.monotonic()
        handle = wd.start_loop_liveness_watchdog(
            loop, probe_interval=0.02, probe_timeout=0.02, max_strikes=1,
            starvation_load_factor=1e9,
            pre_exit=runner._record_abandoned_turns_before_watchdog_exit,
            pre_exit_timeout=2.0, pre_exit_report=runner._watchdog_pre_exit_report,
        )
        assert handle is not None
        assert exited.wait(10.0), "watchdog never reached the hard exit"
        elapsed = time.monotonic() - t0
    finally:
        if handle is not None:  # the patched exit returns; a second round must not reach the real one
            handle.stop()
            handle.join(timeout=5.0)
        holder.execute("ROLLBACK")
        holder.close()
        for t in threading.enumerate():
            if t.name == "loop-watchdog-pre-exit":
                t.join(35.0)
        loop.close()

    assert elapsed < 2.0 + 1.0, f"exit took {elapsed:.2f}s, past the 2.0s pre-exit bound"
    assert [e if e == "exit" else e[0] for e in events] == ["drain", "exit"]
    assert events[0][1] == wd._PRE_EXIT_LOG_DRAIN_S, events  # bounded drain after the hook's budget
    text = caplog.text
    assert "PHASE=watchdog_pre_exit recording 2 in-flight turn(s):" in text
    line = next(r.getMessage() for r in caplog.records if "PHASE=watchdog_pre_exit_timeout" in r.getMessage())
    assert "waited=2.0s" in line
    assert "recorded 0 of 2 in-flight turn(s); not recorded:" in line
    assert all(t in line for t in tids)
    assert "hook stuck at plugins/blackbox/store.py:" in line


def test_watchdog_report_counts_written_rows_not_dispatched_hooks(ledger, monkeypatch, caplog):
    """Prism #1126 d3a5cbf9643b: store.insert_turn catches its error and returns
    False; the report must not call that turn recorded."""
    from agent import background_review as br

    tid = "20261218_021300_cccccc:33333333:0000000c"
    _in_flight_call(tid, http_status=200)
    runner = _runner(monkeypatch)
    runner._snapshot_running_agents = lambda: {"k": _agent(tid)}
    monkeypatch.setattr(br, "_review_exit_fence", threading.Event())
    monkeypatch.setattr(br, "_live_review_agents", {})
    with sqlite3.connect(ledger) as conn:
        conn.execute("CREATE TRIGGER no_turns BEFORE INSERT ON turns BEGIN SELECT RAISE(ABORT, 'no'); END")
    caplog.set_level(logging.WARNING, logger="gateway.run")
    runner._record_abandoned_turns_before_watchdog_exit()

    assert _orphan_ids(ledger) == [tid]
    assert f"PHASE=watchdog_pre_exit recorded 0 of 1 in-flight turn(s); not recorded: {tid}" in caplog.text


def test_finished_turn_is_not_listed_as_in_flight():
    """Prism #1126 399a1ff53894: a turn that already has its real row is not unrecorded."""
    from agent.turn_finalizer import in_flight_turn_ids

    done, live = _agent("s:d:1"), _agent("s:l:2")
    done._session_end_emitted_turn_id = "s:d:1"
    done._session_end_done_turn_id = "s:d:1"
    assert in_flight_turn_ids([done, live]) == ["s:l:2"]


def test_turn_blocked_in_its_own_final_write_is_reported_unconfirmed(ledger, monkeypatch, caplog):
    """Prism #1126 aa4da913768d: the emitted marker is set before on_session_end
    writes. A turn whose real insert is blocked at the exit must not vanish from
    the report ("recorded 0 of 0"); it is named as unconfirmed, and counted once
    its write returns."""
    from agent import background_review as br

    tid = "20261218_021300_dddddd:44444444:0000000d"
    _in_flight_call(tid, http_status=200)
    runner = _runner(monkeypatch)
    finalizing = _agent(tid)
    finalizing._session_end_emitted_turn_id = tid  # on_session_end entered, not returned
    runner._snapshot_running_agents = lambda: {"k": finalizing}
    monkeypatch.setattr(br, "_review_exit_fence", threading.Event())
    monkeypatch.setattr(br, "_live_review_agents", {})
    caplog.set_level(logging.WARNING, logger="gateway.run")
    runner._record_abandoned_turns_before_watchdog_exit()

    assert HOOKS == []  # the provisional emit stands down for it, as before
    assert (f"PHASE=watchdog_pre_exit recorded 0 of 1 in-flight turn(s); not recorded: {tid}; "
            f"own final write unconfirmed: {tid}") in caplog.text
    finalizing._session_end_done_turn_id = tid  # its hook returned, but nothing said the row was written
    assert runner._watchdog_pre_exit_report().startswith("recorded 0 of 1 in-flight turn(s)")
    finalizing._session_end_row_turn_id = tid  # acknowledged before the report
    assert runner._watchdog_pre_exit_report() == "recorded 1 of 1 in-flight turn(s); not recorded: none"


def test_a_turn_that_finished_after_the_listing_counts_by_its_acknowledgement(monkeypatch):
    """It ends by itself after the watchdog listed it, so the watchdog's own record skips it."""
    tid = "s:task:turn"
    runner, live = _runner(monkeypatch), _agent(tid)
    runner._snapshot_running_agents = lambda: {"k": live}

    def finishes(_agents, _reason, recorded=None):
        live._session_end_emitted_turn_id = live._session_end_done_turn_id = tid

    monkeypatch.setattr("agent.turn_finalizer.emit_abandoned_session_ends", finishes)
    runner._record_abandoned_turns_before_watchdog_exit()
    assert runner._watchdog_pre_exit_report() == f"recorded 0 of 1 in-flight turn(s); not recorded: {tid}"
    live._session_end_row_turn_id = tid
    assert runner._watchdog_pre_exit_report() == "recorded 1 of 1 in-flight turn(s); not recorded: none"


def test_log_drain_does_not_cut_short_the_turn_recording_window(monkeypatch):
    """Prism #1126 8dd97572d63e: a hook that needs most of the budget still
    finishes when the log drain returns at once; the exit stays inside the budget."""
    from gateway import shutdown_watchdog as wd
    import hermes_logging

    finished, exited = threading.Event(), threading.Event()
    exit_at = []
    monkeypatch.setattr(wd, "_hard_exit", lambda code: (exit_at.append(time.monotonic()), exited.set()))
    monkeypatch.setattr(wd, "_mark_exited_quietly", lambda *a, **k: None)
    monkeypatch.setattr(hermes_logging, "drain_log_queue", lambda timeout=1.0: None)

    def pre_exit():
        time.sleep(1.5)  # past budget - drain (1.0 s), inside the 2.0 s budget
        finished.set()

    loop = asyncio.new_event_loop()  # never run: wedged
    t0 = time.monotonic()
    handle = wd.start_loop_liveness_watchdog(
        loop, probe_interval=0.02, probe_timeout=0.02, max_strikes=1,
        starvation_load_factor=1e9, pre_exit=pre_exit, pre_exit_timeout=2.0,
    )
    try:
        assert exited.wait(10.0), "watchdog never reached the hard exit"
        assert finished.is_set(), "exited before the hook's budget was spent"
        assert exit_at[0] - t0 < 2.0 + 1.0
    finally:
        handle.stop()
        handle.join(timeout=5.0)
        loop.close()


def test_hook_outcome_logged_late_in_the_budget_reaches_the_log(monkeypatch):
    """Prism #1126 8dd97572d63e (round 2): the drain stops the log listener, so a
    hook that logs its final count after the drain started lost that line. With the
    real drain_log_queue and a queue listener, a line the hook logs at 1.5 s of a
    2.0 s budget must reach the handler, and no interim timeout line is logged."""
    import logging.handlers
    import queue

    from gateway import shutdown_watchdog as wd
    import hermes_logging

    written: list = []

    class _Sink(logging.Handler):
        def emit(self, record):
            written.append(record.getMessage())

    q: queue.Queue = queue.Queue()
    listener = logging.handlers.QueueListener(q, _Sink())
    listener.start()
    monkeypatch.setattr(hermes_logging, "_queue_listener", listener)
    hook_log = logging.getLogger("t_7bc6400c.hook")
    hook_log.propagate = False
    qh = logging.handlers.QueueHandler(q)
    hook_log.addHandler(qh)
    wd_qh = logging.handlers.QueueHandler(q)
    wd.logger.addHandler(wd_qh)
    exited = threading.Event()
    monkeypatch.setattr(wd, "_hard_exit", lambda code: exited.set())
    monkeypatch.setattr(wd, "_mark_exited_quietly", lambda *a, **k: None)

    def pre_exit():
        time.sleep(1.5)
        hook_log.warning("PHASE=watchdog_pre_exit recorded 1 of 1 in-flight turn(s); not recorded: none")

    loop = asyncio.new_event_loop()  # never run: wedged
    t0 = time.monotonic()
    handle = wd.start_loop_liveness_watchdog(
        loop, probe_interval=0.02, probe_timeout=0.02, max_strikes=1,
        starvation_load_factor=1e9, pre_exit=pre_exit, pre_exit_timeout=2.0,
        pre_exit_report=lambda: "recorded 0 of 1 in-flight turn(s); not recorded: s:x:1",
    )
    try:
        assert exited.wait(10.0), "watchdog never reached the hard exit"
        elapsed = time.monotonic() - t0
    finally:
        handle.stop()
        handle.join(timeout=5.0)
        loop.close()
        hook_log.removeHandler(qh)
        wd.logger.removeHandler(wd_qh)
        listener.stop()

    assert any("recorded 1 of 1" in m for m in written), written
    assert not any("PHASE=watchdog_pre_exit_timeout" in m for m in written), written
    assert elapsed < 2.0 + wd._PRE_EXIT_LOG_DRAIN_S + 0.5, elapsed


def test_live_delegate_child_of_an_idle_parent_is_covered(ledger, monkeypatch):
    """2026-12-04 20:03: two boomerang-wake children (``...:sa-0-93ac43c2:99bad20a``,
    ``...:sa-0-b84e1d93:0ee7813d``) ran under a snapshot parent that is in no running
    map, so shutdown never saw them and their calls orphaned (t_29caf852)."""
    from agent.subagents import registry as reg

    tid = "20261204_200008_155c66:sa-0-93ac43c2:99bad20a"
    _in_flight_call(tid, http_status=200)
    child = _agent(tid)
    monkeypatch.setitem(reg._active_subagents, "sa-0-93ac43c2", {"subagent_id": "sa-0-93ac43c2", "agent": child})
    assert _orphan_ids(ledger) == [tid], "precondition"

    _shutdown(_runner(monkeypatch), {})

    assert _orphan_ids(ledger) == []
    assert _row(ledger, tid, "interrupted")[0] == 1


def test_shutdown_watchdog_hard_exit_records_in_flight_turns(ledger, monkeypatch):
    """2026-12-04 20:03:01: teardown wedged in cleanup_all_environments, the 50 s
    shutdown watchdog os._exit'd before _finalize_shutdown_agents, and the in-flight
    cron turn plus two subagent turns kept their calls with no turns row (t_29caf852).
    Drives the REAL watchdog thread with the pre_exit the gateway arms."""
    from cron import scheduler
    from gateway import shutdown_watchdog as wd
    from agent.subagents import registry as reg
    from agent import background_review as br

    cron_tid = "cron_b972c9e3ed5d_20261204_200206:cron:b972c9e3ed5d:57b0078f:e9598972"
    sub_tid = "20261204_200143_300208:sa-0-b84e1d93:0ee7813d"
    _in_flight_call(cron_tid, http_status=200)
    _in_flight_call(sub_tid, http_status=200)
    monkeypatch.setitem(scheduler._live_cron_agents, "cron", _agent(cron_tid))
    monkeypatch.setitem(reg._active_subagents, "sa-0-b84e1d93", {"subagent_id": "sa-0-b84e1d93", "agent": _agent(sub_tid)})
    monkeypatch.setattr(br, "_review_exit_fence", threading.Event())
    monkeypatch.setattr(br, "_live_review_agents", {})
    assert _orphan_ids(ledger) == sorted([cron_tid, sub_tid]), "precondition"

    exited = threading.Event()
    monkeypatch.setattr(wd, "_hard_exit", lambda code: exited.set())
    monkeypatch.setattr(wd, "_mark_exited_quietly", lambda *a, **k: None)
    monkeypatch.setattr(wd, "_write_watchdog_dump", lambda *a, **k: None)
    import gateway.status as gstatus
    monkeypatch.setattr(gstatus, "remove_pid_file", lambda *a, **k: None)
    monkeypatch.setattr(gstatus, "release_gateway_runtime_lock", lambda *a, **k: None)
    runner = _runner(monkeypatch)
    runner._snapshot_running_agents = lambda: {}

    armed = wd.arm_shutdown_watchdog(
        0.05, pre_exit=runner._record_abandoned_turns_before_watchdog_exit, pre_exit_timeout=10.0,
    )
    assert armed is not None
    assert exited.wait(15.0), "watchdog never reached the hard exit"

    assert _orphan_ids(ledger) == []
    assert _row(ledger, cron_tid, "interrupted")[0] == 1
    assert _row(ledger, sub_tid, "interrupted")[0] == 1


def test_shutdown_that_finishes_during_pre_exit_is_logged_as_not_forced(monkeypatch, caplog):
    """The stop path finished while the watchdog's pre_exit recorded: no hard exit, and
    the log says so instead of leaving a lone "forcing process exit" line."""
    import logging

    from gateway import shutdown_watchdog as wd

    exited = threading.Event()
    monkeypatch.setattr(wd, "_hard_exit", lambda code: exited.set())
    monkeypatch.setattr(wd, "_mark_exited_quietly", lambda *a, **k: None)
    monkeypatch.setattr(wd, "_write_watchdog_dump", lambda *a, **k: None)
    done = threading.Event()
    recorded = threading.Event()

    def pre_exit():
        done.set()  # shutdown completes while the record runs
        recorded.set()

    caplog.set_level(logging.WARNING, logger=wd.logger.name)
    assert wd.arm_shutdown_watchdog(0.05, done_event=done, pre_exit=pre_exit, pre_exit_timeout=3.0) is done
    assert recorded.wait(10.0)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and "NOT forced" not in caplog.text:
        time.sleep(0.05)
    assert not exited.is_set()
    assert "process exit NOT forced" in caplog.text
    assert "recording abandoned turns (up to 3.0s), then forcing process exit" in caplog.text


def test_every_shutdown_watchdog_arm_site_passes_the_pre_exit_recorder():
    """Both stop-path arm sites (initial + re-arm) skip under pytest, so pin the wiring
    statically: a site without ``pre_exit`` reopens the 12-04 20:03 orphan path."""
    import ast
    from pathlib import Path

    import gateway.run_shutdown as rs

    tree = ast.parse(Path(rs.__file__).read_text(encoding="utf-8"))
    sites = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Call)
        and any(isinstance(a, ast.Constant) and a.value == "arm_shutdown_watchdog" for a in node.func.args)
    ]
    assert len(sites) == 2
    for call in sites:
        kw = {k.arg: k.value for k in call.keywords}
        assert "pre_exit" in kw
        assert "_record_abandoned_turns_before_watchdog_exit" in ast.unparse(kw["pre_exit"])
