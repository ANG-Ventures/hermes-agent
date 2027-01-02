"""The planned move of the kanban board to another computer (``hermes_cli.kanban_coordinator``, t_5eb5b001).

Two kanban homes stand in for two computers. ``ssh`` on PATH is a script that runs the far command locally under the
other home, so the move's own ssh calls, rsync transfers and forwarded ``hermes kanban`` calls are the real ones.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from agent import execution
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_identity

from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")      # ssh, rsync and a /bin/sh stand-in for ssh

REPO = Path(__file__).resolve().parents[2]
REMOTE_CMD = f"{sys.executable} -m hermes_cli.main"
FAKE_SSH = """#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in -o|-i) shift 2;; -*) shift;; *) break;; esac; done
home=$(cat "$FAKE_SSH_HOSTS/$1"); shift
cd "$home" && HERMES_HOME="$home" HERMES_KANBAN_HOME="$home" exec /bin/sh -c "$*"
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

    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "synthetic-token")        # a home gives its board to its operator only

    def use(name: str) -> Path:
        root = tmp_path / name
        if not root.exists():
            (root / "kanban").mkdir(parents=True)
            (root / "kanban" / "operator-token").write_text("synthetic-token")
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
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-" / "db", dirs_exist_ok=True)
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
    import socket
    assert kco.read_pointer(b).origin == socket.gethostname() and kco.guest_home(b) == ""    # the board's first home


def test_a_macos_root_is_rewritten_and_a_row_outside_it_is_left(tmp_path):
    with contextlib.closing(sqlite3.connect(tmp_path / "x.db")) as conn:
        conn.execute("CREATE TABLE task_attachments (id INTEGER PRIMARY KEY, stored_path TEXT, size INTEGER)")
        conn.execute("CREATE TABLE tasks (id TEXT, workspace_path TEXT, workspace_kind TEXT)")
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
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", "b", REMOTE_CMD, 1))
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
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", "b", REMOTE_CMD, 1))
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
        held.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'later', 0)", (task,))
        held.commit()                       # after the move's own check: the old home's status names it
    assert kco.status(a)["late_writes"] != late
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
    for text in ('{"state": "elsewhere"}', "{}", "[]"):
        kco.pointer_path(a).write_text(text)
        with pytest.raises(ValueError, match="is not here, moving or away"):
            kbc.connect()


def _cli(*argv: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", *argv], capture_output=True, text=True,
                          encoding="utf-8", input=stdin, timeout=120, check=False)


needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="the move copies with rsync")


@pytest.mark.parametrize("board", [None, "team"])
def test_a_computer_with_its_own_board_is_not_written_over(hosts, board):
    b = hosts("b")
    if board:
        kb.create_board(board, name="Team")
    theirs = _card_with_file(board=board, data=b"theirs")
    a = hosts("a")
    _card_with_file()
    with pytest.raises(kco.MoveRefused, match="board of its own"):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert kco.read_pointer(a).state == kco.HERE and not (b / "kanban" / kco.STAGING).exists()
    # the check of the new home itself, for a board made there while the copy ran
    kco.pack(a, final=True)
    hosts("b")
    _carry(a, b, attachments=True)
    with pytest.raises(kco.MoveRefused, match="board of its own"):
        kco.unpack(b)
    assert _attachment(theirs, board=board)[1].id == theirs
    with pytest.raises(kco.MoveRefused, match="board of its own"):      # nor closed by an `--also`
        kco.point(b, state=kco.AWAY, home="a-host", epoch=1)


def test_a_second_move_is_refused_while_one_is_under_way(hosts):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=False, token="one")
    for step in (lambda: kco.pack(a, final=False, token="two"), lambda: kco.pack(a, final=True, token="two"),
                 lambda: kco.point(a, state=kco.HERE, token="two")):
        with pytest.raises(kco.MoveRefused, match="another move"):
            step()
    kco.pack(a, final=True, token="one")
    kco.point(a, state=kco.HERE, token="one")
    kco.pack(a, final=False, token="two")


class _LostReply(kco.End):
    """The new home's answers do not arrive; ``deaf`` also after it was asked again."""
    acts, deaf = True, False

    def call(self, *argv):
        if self.ssh and argv[0] == "unpack":
            if self.acts:
                super().call(*argv)
            raise kco.MoveRefused("b: unpack failed (rc 255)")
        if self.ssh and argv[0] == "settle" and self.deaf:
            raise kco.MoveRefused("b: settle failed (rc 255)")
        return super().call(*argv)


@needs_rsync
@pytest.mark.parametrize("acts, deaf, state", [(True, False, "away"), (False, False, "here"), (True, True, "moving")])
def test_a_lost_answer_never_leaves_two_homes_writing(hosts, monkeypatch, acts, deaf, state):
    a = hosts("a")
    _card_with_file()
    monkeypatch.setattr(_LostReply, "acts", acts)
    monkeypatch.setattr(_LostReply, "deaf", deaf)
    monkeypatch.setattr(kco, "End", _LostReply)
    monkeypatch.setattr(kco.steps, "ASK_S", 0)          # asked once more, not for minutes
    plan = kco.MovePlan(to="b", remote_cmd=REMOTE_CMD)
    if state == "away":
        assert kco.move(plan)["epoch"] == 1
    else:
        with pytest.raises(kco.MoveRefused, match="did not say" if deaf else "rc 255") as refused:
            kco.move(plan)
        if deaf:        # one command ends it, and until then `status` names the move and that its process is gone
            assert "`hermes kanban coordinator recover`" in str(refused.value)
            assert kco.status(a)["move"]["to"] == socket.gethostname()
    assert kco.read_pointer(a).state == state
    if deaf:            # reader H3: the old home is pointed to the new one with the route and the first home's name
        monkeypatch.setattr(_LostReply, "deaf", False)
        monkeypatch.setattr(kco, "_runs", lambda mover: False)      # the move's process: this test's own, gone
        assert kco.recover(a)["taken"] is True
        there = kco.read_pointer(a)
        assert (there.state, there.ssh, there.remote_cmd, there.origin) == ("away", "b", REMOTE_CMD, socket.gethostname())
        assert "move" not in kco.status(a)
    b = hosts("b")
    assert (b / "kanban.db").exists() is acts
    if not acts:
        assert list((b / "kanban" / kco.STAGING).glob("in-*")) == []       # an unpack still on its way finds nothing


def _given(a: Path, b: Path, token: str, hosts) -> None:
    """``a`` closes for the move ``token`` and ``b`` takes its board, as the move's steps do it."""
    hosts("a")
    kco.pack(a, final=True, token=token, to_home=socket.gethostname(), route={"ssh": "b", "remote_cmd": REMOTE_CMD})
    kco.asking(a, token)
    hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / "attachments", dirs_exist_ok=True)
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / f"in-{token}" / "db")
    kco.unpack(b, token)
    hosts("a")


def test_a_home_that_gave_its_board_is_no_home_again_by_a_hand_command(hosts, monkeypatch):
    """Reader H2: the mover died after the new home took the board. Removing ``reserved`` and pointing the old
    home back made two homes that started the same cards. The old home now needs the new home's own answer."""
    from gateway import kanban_pointer_fault
    monkeypatch.setattr(kanban_pointer_fault, "_note", lambda fault: None)      # no page from a test
    a = hosts("a")
    task = _card_with_file()
    b = hosts("b")
    _given(a, b, "tok", hosts)
    with pytest.raises(kco.MoveRefused, match="coordinator recover"):
        kco.point(a, state=kco.HERE, epoch=0)
    kco._reservation(a).unlink()                # what the old text told the operator to do
    with pytest.raises(kco.MoveRefused, match="gave the board"):
        kco.point(a, state=kco.HERE, epoch=0)
    with pytest.raises(kco.MoveRefused, match="took the board"):         # with the token: it asks the new home itself
        kco.point(a, state=kco.HERE, epoch=0, home="a", token="tok")
    kco.write_pointer(a, kco.Pointer())         # the pointer file edited by hand
    with pytest.raises(ValueError, match="gave the board"):
        kco.read_pointer(a)
    assert kanban_pointer_fault.board_is_here() is False
    with pytest.raises(ValueError, match="gave the board"):
        with kbc.connect_closing() as conn:
            kb.add_comment(conn, task, "late", "a second writer")
    assert kco.status(a)["stale"]
    kco.pointer_path(a).unlink()                # or removed by hand: no file reads as here (Prism 69c31ac131ae)
    with pytest.raises(ValueError, match="gave the board"):
        kco.read_pointer(a)
    with pytest.raises(ValueError, match="gave the board"):
        with kbc.connect_closing() as conn:
            kb.add_comment(conn, task, "late", "a second writer")
    kco.write_pointer(a, kco.Pointer())
    assert kco.recover(a) == {"move": "tok", "taken": True, "home": socket.gethostname(), "repointed": []}
    there = kco.read_pointer(a)
    assert (there.state, there.ssh, there.origin) == (kco.AWAY, "b", socket.gethostname())


def test_a_home_whose_board_was_not_taken_is_the_home_again_by_recover_and_the_copies_are_never_taken_late(hosts):
    """Reader H2, the other half: the mover died before the new home was asked. ``recover`` asks the new home under
    its lock; its no is for good, so an unpack that arrives later takes nothing."""
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="tok", to_home=socket.gethostname(), route={"ssh": "b", "remote_cmd": REMOTE_CMD})
    b = hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / "attachments")
    hosts("a")
    assert kco.read_pointer(a).state == kco.MOVING
    assert kco.recover(a) == {"move": "tok", "taken": False, "home": socket.gethostname(), "repointed": []}
    assert kco.read_pointer(a).state == kco.HERE and "gave" not in kco.status(a)
    hosts("b")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-tok" / "db")
    with pytest.raises(kco.MoveRefused, match="already answered"):
        kco.unpack(b, "tok")
    assert not (b / "kanban.db").exists()
    hosts("a")
    with pytest.raises(kco.MoveRefused, match="no move of this board stopped"):
        kco.recover(a)


@needs_rsync
@pytest.mark.parametrize("tries", (1, 2))
def test_a_first_home_that_dies_while_it_takes_the_board_back_follows_and_feeds_the_other_again(hosts, monkeypatch, tries):
    """The kill sweep, 17 states of a pull back: its pointer stayed `moving` after the no, so it sent the board's
    home nothing and that home placed no card 300 s later."""
    from hermes_cli import kanban_home_files as khf
    a = hosts("a")
    _card_with_file()
    assert kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))["epoch"] == 1
    hosts("a")
    before = kco.read_pointer(a)
    assert khf.feeds(before, a)
    b = hosts("b")
    kco.pack(b, final=True, token="tok", to_home="a-host")
    hosts("a")
    shutil.copytree(b / "kanban" / kco.STAGING / "out", a / "kanban" / kco.STAGING / "in-tok" / "db")

    class Killed(BaseException):
        pass

    def die(*a, **kw):
        raise Killed
    monkeypatch.setattr(kco, "_check_copies", lambda *a, **kw: {})
    monkeypatch.setattr(kco, "_publish", die)
    for _ in range(tries):
        with pytest.raises(Killed):
            kco.unpack(a, "tok")
    assert kco.read_pointer(a).state == kco.MOVING
    assert kco.settle(a, "tok") == {"taken": False}
    assert kco.read_pointer(a) == before and khf.feeds(kco.read_pointer(a), a)


