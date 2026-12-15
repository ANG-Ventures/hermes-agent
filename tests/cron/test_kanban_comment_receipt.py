"""Scheduler-owned receipts on Kanban comments (t_9a759526).

A comment carries ``cron_job`` / ``cron_execution_id`` only when the scheduler
itself proves the writer runs inside the script child it spawned for a RUNNING
attempt of a job that opted in with ``kanban_comment_receipt: true``. The env
names the scheduler sets (job id, run token) only select the ledger row; they
prove nothing alone. Ordinary author resolution and permissions are unchanged.

The positive case is real: ``run_one_job`` spawns a real script, which runs the
real ``hermes kanban comment`` CLI in a grandchild process. The negatives copy
that exact env into processes that are not that child, or break one link of the
proof at a time.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process ancestry")

REPO = Path(__file__).resolve().parents[2]

# The script the scheduler runs: it posts one comment through the real CLI and
# dumps the env the scheduler gave it, so the negatives can replay that env.
SCRIPT = """#!/usr/bin/env bash
env -0 > "{envdump}"
# HERMES_HOME is the one the scheduler passed down; only the code path is pinned.
PYTHONPATH="{repo}" "{python}" -P -c \
  'import sys; from hermes_cli.main import main; sys.argv[0]="hermes"; main()' \
  kanban comment {tid} "{body}"
