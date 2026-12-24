"""t_cf95bcf6: a green ``--wake-on-exit`` job wake is dropped only when its session already read the result.

Every drop is paired with the nearest case that must still wake. The wake goes through the real control-socket
handler; the transcript is a real state.db."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing

import pytest

from gateway import job_wake_read as jobs
from gateway import kanban_wake_freshness as fresh
from gateway.run import GatewayRunner
from hermes_state import SessionDB, _default_db_path
from tests.gateway.test_control_socket_wake import (  # noqa: F401
    RecordingAdapter, _human_turn, _params, _runner, store,
)

NAME, LAST = "ci-wait-19568-1223", 'RESULT "green" 34 checks \u2014 0 red'
PR = "ANG-Ventures/hermes-home#19568"
ENDED = time.time() - 600


@pytest.fixture
def rig(store):  # noqa: F811
    sid = _human_turn(store).session_id
    store.test_db_path = _default_db_path()  # the profile's state.db, which the gateway store writes
    store.test_db = SessionDB(db_path=store.test_db_path)
    store.test_db.create_session(sid, source="discord")
    yield store, sid
    store.test_db.close()


def _job(**kw):
    return {"name": NAME, "rc": "0", "ended_at": ENDED, "queued_at": ENDED - 900, "last": LAST, **kw}


def _wake(store, **job):  # noqa: F811
    adapter = RecordingAdapter()
    res = asyncio.run(_runner(store, adapter)._deliver_control_wake(
        _params(text=f"[detached-run] FINISHED\nlast: {LAST}", job_result=_job(**job))))
    assert res["delivered"]
    return adapter.handled[0]


def _tool(store, sid, command, output, at, call="c1"):  # noqa: F811
    db = store.test_db
    db.append_message(sid, "assistant", "", tool_calls=[
        {"id": call, "type": "function", "function": {"name": "terminal",
                                                       "arguments": json.dumps({"command": command})}}])
    db.append_message(sid, "tool", json.dumps({"output": output}), tool_call_id=call, tool_name="terminal")
    with closing(sqlite3.connect(store.test_db_path)) as conn, conn:
        conn.execute("UPDATE messages SET timestamp = ? WHERE id > (SELECT MAX(id) - 2 FROM messages)", (at,))


def _dropped(event, sid):
    return asyncio.run(jobs.drop_handled_job(event, sid))


READ = f"tail -n 5 ~/.hermes/var/detached/{NAME}/log"


def test_result_read_after_the_job_ended_is_dropped_and_logged(rig):
    store, sid = rig  # noqa: F811
    event = _wake(store)
    _tool(store, sid, READ, f"line\nlast: {LAST}\n", ENDED + 30)
    # the real admitted-turn entry stops before any session or model setup
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.session_store = store
    key = next(k for k, e in store._entries.items() if e.session_id == sid)
    assert asyncio.run(runner._handle_message_with_agent_admitted(event, event.source, key, 0)) is None
    (row,) = [json.loads(x) for p in fresh.release_log_dir().glob("*.jsonl") for x in p.read_text(encoding="utf-8").splitlines()]
    assert (row["class"], row["action"], row["job"]) == ("already-read", "dropped", NAME)
    assert LAST in row["dropped_text"]


@pytest.mark.parametrize("command, output, at", [
    (READ, f"{LAST}", ENDED - 5),                       # read while it was still running
    (READ, "still waiting", ENDED + 30),                # read, but not the result
    (READ, f"{LAST}7", ENDED + 30),                     # a longer number: Prism 9ff50b754b4a, round 2
    (READ, f"{LAST}, 3 failed", ENDED + 30),            # the line goes on
    ("uptime", f"{LAST}", ENDED + 30),                  # the same words from something else
    (READ.replace(NAME, NAME + "-b"), LAST, ENDED + 30),  # another job whose name starts the same
])
def test_unread_result_still_wakes(rig, command, output, at):
    store, sid = rig  # noqa: F811
    event = _wake(store)
    _tool(store, sid, command, output, at)
    assert _dropped(event, sid) is False


@pytest.mark.parametrize("rc", ["1", "4", "orphaned", ""])
def test_a_failed_job_always_wakes(rig, rc):
    store, sid = rig  # noqa: F811
    event = _wake(store, rc=rc)
    _tool(store, sid, READ, LAST, ENDED + 30)
    assert jobs.JOB_META_KEY not in event.metadata
    assert _dropped(event, sid) is False


def test_a_human_message_merged_into_the_wake_is_never_dropped(rig):
    store, sid = rig  # noqa: F811
    event = _wake(store)
    _tool(store, sid, READ, LAST, ENDED + 30)
    event.text += "\n\nalso look at the door"
    assert _dropped(event, sid) is False


def test_short_last_line_and_unknown_session_still_wake(rig):
    store, sid = rig  # noqa: F811
    _tool(store, sid, READ, "done", ENDED + 30)
    assert _dropped(_wake(store, last="done"), sid) is False
    assert _dropped(_wake(store), None) is False


LAND = "python3 scripts/operator-approve-now.py"


@pytest.mark.parametrize("pr_wait, line, drop, command", [(*row, LAND) for row in [
    (PR, f"queued\nMERGED {PR} b3fa2fc1aa", True),    # stored JSON-escaped: an `n` right before MERGED
    (PR, f"MERGED {PR}0 b3fa2fc1aa", False),            # another PR
    (PR, f"survivor PR open; closes on merged=true ({PR})", False),
    (PR, f"NOT MERGED {PR} b3fa2fc1aa", False),         # Prism 9ff50b754b4a
    ("", f"MERGED {PR} b3fa2fc1aa", False),             # the job does more than wait for this PR
]] + [(PR, f"MERGED {PR} b3fa2fc1aa", False, "hermes kanban show t_1")])   # not this session's land command
def test_pr_checks_waiter_for_a_pr_the_session_merged(rig, pr_wait, line, drop, command):
    store, sid = rig  # noqa: F811
    event = _wake(store, pr_wait=pr_wait)
    _tool(store, sid, command, line, ENDED + 30)
    assert _dropped(event, sid) is drop


def test_a_wake_whose_release_row_cannot_be_written_is_delivered(rig):
    """Prism 05e0072849f0: the row is the only copy of a dropped wake."""
    store, sid = rig  # noqa: F811
    event = _wake(store)
    _tool(store, sid, READ, LAST, ENDED + 30)
    root = fresh.release_log_dir()
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("a file, not a folder", encoding="utf-8")
    assert _dropped(event, sid) is False


def test_kill_switch_delivers_and_still_logs(rig):
    from hermes_constants import get_default_hermes_root

    store, sid = rig  # noqa: F811
    event = _wake(store)
    _tool(store, sid, READ, LAST, ENDED + 30)
    off = get_default_hermes_root().joinpath(*jobs.JOB_DROPS_OFF)
    off.parent.mkdir(parents=True, exist_ok=True)
    off.touch()
    assert _dropped(event, sid) is False
    (row,) = [json.loads(x) for p in fresh.release_log_dir().glob("*.jsonl") for x in p.read_text(encoding="utf-8").splitlines()]
    assert row["action"] == "delivered" and row["drops_off"] is True
