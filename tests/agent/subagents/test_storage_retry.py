"""A delegated child survives a busy session database: its turn is retried in place, and when every retry fails its
record says how it may resume. On 2026-12-26, 53 of 197 children died on this error and none was resumed."""

import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from agent import kanban_turn_recovery, storage_busy
from agent.subagents import storage_retry
from persistence.conversation.messages import ConversationRequest
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db, _make_agent, _make_tool_defs, _mock_response, _mock_tool_call,
)
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation
from tests.tools.test_delegate_continue import _completion, _parent, _ScriptedModel
from tests.tools.test_delegate_resumable import _db_rows

BUSY = kanban_turn_recovery.STORAGE_BUSY_REASON


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(kanban_turn_recovery, "RECOVERY_DELAYS_SECONDS", (0.0, 0.0, 0.0))


class _BusyModel(_ScriptedModel):
    """A child whose first *failures* turns end on a busy session database, as the finalizer reports it."""

    def __init__(self, failures, on_failure=lambda child: None):
        super().__init__()
        self.failures, self.on_failure = failures, on_failure

    def __call__(self, **kw):
        child = super().__call__(**kw)
        ok = child.run_conversation.side_effect

        def run_conversation(user_message, conversation_history=None, **rest):
            result = ok(user_message, conversation_history=conversation_history, **rest)
            rows = [*(conversation_history or []), {"role": "user", "content": user_message},
                    {"role": "assistant", "content": result["final_response"]}]
            result = {**result, "messages": rows, "current_turn_user_idx": len(rows) - 2}
            if len(self.turns) <= self.failures:
                self.on_failure(child)
                result = {**result, "completed": False, "failed": True, "error": "busy", "failure_reason": BUSY}
            return result
        child.run_conversation.side_effect = run_conversation
        return child


def _delegate(model):
    from agent.subagents.spawn import delegate_task
    parent = _parent()
    with patch("run_agent.AIAgent", side_effect=model):
        out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
        entry, = _completion(out["delegation_id"])["results"]
    state, _pinned, record = _db_rows(parent)[out["subagent_ids"][0]]
    return entry, state, record


def test_a_child_turn_that_hits_a_busy_store_once_finishes_on_the_retry():
    model = _BusyModel(failures=1)
    entry, state, _record = _delegate(model)

    assert (entry["status"], state) == ("completed", "completed"), entry
    assert len(model.turns) == 2 and entry["api_calls"] == 2  # both turns' model calls are reported
    assert model.turns[1]["session_id"] == model.turns[0]["session_id"]
    assert [m["content"] for m in model.turns[1]["history"]] == ["write the parser", "done: write the parser"]


def test_a_child_whose_retries_all_fail_stays_resumable():
    model = _BusyModel(failures=99)
    entry, state, record = _delegate(model)

    assert len(model.turns) == 4  # the turn and its three retries
    assert (entry["status"], entry["failure_reason"], entry["resume_mode"]) == ("failed", BUSY, "AUTO_AT")
    assert (state, record["resume_mode"]) == ("resumable", "AUTO_AT") and record["next_attempt_at"]


def test_a_child_stopped_during_the_wait_is_not_run_again_or_resumed():
    model = _BusyModel(failures=99, on_failure=lambda child: setattr(child, "_interrupt_requested", True))
    entry, state, _record = _delegate(model)

    assert len(model.turns) == 1
    assert (entry["status"], state) == ("interrupted", "stopped")


def test_no_model_call_is_made_on_rows_the_store_still_refuses(tmp_path):
    class Child:
        session_id, calls = "s", 0

        def run_conversation(self, **_kw):
            self.calls += 1
            return {"failed": True, "failure_reason": BUSY, "messages": [{"role": "user", "content": "x"}]}

        def _flush_messages_to_session_db(self, _messages, _history):
            return False

    child = Child()
    assert storage_retry.run_child_turn(child, "x")["failure_reason"] == BUSY
    assert child.calls == 1


def _real_child(tmp_path, monkeypatch, patience_s):
    """A real agent on a real store, with a scripted tool: ``(agent, db, the tool's runs)``."""
    from tools.registry import ToolEntry, registry

    agent = _make_agent(tmp_path / "home")
    db = _attach_real_session_db(agent, tmp_path / "state.db", "busy-child")
    holder = raw_holder(db)
    holder._TRANSCRIPT_WRITE_PATIENCE_S = holder._WRITE_PATIENCE_S = patience_s
    ran = []
    entry = ToolEntry(
        name="web_search", toolset="web", schema=_make_tool_defs("web_search")[0]["function"],
        handler=lambda args: ran.append(1) or '{"result":"ok"}', check_fn=None, requires_env=[], is_async=False,
        description="", emoji="")
    original = registry.get_entry
    monkeypatch.setattr(registry, "get_entry", lambda name, **kw: entry if name == entry.name else original(name, **kw))
    return agent, db, ran


