"""The gates before a live board move (t_305dfc48): a connection that hangs keeps no board shut, a computer with an ssh
login makes itself no home, and four findings on hermes-agent#2620. The homes and their ``ssh`` are
test_kanban_coordinator's; ``hang(name, verb)`` makes the calls with ``verb`` to that computer give no answer."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_home_files as khf
from hermes_cli import kanban_move_fit as fitness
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
    # the time shared by everything after the close, not one of the step's own
    assert int(str(refused.value).split("no answer within ")[1].split(" s")[0]) <= 4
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


@_MOVES
@_moves.needs_rsync
@pytest.mark.parametrize("lost, state", (({"asking": 1}, kco.HERE), ({"asking": 99, "point": 1}, kco.AWAY)))
def test_a_lost_answer_of_the_old_home_leaves_no_home_closed_once_the_link_is_back(hosts, steps, monkeypatch, lost, state):
    """Prism e4a887cc66e8: the old home was told that the new one is about to be asked, and its answer was lost. It does
    not open itself from there, and the move gave up after one try to tell it. ``lost``: how many answers of a verb."""
    a, b = _board_on_b(hosts, token_file=False)
    monkeypatch.setattr(kco.guard, "consent", lambda *_a, **_k: {})
    monkeypatch.setattr(steps, "ASK_S", 12)
    monkeypatch.setattr(steps, "ASK_PAUSE_S", 0.1)
    real = steps.subprocess.run

    def run(argv, **kw):
        done = real(argv, **kw)
        verb = next((v for v in lost if argv[0] == "ssh" and f"coordinator {v}" in argv[-1]), "")
        if verb and lost[verb] > 0:
            lost[verb] -= 1
            raise subprocess.TimeoutExpired(argv, kw.get("timeout") or 0)
        return done
    monkeypatch.setattr(steps.subprocess, "run", run)
    lost = dict(lost)
    plan = kco.MovePlan(to=kco.HERE, no_route=True)
    if state == kco.HERE:
        assert kco.move(plan)["epoch"] == 2
    else:
        with pytest.raises(kco.MoveRefused, match="asking gave no answer") as refused:
            kco.move(plan)
        assert not isinstance(refused.value, kco.MoveUnsettled)
        assert not (a / "kanban" / kco.STAGING / kco.MOVER).exists()
    assert kco.read_pointer(a).state == state
    hosts("a" if state == kco.HERE else "b")
    _writes("the one home that writes")


@_MOVES
@_moves.needs_rsync
def test_an_old_home_that_stays_out_of_reach_is_not_said_to_open_itself(hosts, steps, monkeypatch):
    """Prism 76736b92358f: told that the new home is about to be asked, then the link is gone for longer than the move
    asks. It stays closed, the move says so, and `recover` opens it."""
    a, b = _board_on_b(hosts, token_file=False)
    monkeypatch.setattr(kco.guard, "consent", lambda *_a, **_k: {})
    monkeypatch.setattr(steps, "ASK_S", 1)
    monkeypatch.setattr(steps, "ASK_PAUSE_S", 0.1)
    real, gone = steps.subprocess.run, []

    def run(argv, **kw):
        if gone and argv[0] == "ssh":
            return subprocess.CompletedProcess(argv, 255, "", "no route to host")
        if argv[0] == "ssh" and "coordinator asking" in argv[-1]:
            gone.append(real(argv, **{**kw, "timeout": 60}))
            raise subprocess.TimeoutExpired(argv, 1)
        return real(argv, **kw)
    with monkeypatch.context() as link:
        link.setattr(steps.subprocess, "run", run)
        with pytest.raises(kco.MoveUnsettled, match="may stay closed to writes until then") as said:
            kco.move(kco.MovePlan(to=kco.HERE, no_route=True))
    assert "recover" in str(said.value) and "does within" not in str(said.value)
    assert kco._record(b)["asked"] and kco._pointer_file(b).state == kco.MOVING
    monkeypatch.setattr(kco, "_runs", lambda who: False)
    assert kco.recover(a)["taken"] is False
    hosts("b")
    _writes("the old home writes")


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


def test_the_old_home_remembers_after_a_power_cut_that_the_new_one_was_asked(hosts, monkeypatch):
    """Reader of #3050: the word `asked` was not synced. Lost in a power cut, the old home opened itself after ten
    minutes beside the new one. Here a crash keeps of each file only what was synced, and a rename only when the
    directory was synced after it."""
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="tok", to_home="b-host")
    record = a / "kanban" / kco.STAGING / kco.RECORD
    inodes, kept, real = {}, {}, os.fsync

    def fsync(fd):
        real(fd)
        at = os.fstat(fd)
        if (at.st_dev, at.st_ino) == (record.parent.stat().st_dev, record.parent.stat().st_ino):
            kept["record"] = inodes.get(record.stat().st_ino)
        else:
            inodes[at.st_ino] = os.pread(fd, at.st_size, 0)
    monkeypatch.setattr(os, "fsync", fsync)
    kco.asking(a, "tok")
    assert json.loads(kept.get("record") or b"{}").get("asked") is True
    record.write_bytes(kept["record"])
    kco._write_record(a, {**kco._record(a), "reopens_at": time.time() - 1})
    with pytest.raises(kco.KanbanBoardAway):
        _writes("never")


@_MOVES
@_moves.needs_rsync
@pytest.mark.parametrize("taken", (False, True))
def test_a_move_stopped_by_hand_before_the_old_home_is_told_can_be_recovered(hosts, steps, monkeypatch, taken):
    """Reader of #3050: one Ctrl-C while the old home was told how the move ended removed the mover's record. Both homes
    stayed closed (``taken`` False), and `recover` knew of no move on one and had no route on the other."""
    a, b = _board_on_b(hosts)
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    real = steps.subprocess.run

    def run(argv, **kw):
        if argv[0] == "ssh" and "coordinator point" in argv[-1]:
            raise KeyboardInterrupt
        return real(argv, **kw)

    def bad(*_a, **_k):
        raise kco.MoveRefused("a sample does not open")
    with monkeypatch.context() as stopped:
        stopped.setattr(steps.subprocess, "run", run)
        if not taken:
            stopped.setattr(kco, "_check_copies", bad)
        with pytest.raises((kco.MoveUnsettled, KeyboardInterrupt)) as said:
            kco.move(kco.MovePlan(to=kco.HERE, no_route=True))
    monkeypatch.setattr(kco, "_runs", lambda who: False)
    assert kco.recover(a)["taken"] is taken and "recover" in str(said.value)
    assert [kco.read_pointer(home).state for home in (a, b)] == ([kco.HERE, kco.AWAY] if taken else [kco.AWAY, kco.HERE])
    hosts("a" if taken else "b")
    _writes("the one home that writes")


@_MOVES
@_moves.needs_rsync
def test_a_push_asks_again_when_one_connection_fails_while_the_old_home_opens(hosts, steps, monkeypatch):
    """Reader of #3050, Prism d6ac32ea8fe3: the old home is this computer, so it was told once. But it asks the new home
    over ssh before it opens, and one failed call left it closed."""
    a = hosts("a")
    _card_with_file()
    monkeypatch.setattr(steps, "ASK_PAUSE_S", 0.1)
    real, seen = steps.subprocess.run, []

    def run(argv, **kw):
        line = argv[-1] if argv[0] == "ssh" else ""
        if "coordinator unpack" in line:
            seen.append("unpack")
            return subprocess.CompletedProcess(argv, 1, "", "disk full")
        if "coordinator status" in line and seen == ["unpack"]:
            seen.append("failed once")
            return subprocess.CompletedProcess(argv, 255, "", "connection reset")
        return real(argv, **kw)
    monkeypatch.setattr(steps.subprocess, "run", run)
    with pytest.raises(kco.MoveRefused, match="disk full") as refused:
        kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    assert seen == ["unpack", "failed once"] and not isinstance(refused.value, kco.MoveUnsettled)
    assert kco._pointer_file(a).state == kco.HERE
    _writes("the old home writes")


def test_a_late_word_that_an_older_move_is_over_does_not_reopen_the_old_home(hosts, monkeypatch):
    """Prism a9e22009034d: the first `point` waits for the new home's answer, its retry ends the move, the next move
    gives the board away, and then the first one goes on."""
    a = hosts("a")
    _card_with_file()
    route = {"ssh": "b", "remote_cmd": REMOTE_CMD}
    back = {"state": kco.HERE, "home": "a-host", "epoch": 0, "token": "one"}
    kco.pack(a, final=True, token="one", to_home="b-host", route=route)
    kco.asking(a, "one")
    calls = []

    class NewHome:
        def call(self, *_argv):
            calls.append(1)
            if len(calls) == 1:
                kco.point(a, **back)
                kco.point(a, **back)                                    # told a third time: still one end of one move
                assert kco.read_pointer(a).state == kco.HERE
                kco.pack(a, final=True, token="two", to_home="b-host", route=route)
                kco.asking(a, "two")
                kco.point(a, state=kco.AWAY, home="b-host", ssh="b", epoch=1, token="two")
            return {"taken": False}
    monkeypatch.setattr(kco, "_new_home", lambda *_a: NewHome())
    with pytest.raises(kco.MoveRefused, match="changed while this call was under way"):
        kco.point(a, **back)
    assert kco.read_pointer(a).state == kco.AWAY and kco._record(a)["token"] == "two" and len(calls) == 2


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


@_MOVES
def test_a_step_from_another_computer_does_not_use_the_homes_own_token(hosts, monkeypatch):
    """Prism 622d3529eff2: the CLI loads the home's .env, so a caller with no token passed with the one in it."""
    _a, b = _board_on_b(hosts)
    (b / "kanban" / "operator-token").write_text(TOKEN)
    (b / ".env").write_text(f"{kb.OPERATOR_TOKEN_ENV}={TOKEN}\n")
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    asks = (("consent", "--to-home", "mine"), ("pack", "--token", "mine", "--to-home", "mine"), ("files-out",))
    for ask in asks:
        with pytest.raises(kco.MoveRefused, match="does not give it to"):
            kco.End("b", REMOTE_CMD).call(*ask)
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    assert kco.End("b", REMOTE_CMD).call(*asks[0]) == {"agreed": "operator token"}


