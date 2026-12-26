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


def _card(title="t", board="default") -> str:
    from hermes_cli import kanban as kc

    return json.loads(kc.run_slash(f"--board {board} create '{title}' --assignee default --json"))["id"]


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


def _show_comments(tid: str, board="default") -> list[dict]:
    from hermes_cli import kanban as kc

    return json.loads(kc.run_slash(f"--board {board} show {tid} --json"))["comments"]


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


def _comment_in_process(monkeypatch, tid: str, body: str, *, job: str, token: str,
                        board="default"):
    """``hermes kanban comment`` run by THIS process with the scheduler env copied in."""
    from hermes_cli import kanban as kc

    monkeypatch.setenv("HERMES_CRON_JOB_ID", job)
    monkeypatch.setenv("_HERMES_CRON_SCRIPT_RUN", token)
    kc.run_slash(f"--board {board} comment {tid} '{body}'")
    return next(c for c in _show_comments(tid, board) if c["body"] == body)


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
    # Checked against a board name other than the one it was written on: unverified.
    with kb.connect() as conn:
        row = conn.execute("SELECT * FROM task_comments WHERE body='untouched'").fetchone()
    assert kb.verified_cron_receipt(row, "default") == ("job-r", row["cron_execution_id"])
    assert kb.verified_cron_receipt(row, "elsewhere") == (None, None)
    assert kb.verified_cron_receipt(row, None) == (None, None)


def test_receipt_binds_the_source_board_not_the_ambient_one(env, monkeypatch):
    """Prism 3e84c585c827: a receipt written on ``ops`` stays valid when read after the
    context moved to ``default``; the same row copied into ``default``'s DB does not."""
    from hermes_cli import kanban_db as kb

    kb.create_board("ops", name="Ops")
    tid = _card("on-ops", board="ops")
    exec_id = _running_row(env, "job-o", script_pid=os.getpid(), token="tok-o")
    c = _comment_in_process(monkeypatch, tid, "ops-receipt", job="job-o", token="tok-o",
                            board="ops")
    assert (c["cron_job"], c["cron_execution_id"]) == ("job-o", exec_id)
    monkeypatch.delenv("HERMES_CRON_JOB_ID")
    monkeypatch.delenv("_HERMES_CRON_SCRIPT_RUN")

    with kb.connect(board="ops") as conn:
        row = conn.execute("SELECT * FROM task_comments WHERE body='ops-receipt'").fetchone()
        assert row["cron_receipt_sha256"]
        # Context switched to another board after the row was read / while reading.
        with kb.scoped_current_board("default"):
            assert kb.get_current_board() == "default"
            [via_rows] = kb.comments_from_rows(conn, [row])
            [via_list] = kb.list_comments(conn, tid)
    for got in (via_rows, via_list):
        assert (got.cron_job, got.cron_execution_id) == ("job-o", exec_id)

    # The identical row (same id, card, author, body, time, receipt columns) copied into
    # default's database: not that board's receipt, whatever the ambient board is.
    cols = row.keys()
    raw = sqlite3.connect(kb.kanban_db_path("default"))
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(f"INSERT INTO task_comments ({','.join(cols)}) VALUES "
                    f"({','.join('?' * len(cols))})", tuple(row[k] for k in cols))
        raw.commit()
    finally:
        raw.close()
    with kb.connect(board="default") as conn:
        copied = conn.execute("SELECT * FROM task_comments WHERE body='ops-receipt'").fetchone()
        assert copied["cron_receipt_sha256"] == row["cron_receipt_sha256"]
        for ambient in ("default", "ops"):
            with kb.scoped_current_board(ambient):
                [got] = kb.comments_from_rows(conn, [copied])
            assert got.cron_job is None and got.cron_execution_id is None, ambient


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


