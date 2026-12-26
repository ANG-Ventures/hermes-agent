"""The planned move of the kanban board to another computer (``hermes_cli.kanban_coordinator``, t_5eb5b001).

Two kanban homes stand in for two computers. ``ssh`` on PATH is a script that runs the far command locally under the
other home, so the move's own ssh calls, rsync transfers and forwarded ``hermes kanban`` calls are the real ones.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

pytestmark = pytest.mark.platforms("posix")      # ssh, rsync and a /bin/sh stand-in for ssh

REPO = Path(__file__).resolve().parents[2]
REMOTE_CMD = f"{sys.executable} -m hermes_cli.main"
FAKE_SSH = """#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in -o) shift 2;; -*) shift;; *) break;; esac; done
home=$(cat "$FAKE_SSH_HOSTS/$1"); shift
HERMES_HOME="$home" HERMES_KANBAN_HOME="$home" exec /bin/sh -c "$*"
"""


@pytest.fixture
def hosts(tmp_path, monkeypatch):
    """``use(name)`` makes ``name``'s kanban home this process's; ``ssh <name>`` reaches the other one."""
    bin_dir, names = tmp_path / "bin", tmp_path / "hosts"
    bin_dir.mkdir()
    names.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_HOSTS", str(names))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(REPO), *sys.path]))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT",
                "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(var, raising=False)

    def use(name: str) -> Path:
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        (names / name).write_text(str(root))
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
        kb._INITIALIZED_PATHS.clear()
        return root

    use("b")
    use("a")
    return use


def _card_with_file(board=None, data=b"the attached report") -> str:
    with kbc.connect_closing(board=board) as conn:
        task = kb.create_task(conn, title="move me", body="body", assignee="alpha")
        kb.store_attachment_bytes(conn, task, "report.txt", data, board=board)
    return task


def _attachment(task: str, board=None):
    with kbc.connect_closing(board=board) as conn:
        return kb.list_attachments(conn, task)[0], kb.get_task(conn, task)


def _carry(a: Path, b: Path, *, attachments: bool) -> None:
    """What rsync does in a move, for the tests that drive pack and unpack directly."""
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in", dirs_exist_ok=True)
    if attachments:
        shutil.copytree(a / "kanban" / "attachments", b / "kanban" / "attachments", dirs_exist_ok=True)


def test_attachment_rows_follow_the_board_to_the_new_root(hosts):
    a = hosts("a")
    task = _card_with_file()
    old_row, _ = _attachment(task)
    assert old_row.stored_path.startswith(str(a))
    kco.pack(a, final=True)
    b = hosts("b")
    _carry(a, b, attachments=True)
    taken = kco.unpack(b)
    row, _ = _attachment(task)
    assert row.stored_path == str(b / Path(old_row.stored_path).relative_to(a))
    assert Path(row.stored_path).read_bytes() == b"the attached report"
    assert taken["dbs"]["kanban.db"]["attachments_reanchored"] == 1
    assert kco.read_pointer(b).state == kco.HERE and kco.read_pointer(b).epoch == 1


def test_a_macos_root_is_rewritten_and_a_row_outside_it_is_left(tmp_path):
    with contextlib.closing(sqlite3.connect(tmp_path / "x.db")) as conn:
        conn.execute("CREATE TABLE task_attachments (id INTEGER PRIMARY KEY, stored_path TEXT, size INTEGER)")
        conn.executemany("INSERT INTO task_attachments (stored_path, size) VALUES (?, 1)", [
            ("/Users/alexgierczyk/.hermes/kanban/attachments/t_1/a%b_.txt",),
            ("/Users/alexgierczyk/.hermes-other/kanban/attachments/t_2/b.txt",),
            ("/tmp/elsewhere/c.txt",)])
        assert kco._reanchor(conn, "/Users/alexgierczyk/.hermes", "/home/ace/.hermes") == (1, 2)
        assert [r[0] for r in conn.execute("SELECT stored_path FROM task_attachments ORDER BY id")] == [
            "/home/ace/.hermes/kanban/attachments/t_1/a%b_.txt",
            "/Users/alexgierczyk/.hermes-other/kanban/attachments/t_2/b.txt", "/tmp/elsewhere/c.txt"]


def test_the_new_home_refuses_the_board_until_a_sample_attachment_opens(hosts):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True)
    b = hosts("b")
    _carry(a, b, attachments=False)
    with pytest.raises(kco.MoveRefused, match="report.txt"):
        kco.unpack(b)
    assert not (b / "kanban.db").exists() and not kco.pointer_path(b).exists()
    _carry(a, b, attachments=True)          # the copies were rewritten already: a second unpack must still pass
    assert kco.unpack(b)["dbs"]["kanban.db"]["sample_opened"] == 1


def test_copies_taken_while_the_old_home_still_writes_are_not_taken(hosts):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=False)
    assert kco.read_pointer(a).state == kco.HERE
    b = hosts("b")
    _carry(a, b, attachments=True)
    with pytest.raises(kco.MoveRefused, match="still writing"):
        kco.unpack(b)


def test_a_running_card_stops_the_move_and_the_old_home_keeps_the_board(hosts):
    a = hosts("a")
    task = _card_with_file()
    with kbc.connect_closing() as conn:
        assert kb.claim_task(conn, task, claimer="other-host:1") is not None
    with pytest.raises(kco.MoveRefused, match=task):
        kco.pack(a, final=True)
    assert kco.read_pointer(a).state == kco.HERE
    with kbc.connect_closing() as conn:      # still writable here
        kb.add_comment(conn, task, "op", "still here")


def test_release_running_ends_the_run_and_the_card_travels_ready(hosts):
    a = hosts("a")
    task = _card_with_file()
    with kbc.connect_closing() as conn:
        assert kb.claim_task(conn, task, claimer="other-host:1") is not None
    assert kco.pack(a, final=True, release_running=True)["released"] == [task]
    b = hosts("b")
    _carry(a, b, attachments=True)
    kco.unpack(b)
    assert _attachment(task)[1].status == "ready"


def test_a_home_the_board_left_writes_nothing_and_starts_nothing(hosts):
    a = hosts("a")
    task = _card_with_file()
    kco.point(a, state=kco.AWAY, home="b-host", ssh="b", remote_cmd=REMOTE_CMD, epoch=1)
    with pytest.raises(kco.KanbanBoardAway, match="b-host"):
        kbc.connect()
    with pytest.raises(kco.KanbanBoardAway):
        kbc.connect(a / "kanban.db")
    with kbc.connect_closing(readonly=True) as conn:        # the copy stays readable
        assert kb.get_task(conn, task) is not None
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    assert _kanban_dispatch_allowed() is False
    kco.point(a, state=kco.HERE, epoch=2)
    assert _kanban_dispatch_allowed() is True


def test_a_delegate_childs_tool_call_is_not_forwarded(hosts):
    from agent.delegation_context import delegated_child_context
    import tools.kanban_tools  # registers the toolset
    from tools.registry import registry
    a = hosts("a")
    task = _card_with_file()
    kco.point(a, state=kco.AWAY, home="b-host", ssh="b", remote_cmd=REMOTE_CMD, epoch=1)
    with delegated_child_context("child-session"):
        answer = json.loads(registry.get_entry("kanban_comment").handler({"task_id": task, "body": "from a child"}))
    assert "not forwarded" in answer["error"]


def test_history_beside_a_board_database_travels_and_a_late_write_is_named(hosts):
    a = hosts("a")
    task = _card_with_file()
    with contextlib.closing(sqlite3.connect(a / "kanban-archive.db")) as conn:
        conn.execute("CREATE TABLE moved (id TEXT)")
        conn.execute("INSERT INTO moved VALUES (?)", (task,))
        conn.commit()
    with contextlib.closing(sqlite3.connect(a / "kanban.db")) as held:   # a writer that was open across the stop
        kco.pack(a, final=True)
        held.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'late', 0)", (task,))
        held.commit()
    late = kco.point(a, state=kco.AWAY, home="b-host", epoch=1)["late_writes"]
    assert len(late) == 1 and late[0].startswith("kanban.db:")
    b = hosts("b")
    _carry(a, b, attachments=True)
    kco.unpack(b)
    with contextlib.closing(sqlite3.connect(b / "kanban-archive.db")) as conn:
        assert conn.execute("SELECT id FROM moved").fetchall() == [(task,)]


def test_a_worker_key_written_for_another_home_resolves_under_this_one(monkeypatch, tmp_path):
    from hermes_cli.kanban_worker_pool import worker_login
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_fleet_worker").write_text("key")
    sidecar = {"ssh_user": "ace", "hosts": {"h1": {"ssh_identity": "/Users/alexgierczyk/.ssh/id_fleet_worker"},
                                            "h2": {"ssh_identity": "/k/worker"}}}
    assert worker_login(sidecar, "h1") == ("ace", f"{tmp_path}/.ssh/id_fleet_worker")
    assert worker_login(sidecar, "h2") == ("ace", "/k/worker")
    (tmp_path / ".ssh" / "id_fleet_worker").unlink()        # no such key here: the row is left as written
    assert worker_login(sidecar, "h1") == ("ace", "/Users/alexgierczyk/.ssh/id_fleet_worker")


def test_an_unreadable_pointer_is_not_read_as_here(hosts):
    a = hosts("a")
    _card_with_file()
    kco.pointer_path(a).write_text('{"state": "elsewhere"}')
    with pytest.raises(ValueError, match="elsewhere"):
        kbc.connect()


def _cli(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", *argv], capture_output=True, text=True,
                          encoding="utf-8", stdin=subprocess.DEVNULL, timeout=120, check=False)


@pytest.mark.skipif(shutil.which("rsync") is None, reason="the move copies with rsync")
def test_move_to_the_other_computer_work_the_card_there_and_move_back(hosts, monkeypatch):
    a = hosts("a")
    task = _card_with_file()
    kb.create_board("alpha", name="Alpha")
    named = _card_with_file(board="alpha", data=b"named board file")

    there = kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert there["epoch"] == 1 and set(there["dbs"]) == {"kanban.db", "kanban/boards/alpha/kanban.db"}
    assert kco.read_pointer(a).state == kco.AWAY
    with pytest.raises(kco.KanbanBoardAway):
        kbc.connect()

    # callers on the old home reach the board where it is: the CLI, then a tool
    shown = _cli("show", task, "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["task"]["status"] == "ready"
    import tools.kanban_tools  # registers the toolset
    from tools.registry import registry
    answer = json.loads(registry.get_entry("kanban_show").handler({"task_id": task}))
    assert answer["task"]["id"] == task, answer
    # a file of the old home goes with the call that names it; a verb that would run a process there does not go
    note = a / "note.txt"
    note.write_text("typed on a")
    assert _cli("attach", task, str(note)).returncode == 0
    assert _cli("comment", task, "--body-file", str(note)).returncode == 0
    photo = a / "photo.bin"
    photo.write_bytes(b"\x00\x01tool bytes")
    assert json.loads(registry.get_entry("kanban_attach").handler({"task_id": task, "path": str(photo)}))["ok"]
    refused = _cli("--board", "default", "daemon", "--force")
    assert refused.returncode == 1 and "is not sent there" in refused.stderr

    # the new home's dispatcher starts the card, it is finished there, and its file opens there
    b = hosts("b")
    monkeypatch.setattr(kbd, "_system_memory_sample", dict, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    spawned = []
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False,
                                spawn_fn=lambda t, workspace, **_kw: spawned.append(t.id) or os.getpid())
        assert spawned == [task], res
        run_id = kb.get_task(conn, task).current_run_id
        assert kb.complete_task(conn, task, summary="done on b", expected_run_id=run_id)
    row, _ = _attachment(task)
    assert row.stored_path.startswith(str(b)) and Path(row.stored_path).read_bytes() == b"the attached report"
    with kbc.connect_closing() as conn:
        sent = {x.filename: Path(x.stored_path).read_bytes() for x in kb.list_attachments(conn, task)}
        assert sent["note.txt"] == b"typed on a" and sent["photo.bin"] == b"\x00\x01tool bytes"
        assert "typed on a" in [c.body for c in kb.list_comments(conn, task)]
    row, _ = _attachment(named, board="alpha")
    assert Path(row.stored_path).read_bytes() == b"named board file"

    hosts("a")
    back = kco.move(kco.MovePlan(to="here"))
    assert back["epoch"] == 2 and back["to"] == there["from"]
    row, card = _attachment(task)
    assert card.status == "done"
    assert row.stored_path.startswith(str(a)) and Path(row.stored_path).read_bytes() == b"the attached report"
    assert kco.read_pointer(b).state == kco.AWAY
    assert _cli("show", task, "--json").returncode == 0