"""


@pytest.fixture
def env(hermes_env, monkeypatch):
    import cron.scheduler as sched
    from hermes_cli import kanban_db as kb

    sched.clear_shutdown()
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_CRON_JOB_ID",
                 "_HERMES_CRON_SCRIPT_RUN", "HERMES_KANBAN_DB", kb.OPERATOR_TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)
    kb.init_db()
    yield hermes_env
    sched.clear_shutdown()


def _card(title="t") -> str:
    from hermes_cli import kanban as kc

    return json.loads(kc.run_slash(f"--board default create '{title}' --assignee alice --json"))["id"]


def _job(home: Path, tid: str, body: str, *, opt_in=True):
    from cron.jobs import create_job, get_job, update_job

    envdump = home / f"env-{body}.bin"
    (home / "scripts" / f"post-{body}.sh").write_text(
        SCRIPT.format(envdump=envdump, repo=REPO, python=sys.executable,
                      tid=tid, body=body), encoding="utf-8")
    job = create_job(prompt=None, schedule="*/5 * * * *", name=f"route-{body}",
                     script=f"post-{body}.sh", no_agent=True, deliver="local")
    if opt_in is not None:
        update_job(job["id"], {"kanban_comment_receipt": opt_in})
    return get_job(job["id"]), envdump


def _show_comments(tid: str) -> list[dict]:
    from hermes_cli import kanban as kc

    return json.loads(kc.run_slash(f"--board default show {tid} --json"))["comments"]


def _commented_payloads(tid: str) -> list[dict]:
    from hermes_cli import kanban_db as kb

    with kb.connect() as conn:
        rows = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='commented' ORDER BY id",
            (tid,)).fetchall()
    return [json.loads(r["payload"]) for r in rows]


def _read_env(dump: Path) -> dict[str, str]:
    pairs = [p for p in dump.read_bytes().split(b"\0") if b"=" in p]
    return dict(p.decode().split("=", 1) for p in pairs)


def _ledger(home: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(home / "cron" / "executions.db")
    conn.row_factory = sqlite3.Row
    return conn


def _running_row(home: Path, job_id: str, *, script_pid: int, token: str,
                 started=None) -> str:
    """A RUNNING attempt of ``job_id`` whose recorded script child is ``script_pid``."""
    from cron.executions import create_execution, mark_execution_running, record_script_receipt

    exec_id = create_execution(job_id, source="test")["id"]
    assert mark_execution_running(exec_id) is not None
    assert record_script_receipt(exec_id, job_id, pid=script_pid,
                                 token_sha256=hashlib.sha256(token.encode()).hexdigest())
    if started is not None:
        with _ledger(home) as conn:
            conn.execute("UPDATE executions SET script_started_at=? WHERE id=?", (started, exec_id))
    return exec_id


def _comment_in_process(monkeypatch, tid: str, body: str, *, job: str, token: str):
    """``hermes kanban comment`` run by THIS process with the scheduler env copied in."""
    from hermes_cli import kanban as kc

    monkeypatch.setenv("HERMES_CRON_JOB_ID", job)
    monkeypatch.setenv("_HERMES_CRON_SCRIPT_RUN", token)
    kc.run_slash(f"comment {tid} '{body}'")
    return next(c for c in _show_comments(tid) if c["body"] == body)


# --- the real scheduled positive -----------------------------------------------------------


def test_real_scheduled_script_comment_carries_the_receipt(env):
    import cron.scheduler as sched
    from cron.executions import list_executions
    from hermes_cli.kanban_identity import CRON_JOB_ID_ENV, CRON_SCRIPT_RUN_TOKEN_ENV
    from cron.scheduler_script import SCRIPT_RUN_TOKEN_ENV

    assert CRON_SCRIPT_RUN_TOKEN_ENV == SCRIPT_RUN_TOKEN_ENV and CRON_JOB_ID_ENV == "HERMES_CRON_JOB_ID"
    tid = _card()
    job, dump = _job(env, tid, "scheduled")
    assert job["kanban_comment_receipt"] is True
    assert sched.run_one_job(job) is True, job

    [comment] = _show_comments(tid)
    [execution] = list_executions(job_id=job["id"])
    assert execution["status"] == "completed"
    assert comment["body"] == "scheduled"
    assert comment["cron_job"] == job["id"]
    assert comment["cron_execution_id"] == execution["id"]
    # Ordinary author resolution is unchanged: the receipt grants no label.
    assert comment["author"] == "unverified:default"
    [payload] = _commented_payloads(tid)
    assert (payload["cron_job"], payload["cron_execution_id"]) == (job["id"], execution["id"])
    # The raw token never reaches the ledger, only its digest.
    token = _read_env(dump)[SCRIPT_RUN_TOKEN_ENV]
    assert execution["script_token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    with _ledger(env) as conn:
        dumped = "\n".join(conn.iterdump())
    assert token not in dumped


def test_job_without_opt_in_writes_no_receipt(env):
    import cron.scheduler as sched
    from cron.executions import list_executions

    tid = _card()
    for opt, body in ((None, "noopt"), ("true", "stringopt")):  # literal True only
        job, _dump = _job(env, tid, body, opt_in=opt)
        assert sched.run_one_job(job) is True
        [execution] = list_executions(job_id=job["id"])
        assert execution["script_token_sha256"] is None
    comments = _show_comments(tid)
    assert [c["body"] for c in comments] == ["noopt", "stringopt"]
    assert all(c["cron_job"] is None and c["cron_execution_id"] is None for c in comments)


# --- absence on every other writer -----------------------------------------------------------


def test_ordinary_cli_comment_has_no_receipt(env):
    tid = _card()
    from hermes_cli import kanban as kc

    kc.run_slash(f"comment {tid} 'plain'")
    [comment] = _show_comments(tid)
    assert comment["cron_job"] is None and comment["cron_execution_id"] is None
    assert "cron_job" not in _commented_payloads(tid)[0]


def test_copied_env_in_a_non_descendant_gets_no_receipt(env, monkeypatch):
    """The scheduler's exact env replayed by a process that is not the script child."""
    job_id, token = "job-forged", "f" * 32
    sleeper = subprocess.Popen(["sleep", "30"])  # live, real, but not our ancestor
    try:
        _running_row(env, job_id, script_pid=sleeper.pid, token=token)
        tid = _card()
        comment = _comment_in_process(monkeypatch, tid, "forged", job=job_id, token=token)
    finally:
        sleeper.kill()
        sleeper.wait()
    assert comment["cron_job"] is None and comment["author"] == "unverified:default"


