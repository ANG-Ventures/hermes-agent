"""The gateway's card-end pass imports an ended unit's own store before it queues the unit's result (t_42631b00)."""
from __future__ import annotations

import argparse
import contextlib
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from agent.subagents import background as ad
from hermes_cli import kanban_db as kb
from hermes_cli.sessions_cmd import cmd_sessions
from hermes_cli.subcommands.sessions import build_sessions_parser
from persistence import ProfileScope
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.errors import PersistenceError
from persistence.sqlite import _registry as holder_registry
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import holders as state_holders
from persistence.sqlite._state.errors import StateDbReplacedError
from persistence.sqlite.admin import moved_session
from persistence_assembly import open_persistence, open_profile_repair, profile_scope
from terminal_backends.process_registry import process_registry
from tests.fixtures.storage_seed import seed_messages, seed_usage
from tests.tools import test_delegation_unit_worker as worker_tests
from tests.waiting import wait_until
from tests.tools.test_delegation_unit_store import _HOLD, _query
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools import delegation_unit_store as dus
from tools.delegation_unit_store import STILL_MOVING, open_unit_store, unit_store_dir

home, unit = worker_tests.home, worker_tests.unit  # its fixtures
NEXT_BOOT = "200:2.0"
_LANDED = [("child", "parent-1", 3), ("grandchild", "child", 3)]
_KILLED = """
import os, signal, sys
from pathlib import Path
from persistence.sqlite.admin.profile_repair import SQLiteProfileRepairAdmin as Admin
from tools import async_delegation_kanban as akb
from tools import delegation_unit_store as dus
dus._holders_of = lambda path: []  # the test's process played the unit, and what has written a store keeps its file open
real = Admin.land_moved_session
Admin.land_moved_session = lambda *a, **kw: (real(*a, **kw), os.kill(os.getpid(), signal.SIGKILL))
akb.drain_profile(Path(sys.argv[1]), "100:1.0", scan=lambda task_id: [])
"""


@pytest.fixture(autouse=True)
def ended(home, unit, monkeypatch):
    """The unit wrote a child and a grandchild and handed its result to the gateway, and then its card ended."""
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    monkeypatch.setattr(dus, "_importing", {})
    monkeypatch.setattr(dus, "_steps", {})
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 60.0)  # a busy test host does not cut a step of these small stores short
    _set_mode(home, "own")
    with open_persistence(profile_scope(), eager=True) as db:
        db.sessions.create(NewSession(session_id="parent-1", source="telegram"))
    with open_unit_store(unit.attempt, "parent-1") as own:
        for sid, parent in (("child", "parent-1"), ("grandchild", "child")):
            own.sessions.create(NewSession(session_id=sid, source="subagent", parent_session_id=parent))
            own.messages.append_batch(sid, [NewMessage(role="user", content=f"{sid} {n}") for n in range(3)])
    handed = {"delegation_id": unit.did, "attempt_id": unit.attempt, "status": "completed", "result": {"summary": "answer"}}
    store.spill._keep(store.spill.spill_path(store.registry_path(home), unit.attempt), handed)
    akb._deliver_spilled(home, worker_tests.BOOT, {"queued": 0})
    assert process_registry.completion_queue.empty()  # it waits for the card to end
    ad._persist_dispatch({"delegation_id": unit.did, "dispatched_at": time.time()})  # the mirror row a boot replays
    with kb.connect_closing(board="delegations") as conn:
        kb.complete_task(conn, unit.task_id, summary="completed")


def _set_mode(home, mode):
    (home / "config.yaml").write_text(f"delegation:\n  unit_store: {mode}\n", encoding="utf-8")


def _drain(home, boot=worker_tests.BOOT, procs=()):
    akb.drain_profile(home, boot, scan=lambda task_id: list(procs))
    return [process_registry.completion_queue.get()["delegation_id"] for _ in range(process_registry.completion_queue.qsize())]


def _store(home, attempt):
    """Where the attempt's store is now, None when it is gone."""
    return dus._present(unit_store_dir(home, attempt))


def _landed(home):
    rows = _query(home / "state.db", "SELECT session_id, content FROM messages ORDER BY id")
    assert rows == [(sid, f"{sid} {n}") for sid in dict(rows) for n in range(3)], "each row once, in order"
    return _query(home / "state.db", "SELECT s.id, s.parent_session_id, COUNT(*) FROM sessions s JOIN messages m"
                                     " ON m.session_id = s.id GROUP BY s.id ORDER BY s.id")


def test_a_locked_home_store_delays_the_result_until_the_rows_are_in(home, unit, monkeypatch):
    holder = subprocess.Popen([sys.executable, "-c", _HOLD, str(home / "state.db")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "held\n"
        with monkeypatch.context() as short:
            short.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.5)
            short.setattr(StoreHolder, "_WRITE_PATIENCE_S", 3600.0)  # the pass keeps to its own limit, not the store's
            assert _drain(home) == [] == _landed(home)
    finally:
        holder.kill()
        holder.communicate()
    assert (_drain(home), _landed(home)) == ([unit.did], _LANDED)
    assert _store(home, unit.attempt) is None and _drain(home) == []


@pytest.mark.platforms("posix")
def test_the_next_start_finishes_an_import_the_gateway_died_in(home, unit):
    died = subprocess.run([sys.executable, "-c", _KILLED, str(home)], cwd=Path(akb.__file__).parents[1], timeout=120)
    assert (died.returncode, _landed(home)) == (-9, _LANDED[:1])
    assert ad.enqueue_pending_outbox(current_boot_id=NEXT_BOOT, profile_home=home) == 0
    assert ad.restore_undelivered_completions(process_registry.completion_queue) == 0, "nor from the mirror"
    assert (_drain(home, NEXT_BOOT), _landed(home)) == ([unit.did], _LANDED)


@pytest.mark.parametrize("name", ["state.db", "state.db.zeroed-1.bak"])  # the second: set aside by the storage layer
def test_an_unreadable_file_is_left_and_logged_once_and_blocks_no_other_unit(
        home, unit, tmp_path, monkeypatch, caplog, name):
    monkeypatch.delenv("HERMES_KANBAN_TASK")  # this test, not a worker, creates the second card
    bad = store.persist_dispatch(delegation_id="deleg_bad", durable_spec=worker_tests._spec(tmp_path),
                                 boot_id=worker_tests.BOOT, dispatched_at=time.time())[0]["attempt"]["attempt_id"]
    with kb.connect_closing(board="delegations") as conn:
        kb.archive_task(conn, kb.create_task(conn, title="bad", assignee="default", board="delegations",
                                             body=akb.card_body("deleg_bad", bad, home)))
    unit_store_dir(home, bad).mkdir()
    (unit_store_dir(home, bad) / name).write_bytes(b"not a database" * 500)
    assert sorted(_drain(home) + _drain(home)) == ["deleg_bad", unit.did]
    kept = _store(home, bad)
    assert (_landed(home), (kept / name).read_bytes()) == (_LANDED, b"not a database" * 500)
    assert [str(kept) in r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [True]


@pytest.mark.parametrize("at_home, kept", [
    (["other 0", "other 1", "other 2"], True), (["child 0", "child 1"], False), (["child 0", "child 1", "child 2", "newer"], False),
], ids=["other rows", "a row short", "continued at home"])
def test_a_store_goes_only_when_the_home_store_has_every_message(home, unit, at_home, kept):
    """The gateway died after the child landed, and the parent then continued it: that is the only way both stores
    hold one session. Anything else under the same id must not cost the unit its rows."""
    own = unit_store_dir(home, unit.attempt)
    payload = open_profile_repair(profile_scope(home=own), read_only=True).export_session_for_move("child")
    rows = [m for m in payload["messages"] if m["content"] in at_home]
    open_profile_repair(profile_scope(), read_only=False).import_moved_session({**payload, "messages": rows}, profile_name="default")
    with open_persistence(profile_scope(), eager=True) as db:
        db.messages.append_batch("child", [NewMessage(role="user", content=c) for c in at_home if not c.startswith("child")])
    assert _drain(home) == [unit.did]
    assert (_store(home, unit.attempt) is not None) is kept
    there = [c for c, in _query(home / "state.db", "SELECT content FROM messages WHERE session_id = 'child' ORDER BY id")]
    assert there == (at_home if at_home[2:] else ["child 0", "child 1", "child 2"]), "a half-imported session is finished"
    assert _query(home / "state.db", "SELECT COUNT(*) FROM sessions WHERE id = 'grandchild'") == [(0 if kept else 1,)], \
        "without its parent it would lose the link for good"


def test_a_pass_stops_at_its_time_limit_and_the_next_one_goes_on(home, unit, monkeypatch):
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    assert (_drain(home), _landed(home)) == ([], _LANDED[:1])
    assert (_drain(home), _landed(home)) == ([], _LANDED), "both stores are read once more before the unit's goes"
    assert _drain(home) == [unit.did]


def test_the_last_look_waits_for_the_next_pass_when_this_one_has_no_time_for_it(home, unit, monkeypatch):
    """It reads both stores whole, as the first check read the unit's: after that check took 5 of the pass's 8 seconds
    and the rows are written, another 5 would not fit."""
    late, read = [0.0], dus._read_unit

    def _slow_check(path):
        late[0] += 5.0
        return read(path)
    monkeypatch.setattr(dus, "_read_unit", _slow_check)
    monkeypatch.setattr(dus, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + late[0], time_ns=time.time_ns))
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 8.0)
    assert (_drain(home), _landed(home)) == ([], _LANDED)
    assert (_drain(home), _store(home, unit.attempt)) == ([unit.did], None)


