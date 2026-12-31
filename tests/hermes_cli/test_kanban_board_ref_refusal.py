"""What follows a worker refused by the board pin check: the card, the respawn bound and the waits."""
import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.hermes_cli.test_kanban_loop_host import _REAL_SPAWN, _capture, _table, card, home  # noqa: F401
from hermes_cli import kanban_db as kb, kanban_db_dispatch as kbd
from hermes_cli.kanban_worker_exit import exit_file, read_exit_status

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def board_home(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("HERMES_KANBAN_", "HERMES_ONLY_MODEL")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = ("records: {board_refs: 'on'}\n"
              "model: {default: fake, provider: custom, base_url: 'http://127.0.0.1:9/v1', api_key: x}\n")
    for owner in (tmp_path, tmp_path / "profiles" / "coder"):
        owner.mkdir(parents=True, exist_ok=True)
        (owner / "config.yaml").write_text(config)
    kb.init_db(board="default")
    kb.create_board("other")
    return tmp_path


@contextlib.contextmanager
def _replaced_board(root):
    """Another board at the default board's path, as a wrong restore leaves it; the board's own file is put back after."""
    path, other = kb.kanban_db_path(board="default"), kb.kanban_db_path(board="other")
    with contextlib.closing(sqlite3.connect(other)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    files = [(Path(f"{path}{suffix}"), root / f"claimed.db{suffix}") for suffix in ("", "-wal", "-shm")]
    for here, aside in files:
        if here.exists():
            here.rename(aside)
    shutil.copy(other, path)
    yield
    for here, aside in files:
        here.unlink(missing_ok=True)
        if aside.exists():
            aside.rename(here)


@pytest.mark.slow_test(150, reason="starts the real worker twice")
@pytest.mark.platforms("posix")
def test_a_refused_worker_releases_its_card_and_the_breaker_bounds_the_respawns(board_home, monkeypatch):
    """Each tick opens and closes its own connection, as the gateway and the daemon do. While the wrong file is at the
    path a tick can neither read nor write the claimed card, so its release waits for the card's own file."""
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_worker_processes", {})
    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="x", assignee="coder")

    def tick():
        with kb.connect_closing(board="default") as conn:
            return kbd.dispatch_once(conn, board="default", failure_limit=2, reconcile_orphans=False)

    def refused_run(run_id):
        proc = list(kb._worker_processes.values())[-1]
        with _replaced_board(board_home):
            try:
                assert proc.wait(50) == 1, "the refused worker went on without a board"
                assert read_exit_status(exit_file(kb.kanban_db_path(board="default"), card, run_id)) == 1
            finally:
                proc.kill()
            away = tick()
            assert not away.spawned and not away.crashed

    assert [s[0] for s in tick().spawned] == [card]
    refused_run(1)
    second = tick()     # books the death and, the card being ready again, starts it once more
    assert second.crashed == [card] and [s[0] for s in second.spawned] == [card]
    refused_run(2)
    kb._recent_worker_exits.clear()     # a dispatcher restarted meanwhile has only the run log and the receipt
    third = tick()
    assert third.auto_blocked == [card] and not third.spawned
    assert not tick().spawned
    with kb.connect_closing(board="default") as conn:
        task = kb.get_task(conn, card)
        errors = [r["error"] for r in conn.execute("SELECT error FROM task_runs ORDER BY id")]
    assert (task.status, task.claim_lock) == ("blocked", None)
    for error in (*errors, task.last_failure_error):
        assert "kanban: worker expected board brd_" in error and "holds brd_" in error
    assert len(errors) == 2


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("module", ["kanban_loop_stub", "kanban_native_worker"])
def test_a_stub_and_a_foreign_lane_end_on_the_refusal(board_home, module):
    # The stub reads its own code from HEAD; here it runs the tree under test.
    code = ("import sys; from hermes_cli import pinned_imports, kanban_loop_stub, " + module + " as worker; "
            "pinned_imports.pin_imports = lambda *a: None; kanban_loop_stub.runtime_commit = lambda: 'a' * 40; "
            "sys.exit(worker.main())")
    env = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_KANBAN_TASK": "t_abc", "HERMES_KANBAN_RUN_ID": "1",
           "HERMES_KANBAN_OWNER_PID": "pending", "HERMES_KANBAN_WORKSPACE": str(board_home), "HERMES_PROFILE": "coder",
           "HERMES_KANBAN_DB": str(kb.kanban_db_path(board="default")), "HERMES_KANBAN_BOARD_ID": "brd_claimed",
           "HERMES_KANBAN_BOARD_SWITCH_HOME": str(board_home)}
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=board_home, capture_output=True, text=True, timeout=120)
    assert done.returncode == 1
    assert "kanban: worker expected board brd_claimed, pinned file" in (done.stdout + done.stderr)[-400:]