def test_unit_positive_then_each_broken_link_fails_closed(env, monkeypatch):
    """This process as the recorded script child: receipt. Then break one link at a time."""
    from cron.executions import finish_execution

    tid = _card()
    me = os.getpid()
    exec_id = _running_row(env, "job-a", script_pid=me, token="tok-a")
    ok = _comment_in_process(monkeypatch, tid, "ok", job="job-a", token="tok-a")
    assert (ok["cron_job"], ok["cron_execution_id"]) == ("job-a", exec_id)

    # Wrong job: the env names another job than the row's.
    wrong = _comment_in_process(monkeypatch, tid, "wrong-job", job="job-b", token="tok-a")
    # Token digest mismatch.
    badtok = _comment_in_process(monkeypatch, tid, "bad-token", job="job-a", token="tok-x")
    # Expired execution: the attempt is terminal; no writes ride on it afterwards.
    finish_execution(exec_id, success=True)
    expired = _comment_in_process(monkeypatch, tid, "expired", job="job-a", token="tok-a")
    # Recycled pid: the row's start fingerprint is not this process's.
    _running_row(env, "job-c", script_pid=me, token="tok-c", started=1)
    recycled = _comment_in_process(monkeypatch, tid, "recycled", job="job-c", token="tok-c")
    for c in (wrong, badtok, expired, recycled):
        assert c["cron_job"] is None and c["cron_execution_id"] is None, c["body"]