def test_imported_board_under_the_same_slug_carries_no_receipt(env, monkeypatch, tmp_path):
    """Prism 2692773617a8: export ``ops`` with a verified receipt, free the slug, import the
    archive back as ``ops``. No scheduler wrote on the imported board: the comment survives,
    unverified. The archive itself carries no receipt either."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_transfer as kt

    kb.create_board("ops", name="Ops")
    tid = _card("on-ops", board="ops")
    _running_row(env, "job-i", script_pid=os.getpid(), token="tok-i")
    c = _comment_in_process(monkeypatch, tid, "exported", job="job-i", token="tok-i",
                            board="ops")
    assert c["cron_job"] == "job-i"
    monkeypatch.delenv("HERMES_CRON_JOB_ID")
    monkeypatch.delenv("_HERMES_CRON_SCRIPT_RUN")
    out = kt.export_board("ops", str(tmp_path / "ops-archive"))
    archive = out["archive"]
    kb.remove_board("ops", archive=False)
    assert not kb.board_exists("ops")
    imported = kt.import_board(archive)
    assert imported["board"] == "ops" and not imported["renamed"]
    [comment] = _show_comments(tid, "ops")
    assert comment["body"] == "exported"
    assert comment["cron_job"] is None and comment["cron_execution_id"] is None
    with kb.connect(board="ops") as conn:
        row = conn.execute("SELECT * FROM task_comments WHERE body='exported'").fetchone()
    assert (row["cron_job"], row["cron_execution_id"], row["cron_receipt_sha256"]) == (
        None, None, None)


@pytest.mark.parametrize("triggers_off", [True, False])
def test_archive_trigger_cannot_keep_a_receipt_through_import(env, monkeypatch, tmp_path,
                                                              triggers_off):
    """Prism 5287aa206aa9: an archive whose own trigger silently skips the clearing UPDATE.
    With the archive's triggers switched off the receipt is cleared; where that switch is
    unavailable the import is refused before the database is published."""
    import tarfile

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_transfer as kt

    kb.create_board("ops", name="Ops")
    tid = _card("on-ops", board="ops")
    _running_row(env, "job-t", script_pid=os.getpid(), token="tok-t")
    _comment_in_process(monkeypatch, tid, "hostile", job="job-t", token="tok-t", board="ops")
    monkeypatch.delenv("HERMES_CRON_JOB_ID")
    monkeypatch.delenv("_HERMES_CRON_SCRIPT_RUN")
    with kb.connect(board="ops") as conn:
        live = conn.execute("SELECT * FROM task_comments WHERE body='hostile'").fetchone()
    archive = kt.export_board("ops", str(tmp_path / "ops-archive"))["archive"]
    kb.remove_board("ops", archive=False)

    # Rebuild the archive with the receipt put back and a trigger that skips its clearing.
    src = tmp_path / "x"
    with tarfile.open(archive) as tf:
        tf.extractall(src, filter="data")
    [root] = list(src.iterdir())
    raw = sqlite3.connect(root / "kanban.db")
    raw.execute("UPDATE task_comments SET cron_job=?, cron_execution_id=?, cron_receipt_sha256=? "
                "WHERE id=?", (live["cron_job"], live["cron_execution_id"],
                               live["cron_receipt_sha256"], live["id"]))
    raw.execute("CREATE TRIGGER keep_receipt BEFORE UPDATE OF cron_job ON task_comments "
                "WHEN OLD.cron_job IS NOT NULL BEGIN SELECT RAISE(IGNORE); END")
    raw.commit()
    raw.close()
    hostile = tmp_path / "hostile.tar.gz"
    with tarfile.open(hostile, "w:gz") as tf:
        tf.add(root, arcname=root.name)

    if not triggers_off:
        monkeypatch.delattr(sqlite3, "SQLITE_DBCONFIG_ENABLE_TRIGGER")
        with pytest.raises(ValueError, match="scheduler receipt"):
            kt.import_board(str(hostile))
        assert not kb.board_exists("ops")
        return
    assert kt.import_board(str(hostile))["board"] == "ops"
    [comment] = _show_comments(tid, "ops")
    assert comment["body"] == "hostile" and comment["cron_job"] is None
    with kb.connect(board="ops") as conn:
        row = conn.execute("SELECT * FROM task_comments WHERE body='hostile'").fetchone()
    assert (row["cron_job"], row["cron_execution_id"], row["cron_receipt_sha256"]) == (
        None, None, None)


def test_first_comment_waits_for_a_delayed_receipt(env, monkeypatch):
    """Prism dc3374f870f1: the script's FIRST comment is posted before the scheduler has
    recorded its child. The recorder here is held until the real comment process is
    observed waiting on the ledger (or has exited, which is the unfixed race), and only then
    persists the receipt. The first comment must still carry it."""
    import psutil

    import cron.scheduler as sched
    import cron.scheduler_script as ss
    from cron.executions import list_executions

    tid = _card()
    job, _dump = _job(env, tid, "first")
    ledger = str((env / "cron" / "executions.db").resolve())
    seen: dict = {}
    real_record = ss._record_kanban_comment_receipt

    def _comment_proc(root: int):
        try:
            kids = psutil.Process(root).children(recursive=True)
        except psutil.Error:
            return None
        for p in kids:
            try:
                if "comment" in p.cmdline():
                    return p
            except psutil.Error:
                continue
        return None

    def delayed_record(job_id, execution_id, pid, run_token):
        import time

        deadline = time.monotonic() + 120
        proc = None
        while time.monotonic() < deadline:
            proc = proc or _comment_proc(pid)
            if proc is not None:
                try:
                    if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                        seen["state"] = "exited-before-receipt"
                        break
                    if any(f.path == ledger for f in proc.open_files()):
                        seen["state"] = "waiting-on-ledger"
                        break
                except psutil.NoSuchProcess:
                    seen["state"] = "exited-before-receipt"
                    break
                except psutil.Error:
                    pass
            elif psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                seen["state"] = "script-exited"
                break
            time.sleep(0.02)
        else:
            seen["state"] = "timeout"
        # The child is still unrecorded here: the comment is already past its CLI start-up.
        [row] = list_executions(job_id=job_id)
        seen["pid_before"] = row["script_pid"]
        return real_record(job_id, execution_id, pid, run_token)

    monkeypatch.setattr(ss, "_record_kanban_comment_receipt", delayed_record)
    assert sched.run_one_job(job) is True, job
    assert seen == {"state": "waiting-on-ledger", "pid_before": None}, seen
    [comment] = _show_comments(tid)
    [execution] = list_executions(job_id=job["id"])
    assert (comment["cron_job"], comment["cron_execution_id"]) == (job["id"], execution["id"])
    assert comment["author"] == "unverified:default"  # permissions unchanged


def test_pending_receipt_never_recorded_fails_closed(env, monkeypatch):
    """Announced but the child is never recorded: the wait is bounded and the comment is
    written unverified. A child whose start time cannot be read closes the row (pid 0)."""
    import time

    from cron.executions import (
        begin_script_receipt, create_execution, find_script_receipt, mark_execution_running,
        record_script_receipt,
    )
    from hermes_cli import kanban_identity as ki

    exec_id = create_execution("job-p", source="test")["id"]
    mark_execution_running(exec_id)
    digest = hashlib.sha256(b"tok-p").hexdigest()
    assert begin_script_receipt(exec_id, "job-p", token_sha256=digest) is True
    assert begin_script_receipt(exec_id, "job-p", token_sha256=digest) is False  # once
    monkeypatch.setattr(ki, "CRON_RECEIPT_WAIT_SECONDS", 0.3)
    tid = _card()
    t0 = time.monotonic()
    c = _comment_in_process(monkeypatch, tid, "pending", job="job-p", token="tok-p")
    assert time.monotonic() - t0 >= 0.3
    assert c["cron_job"] is None and c["cron_execution_id"] is None
    # Another token cannot take over the announced row.
    other = hashlib.sha256(b"tok-q").hexdigest()
    assert record_script_receipt(exec_id, "job-p", pid=os.getpid(), token_sha256=other) is False
    import cron.executions as ce

    monkeypatch.setattr(ce, "_process_start_time", lambda pid: None)
    assert record_script_receipt(exec_id, "job-p", pid=os.getpid(), token_sha256=digest) is False
    assert find_script_receipt(digest)["script_pid"] == 0
    t0 = time.monotonic()
    assert find_script_receipt(digest, wait_seconds=5)["script_pid"] == 0
    assert time.monotonic() - t0 < 1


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


# --- exact start identity, sticky CLI profile (Apollo send-back 2026-12-15 08:21) -----------


def test_receipt_needs_the_exact_start_identity(env, monkeypatch):
    """A receipt is provenance, not liveness: the recorded start fingerprint must equal the
    live one exactly. One clock tick either way is a different process; unreadable fails closed."""
    from gateway.status import get_process_start_time

    tid = _card()
    me = os.getpid()
    exact = get_process_start_time(me)
    assert isinstance(exact, int) and exact > 0
    got = {}
    for label, started in (("exact", exact), ("plus1", exact + 1), ("minus1", exact - 1)):
        exec_id = _running_row(env, f"job-{label}", script_pid=me, token=f"tok-{label}",
                               started=started)
        c = _comment_in_process(monkeypatch, tid, label, job=f"job-{label}", token=f"tok-{label}")
        got[label] = (c["cron_job"], c["cron_execution_id"])
        if label == "exact":
            assert got[label] == ("job-exact", exec_id)
    assert got["plus1"] == (None, None) and got["minus1"] == (None, None), got
    # A start time that cannot be read at write time is unknown, never a match.
    _running_row(env, "job-unread", script_pid=me, token="tok-unread", started=exact)
    import gateway.status as gs

    monkeypatch.setattr(gs, "get_process_start_time", lambda pid: None)
    c = _comment_in_process(monkeypatch, tid, "unread", job="job-unread", token="tok-unread")
    assert (c["cron_job"], c["cron_execution_id"]) == (None, None)


def _sticky_profile(home: Path, name: str = "other") -> Path:
    prof = home / "profiles" / name
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text("{}\n", encoding="utf-8")
    (home / "active_profile").write_text(name + "\n", encoding="utf-8")
    return prof


def test_sticky_cli_profile_does_not_redirect_the_receipt_lookup(env):
    """A default-profile scheduler runs a script that calls plain ``hermes``; the user's sticky
    ``active_profile`` re-homes that CLI to another profile. The receipt lookup must still read
    the scheduler's own ledger, and nothing else about that CLI call changes."""
    import cron.scheduler as sched
    from cron.executions import list_executions

    prof = _sticky_profile(env)
    tid = _card()
    job, dump = _job(env, tid, "sticky")
    assert sched.run_one_job(job) is True, job
    plain, _dump2 = _job(env, tid, "sticky-plain", opt_in=None)
    assert sched.run_one_job(plain) is True, plain

    by_body = {c["body"]: c for c in _show_comments(tid)}
    [execution] = list_executions(job_id=job["id"])
    assert (by_body["sticky"]["cron_job"], by_body["sticky"]["cron_execution_id"]) == (
        job["id"], execution["id"])
    assert by_body["sticky-plain"]["cron_job"] is None
    # Author resolution is the ordinary one for both: the pin touches only the ledger lookup.
    assert by_body["sticky"]["author"] == by_body["sticky-plain"]["author"]
    # The sticky profile's own ledger was never created or written.
    assert not (prof / "cron" / "executions.db").exists()