def test_a_unit_without_a_record_does_not_bring_back_its_deleted_parent(home, unit):
    with store.locked_registry(home) as registry:
        del registry["records"][unit.did]
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("DELETE FROM sessions WHERE id = 'parent-1'")
    _drain(home)
    assert _query(home / "state.db", "SELECT id FROM sessions ORDER BY id") == [("child",), ("grandchild",)]


def test_the_rows_do_not_wait_for_an_unreadable_board(home, unit, monkeypatch):
    akb.observe_running(home, worker_tests.BOOT)
    with monkeypatch.context() as broken:
        broken.setattr(akb, "_board_state", lambda: None)
        assert (_drain(home), _landed(home)) == ([], _LANDED)
    assert _drain(home) == [unit.did]


def test_a_store_left_for_its_process_is_imported_when_that_is_gone(home, unit, monkeypatch):
    monkeypatch.setattr(akb, "INCONCLUSIVE_SCAN_LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(akb, "LEFT_UNIT_RETRY_SECONDS", 0.0)
    runner = [SimpleNamespace(cmdline=lambda: [akb.RUNNER_ARG])]
    assert (_drain(home, procs=runner), _landed(home)) == ([unit.did], [])
    assert (_drain(home, procs=runner), _landed(home)) == ([], []), "it may still write"
    assert (_drain(home), _landed(home)) == ([], _LANDED)
    assert list((home / "delegation-units").iterdir()) == []


def test_a_left_store_pages_once_and_the_operator_imports_it(home, unit, capsys):
    pager = home / "scripts" / "lib" / "episode_pager.py"
    pager.parent.mkdir(parents=True)
    pager.write_text("import sys\nopen(sys.argv[0] + '.log', 'a').write(sys.argv[1] + ' ' + sys.argv[5] + '\\n')\n")
    own = unit_store_dir(home, unit.attempt)
    set_aside = own / "state.db.zeroed-1.bak"
    set_aside.write_bytes(b"damaged")

    assert _import_unit(own.name) == 1 and "the gateway imports it" in capsys.readouterr().out
    assert _drain(home) == [unit.did] and _drain(home) == []
    assert _import_unit(own.name) == 1 and set_aside.name in capsys.readouterr().out
    (_store(home, unit.attempt) / set_aside.name).unlink()
    assert (_import_unit(own.name), _landed(home), _store(home, unit.attempt)) == (0, _LANDED, None)
    assert Path(f"{pager}.log").read_text().splitlines() == [f"page {own.name}", f"clear {own.name}"]


def _import_unit(name, *flags):
    parser = argparse.ArgumentParser()
    build_sessions_parser(parser.add_subparsers(), cmd_sessions=None)
    return cmd_sessions(parser.parse_args(["sessions", "import-unit", name, *flags]))


@contextlib.contextmanager
def _live_runner(task_id, before=""):
    run = subprocess.Popen([sys.executable, "-c", before + "print('up', flush=True); import time; time.sleep(300)", akb.RUNNER_ARG],
                           env={**os.environ, "HERMES_KANBAN_LINEAGE": f"{task_id}:1"}, stdout=subprocess.PIPE, text=True)
    try:
        assert run.stdout.readline() == "up\n"
        yield run
    finally:
        run.kill()
        run.communicate()


@pytest.mark.parametrize("known_by", ["registry", "store", "nothing"])
def test_the_verb_refuses_a_store_whose_process_is_not_proven_gone(home, unit, capsys, known_by):
    """The note is an operator's own, empty one, so it names no card."""
    own = unit_store_dir(home, unit.attempt)
    Path(f"{own}.left").touch()
    if known_by != "registry":
        with store.locked_registry(home) as registry:
            del registry["records"][unit.did]
    if known_by != "store":
        (own / "unit.json").write_text('{"parent_session_id": "parent-1", "task_id": null}')
    with _live_runner(unit.task_id):
        assert _import_unit(own.name) == 1
        said = capsys.readouterr().out
        assert "was not touched" in said and (unit.task_id in said) is (known_by != "nothing")
        assert (own.is_dir(), _landed(home)) == (True, [])
        assert _import_unit(own.name, "--force") == 0 and "refused or lost" in capsys.readouterr().out
    assert (_store(home, unit.attempt), _landed(home)) == (None, _LANDED)


@pytest.mark.platforms("linux")
def test_a_runner_whose_environment_is_hidden_is_not_gone(home, unit):
    """prctl(PR_SET_DUMPABLE, 0): /proc hides the process's environment, and with it the card's tag."""
    own = unit_store_dir(home, unit.attempt)
    with _live_runner(unit.task_id, "import ctypes; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); "):
        assert akb.lineage_processes(unit.task_id) == [] and not akb.runner_gone(unit.task_id, own)
        akb.drain_profile(home, worker_tests.BOOT)
        assert (_landed(home), own.is_dir()) == ([], True)
    assert akb.runner_gone(unit.task_id, own)


class _Process:
    """What the process table shows of a process whose environment it does not show."""

    def __init__(self, pid, uid, cmdline):
        self.pid, self._uid, self._cmdline = pid, uid, cmdline
        self.info = {"uids": self.uids()}

    def uids(self):
        return SimpleNamespace(real=self._uid, effective=self._uid)

    def cmdline(self):
        if self._cmdline is None:
            raise psutil.AccessDenied(self.pid)
        return self._cmdline

    def environ(self):
        raise psutil.AccessDenied(self.pid)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("pid, other_user, cmdline, gone", [
    (2, False, [], True), (os.getppid(), False, [], False), (os.getppid(), False, None, False),
    (os.getppid(), True, [akb.RUNNER_ARG], False), (os.getppid(), True, ["bash"], True), (os.getppid(), True, None, True),
], ids=["kernel thread", "nothing to read", "denied", "another user's runner", "another user's shell", "another user's, denied"])
def test_which_unreadable_process_may_be_the_runner(home, unit, monkeypatch, pid, other_user, cmdline, gone):
    """Kernel threads are root's, so a root gateway on the host sees thousands as its own; pid 2 is one."""
    if pid == 2 and not akb._kernel_thread(2):
        pytest.skip("a container without the host's kernel threads")
    proc = _Process(pid, os.getuid() + other_user, cmdline)
    monkeypatch.setattr(psutil, "process_iter", lambda *a: iter([proc]))
    assert akb.runner_gone(unit.task_id, unit_store_dir(home, unit.attempt)) is gone


@pytest.mark.platforms("posix")
def test_the_store_of_another_user_is_never_proven_free(home, unit, monkeypatch, capsys):
    """sudo: root does not find the unit's process under its own uid."""
    own = unit_store_dir(home, unit.attempt)
    Path(f"{own}.left").touch()
    monkeypatch.setattr(os, "geteuid", lambda: own.stat().st_uid + 1)
    assert not akb.runner_gone(unit.task_id, own)
    assert _import_unit(own.name) == 1 and "another user" in capsys.readouterr().out
    assert (_landed(home), own.is_dir()) == ([], True)


def test_an_unreadable_process_table_is_not_gone(home, unit):
    akb.drain_profile(home, worker_tests.BOOT, scan=lambda task_id: None)
    assert (process_registry.completion_queue.empty(), _landed(home)) == (True, [])


def _late_writer(home, own):
    return open_persistence(ProfileScope(profile_dir=home, name="default", store_dir=own), eager=True)


def test_a_process_that_outlives_its_card_writes_nothing_after_the_import_began(home, unit, monkeypatch):
    own = unit_store_dir(home, unit.attempt)
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    with _late_writer(home, own) as late:
        late.messages.append_batch("grandchild", [NewMessage(role="user", content="last")])
        assert _drain(home) == []
        with pytest.raises(PersistenceError):
            late.messages.append_batch("grandchild", [NewMessage(role="user", content="refused")])
        late.close()
    assert _drain(home) + _drain(home) == [unit.did]
    assert [c for c, in _query(home / "state.db", "SELECT content FROM messages WHERE session_id = 'grandchild' ORDER BY id")] == [
        "grandchild 0", "grandchild 1", "grandchild 2", "last"]
    assert not list((home / "delegation-units").rglob("state.db"))


@pytest.mark.parametrize("renamed", ["before its commit", "after its commit"])
def test_a_write_in_flight_while_the_store_is_moved_aside_is_imported_or_refused(home, unit, monkeypatch, renamed):
    """The check before BEGIN cannot see a rename that comes after it: the one at the commit does, under the file's
    write lock, which the import takes once before it reads."""
    own, stored = unit_store_dir(home, unit.attempt), dus.open_profile_repair(profile_scope(home=home), read_only=True)
    acknowledged = []
    with _late_writer(home, own) as late:
        holder = holder_registry.acquire(own / "state.db")

        def _write(conn):
            conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('child', 'user', 'child 3', 1.0)")
            if renamed == "before its commit":
                own.rename(f"{own}.closing")
        try:
            with contextlib.suppress(StateDbReplacedError):
                holder._execute_write(_write)
                acknowledged.append("child 3")
        finally:
            holder_registry.release_or_close(holder)
        late.close()
    assert _drain(home) == [unit.did]
    assert acknowledged == ([] if renamed == "before its commit" else ["child 3"])
    assert [m["content"] for m in stored.export_session_for_move("child")["messages"]][3:] == acknowledged


def test_the_import_waits_for_a_write_that_is_about_to_commit(home, unit, monkeypatch):
    """It passed its check at the commit just before the rename."""
    monkeypatch.setattr(dus, "LAST_WRITE_SECONDS", 0.1)
    with contextlib.closing(sqlite3.connect(unit_store_dir(home, unit.attempt) / "state.db", isolation_level=None)) as late:
        late.execute("BEGIN IMMEDIATE")
        late.execute("UPDATE messages SET content = 'late' WHERE content = 'child 2'")
        assert _drain(home) == [] == _landed(home)
        late.execute("COMMIT")
    assert _drain(home) == [unit.did]
    assert _query(home / "state.db", "SELECT content FROM messages WHERE session_id = 'child' ORDER BY id")[2:] == [("late",)]


def test_a_store_opened_anew_after_its_unit_was_imported_is_imported_too(home, unit, monkeypatch):
    """The process outlived the import, or its card was drained without one: no ended card leads to the store."""
    assert _drain(home) == [unit.did]
    with open_unit_store(unit.attempt, "parent-1") as own:
        own.sessions.create(NewSession(session_id="late", source="subagent", parent_session_id="parent-1"))
        own.messages.append_batch("late", [NewMessage(role="user", content=f"late {n}") for n in range(3)])
    monkeypatch.setattr(akb, "LEFT_UNIT_RETRY_SECONDS", 0.0)
    assert (_drain(home, procs=[SimpleNamespace(cmdline=lambda: [akb.RUNNER_ARG])]), _landed(home)) == ([], _LANDED)
    assert (_drain(home), _landed(home)) == ([], [*_LANDED, ("late", "parent-1", 3)])
    assert list((home / "delegation-units").iterdir()) == []
    unknown = home / "delegation-units" / "unknown"
    unknown.mkdir()
    _drain(home)
    assert dus._present(unknown) and "names its card" in Path(f"{unknown}.left").read_text()


@pytest.mark.parametrize("wrong", ["unit.json", "messages", "usage"])
def test_a_copy_the_unit_wrote_to_is_never_dropped(home, unit, wrong):
    own = unit_store_dir(home, unit.attempt)
    if wrong == "unit.json":
        (own / wrong).write_text('{"parent_session_id": "grandchild"}')
    else:
        with open_persistence(ProfileScope(profile_dir=home, name="default", store_dir=own), eager=True) as db:
            seed_messages(db, "parent-1", {"role": "user", "content": "x"}) if wrong == "messages" else seed_usage(
                db, "parent-1", model="m", input_tokens=7)
    assert _drain(home) == [unit.did]
    assert (_store(home, unit.attempt) is not None, _landed(home)) == (True, []) and "unit wrote to it" in Path(f"{own}.left").read_text()


@pytest.mark.parametrize("beside, kept", [("state.db.init.lock", True), ("cache", True), (None, False)])
def test_a_directory_without_its_store_goes_only_when_no_store_was_opened(home, unit, beside, kept):
    own = unit_store_dir(home, unit.attempt)
    shutil.rmtree(own)
    own.mkdir()
    (own / "unit.json").write_text('{"parent_session_id": "parent-1"}')
    if beside:
        (own / beside).touch()
    assert _drain(home) == [unit.did]
    assert (_store(home, unit.attempt) is not None, Path(f"{own}.left").exists()) == (kept, kept)


def test_a_session_that_vanished_from_home_between_two_passes_is_imported_again(home, unit, monkeypatch):
    with monkeypatch.context() as short:
        short.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
        assert (_drain(home), _landed(home)) == ([], _LANDED[:1])
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("DELETE FROM messages")
        conn.execute("DELETE FROM sessions WHERE id = 'child'")
    assert (_drain(home), _landed(home), _store(home, unit.attempt)) == ([unit.did], _LANDED, None)


def test_a_session_deleted_at_home_during_the_last_look_is_imported_again(home, unit, monkeypatch):
    """The comparison read a snapshot of the home store; a writer there then took a landed session away, before the
    unit's store was marked for deletion (Prism 1cf0281ba64d)."""
    real, deleted = moved_session._snapshot, []

    @contextlib.contextmanager
    def _then_deleted(admin):
        with real(admin) as conn:
            yield conn
        if not deleted and admin.db_path == home / "state.db" and _query(
                home / "state.db", "SELECT COUNT(*) FROM messages WHERE session_id = 'grandchild'") == [(3,)]:
            with sqlite3.connect(home / "state.db") as conn:
                conn.execute("DELETE FROM messages WHERE session_id = 'grandchild'")
                deleted.append(conn.execute("DELETE FROM sessions WHERE id = 'grandchild'").rowcount)
    monkeypatch.setattr(moved_session, "_snapshot", _then_deleted)
    assert (_drain(home), deleted, _store(home, unit.attempt).suffix) == ([], [1], ".closing")
    assert (_drain(home), _landed(home), _store(home, unit.attempt)) == ([unit.did], _LANDED, None)


def test_a_store_opened_again_for_the_attempt_is_not_deleted_for_the_one_that_was_compared(home, unit, monkeypatch, tmp_path):
    """While this importer waited for the home store's write lock, another finished the store it had compared and moved
    a store the unit opened since to the same name (Prism 8ffe98762ab4)."""
    own, land, later = unit_store_dir(home, unit.attempt), dus._land, tmp_path / "later"

    def _overtaken(scope, path, deadline, done):
        monkeypatch.setattr(dus, "_land", land)
        with open_unit_store(unit.attempt, "parent-1") as again:
            again.sessions.create(NewSession(session_id="late", source="subagent", parent_session_id="parent-1"))
            again.messages.append_batch("late", [NewMessage(role="user", content=f"late {n}") for n in range(3)])
        own.rename(later)  # out of the way of the pass, which finds a store by its name
        return land(scope, path, deadline, lambda: (path.rename(f"{own}.1.done"), later.rename(path), done()))
    monkeypatch.setattr(dus, "_land", _overtaken)
    assert (_drain(home), _landed(home)) == ([unit.did], [*_LANDED, ("late", "parent-1", 3)])
    assert list(own.parent.iterdir()) == []


def test_a_home_store_that_keeps_changing_during_the_last_look_keeps_the_units_store(home, unit, monkeypatch):
    """No look that a writer overtook lets the store go; the next pass looks again."""
    real, turns = moved_session._snapshot, []

    @contextlib.contextmanager
    def _then_written(admin):
        with real(admin) as conn:
            yield conn
        if turns is not None and admin.db_path == home / "state.db" and _query(
                home / "state.db", "SELECT COUNT(*) FROM messages WHERE session_id = 'grandchild'") >= [(3,)]:
            with open_persistence(profile_scope(), eager=True) as db:
                db.messages.append_batch("grandchild", [NewMessage(role="user", content="a turn here")])
            turns.append(1)
    monkeypatch.setattr(moved_session, "_snapshot", _then_written)
    assert _drain(home) == [] and len(turns) == 1
    assert _store(home, unit.attempt).suffix == ".closing" and not dus.left_note(unit_store_dir(home, unit.attempt)).exists()
    turns = None
    assert (_drain(home), _store(home, unit.attempt)) == ([unit.did], None)
    assert len(_query(home / "state.db", "SELECT 1 FROM messages WHERE session_id = 'grandchild'")) == 4


def test_the_record_of_long_lock_holds_beside_a_store_does_not_keep_it(home, unit):
    """A starved unit writes one (``_state/lockowners.py``)."""
    record = unit_store_dir(home, unit.attempt) / "state.db.lockholders"
    record.mkdir(exist_ok=True)
    (record / "history.jsonl").write_text("{}\n")
    assert (_drain(home), _landed(home), _store(home, unit.attempt)) == ([unit.did], _LANDED, None)


def test_a_delete_that_was_cut_short_is_finished_by_the_verb_or_the_next_pass(home, unit, monkeypatch):
    own = unit_store_dir(home, unit.attempt)
    with monkeypatch.context() as cut:
        cut.setattr(dus.shutil, "rmtree", lambda *a, **kw: None)
        assert (_drain(home), _landed(home)) == ([unit.did], _LANDED), "the result does not wait for the delete"
    done, = own.parent.iterdir()
    assert not (done / "state.db").exists(), "it goes first: nothing is left that would have to be compared"
    assert _import_unit(own.name) == 0 and list(own.parent.iterdir()) == []
    done.mkdir()
    monkeypatch.setattr(akb, "LEFT_UNIT_RETRY_SECONDS", 0.0)
    _drain(home)
    assert list(own.parent.iterdir()) == []


@pytest.mark.parametrize("winner", ["finished", "at the last rename"])
def test_the_loser_of_two_importers_writes_no_note(home, unit, monkeypatch, winner):
    own, land = unit_store_dir(home, unit.attempt), dus._land

    def _land(scope, path, deadline, done):
        monkeypatch.setattr(dus, "_land", land)
        if winner == "finished":
            assert dus._import_now(home, own)  # another process: it has its own steps
            return land(scope, path, deadline, done)
        return land(scope, path, deadline, lambda: (path.rename(f"{own}.1.done"), done()))
    monkeypatch.setattr(dus, "_land", _land)
    noted = []
    monkeypatch.setattr(dus, "leave_unit_store", lambda *a: noted.append(a))
    assert (_drain(home), _landed(home), noted) == ([unit.did], _LANDED, [])
    assert list(own.parent.iterdir()) == []


def test_an_unreadable_registry_does_not_stop_the_pass(home, unit, monkeypatch):
    def _unreadable(profile_home):
        raise ValueError("registry")
    with monkeypatch.context() as broken:
        broken.setattr(akb, "_records_of", _unreadable)
        assert _drain(home) == []
    assert (_drain(home), _landed(home)) == ([unit.did], _LANDED)


def _hold(home, session_id="child"):
    return dus.transcript_hold(home, "", session_id)


def test_the_list_says_when_nothing_will_import_an_ended_units_store(home, unit, capsys):
    """Under ``home`` no gateway pass comes, so "its import has not begun" promised one."""
    assert _import_unit("--list") == 0 and "its import has not begun" in capsys.readouterr().out
    _set_mode(home, "home")
    assert _import_unit("--list") == 0
    said = capsys.readouterr().out
    assert "has not begun" not in said and "nothing imports it" in said and "import-unit <name>" in said


def test_a_child_is_not_continued_from_a_part_of_its_transcript(home, unit, monkeypatch):
    assert "Retry in a minute" in _hold(home) and STILL_MOVING in _hold(home) and not _hold(home, "parent-1")
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(dus, "WRITE_HOLD_SECONDS", 0.0)
    for _ in range(3):  # a row a pass
        assert _hold(home) and _drain(home) == []
    assert not _hold(home) and _hold(home, "grandchild"), "the child is whole, though its unit is not finished"
    while _drain(home) != [unit.did]:
        assert _hold(home, "grandchild") or len(_landed(home)) == 2
    assert not _hold(home, "grandchild")


def test_a_clash_holds_only_its_own_session_and_can_be_given_up(home, unit, capsys):
    with open_persistence(profile_scope(), eager=True) as db:
        db.sessions.create(NewSession(session_id="grandchild", source="subagent"))
        db.messages.append_batch("grandchild", [NewMessage(role="user", content="other")])
    assert _drain(home) == [unit.did]
    name, hold = unit_store_dir(home, unit.attempt).name, _hold(home, "grandchild")
    assert not _hold(home, "child"), "its sibling landed whole"
    assert name in hold and "another session of this id" in hold and f"import-unit {name}" in hold and STILL_MOVING in hold
    assert _import_unit(name) == 1 and "another session of this id" in capsys.readouterr().out
    assert _import_unit("--list") == 0 and f"{name}  left: grandchild" in capsys.readouterr().out
    assert _import_unit(name, "--set-aside", "--yes") == 0 and not _hold(home, "grandchild")
    kept, = (home / "delegation-units").iterdir()
    assert (kept / "state.db").is_file() and _drain(home) == []
    assert _import_unit("--list") == 0 and f"{kept.name}  set aside" in capsys.readouterr().out


@pytest.mark.parametrize("damaged, held", [(["state.db"], True), (["unit.json"], True), (["state.db", "unit.json"], True), (None, False)])
def test_a_store_damaged_after_a_part_was_imported_still_holds_its_sessions(home, unit, monkeypatch, caplog, damaged, held):
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(dus, "WRITE_HOLD_SECONDS", 0.0)
    if damaged is None:  # damaged before any of it was imported: the home store has no part of it
        (unit_store_dir(home, unit.attempt) / "state.db").write_bytes(b"not a database" * 500)
    assert _drain(home) == ([] if damaged else [unit.did])
    for name in damaged or ():
        (_store(home, unit.attempt) / name).write_bytes(b"not a database" * 500)
    caplog.clear()
    assert bool(dus.transcript_hold(home, "", "child", [unit.did])) is held
    assert "WARNING" in [r.levelname for r in caplog.records]


def test_a_store_with_neither_file_readable_holds_only_the_children_of_its_unit(home, unit):
    """Nothing in it says whose it is; the child's own record names the unit it ran in, and the directory an attempt
    of that unit (reader fault 7: it held every child of the profile, also with ``home``)."""
    own = unit_store_dir(home, unit.attempt)
    for name in ("state.db", "unit.json"):
        (own / name).write_bytes(b"not a database" * 500)
    for mode in ("own", "home"):
        _set_mode(home, mode)
        assert STILL_MOVING in dus.transcript_hold(home, "", "child", [None, unit.did])
        assert not dus.transcript_hold(home, "", "elsewhere", ["deleg_other", None]), "a child of another unit"
        assert not dus.transcript_hold(home, "", "elsewhere", [None, None]), "a child that ran in no unit"
        assert dus.transcript_hold(home, "", "elsewhere", None), "a child whose record does not say where it wrote"
        assert not dus.transcript_hold(home, "", "elsewhere", [unit.did[:-1]]), "not by the beginning of a name"


def _within(seconds, fn, unblock=lambda: None):
    """Whether *fn* returned in *seconds*, and what; *unblock* lets a call that did not return end."""
    out = []
    call = threading.Thread(target=lambda: out.append(fn()), daemon=True)  # health: allow HX012 -- a test's own call
    call.start()
    call.join(seconds)
    returned = not call.is_alive()
    if not returned:
        unblock()
        call.join(120)
    return returned, out[0] if out else None


def _steps_ended():
    wait_until(lambda: all(step.done() for step in dus._steps.values()), timeout=60)


@pytest.mark.parametrize("held", ["open", "locked by a process that is not seen"])
def test_force_refuses_a_store_that_a_process_holds_and_says_who(home, unit, capsys, held):
    """Such a process may not know yet which file it opened, and goes on acknowledging writes into the deleted one
    (reader fault 1: 1,268 acknowledged rows lost)."""
    own = unit_store_dir(home, unit.attempt)
    Path(f"{own}.left").touch()
    opens = f"import sqlite3; c = sqlite3.connect({str(own / 'state.db')!r}); c.execute('SELECT 1 FROM sessions').fetchall(); "
    with _live_runner(unit.task_id, opens if held == "open" else "") as runner, contextlib.closing(
            sqlite3.connect(own / "state.db", isolation_level=None)) as other:
        if held != "open":
            other.execute("BEGIN IMMEDIATE")
        assert _import_unit(own.name, "--force") == 1
        said = capsys.readouterr().out
        assert "was not touched" in said and "--even-if-held" in said
        assert (f"process {runner.pid} " in said and "has state.db" in said) if held == "open" else "holds its write lock" in said
        assert (own.is_dir(), _landed(home), Path(f"{own}.left").exists()) == (True, [], True)
        assert _import_unit(own.name, "--even-if-held") == 1 and "was not touched" in capsys.readouterr().out, "not without --force"
        other.close()
        if held == "open":
            assert _import_unit(own.name, "--force", "--even-if-held") == 0 and f"process {runner.pid} " in capsys.readouterr().out
        else:
            assert _import_unit(own.name, "--force") == 0, "nobody holds it any more"
    assert (_store(home, unit.attempt), _landed(home)) == (None, _LANDED)


@pytest.mark.parametrize("flags", [(), ("--force",), ("--set-aside", "--yes")])
@pytest.mark.parametrize("finished", [False, True], ids=["store", "leftover of a finished import"])
def test_the_verb_asks_who_holds_a_store_whose_unit_has_ended(home, unit, capsys, finished, flags):
    """The unit's process is gone, so nothing asked for another one that has the store open (Prism 195d8337e54f)."""
    if finished and "--set-aside" in flags:
        pytest.skip("nothing to set aside")
    own = unit_store_dir(home, unit.attempt)
    Path(f"{own}.left").touch()
    if finished:
        assert dus._import_now(home, own)
        shutil.copytree(home, own.parent / f"{own.name}.1.done", ignore=lambda d, names: {n for n in names if n != "state.db"})
    before, path = _landed(home), own.parent / f"{own.name}.1.done" if finished else own
    held = f"import sqlite3; c = sqlite3.connect({str(path / 'state.db')!r}); c.execute('SELECT 1 FROM sessions').fetchall(); "
    with _live_runner("another-card", held) as other:
        assert akb.runner_gone(unit.task_id, own)
        assert _import_unit(own.name, *flags) == 1
        said = capsys.readouterr().out
        assert f"process {other.pid} " in said and "was not touched" in said and "--even-if-held" in said
        assert (path.is_dir(), _landed(home)) == (True, before)
        assert _import_unit(own.name, *flags, "--even-if-held") == 0 and f"process {other.pid} " in capsys.readouterr().out
        assert not path.exists()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("free, lasts", [(0, False), (1, False), (2, False), (1, True)])
def test_a_shortage_of_file_handles_does_not_give_up_on_a_healthy_store(home, unit, monkeypatch, free, lasts):
    """Reader fault 2: the store got a note that no pass looks at again. A home store that cannot be opened either is
    waited for as it always was."""
    import resource

    own = unit_store_dir(home, unit.attempt)
    if lasts:
        monkeypatch.setattr(dus, "LOCKED_STORE_SECONDS", -1.0)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    with open_persistence(profile_scope(), eager=True):  # as in a gateway, which has its own store open
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(map(int, os.listdir("/dev/fd"))) + 1 + free, hard))
        taken = []
        try:
            with contextlib.suppress(OSError):
                while True:
                    taken.append(os.open(os.devnull, os.O_RDONLY))
            for fd in [taken.pop() for _ in range(free)]:
                os.close(fd)
            done = dus.import_unit_store(home, own, deadline=time.monotonic() + 5.0)
        except (*dus.HOME_STORE_FAILURES, OSError):  # both callers go on after either; OSError: no handle for the note
            done = None
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
            for fd in taken:
                os.close(fd)
    if lasts:
        assert done is None or (done, dus.left_note(own).exists()) == (True, True)
        return
    assert (bool(done), dus.left_note(own).exists(), _landed(home)) == (False, False, [])
    assert (_drain(home), _landed(home), _store(home, unit.attempt)) == ([unit.did], _LANDED, None)


