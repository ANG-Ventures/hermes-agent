"""A gateway killed while it delivers a claimed batch loses no wake and runs none twice (t_4c8a6e58).

The notifier moves a subscription's cursor before it delivers. ``Killed`` ends the real notifier loop at one step, as a
SIGKILL there would (no handler of the loop catches it); a second runner is the next gateway.
"""

import sqlite3

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_notifier_settle as settle
from gateway import kanban_watchers_notifier as kwn
from gateway import status as gateway_status
from gateway import wake as gateway_wake
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from tests.gateway import test_kanban_boomerang_wake_dispatch as wake_dispatch
from tests.gateway import test_kanban_notifier_batch_loss as batch_loss
from tests.gateway.test_kanban_boomerang_wake_dispatch import _card as _auto_card
from tests.gateway.test_kanban_boomerang_wake_dispatch import _claims, _config, _sub, _tick
from tests.gateway.test_kanban_notifier_batch_loss import Chat, _board_away, _card, _run_ticks

wake_env, one_board = wake_dispatch.env, batch_loss.one_board   # fixtures


class Killed(BaseException):
    pass


def _killed_at(monkeypatch, owner, name, run, *, after=False):
    """``run()`` in a gateway that dies when ``owner.name`` is called (``after``: when it has returned)."""
    real = getattr(owner, name)

    def dies(*args, **kwargs):
        if after:
            real(*args, **kwargs)
        raise Killed

    with monkeypatch.context() as patched:
        patched.setattr(owner, name, dies)
        with pytest.raises(Killed):
            run()


def _crashed_card(env):
    tid = _auto_card(env)
    _sub(tid)
    with kb.connect_closing() as conn:
        kb._append_event(conn, tid, "crashed", {"error": "pid gone"})
    return tid


def _open_claims():
    with kbc.connect() as conn:
        return [s["open_claim"] for s in kbn.list_notify_subs(conn)]


@pytest.mark.parametrize("mode", ["notify", "notify+wake", "wake"])
@pytest.mark.parametrize("owner, name", [
    (settle, "unfinished"),              # collected, nothing sent
    (gateway_wake, "deliver_wake"),      # the line is out, the wake is not
    (kbn, "advance_notify_cursor"),      # all of it is out, the batch is not settled
])
def test_a_batch_a_killed_gateway_left_is_delivered_by_the_next(one_board, monkeypatch, mode, owner, name):
    if (mode, name) == ("notify", "deliver_wake"):
        pytest.skip("a notify-only subscription has no wake")
    cards = [_card(("completed", {"summary": "shipped"}), mode=mode) for _ in range(3)]
    killed, chat = Chat(), Chat()
    _killed_at(monkeypatch, owner, name, lambda: _run_ticks(monkeypatch, killed, 1))
    assert all(_open_claims())
    _run_ticks(monkeypatch, chat, 2)
    for tid in cards:
        assert chat.count(tid) == (0 if mode == "wake" else 1)
        assert sum(tid in wake for wake in chat.wakes) == (0 if mode == "notify" else 1)
    assert not any(_open_claims())


@pytest.mark.parametrize("stopped", [False, True])
def test_a_wake_claimed_before_the_kill_is_not_run_twice(wake_env, monkeypatch, stopped):
    """The crash wake has its claim, and its retry is spent: read again, the event is the session's own (a surface).
    The claim owns it all the same, also with the emergency stop set by then."""
    tid = _crashed_card(wake_env)
    _killed_at(monkeypatch, kbn, "advance_notify_cursor", lambda: _tick(wake_env))
    [entry] = wake_env["dispatched"]
    assert ah.BoomerangWakeState().retries(tid) == 1 and not wake_env["adapter"].handled
    if stopped:
        _config(False)
    _tick(wake_env)
    assert wake_env["dispatched"] == [entry] and list(_claims()) == [entry["key"]]
    assert not wake_env["adapter"].handled


