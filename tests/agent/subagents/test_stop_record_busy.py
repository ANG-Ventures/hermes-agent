"""A child whose turn dies on a write-locked session database leaves a stop record: written once the lock clears, or
queued in the process and written on the next pass, never a ``running`` row for a child that is gone."""

import json
import sqlite3
import threading
import time

import pytest

from agent.kanban_turn_recovery import STORAGE_BUSY_REASON
from agent.subagents import auto_resume, resumable
from agent.subagents.spawn import delegate_task
from persistence.sqlite.authority import coordination
from persistence_assembly import store_location
from tests.fixtures.storage_holder import raw_holder
from tests.tools.test_delegate_auto_resume import _enable
from tests.tools.test_delegate_continue import _completion, _parent
from tests.tools.test_delegate_resumable import _db_rows, _FailingModel, _forget_process_state

HELD_S = 1.2


def _dies_under_a_lock(monkeypatch, *, patience_s, release=None, second_run=None):
    """One child whose turn fails with the write lock already held by another connection. ``(parent, its id, lock)``
    once its stop record was tried; *release* (seconds) frees the lock by itself. *second_run* runs inside turn 2."""
    parent, stopped, record_stop = _parent(), threading.Event(), resumable.record_stop
    lock = sqlite3.connect(store_location(parent.persistence.scope), isolation_level=None, check_same_thread=False)
    monkeypatch.setattr(raw_holder(parent.persistence), "_TRANSCRIPT_WRITE_PATIENCE_S", patience_s)
    monkeypatch.setattr(coordination, "LEDGER_PATIENCE_S", HELD_S / 12)  # 10 s of a 120 s lock

    class Model(_FailingModel):
        def __call__(self, **kw):
            child = super().__call__(**kw)
            turn = child.run_conversation.side_effect

            def run_conversation(*args, **rest):
                result = turn(*args, **rest)
                if len(self.turns) == 1:
                    lock.execute("BEGIN IMMEDIATE")
                    if release:
                        threading.Timer(release, lock.execute, ["ROLLBACK"]).start()
                elif second_run:
                    second_run()
                return result
            child.run_conversation.side_effect = run_conversation
            return child

    monkeypatch.setattr(resumable, "record_stop", lambda *a: (record_stop(*a), stopped.set()))
    monkeypatch.setattr("run_agent.AIAgent", Model(STORAGE_BUSY_REASON))
    out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
    assert stopped.wait(HELD_S * 3 + 30)
    assert json.loads(delegate_task(action="list", parent_agent=parent))["count"] == 0
    return parent, out["subagent_ids"][0], lock


def test_the_stop_record_waits_out_the_lock_that_ended_the_turn(monkeypatch):
    parent, sid, _lock = _dies_under_a_lock(monkeypatch, patience_s=HELD_S * 1.5, release=HELD_S)
    state, _pinned, record = _db_rows(parent)[sid]
    assert (state, record.get("failure_reason")) == ("resumable", STORAGE_BUSY_REASON)


@pytest.mark.parametrize("next_pass", ["scheduler tick", "the parent's continue"])
def test_a_stop_record_refused_to_the_end_lands_on_the_next_pass(monkeypatch, next_pass):
    parent, sid, lock = _dies_under_a_lock(monkeypatch, patience_s=0.2)
    auto_resume.tick(lambda *_a: None, capacity=0)  # still locked: stays queued
    assert _db_rows(parent)[sid][0] == "running"
    lock.execute("ROLLBACK")
    if next_pass == "scheduler tick":
        auto_resume.tick(lambda *_a: None, capacity=0)
        assert _db_rows(parent)[sid][0] == "resumable"
    else:
        _forget_process_state()  # the durable record alone answers
        out = json.loads(delegate_task(action="continue", subagent_id=sid, message="go on", background=True,
                                       parent_agent=parent))
        assert out.get("status") == "dispatched", out
        _completion(out["delegation_id"])
        assert _db_rows(parent)[sid][0] == "completed"


def test_a_queued_stop_never_ends_a_newer_run_of_the_same_child(monkeypatch):
    seen = []

    def second_run():
        resumable.retry_hand_backs()
        seen.append(_db_rows(parent)[sid][0])
    parent, sid, lock = _dies_under_a_lock(monkeypatch, patience_s=0.2, second_run=second_run)
    lock.execute("ROLLBACK")
    monkeypatch.setattr(resumable, "claim", lambda *_a: (None, None))  # what it answers when its write times out
    out = json.loads(delegate_task(action="continue", subagent_id=sid, message="go on", background=True,
                                   parent_agent=parent))
    _completion(out["delegation_id"])
    assert (seen, _db_rows(parent)[sid][0]) == (["running"], "completed")


def test_a_late_stop_record_keeps_the_times_its_stop_promised(monkeypatch):
    _enable(auto_resume_deadline_minutes=6)
    monkeypatch.setattr(resumable, "_get_storage_retry", lambda: True)  # a busy stop resumes 5 minutes after it
    entries, record_stop, now = [], resumable.record_stop, time.time
    monkeypatch.setattr(resumable, "record_stop", lambda run, entry: (entries.append(entry), record_stop(run, entry)))
    parent, sid, lock = _dies_under_a_lock(monkeypatch, patience_s=0.2)
    lock.execute("ROLLBACK")
    monkeypatch.setattr(time, "time", lambda: now() + 190)  # the queue is drained 190 s after the stop
    auto_resume.tick(lambda *_a: None, capacity=0)
    state, _pinned, record = _db_rows(parent)[sid]
    promised, stopped = entries[0]["auto_resume"], record["stopped_at"]
    expires, = lock.execute("SELECT expires_at FROM resumable_subagents WHERE subagent_id = ?", (sid,)).fetchone()
    assert (state, promised["at"], promised["gives_up_at"]) == ("resumable", stopped + 300, stopped + 360)
    assert (record["next_attempt_at"], record["auto_first_stopped_at"]) == (stopped + 300, stopped)
    assert (stopped < now(), expires) == (True, stopped + resumable._settings()[0] * 3600)
