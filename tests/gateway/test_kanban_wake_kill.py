"""A gateway killed while it delivers a claimed batch loses no wake and runs none twice (t_4c8a6e58).

The notifier moves a subscription's cursor before it delivers. ``Killed`` ends the real notifier loop at one step, as a
SIGKILL there would (no handler of the loop catches it); a second runner is the next gateway.
"""

import asyncio
import contextlib
import itertools
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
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


def _claim(tid, claimant, *, at=None, tries=1, take_over=None):
    """``claimant`` claims the card's batch; its claim, or None when it got none."""
    with kbc.connect() as conn:
        old, new, events = kbn.claim_unseen_events_for_sub(
            conn, **_key(tid), kinds=kwn.TERMINAL_KINDS, take_over=take_over,
            stamp=f"{int(time.time()) if at is None else at}:{next(_NO)}:{tries}:{claimant}")
        row = _row(tid)
    assert not events or kbn.OpenClaim.parse(row[1]).claimant == claimant and row[0] == new
    return row[1] if events else None


_NO = itertools.count(1)


def _key(tid):
    return {"task_id": tid, "platform": "telegram", "chat_id": "chat-1"}


def _row(tid):
    with kbc.connect() as conn:
        [sub] = kbn.list_notify_subs(conn, tid)
        return sub["last_event_id"], sub["open_claim"], sub["chat_id"]


def _news(tid, status):
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "status", {"status": status})


def test_a_claim_is_taken_over_only_from_a_gateway_that_is_gone(one_board, monkeypatch):
    here, boot = kwn.claimant_id().split("|")
    live = here + "|1234:5.0"
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id == "1234:5.0")
    claimants = {"live": (live, None), "dead": (here + "|99:1.0", None), "own": (f"{here}|{boot}", None),
                 "elsewhere": ("other-host|99:1.0", None), "elsewhere, old": ("other-host|99:1.0", 1)}
    cards = {}
    for name, (claimant, at) in claimants.items():
        cards[name] = _card(("status", {"status": "ready"}))
        _claim(cards[name], claimant, at=at)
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
    _claim(idle, "h|1:1.0")
    tid = _card(("status", {"status": "first"}))
    _claim(tid, "h|1:1.0")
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
    _claim(tid, "h|1:1.0")
    before = _row(tid)
    _news(tid, "second")
    assert _claim(tid, "h|2:1.0") is None and _row(tid) == before


@pytest.mark.parametrize("claimant, at", [("other-host|99:1.0", None), ("here|1234:5.0", 1)])
def test_news_on_a_card_with_an_open_claim_take_its_batch_along(one_board, monkeypatch, claimant, at):
    """A claimant on another computer, or one here that has hung for an hour: it cannot be told to be gone. Its batch
    waits for that, but a newer event does not erase it."""
    monkeypatch.setattr(kwn, "_claim_host", lambda: "here")
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id == "1234:5.0")
    tid = _card(("status", {"status": "first"}))
    _claim(tid, claimant, at=at)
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
    _claim(tid, "here|1234:5.0")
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
        return kwn._claimant_lives(kbn.OpenClaim(1, 2, 1, 1, 1, f"{kwn._claim_host()}|{pid}:"))

    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    assert lives(os.getpid()) and not lives(ended.pid)


@pytest.mark.platforms("posix")
def test_the_batch_of_a_killed_gateway_nobody_reaped_is_delivered(one_board, monkeypatch):
    import psutil
    tid = _card(("status", {"status": "ready"}))
    gone = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        _claim(tid, f"{kwn._claim_host()}|{gone.pid}:{psutil.Process(gone.pid).create_time()}")
        chat = Chat()
        _run_ticks(monkeypatch, chat, 1)
        assert chat.count(tid) == 0   # it still delivers
        gone.kill()
        os.waitid(os.P_PID, gone.pid, os.WEXITED | os.WNOWAIT)   # ended, not reaped
        _run_ticks(monkeypatch, chat, 2)
        assert chat.count(tid) == 1
    finally:
        gone.kill()
        gone.wait()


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
    assert chat.count(tid) == 1 and _row(tid)[1:] == (None, "chat-2")