@needs_rsync
def test_a_move_typed_on_a_computer_that_only_follows_the_board_changes_nothing(hosts, monkeypatch):
    """Reader H1: after a -> b, ``move --to a`` typed on a third computer sent its own (absent) files to a before
    any check, and a's files were deleted under "nothing was changed"."""
    from hermes_cli import kanban_home_files as khf
    a = hosts("a")
    _card_with_file()
    for rel in khf.FILES:
        (a / rel).parent.mkdir(parents=True, exist_ok=True)
        (a / rel).write_text("a's own\n")
    assert kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))["epoch"] == 1
    c = hosts("c")
    (c / "fleet").mkdir()
    (c / "fleet" / "fleet-roles.json").write_text('{"schema": 1, "hosts": {}}')
    monkeypatch.setattr(kco, "same_host", lambda one, other, root=None: False)     # c is another computer than a
    with pytest.raises(kco.MoveRefused, match="has no card to give"):
        kco.move(kco.MovePlan(to="a", remote_cmd=REMOTE_CMD))
    assert [(a / rel).read_text() for rel in khf.FILES] == ["a's own\n"] * len(khf.FILES)
    assert not (a / "kanban" / kco.STAGING / kco.MOVER).exists() and not list((a / "kanban" / kco.STAGING).glob("in-*"))


@needs_rsync
def test_a_refused_move_changes_no_board_file_and_a_staged_copy_is_compared_by_content(hosts, tmp_path):
    a = hosts("a")
    kb.create_board("bulk", name="Bulk")
    task = _card_with_file()
    (a / "kanban" / "boards" / "bulk" / "notes.txt").write_text("a's longer notes")
    b = hosts("b")
    notes = b / "kanban" / "boards" / "bulk" / "notes.txt"
    notes.parent.mkdir(parents=True)
    notes.write_text("b's")
    hosts("a")
    with kbc.connect_closing() as conn:
        kb.claim_task(conn, task, claimer="other-host:1")
    with pytest.raises(kco.MoveRefused, match=task):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert notes.read_text() == "b's"
    one, two = tmp_path / "one", tmp_path / "two"
    for folder, text in ((one, "new"), (two, "old")):
        folder.mkdir()
        (folder / "f").write_text(text)
        os.utime(folder / "f", (1_000_000, 1_000_000))
    kco._rsync(kco.End(), kco.End(), str(one), str(two), staged=True)
    assert (two / "f").read_text() == "new"


@needs_rsync
def test_a_board_or_token_removed_on_the_new_home_does_not_come_back(hosts, monkeypatch):
    a = hosts("a")
    task = _card_with_file()
    kb.create_board("temporary", name="Temporary")
    kbc.connect(board="temporary").close()
    kb.create_board("files", name="Files")          # an attachment may be named like a database
    with kbc.connect_closing(board="files") as conn:
        odd = kb.create_task(conn, title="odd", assignee="alpha")
        kb.store_attachment_bytes(conn, odd, "kanban-backup.db", b"a file", board="files")
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    b = hosts("b")
    assert (b / "kanban" / "operator-token").read_text() == "synthetic-token"
    assert Path(_attachment(odd, board="files")[0].stored_path).read_bytes() == b"a file"
    (b / "kanban" / "operator-token").unlink()
    kb.remove_board("temporary", archive=False)
    hosts("a")
    back = kco.MovePlan(to="here", reach="a", remote_cmd=REMOTE_CMD)
    with pytest.raises(kco.MoveRefused, match="has no operator token"):
        kco.move(back)
    (b / "kanban" / "operator-token").write_text("another-token")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "another-token")
    kco.move(back)
    assert not kb.board_exists("temporary") and (a / "kanban" / "operator-token").read_text() == "another-token"
    assert _attachment(task)[1].id == task


def test_a_scratch_workspace_follows_the_root_and_a_directory_card_does_not(hosts):
    a = hosts("a")
    with kbc.connect_closing() as conn:
        scratch, folder = (kb.create_task(conn, title=t, assignee="alpha") for t in ("scratch", "folder"))
        (a / "kanban" / "workspaces" / scratch).mkdir(parents=True)
        (a / "project").mkdir()
        kbw.set_workspace_path(conn, scratch, str(a / "kanban" / "workspaces" / scratch))
        kbw.set_workspace_path(conn, folder, str(a / "project"))
        conn.execute("UPDATE tasks SET workspace_kind = 'dir' WHERE id = ?", (folder,))
        conn.commit()
    kco.pack(a, final=True)
    b = hosts("b")
    _carry(a, b, attachments=False)
    kco.unpack(b)
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, scratch).workspace_path == str(b / "kanban" / "workspaces" / scratch)
        assert kb.get_task(conn, folder).workspace_path == str(a / "project")


def test_a_relative_or_linked_path_is_judged_by_the_home_it_lies_in(hosts, tmp_path, monkeypatch):
    a = hosts("a")
    kb.create_board("team", name="Team")
    kbc.connect(board="team").close()
    kco.point(a, state=kco.HERE)
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", "b", "", 1))
    monkeypatch.chdir(a / "kanban" / "boards" / "team")
    (tmp_path / "link.db").symlink_to(a / "kanban" / "boards" / "team" / "kanban.db")
    for path in (Path("kanban.db"), tmp_path / "link.db"):
        with pytest.raises(kco.KanbanBoardAway):
            kco.refuse_if_away(path)


@needs_rsync
@pytest.mark.usefixtures("execution_from_env")
def test_a_forwarded_call_keeps_the_callers_input_identity_and_limits(hosts, monkeypatch):
    import tools.kanban_tools  # registers the toolset
    from tools.registry import registry
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    a = hosts("a")
    task, other = _card_with_file(), _card_with_file()
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    monkeypatch.setenv("KANBAN_OPERATOR_TOKEN", "")

    # stdin is read to its end when an option asks for it, however late it is written
    slow = subprocess.run(["/bin/sh", "-c", f"(sleep 2; echo late body) | {REMOTE_CMD} kanban comment {task} --body-file -"],
                          capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    assert slow.returncode == 0, slow.stderr
    facts = a / "facts.json"
    facts.write_text('{"from": "a"}')
    done = _cli("complete", other, "--result", "Verified handoff", "--json", f"@{facts}")
    assert done.returncode == 0, done.stderr

    attach = registry.get_entry("kanban_attach").handler
    report = a / "changed.txt"
    report.write_text("version 2")
    refused = attach({"task_id": task, "path": str(report), "expected_sha256": "0" * 64})
    assert "does not match" in refused
    assert "must be absolute" in attach({"task_id": task, "path": "changed.txt"})
    monkeypatch.setenv("TERMINAL_ENV", "no-such-backend")
    assert "cannot read path" in attach({"task_id": task, "path": str(report)})
    monkeypatch.delenv("TERMINAL_ENV")

    # the profile of the turn, not the far computer's
    (a / "profiles" / "alpha").mkdir(parents=True)
    (a / "profiles" / "alpha" / "config.yaml").write_text("{}\n")
    bound = set_hermes_home_override(str(a / "profiles" / "alpha"))
    try:
        assert kco._forwarded_env()["HERMES_PROFILE"] == "alpha"
    finally:
        reset_hermes_home_override(bound)

    # a process inside a card's run: its card and run do not cross, so its writes do not either
    monkeypatch.setenv("HERMES_KANBAN_TASK", task)
    blocked = registry.get_entry("kanban_block").handler({"task_id": task, "reason": "r", "kind": "capability"})
    assert "not forwarded" in blocked
    assert "not forwarded" in _cli("comment", task, "from a run").stderr
    assert json.loads(registry.get_entry("kanban_show").handler({"task_id": task}))["task"]["status"] == "ready"
    monkeypatch.delenv("HERMES_KANBAN_TASK")

    hosts("b")
    with kbc.connect_closing() as conn:
        assert [c.body.strip() for c in kb.list_comments(conn, task)] == ["late body"]
        assert [x.filename for x in kb.list_attachments(conn, task)] == ["report.txt"]
        assert json.loads(conn.execute("SELECT metadata FROM task_runs WHERE task_id = ? ORDER BY id DESC",
                                       (other,)).fetchone()[0])["from"] == "a"


@pytest.mark.parametrize("option", [["--coverage", "-"], ["--coverage", "@-"], ["--json", "-"], ["--json", "@-"],
                                    ["--coverage=-"]], ids=" ".join)
def test_piped_coverage_reaches_the_boards_home(hosts, option):
    """Every spelling ``kanban_verb_input.resolve_json`` reads stdin for, as with the board here."""
    a, _ = hosts("a"), hosts("b")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="on b", assignee="alpha")
    call = ("request-changes", task, "--body", "fix it", "--finding", "one", "--lens", "all=done", "--why", *option)
    here = _cli(*call, stdin='{"batch_id": "piped"}')
    hosts("a")
    away = _cli(*call, stdin='{"batch_id": "piped"}')
    assert '"batch_id": "piped"' in here.stdout, here.stdout + here.stderr
    assert (away.returncode, away.stdout) == (here.returncode, here.stdout), away.stderr


@pytest.mark.parametrize("spelling", ["-", "@-", "@{path}"])
def test_coverage_alone_is_read_like_json(hosts, tmp_path, spelling):
    """Without ``--finding`` or ``--lens``; the reason comes from a pipe, which can be read once."""
    a, _ = hosts("a"), hosts("b")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="on b", assignee="alpha")
    record = json.dumps({"lenses": {"contract": "done", "execution": "done", "mutation": "done"}, "findings": 1,
                         "items": ["one"], "review_minutes": 1, "batch_id": "piped", "head_sha": "n/a: none"})
    (tmp_path / "coverage.json").write_text(record, encoding="utf-8")
    option = spelling.format(path=tmp_path / "coverage.json")

    def ask() -> subprocess.CompletedProcess:
        script = 'printf "fix it" | { exec 4<&0; "$@" --body-file /dev/fd/4 <&3; }'
        with tempfile.TemporaryFile() as piped:
            piped.write(record.encode())
            piped.seek(0)
            return subprocess.run(["sh", "-c", f"exec 3<&0; {script}", "sh", sys.executable, "-m", "hermes_cli.main",
                                   "kanban", "request-changes", task, "--why", "--coverage", option], stdin=piped,
                                  capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)

    here = ask()
    hosts("a")
    away = ask()
    assert '"batch_id": "piped"' in here.stdout and "input:" not in here.stdout.replace("request-changes input:", ""), (
        here.stdout + here.stderr)
    assert (away.returncode, away.stdout) == (here.returncode, here.stdout), away.stderr


def _cli_with_silent_stdin(*argv: str) -> tuple[int, str]:
    """``_cli`` whose stdin stays open and never says anything: a call that waits for it does not end."""
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out, subprocess.Popen(
            [sys.executable, "-m", "hermes_cli.main", "kanban", *argv], stdin=subprocess.PIPE, stdout=out,
            stderr=subprocess.STDOUT) as proc:
        try:
            code = proc.wait(60)
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail(f"waited for stdin: {argv}")
        out.seek(0)
        return code, out.read()


REFUSED_WHATEVER_STDIN_HOLDS = {
    "no reason": (["--coverage", "-"], "reason: missing"),
    "json and coverage": (["--body", "fix", "--json", "{}", "--coverage", "-"], "same input; pass one"),
    "stdin twice": (["--body-file", "-", "--coverage", "-"], "--body-file and --coverage both name stdin"),
    "text twice": (["again", "--body-file", "-", "--finding", "one"], "text given twice"),
    "empty text file": (["--body-file", os.devnull, "--json", "-"], "reason: missing"),
    "bad lens": (["--body", "fix", "--lens", "x", "--json", "-"], "want NAME=STATE"),
}