@pytest.mark.skipif(not shutil.which("ssh"), reason="reads the options as ssh itself resolves them")
def test_no_step_of_a_move_goes_through_a_shared_connection(steps, tmp_path):
    """Prism 1b778dbe5ff0: with a ControlMaster in ~/.ssh/config every new try went back to the one that hung."""
    config = tmp_path / "config"
    config.write_text(f"Host *\n  ControlMaster auto\n  ControlPath {tmp_path}/cm-%h\n")

    def resolved(*link):
        out = subprocess.run(["ssh", "-F", str(config), "-G", *link, "h1"], capture_output=True, text=True, check=True).stdout
        return [line for line in out.lower().splitlines() if line.startswith("control") and "persist" not in line]
    assert any("cm-" in line for line in resolved())
    assert not any("cm-" in line or line == "controlmaster auto" for line in resolved(*steps.LINK[1:]))


@_MOVES
@_moves.needs_rsync
def test_only_the_home_that_gives_the_board_gets_the_operators_token(hosts, steps, monkeypatch):
    """Prism 414c59f25257: the new home and every ``--also`` computer were sent the old home's token too."""
    a, _b = _board_on_b(hosts)
    hosts("c")
    hosts("a")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    real, got = steps.subprocess.run, set()

    def run(argv, **kw):
        if argv[0] == "ssh" and TOKEN in f"{kw.get('input')}{argv}":
            got.add((argv[-2], argv[-1].split(" coordinator ")[1].split()[0]))
        return real(argv, **kw)
    monkeypatch.setattr(steps.subprocess, "run", run)
    assert kco.move(kco.MovePlan(to=kco.HERE, no_route=True, also=("c",), remote_cmd=REMOTE_CMD))["repointed"] == ["c"]
    assert got == {("b", "consent"), ("b", "pack")}
    got.clear()
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, also=("c",)))      # typed on the home that gives it: to nobody
    assert got == set() and kco.read_pointer(a).state == kco.AWAY


