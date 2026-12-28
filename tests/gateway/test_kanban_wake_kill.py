"""A gateway killed while it delivers a claimed batch loses no wake and runs none twice (t_4c8a6e58).

The notifier moves a subscription's cursor before it delivers. ``Killed`` ends the real notifier loop at one step, as a
SIGKILL there would (no handler of the loop catches it); a second runner is the next gateway.
"""

import asyncio
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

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
                         (str(kbn.OpenClaim(old, new, at, 1, claimant)), tid))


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


def test_a_claim_older_code_moved_past_is_not_replayed(one_board, monkeypatch, caplog):
    """A rollback in between: the older gateway delivers later events and leaves ``open_claim`` as it was."""
    idle = _card(("status", {"status": "seen"}))   # nothing new after it: cleared all the same
    _claimed_by(idle, "h|1:1.0")
    tid = _card(("status", {"status": "first"}))
    _claimed_by(tid, "h|1:1.0")
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "status", {"status": "second"})
        conn.execute("UPDATE kanban_notify_subs SET last_event_id = (SELECT MAX(id) FROM task_events)")
        kb._append_event(conn, tid, "status", {"status": "third"})
    monkeypatch.setattr(kwn, "_claimant_lives", lambda _claim: False)
    chat = Chat()
    with caplog.at_level("INFO"):
        _run_ticks(monkeypatch, chat, 4)
    assert [chat.count(s) for s in ("seen", "first", "second", "third")] == [0, 0, 0, 1]
    assert not any(_open_claims())
    said = [r.getMessage() for r in caplog.records if "is not at its cursor" in r.getMessage()]
    assert len(said) == 2 and not any("delivering them again" in r.getMessage() for r in caplog.records)


def _gateway_no(monkeypatch, n):
    """From here on this process is gateway ``n`` of this computer, and every one before it is dead."""
    monkeypatch.setattr(kwn, "claimant_id", lambda: f"{kwn._claim_host()}|{n}:1.0")
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id == f"{n}:1.0")


def _comments(tid):
    with kbc.connect() as conn:
        return [c.body for c in kb.list_comments(conn, tid) if c.author == "kanban-notifier"]


@pytest.mark.parametrize("away", [False, True])
def test_a_batch_that_kills_every_gateway_is_given_up_and_holds_nothing_up(one_board, monkeypatch, away):
    ahead, poison, behind = (_card(("status", {"status": s})) for s in ("ready", "poison", "ready"))
    pages, lines, ends = [], [], []
    monkeypatch.setattr("gateway.shutdown_forensics.start_page", lambda *a: pages.append(a) or True)
    if away:
        _board_away(monkeypatch)

    class Fragile(Chat):
        async def send(self, chat_id, text, metadata=None):
            lines.append(text)
            if poison in text:
                raise Killed

    for n in range(1, 7):
        _gateway_no(monkeypatch, n)
        try:
            _run_ticks(monkeypatch, Fragile(), 6)
            ends.append("ok")
        except Killed:
            ends.append("killed")
    assert ends == ["killed"] * kwn.MAX_CLAIMS + ["ok"] * 3
    assert [sum(tid in line for line in lines) for tid in (ahead, poison, behind)] == [1, kwn.MAX_CLAIMS, 1]
    [said] = _comments(poison)
    assert f"{_events(poison)[-1]} (status)" in said and not _comments(ahead) + _comments(behind)
    assert len(pages) == 1 and poison in pages[0][2] and not any(_open_claims())

    with kbc.connect() as conn:   # the card itself goes on
        kb._append_event(conn, poison, "status", {"status": "later"})
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert chat.count("later") == 1


def _events(tid):
    with kbc.connect() as conn:
        return [e.id for e in kb.list_events(conn, tid) if e.kind in kwn.TERMINAL_KINDS]


def test_batches_that_were_beside_two_kills_go_out_one_by_one(one_board, monkeypatch):
    """Two gateways died with three batches open: which one did it is not known, so each gets its last try alone."""
    cards = [_card(("status", {"status": "ready"})) for _ in range(3)]
    for n in (1, 2):
        _gateway_no(monkeypatch, n)
        _killed_at(monkeypatch, settle, "unfinished", lambda: _run_ticks(monkeypatch, Chat(), 2))
    claimed, real = [], kwn._notifier_collect

    def collect(*args, **kwargs):
        got = real(*args, **kwargs)
        claimed.append(len(got))
        return got

    monkeypatch.setattr("gateway.kanban_watchers._notifier_collect", collect)
    _gateway_no(monkeypatch, 3)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 8)
    assert [chat.count(tid) for tid in cards] == [1, 1, 1] and max(claimed) == 1
    assert not any(_open_claims()) and not any(map(_comments, cards))


def test_a_put_back_the_board_keeps_refusing_is_no_dead_gateway(one_board, monkeypatch):
    tid = _card(("status", {"status": "ready"}))
    failures = [1] * (kwn.MAX_CLAIMS + 2)
    chat = Chat(fail=lambda _text: bool(failures))

    def rewind(*_args, **_kwargs):
        failures.pop()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kbn, "rewind_notify_cursor", rewind)
    _run_ticks(monkeypatch, chat, kwn.MAX_CLAIMS + 1)
    assert failures and [kbn.OpenClaim.parse(c).tries for c in _open_claims()] == [1]
    _run_ticks(monkeypatch, chat, 3)
    assert chat.count(tid) == 1 and not _comments(tid)