def test_a_stand_in_for_the_spawner_gets_the_board_name(board_home, monkeypatch):
    got = []
    monkeypatch.setattr(kbd, "_default_spawn", lambda task, workspace, *, board=None: got.append(board))
    with kb.connect_closing(board="default") as conn:
        kb.create_task(conn, title="x", assignee="coder")
        kbd.dispatch_once(conn, board="default", reconcile_orphans=False)
    assert got == ["default"]


@pytest.mark.parametrize("hold", ["offline", "raw_io", "back_to_back"])
def test_only_the_turn_end_guard_stops_waiting_for_a_raw_copy(board_home, monkeypatch, hold):
    from agent.kanban_stop import _worker_run_ended
    from hermes_cli import sqlite_safe_read as safe

    monkeypatch.setattr(safe, "TURN_END_WAIT_SECONDS", 1.5 if hold == "back_to_back" else 0.3, raising=False)
    path = kb.kanban_db_path()
    holding, release = threading.Event(), threading.Event()

    def copy():
        with safe.database_offline(path) if hold != "raw_io" else safe.offline_file_access(board_home / "state.db"):
            holding.set()
            if hold == "back_to_back" and not release.wait(0.5):
                # The guard is waiting for the board by now. A copy of another database takes the process lock.
                with safe.offline_file_access(board_home / "state.db"):
                    release.wait(30)
            release.wait(30)

    def read():
        kb.connect_readonly().close()
        read_done.set()

    thread = threading.Thread(target=copy, daemon=True)
    thread.start()
    assert holding.wait(10)
    read_done, reader = threading.Event(), threading.Thread(target=read, daemon=True)
    reader.start()                      # any other reader, a gateway wake among them
    try:
        started = time.monotonic()
        assert _worker_run_ended("t_abc", "1") is False
        assert time.monotonic() - started < 10
        assert thread.is_alive() and not read_done.wait(1)
    finally:
        release.set()
        thread.join(10)
    assert read_done.wait(10)           # it waited the copy out, and nothing is left marked


@pytest.mark.parametrize("lane", ["host_loop", "foreign_lane"])
def test_a_board_handle_starts_the_same_worker_as_the_board_name(request, monkeypatch, tmp_path, lane):
    request.getfixturevalue("card")
    from hermes_cli import kanban_native_worker
    from hermes_cli.kanban_board_ref import resolve
    _table(kb.kanban_home(), "pool-1")
    body, how = "do it\nloop: host\n", {"host_loop": True}
    if lane == "foreign_lane":
        body, how = "do it", {}
        monkeypatch.setattr(kanban_native_worker, "worker_command", lambda home: ["lane", "{task_id}"])
    got = [_capture(_REAL_SPAWN, monkeypatch, tmp_path, body, board=board, **how)
           for board in ("default", resolve("default"))]
    module = {"host_loop": "hermes_cli.kanban_loop_stub", "foreign_lane": "hermes_cli.kanban_native_worker"}[lane]
    assert module in got[0]["cmd"] and got[0]["kw"]["env"]["HERMES_KANBAN_BOARD_ID"] == resolve("default").board_id
    assert got[0] == got[1]