def test_a_batch_a_killed_gateway_left_goes_to_the_chat_its_card_moved_to(one_board, monkeypatch):
    tid, sent = _card(("status", {"status": "ready"})), []
    _killed_at(monkeypatch, settle, "unfinished", lambda: _run_ticks(monkeypatch, Chat(), 1))
    with kbc.connect() as conn:
        assert kbn.retarget_notify_subs(conn, platform="telegram", from_chat_ids=["chat-1"], to_chat_id="chat-2") == 1

    class Where(Chat):
        async def send(self, chat_id, text, metadata=None):
            sent.append((chat_id, tid in text))

    _run_ticks(monkeypatch, Where(), 3)
    assert sent == [("chat-2", True)] and _row(tid)[1] is None


# --- every write of ``open_claim`` compares first ---------------------------------------


def test_a_takeover_of_a_batch_that_was_settled_meanwhile_claims_nothing(one_board, caplog):
    """The tries of the old batch must not be counted on events nobody has tried yet."""
    tid = _card(("status", {"status": "first"}))
    dead = _claim(tid, "h|1:1.0", tries=2)
    with kbc.connect() as conn:
        assert kbn.advance_notify_cursor(conn, **_key(tid), new_cursor=_row(tid)[0], claim=dead)
    _news(tid, "second")
    before = _row(tid)
    with caplog.at_level("INFO"):
        assert _claim(tid, "h|2:1.0", tries=3, take_over=dead) is None
    assert _row(tid) == before and before[1] is None
    assert len([r for r in caplog.records if "is not the stored one any more" in r.getMessage()]) == 1
    assert kbn.OpenClaim.parse(_claim(tid, "h|2:1.0")).tries == 1


@pytest.mark.parametrize("settled", [False, True])
def test_a_late_end_of_a_batch_another_gateway_took_over_changes_nothing(one_board, caplog, settled):
    tid = _card(("status", {"status": "first"}))
    late = _claim(tid, "h|1:1.0")
    cursor = _row(tid)[0]
    taken = _claim(tid, "h|2:1.0", tries=2, take_over=late)
    if settled:   # and the gateway that took it is at the next batch already
        with kbc.connect() as conn:
            assert kbn.advance_notify_cursor(conn, **_key(tid), new_cursor=cursor, claim=taken)
        _news(tid, "second")
        taken = _claim(tid, "h|2:1.0")
    before = _row(tid)
    with kbc.connect() as conn, caplog.at_level("INFO"):
        assert not kbn.advance_notify_cursor(conn, **_key(tid), new_cursor=cursor, claim=late)
        assert not kbn.rewind_notify_cursor(conn, **_key(tid), claimed_cursor=cursor, old_cursor=0, claim=late)
        kbn.give_up_claim(conn, **_key(tid), claim=late, kinds=kwn.TERMINAL_KINDS)
    assert _row(tid) == before and before[1] == taken and not _comments(tid)
    assert len([r for r in caplog.records if "is not the stored one any more" in r.getMessage()]) == 3


@pytest.mark.parametrize("fails", [False, True])
def test_a_gateway_that_lost_its_batch_during_the_delivery_leaves_the_new_claim_alone(one_board, monkeypatch, fails):
    """Its settle, or its put-back, comes after the takeover; then it polls again."""
    monkeypatch.setattr(kwn, "_claimant_lives", lambda _claim: True)
    tid, other = _card(("status", {"status": "first"})), f"{kwn._claim_host()}|1234:5.0"
    taken = []

    class Slow(Chat):
        async def send(self, chat_id, text, metadata=None):
            if not taken:
                _news(tid, "second")
                taken.append(_claim(tid, other, tries=2, take_over=_row(tid)[1]))
            await super().send(chat_id, text, metadata)

    chat = Slow(fail=lambda _text: fails)
    _run_ticks(monkeypatch, chat, 3)
    assert taken[0] and _row(tid)[1] == taken[0] and len(chat.lines) == (not fails)


def test_a_settle_does_not_move_a_cursor_back_that_older_code_moved_on(one_board):
    tid = _card(("status", {"status": "first"}))
    mine, cursor = _claim(tid, "h|1:1.0"), _row(tid)[0]
    with kbc.connect() as conn:
        conn.execute("UPDATE kanban_notify_subs SET last_event_id = ?", (cursor + 5,))
        assert kbn.advance_notify_cursor(conn, **_key(tid), new_cursor=cursor, claim=mine)
    assert _row(tid)[:2] == (cursor + 5, None)