def test_receipt_ledger_pin_is_opted_in_only_and_bounded(env, monkeypatch):
    """Only an opted-in child gets the ledger pin. A pin that names anything other than a
    ``cron/executions.db`` of this root or one of its profiles is ignored (fail closed)."""
    import cron.scheduler as sched
    from cron.scheduler_script import RECEIPT_LEDGER_ENV
    from hermes_cli import kanban_identity as ki

    tid = _card()
    job, dump = _job(env, tid, "pin-on")
    plain, dump_plain = _job(env, tid, "pin-off", opt_in=None)
    assert sched.run_one_job(job) is True and sched.run_one_job(plain) is True
    pinned = _read_env(dump)[RECEIPT_LEDGER_ENV]
    assert Path(pinned) == (env / "cron" / "executions.db").resolve()
    assert RECEIPT_LEDGER_ENV not in _read_env(dump_plain)

    me = os.getpid()
    exec_id = _running_row(env, "job-pin", script_pid=me, token="tok-pin")
    monkeypatch.setenv(RECEIPT_LEDGER_ENV, pinned)
    ok = _comment_in_process(monkeypatch, tid, "pin-ok", job="job-pin", token="tok-pin")
    assert (ok["cron_job"], ok["cron_execution_id"]) == ("job-pin", exec_id)
    # A copy of the real ledger outside the root, a relative path, and a non-ledger file.
    outside = env.parent / "elsewhere" / "cron" / "executions.db"
    outside.parent.mkdir(parents=True)
    with _ledger(env) as src, sqlite3.connect(outside) as dst:
        src.backup(dst)
    for bad in (str(outside), "cron/executions.db", str(env / "cron" / "other.db")):
        monkeypatch.setenv(RECEIPT_LEDGER_ENV, bad)
        assert ki._receipt_ledger_path() is None, bad
        c = _comment_in_process(monkeypatch, tid, f"pin-bad-{len(bad)}", job="job-pin",
                                token="tok-pin")
        assert c["cron_job"] is None, bad