def test_a_wake_whose_dispatch_failed_before_the_kill_still_wakes_its_home(wake_env, monkeypatch):
    _crashed_card(wake_env)

    def no_task(*_a, **_k):
        raise RuntimeError("no child task")

    with monkeypatch.context() as patched:
        patched.setattr(ah.wake_queue, "run_queued", no_task)
        _killed_at(monkeypatch, gateway_wake, "deliver_wake", lambda: _tick(wake_env))
    assert [c["outcome"] for c in _claims().values()] == ["dispatch_failed"]
    _tick(wake_env)
    assert len(wake_env["adapter"].handled) == 1 and not wake_env["dispatched"]


def _claimed_by(tid, claimant, at=None):
    with kbc.connect() as conn:
        old, new, events = kbn.claim_unseen_events_for_sub(
            conn, task_id=tid, platform="telegram", chat_id="chat-1", kinds=kwn.TERMINAL_KINDS, claimant=claimant)
        assert events
        if at is not None:
            conn.execute("UPDATE kanban_notify_subs SET open_claim = ? WHERE task_id = ?",
                         (str(kbn.OpenClaim(old, new, at, claimant)), tid))


def test_a_claim_is_taken_over_only_from_a_gateway_that_is_gone(one_board, monkeypatch):
    here, boot = kwn.claimant_id().split("|")
    live = here + "|1234:5.0"
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id == "1234:5.0")
    claimants = {"live": (live, None), "dead": (here + "|99:1.0", None), "own": (f"{here}|{boot}", None),
                 "elsewhere": ("other-host|99:1.0", None), "elsewhere, old": ("other-host|99:1.0", 1)}
    cards = {}
    for name, (claimant, at) in claimants.items():
        cards[name] = _card(("status", {"status": "ready"}))
        _claimed_by(cards[name], claimant, at)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 2)
    assert {name for name, tid in cards.items() if chat.count(tid)} == {"dead", "own", "elsewhere, old"}
    assert len(chat.lines) == 3


def test_a_delivered_batch_the_board_does_not_settle_is_not_delivered_again(one_board, monkeypatch):
    tid = _card(("completed", {"summary": "shipped"}), mode="notify+wake")
    real, locked = kbn.advance_notify_cursor, [1, 1]

    def advance(*args, **kwargs):
        if locked:
            locked.pop()
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(kbn, "advance_notify_cursor", advance)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 4)
    assert not locked and (chat.count(tid), len(chat.wakes)) == (1, 1)
    assert not any(_open_claims())


def test_a_put_back_the_board_refuses_is_made_up_by_the_next_tick(one_board, monkeypatch):
    tid = _card(("status", {"status": "ready"}))
    refuse = [1]
    chat = Chat(fail=lambda _text: bool(refuse))

    def rewind(*_args, **_kwargs):
        refuse.clear()
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(kbn, "rewind_notify_cursor", rewind)
        _run_ticks(monkeypatch, chat, 2)
    assert chat.count(tid) == 1


def test_a_batch_left_on_a_board_that_is_away_is_delivered_by_the_next(one_board, monkeypatch):
    tid = _card(("completed", {"summary": "shipped"}), mode="notify+wake")
    _board_away(monkeypatch)
    _killed_at(monkeypatch, settle, "unfinished", lambda: _run_ticks(monkeypatch, Chat(), 1))
    chat = Chat()
    _run_ticks(monkeypatch, chat, 2)
    assert (chat.count(tid), len(chat.wakes)) == (1, 1)


def test_a_claim_older_code_moved_past_is_not_replayed(one_board, monkeypatch):
    """A rollback in between: the older gateway delivers later events and leaves ``open_claim`` as it was."""
    tid = _card(("status", {"status": "first"}))
    _claimed_by(tid, "h|1:1.0")
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "status", {"status": "second"})
        conn.execute("UPDATE kanban_notify_subs SET last_event_id = (SELECT MAX(id) FROM task_events)")
        kb._append_event(conn, tid, "status", {"status": "third"})
    monkeypatch.setattr(kwn, "_claimant_gone", lambda _claim: True)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert [chat.count(s) for s in ("first", "second", "third")] == [0, 0, 1]
