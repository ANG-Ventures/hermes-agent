"""A board move that stopped, was refused, or brings a board back: what Prism found on hermes-agent#2620
(``hermes_cli.kanban_coordinator``, t_91a5a276). The two homes and their ``ssh`` are test_kanban_coordinator's."""
from __future__ import annotations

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
    kco.point(a, state=kco.AWAY, home="b-host", epoch=1, token="out")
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