@pytest.mark.parametrize("options,said", REFUSED_WHATEVER_STDIN_HOLDS.values(), ids=REFUSED_WHATEVER_STDIN_HOLDS)
def test_a_refused_request_changes_does_not_wait_for_stdin(hosts, options, said):
    a, _ = hosts("a"), hosts("b")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="on b", assignee="alpha")
    here = _cli_with_silent_stdin("request-changes", task, *options)
    hosts("a")
    away = _cli_with_silent_stdin("request-changes", task, *options)
    assert here[0] == 2 and said in here[1]
    assert away == here


def test_slash_request_changes_never_reads_the_process_stdin(hosts):
    """In a gateway or the CLI, stdin is that process's own."""
    from hermes_cli import kanban
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="here", assignee="alpha")
    assert "not available from /kanban" in kanban.run_slash(f"request-changes {task} --body fix --coverage -")


def test_the_boards_home_switches_off_another_computers_harness_sessions(hosts, monkeypatch):
    """``kanban.external_sessions`` is the board owner's: the asking computer's default does not reach past it."""
    import tools.kanban_tools
    from tools.registry import registry
    a, b = hosts("a"), hosts("b")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="on b", assignee="alpha")
    hosts("a")
    show = lambda: json.loads(registry.get_entry("kanban_show").handler({"task_id": task}))
    monkeypatch.setattr(kanban_identity, "external_server", True)
    monkeypatch.setenv("HERMES_SESSION_ID", "mcp-codex-0123456789ab")
    assert show()["task"]["title"] == "on b"
    (b / "config.yaml").write_text("kanban:\n  external_sessions: false\n")
    assert "external_sessions" in show()["error"]
    monkeypatch.setenv("HERMES_SESSION_ID", "20261227_051536_c8065d")      # a worker keeps its dispatcher's id
    assert "external_sessions" in show()["error"]
    monkeypatch.setattr(kanban_identity, "external_server", False)         # a Hermes session is not switched off
    assert show()["task"]["title"] == "on b"


def test_the_receiver_drops_its_own_identity(monkeypatch):
    for name in (*kco.FORWARDED_ENV, "HERMES_KANBAN_TASK"):
        monkeypatch.setenv(name, "the receiver's")
    monkeypatch.setattr(kco, "vouched_sessions", frozenset())
    monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())     # as it started
    assert kanban_identity.inherited_card() == "the receiver's"
    kco._as_caller({"env": {"HERMES_PROFILE": "alpha", "PATH": "/not/taken"}})
    assert (kanban_identity.inherited_card(), execution.current().kind, execution.current().session_id) == (None, "cli", "")
    assert {n: os.environ.get(n) for n in kco.FORWARDED_ENV if os.environ.get(n)} == {"HERMES_PROFILE": "alpha"}
    assert "HERMES_KANBAN_TASK" not in os.environ and os.environ["PATH"] != "/not/taken"


@pytest.mark.slow_test(180, reason="two whole moves and a dozen `hermes` calls, each a process of its own; 34 to 41 s "
                                   "measured on ci-box at load 90 to 170")
@needs_rsync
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
    back = kco.move(kco.MovePlan(to="here", reach="a", remote_cmd=REMOTE_CMD))
    assert back["epoch"] == 2 and back["to"] == there["from"]
    row, card = _attachment(task)
    assert card.status == "done"
    assert row.stored_path.startswith(str(a)) and Path(row.stored_path).read_bytes() == b"the attached report"
    assert kco.read_pointer(b).state == kco.AWAY
    assert _cli("show", task, "--json").returncode == 0


@needs_rsync
def test_boards_as_they_are_on_a_live_home_move(hosts, tmp_path, monkeypatch):
    """Archived boards (closed, their rows naming the old directory), rows whose file is long gone, a linked board."""
    a = hosts("a")
    kept, gone = _card_with_file(), _card_with_file()
    Path(_attachment(gone)[0].stored_path).unlink()
    for slug in ("old", "linked"):
        kb.create_board(slug, name=slug)
    old, linked = _card_with_file(board="old"), _card_with_file(board="linked")
    kb.remove_board("old", archive=True)
    shutil.move(a / "kanban" / "boards" / "linked", tmp_path / "elsewhere")
    (a / "kanban" / "boards" / "linked").symlink_to(tmp_path / "elsewhere")
    with kbc.connect_closing() as conn:
        kb.create_task(conn, title="in a project", assignee="alpha", workspace_kind="dir", workspace_path=str(tmp_path / "p"))
    there = kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    archived = next(rel for rel in there["dbs"] if "_archived" in rel)
    assert there["dbs"][archived]["sample_opened"] == there["dbs"]["kanban.db"]["sample_opened"] == 1
    assert len(there["dbs"]["kanban.db"]["cards_whose_directory_is_not_here"]) == 1
    b = hosts("b")
    with contextlib.closing(sqlite3.connect(b / archived)) as conn:
        assert Path(conn.execute("SELECT stored_path FROM task_attachments WHERE task_id = ?", (old,)).fetchone()[0]).is_file()
    assert Path(_attachment(linked, board="linked")[0].stored_path).read_bytes() == b"the attached report"
    assert Path(_attachment(kept)[0].stored_path).is_file()


@needs_rsync
def test_a_home_without_a_board_yet_moves_and_a_pinned_board_outside_it_does_not(hosts, tmp_path, monkeypatch):
    a = hosts("a")
    with monkeypatch.context() as pinned:
        pinned.setattr(kb, "raw_db_pin", lambda: str(tmp_path / "custom.db"))
        with pytest.raises(kco.MoveRefused, match="HERMES_KANBAN_DB"):
            kco.pack(a, final=False)
    assert kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))["dbs"] == {}
    assert kco.read_pointer(a).state == kco.AWAY


def test_a_new_home_is_closed_to_writes_before_its_own_board_is_looked_for(hosts, monkeypatch):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="one")
    b = hosts("b")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-one" / "db")

    def checks(*_args):
        with pytest.raises(kco.KanbanBoardAway):
            kbc.connect()
        raise kco.MoveRefused("a check failed")
    with monkeypatch.context() as patched:
        patched.setattr(kco, "_check_copies", checks)
        with pytest.raises(kco.MoveRefused, match="a check failed"):
            kco.unpack(b, "one")
    kbc.connect().close()                       # refused: open again, as it was
    (b / "kanban-archive.db").write_bytes(b"history of cards deleted here")
    with pytest.raises(kco.MoveRefused, match="board of its own"):
        kco.unpack(b, "one")


def test_the_answer_to_settle_outlives_the_next_move(hosts):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="one")
    b = hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / "attachments")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-one" / "db")
    kco.unpack(b, "one")
    kco.pack(b, final=True, token="two", to_home="c-host")
    kco.asking(b, "two")
    kco.point(b, state=kco.AWAY, home="c-host", epoch=2, token="two")
    assert kco.settle(b, "one") == {"taken": True, "epoch": 1, "dbs": {}}
    assert kco.settle(b, "three") == {"taken": False}


@needs_rsync
def test_a_board_with_a_linear_checkpoint_is_writable_on_the_new_home(hosts, tmp_path, monkeypatch):
    from tests.hermes_cli.test_kanban_linear_checkpoint import setup
    from hermes_cli import kanban_linear_checkpoint as cp
    _fake, card, *_rest = setup(tmp_path, monkeypatch)
    home = kb.kanban_home()
    Path(os.environ["FAKE_SSH_HOSTS"], "enrolled").write_text(str(home))
    (home / "kanban").mkdir(exist_ok=True)
    (home / "kanban" / "operator-token").write_text("synthetic-token")
    (tmp_path / "b" / "config.yaml").write_bytes((home / "config.yaml").read_bytes())
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    b = hosts("b")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = 'edited on b' WHERE id = ?", (card,))
        conn.commit()
    # a copy that no move made is still refused
    shutil.copy2(b / "kanban.db", b / "copy.db")
    os.replace(b / "copy.db", b / "kanban.db")
    kb._INITIALIZED_PATHS.clear()
    witness = cp.read(cp._path((b / "kanban.db").resolve()))
    cp.rebind_moved(b / "kanban.db", inode=1)
    assert cp.read(cp._path((b / "kanban.db").resolve())) == witness


def test_a_slash_that_names_a_file_here_is_not_sent_to_the_boards_home(hosts, tmp_path):
    _a, task = _board_on_b_stale_copy_on_a(hosts)
    note = tmp_path / "note.md"             # one path, both computers (they share this disk): b would open it as its own
    note.write_text("typed on a")
    hosts("a")
    for rest in (f"--board default attach {task} {note}", f"--board default create 'from a file' --assignee alpha --body-file {note}",
                 f"--board default edit {task} --body-file {note}",
                 f"--board default request-changes {task} 'fix it' --coverage @{note}"):      # Prism 8237cba17b4a
        answer = kco.run_slash(rest)
        assert f"{note} is a file of this computer" in answer and "nothing was sent" in answer, answer
    hosts("b")
    with kbc.connect_closing() as conn:
        assert [t.title for t in kb.list_tasks(conn)] == ["lives on b"] and "typed on a" not in (kb.get_task(conn, task).body or "")
        assert kb.list_attachments(conn, task) == []


@pytest.mark.parametrize("pointer, why", [
    (kco.Pointer(kco.MOVING, "b-host", "b", REMOTE_CMD, 1), "is moving to b-host; try again in a minute"),
    (kco.Pointer(kco.AWAY, "b-host", "", REMOTE_CMD, 1), "this computer has no route to it")])
def test_a_slash_that_names_a_file_names_no_terminal_command_that_is_refused_too(hosts, tmp_path, pointer, why):
    a, task = _board_on_b_stale_copy_on_a(hosts)
    note = tmp_path / "note.md"
    note.write_text("typed on a")
    hosts("a")
    kco.write_pointer(a, pointer)
    answer = kco.run_slash(f"attach {task} {note}")
    assert why in answer and "In a terminal" not in answer, answer
    typed = _cli("attach", task, str(note))                 # the terminal is refused for the same reason
    assert typed.returncode != 0 and why in typed.stderr, typed.stderr


def test_the_terminal_command_named_for_a_coverage_file_is_accepted_as_named(hosts, tmp_path):
    from hermes_cli.kanban_review_schema import coverage_example
    _a, task = _board_on_b_stale_copy_on_a(hosts)
    with kbc.connect_closing() as conn:
        run = kb.claim_task(conn, task)
        assert kb.request_review(conn, task, summary="ready", reviewer="human", expected_run_id=run.current_run_id)
    record = tmp_path / "coverage.json"
    record.write_text(json.dumps({**coverage_example(), "head_sha": "1ee13c3d39"}))
    hosts("a")
    argv = ["request-changes", task, "fix it", "--coverage", f"@{record}", "--operator", "apollo: read it"]
    answer = kco.run_slash(shlex.join(argv))
    assert "`hermes kanban request-changes ...` carries the file" in answer, answer
    sent = _cli(*argv)                                      # no --finding or --lens beside the file
    assert sent.returncode == 0, sent.stderr
    hosts("b")
    with kbc.connect_closing() as conn:
        stored = [c.body for c in kb.list_comments(conn, task) if c.body.startswith("review_coverage:")]
    assert [json.loads(body.split(":", 1)[1])["items"] for body in stored] == [coverage_example()["items"]]