def test_open_claim_has_one_writer():
    """Its compare-and-set (``_swap_claim``) is the rule for all of them, so a second UPDATE is a second rule. Asked of
    the compiled code: every string of a module that sets the column, with the function it is in."""
    def strings(code, name):
        for const in code.co_consts:
            if isinstance(const, str):
                yield name, const
            elif hasattr(const, "co_consts"):
                yield from strings(const, const.co_name)

    writes = re.compile(r"\bSET\b[^;]*\bopen_claim\s*=|\b(?:INSERT|REPLACE)\b[^;]*\bopen_claim\b|^[^;]*, open_claim = ", re.S)
    root = Path(kbn.__file__).parents[1]
    found = {(path.stem, name)
             for package in ("gateway", "hermes_cli", "tui_gateway", "tools", "cron", "plugins")
             for path in (root / package).rglob("*.py")
             if b"open_claim" in (source := path.read_bytes())
             for name, text in strings(compile(source, str(path), "exec"), "<module>") if writes.search(text)}
    assert found == {("kanban_db_notify", "_swap_claim")}


# --- the last try is alone --------------------------------------------------------------


def test_the_last_try_that_news_led_to_is_alone_too(one_board, monkeypatch):
    """A gateway that dies while it delivers something else has not tried this batch."""
    monkeypatch.setattr(kwn, "_claimant_lives", lambda claim: claim.claimant.startswith("other-host|"))
    ahead, batch = (_card(("status", {"status": "ready"})) for _ in range(2))
    _claim(batch, "other-host|99:1.0", tries=kwn.MAX_CLAIMS - 1)
    _news(batch, "news")

    class DiesAhead(Chat):
        async def send(self, chat_id, text, metadata=None):
            if ahead in text:
                raise Killed

    with pytest.raises(Killed):
        _run_ticks(monkeypatch, DiesAhead(), 1)
    assert kbn.OpenClaim.parse(_row(batch)[1]).claimant == "other-host|99:1.0"
    _gateway_no(monkeypatch, 2)
    monkeypatch.setattr(kwn, "_claimant_lives", lambda claim: claim.claimant.startswith("other-host|"))
    chat = Chat()
    _run_ticks(monkeypatch, chat, 6)
    assert [chat.count(s) for s in (ahead, batch, "news")] == [1, 2, 1] and not _comments(batch)


def test_a_last_try_that_waits_for_news_holds_nothing_up(one_board, monkeypatch):
    monkeypatch.setattr(kwn, "_claimant_lives", lambda _claim: True)
    _claim(_card(("status", {"status": "ready"})), "other-host|99:1.0", tries=kwn.MAX_CLAIMS - 1)
    chat, runner = Chat(), batch_loss._gateway(None)
    runner.adapters = {p: chat for p in runner.adapters}
    _run_ticks(monkeypatch, chat, 1, runner)
    late = _card(("status", {"status": "ready"}))
    _run_ticks(monkeypatch, chat, 1, runner)
    assert chat.count(late) == 1


@pytest.mark.parametrize("away", [False, True])
def test_news_on_a_batch_that_kills_every_gateway_neither_reset_its_tries_nor_go_with_it(one_board, monkeypatch, away):
    monkeypatch.setattr("gateway.shutdown_forensics.start_page", lambda *a: True)
    tid, lines = _card(("status", {"status": "poison"})), []
    if away:
        _board_away(monkeypatch)

    class Fragile(Chat):
        async def send(self, chat_id, text, metadata=None):
            lines.append(text)
            if "poison" in text:
                raise Killed

    for n in range(1, 6):
        _gateway_no(monkeypatch, n)
        _news(tid, f"news-{n}")
        with contextlib.suppress(Killed):
            _run_ticks(monkeypatch, Fragile(), 6)
    assert sum("poison" in line for line in lines) == kwn.MAX_CLAIMS
    # The first was in the batch, behind the line that kills, and is given up with it.
    assert [sum(f"news-{n}" in line for line in lines) for n in range(1, 6)] == [0, 1, 1, 1, 1]
    [said] = _comments(tid)
    assert said.count("(status)") == 2 and _row(tid)[1] is None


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


