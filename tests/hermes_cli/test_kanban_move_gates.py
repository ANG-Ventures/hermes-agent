"""The gates before a live board move (t_305dfc48): a connection that hangs keeps no board shut, a computer with an ssh
login makes itself no home, and four findings on hermes-agent#2620. The homes and their ``ssh`` are
test_kanban_coordinator's; ``hang(name, verb)`` makes the calls with ``verb`` to that computer give no answer."""
from __future__ import annotations

import json
import os
import shutil
import socket
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_home_files as khf
from hermes_cli import kanban_worker_pool as kwp

from tests.hermes_cli import test_kanban_coordinator as _moves
from tests.hermes_cli.test_kanban_coordinator import FAKE_SSH, REMOTE_CMD, _card_with_file, _given

hosts = _moves.hosts
pytestmark = pytest.mark.platforms("posix")
TOKEN = "synthetic-operator-token"
_MOVES = pytest.mark.slow_test(180, reason="whole moves, each step a `hermes` process of its own; 11 to 29 s measured on a "
                                           "pool host at load 200")


@pytest.fixture
def steps():
    from hermes_cli import kanban_move_steps
    return kanban_move_steps


@pytest.fixture
def hang(tmp_path, monkeypatch):
    """The stand-in ssh, with calls that hang before they run (``hang``) or after (``hang(..., ran=True)``)."""
    def arm(name: str, verb: str, *, ran: bool = False) -> None:
        (tmp_path / "hosts" / f"{name}.hang").write_text(f"{'ran' if ran else 'before'} {verb}")
        body = FAKE_SSH.replace("home=$(cat", """if [ -f "$FAKE_SSH_HOSTS/$1.hang" ]; then
  read -r when verb < "$FAKE_SSH_HOSTS/$1.hang"
  case "$*" in *"$verb"*) if [ "$when" = before ]; then exec sleep 600; fi; after=1;; esac; fi
home=$(cat""", 1).replace(" && HERMES_HOME=", """ || exit 9
if [ -n "$after" ]; then HERMES_HOME="$home" HERMES_KANBAN_HOME="$home" /bin/sh -c "$*" >/dev/null; exec sleep 600; fi
HERMES_HOME=""", 1)
        (tmp_path / "bin" / "ssh").write_text(body)
    return arm


def _writes(note: str) -> None:
    with kbc.connect_closing() as conn:
        task = conn.execute("SELECT id FROM tasks").fetchone()[0]
        kb.add_comment(conn, task, "home", note)


@_MOVES
@_moves.needs_rsync
def test_a_transfer_that_hangs_while_the_board_is_closed_opens_the_old_home_again(hosts, hang, steps, monkeypatch):
    a = hosts("a")
    _card_with_file()
    monkeypatch.setattr(steps, "CLOSED_S", 4)
    monkeypatch.setattr(steps, "ASK_ONCE_S", 20)
    pack = kco.pack

    def then_the_link_hangs(root, *, final, **kw):
        got = pack(root, final=final, **kw)
        if final:
            hang("b", "mkdir")
        return got
    monkeypatch.setattr(kco, "pack", then_the_link_hangs)
    with pytest.raises(kco.MoveRefused, match="no answer within") as refused:
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert not isinstance(refused.value, kco.MoveUnsettled)
    _writes("the old home writes")
    assert kco.status(a)["pointer"]["state"] == kco.HERE


@_MOVES
@_moves.needs_rsync
@pytest.mark.parametrize("ran, state", ((False, kco.HERE), (True, kco.AWAY)))
def test_a_take_that_gives_no_answer_is_asked_over_a_fresh_connection(hosts, hang, steps, monkeypatch, ran, state):
    """The new home's answer hangs: the next connection says whether it took the board, and one home writes."""
    a = hosts("a")
    _card_with_file()
    hang("b", "coordinator unpack", ran=ran)
    monkeypatch.setattr(steps, "TAKE_S", 12)
    plan = kco.MovePlan(to="b", remote_cmd=REMOTE_CMD)
    if ran:
        assert kco.move(plan)["epoch"] == 1
    else:
        with pytest.raises(kco.MoveRefused, match="unpack gave no answer within"):
            kco.move(plan)
    assert kco.read_pointer(a).state == state
    hosts("b" if ran else "a")
    _writes("the one home that writes")


def test_an_old_home_nobody_can_tell_opens_itself_until_the_new_one_may_have_been_asked(hosts, steps, monkeypatch):
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="tok", to_home="b-host")
    with pytest.raises(kco.KanbanBoardAway):
        _writes("too early")
    kco._write_record(a, {**kco._record(a), "reopens_at": time.time() - 1})
    _writes("the old home writes")
    with pytest.raises(kco.MoveRefused, match="not closed for move tok"):       # so no other home is asked any more
        kco.asking(a, "tok")
    assert "gave" not in kco.status(a) and not kco._reservation(a).exists()
    kco.pack(a, final=True, token="next", to_home="b-host")
    kco.asking(a, "next")
    kco._write_record(a, {**kco._record(a), "reopens_at": time.time() - 1})
    with pytest.raises(kco.KanbanBoardAway):            # asked: only the new home's answer opens it
        _writes("never")