@pytest.mark.platforms("posix")
def test_the_wait_for_the_lock_on_renames_ends_with_the_pass(home, unit, monkeypatch):
    """Reader fault 4: another importer stopped inside its rename, and this one waited for it for as long as that took,
    with the home store's write lock held."""
    import fcntl

    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    assert (_drain(home), _drain(home), _landed(home)) == ([], [], _LANDED)  # the last look is what is left
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 0.2)
    with open(home / "delegation-units.lock", "a+b") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        returned, queued = _within(20.0, lambda: _drain(home), other.close)
        assert (returned, queued) == (True, [])
        _steps_ended()
        with open_persistence(profile_scope(), eager=True) as db:
            db.messages.append_batch("parent-1", [NewMessage(role="user", content="the home store is free")])
        own = unit_store_dir(home, unit.attempt)
        assert _store(home, unit.attempt).suffix == ".closing" and not dus.left_note(own).exists()
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 60.0)
    assert (_drain(home), _store(home, unit.attempt)) == ([unit.did], None)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("stopped_in", ["the first rename", "the last rename"])
def test_a_lock_on_renames_that_stays_held_does_not_hold_the_result_for_ever(home, unit, monkeypatch, stopped_in):
    """An importer stopped inside its rename (Prism f631f5083a28). Before the last rename each pass reads the store with
    success, which must not start the 10 minutes anew."""
    import fcntl

    monkeypatch.setattr(dus, "_locked_since", {})
    own, clock = unit_store_dir(home, unit.attempt), [0.0]
    if stopped_in == "the last rename":
        monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
        assert (_drain(home), _drain(home), _landed(home)) == ([], [], _LANDED)
        monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 10.0)
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 0.2)
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.2)
    real = time.monotonic
    monkeypatch.setattr(dus, "time", SimpleNamespace(monotonic=lambda: real() + clock[0], time_ns=time.time_ns))
    monkeypatch.setattr(akb, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: real() + clock[0]}))
    with open(home / "delegation-units.lock", "a+b") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        for _ in range(3):
            assert _drain(home) == [] and not dus.left_note(own).exists()
            _steps_ended()
        clock[0] = dus.LOCKED_STORE_SECONDS + 1.0
        queued = []
        for _ in range(3):
            queued += _drain(home)
            _steps_ended()
        assert queued == [unit.did] and "lock on renames" in dus.why_left(own)
        assert _store(home, unit.attempt) is not None
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 60.0)
    dus._steps.clear()  # the verb is a process of its own: it does not get the answer of the gateway's last step
    assert _import_unit(own.name) == 0 and (_landed(home), _store(home, unit.attempt)) == (_LANDED, None)


