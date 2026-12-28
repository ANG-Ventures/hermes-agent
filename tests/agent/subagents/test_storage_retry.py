"""A delegated child survives a busy session database: its turn is retried in place, and when every retry fails its
record says how it may resume. On 2026-12-26, 53 of 197 children died on this error and none was resumed."""

import copy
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
from agent.subagents.spawn import _SteerLedger
from persistence.conversation.messages import ConversationRequest
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db, _make_agent, _make_tool_defs, _mock_response, _mock_tool_call,
)
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation
from tests.tools.test_delegate_continue import _completion, _parent, _ScriptedModel
from tests.tools.test_delegate_resumable import _db_rows
from hermes_constants import get_hermes_home

BUSY = kanban_turn_recovery.STORAGE_BUSY_REASON


@pytest.fixture(autouse=True)
def _retry_on_without_backoff(monkeypatch):
    (get_hermes_home() / "config.yaml").write_text("delegation:\n  storage_retry: on\n")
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


class _BlockedTurn:
    """A real child turn on a real store. A second process takes the write lock at one write, *act* runs while that
    write waits, and the lock is free again by the retry. ``requests`` is what each model call was sent."""

    def __init__(self, tmp_path, monkeypatch, responses, *, blocked="tool-start write", act=None, on_call="call_1"):
        self.agent, db, self.ran = _real_child(tmp_path, monkeypatch, patience_s=1.0)
        self.ledger = _SteerLedger(None)
        self.ledger.attach(self.agent)
        self.requests, self.waits, self.acted = [], [], []
        lock, held = _lock_held_by_another_process(tmp_path / "state.db"), []

        def take_lock():
            if not held:
                held.append(1)
                lock.__enter__()

        def during(write):
            """Run *write*, which waits a second for the lock, and *act* while it waits."""
            if act is None or self.acted:
                return write()
            done = threading.Event()

            def other_thread():
                if not done.wait(0.2):
                    self.acted.append(act(self.agent))
            other = threading.Thread(target=other_thread)
            other.start()
            try:
                return write()
            finally:
                done.set()
                other.join()

        record, save = type(db.messages).record_tool_attempt, self.agent._persist_session
        flush = self.agent._flush_messages_to_session_db

        def record_tool_attempt(store, *args, **kwargs):
            started = on_call in repr((args, kwargs)) and not held
            if started and blocked != "tool-result save":
                take_lock()
            if started and blocked == "tool-start write":
                return during(lambda: record(store, *args, **kwargs))
            return record(store, *args, **kwargs)

        def persist_session(*args, **kwargs):
            if blocked == "closing save" and held:
                return during(lambda: save(*args, **kwargs))
            return save(*args, **kwargs)

        def flush_messages(messages, *args, **kwargs):
            if blocked == "tool-result save" and messages[-1].get("tool_call_id") == on_call:
                take_lock()
            return flush(messages, *args, **kwargs)

        def wait(_child, _delay):
            self.waits.append(1)
            if held == [1]:
                held.append(2)
                lock.__exit__(None, None, None)

        def model(**kwargs):
            self.requests.append(copy.deepcopy(kwargs["messages"]))
            answer = responses[len(self.requests) - 1]
            return answer(self.agent) if callable(answer) else answer

        monkeypatch.setattr(type(db.messages), "record_tool_attempt", record_tool_attempt)
        monkeypatch.setattr(self.agent, "_persist_session", persist_session)
        monkeypatch.setattr(self.agent, "_flush_messages_to_session_db", flush_messages)
        monkeypatch.setattr(storage_retry, "_wait", wait)
        self.agent.client.chat.completions.create.side_effect = model
        try:
            self.result = storage_retry.run_child_turn(self.agent, "Look it up", task_id="t")
        finally:
            if held == [1]:
                lock.__exit__(None, None, None)
            db.close()

    def times_sent(self, text):
        """How often *text* stands in each request."""
        return [json.dumps(request).count(text) for request in self.requests]


def _calls_tool(call_id):
    return _mock_response(content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call(call_id=call_id)])


@pytest.mark.parametrize("blocked", ["tool-start write", "closing save"])
def test_a_child_stopped_while_a_write_waits_on_the_lock_is_not_run_again(tmp_path, monkeypatch, blocked):
    """The turn's end clears the interrupt flags, so the stop has to reach the retry through the turn's result."""
    turn = _BlockedTurn(tmp_path, monkeypatch, [_calls_tool("call_1"), _mock_response(content="ran again")],
                        blocked=blocked, act=lambda agent: agent.hard_interrupt("stop now"))

    assert (len(turn.acted), len(turn.requests), turn.waits, turn.ran) == (1, 1, [], [])
    assert turn.result["failure_reason"] == BUSY
    assert (turn.result["interrupted"], turn.result["interrupt_message"]) == (True, "stop now")


# What else a storage-failed turn can leave behind. Each must reach the retried turn, once.

