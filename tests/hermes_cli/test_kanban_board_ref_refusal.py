"""What follows a worker refused by the board pin check: the card, the respawn bound and the waits."""
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as kbd

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("HERMES_KANBAN_", "HERMES_ONLY_MODEL")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = ("records: {board_refs: 'on'}\n"
              "model: {default: fake, provider: custom, base_url: 'http://127.0.0.1:9/v1', api_key: x}\n")
    for home in (tmp_path, tmp_path / "profiles" / "coder"):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(config)
    kb.init_db(board="default")
    kb.create_board("other")
    return tmp_path


def _replace_board(home):
    """Put another board at the default board's path, as a wrong restore does. Open connections keep the old file."""
    path, other = kb.kanban_db_path(board="default"), kb.kanban_db_path(board="other")
    with sqlite3.connect(other) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    for suffix in ("", "-wal", "-shm"):
        if Path(f"{path}{suffix}").exists():
            os.rename(f"{path}{suffix}", home / f"claimed.db{suffix}")
    shutil.copy(other, path)


@pytest.mark.platforms("posix")
def test_a_refused_worker_releases_its_card_and_the_breaker_bounds_the_respawns(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_worker_processes", {})
    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="x", assignee="coder")

        def tick():
            return kbd.dispatch_once(conn, board="default", failure_limit=2, reconcile_orphans=False)

        def worker_ends():
            (proc,) = [p for p in kb._worker_processes.values() if p.poll() is None]
            try:
                assert proc.wait(120) == 1, "the refused worker went on without a board"
            finally:
                proc.kill()

        assert [s[0] for s in tick().spawned] == [card]
        _replace_board(home)
        worker_ends()
        second = tick()     # books the death and, the card being ready again, starts it once more
        assert second.crashed == [card] and [s[0] for s in second.spawned] == [card]
        worker_ends()
        third = tick()
        assert third.auto_blocked == [card] and not third.spawned
        assert not tick().spawned
        task = kb.get_task(conn, card)
        assert (task.status, task.claim_lock) == ("blocked", None)
        errors = [r["error"] for r in conn.execute("SELECT error FROM task_runs ORDER BY id")]
    for error in (*errors, task.last_failure_error):
        assert "kanban: worker expected board brd_" in error and "holds brd_" in error
    assert len(errors) == 2


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("module", ["kanban_loop_stub", "kanban_native_worker"])
def test_a_stub_and_a_foreign_lane_end_on_the_refusal(home, module):
    # The stub reads its own code from HEAD; here it runs the tree under test.
    code = ("import sys; from hermes_cli import pinned_imports, kanban_loop_stub, " + module + " as worker; "
            "pinned_imports.pin_imports = lambda *a: None; kanban_loop_stub.runtime_commit = lambda: 'a' * 40; "
            "sys.exit(worker.main())")
    env = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_KANBAN_TASK": "t_abc", "HERMES_KANBAN_RUN_ID": "1",
           "HERMES_KANBAN_OWNER_PID": "pending", "HERMES_KANBAN_WORKSPACE": str(home), "HERMES_PROFILE": "coder",
           "HERMES_KANBAN_DB": str(kb.kanban_db_path(board="default")), "HERMES_KANBAN_BOARD_ID": "brd_claimed",
           "HERMES_KANBAN_BOARD_SWITCH_HOME": str(home)}
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=home, capture_output=True, text=True, timeout=120)
    assert done.returncode == 1
    assert "kanban: worker expected board brd_claimed, pinned file" in (done.stdout + done.stderr)[-400:]


def test_a_stand_in_for_the_spawner_gets_the_board_name(home, monkeypatch):
    got = []
    monkeypatch.setattr(kbd, "_default_spawn", lambda task, workspace, *, board=None: got.append(board))
    with kb.connect_closing(board="default") as conn:
        kb.create_task(conn, title="x", assignee="coder")
        kbd.dispatch_once(conn, board="default", reconcile_orphans=False)
    assert got == ["default"]


@pytest.mark.parametrize("hold", ["offline", "raw_io"])
def test_the_turn_end_guard_does_not_wait_out_a_raw_copy(home, monkeypatch, hold):
    from agent.kanban_stop import _worker_run_ended
    from hermes_cli import sqlite_safe_read as safe

    monkeypatch.setattr(kb, "_READER_OFFLINE_WAIT_SECONDS", 0.3)
    path = kb.kanban_db_path()
    holding, release = threading.Event(), threading.Event()

    def copy():
        with safe.database_offline(path) if hold == "offline" else safe.offline_file_access(home / "state.db"):
            holding.set()
            release.wait(30)

    thread = threading.Thread(target=copy, daemon=True)
    thread.start()
    assert holding.wait(10)
    try:
        started = time.monotonic()
        assert _worker_run_ended("t_abc", "1") is False
        assert time.monotonic() - started < 10
        assert thread.is_alive()
    finally:
        release.set()
        thread.join(10)
    kb.connect_readonly().close()       # nothing is left marked