def test_a_claim_made_after_the_row_was_read_is_not_overwritten(one_board):
    tid = _card(("status", {"status": "first"}))
    _claimed_by(tid, "h|1:1.0")
    before = _open_claims()
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "status", {"status": "second"})
        assert kbn.claim_unseen_events_for_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1",
                                               kinds=kwn.TERMINAL_KINDS, claimant="h|2:1.0")[2] == []
    assert _open_claims() == before


@pytest.mark.parametrize("claimant, at", [("other-host|99:1.0", None), ("here|1234:5.0", 1)])
def test_news_on_a_card_with_an_open_claim_take_its_batch_along(one_board, monkeypatch, claimant, at):
    """A claimant on another computer, or one here that has hung for an hour: it cannot be told to be gone. Its batch
    waits for that, but a newer event does not erase it."""
    monkeypatch.setattr(kwn, "_claim_host", lambda: "here")
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id == "1234:5.0")
    tid = _card(("status", {"status": "first"}))
    _claimed_by(tid, claimant, at)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 2)
    assert not chat.lines and all(_open_claims())
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "status", {"status": "second"})
    _run_ticks(monkeypatch, chat, 2)
    assert [chat.count(s) for s in ("first", "second")] == [1, 1] and not any(_open_claims())


def test_news_wait_for_a_live_gateway_here_that_is_still_delivering(one_board, monkeypatch):
    monkeypatch.setattr(kwn, "_claim_host", lambda: "here")
    alive = ["1234:5.0"]
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id in alive)
    tid = _card(("status", {"status": "first"}))
    _claimed_by(tid, "here|1234:5.0")
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "status", {"status": "second"})
    chat = Chat()
    _run_ticks(monkeypatch, chat, 2)
    assert not chat.lines
    alive.clear()
    _run_ticks(monkeypatch, chat, 2)
    assert [chat.count(s) for s in ("first", "second")] == [1, 1]


def test_a_computer_whose_hostname_changed_is_the_same_computer(monkeypatch):
    names = {"Mac-Studio": "mac-studio", "mac-studio-m3u": "mac-studio"}
    monkeypatch.setattr("gateway.slash_host.fleet_host_id", lambda name: (True, names.get(name)))
    seen = []
    for hostname in ("Mac-Studio.local", "mac-studio-m3u", "unlisted.lan"):
        monkeypatch.setattr("socket.gethostname", lambda hostname=hostname: hostname)
        kwn._claim_host.cache_clear()
        seen.append(kwn.claimant_id().split("|")[0])
    kwn._claim_host.cache_clear()
    assert seen == ["mac-studio", "mac-studio", "unlisted"]


def test_a_live_claimant_without_a_start_time_is_not_gone():
    """psutil could not read the start time when the claim was made."""
    def lives(pid):
        return kwn._claimant_lives(kbn.OpenClaim(1, 2, 1, 1, f"{kwn._claim_host()}|{pid}:"))

    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    assert lives(os.getpid()) and not lives(ended.pid)


def test_a_board_made_before_open_claim_gets_the_column(one_board, monkeypatch):
    tid = _card(("status", {"status": "ready"}))
    with kbc.connect() as conn:
        path = conn.execute("PRAGMA database_list").fetchone()[2]
        conn.execute("ALTER TABLE kanban_notify_subs DROP COLUMN open_claim")
    monkeypatch.setattr(kbc, "_INITIALIZED_PATHS", set())
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert chat.count(tid) == 1
    with sqlite3.connect(path) as raw:
        assert "open_claim" in {row[1] for row in raw.execute("PRAGMA table_info(kanban_notify_subs)")}


def test_a_chat_move_during_a_delivery_does_not_repeat_the_batch(one_board, monkeypatch):
    """The batch is settled under the old chat's key; its claim must not go along to the new one."""
    tid = _card(("status", {"status": "ready"}))

    class Moving(Chat):
        async def send(self, chat_id, text, metadata=None):
            await super().send(chat_id, text, metadata)
            with kbc.connect() as conn:
                kbn.retarget_notify_subs(conn, platform="telegram", from_chat_ids=["chat-1"], to_chat_id="chat-2")

    chat = Moving()
    _run_ticks(monkeypatch, chat, 3)
    assert chat.count(tid) == 1


def test_a_claimed_event_does_not_keep_the_wake_of_a_new_one_with_its_kind(monkeypatch):
    """Read again after a kill the first event has no child to start (its retry is spent); the second one's child owns
    the kind's wake."""
    async def owned(*_args, **_kwargs):
        return True

    monkeypatch.setattr(ah, "dispatch_or_warn", owned)
    first, second = (SimpleNamespace(id=i, kind="crashed", created_at=0) for i in (1, 2))
    d = {"events": [first, second], "auto": {2: object()}, "suppressed": {1: "boomerang-claimed"}}
    task = SimpleNamespace(session_id="s")
    assert asyncio.run(ah.notifier_dispatch(None, d, {}, None, task, {"crashed"}, "text")) == set()


@pytest.mark.parametrize("platform, withheld", [("telegram", {1, 2}), ("api_server", {2})])
def test_a_block_stays_the_own_wake_of_a_subscriber_that_is_no_chat(monkeypatch, platform, withheld):
    """The claim on a block belongs to the card's chat (``dispatch_or_warn``)."""
    monkeypatch.setattr(ah.wake_queue, "claim_outcomes", lambda *_a: {1: None, 2: None})
    d = {"sub": {"task_id": "t", "platform": platform, "chat_id": "c"},
         "events": [SimpleNamespace(id=1, kind="blocked"), SimpleNamespace(id=2, kind="crashed")]}
    asyncio.run(settle.withhold_claimed(d))
    assert set(d["suppressed"]) == withheld
