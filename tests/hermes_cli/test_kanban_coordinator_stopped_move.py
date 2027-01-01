"""A board move that stopped, was refused, or brings a board back: what Prism found on hermes-agent#2620
(``hermes_cli.kanban_coordinator``, t_91a5a276). The two homes and their ``ssh`` are test_kanban_coordinator's."""
from __future__ import annotations

import json
import os
import shutil
import socket
from pathlib import Path

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

from tests.hermes_cli import test_kanban_coordinator as _moves
from tests.hermes_cli.test_kanban_coordinator import REMOTE_CMD, _card_with_file, _given

hosts = _moves.hosts        # the fixture: two kanban homes and an `ssh` between them

pytestmark = pytest.mark.platforms("posix")


def test_a_first_home_that_died_between_its_receipt_and_its_pointer_writes_again_after_settle(hosts, monkeypatch):
    """Prism c2e2744cab25: the board comes back to a home that once gave it. Settle wrote `here` beside the record
    of that older move, and the home that has the board refused every write."""
    a = hosts("a")
    task = _card_with_file()
    b = hosts("b")
    _given(a, b, "out", hosts)
    kco.point(a, state=kco.AWAY, home=socket.gethostname(), epoch=1, token="out")
    assert kco.status(a)["gave"]["taken"]
    hosts("b")
    kco.pack(b, final=True, token="back", to_home="a-host")
    hosts("a")
    shutil.copytree(b / "kanban" / kco.STAGING / "out", a / "kanban" / kco.STAGING / "in-back" / "db")
    unlink = Path.unlink

    def dies_at_the_record(path, *args, **kw):
        if path.name == kco.RECORD:
            raise KeyboardInterrupt
        return unlink(path, *args, **kw)
    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", dies_at_the_record)
        with pytest.raises(KeyboardInterrupt):
            kco.unpack(a, "back")
    assert kco.settle(a, "back")["taken"] is True
    assert kco.read_pointer(a).state == kco.HERE
    with kbc.connect_closing() as conn:
        kb.add_comment(conn, task, "home", "written on the home that has the board")


def test_the_board_is_taken_with_the_files_stamped_when_they_were_staged(hosts):
    """Prism 5436fe97f4ec, the move's side: the stamp is the staging time, not the time of the take."""
    from hermes_cli import kanban_home_files as khf
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="tok")
    b = hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / "attachments")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-tok" / "db")
    khf.stage(b, "tok", {"from": "a-host", "digests": {}, "content": {}})
    staged_at = khf.staged_path(b, "tok").stat().st_mtime - 3600
    os.utime(khf.staged_path(b, "tok"), (staged_at, staged_at))
    kco.unpack(b, "tok")
    assert khf.read_stamp(b)["at"] == staged_at


def test_a_refused_start_first_move_from_a_board_that_moved_before_leaves_the_other_computer_as_it_was(
        hosts, monkeypatch):
    """Prism e4eec86895fb: the pointer `--start-first` set on the new home carries the old home's epoch, and setting
    it back at the new home's own older epoch was refused: that computer stayed `away`."""
    a = hosts("a")
    _card_with_file()
    kco.write_pointer(a, kco.Pointer(kco.HERE, socket.gethostname(), epoch=3))
    b = hosts("b")
    hosts("a")
    monkeypatch.setattr(kco, "START_WAIT_S", 0)
    with pytest.raises(kco.MoveRefused, match="no dispatcher there said") as refused:
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, start_first=True, start_cmd="true"))
    assert not isinstance(refused.value, kco.MoveUnsettled)
    assert kco._pointer_file(b).state == kco.HERE and kco.read_pointer(a).state == kco.HERE


def test_recover_does_not_take_the_no_of_a_computer_that_is_not_the_new_home(hosts):
    """Prism 8995e659a548: a move that planned no route is ended with a typed `--ssh`. A third computer's no
    opened the old home again while the new one had the board."""
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="tok", to_home="b-host")
    kco.asking(a, "tok")
    c = hosts("c")
    hosts("a")
    with pytest.raises(kco.MoveRefused, match="does not reach the board's new home b-host"):
        kco.recover(a, ssh="c", remote_cmd=REMOTE_CMD)
    assert kco._pointer_file(a).state == kco.MOVING and not kco._refused(c).exists()