def test_a_new_route_to_the_same_home_is_not_taken_from_just_anyone(hosts, monkeypatch):
    """Prism a9e22009034d: with the home's name unchanged, the route was written without a look at who sent it."""
    a = hosts("a")
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    away = kco.Pointer(kco.AWAY, "gpu-box", "route-a", "hermes", 1, origin="the-studio")
    kco.write_pointer(a, away)
    same = {"state": kco.AWAY, "home": "gpu-box", "epoch": 1, "remote_cmd": "hermes", "origin": "the-studio"}
    for change in ({"ssh": "route-b"}, {"ssh": "route-a", "remote_cmd": "other"}, {"ssh": "route-a", "origin": "x"},
                   {"ssh": "route-a", "epoch": 9}):
        with pytest.raises(kco.MoveRefused, match="the board it follows is on gpu-box"):
            kco.point(a, **{**same, **change})
        assert kco._pointer_file(a) == away
    kco.point(a, **same, ssh="route-a")                                  # what it knows, told again
    kco.point(a, **same, ssh="route-b", giver="gpu-box")
    assert kco._pointer_file(a).ssh == "route-b"
    (a / "kanban").mkdir(exist_ok=True)
    (a / "kanban" / "operator-token").write_text(TOKEN)
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    kco.point(a, **{**same, "home": "ci-box"}, ssh="ci-box")             # the refusal names this way out
    assert kco._pointer_file(a).home == "ci-box"