@pytest.mark.platforms("posix")
def test_two_short_holds_of_the_lock_on_renames_are_not_one_long_one(home, unit, monkeypatch):
    """Between them the home store was busy, so no pass came to a rename that could show the lock free."""
    import fcntl

    monkeypatch.setattr(dus, "_locked_since", {})
    own, clock, real = unit_store_dir(home, unit.attempt), [0.0], time.monotonic
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    assert (_drain(home), _drain(home), _landed(home)) == ([], [], _LANDED)  # the last look is what is left
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 0.2)
    monkeypatch.setattr(dus, "time", SimpleNamespace(monotonic=lambda: real() + clock[0], time_ns=time.time_ns))

    def _held_for_one_try():
        with open(home / "delegation-units.lock", "a+b") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            assert dus._import_now(home, own, dus.time.monotonic() + 5.0) is False
    _held_for_one_try()
    with contextlib.closing(sqlite3.connect(home / "state.db", isolation_level=None)) as busy:
        busy.execute("BEGIN IMMEDIATE")
        with pytest.raises(dus.HOME_STORE_FAILURES):
            dus._import_now(home, own, dus.time.monotonic() + 0.2)
    clock[0] = dus.LOCKED_STORE_SECONDS + 1.0
    _held_for_one_try()
    assert not dus.left_note(own).exists()
    assert dus._import_now(home, own) and (_landed(home), _store(home, unit.attempt)) == (_LANDED, None)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("flags", [(), ("--set-aside", "--yes")])