def test_only_the_argument_that_names_the_file_is_replaced():
    swap = kco._with_file
    assert swap(["create", "n.md", "--body-file", "n.md"], "--body-file", "n.md", "/t/n.md") == \
        ["create", "n.md", "--body-file", "/t/n.md"]
    assert swap(["complete", "t", "--js=@f", "--result", "@f"], "--json", "@f", "@/t/f") == \
        ["complete", "t", "--js=@/t/f", "--result", "@f"]
    assert swap(["request-changes", "t", "@f", "--coverage", "@f"], "--coverage", "@f", "@/t/f") == \
        ["request-changes", "t", "@f", "--coverage", "@/t/f"]
    assert swap(["attach", "t", "r.txt", "--name", "r.txt"], "", "r.txt", "/t/r.txt") == \
        ["attach", "t", "/t/r.txt", "--name", "r.txt"]


@needs_rsync
def test_a_card_is_created_from_the_old_home_as_it_was_before(hosts, monkeypatch):
    import tools.kanban_tools as kt
    from tools.registry import registry
    a = hosts("a")
    task = _card_with_file()
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    create = registry.get_entry("kanban_create").handler
    for home in ("a", "b"):
        (a.parent / home / "profiles" / "alpha").mkdir(parents=True, exist_ok=True)
        (a.parent / home / "profiles" / "alpha" / "config.yaml").write_text("{}\n")
    monkeypatch.setenv("HERMES_SESSION_ID", "20261226_000000_chat")
    monkeypatch.setattr(kt, "_persisted_session_id", lambda sid: sid or None)      # a's state.db has the session
    from gateway import session_context
    # the chat the turn runs in, bound as a gateway turn binds it: in this process only, not in its environment
    session_context.set_session_vars(platform="discord", chat_id="c7", chat_type="dm", thread_id="th1",
                                     session_id="20261226_000000_chat")
    try:
        made = json.loads(create({"title": "from a chat", "assignee": "alpha", "board": "default"}))
    finally:
        session_context.reset_session_vars()
    named = json.loads(create({"title": "for another chat", "assignee": "alpha", "board": "default",
                               "session_id": "20261225_000000_other"}))
    monkeypatch.setattr(kt, "_persisted_session_id", lambda sid: None)
    monkeypatch.delenv("HERMES_SESSION_ID")
    monkeypatch.delenv(kb.ALLOW_UNHOMED_CREATE_ENV, raising=False)
    assert "refused create" in create({"title": "from nowhere", "assignee": "alpha", "board": "default"})
    # typed by a person: a warning there, not a refusal; and a browser chat's mark goes along
    monkeypatch.setenv("HERMES_KANBAN_WEB_CHAT", "1")
    monkeypatch.setattr(kb, "classify_create_origin", lambda: kb.CREATE_ORIGIN_HAND)
    caller = kco._caller()
    assert caller["hand"] and caller["env"]["HERMES_KANBAN_WEB_CHAT"] == "1"
    del caller["env"]["HERMES_KANBAN_WEB_CHAT"]
    pointer = kco.read_pointer(a)
    typed = {"argv": ["--board", "default", "create", "typed", "--assignee", "alpha"], "stdin": "", "files": [], **caller}
    done = kco._send(pointer, "serve", typed, capture=True)
    assert done.returncode == 0, done.stderr
    monkeypatch.setenv("HERMES_KANBAN_DB", str(a / "kanban.db"))
    assert "names a file of this computer" in _cli("comment", task, "x").stderr
    monkeypatch.delenv("HERMES_KANBAN_DB")
    # b has given the board on: what it still holds is not an answer
    b = hosts("b")
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, made["task_id"]).session_id == "20261226_000000_chat", made
        assert kb.get_task(conn, named["task_id"]).session_id == "20261225_000000_other", named
        from hermes_cli import kanban_db_notify as kbn
        # the chat that asked is subscribed, as with the board here; a create from no chat subscribes none
        assert [(s["platform"], s["chat_id"], s["thread_id"]) for s in kbn.list_notify_subs(conn, made["task_id"])] == \
            [("discord", "c7", "th1")]
        assert kbn.list_notify_subs(conn, named["task_id"]) == []
    kco.write_pointer(b, kco.Pointer(kco.AWAY, "c-host", "c", REMOTE_CMD, 2))
    hosts("a")
    assert "not forwarded again" in registry.get_entry("kanban_show").handler({"task_id": task})


def test_the_move_never_deletes_or_moves_a_directory_whole(tmp_path):
    """A file is staged, replaced or published by its name below a directory; the directory itself is refused."""
    assert kco._below(tmp_path / "kanban.db", tmp_path) == Path("kanban.db")
    with pytest.raises(kco.MoveRefused, match="the directory itself"):
        kco._below(tmp_path, tmp_path)
    kept = tmp_path / "kanban" / "boards" / "x"
    kept.mkdir(parents=True)
    (tmp_path / "kanban" / kco.STAGING / "in-").mkdir(parents=True)
    with pytest.raises(kco.MoveRefused, match="not a staging directory"):
        kco._discard(tmp_path, f"in-/../../{kco.STAGING}/..")
    assert kept.is_dir()

# -- readers inside a long-lived process: with the board away, each one's answer is the home's (t_6701f86d) --------

def _board_on_b_stale_copy_on_a(hosts) -> tuple:
    """The board lives on b; a holds an older copy with one card the board no longer shows that way, and points at b."""
    a = hosts("a")
    with kbc.connect_closing() as conn:
        kb.create_task(conn, title="only in the stale copy", assignee="alpha")
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", "b", REMOTE_CMD, 1))
    hosts("b")
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="lives on b", assignee="alpha")
    return a, task


def test_slash_typed_in_a_chat_is_answered_by_the_boards_home(hosts):
    from hermes_cli import kanban
    _a, task = _board_on_b_stale_copy_on_a(hosts)
    at_home = {rest: kanban.run_slash(rest) for rest in (
        "--board default list", f"show {task}", "help", "--board default list --nope")}
    assert task in at_home["--board default list"] and "only in the stale copy" not in at_home["--board default list"]
    hosts("a")
    assert {rest: kco.run_slash(rest) for rest in at_home} == at_home
    made = kco.run_slash("--board default create 'typed on a' --assignee alpha", session_id="sess-a")
    # a caller that acts on the new card gets its id from the create on the home; a refusal that repeats the words has none
    text, second = kco.run_slash_created("--board default create 'a card to act on' --assignee alpha", session_id="sess-a")
    assert second and text.startswith(f"Created {second}")
    refused, none = kco.run_slash_created(f"create Draft --assignee alpha --parent 'Created {task}'", session_id="sess-a")
    assert none is None and f"Created {task}" in refused
    assert "is not sent there" in kco.run_slash("--board default gc")
    member = kco.run_slash(f"--board default reassign {second} beta --reclaim", chat_admin=False, host_paths=False)
    assert "reassign --reclaim is admin-only here" in member
    assert kco.run_slash("dispatch-pause --reason x", chat_admin=False) == kanban.chat_admin_refusal("dispatch-pause", "allow_admin_from")
    from hermes_cli import kanban_db_notify as kbn
    new_id = made.split()[1]
    # a raw Discord 'channel' is stored 'group' by the home's add_notify_sub, asked over the wire or on the home itself
    wire = {"platform": "discord", "chat_id": "c1", "chat_type": "channel", "delivery_mode": "notify+wake"}
    assert kbn.subscribe_chat(new_id, None, wire)
    hosts("b")
    assert kbn.subscribe_chat(task, None, {**wire, "chat_id": "c2"})
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, new_id).title == "typed on a"
        assert [(s["platform"], s["chat_id"], s["chat_type"]) for card in (new_id, task)
                for s in kbn.list_notify_subs(conn, card)] == [("discord", "c1", "group"), ("discord", "c2", "group")]
    # b gave the board on and a was not told: b's old copy is not an answer
    kco.write_pointer(hosts("b"), kco.Pointer(kco.AWAY, "c-host", "c", REMOTE_CMD, 2))
    hosts("a")
    assert "not forwarded again" in kco.run_slash("--board default list")


OPERATOR_FLAGS = ("--requires-unknown-ok", "--studio-pin-ok", "--retired-repo-ok")


def _cards(hosts, home: str) -> dict:
    hosts(home)
    with kbc.connect_closing() as conn:
        return {t.title: t for t in kb.list_tasks(conn)}


def test_a_chat_cannot_pass_operator_flags_through_the_boards_home(hosts, monkeypatch):
    from hermes_cli import kanban
    _a, task = _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    typed = {flag: f"--board default create 'chat {flag}' --assignee alpha {flag} why" for flag in OPERATOR_FLAGS}
    edits = {flag: f"--board default edit {task} --body changed {flag} why" for flag in OPERATOR_FLAGS}
    # a terminal on a: the operator's flags are the operator's
    assert "operator CLI flag" not in kco.run_slash("--board default create 'terminal' --assignee alpha --retired-repo-ok why")

    with monkeypatch.context() as gateway:      # its own context: undoing the fixture's would end the two hosts
        gateway.setattr(kb, "_process_is_gateway", lambda: True)        # a is the running gateway; b's process is not
        for flag in OPERATOR_FLAGS:
            for verb, rest in (("create", typed[flag]), ("edit", edits[flag])):
                assert f"kanban {verb}: {flag} is an operator CLI flag" in kco.run_slash(rest, chat_admin=False), rest
        made = kco.run_slash("--board default create 'from the chat' --assignee alpha", session_id="sess-a",
                             chat_admin=False)
    assert kco.away() is not None                                       # still a, with the board on b

    token = kanban.WEB_CHAT_SURFACE.set(True)                           # the browser web chat on a
    try:
        assert "kanban create: --retired-repo-ok is an operator CLI flag" in kco.run_slash(typed["--retired-repo-ok"])
        assert "kanban edit: --retired-repo-ok is an operator CLI flag" in kco.run_slash(edits["--retired-repo-ok"])
    finally:
        kanban.WEB_CHAT_SURFACE.reset(token)

    cards = _cards(hosts, "b")
    assert sorted(cards) == ["from the chat", "lives on b", "terminal"]      # nothing a chat sent with a flag was made
    assert cards["lives on b"].body != "changed"
    with kbc.connect_closing() as conn:
        minted = {title: next(e.payload["minted_by"]["class"] for e in kb.list_events(conn, cards[title].id)
                              if e.kind == "created") for title in ("from the chat", "terminal")}
    assert made.split()[1] == cards["from the chat"].id
    assert minted == {"from the chat": "gateway", "terminal": "hand"}


def test_the_boards_home_runs_no_slash_from_a_surface_it_does_not_know(hosts):
    _board_on_b_stale_copy_on_a(hosts)
    answer = kco.at_home("slash", kco.away(hosts("a")), rest="--board default create 'x' --assignee alpha", surface="tv")
    assert "is not known on the board's home" in answer and "x" not in _cards(hosts, "b")


# What the delivery loop decides with and only the board can say (gateway.kanban_watchers_notifier.board_facts).
_BOARD_FACTS = ("suppressed", "home_echo_ids", "close_gates", "wake_noise", "red_state", "red_keys", "ready_state")