def test_a_final_pack_that_outlives_its_move_touches_nothing_of_the_next(hosts, monkeypatch):
    """The pack of a move that gave up fails at last, when this home is closed for another move."""
    from hermes_cli import kanban_transfer
    a = hosts("a")
    _card_with_file()

    def slow(source, staged):
        kco._write_record(a, {"token": "next", "final": True, "epoch": 1, "back": 0})
        raise OSError("the disk answered at last")
    monkeypatch.setattr(kanban_transfer, "_snapshot_db", slow)
    with pytest.raises(OSError):
        kco.pack(a, final=True, token="tok", to_home="b-host")
    assert kco._record(a)["token"] == "next" and kco._pointer_file(a).state == kco.MOVING


@_MOVES
@_moves.needs_rsync
def test_a_mover_that_dies_while_it_writes_its_record_does_not_block_the_next_move(hosts, monkeypatch):
    """Found by killing a move at each step: an empty mover.json refused every later move and named `recover`, which
    said that no move had stopped."""
    a = hosts("a")
    _card_with_file()

    def killed():
        raise KeyboardInterrupt
    with monkeypatch.context() as dying:
        dying.setattr(kco, "_me", killed)
        with pytest.raises(KeyboardInterrupt):
            kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))["epoch"] == 1
    assert not list((a / "kanban" / kco.STAGING).glob("mover*"))


# -- who may move the board -----------------------------------------------------------------------------------------

def _board_on_b(hosts, token_file: bool = True) -> tuple[Path, Path]:
    """The board went from ``a`` to ``b``, whose names are this computer's; ``a`` follows it."""
    a = hosts("a")
    _card_with_file()
    if token_file:
        (a / "kanban" / "operator-token").write_text(TOKEN)
    b = hosts("b")
    _given(a, b, "out", hosts)
    kco.point(a, state=kco.AWAY, home=socket.gethostname(), ssh="b", remote_cmd=REMOTE_CMD, epoch=1, token="out")
    return a, b


@_MOVES
@_moves.needs_rsync
def test_a_computer_with_a_login_on_the_boards_home_does_not_make_itself_the_home(hosts, monkeypatch):
    a, b = _board_on_b(hosts)
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    plan = kco.MovePlan(to=kco.HERE, no_route=True)
    for token in ("", "a guess"):
        monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, token)
        with pytest.raises(kco.MoveRefused, match=f"does not give it to .*{kb.OPERATOR_TOKEN_ENV}"):
            kco.move(plan)
        with pytest.raises(kco.MoveRefused, match="does not give it to"):       # nor by the move's own steps
            kco.End("b", REMOTE_CMD).call("pack", "--final", "--token", "mine", "--to-home", "mine")
        with pytest.raises(kco.MoveRefused, match="does not give it to"):       # the profiles' .env are in this one
            kco.End("b", REMOTE_CMD).call("files-out")
    assert kco.status(b)["pointer"]["state"] == kco.HERE and not kco._reservation(b).exists()
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    assert kco.move(plan)["epoch"] == 2 and kco.read_pointer(a).state == kco.HERE


def test_a_home_without_an_operator_token_agrees_to_a_move_typed_there_and_to_its_first_home(hosts, monkeypatch):
    from hermes_cli import kanban_move_guard as guard
    a = hosts("a")
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    kco.write_pointer(a, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    assert guard.consent(a, over_ssh=False) and guard.consent(a, over_ssh=True, to="the-studio")
    with pytest.raises(kco.MoveRefused, match="run the move on"):
        guard.consent(a, over_ssh=True, to="a-pool-host")
    (a / "kanban" / "operator-token").write_text(TOKEN)
    for over_ssh in (False, True):
        with pytest.raises(kco.MoveRefused, match=kb.OPERATOR_TOKEN_ENV):
            guard.consent(a, over_ssh=over_ssh, to="the-studio")


@_MOVES
@_moves.needs_rsync
def test_an_outsider_with_a_higher_epoch_does_not_take_over_the_first_home(hosts, monkeypatch):
    """Reader of #2620: a third computer with a board of its own pushed it to the first home, which then held that
    board and no longer fed the real one."""
    a = hosts("a")
    _card_with_file()
    away = kco.Pointer(kco.AWAY, "gpu-box", "gpu-box", "hermes", 1, origin="the-studio")
    kco.write_pointer(a, away)
    c = hosts("c")
    _card_with_file()
    kco.write_pointer(c, kco.Pointer(kco.HERE, socket.gethostname(), epoch=7))
    for plan in (kco.MovePlan(to="a", remote_cmd=REMOTE_CMD), kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, also=("a",))):
        with pytest.raises(kco.MoveRefused, match="the board it follows is on gpu-box"):
            kco.move(plan)
    assert kco._pointer_file(a) == away and kco.read_pointer(c).state == kco.HERE
    # the steps by themselves: the take, and the word that the board is elsewhere
    kco.pack(c, final=True, token="tok")
    shutil.copytree(c / "kanban" / kco.STAGING / "out", a / "kanban" / kco.STAGING / "in-tok" / "db")
    hosts("a")
    with pytest.raises(kco.MoveRefused, match="the board it follows is on gpu-box"):
        kco.unpack(a, "tok")
    with pytest.raises(kco.MoveRefused, match="the board it follows is on gpu-box"):
        kco.point(a, state=kco.AWAY, home="outsider", epoch=9, giver="outsider")
    assert kco._pointer_file(a) == away
    kco.point(a, state=kco.AWAY, home="ci-box", epoch=2, giver="gpu-box")       # its own home gave the board on
    assert kco._pointer_file(a).home == "ci-box"