def test_recover_does_not_take_the_no_of_another_kanban_home_on_the_new_homes_computer(hosts):
    """Prism 8995e659a548, second round: the typed route reached the right computer and another kanban home on it
    (another login, another --remote-cmd), which had never seen the move and said no."""
    a = hosts("a")
    _card_with_file()
    b = hosts("b")
    hosts("a")
    kco.pack(a, final=True, token="tok", to_home=socket.gethostname(), route={"to_root": str(b)})
    kco.asking(a, "tok")
    c = hosts("c")
    hosts("a")
    with pytest.raises(kco.MoveRefused, match="gave the board to"):
        kco.recover(a, ssh="c", remote_cmd=REMOTE_CMD)
    assert kco._pointer_file(a).state == kco.MOVING and not kco._refused(c).exists()
    assert kco.recover(a, ssh="b", remote_cmd=REMOTE_CMD) == {
        "move": "tok", "taken": False, "home": socket.gethostname(), "repointed": []}


@_moves.needs_rsync
def test_a_move_records_which_kanban_home_on_the_new_computer_it_gave_the_board_to(hosts):
    a = hosts("a")
    _card_with_file()
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    b = hosts("b")
    assert kco.status(a)["gave"]["to_root"] == kco.status(b)["root"]


# -- the second reader's round (F1 to F3, R1, the profile secrets) ------------------------------------------------

def test_recover_checks_the_route_the_move_stored_as_it_checks_a_typed_one(hosts):
    """Reader F1: nothing typed, and the ssh name the move stored now ends on another kanban home of the new
    home's computer. Its no opened the old home beside the one that has the board."""
    a = hosts("a")
    _card_with_file()
    b = hosts("b")
    hosts("a")
    kco.pack(a, final=True, token="tok", to_home=socket.gethostname(),
             route={"to_root": str(b.resolve()), "ssh": "c", "remote_cmd": REMOTE_CMD})
    kco.asking(a, "tok")
    c = hosts("c")
    hosts("a")
    for ask in (lambda: kco.recover(a), lambda: kco.point(a, state=kco.HERE, home="a", token="tok")):
        with pytest.raises(kco.MoveRefused, match="gave the board to"):
            ask()
    assert kco._pointer_file(a).state == kco.MOVING and not kco._refused(c).exists()


def test_a_home_is_named_by_its_resolved_root(hosts, monkeypatch):
    """Prism cda5f3596238: `recover` tells the kanban homes of one computer apart by the root `status` prints, so
    that is the directory itself, whatever path the login names it by."""
    a = hosts("a")
    (a.parent / "link").symlink_to(a)
    monkeypatch.setenv("HERMES_HOME", str(a.parent / "link"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(a.parent / "link"))
    assert kco.status(kco._home())["root"] == str(a.resolve())


def test_a_refused_second_move_leaves_the_running_moves_own_file(hosts):
    """Reader F2: a second move typed on the same computer wrote over mover.json, the only place that holds the
    running move's --also, and deleted it when it was refused."""
    a = hosts("a")
    _card_with_file()
    mover = a / "kanban" / kco.STAGING / kco.MOVER
    mover.parent.mkdir(parents=True)
    mover.write_text(json.dumps({"token": "first", "also": ["studio"]}))
    with pytest.raises(kco.MoveRefused, match="is not concluded"):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert json.loads(mover.read_text()) == {"token": "first", "also": ["studio"]}
    assert kco.read_pointer(a).state == kco.HERE and not kco._reservation(a).exists()


@pytest.mark.parametrize("typed_here", (True, False))
def test_recover_removes_the_reservation_of_a_move_that_died_before_this_home_recorded_it(hosts, typed_here):
    """Reader F3a: killed between `reserved` and move.json. Every later move was refused and named `recover`,
    which left the file where it was."""
    a = hosts("a")
    _card_with_file()
    kco._reserve(a, "dead")
    if typed_here:
        (a / "kanban" / kco.STAGING / kco.MOVER).write_text(json.dumps(
            {"token": "dead", "to": "b-host", "mover": {}, "new": {"ssh": "b", "remote_cmd": REMOTE_CMD}}))
    with pytest.raises(kco.MoveRefused, match=f"`{kco.RECOVER}` on {socket.gethostname()}"):
        kco.pack(a, final=False, token="next")
    assert kco.recover(a)["taken"] is False
    assert not kco._reservation(a).exists() and "move" not in kco.status(a)
    kco.pack(a, final=False, token="next")


def test_recover_finishes_an_old_home_that_died_between_its_pointer_and_its_record(hosts, monkeypatch):
    """Reader F3b: the pointer said away, the record did not say taken, `reserved` was still there. `recover`
    answered rc 0 each time and changed nothing; `status` kept asking for it."""
    a = hosts("a")
    _card_with_file()
    b = hosts("b")
    hosts("a")
    kco.pack(a, final=True, token="tok", to_home=socket.gethostname(),
             route={"to_root": str(b.resolve()), "ssh": "b", "remote_cmd": REMOTE_CMD})
    kco.asking(a, "tok")
    hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / kco.STAGING / "in-tok" / "attachments")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-tok" / "db")
    kco.unpack(b, "tok")
    hosts("a")
    kco.write_pointer(a, kco.Pointer(kco.AWAY, socket.gethostname(), "b", REMOTE_CMD, 1))    # and then it died
    assert kco.status(a)["move"]["token"] == "tok" and kco._reservation(a).exists()
    assert kco.recover(a)["taken"] is True
    assert "move" not in kco.status(a) and not kco._reservation(a).exists()