@pytest.mark.parametrize("claimant, at", [("other-host|99:1.0", None), ("here|1234:5.0", 1)])
def test_a_last_try_in_other_hands_is_not_taken_over_for_news(one_board, monkeypatch, claimant, at):
    """The count stays at the cap, so each takeover would be one more last try. The claimant is on another computer,
    or hangs here for an hour; once it is gone the batch is given up, once, and the news go out."""
    pages, alive = [], ["1234:5.0"]
    monkeypatch.setattr("gateway.shutdown_forensics.start_page", lambda *a: pages.append(a) or True)
    monkeypatch.setattr(kwn, "_claim_host", lambda: "here")
    monkeypatch.setattr(gateway_status, "is_boot_id_alive", lambda boot_id: boot_id in alive)
    tid = _card(("status", {"status": "old"}))
    held = _claim(tid, claimant, at=at, tries=kwn.MAX_CLAIMS)
    chat = Chat()
    for n in range(3):
        _news(tid, f"news-{n}")
        _run_ticks(monkeypatch, chat, 3)
    assert not chat.lines and _row(tid)[1] == held
    alive.clear()
    monkeypatch.setattr(kwn, "FOREIGN_CLAIM_S", -1)
    _run_ticks(monkeypatch, chat, 4)
    assert [chat.count(s) for s in ("old", "news-0", "news-1", "news-2")] == [0, 1, 1, 1]
    assert len(pages) == len(_comments(tid)) == 1 and _row(tid)[1] is None


class DiesIn(Chat):
    """Every send fails, and the one that has ``needle`` in it ends the gateway."""

    def __init__(self, needle):
        super().__init__(fail=lambda _text: True)
        self.needle = needle

    async def send(self, chat_id, text, metadata=None):
        if self.needle in text:
            raise Killed
        await super().send(chat_id, text, metadata)


def test_put_backs_that_two_dead_gateways_left_are_not_all_last_tries(one_board, monkeypatch):
    """Both die in another card's send, right after these sends failed. Only that card's batch gets a tick of its own;
    these go out together, and with them a line that is new."""
    cards, other = [_card(("status", {"status": "ready"})) for _ in range(4)], _card(("status", {"status": "ready"}))
    for n in (1, 2):
        _gateway_no(monkeypatch, n)
        with pytest.raises(Killed):
            _run_ticks(monkeypatch, DiesIn(other), 1)
    assert [bool(_row(tid)[1]) for tid in (*cards, other)] == [False] * 4 + [True]
    cards.append(_card(("status", {"status": "ready"})))
    _gateway_no(monkeypatch, 3)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert [chat.count(tid) for tid in cards] == [1] * 5


def test_a_failed_send_is_no_try_when_gateways_die_in_another_send(one_board, monkeypatch):
    """Prism 0a99651d9432: gateways 1 and 2 die in the other card's send, only the third in this batch's own. That is
    its first or second try, not its last: the fourth gateway posts it."""
    batch, other = (_card(("status", {"status": "ready"})) for _ in range(2))
    for n, dies_in in ((1, other), (2, other), (3, batch)):
        _gateway_no(monkeypatch, n)
        with pytest.raises(Killed):
            _run_ticks(monkeypatch, DiesIn(dies_in), 3)
    _gateway_no(monkeypatch, 4)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 4)
    assert (chat.count(batch), chat.count(other)) == (1, 1) and not _comments(batch)


def test_a_last_try_that_failed_is_put_back_before_the_next_delivery(one_board, monkeypatch):
    batch, later = _card(("status", {"status": "ready"})), []
    _claim(batch, f"{kwn._claim_host()}|99:1.0", tries=kwn.MAX_CLAIMS - 1)
    _gateway_no(monkeypatch, 3)

    class FailsThenDies(Chat):
        async def send(self, chat_id, text, metadata=None):
            if later:
                raise Killed
            later.append(_card(("status", {"status": "ready"})))
            raise RuntimeError("simulated outage")

    with pytest.raises(Killed):
        _run_ticks(monkeypatch, FailsThenDies(), 4)
    _gateway_no(monkeypatch, 4)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 4)
    assert (chat.count(batch), chat.count(later[0])) == (1, 1) and not _comments(batch)
