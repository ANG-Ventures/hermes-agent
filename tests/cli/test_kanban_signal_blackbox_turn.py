"""SIGTERM'd kanban workers must leave a blackbox ``turns`` row (no orphan calls).

The kanban-worker signal path ends in ``os._exit(0)``, which skips the
``on_session_end`` emit the KeyboardInterrupt path does. Blackbox writes the
``turns`` row only from ``on_session_end``, so every externally-killed worker
left ``turn_api_calls`` rows with no parent turn (blackbox-orphan-guard,
2026-09-28: 45 of 50 orphans; t_3d0fa352).
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

import cli as cli_mod
from agent.usage_pricing import CanonicalUsage
from plugins import blackbox
from plugins.blackbox import orphans, store


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: {
        "enabled": True, "alerts_enabled": False, "record_subagents": True,
        "retention_days": 3650,
    })
    monkeypatch.setattr(cli_mod, "_handed_off_session_ids", set())
    store._connect().close()
    return store._db_path()


def _worker_cli(session_id, turn_id):
    agent = SimpleNamespace(
        session_id=session_id, _current_turn_id=turn_id, _current_task_id="",
        _current_api_request_id="", model="claude-opus-5-5", provider="claude-bpr",
        platform="cli", interrupt=lambda *_a, **_k: None, _chat_id="t_0000cafe", _chat_name="kanban / t_0000cafe",
    )
    return SimpleNamespace(agent=agent, session_id=session_id)


def _in_flight_call(turn_id):
    blackbox._on_session_start(session_id=turn_id.split(":")[0])
    blackbox.record_api_call(
        turn_id=turn_id, seq=0, ts=100.0, provider="claude-bpr", model="claude-opus-5-5",
        usage=CanonicalUsage(input_tokens=10, output_tokens=5),
        api_mode="anthropic_messages", sub_key=None, attribution="wire",
        http_status=200, relay_synthetic=False, route_id=None,
    )


def _orphans(db):
    import sqlite3
    with sqlite3.connect(db) as conn:
        return orphans.orphan_turns(conn, since=0, settle_before=1e12)


def _route_session_end_to_blackbox(monkeypatch):
    from hermes_cli import lifecycle

    def invoke_hook(name, **kwargs):
        if name == "on_session_end":
            blackbox._on_session_end(**kwargs)
        return []

    monkeypatch.setattr(lifecycle, "invoke_hook", invoke_hook)


def test_signaled_worker_turn_gets_a_turns_row(ledger, monkeypatch):
    _route_session_end_to_blackbox(monkeypatch)
    monkeypatch.setattr(cli_mod, "_flush_one_shot_session_store", lambda _cli: None)
    turn_id = "20260927_184011_0a4ea3:d794eb73:81a06ab9"
    _in_flight_call(turn_id)
    assert _orphans(ledger), "precondition: orphan before finalize"

    cli_mod._finalize_signaled_kanban_worker(_worker_cli(turn_id.split(":")[0], turn_id), 15)

    assert _orphans(ledger) == []
    import sqlite3
    with sqlite3.connect(ledger) as conn:
        # Flagged as a signal kill (t_50422844), and priced from the turn's own
        # ledger rows rather than recorded as a 0-token turn.
        assert conn.execute(
            "SELECT interrupted, terminal_error, api_calls, input_tokens, output_tokens, "
            "provider, lane_family, chat_id FROM turns WHERE turn_id = ?", (turn_id,),
        ).fetchone() == (1, "signal_15", 1, 10, 5, "claude-bpr", "bpx/bpr", "t_0000cafe")


def test_signal_stands_down_while_the_finalizer_holds_the_emit_lock(ledger, monkeypatch):
    """Prism P1 on #1504: the marker check + emit run under the finalizer's
    per-agent lock; a real emit in progress wins."""
    import threading
    from agent.turn_finalizer import _session_end_lock

    _route_session_end_to_blackbox(monkeypatch)
    monkeypatch.setattr(cli_mod, "_flush_one_shot_session_store", lambda _cli: None)
    turn_id = "20260929_161500_1ocked:t_busy:0badf00d"
    _in_flight_call(turn_id)
    worker = _worker_cli(turn_id.split(":")[0], turn_id)
    lock = _session_end_lock(worker.agent)
    held = threading.Event()
    release = threading.Event()

    def finalizer_thread():
        with lock:
            held.set()
            release.wait(10)

    t = threading.Thread(target=finalizer_thread, daemon=True)
    t.start()
    held.wait(5)
    try:
        cli_mod._finalize_signaled_kanban_worker(worker, 15)
    finally:
        release.set()
        t.join(5)
    assert _orphans(ledger), "the signal path must not have written while the lock was held"


def test_signal_after_the_turn_finalized_leaves_the_real_row_alone(ledger, monkeypatch):
    """Prism P1 on #1504: _current_turn_id is never cleared, so a SIGTERM that
    lands after the finalizer wrote the real row must not upsert an
    interrupted/signal_15 row over it."""
    _route_session_end_to_blackbox(monkeypatch)
    monkeypatch.setattr(cli_mod, "_flush_one_shot_session_store", lambda _cli: None)
    turn_id = "20260929_160000_c0ffee:t_done:0badcafe"
    _in_flight_call(turn_id)
    blackbox._on_session_end(
        session_id=turn_id.split(":")[0], turn_id=turn_id, completed=True, failed=False,
        turn_exit_reason="text_response(stop)", model="claude-opus-5-5",
        provider="claude-bpr", final_response="all done", platform="cli",
    )
    worker = _worker_cli(turn_id.split(":")[0], turn_id)
    worker.agent._session_end_emitted_turn_id = turn_id  # the finalizer's marker

    cli_mod._finalize_signaled_kanban_worker(worker, 15)

    import sqlite3
    with sqlite3.connect(ledger) as conn:
        assert conn.execute(
            "SELECT interrupted, terminal_error, final_text FROM turns WHERE turn_id = ?",
            (turn_id,),
        ).fetchone() == (0, None, "all done")


def test_flush_runs_before_session_end_and_failures_are_contained(monkeypatch):
    order = []
    monkeypatch.setattr(cli_mod, "_flush_one_shot_session_store",
                        lambda _cli: (order.append("flush"), 1 / 0))
    monkeypatch.setattr(cli_mod, "_emit_interrupted_session_end",
                        lambda _cli, reason, terminal_error=None: order.append((reason, terminal_error)))
    cli_mod._finalize_signaled_kanban_worker(SimpleNamespace(agent=None), 15)
    assert order == ["flush", ("signal_15", "signal_15")]


def test_kanban_signal_path_calls_the_finalizer():  # noqa: source-proxy wiring of a closure nested in main() that only a real signal reaches and that ends in os._exit; the finalizer itself is exercised behaviourally above
    # parity 2026-10-01: upstream moved the -q signal handlers to hermes_cli.cli_single_query
    # (``_install_single_query_signal_handlers``, re-exported by cli); read the source where it lives.
    from hermes_cli import cli_single_query

    src = inspect.getsource(cli_single_query)
    handler = src[src.index("def _signal_handler_q("):]
    # The kanban-worker arm ends by flushing logging/stdio (upstream's ``_flush_logging_and_stdio``,
    # formerly an inline ``_lg.shutdown()``) and hard-exiting via ``_kill_foreground_and_exit``.
    handler = handler[:handler.index("_kill_foreground_and_exit()\n", handler.index("_flush_logging_and_stdio()"))]
    assert "_finalize_signaled_kanban_worker(cli, signum)" in handler
    assert handler.index("_finalize_signaled_kanban_worker(cli, signum)") < handler.index("_flush_logging_and_stdio()")