def test_dispatched_worker_between_caller_and_script_gets_no_receipt(env, monkeypatch):
    """A worker spawned under the script is a worker, not the job."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _process_fingerprint

    tid = _card()
    _running_row(env, "job-w", script_pid=os.getppid(), token="tok-w")
    with kb.connect() as conn:
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, worker_pid, worker_started_at, "
            "started_at) VALUES (?, 'daedalus', 'running', ?, ?, 1)",
            (tid, os.getpid(), _process_fingerprint(os.getpid())))
        conn.commit()
    c = _comment_in_process(monkeypatch, tid, "worker", job="job-w", token="tok-w")
    assert c["cron_job"] is None


@pytest.mark.parametrize("damage", ["missing", "garbage", "pre_migration"])
def test_unavailable_provenance_posts_the_comment_unverified(env, monkeypatch, damage):
    tid = _card()
    _running_row(env, "job-u", script_pid=os.getpid(), token="tok-u")
    from cron.executions import close_shared_connections

    close_shared_connections()
    ledger = env / "cron" / "executions.db"
    if damage == "missing":
        for p in ledger.parent.glob("executions.db*"):
            p.unlink()
    elif damage == "garbage":
        for p in ledger.parent.glob("executions.db*"):
            p.unlink()
        ledger.write_bytes(b"not a database" * 100)
    else:
        with _ledger(env) as conn:
            conn.execute("ALTER TABLE executions DROP COLUMN script_token_sha256")
    c = _comment_in_process(monkeypatch, tid, f"unavail-{damage}", job="job-u", token="tok-u")
    assert c["cron_job"] is None and c["cron_execution_id"] is None


def test_receipt_is_not_caller_settable(env):
    import inspect

    from hermes_cli import kanban as kc
    from hermes_cli import kanban_db as kb

    params = inspect.signature(kb.add_comment).parameters
    assert not any(p.startswith("cron") for p in params)
    tid = _card()
    out = kc.run_slash(f"comment {tid} 'x' --cron-job job-a")
    assert "unrecognized arguments" in out or "error" in out.lower()
    assert _show_comments(tid) == []


# --- binding and backward-compatible reads ----------------------------------------------------


def test_receipt_is_bound_to_board_card_comment_and_body(env, monkeypatch):
    from hermes_cli import kanban_db as kb

    tid, other = _card("a"), _card("b")
    _running_row(env, "job-r", script_pid=os.getpid(), token="tok-r")
    good = _comment_in_process(monkeypatch, tid, "original", job="job-r", token="tok-r")
    assert good["cron_job"] == "job-r"
    keep = _comment_in_process(monkeypatch, tid, "untouched", job="job-r", token="tok-r")
    with kb.connect() as conn:
        row = conn.execute("SELECT * FROM task_comments WHERE body='original'").fetchone()
        # Body rewritten after the write.
        conn.execute("UPDATE task_comments SET body='rewritten' WHERE id=?", (row["id"],))
        # The same receipt columns copied onto another card's comment.
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at, cron_job, "
            "cron_execution_id, cron_receipt_sha256) VALUES (?,?,?,?,?,?,?)",
            (other, row["author"], "original", row["created_at"], row["cron_job"],
             row["cron_execution_id"], row["cron_receipt_sha256"]))
        # Receipt columns hand-set without any digest.
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at, cron_job, "
            "cron_execution_id) VALUES (?,?,?,?,?,?)",
            (other, "x", "handset", 1, "job-r", "e1"))
        conn.commit()
    by_body = {c["body"]: c for c in _show_comments(tid) + _show_comments(other)}
    assert by_body["rewritten"]["cron_job"] is None
    assert by_body["original"]["cron_job"] is None  # the copy on the other card
    assert by_body["handset"]["cron_job"] is None
    assert by_body["untouched"]["cron_job"] == "job-r" == keep["cron_job"]
    # Read under another board name: the digest names the board it was written on.
    with kb.connect() as conn:
        row = conn.execute("SELECT * FROM task_comments WHERE body='untouched'").fetchone()
    token = kb._CURRENT_BOARD_OVERRIDE.set("elsewhere")
    try:
        monkeypatch.setattr(kb, "get_current_board", lambda: "elsewhere")
        assert kb.verified_cron_receipt(row) == (None, None)
    finally:
        kb._CURRENT_BOARD_OVERRIDE.reset(token)


def test_legacy_rows_and_pre_migration_boards_read_unverified(env, tmp_path):
    from hermes_cli import kanban_db as kb

    legacy = sqlite3.connect(tmp_path / "legacy.db")
    legacy.row_factory = sqlite3.Row
    legacy.execute("CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT, author TEXT, "
                   "body TEXT, created_at INTEGER)")
    legacy.execute("INSERT INTO task_comments VALUES (1, 't_1', 'a', 'b', 1)")
    row = legacy.execute("SELECT * FROM task_comments").fetchone()
    c = kb.Comment.from_row(row)
    assert (c.cron_job, c.cron_execution_id, c.author, c.body) == (None, None, "a", "b")
    # A board migrated in place keeps its existing comments NULL (never reclassified).
    tid = _card()
    from hermes_cli import kanban as kc

    kc.run_slash(f"comment {tid} 'before'")
    with kb.connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(task_comments)")}
    assert {"cron_job", "cron_execution_id", "cron_receipt_sha256"} <= cols
    [c] = _show_comments(tid)
    assert c["cron_job"] is None and c["cron_execution_id"] is None


def test_scheduler_receipt_binds_once_and_only_to_a_running_attempt(env):
    from cron.executions import (
        create_execution, finish_execution, mark_execution_running, record_script_receipt,
    )

    exec_id = create_execution("job-s", source="test")["id"]
    digest = hashlib.sha256(b"t").hexdigest()
    # Claimed, not running yet.
    assert record_script_receipt(exec_id, "job-s", pid=os.getpid(), token_sha256=digest) is False
    mark_execution_running(exec_id)
    assert record_script_receipt(exec_id, "job-other", pid=os.getpid(), token_sha256=digest) is False
    assert record_script_receipt(exec_id, "job-s", pid=os.getpid(), token_sha256=digest) is True
    # Never rebound to another child.
    assert record_script_receipt(exec_id, "job-s", pid=os.getppid(), token_sha256=digest) is False
    finish_execution(exec_id, success=True)
    exec2 = create_execution("job-s", source="test")["id"]
    finish_execution(exec2, success=True)
    assert record_script_receipt(exec2, "job-s", pid=os.getpid(), token_sha256=digest) is False