def test_a_board_that_comes_back_can_leave_again(hosts):
    """Reader F3b, the last window: killed after the record said taken and before `reserved` was removed. When
    the board came back, it could never leave again."""
    a = hosts("a")
    _card_with_file()
    b = hosts("b")
    hosts("a")
    kco.pack(a, final=True, token="out", to_home="b-host")
    kco._write_record(a, {**kco._record(a), "taken": True})
    kco.write_pointer(a, kco.Pointer(kco.AWAY, socket.gethostname(), epoch=1))
    assert kco._reservation(a).read_text() == "out"
    hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / kco.STAGING / "in-out" / "attachments")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-out" / "db")
    kco.unpack(b, "out")
    kco.pack(b, final=True, token="back", to_home="a-host")
    hosts("a")
    shutil.copytree(b / "kanban" / kco.STAGING / "out", a / "kanban" / kco.STAGING / "in-back" / "db")
    kco.unpack(a, "back")
    kco.pack(a, final=False, token="again")


@_moves.needs_rsync
def test_a_refused_move_leaves_no_attachment_and_writes_over_none(hosts):
    """Reader R1: the attachments went straight to their place on the new home. A move refused after the first
    copy left them there, and wrote over a file that computer had at the same path."""
    a = hosts("a")
    task = _card_with_file()
    with kbc.connect_closing() as conn:
        stored = Path(kb.list_attachments(conn, task)[0].stored_path).relative_to(a)
    b = hosts("b")
    (b / stored).parent.mkdir(parents=True)
    (b / stored).write_text("a file of b")
    before = sorted(p.relative_to(b) for p in (b / "kanban" / "attachments").rglob("*"))
    hosts("a")
    with pytest.raises(kco.MoveRefused, match="exit 3"):
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, stop_cmd="exit 3"))
    assert (b / stored).read_text() == "a file of b"
    assert sorted(p.relative_to(b) for p in (b / "kanban" / "attachments").rglob("*")) == before
    assert not list((b / "kanban" / kco.STAGING).glob("in-*"))
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))      # taken: the board's row opens the board's file
    assert (b / stored).read_bytes() == b"the attached report"


def test_a_home_the_board_leaves_gives_back_the_profiles_it_was_sent(hosts):
    """Reader: after a normal return the former home kept profiles/<name>/.env of the first home."""
    from hermes_cli import kanban_home_files as khf
    a = hosts("a")
    _card_with_file()
    sent = a / "profiles" / "alpha"
    (sent / "plugins").mkdir(parents=True)
    for name, text in ((khf.MARK, "first\n"), (".env", "KEY=sk-first\n"), ("plugins/p.py", "1\n"), ("own.log", "a's\n")):
        (sent / name).write_text(text)
    (sent / khf.SENT_FILES).write_text(json.dumps({n: khf._sha((sent / n).read_bytes()) for n in (".env", "plugins/p.py")}))
    kco.pack(a, final=True, token="tok", to_home="b-host")
    kco.asking(a, "tok")
    assert "left" not in kco.point(a, state=kco.AWAY, home="b-host", epoch=1, token="tok")
    assert sorted(p.name for p in sent.iterdir()) == sorted([khf.MARK, khf.RETIRED, khf.SENT_FILES, "own.log"])