@pytest.mark.parametrize("blocked", ["tool-start write", "closing save"])
def test_a_steer_queued_while_a_write_waits_on_the_lock_reaches_the_retry_once(tmp_path, monkeypatch, blocked):
    """The turn's end drains the steer into its result, so the retry's own message has to carry it."""
    turn = _BlockedTurn(tmp_path, monkeypatch, [_calls_tool("call_1"), _calls_tool("call_2"), _mock_response("done")],
                        blocked=blocked, act=lambda agent: agent.steer("use the staging endpoint"))

    assert turn.acted == [True] and turn.result["completed"] is True
    assert turn.times_sent("use the staging endpoint") == [0, 1, 1]  # the third request replays the same row
    carrier, = [m for m in turn.requests[1] if "use the staging endpoint" in str(m["content"])]
    assert carrier["role"] == "user" and carrier is turn.requests[1][-1]
    assert turn.ledger.missed() is None and not turn.result.get("pending_steer")  # not also reported as missed


def test_a_transferred_steer_stays_buffered_and_reaches_the_retry_once(tmp_path, monkeypatch):
    """A ticketed steer is its owner's to withdraw: the turn's end leaves it in the buffer, not in the result."""
    turn = _BlockedTurn(tmp_path, monkeypatch, [_calls_tool("call_1"), _calls_tool("call_2"), _mock_response("done")],
                        act=lambda agent: agent.steer("use the staging endpoint", ticket="t1"))

    assert turn.times_sent("use the staging endpoint") == [0, 0, 1]  # after the retry's first tool result
    assert turn.agent.steer_evidence("t1") == "consumed" and turn.ledger.missed() is None


def test_a_correction_taken_before_the_failure_reaches_the_retry_once(tmp_path, monkeypatch):
    """A redirect is accepted only during a model request and becomes a row before any write can end the turn."""
    def redirected(agent):
        assert agent.redirect("use the staging endpoint")
        return _mock_response("dropped answer")
    turn = _BlockedTurn(tmp_path, monkeypatch, [redirected, _calls_tool("call_1"), _mock_response("done")])

    assert turn.waits and turn.result["completed"] is True
    assert turn.times_sent("use the staging endpoint") == [0, 1, 1]


@pytest.mark.parametrize("blocked, on_call", [("tool-start write", "call_2"), ("tool-result save", "call_1")])
def test_a_finished_tool_call_and_its_result_reach_the_retry_once(tmp_path, monkeypatch, blocked, on_call):
    """Both a result the model already read and one whose save was refused: the tool is not run again for either."""
    before = [_calls_tool("call_1"), _calls_tool("call_2")][:2 if on_call == "call_2" else 1]
    turn = _BlockedTurn(tmp_path, monkeypatch, [*before, _mock_response("done")], blocked=blocked, on_call=on_call)

    assert turn.waits and turn.result["completed"] is True and turn.ran == [1]
    result, = [m for m in turn.requests[-1] if m.get("tool_call_id") == "call_1"]
    assert "ok" in result["content"]
    assert sum(call["id"] == "call_1" for m in turn.requests[-1] for call in m.get("tool_calls") or ()) == 1


def test_a_steer_no_retry_delivered_is_still_reported_as_missed():
    """The save before every retry is refused: the original result comes back with its steer. A retry that ends
    before the model read the steer leaves it open in the child's ledger."""
    class Child:
        session_id, saves, buffered = "s", False, None

        def __init__(self):
            self.messages_sent, self.buffered = [], None

        def steer(self, text):
            self.buffered = text
            return True

        def _drain_pending_steer(self):
            text, self.buffered = self.buffered, None
            return text

        def run_conversation(self, user_message, **_kw):
            self.messages_sent.append(user_message)
            if len(self.messages_sent) > 1:
                return {"failed": True, "failure_reason": "provider", "messages": []}
            self.steer("use staging")
            return {"failed": True, "failure_reason": BUSY, "messages": [{"role": "user", "content": "x"}],
                    "pending_steer": self._drain_pending_steer()}

        def _flush_messages_to_session_db(self, _messages, _history):
            return self.saves

    refused, unread = Child(), Child()
    unread.saves = True
    for child in (refused, unread):
        _SteerLedger(None).attach(child)
        child.result = storage_retry.run_child_turn(child, "x")
        assert child._steer_ledger.missed() == "use staging"
    assert len(refused.messages_sent) == 1 and refused.result["pending_steer"] == "use staging"
    assert len(unread.messages_sent) == 2


def test_a_child_stopped_during_its_last_retry_is_not_left_resumable():
    class Child:
        session_id, calls = "s", 0

        def run_conversation(self, **_kw):
            self.calls += 1
            self._late_interrupt = {} if self.calls == 4 else None
            return {"failed": True, "failure_reason": BUSY, "messages": [{"role": "user", "content": "x"}]}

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