def test_a_real_turn_refused_at_tool_start_finishes_on_the_retry_and_is_counted(tmp_path, monkeypatch):
    """The live failure: another connection holds the write lock when a tool is about to start. Real loop, real
    store; only the model and the tool are scripted."""
    agent, db, ran = _real_child(tmp_path, monkeypatch, patience_s=0.3)
    path, sid = tmp_path / "state.db", agent.session_id
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    record, held = type(db.messages).record_tool_attempt, []

    def record_behind_a_holder(self, *args, **kwargs):
        if not held:
            held.append(1)
            other.execute("BEGIN IMMEDIATE")
        return record(self, *args, **kwargs)

    monkeypatch.setattr(type(db.messages), "record_tool_attempt", record_behind_a_holder)
    monkeypatch.setattr(storage_retry, "_wait", lambda _child, _delay: other.execute("ROLLBACK"))
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call(call_id="call_1")]),
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call(call_id="call_2")]),
        _mock_response(content="all done"),
    ]
    try:
        result = storage_retry.run_child_turn(agent, "Look it up", task_id="t")
        stored = conversation(db, sid, ConversationRequest(repair_alternation=False))
    finally:
        other.close()
        db.close()

    assert (result["final_response"], result["completed"], ran) == ("all done", True, [1])
    assert result["api_calls"] == 3
    # Nothing of the refused turn is lost: its request, its refused call and that call's result are all stored.
    assert stored[0]["content"] == "Look it up" and stored[-1]["content"] == "all done"
    assert [m["tool_call_id"] for m in stored if m["role"] == "tool"] == ["call_1", "call_2"]

    day, = storage_busy.ledger_dir().glob("*.jsonl")
    line, = [json.loads(raw) for raw in day.read_text(encoding="utf-8").splitlines()]
    assert (line["session_id"], line["write"]) == (sid, "record_tool_attempt")
    assert 0.3 <= line["waited_s"] < 30


@contextmanager
def _lock_held_by_another_process(path):
    """The store's write lock, held by a second process until the block ends."""
    hold = ("import sqlite3, sys; c = sqlite3.connect(sys.argv[1], isolation_level=None); "
            "c.execute('BEGIN IMMEDIATE'); print('held', flush=True); sys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", hold, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as holder:
        try:
            assert holder.stdout.readline().strip() == "held"
            yield
        finally:
            holder.stdin.close()


@pytest.mark.parametrize("blocked", ["tool-start write", "closing save"])
def test_a_child_stopped_while_a_write_waits_on_the_lock_is_not_run_again(tmp_path, monkeypatch, blocked):
    """The turn's end clears the interrupt flags, so the stop has to reach the retry through the turn's result."""
    agent, db, ran = _real_child(tmp_path, monkeypatch, patience_s=1.0)
    landed, lock = [], _lock_held_by_another_process(tmp_path / "state.db")

    def stop_during(write):
        """Run *write*, which waits a second for the lock, and stop the child while it waits."""
        done = threading.Event()

        def stop():
            if not done.wait(0.2):
                landed.append(blocked)
                agent.hard_interrupt("stop now")
        stopper = threading.Thread(target=stop)
        stopper.start()
        try:
            return write()
        finally:
            done.set()
            stopper.join()

    record, save, waits = type(db.messages).record_tool_attempt, agent._persist_session, []

    def record_behind_a_holder(self, *args, **kwargs):
        lock.__enter__()
        def write():
            return record(self, *args, **kwargs)
        return stop_during(write) if blocked == "tool-start write" else write()

    def closing_save(*args, **kwargs):
        return stop_during(lambda: save(*args, **kwargs)) if blocked == "closing save" else save(*args, **kwargs)

    def wait(_child, _delay):  # the lock is free by the retry, so only the stop can keep the model from being called
        waits.append(1)
        lock.__exit__(None, None, None)

    monkeypatch.setattr(type(db.messages), "record_tool_attempt", record_behind_a_holder)
    monkeypatch.setattr(agent, "_persist_session", closing_save)
    monkeypatch.setattr(storage_retry, "_wait", wait)
    model = agent.client.chat.completions.create
    model.side_effect = [
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call(call_id="call_1")]),
        _mock_response(content="ran again after the stop"),
    ]
    try:
        result = storage_retry.run_child_turn(agent, "Look it up", task_id="t")
    finally:
        if not waits:
            lock.__exit__(None, None, None)
        db.close()

    assert (landed, model.call_count, waits, ran) == ([blocked], 1, [], [])
    assert result["failure_reason"] == BUSY
    assert (result["interrupted"], result["interrupt_message"]) == (True, "stop now")


def test_a_child_stopped_during_its_last_retry_is_not_left_resumable():
    class Child:
        session_id, calls = "s", 0

        def run_conversation(self, **_kw):
            self.calls += 1
            stop = {"late_interrupt": {}} if self.calls == 4 else {}
            return {"failed": True, "failure_reason": BUSY, "messages": [{"role": "user", "content": "x"}], **stop}

    child = Child()
    assert storage_retry.run_child_turn(child, "x")["interrupted"] is True and child.calls == 4


def test_the_daily_count_keeps_thirty_days(tmp_path):
    from datetime import date
    folder = tmp_path / "count"
    folder.mkdir()
    for name in ("2026-11-26.jsonl", "2026-11-27.jsonl", "2026-12-26.jsonl", "notes.jsonl"):
        (folder / name).write_text("{}\n")
    storage_busy._prune(folder, date(2026, 12, 26))
    assert sorted(p.name for p in folder.iterdir()) == ["2026-11-27.jsonl", "2026-12-26.jsonl", "notes.jsonl"]