def test_the_verb_does_not_wait_for_ever_for_the_lock_on_renames_and_names_it(home, unit, monkeypatch, capsys, flags):
    import fcntl

    own = unit_store_dir(home, unit.attempt)
    Path(f"{own}.left").touch()
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 0.2)
    with open(home / "delegation-units.lock", "a+b") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        returned, code = _within(60.0, lambda: _import_unit(own.name, *flags), other.close)
    said = capsys.readouterr().out
    assert (returned, code, own.is_dir(), _landed(home)) == (True, 1, True, []), said
    assert "lock on renames" in said and "delegation-units.lock" in said and "write lock" not in said
    assert "--set-aside" not in said, "it needs the same lock"
    assert _import_unit(own.name, *flags) == 0


@pytest.mark.parametrize("lets_go", [True, False])
def test_the_gateway_asks_who_holds_a_store_whose_unit_has_ended(home, unit, monkeypatch, lets_go):
    """Another process has it open with SQLite alone, where no storage layer refuses its writes: the gateway imported the
    store and deleted it, and every later row it was told is saved was lost."""
    monkeypatch.setattr(dus, "_locked_since", {})
    own = unit_store_dir(home, unit.attempt)
    held = f"import sqlite3; c = sqlite3.connect({str(own / 'state.db')!r}); c.execute('SELECT 1 FROM sessions').fetchall(); "
    with _live_runner("another-card", held) as other:
        assert (_drain(home), own.is_dir(), _landed(home), dus.left_note(own).exists()) == ([], True, [], False)
        if not lets_go:
            monkeypatch.setattr(dus, "LOCKED_STORE_SECONDS", 0.0)
            assert _drain(home) == [unit.did] and f"process {other.pid} " in dus.why_left(own), "the result does not wait for ever"
            assert (own.is_dir(), _landed(home)) == (True, [])
    assert _drain(home) == [unit.did] if lets_go else _import_unit(own.name) == 0
    assert (_landed(home), _store(home, unit.attempt)) == (_LANDED, None)