def _notifier_deliveries(monkeypatch, claimed: dict) -> list:
    """What one tick claims; ``claimed`` becomes the subscription as the claim left it."""
    from types import SimpleNamespace
    from gateway.config import Platform
    from gateway import kanban_watchers  # noqa: F401 -- the loop's module takes the adapter lookup by name: before the patch
    from gateway import kanban_watchers_notifier as kwn
    monkeypatch.setattr(kwn, "_adapter_for_subscription", lambda *a, **k: object())
    runner = SimpleNamespace(adapters={Platform.DISCORD: object()}, _profile_adapters={}, config=None,
                             _owns_kanban_dispatcher_lock=lambda: True)
    got = kwn._notifier_collect(runner, kb, notifier_profile="default", gc_due=True, gc_retention_days=30)
    for d in got:
        claimed.update(d["sub"])
    return [(d["board"], d["sub"]["task_id"], d["sub"]["chat_id"], d["old_cursor"], d["cursor"],
             [(e.id, e.kind, e.payload) for e in d["events"]], d["task"],
             {key: d[key] for key in ("home", "self_event_ids", *_BOARD_FACTS)}) for d in got]


def test_the_notifier_claims_and_settles_on_the_boards_home(hosts, monkeypatch):
    from gateway import kanban_watchers_notifier as kwn
    from hermes_cli import kanban_db_notify as kbn
    _a, task = _board_on_b_stale_copy_on_a(hosts)
    with kbc.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=task, platform="discord", chat_id="c1", notifier_profile="default",
                           delivery_mode="notify+wake")
        waiting = kb.create_task(conn, title="waits for it", assignee="alpha", parents=[task])
        kb.complete_task(conn, task, summary="finished on b")
    key, sub = {"task_id": task, "platform": "discord", "chat_id": "c1", "thread_id": ""}, {}

    hosts("a")
    away = _notifier_deliveries(monkeypatch, sub)
    assert len(away) == 1 and away[0][5][-1][1] == "completed" and away[0][6].title == "lives on b"
    # read from the board on its home, not from the copy here: the card the close made ready rides the wake
    assert [kid["id"] for kid in away[0][7]["ready_state"][away[0][5][-1][0]]] == [waiting]
    assert _notifier_deliveries(monkeypatch, sub) == away                    # claimed on the home and not settled: again
    kwn.sub_op("default", "advance_notify_cursor", sub, new_cursor=away[0][4])
    assert _notifier_deliveries(monkeypatch, sub) == []                      # settled on the home: not claimed twice
    kwn.sub_op("default", "rewind_notify_cursor", key, claimed_cursor=away[0][4], old_cursor=away[0][3])
    hosts("b")
    assert _notifier_deliveries(monkeypatch, sub) == away                    # the home's own tick reads the same
    hosts("a")
    kwn.sub_op("default", "rewind_notify_cursor", sub, claimed_cursor=away[0][4], old_cursor=away[0][3])
    assert _notifier_deliveries(monkeypatch, sub) == away
    kwn.sub_op("default", "advance_notify_cursor", sub, new_cursor=away[0][4])
    with pytest.raises(ValueError):
        kwn.sub_op("default", "add_notify_sub", sub)
    hosts("b")
    with kbc.connect_closing() as conn:
        assert kbn.list_notify_subs(conn, task)[0]["last_event_id"] == away[0][4]


_SLEEP = __import__("asyncio").sleep


class _Chat:
    def __init__(self):
        self.sent, self.woken = [], []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append((chat_id, text))

    async def handle_message(self, event):
        self.woken.append(event.text)
        event._gateway_accepted = True


def _one_gateway_tick(monkeypatch, runner=None, chat=None) -> _Chat:
    """One tick of the gateway's own notifier loop on this computer; what its Discord adapter sent and woke. Pass the
    ``runner`` of an earlier tick (``chat.runner``) for the next tick of the same gateway process."""
    import asyncio
    from gateway.config import Platform
    from gateway.run import GatewayRunner
    chat = chat or _Chat()
    if runner is None:
        runner = GatewayRunner.__new__(GatewayRunner)
        runner._kanban_dispatcher_lock_handle = object()
    chat.runner = runner
    runner._running = True
    runner.adapters = {Platform.DISCORD: chat}

    async def sleep(delay):
        if delay != 5:                      # 5: the loop's wait for the adapters at start
            runner._running = False
        await _SLEEP(0)

    with monkeypatch.context() as tick:     # undone per tick: the next tick's stand-in must not call this one
        tick.setattr(asyncio, "sleep", sleep)
        asyncio.run(runner._kanban_notifier_watcher(interval=1))
    return chat


@pytest.mark.slow_test(180, reason="three ticks of the gateway loop, each several calls answered by the other home in "
                                   "a child process; 59 to 63 s measured on a pool host at load 240")
def test_the_running_gateway_tells_the_chat_about_a_card_worked_on_the_boards_home(hosts, monkeypatch):
    from hermes_cli import kanban_db_notify as kbn
    _board_on_b_stale_copy_on_a(hosts)
    with kbc.connect_closing() as conn:     # made on b after the board left a: a's copy has no such card
        task = kb.create_task(conn, title="made on b", assignee="alpha", session_id="sess-home")
        kbn.add_notify_sub(conn, task_id=task, platform="discord", chat_id="c1", chat_type="dm",
                           notifier_profile="default", delivery_mode="notify+wake")
        kb.claim_task(conn, task)
        assert kb.request_review(conn, task, summary="PR ready on b", expected_run_id=kb.get_task(conn, task).current_run_id)

    hosts("a")                              # the chat's adapter stayed on the computer the board left
    chat = _one_gateway_tick(monkeypatch)
    assert [to for to, _text in chat.sent] == ["c1"] and task in chat.sent[0][1]
    assert len(chat.woken) == 1 and task in chat.woken[0] and "PR ready on b" in chat.woken[0]
    again = _one_gateway_tick(monkeypatch)                              # settled on the home: not told twice
    assert (again.sent, again.woken) == ([], [])

    hosts("b")
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-home")                # the card's own home session closes it
    with kbc.connect_closing() as conn:
        kb.complete_task(conn, task, summary="finished on b")
    monkeypatch.delenv("HERMES_SESSION_ID")
    hosts("a")
    chat = _one_gateway_tick(monkeypatch)
    # the line posts; the wake is the home session's own echo, which only the board can say, and is withheld
    assert len(chat.sent) == 1 and "finished on b" in chat.sent[0][1] and chat.woken == []
    hosts("b")
    with kbc.connect_closing() as conn:
        receipts = [e.payload for e in kb.list_events(conn, task) if e.kind == "notify_suppressed"]
        assert [(r["kind"], r["reason"], r["path"]) for r in receipts] == [("completed", "own-session-echo", "notifier-wake")]
        assert kbn.list_notify_subs(conn, task) == []                   # a finished card's subscription ends there


# -- the line to the board's home fails (t_283965b0, from t_15b94012) ----------------------------------------------

def _review_handoff_on_b(hosts, title: str = "made on b") -> str:
    from hermes_cli import kanban_db_notify as kbn
    hosts("b")
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title=title, assignee="alpha", session_id="sess-home")
        kbn.add_notify_sub(conn, task_id=task, platform="discord", chat_id="c1", chat_type="dm",
                           notifier_profile="default", delivery_mode="notify+wake")
        kb.claim_task(conn, task)
        assert kb.request_review(conn, task, summary="PR ready on b", expected_run_id=kb.get_task(conn, task).current_run_id)
    return task


def _home_goes_quiet(monkeypatch, quiet, *, hangs: bool = False, late: list | None = None) -> None:
    """The line to the board's home drops the answer of every forwarded call ``quiet(reader, kwargs)`` is true for.
    The home still gets the call and runs it: what a broken connection after the request looks like from here.
    ``hangs``: the line stays open instead and the call runs into its time limit. ``late``: the home has not begun
    the call when the asker stops waiting; it is appended there and the test runs it when the home gets to it."""
    send = kco._send

    def lossy(pointer, serve, payload, **kw):
        if serve != "serve-reader" or not quiet(payload["reader"], payload["kwargs"]):
            return send(pointer, serve, payload, **kw)
        if late is not None:
            late.append(lambda: send(pointer, serve, payload, **kw))
            raise subprocess.TimeoutExpired(["ssh"], kw.get("timeout", kco.CALL_S))
        done = send(pointer, serve, payload, **kw)
        if hangs:
            raise subprocess.TimeoutExpired(done.args, kw.get("timeout", kco.CALL_S))
        return subprocess.CompletedProcess(done.args, 255, "", "connection closed")
    monkeypatch.setattr(kco, "_send", lossy)


def _reader(name: str):
    return lambda reader, _kwargs: reader == name


def _sent_to(chat: _Chat) -> list:
    return [to for to, _text in chat.sent]


_TICKS = pytest.mark.slow_test(240, reason="several ticks of the gateway loop, each a few calls answered by the "
                                           "other home in a child process")


@_TICKS
@pytest.mark.parametrize("hangs", [False, True])
@pytest.mark.parametrize("lost", ["notify-claim", "notify-facts"])
@pytest.mark.parametrize("restarted", [False, True])
def test_a_call_the_home_ran_and_did_not_answer_loses_no_claimed_event(hosts, monkeypatch, lost, hangs, restarted):
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    hosts("a")
    with monkeypatch.context() as line:
        _home_goes_quiet(line, _reader(lost), hangs=hangs)
        first = _one_gateway_tick(line)
    after = _one_gateway_tick(monkeypatch, None if restarted else first.runner)
    again = _one_gateway_tick(monkeypatch, after.runner)
    assert _sent_to(first) + _sent_to(after) == ["c1"] and task in (first.sent + after.sent)[0][1]
    assert len(first.woken + after.woken) == 1 and (again.sent, again.woken) == ([], [])


@_TICKS
@pytest.mark.parametrize("lands", ["before the next tick", "after the next tick settled"])
def test_a_claim_the_home_commits_after_the_asker_stopped_waiting_is_delivered_once(hosts, monkeypatch, lands):
    """Prism c4b2321ef1dc. The asker stops waiting after ``NOTIFY_S``; nothing stops the handler on the home. Its
    claim is one compare-and-set with the claim text (``kanban_db_notify._swap_claim``): it finds the row as the
    asker left it or changes nothing, and what it does take is an ``open_claim`` the next tick takes over."""
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    hosts("a")
    late: list = []
    with monkeypatch.context() as line:
        _home_goes_quiet(line, _reader("notify-claim"), late=late)
        first = _one_gateway_tick(line)
    assert (first.sent, first.woken) == ([], []) and len(late) == 1
    told = []
    if lands == "before the next tick":
        late.pop()()
    else:
        told.append(_one_gateway_tick(monkeypatch, first.runner))       # claimed anew, delivered, settled
        hosts("b")
        with kbc.connect_closing() as conn:                             # news behind the settled cursor
            kb.complete_task(conn, task, summary="finished on b")
        hosts("a")
        late.pop()()                                                    # the old claim takes the news and tells nobody
    told += [_one_gateway_tick(monkeypatch, first.runner) for _ in range(2)]
    lines = [text for chat in told for _to, text in chat.sent]
    assert len(lines) == (1 if lands == "before the next tick" else 2), lines
    assert "PR ready on b" in lines[0] and ("finished on b" in lines[-1]) == (len(lines) == 2)
    assert (told[-1].sent, told[-1].woken) == ([], [])