# -- the four findings deferred on #2620 -------------------------------------------------------------------------------

def _sent(name: str, text: str) -> dict:
    import base64, io, tarfile      # noqa: E401
    buf = io.BytesIO()
    tarfile.open(fileobj=buf, mode="w:gz").close()
    return {"from": "the-studio", "digests": {f"profile:{name}": khf._sha(text.encode())}, "content": {f"profile:{name}": {
        "tar": base64.b64encode(buf.getvalue()).decode(), "texts": {"config.yaml": base64.b64encode(text.encode()).decode()}}}}


def test_a_dropped_profile_whose_settings_were_edited_here_gets_no_card(hosts):
    """Prism b6d5b3658711: the edited config.yaml stays, and it alone made the directory a pool profile."""
    b = hosts("b")
    khf.take(b, _sent("alpha", "model: m\n"))
    config = b / "profiles" / "alpha" / "config.yaml"
    config.write_text("model: edited\n")
    assert kwp.derived_profiles(b / "profiles", ()) == ("alpha",)
    khf.take(b, {"from": "the-studio", "digests": {}, "content": {}})
    assert config.read_text() == "model: edited\n" and kwp.derived_profiles(b / "profiles", ()) == ()
    assert khf.take(b, _sent("alpha", "model: n\n"))["want"] == {}                # sent again: in the pool again
    assert kwp.derived_profiles(b / "profiles", ()) == ("alpha",)


def test_recover_on_the_old_home_names_the_computers_only_the_movers_computer_can_tell(hosts):
    """Prism cc4288f11637: a move typed on its new home stopped before its --also computers were told. Recover on the
    old home answered ``repointed: []`` and nothing else, while the first home went on feeding the old one."""
    a = hosts("a")
    _card_with_file()
    b = hosts("b")
    mover = {"host": "c-host", "pid": 1, "started": 1, "also": ["studio"]}
    hosts("a")
    kco.pack(a, final=True, token="tok", to_home=socket.gethostname(),
             route={"to_root": str(b.resolve()), "ssh": "b", "remote_cmd": REMOTE_CMD, "mover": mover})
    kco.asking(a, "tok")
    hosts("b")
    shutil.copytree(a / "kanban" / "attachments", b / "kanban" / kco.STAGING / "in-tok" / "attachments")
    shutil.copytree(a / "kanban" / kco.STAGING / "out", b / "kanban" / kco.STAGING / "in-tok" / "db")
    kco.unpack(b, "tok")
    hosts("a")
    got = kco.recover(a)
    assert got["taken"] and got["not_repointed"] == ["studio"] and "recover` on c-host" in got["then"]


def test_a_file_the_dispatcher_reads_that_cannot_be_written_refuses_the_move_and_places_nothing(hosts):
    """Prism 6393ee50c132: a directory where fleet-roles.json goes. The move was taken and every later send failed."""
    b = hosts("b")
    unit = khf.FILES[0]
    (b / unit).mkdir(parents=True)
    sent = {"from": "the-studio", "digests": {unit: "d"}, "content": {unit: {"b64": ""}}}
    assert "is a directory" in khf.stage(b, "tok", sent)["want"][unit]
    with pytest.raises(OSError):                        # past that check: no stamp, so nothing is placed, and it says why
        khf.take(b, sent)
    kco.write_pointer(b, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    assert "never sent the files" in khf.fault(b)
    with pytest.raises(OSError, match="never sent the files"):
        kco.fed(b / "fleet" / "fleet-roles.json")


def test_a_new_home_that_would_book_pins_unjudged_is_not_fit():
    """Prism 88b8c55ba986: with ``kanban.admission`` not ``utilization`` a pin is booked and not judged, and the setting
    does not travel with the board."""
    old = {"host": "a", "commit": "1" * 40, "pool_hosts": 2, "problems": [], "unified": True}
    with pytest.raises(kco.MoveRefused, match="kanban.admission"):
        kco._refuse_unfit(old, {**old, "host": "b", "unified": False})
    kco._refuse_unfit({**old, "unified": False}, {**old, "host": "b", "unified": False})
    kco._refuse_unfit(old, {**old, "host": "b"})