_WRITES = """
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("SELECT 1 FROM sessions").fetchall()
print("open", flush=True)
for line in sys.stdin:
    c.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('grandchild', 'user', ?, 1.0)", (line.strip(),))
    print("committed", flush=True)
"""


@contextlib.contextmanager
def _writer(file):
    """Another process with *file* open and idle, with SQLite alone; call it to have it commit a row."""
    run = subprocess.Popen([sys.executable, "-c", _WRITES, str(file)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def _commit(content):
        run.stdin.write(f"{content}\n")
        run.stdin.flush()
        assert run.stdout.readline() == "committed\n"
    try:
        assert run.stdout.readline() == "open\n"
        yield _commit
    finally:
        run.kill()
        run.communicate()


def _cut_short(home, unit, monkeypatch):
    """The gateway died between the last rename and the delete: where the finished store is."""
    with monkeypatch.context() as cut:
        for module in (dus, akb):
            cut.setattr(module, "delete_imported", lambda *a, **kw: "", raising=False)
        assert (_drain(home), _landed(home)) == ([unit.did], _LANDED)
    monkeypatch.setattr(dus, "_compared", {}, raising=False)
    monkeypatch.setattr(akb, "LEFT_UNIT_RETRY_SECONDS", 0.0)
    done, = unit_store_dir(home, unit.attempt).parent.iterdir()
    assert done.suffix == ".done" and (done / "state.db").is_file()
    return done


def _late_rows(home):
    return [c for c, in _query(home / "state.db", "SELECT content FROM messages WHERE session_id = 'grandchild' ORDER BY id")][3:]


def test_a_leftover_goes_when_nobody_holds_it_and_the_home_store_has_all_of_it(home, unit, monkeypatch, caplog):
    done = _cut_short(home, unit, monkeypatch)
    with _writer(done / "state.db"):
        assert _drain(home) == _drain(home) == [] and (done / "state.db").is_file()
    said = [r.getMessage() for r in caplog.records if "leftover_kept" in r.getMessage()]
    assert len(said) == 1 and str(done) in said[0], "one line, not one a pass"
    assert _drain(home) == [] and not done.exists()


@pytest.mark.parametrize("flags", [(), ("--set-aside", "--yes")])
def test_a_row_written_to_a_leftover_is_not_deleted_when_its_writer_closes(home, unit, monkeypatch, caplog, capsys, flags):
    """Prism 4d3a6fe08795: the gateway asked only who holds it, and deleted the only copy once nobody did."""
    done = _cut_short(home, unit, monkeypatch)
    with _writer(done / "state.db") as commit:
        commit("late")
        assert _drain(home) == [] and done.is_dir()
    caplog.clear()
    assert _drain(home) == _drain(home) == []
    said = [r.getMessage() for r in caplog.records if "leftover_kept" in r.getMessage()]
    assert (len(said), _query(done / "state.db", "SELECT COUNT(*) FROM messages WHERE content = 'late'")) == (1, [(1,)])
    assert str(done) in said[0] and "grandchild: its message 4 is not in the session store" in said[0]
    name = unit_store_dir(home, unit.attempt).name
    assert _import_unit("--list") == 0 and f"{name}  imported, but its files" in capsys.readouterr().out
    assert _import_unit(name, *flags) == 0 and "written afterwards" in capsys.readouterr().out
    kept = [p.suffix for p in done.parent.iterdir()]
    assert (_late_rows(home), kept) == (([], [dus.SET_ASIDE]) if flags else (["late"], []))


@pytest.mark.parametrize("answer", ["n", KeyboardInterrupt, EOFError, None], ids=["n", "ctrl-c", "closed stdin", "refused"])
def test_a_leftover_the_verb_did_not_take_stays_one_the_gateway_does_not_import(home, unit, monkeypatch, capsys, answer):
    """Prism c18bb3c13ac7: the verb renamed it to a store to be imported before it asked."""
    done, name = _cut_short(home, unit, monkeypatch), unit_store_dir(home, unit.attempt).name
    with _writer(done / "state.db") as commit:
        commit("late")
    before = os.listdir(done.parent)
    if answer is None:
        with _live_runner(unit.task_id):
            assert _import_unit(name) == 1 and f"card {unit.task_id} may still write it" in capsys.readouterr().out
    else:
        def _asked(prompt):
            assert os.listdir(done.parent) == before and _drain(home) == [] == _late_rows(home), "nor while it asks"
            if answer != "n":
                raise answer
            return answer
        monkeypatch.setattr("builtins.input", _asked)
        with contextlib.suppress(KeyboardInterrupt, EOFError):
            _import_unit(name, "--set-aside")
        assert "Stays out: its message 4" in capsys.readouterr().out
    assert os.listdir(done.parent) == before
    assert _drain(home) == [] == _late_rows(home) and done.is_dir()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("flags", [None, (), ("--set-aside", "--yes"), ("--even-if-held", "--force")],
                         ids=["gateway", "verb", "set aside", "forced"])
def test_a_link_named_like_a_leftover_is_neither_read_nor_deleted_through(home, unit, monkeypatch, capsys, flags):
    """Prism 35d76ad5e5b7: compared with itself the home store lacks nothing, and its file was unlinked."""
    done, own = _cut_short(home, unit, monkeypatch), unit_store_dir(home, unit.attempt)
    shutil.rmtree(done)
    done.symlink_to(home, target_is_directory=True)
    read = []
    for reader in ("_holders_of", "_against_home"):
        monkeypatch.setattr(dus, reader, lambda *a, _was=getattr(dus, reader): (read.append(a), _was(*a))[1])
    answer = _drain(home) if flags is None else _import_unit(own.name, *flags)
    assert (home / "state.db").is_file() and _landed(home) == _LANDED
    assert (answer, read, done.is_symlink()) == ([] if flags is None else 1, [], True)
    assert f"{done} is a link" in (dus.why_kept(own) if flags is None else capsys.readouterr().out)


def test_a_note_does_not_lead_the_gateway_past_the_leftovers_holder(home, unit, monkeypatch):
    """Prism b463295c6a1d: the note of a store left for its runner outlived the import, and following it deleted what
    the sweep keeps."""
    done, own = _cut_short(home, unit, monkeypatch), unit_store_dir(home, unit.attempt)

    def _note():
        dus.left_note(own).write_text(f'{{"why": "its process was not confirmed gone", "task_id": "{unit.task_id}"}}')
    with _writer(done / "state.db") as commit:
        commit("late")
        _note()
        assert _drain(home) == [] and done.is_dir()
    _note()
    assert _drain(home) == [] and _query(done / "state.db", "SELECT COUNT(*) FROM messages WHERE content = 'late'") == [(1,)]


@pytest.mark.parametrize("lasts", [False, True])
def test_an_import_that_has_begun_asks_who_holds_the_store_too(home, unit, monkeypatch, lasts):
    """Prism c4f93197b482: an idle connection from before the retry wrote after the last look."""
    monkeypatch.setattr(dus, "_locked_since", {})
    own = unit_store_dir(home, unit.attempt)
    with monkeypatch.context() as short:
        short.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
        assert (_drain(home), _landed(home)) == ([], _LANDED[:1])
    assert dus.import_begun(own)
    with _writer(_store(home, unit.attempt) / "state.db") as commit:
        assert _drain(home) == [] and _store(home, unit.attempt).suffix == ".closing"
        commit("late")
        if lasts:
            monkeypatch.setattr(dus, "LOCKED_STORE_SECONDS", 0.0)
            assert _drain(home) == [unit.did] and "has state.db" in dus.why_left(own)
            assert _store(home, unit.attempt) is not None
    assert _import_unit(own.name) == 0 if lasts else _drain(home) == [unit.did]
    assert (_late_rows(home), _store(home, unit.attempt)) == (["late"], None)


def test_a_row_written_between_the_last_look_and_the_delete_is_kept(home, unit, monkeypatch):
    """Its writer opened the store after the holders were asked and has closed it again before the delete."""
    own, rename = unit_store_dir(home, unit.attempt), dus._Rename.to

    def _written_first(moved, name, deadline=None):
        if name.endswith(".done"):
            with contextlib.closing(sqlite3.connect(moved.path / "state.db", isolation_level=None)) as late:
                late.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('grandchild', 'user', 'late', 1.0)")
        rename(moved, name, deadline)
    monkeypatch.setattr(dus._Rename, "to", _written_first)
    assert (_drain(home), _landed(home)) == ([unit.did], _LANDED), "the result does not wait for it"
    done, = own.parent.iterdir()
    assert done.suffix == ".done" and "message 4" in dus.why_kept(own)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("argv", [["python", "-m", "hermes_cli.main", "gateway", "run"], ["{home}/venv/bin/hermes", "gateway", "run"]],
                         ids=["a CI runner's", "one that names this home"])
def test_a_hermes_process_of_another_user_does_not_hold_every_store(home, unit, monkeypatch, argv):
    """Prism f476196734a1: the worker's user cannot list the files of the CI runners beside it. Pid 1 is such a process."""
    if not Path("/proc/1").is_dir() or os.access("/proc/1/fd", os.R_OK):
        pytest.skip("pid 1 is hidden from this user (hidepid), or its files are not")
    named = [arg.format(home=home) for arg in argv]
    monkeypatch.setattr(state_holders, "_read_proc_argv", lambda pid: named if pid == 1 else None)
    own = unit_store_dir(home, unit.attempt)
    assert [pid for pid, _ in state_holders.foreign_state_db_holders(own / "state.db")] == [1], "the scan does suspect it"
    with contextlib.closing(sqlite3.connect(own / "state.db", isolation_level=None)) as writing:
        writing.execute("BEGIN IMMEDIATE")
        assert "write lock" in dus.store_holders(own)[0], "but one that writes shows"
    assert (_drain(home), _landed(home), _store(home, unit.attempt)) == ([unit.did], _LANDED, None)


@pytest.mark.platforms("linux")
def test_a_hermes_process_of_this_user_that_hides_its_files_may_hold_the_store(home, unit, monkeypatch):
    own = unit_store_dir(home, unit.attempt)
    with _live_runner("another-card", "import ctypes; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); ") as other:
        monkeypatch.setattr(state_holders, "_read_proc_argv", lambda pid: ["hermes", "chat"] if pid == other.pid else None)
        if not Path(f"/proc/{other.pid}").is_dir():
            pytest.skip("such a process is hidden altogether (hidepid)")
        said, = dus.store_holders(own)
        assert f"process {other.pid} " in said and "cannot be listed" in said and _drain(home) == [] == _landed(home)


def test_a_store_moved_aside_between_two_looks_is_not_taken_for_imported(home, unit, monkeypatch):
    """Reader fault 5: with the gateway and the verb on one store, one said "imported" with no row at home."""
    own, is_dir, moved = unit_store_dir(home, unit.attempt), Path.is_dir, []

    def _moved_just_before(path, **kw):
        if path == own and not moved:
            moved.append(own.rename(f"{own}.closing"))  # the other importer
        return is_dir(path, **kw)
    monkeypatch.setattr(Path, "is_dir", _moved_just_before)
    assert dus.import_unit_store(home, own) and moved
    assert (_landed(home), _store(home, unit.attempt)) == (_LANDED, None)


def test_a_pass_does_not_wait_past_its_time_for_a_reading_of_a_large_store(home, unit, monkeypatch):
    """The first check reads the unit's whole file and cannot be cut short: it goes on beside the pass, and a later
    pass takes what it found."""
    read, checked = dus._read_unit, threading.Event()
    monkeypatch.setattr(dus, "_read_unit", lambda path: (checked.wait(120), read(path))[1])
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 0.2)
    returned, queued = _within(20.0, lambda: _drain(home), checked.set)
    assert (returned, queued, _landed(home)) == (True, [], [])
    checked.set()
    _steps_ended()
    monkeypatch.setattr(dus, "OVERRUN_SECONDS", 60.0)
    passes = [_drain(home) for _ in range(4)]
    assert ([d for queued in passes for d in queued], _landed(home), _store(home, unit.attempt)) == ([unit.did], _LANDED, None)


@pytest.mark.parametrize("result", ["queued", "too old"])
def test_a_result_dropped_for_its_age_is_paged_once_and_listed(home, unit, monkeypatch, capsys, result):
    paged = []
    monkeypatch.setattr(dus, "_pager", lambda verb, directory, *args, **kw: paged.append((verb, kw)))
    if result == "too old":
        monkeypatch.setattr(store, "MAX_COMPLETION_REPLAY_AGE_SECONDS", -1.0)
    assert (_drain(home) + _drain(home), _landed(home)) == ([unit.did] if result == "queued" else [], _LANDED)
    assert paged == ([] if result == "queued" else [("page", {"producer": "delegation-unit-dropped"})])
    assert _import_unit("--list") == 0
    assert (f"{unit.did}  result dropped" in capsys.readouterr().out) is (result == "too old")


def _big_unit(home, tmp_path, monkeypatch, rows):
    """A second ended unit whose store is larger than the first one's."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    big = store.persist_dispatch(delegation_id="deleg_big", durable_spec=worker_tests._spec(tmp_path),
                                 boot_id=worker_tests.BOOT, dispatched_at=time.time() - 60)[0]["attempt"]["attempt_id"]
    with open_unit_store(big, "parent-1") as own:
        own.sessions.create(NewSession(session_id="big", source="subagent", parent_session_id="parent-1"))
        own.messages.append_batch("big", [NewMessage(role="user", content=f"big {n} " + "x" * 20000) for n in range(rows)])
    with kb.connect_closing(board="delegations") as conn:
        card = kb.create_task(conn, title="big", assignee="default", board="delegations", body=akb.card_body("deleg_big", big, home))
        (unit_store_dir(home, big) / "unit.json").write_text(f'{{"parent_session_id": "parent-1", "task_id": "{card}"}}')
        kb.archive_task(conn, card)
    return big


def test_a_large_store_is_checked_once_and_holds_back_no_other_unit(home, unit, tmp_path, monkeypatch):
    big = _big_unit(home, tmp_path, monkeypatch, 20)
    monkeypatch.setattr(dus, "WRITE_HOLD_SECONDS", 0.0)
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)  # one write a pass
    checks, read = [], dus._read_unit
    monkeypatch.setattr(dus, "_read_unit", lambda path: checks.append(path.name) or read(path))
    looks, verify = [], moved_session._verify
    monkeypatch.setattr(moved_session, "_verify", lambda *a: looks.append(a[2]["session"]["id"]) or verify(*a))
    order, passes = [], 0
    while "deleg_big" not in order:
        order += _drain(home)
        passes += 1
        assert passes < 200
    assert order == [unit.did, "deleg_big"] and passes > 2, "the small one first, though it ended later"
    assert (len(checks), looks.count("big")) == (2, 1), "one reading of each store, whatever the number of passes"
    assert _query(home / "state.db", "SELECT COUNT(*), COUNT(DISTINCT message_uid) FROM messages WHERE session_id = 'big'") == [(20, 20)]
    assert _store(home, big) is None


def test_a_live_runner_holds_the_import_and_a_lost_card_or_deleted_parent_does_not(home, unit):
    assert _drain(home, procs=[SimpleNamespace(cmdline=lambda: [akb.RUNNER_ARG])]) == [] == _landed(home)
    assert store.enqueue_record_outbox(unit.did, NEXT_BOOT, profile_home=home) == [], "whoever asks"
    with kb.connect_closing(board="delegations") as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM tasks")
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("DELETE FROM sessions WHERE id = 'parent-1'")
    akb.observe_running(home, NEXT_BOOT)  # after a restart only the record and the directory name the unit
    assert _drain(home, NEXT_BOOT) == [unit.did]
    assert _query(home / "state.db", "SELECT id, parent_session_id FROM sessions ORDER BY id") == [
        ("child", None), ("grandchild", "child")], "the parent's copy is not imported"


_KILLED_IN_REWRITE = """
import os, signal, sys
from pathlib import Path
from tools import async_delegation_kanban as akb
from tools import delegation_unit_store as dus
dus._holders_of = lambda path: []  # the test's process played the unit, and what has written a store keeps its file open
real = os.replace
os.replace = lambda a, b, **kw: os.kill(os.getpid(), signal.SIGKILL) if str(b).endswith("unit.json") else real(a, b, **kw)
akb.drain_profile(Path(sys.argv[1]), "100:1.0", scan=lambda task_id: [])
"""


@pytest.mark.platforms("posix")
def test_a_kill_while_unit_json_is_rewritten_does_not_leave_the_store(home, unit):
    died = subprocess.run([sys.executable, "-c", _KILLED_IN_REWRITE, str(home)], cwd=Path(akb.__file__).parents[1], timeout=120)
    assert (died.returncode, len(list(_store(home, unit.attempt).glob(".unit_*.tmp")))) == (-9, 1)
    assert (_drain(home, NEXT_BOOT), _landed(home)) == ([unit.did], _LANDED)
    assert list((home / "delegation-units").iterdir()) == []


@pytest.mark.parametrize("own", [False, True], ids=["home store", "unit's store"])
@pytest.mark.parametrize("put_back", [True, False], ids=["and back", "for good"])
def test_only_a_units_store_is_checked_at_the_commit(home, unit, own, put_back):
    """The file is renamed away inside a write. The home store answers as it did before there were units' stores."""
    directory = unit_store_dir(home, unit.attempt) if own else home
    file, away, outcomes = directory / "state.db", directory / "away.db", []

    def _write(content, rename=False):
        def _insert(conn):
            conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('parent-1', 'user', ?, 1.0)", (content,))
            if rename:
                file.rename(away)
        try:
            holder._execute_write(_insert)
            outcomes.append("written")
        except StateDbReplacedError:
            outcomes.append("refused")
    with open_persistence(ProfileScope(profile_dir=home, name="default", store_dir=directory if own else None), eager=True) as db:
        holder = holder_registry.acquire(file)
        try:
            _write("during", rename=True)
            if put_back:
                away.rename(file)
            _write("next")
        finally:
            holder_registry.release_or_close(holder)
            db.close()
    assert outcomes == (["refused", "refused"] if own else ["written", "written" if put_back else "refused"])


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("own", [False, True], ids=["home store", "unit's store"])
def test_a_units_store_moved_before_its_identity_was_known_takes_no_write(home, unit, monkeypatch, own):
    """Moved between the open and the first look at the file: the holder never learnt which file it has. The home store
    answers as it did."""
    directory = unit_store_dir(home, unit.attempt) if own else home
    file, record = directory / "state.db", StoreHolder._record_db_file_identity

    def _moved_first(holder):
        if holder.db_path == file and file.exists():
            file.rename(directory / "away.db")
        record(holder)
    monkeypatch.setattr(StoreHolder, "_record_db_file_identity", _moved_first)
    with open_persistence(ProfileScope(profile_dir=home, name="default", store_dir=directory if own else None), eager=True) as db:
        with pytest.raises(PersistenceError) if own else contextlib.nullcontext():
            db.messages.append_batch("parent-1", [NewMessage(role="user", content="late")])


def test_switched_off_the_gateway_leaves_every_store_alone_and_says_so_once(home, unit, monkeypatch, caplog, capsys):
    monkeypatch.setattr(akb, "_said_not_imported", set())
    monkeypatch.setattr(akb, "LEFT_UNIT_RETRY_SECONDS", 0.0)
    monkeypatch.setattr(dus, "_pager", lambda *a, **kw: pytest.fail("paged"))
    _set_mode(home, "home")
    root, own = home / "delegation-units", unit_store_dir(home, unit.attempt)
    (root / "unknown").mkdir()  # own: left and paged, for want of a card
    (root / "finished.1.done").mkdir()  # own: deleted
    before = sorted(root.rglob("*"))
    assert _drain(home) == [unit.did] and _drain(home) == [], "no result waits for an import that will not come"
    assert (sorted(root.rglob("*")), _landed(home)) == (before, [])
    said = [r.getMessage() for r in caplog.records if "not_imported" in r.getMessage()]
    assert len(said) == 1 and "count=2" in said[0] and "hermes sessions import-unit" in said[0]
    assert f"import-unit {own.name}" in _hold(home) and "Retry in a minute" not in _hold(home)
    assert _import_unit(own.name) == 0 and (_landed(home), own.exists()) == (_LANDED, False)


def _endless_process_table(monkeypatch, looked):
    proc = _Process(os.getppid(), os.getuid(), ["bash"])
    monkeypatch.setattr(proc, "environ", lambda: {}, raising=False)

    def _table(*args):
        while True:
            looked.append(1)
            yield proc
    monkeypatch.setattr(psutil, "process_iter", _table)


@pytest.mark.platforms("posix")
def test_the_scan_for_a_units_process_ends_with_the_passs_time(home, unit, monkeypatch):
    looked = []
    _endless_process_table(monkeypatch, looked)
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.05)
    akb.drain_profile(home, worker_tests.BOOT)
    assert looked and (process_registry.completion_queue.empty(), _landed(home)) == (True, []), "not proven gone"
    monkeypatch.setattr(akb, "INCONCLUSIVE_SCAN_LIMIT_SECONDS", 0.0)
    akb.drain_profile(home, worker_tests.BOOT)
    assert process_registry.completion_queue.get_nowait()["delegation_id"] == unit.did, "and that does not hold the result for ever"