@_TICKS
@pytest.mark.parametrize("hangs", [False, True])
def test_one_unanswered_cursor_write_costs_the_tick_no_other_delivery(hosts, monkeypatch, hangs):
    from hermes_cli import kanban_db_notify as kbn
    _board_on_b_stale_copy_on_a(hosts)
    tasks = [_review_handoff_on_b(hosts, f"card {n}") for n in range(3)]
    hosts("a")
    with monkeypatch.context() as line:
        _home_goes_quiet(line, _reader("notify-sub-op"), hangs=hangs)
        chat = _one_gateway_tick(line)
    assert _sent_to(chat) == ["c1"] * 3 and all(any(task in text for _to, text in chat.sent) for task in tasks)
    again = _one_gateway_tick(monkeypatch, chat.runner)
    assert (again.sent, again.woken) == ([], [])
    hosts("b")
    with kbc.connect_closing() as conn:
        for task in tasks:
            sub = kbn.list_notify_subs(conn, task)[0]
            assert sub["open_claim"] is None
            assert kbn.unseen_events_for_sub(conn, task_id=task, platform="discord", chat_id="c1")[1] == []


_WILL_NOT_OPEN = pytest.mark.parametrize("fault", [
    sqlite3.OperationalError("unable to open database file"),
    kbc.KanbanDbCorruptError(Path("broken/kanban.db"), None, "integrity check failed")], ids=["unopenable", "corrupt"])


def _one_board_will_not_open(monkeypatch, fault: Exception) -> None:
    connect = kbc.connect

    def broken_board(*args, board=None, **kw):
        if board == "broken":
            raise fault
        return connect(*args, board=board, **kw)
    monkeypatch.setattr(kbc, "connect", broken_board)


@_WILL_NOT_OPEN
def test_one_board_that_will_not_open_does_not_cost_the_other_claims_their_answer(hosts, monkeypatch, fault):
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    key = {"task_id": task, "platform": "discord", "chat_id": "c1", "thread_id": None}
    _one_board_will_not_open(monkeypatch, fault)
    got = kwn.home_claim([{"board": "broken", **key}, {"board": "default", **key}])
    assert [(row["i"], [ev["kind"] for ev in row["events"]]) for row in got["rows"]] == [(1, ["review_requested"])]
    assert list(got["left_out"]) == ["broken"]                  # and the asker is told which board it was


@_WILL_NOT_OPEN
def test_one_board_that_will_not_open_does_not_stop_the_list_of_the_other_boards(hosts, monkeypatch, fault):
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    _one_board_will_not_open(monkeypatch, fault)
    monkeypatch.setattr(kwn, "_board_slugs_once", lambda _kb: iter(["broken", "default"]))
    listed = kwn.home_pending(["default"], True)
    assert [(item["board"], item["sub"]["task_id"]) for item in listed["items"]] == [("default", task)]
    assert list(listed["left_out"]) == ["broken"]


def _handoff_on_board(board: str) -> str:
    from hermes_cli import kanban_db_notify as kbn
    kb.create_board(board, name=board)
    with kbc.connect_closing(board=board) as conn:
        task = kb.create_task(conn, title=f"made on {board}", assignee="alpha")
        kbn.add_notify_sub(conn, task_id=task, platform="discord", chat_id="c1", notifier_profile="default")
        kb.claim_task(conn, task)
        assert kb.request_review(conn, task, summary="PR ready", expected_run_id=kb.get_task(conn, task).current_run_id)
    return task


def _claim_items(*placed) -> list:
    return [{"board": board, "task_id": task, "platform": "discord", "chat_id": "c1", "thread_id": None}
            for board, task in placed]


def _claims_tried(monkeypatch) -> list:
    """Every claim the home tries, as ``(card, ms that claim waits for the board's write lock per try)``."""
    from hermes_cli import kanban_db_notify as kbn
    tried, claim = [], kbn.claim_unseen_events_for_sub

    def recorded(conn, **kw):
        tried.append((kw["task_id"], conn.execute("PRAGMA busy_timeout").fetchone()[0]))
        return claim(conn, **kw)
    monkeypatch.setattr(kbn, "claim_unseen_events_for_sub", recorded)
    return tried


def test_a_corrupt_a_busy_and_an_unreadable_board_each_cost_their_own_notices_only(hosts, monkeypatch):
    from gateway import kanban_watchers_notifier as kwn
    monkeypatch.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "50")
    _board_on_b_stale_copy_on_a(hosts)
    healthy = _review_handoff_on_b(hosts)
    corrupt, garbled = _handoff_on_board("broken"), _handoff_on_board("garbled")
    busy_1, busy_2 = _handoff_on_board("busy"), _handoff_on_board("busy")
    with kbc.connect_closing(board="garbled") as conn:
        conn.execute("UPDATE kanban_notify_subs SET last_event_id = 'bad'")
    _one_board_will_not_open(monkeypatch, kbc.KanbanDbCorruptError(Path("broken/kanban.db"), None, "integrity check failed"))
    monkeypatch.setattr(kwn, "_board_slugs_once", lambda _kb: iter(["broken", "garbled", "busy", "default"]))
    tried = _claims_tried(monkeypatch)
    with contextlib.closing(kbc.connect(board="busy")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        listed = kwn.home_pending(["default"], True)["items"]
        claimed = kwn.home_claim(_claim_items(("broken", corrupt), ("garbled", garbled), ("busy", busy_1),
                                              ("busy", busy_2), ("default", healthy)))
        got = claimed["rows"]
        writer.execute("ROLLBACK")
    # a reader is not kept out by the writer: the busy board is listed, and it is its claim that waits
    assert sorted((item["board"], item["sub"]["task_id"]) for item in listed) == sorted(
        [("busy", busy_1), ("busy", busy_2), ("default", healthy)])
    assert [(row["i"], [ev["kind"] for ev in row["events"]]) for row in got] == [(4, ["review_requested"])]
    assert [task for task, _wait in tried] == [garbled, busy_1, healthy]       # the busy board is not waited for twice
    # a board that will not open or is held costs itself; a subscription that cannot be read costs that card only
    assert sorted(claimed["left_out"]) == ["broken", "busy", f"garbled: card {garbled}"]
    later = kwn.home_claim(_claim_items(("busy", busy_1), ("busy", busy_2)))["rows"]
    assert [row["i"] for row in later] == [0, 1]                               # the writer is done: nothing was lost


def test_a_claim_gives_up_on_a_boards_lock_before_the_asker_stops_waiting(hosts, monkeypatch):
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    tried = _claims_tried(monkeypatch)
    assert [row["i"] for row in kwn.home_claim(_claim_items(("default", task)))["rows"]] == [0]
    assert tried[0][1] * (kbc._BUSY_MAX_RETRIES + 1) < kco.NOTIFY_S * 1000


@_TICKS
@pytest.mark.parametrize("hangs", [False, True])
def test_a_home_that_stops_answering_is_reported_once_paged_once_and_named_when_it_is_back(
        hosts, monkeypatch, caplog, hangs):
    from gateway import kanban_home_link as khl
    _board_on_b_stale_copy_on_a(hosts)
    _review_handoff_on_b(hosts)
    hosts("a")
    pages: list = []
    monkeypatch.setattr(khl, "_page", lambda *page: pages.append(page))
    runner = None

    def said(level: int) -> list:
        return [r.getMessage() for r in caplog.records if "the board's home" in r.getMessage() and r.levelno >= level]
    with monkeypatch.context() as line, caplog.at_level(logging.DEBUG, logger="gateway.run"):
        _home_goes_quiet(line, lambda _reader, _kwargs: True, hangs=hangs)
        for _ in range(khl.MISSES_FAULT - 1):
            runner = _one_gateway_tick(line, runner).runner
        assert said(logging.WARNING) == [] and pages == []              # a blip is not a fault
        line.setattr(khl, "SILENT_PAGE_S", 0.0)
        runner = _one_gateway_tick(line, runner).runner
        runner = _one_gateway_tick(line, runner).runner
        assert len(said(logging.ERROR)) == 1, said(logging.ERROR)
        assert f"has not answered {khl.MISSES_FAULT} ticks in a row" in said(logging.ERROR)[0]
        wait_until(lambda: pages, what="the page for the silent home")
        assert [page[0] for page in pages] == ["b-host"]                # one page for one silence
    with caplog.at_level(logging.DEBUG, logger="gateway.run"):
        chat = _one_gateway_tick(monkeypatch, runner)
    assert _sent_to(chat) == ["c1"]                                     # nothing was lost over the silence
    assert f"answers again after {khl.MISSES_FAULT + 1} missed ticks" in said(logging.WARNING)[-1]


@_TICKS
def test_an_ssh_that_does_not_start_after_the_claim_loses_no_claimed_event(hosts, monkeypatch):
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    hosts("a")
    send = kco._send

    def no_handles(pointer, serve, payload, **kw):
        if serve == "serve-reader" and payload["reader"] == "notify-facts":
            raise OSError(24, "Too many open files")
        return send(pointer, serve, payload, **kw)
    with monkeypatch.context() as line:
        line.setattr(kco, "_send", no_handles)
        chat = _one_gateway_tick(line)
    assert _sent_to(chat) == ["c1"] and task in chat.sent[0][1] and len(chat.woken) == 1


class _Killed(BaseException):
    """The gateway process ends here."""


@_TICKS
def test_a_gateway_stopped_while_its_claim_is_out_delivers_it_after_the_restart(hosts, monkeypatch):
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    hosts("a")
    send = kco._send

    def killed_waiting(pointer, serve, payload, **kw):
        done = send(pointer, serve, payload, **kw)
        if serve == "serve-reader" and payload["reader"] == "notify-claim":
            raise _Killed()                             # the home ran the claim; nobody is left to read the answer
        return done
    with monkeypatch.context() as line, pytest.raises(_Killed):
        line.setattr(kco, "_send", killed_waiting)
        _one_gateway_tick(line)
    restarted = _one_gateway_tick(monkeypatch)
    assert _sent_to(restarted) == ["c1"] and task in restarted.sent[0][1] and len(restarted.woken) == 1
    again = _one_gateway_tick(monkeypatch, restarted.runner)
    assert (again.sent, again.woken) == ([], [])


@_TICKS
def test_an_unsubscribe_the_home_runs_late_leaves_a_subscription_made_since(hosts, monkeypatch):
    """Prism 86ec545d9f68. The unsubscribe that ends an archived card's batch names the subscription it was made
    for; run after the chat subscribed again, it finds another one and deletes nothing."""
    from hermes_cli import kanban_db_notify as kbn
    _board_on_b_stale_copy_on_a(hosts)
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="archived on b", assignee="alpha")
        sub = {"task_id": task, "platform": "discord", "chat_id": "c1", "chat_type": "dm",
               "notifier_profile": "default", "delivery_mode": "notify"}
        kbn.add_notify_sub(conn, **sub)
        assert kb.archive_task(conn, task)
    hosts("a")
    late: list = []
    with monkeypatch.context() as line:
        _home_goes_quiet(line, lambda reader, kwargs: reader == "notify-sub-op" and kwargs["op"] == "remove_notify_sub",
                         late=late)
        _one_gateway_tick(line)
    assert len(late) == 1                               # asked, and not begun on the home when the asker gave up
    hosts("b")
    with kbc.connect_closing() as conn:
        made = kbn.list_notify_subs(conn, task)[0]["created_at"]
        assert kbn.remove_notify_sub(conn, task_id=task, platform="discord", chat_id="c1")     # the chat left,
        kbn.add_notify_sub(conn, **sub)                                                        # and came back,
        conn.execute("UPDATE kanban_notify_subs SET created_at = ? WHERE task_id = ?", (made, task))    # that second
        conn.commit()
    hosts("a")
    late.pop()()
    hosts("b")
    with kbc.connect_closing() as conn:
        assert [s["chat_id"] for s in kbn.list_notify_subs(conn, task)] == ["c1"]