def test_a_home_without_an_operator_token_gives_its_board_to_nobody(hosts, monkeypatch):
    """Reader of #3050: it agreed to any move typed on it, over ssh too, and to whoever named the first home."""
    import argparse
    a = hosts("a")
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    kco.write_pointer(a, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    (a / "kanban" / "operator-token").unlink()

    def consent(to, over_ssh=True):
        return kco._answer(argparse.Namespace(coordinator_action="consent", to_home=to, over_ssh=over_ssh))
    for to, over_ssh in (("the-studio", True), ("a-pool-host", True), ("a-pool-host", False)):
        with pytest.raises(kco.MoveRefused, match="has no operator token"):
            consent(to, over_ssh)
    (a / "kanban" / "operator-token").write_text(TOKEN)
    with pytest.raises(kco.MoveRefused, match=kb.OPERATOR_TOKEN_ENV):
        consent("the-studio")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    assert consent("a-pool-host") == {"agreed": "operator token"}


@_MOVES
@_moves.needs_rsync
@pytest.mark.parametrize("token_file, own_env, given", ((False, False, ""), (True, True, ""), (True, False, TOKEN)))
def test_a_move_typed_over_ssh_on_the_boards_home_needs_the_callers_token(hosts, monkeypatch, token_file, own_env, given):
    """Reader of #3050: `ssh <home> hermes kanban coordinator move --to c` moved the board with no token of the caller's
    when the home had no token file, and when the home's own .env held the token."""
    c, a = hosts("c"), hosts("a")
    _card_with_file()
    (a / "kanban" / "operator-token").unlink()
    if token_file:
        (a / "kanban" / "operator-token").write_text(TOKEN)
    if own_env:
        (a / ".env").write_text(f"{kb.OPERATOR_TOKEN_ENV}={TOKEN}\n")
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    typed = f"{REMOTE_CMD} kanban coordinator move --to c --remote-cmd '{REMOTE_CMD}'"
    done = subprocess.run(["ssh", "a", f"{kb.OPERATOR_TOKEN_ENV}={given} {typed}" if given else typed],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False)
    if given:
        assert done.returncode == 0, done.stderr
        assert kco._pointer_file(a).state == kco.AWAY and kco._pointer_file(c).state == kco.HERE
    else:
        assert done.returncode == 1 and "does not give it to" in done.stderr
        assert kco._pointer_file(a) == kco.Pointer() and not (c / "kanban.db").exists()


def test_a_pull_over_a_route_that_ends_elsewhere_sends_no_token(hosts, steps, monkeypatch):
    """Prism 7fa6e8459e63: the home that answered was not compared with the one followed before it got the token."""
    a = hosts("a")
    kco.write_pointer(a, kco.Pointer(kco.AWAY, "gpu-box", "b", REMOTE_CMD, 1, origin="the-studio"))
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    asked = []
    real = steps.End.call
    monkeypatch.setattr(steps.End, "call", lambda self, *argv, **kw: (asked.append((self.ssh, argv[0])), real(self, *argv, **kw))[1])
    with pytest.raises(kco.MoveRefused, match="the board this computer follows is on gpu-box"):
        kco.move(kco.MovePlan(to=kco.HERE, reach="a"))
    assert {verb for _ssh, verb in asked} == {"status"}


def test_the_word_that_the_board_left_is_taken_only_for_the_home_it_was_given_to(hosts, monkeypatch):
    """Prism 1508c90a4220: with the move's token, which `status` prints, any home could be named, at any time."""
    a = hosts("a")
    _card_with_file()
    kco.pack(a, final=True, token="tok", to_home="b-host")
    told = {"state": kco.AWAY, "home": "b-host", "epoch": 1, "token": "tok"}
    with pytest.raises(kco.MoveRefused, match="gives the board to b-host at epoch 1"):       # not asked yet
        kco.point(a, **told)
    kco.asking(a, "tok")
    for change in ({"home": "c-host"}, {"epoch": 2}):
        with pytest.raises(kco.MoveRefused, match="gives the board to b-host at epoch 1"):
            kco.point(a, **{**told, **change})
    assert kco._pointer_file(a).state == kco.MOVING and not kco._record(a)["taken"]
    kco.point(a, **told)
    assert kco._pointer_file(a).home == "b-host"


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
    (c / "kanban" / "operator-token").write_text(TOKEN)         # its own operator's, who is not the first home's
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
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


def test_no_list_of_the_pool_brings_a_dropped_profile_back(hosts):
    """Prism 9656eadc4e62: only the derived list left it out, not the sidecar's own lists."""
    from tests.hermes_cli.test_kanban_worker_pool import _write_pool
    b = hosts("b")
    khf.take(b, _sent("alpha", "model: m\n"))
    sidecar = _write_pool(b / "fleet")
    sidecar["hosts"]["ace-ai"]["profiles"] = ["alpha", "beta"]
    lists = ({"profiles": ["alpha", "beta"]}, {"studio_only": []})
    for given in lists:
        _write_pool(b / "fleet", sidecar={**{k: v for k, v in sidecar.items() if k != "profiles"}, **given})
        assert "alpha" in kwp.read_pool(b / "fleet", kanban_cfg={}).profiles
    (b / "profiles" / "alpha" / "config.yaml").write_text("model: edited\n")
    khf.take(b, {"from": "the-studio", "digests": {}, "content": {}})
    for given in lists:
        _write_pool(b / "fleet", sidecar={**{k: v for k, v in sidecar.items() if k != "profiles"}, **given})
        pool = kwp.read_pool(b / "fleet", kanban_cfg={})
        assert pool.profiles == ("beta",) and all("alpha" not in h.profiles for h in pool.pool_hosts)


def test_a_dropped_profile_of_which_only_the_env_is_left_gets_no_card(hosts):
    """Prism 9316bd2d6d34: the mark was written only beside a config.yaml that stayed."""
    from tests.hermes_cli.test_kanban_worker_pool import _write_pool
    b = hosts("b")
    _write_pool(b / "fleet")                                # names alpha
    khf.take(b, _sent("alpha", "model: m\n"))
    (b / "profiles" / "alpha" / ".env").write_text("K=changed-here\n")
    khf.take(b, {"from": "the-studio", "digests": {}, "content": {}})
    assert (b / "profiles" / "alpha" / ".env").is_file() and not (b / "profiles" / "alpha" / "config.yaml").exists()
    assert kwp.read_pool(b / "fleet", kanban_cfg={}).profiles == ()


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
        fitness.refuse_unfit(old, {**old, "host": "b", "unified": False})
    fitness.refuse_unfit({**old, "unified": False}, {**old, "host": "b", "unified": False})
    fitness.refuse_unfit(old, {**old, "host": "b"})