def test_a_unit_the_pass_had_no_time_to_look_at_waits_for_the_next_one(home, unit, tmp_path, monkeypatch):
    _big_unit(home, tmp_path, monkeypatch, 1)
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(akb, "INCONCLUSIVE_SCAN_LIMIT_SECONDS", 0.0)
    scanned, order = [], []
    while "deleg_big" not in order:
        scanned.append(0)

        def _scan(task_id):
            scanned[-1] += 1
            return []
        akb.drain_profile(home, worker_tests.BOOT, scan=_scan)
        order += [process_registry.completion_queue.get()["delegation_id"] for _ in range(process_registry.completion_queue.qsize())]
        assert len(scanned) < 50
    assert order == [unit.did, "deleg_big"] and max(scanned) == 1
    assert list((home / "delegation-units").iterdir()) == [], "not left as if its process might still run"


@pytest.mark.parametrize("ended_by", ["the time limit", "the operator"])
def test_a_foreign_lock_on_a_units_file_does_not_hold_its_result_for_ever(home, unit, monkeypatch, ended_by):
    monkeypatch.setattr(dus, "LAST_WRITE_SECONDS", 0.1)
    monkeypatch.setattr(dus, "_locked_since", {})
    own = unit_store_dir(home, unit.attempt)
    with contextlib.closing(sqlite3.connect(own / "state.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert _drain(home) == [] and not Path(f"{own}.left").exists()
        if ended_by == "the time limit":
            monkeypatch.setattr(dus, "LOCKED_STORE_SECONDS", 0.0)
            assert _drain(home) == [unit.did] and "held the write lock" in Path(f"{own}.left").read_text()
        assert _import_unit(own.name, "--set-aside", "--yes") == 1, "it is still held"
        assert _import_unit(own.name, "--set-aside", "--yes", "--even-if-held") == 0
        if ended_by == "the operator":
            assert _drain(home) == [unit.did]
    kept, = own.parent.iterdir()
    assert kept.suffix == dus.SET_ASIDE and _query(kept / "state.db", "SELECT COUNT(*) FROM messages") == [(6,)]


@pytest.mark.parametrize("damaged", [False, True])
def test_set_aside_says_what_stays_out_before_it_asks(home, unit, monkeypatch, capsys, damaged):
    monkeypatch.setattr(akb, "UNIT_IMPORT_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(dus, "WRITE_HOLD_SECONDS", 0.0)
    assert _drain(home) == _drain(home) == []  # two of the child's three rows are home
    own, path = unit_store_dir(home, unit.attempt), _store(home, unit.attempt)
    if damaged:
        (path / "state.db").write_bytes(b"not a database" * 500)
    asked = []

    def _answer(prompt):
        asked.append(capsys.readouterr().out)
        assert path.is_dir()
        return answer
    monkeypatch.setattr("builtins.input", _answer)
    for answer in ("n", "y"):
        assert _import_unit(own.name, "--set-aside") == 0
        assert path.is_dir() is (answer == "n")
    assert asked[0] == asked[1].replace("Cancelled.\n", "") and "parent-1" not in asked[0]
    for line in (["child: 2 rows in the session store, unknown", "grandchild: 0 rows in the session store, unknown", "cannot be read"] if damaged else
                 ["child: 2 rows in the session store, 3 in the unit's. Stays out: its message 3 is not in the session store",
                  "grandchild: 0 rows in the session store, 3 in the unit's. Stays out: it is not in the session store"]):
        assert line in asked[0]


def test_set_aside_deletes_no_leftover_of_a_finished_import(home, unit, monkeypatch, capsys):
    done = home / "delegation-units" / "finished.1.done"
    done.mkdir()
    assert _import_unit("finished", "--set-aside", "--yes") == 1 and "Nothing to set aside" in capsys.readouterr().out
    assert done.is_dir() and _import_unit("finished") == 0 and not done.exists()