def test_a_parked_wake_is_not_dropped_on_the_word_of_the_copy_the_board_left(hosts):
    from gateway import kanban_wake_defer as kwd
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)                  # made after the board left a: a's copy has no such card
    hosts("a")
    assert kwd._read_drop_reason(kb, {"task_id": task, "board": None, "kinds": ["review_requested"]}) is None


def _closed_by_its_own_home_session(hosts, monkeypatch, task: str) -> None:
    hosts("b")
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-home")
    with kbc.connect_closing() as conn:
        kb.complete_task(conn, task, summary="finished on b")
    monkeypatch.delenv("HERMES_SESSION_ID")
    hosts("a")


@_TICKS
@pytest.mark.parametrize("facts", ["answered", "unanswered"])
def test_a_close_by_the_cards_own_chat_on_the_boards_home_still_wakes_it_for_the_children_made_ready(
        hosts, monkeypatch, facts):
    """And, when the board's home did not say what the close made ready, in any case (Prism 3e5bdaaec2b0)."""
    from gateway import kanban_watchers as kw
    task = _review_handoff_on_b(_board_on_b_stale_copy_on_a(hosts) and hosts)
    with kbc.connect_closing() as conn:
        child = kb.create_task(conn, title="waits for it", assignee="alpha", parents=[task])
    hosts("a")
    # this gateway's session store says: sess-home is the session of chat c1
    monkeypatch.setattr(kw, "self_caused_event_ids", lambda _sub, events, origin_of=None: {
        ev.id for ev in events if ev.actor_session_id == "sess-home"})
    _one_gateway_tick(monkeypatch)                                      # the handoff: told and settled
    _closed_by_its_own_home_session(hosts, monkeypatch, task)
    with monkeypatch.context() as line:
        if facts == "unanswered":
            _home_goes_quiet(line, _reader("notify-facts"), hangs=True)
        chat = _one_gateway_tick(line)
    assert len(chat.woken) == 1 and (child if facts == "answered" else task) in chat.woken[0], (chat.sent, chat.woken)


def _a_live_alerts_home(monkeypatch) -> list:
    """This gateway's session store says: sess-home is a live session whose chat is #alerts. What it was woken with."""
    from types import SimpleNamespace
    from gateway import kanban_alerts_home as alh
    woken: list = []

    async def wake_home(_runner, _entry, text, **_kw):
        woken.append(text)
    monkeypatch.setattr(alh, "live_alerts_home", lambda _store, sid, _read, **_kw: SimpleNamespace(session_id=sid) if sid else None)
    monkeypatch.setattr(alh, "wake_home", wake_home)
    return woken


@_TICKS
@pytest.mark.parametrize("facts", ["answered", "unanswered"])
def test_a_close_by_a_live_alerts_home_on_the_boards_home_still_wakes_it(hosts, monkeypatch, facts):
    """For the children its close made ready; and, when the board's home did not say what the close made ready, in
    any case: a wake too many, never one too few."""
    task = _review_handoff_on_b(_board_on_b_stale_copy_on_a(hosts) and hosts)
    with kbc.connect_closing() as conn:
        child = kb.create_task(conn, title="waits for it", assignee="alpha", parents=[task])
    hosts("a")
    woken = _a_live_alerts_home(monkeypatch)
    _one_gateway_tick(monkeypatch)                                      # the handoff
    del woken[:]
    _closed_by_its_own_home_session(hosts, monkeypatch, task)
    with monkeypatch.context() as line:
        if facts == "unanswered":
            _home_goes_quiet(line, _reader("notify-facts"), hangs=True)
        chat = _one_gateway_tick(line)
    assert len(woken) == 1 and (child if facts == "answered" else task) in woken[0], (chat.sent, chat.woken, woken)


class _ChatWithFiles(_Chat):
    def __init__(self):
        super().__init__()
        self.files = []

    @staticmethod
    def extract_local_files(text):
        from gateway.platforms.base import BasePlatformAdapter
        return BasePlatformAdapter.extract_local_files(text)

    async def send_document(self, chat_id, file_path, metadata=None):
        self.files.append(Path(file_path).read_text())


@_TICKS
@pytest.mark.parametrize("board_on", ["b", "a"])
def test_a_file_at_a_handoffs_path_on_this_computer_is_not_sent_for_the_file_on_the_boards_home(
        hosts, tmp_path, monkeypatch, board_on):
    from gateway.platforms import base
    from hermes_cli import kanban_db_notify as kbn
    report = tmp_path / "report.csv"                    # one path, as on two computers: here it holds a's file
    report.write_text("a's own figures")
    monkeypatch.setattr(base, "validate_media_delivery_path", lambda raw, **_kw: raw)
    if board_on == "b":
        _board_on_b_stale_copy_on_a(hosts)
    hosts(board_on)
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="the report", assignee="alpha")
        kbn.add_notify_sub(conn, task_id=task, platform="discord", chat_id="c1", chat_type="dm",
                           notifier_profile="default", delivery_mode="notify")
        kb.complete_task(conn, task, summary=f"b's figures are in {report}")
    hosts("a")
    chat = _one_gateway_tick(monkeypatch, chat=_ChatWithFiles())
    assert _sent_to(chat) == ["c1"] and task in chat.sent[0][1]
    assert chat.files == ([] if board_on == "b" else ["a's own figures"])   # at home the path is this computer's



def _dashboard(plugin_file: Path) -> tuple:
    """The kanban dashboard plugin loaded from ``plugin_file`` and a signed-in client of its router."""
    import importlib.util
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    spec = importlib.util.spec_from_file_location("kanban_dashboard_under_test", plugin_file)
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    app = FastAPI()

    @app.middleware("http")
    async def signed_in(request, call_next):        # what the dashboard's auth middleware leaves on the request
        request.state.session = SimpleNamespace(provider="oidc", display_name="Ada", user_id="ada@example.org")
        return await call_next(request)
    app.include_router(plugin.router, prefix="/api/plugins/kanban")
    return plugin, TestClient(app)


@pytest.mark.parametrize("bundled", [True, False])
def test_the_dashboard_loads_from_a_plugins_directory_outside_the_project(hosts, tmp_path, monkeypatch, bundled):
    """A packaged install keeps bundled plugins outside the project root (HERMES_BUNDLED_PLUGINS). With the board
    here every route answers wherever the plugin file lies; a file the loader's directory does not hold is only
    refused the forwarding, with the reason."""
    store = tmp_path / "store" / "plugins"
    shutil.copytree(REPO / "plugins" / "kanban", store / "kanban")
    if bundled:
        monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(store))
    _a, task = _board_on_b_stale_copy_on_a(hosts)
    plugin, client = _dashboard(store / "kanban" / "dashboard" / "plugin_api.py")
    assert {type(r).__name__ for r in plugin.router.routes if hasattr(r, "methods")} == {"BoardRoute"}
    for path in ("board?board=default", f"tasks/{task}?board=default", "boards", "config"):
        assert client.get(f"/api/plugins/kanban/{path}").status_code == 200, path
    hosts("a")
    asked = client.get(f"/api/plugins/kanban/tasks/{task}?board=default")
    if bundled:
        assert asked.status_code == 200 and asked.json()["task"]["title"] == "lives on b"
    else:
        assert asked.status_code == 503 and "is not below the bundled plugins directory" in asked.json()["detail"]
    assert client.get("/api/plugins/kanban/config").status_code == 200


def test_the_dashboard_shows_and_writes_the_board_on_its_home(hosts, tmp_path):
    plugin, client = _dashboard(REPO / "plugins" / "kanban" / "dashboard" / "plugin_api.py")
    _a, task = _board_on_b_stale_copy_on_a(hosts)

    def read() -> dict:
        board = client.get("/api/plugins/kanban/board?board=default").json()
        card = client.get(f"/api/plugins/kanban/tasks/{task}?board=default").json()
        card["task"].pop("age")         # seconds since the card was made: a clock, not the board
        return {"titles": sorted(t["title"] for col in board["columns"] for t in col["tasks"]),
                "card": card, "missing": client.get("/api/plugins/kanban/tasks/t_nope?board=default").status_code,
                "events": plugin.board_events("default", 0)}
    kb.create_board("imported", name="Imported")
    at_home = read()
    assert at_home["titles"] == ["lives on b"] and at_home["missing"] == 404
    hosts("a")
    assert read() == at_home
    assert client.get("/api/plugins/kanban/config").status_code == 200           # about this computer: answered here
    tail = plugin._EventTail("default")              # a stream opened before the board moved holds the copy here
    tail._conn = sqlite3.connect(kb.kanban_db_path())
    tail._conn.row_factory = sqlite3.Row
    assert list(tail._fetch(0)) == at_home["events"] and tail._conn is None
    # a board whose slug begins like a path of this computer ("/boards/import") is still a board: asked at its home
    assert client.patch("/api/plugins/kanban/boards/imported", json={"name": "renamed on a"}).status_code == 200
    # an export writes its archive where it runs: neither this computer (no board) nor its home (not the asker's disk)
    there = tmp_path / "picked-on-a.tar.gz"
    refused = client.post("/api/plugins/kanban/boards/default/export", json={"output": str(there)})
    assert refused.status_code == 409 and "is not sent there" in refused.json()["detail"] and not there.exists()
    named_import = client.post("/api/plugins/kanban/boards/import/export", json={"output": str(there)})
    assert named_import.status_code == 409 and not there.exists()       # a board named "import" is no exception
    said = client.post(f"/api/plugins/kanban/tasks/{task}/comments?board=default", json={"body": "typed on a"})
    assert said.status_code == 200, said.text
    sent = client.post(f"/api/plugins/kanban/tasks/{task}/attachments?board=default", files={"file": ("n.bin", b"\x00bytes")})
    assert sent.status_code == 200, sent.text
    assert client.get(f"/api/plugins/kanban/attachments/{sent.json()['attachment']['id']}?board=default").content == b"\x00bytes"
    hosts("b")
    with kbc.connect_closing() as conn:
        assert [(c.author, c.body) for c in kb.list_comments(conn, task)] == [("Ada", "typed on a")]
    assert kb.read_board_metadata("imported")["name"] == "renamed on a"


def test_the_event_stream_asks_the_boards_home_which_boards_are_live(hosts, monkeypatch):
    """Prism f48d78eb5129: the socket checked a named board against the copy the board left behind, so it closed a
    board made on the home after the move as a stale tab (1008: the page stops), and let one removed there through."""
    from starlette.websockets import WebSocketDisconnect
    plugin, client = _dashboard(REPO / "plugins" / "kanban" / "dashboard" / "plugin_api.py")
    monkeypatch.setattr(plugin, "_ws_upgrade_authorized", lambda ws: True)
    monkeypatch.setattr(plugin, "_AWAY_POLL_SECONDS", 0.05)
    a = hosts("a")
    kb.create_board("left-behind", name="Only in the copy on a")
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", "b", REMOTE_CMD, 1))
    hosts("b")
    kb.create_board("made-after", name="Made on b after the move")
    with kbc.connect_closing(board="made-after") as conn:
        task = kb.create_task(conn, title="on the new board", assignee="alpha")
    live = {slug: plugin._ws_board_live(slug) for slug in ("made-after", "left-behind", "default")}
    assert live == {"made-after": "made-after", "left-behind": None, "default": "default"}

    def closed(slug: str) -> int:
        with pytest.raises(WebSocketDisconnect) as gone, client.websocket_connect(
                f"/api/plugins/kanban/events?board={slug}&since=0") as ws:
            ws.receive_json()
        return gone.value.code
    hosts("a")
    assert {slug: plugin._ws_board_live(slug) for slug in live} == live     # the home's answer, not the copy's
    with client.websocket_connect("/api/plugins/kanban/events?board=made-after&since=0") as ws:
        assert task in {e["task_id"] for e in ws.receive_json()["events"]}
    assert closed("left-behind") == 1008
    assert not (a / "kanban" / "boards" / "made-after").exists()            # asked, never made here
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", "b", "false", 1))      # a home that does not answer
    assert closed("made-after") == 1013                                     # no answer: the page tries again


def test_a_home_the_board_moved_to_starts_no_card_on_itself(hosts, monkeypatch):
    import socket
    a = hosts("a")
    task = _card_with_file()
    monkeypatch.setattr(kbd, "_system_memory_sample", dict, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    spawned = []

    def tick():
        with kbc.connect_closing() as conn:
            return kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False,
                                     spawn_fn=lambda t, workspace, **_kw: spawned.append(t.id) or os.getpid())
    kco.write_pointer(a, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    assert "the-studio" in kco.guest_home(a)
    with kbc.connect_closing() as conn:     # a directory of the first home: never made here, empty, and started in
        folder = kb.create_task(conn, title="in a project", assignee="alpha", workspace_kind="dir",
                                workspace_path=str(a / "project-on-the-studio"))
    waits = tick().placement_waits
    assert {task, folder} <= set(waits) and spawned == []       # no pool file here: nowhere to run, so they wait
    assert not (a / "project-on-the-studio").exists()
    with kbc.connect_closing() as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (folder,))
        conn.commit()
    kco.write_pointer(a, kco.Pointer(kco.HERE, socket.gethostname(), epoch=2, origin=socket.gethostname()))
    tick()
    assert spawned == [task]                       # back on the computer it started on: as before


def test_a_linux_homes_shared_skills_path_maps_to_the_pool_hosts_mirror():
    from hermes_cli.kanban_loop_stub import _portable
    mirror = "${HOME}/.hermes-worker/skills-shared"
    assert _portable({"skills": {"external_dirs": ["/home/ace/.hermes/skills-shared", "/Users/x/.hermes/skills-shared/a"]}}) == {
        "skills": {"external_dirs": [mirror, mirror + "/a"]}}


# -- what a live move needs beyond the copy (t_6701f86d) -----------------------------------------------------------

def _pool_of_one(root: Path, key: Path) -> None:
    (root / "fleet").mkdir()
    (root / "fleet" / "fleet-roles.json").write_text(json.dumps(
        {"schema": 1, "hosts": {"h1": {"roles": {"kanban-worker": {}}, "state": "active"}}}))
    (root / "fleet" / "kanban-pool.json").write_text(json.dumps(
        {"schema": 1, "ssh_user": "ace", "ssh_identity": str(key), "capacity_pct": 0.8, "priority": ["h1"],
         "profiles": ["alpha"], "hosts": {"h1": {"enabled": True, "absence": "optional"}}}))


@needs_rsync
def test_a_computer_that_cannot_be_the_boards_home_is_refused_before_the_board_stops(hosts, tmp_path, monkeypatch):
    a = hosts("a")
    task = _card_with_file()
    fit = kco.fit(a)
    assert fit["problems"] == [] and fit["journal_mode"] == "wal" and fit["pool_hosts"] == 0
    key = tmp_path / "worker-key"
    _pool_of_one(a, key)
    assert "is not readable here" in kco.fit(a)["problems"][0]
    key.write_text("key")
    assert "no pool host answers" in kco.fit(a)["problems"][0]
    (Path(os.environ["FAKE_SSH_HOSTS"]) / "ace@h1").write_text(str(a))
    monkeypatch.setenv("FLEET_WORKER_SESSION", "1")         # what the worker key's forced command sets on a pool host
    fit = kco.fit(a)
    assert fit["problems"] == [] and fit["pool_host_that_answered"] == "h1"
    # a home whose dispatcher has the pool switched off, or refuses it, would take the board and start nothing
    old = {"host": "a-host", "commit": fit["commit"], "pool_hosts": 1}
    for setting, said in (("worker_pool: {enabled: false}", "kanban.worker_pool.enabled is false"),
                          ("worker_hosts: [h9]", "kanban.worker_hosts is set")):
        (a / "config.yaml").write_text(f"kanban:\n  {setting}\n")
        with pytest.raises(kco.MoveRefused, match=f"nothing was changed.*{said}"):
            kco._refuse_unfit(old, kco.fit(a))
    (a / "config.yaml").unlink()
    kco._refuse_unfit(old, {**kco.fit(a), "guest_off": ""})     # where its placements are booked: test_kanban_home_files
    # the move asks both ends: b has no pool file, so the cards a places on h1 would wait there for ever
    with pytest.raises(kco.MoveRefused, match="not fit to be the board's home; nothing was changed.*name none there"):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, stop_cmd="false"))     # refused before the stop command
    assert kco.read_pointer(a).state == kco.HERE and not kco._reservation(a).exists()
    assert not (tmp_path / "b" / "kanban.db").exists() and not list((tmp_path / "b" / "kanban" / kco.STAGING).glob("in-*"))
    with kbc.connect_closing() as conn:
        kb.add_comment(conn, task, "op", "still written here")
    old = {"host": "a-host", "commit": "1" * 40, "pool_hosts": 0}
    with pytest.raises(kco.MoveRefused, match="WAL-reset; it runs commit 2222"):
        kco._refuse_unfit(old, {"host": "b-host", "commit": "2" * 40, "pool_hosts": 0, "problems": ["WAL-reset"]})
    kco._refuse_unfit(old, {**old, "problems": []})


def test_a_drained_worker_host_is_no_capacity_for_a_moved_board(hosts, tmp_path, monkeypatch):
    """Prism 9a68b1914c71: it answers its key, and the dispatcher gives it no card."""
    a, key = hosts("a"), tmp_path / "worker-key"
    _pool_of_one(a, key)
    key.write_text("key")
    (Path(os.environ["FAKE_SSH_HOSTS"]) / "ace@h1").write_text(str(a))
    monkeypatch.setenv("FLEET_WORKER_SESSION", "1")         # h1 answers, drained or not
    state = a / "state" / "fleet-roles-runtime.json"
    state.parent.mkdir(exist_ok=True)

    def fit(word):
        state.write_text(json.dumps({"schema": 1, "mirror": False, "hosts": {"h1": {"state": word}}}))
        return kco.fit(a)

    asked = fit("draining")
    old = {**asked, "host": "a-host", "guest_off": ""}
    with pytest.raises(kco.MoveRefused, match="no worker host there takes cards: h1 is draining"):
        kco._refuse_unfit(old, {**asked, "host": "b-host"})
    kco._refuse_unfit(old, {**asked, "host": "b-host"}, "b-host")       # back to the first home: it starts its own cards
    assert asked["pool_host_that_answered"] == "" and asked["problems"] == []
    asked = fit("active")
    assert asked["pool_host_that_answered"] == "h1" and "takes cards" not in asked["guest_off"]


@needs_rsync
def test_the_board_comes_back_only_with_a_route_for_the_home_it_leaves(hosts):
    a = hosts("a")
    task = _card_with_file()
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    with pytest.raises(kco.MoveRefused, match="needs --reach"):
        kco.move(kco.MovePlan(to="here"))
    assert kco.read_pointer(a).state == kco.AWAY and kco.read_pointer(hosts("b")).state == kco.HERE
    hosts("a")
    kco.move(kco.MovePlan(to="here", reach="a", remote_cmd=REMOTE_CMD))
    b = hosts("b")
    assert kco.read_pointer(b).ssh == "a" and _cli("show", task, "--json").returncode == 0      # b's calls reach a
    hosts("a")
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    kco.move(kco.MovePlan(to="here", no_route=True))
    assert kco.read_pointer(b).state == kco.AWAY and kco.read_pointer(b).ssh == ""


def test_a_home_that_died_between_its_receipt_and_its_pointer_still_answers_taken(hosts, monkeypatch):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="one")
    b = hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / "attachments")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-one" / "db")
    write = kco.write_pointer

    def dies_before_here(root, pointer):
        if pointer.state == kco.HERE:
            raise KeyboardInterrupt
        return write(root, pointer)
    with monkeypatch.context() as patched:
        patched.setattr(kco, "write_pointer", dies_before_here)
        with pytest.raises(KeyboardInterrupt):
            kco.unpack(b, "one")
    assert kco.read_pointer(b).state == kco.MOVING              # it wrote nothing as the board's home yet
    assert kco.settle(b, "one") == {"taken": True, "epoch": 1, "dbs": {}}
    assert kco.read_pointer(b).state == kco.HERE
    kco.pack(b, final=True, token="two", to_home="c-host")
    kco.asking(b, "two")
    kco.point(b, state=kco.AWAY, home="c-host", epoch=2, token="two")
    assert kco.settle(b, "one")["taken"] is True                # also after the board moved on


def test_a_home_the_earlier_unpack_took_without_a_receipt_still_answers_taken(hosts):
    # Before the receipt file, unpack wrote the HERE pointer of its move first. A home left in that state is
    # writable; a "not taken" would put the board back on the old home as well (Prism 00ab714125ea).
    b = hosts("b")
    kco.write_pointer(b, kco.Pointer(kco.HERE, "b-host", "", "", 3, 1, "one"))
    assert not kco._accepted(b).exists()
    assert kco.settle(b, "one") == {"taken": True, "epoch": 3, "dbs": {}}
    assert kco.settle(b, "another") == {"taken": False} and kco.settle(b, "") == {"taken": False}
    assert kco.read_pointer(b).state == kco.HERE


@needs_rsync
def test_history_without_a_board_is_not_written_over_and_a_stopped_dispatcher_is_named(hosts, tmp_path):
    b = hosts("b")
    (b / "kanban-archive.db").write_bytes(b"history of cards deleted here")
    assert kco.own_boards(b) == ["kanban-archive.db (history without a board)"]
    a = hosts("a")
    task = _card_with_file()
    with pytest.raises(kco.MoveRefused, match="board of its own"):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert (b / "kanban-archive.db").read_bytes() == b"history of cards deleted here"
    (b / "kanban-archive.db").unlink()
    with kbc.connect_closing() as conn:
        kb.claim_task(conn, task, claimer="other-host:1")
    stopped = tmp_path / "dispatcher-stopped"
    with pytest.raises(kco.MoveRefused, match=f"{task}.*had already run on .*: its dispatcher is stopped"):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, stop_cmd=f"touch {stopped}"))
    assert stopped.exists() and kco.read_pointer(a).state == kco.HERE


def test_no_board_is_chosen_by_the_callers_environment_so_none_is_carried(hosts, monkeypatch):
    """A forwarded call's board is its ``--board`` or its card id, both in the call; a database pin is refused."""
    hosts("a")
    kb.create_board("team", name="Team")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "team")
    assert kb.get_current_board() == kb.DEFAULT_BOARD
