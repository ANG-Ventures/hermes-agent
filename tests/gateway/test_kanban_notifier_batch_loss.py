"""A claimed batch is neither lost nor posted twice (t_5aae3059).

The notifier moves a subscription's cursor BEFORE it reads and sends. Every test here drives the real loop
(``GatewayRunner._kanban_notifier_watcher``) over a real board, breaks one step after the claim, and counts what the
chat got.
"""

import asyncio
import importlib
import json
import logging
import sqlite3
import subprocess
import time
from types import SimpleNamespace

import pytest
import yaml

from gateway import kanban_alerts_home, kanban_lifecycle_inbox, kanban_notifier_settle, kanban_notify_failures, kanban_notify_suppress
from gateway.config import Platform
from gateway.kanban_watchers_notifier import _Collector
from gateway.run import GatewayRunner
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from hermes_constants import get_hermes_home


class Chat:
    """Push adapter: records each posted line and wake; ``fail(text)`` true = that send reports failure."""

    def __init__(self, fail=lambda text: False):
        self.lines, self.wakes, self.fail = [], [], fail

    async def send(self, chat_id, text, metadata=None):
        if self.fail(text):
            raise RuntimeError("simulated outage")
        self.lines.append(text)

    async def handle_message(self, event):
        self.wakes.append(event.text)
        event._gateway_accepted = True

    def count(self, needle):
        return sum(needle in line for line in self.lines)


def _gateway(chat):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.adapters = {Platform.TELEGRAM: chat}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def _run_ticks(monkeypatch, chat, ticks, runner=None):
    """``ticks`` ticks of one gateway process: a new one, or ``runner`` going on."""
    runner = runner or _gateway(chat)
    runner._running = True
    real_sleep, slept = asyncio.sleep, []

    async def fake_sleep(delay):
        if delay == 1:      # the pause that ends a tick (the start-up delay is 5)
            slept.append(delay)
            runner._running = len(slept) < ticks
        await real_sleep(0)

    with monkeypatch.context() as patched:
        patched.setattr(asyncio, "sleep", fake_sleep)
        asyncio.run(runner._kanban_notifier_watcher(interval=1))


def _card(*events, board=None, mode="notify"):
    """A subscribed card with ``events`` = ``(kind, payload)`` on it."""
    conn = kbc.connect(board=board)
    try:
        tid = kb.create_task(conn, boomerang_wake=False, title="t", assignee="worker",
                             session_id="agent:main:telegram:dm:chat-1")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1", chat_type="dm",
                           delivery_mode=mode)
        for kind, payload in events:
            kb._append_event(conn, tid, kind, payload)
        return tid
    finally:
        conn.close()


def _event_id(tid, kind):
    conn = kbc.connect()
    try:
        return conn.execute("SELECT id FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind)).fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def one_board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    kb.init_db()


def _fail_once(monkeypatch, owner, name, exc):
    real, calls = getattr(owner, name), []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise exc
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, flaky)
    return calls


@pytest.mark.parametrize("owner, name", [(kanban_notify_suppress, "card_context"), (kb, "get_task")])
def test_a_failed_read_after_the_claim_does_not_lose_the_batch(one_board, monkeypatch, owner, name):
    tid = _card(("completed", {"summary": "shipped"}), mode="notify+wake")
    calls = _fail_once(monkeypatch, owner, name, sqlite3.OperationalError("disk I/O error"))
    chat = Chat()
    _run_ticks(monkeypatch, chat, 2)
    assert calls, "the read that fails was never reached"
    assert chat.count(tid) == 1


@pytest.mark.parametrize("payload", ["[1, 2]", '"text"', "7"])
def test_a_payload_that_is_no_object_costs_no_line(one_board, monkeypatch, caplog, payload):
    bad = _card(("crashed", {}), ("status", {"status": "ready"}))
    good = _card(("status", {"status": "ready"}))
    ev_id = _event_id(bad, "crashed")
    with kbc.connect() as conn:
        conn.execute("UPDATE task_events SET payload = ? WHERE id = ?", (payload, ev_id))
    chat = Chat()
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        _run_ticks(monkeypatch, chat, 1)
    assert (chat.count(bad), chat.count(good)) == (2, 1)
    assert any(f"event {ev_id} " in r.getMessage() for r in caplog.records)


def test_an_event_that_cannot_be_rendered_costs_only_itself(one_board, monkeypatch, caplog):
    """An object with a value no line can be made of. The other cards post on the same tick; the card's own later
    line posts once the event is given up, and the line before it is not posted again."""
    bad = _card(("status", {"status": "first"}), ("stalled", {"progress_age_seconds": "soon"}),
                ("status", {"status": "last"}))
    good = _card(("status", {"status": "ready"}))
    chat = Chat()
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 1, runner)
    assert (chat.count("first"), chat.count(good)) == (1, 1)
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        _run_ticks(monkeypatch, chat, 13, runner)
    assert (chat.count("first"), chat.count("last"), chat.count(good)) == (1, 1, 1)
    assert any(f"event {_event_id(bad, 'stalled')} " in r.getMessage() for r in caplog.records)


def test_a_board_that_fails_does_not_lose_the_other_boards_lines(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    kb.init_db()
    cards = []
    for slug in ("aa", "mm", "zz"):
        kb.create_board(slug)
        cards.append(_card(("status", {"status": "ready"}), board=slug))
    real, listed = kbn.list_notify_subs, []

    def second_board_fails(conn, *args, **kwargs):
        subs = real(conn, *args, **kwargs)
        if subs:
            listed.append(subs[0]["task_id"])
            if len(listed) == 2:
                raise sqlite3.OperationalError("database disk image is malformed")
        return subs

    monkeypatch.setattr(kbn, "list_notify_subs", second_board_fails)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert [chat.count(tid) for tid in cards] == [1, 0, 1], "the failing board is the second one read"
    _run_ticks(monkeypatch, chat, 1)
    assert [chat.count(tid) for tid in cards] == [1, 1, 1]


def test_a_failed_send_repeats_no_posted_line_and_keeps_the_wake(one_board, monkeypatch):
    """The first line posts, the second fails once. The retry posts from the second on, and its wake still names the
    first event: the wake goes out only with the whole batch, so a cursor put past the first would drop it."""
    _card(("timed_out", {"limit_seconds": 60}), ("status", {"status": "second"}), ("status", {"status": "third"}),
          mode="notify+wake")
    outage = ["second"]
    chat = Chat(fail=lambda text: bool(outage) and outage[0] in text and bool(outage.pop()))
    _run_ticks(monkeypatch, chat, 3)
    assert not outage, "the send never failed"
    assert [chat.count(needle) for needle in ("exceeded max_runtime", "second", "third")] == [1, 1, 1]
    assert len(chat.wakes) == 1


def test_an_event_passed_over_on_a_failed_try_is_not_taken_for_posted(one_board, monkeypatch):
    """First try: the card's #alerts home is to be woken for the block, so no line is posted for it; the later
    status line posts; the wake fails. Second try: that home is gone and the block needs its line."""
    tid = _card(("blocked", {"reason": "which region?", "kind": "needs_input"}), ("status", {"status": "later"}),
                mode="notify+wake")
    with kbc.connect() as conn:
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))  # else the wake is stale and dropped
    homes = [SimpleNamespace(session_id="alerts-home")]
    monkeypatch.setattr(kanban_alerts_home, "live_alerts_home", lambda *a, **kw: homes.pop() if homes else None)

    async def not_taken(*args, **kwargs):
        raise RuntimeError("the home did not take the wake")

    monkeypatch.setattr(kanban_alerts_home, "wake_home", not_taken)
    chat = Chat()
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 1, runner)
    assert (chat.count("which region?"), chat.count("later")) == (0, 1)
    _run_ticks(monkeypatch, chat, 1, runner)
    assert (chat.count("which region?"), chat.count("later")) == (1, 1)


def test_an_event_given_up_for_one_chat_still_posts_in_another(one_board, monkeypatch):
    """Chat 1's line can never be made; chat 2 is down until the tick on which chat 1's event is given up."""
    tid = _card()
    with kbc.connect() as conn:
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-2", chat_type="dm", also=True)
        kb._append_event(conn, tid, "status", {"status": "ready"})
    real = kanban_lifecycle_inbox.foreign_card

    def broken_for_chat_1(kind, home_res, sub):
        if sub["chat_id"] == "chat-1":
            raise RuntimeError("no route")
        return real(kind, home_res, sub)

    monkeypatch.setattr(kanban_lifecycle_inbox, "foreign_card", broken_for_chat_1)
    down = [1] * 11
    chat = Chat(fail=lambda text: bool(down) and bool(down.pop()))
    _run_ticks(monkeypatch, chat, 13)
    assert not down
    assert chat.count(tid) == 1


def test_a_fault_outside_the_lines_never_gives_the_batch_up(one_board, monkeypatch):
    _card(("timed_out", {"limit_seconds": 60}), ("status", {"status": "ready"}), mode="notify+wake")
    faults = [1] * 12

    def lookup(*args, **kwargs):
        if faults:
            faults.pop()
            raise OSError("session store unreadable")

    monkeypatch.setattr(kanban_alerts_home, "live_alerts_home", lookup)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 13)
    assert not faults
    assert (len(chat.lines), len(chat.wakes)) == (2, 1)


def test_only_an_events_own_failures_count_towards_giving_it_up(one_board, monkeypatch):
    """Eleven ticks break before the lines, the twelfth at the first event, the thirteenth at the second. Neither
    event has failed more than once, so both lines post."""
    tid = _card(("status", {"status": "first"}), ("status", {"status": "second"}), mode="notify+wake")
    before, at_line = [1] * 11, ["first", "second"]
    real = kanban_lifecycle_inbox.foreign_card

    def lookup(*args, **kwargs):
        if before:
            before.pop()
            raise OSError("session store unreadable")

    calls = []

    def foreign_card(kind, home_res, sub):
        calls.append(kind)
        # One call per line: the first call of the tick is the first event, the second call the second event.
        if at_line == ["first", "second"] or (at_line == ["second"] and len(calls) == 3):
            at_line.pop(0)
            raise RuntimeError("no route")
        return real(kind, home_res, sub)

    monkeypatch.setattr(kanban_alerts_home, "live_alerts_home", lookup)
    monkeypatch.setattr(kanban_lifecycle_inbox, "foreign_card", foreign_card)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 14)
    assert not before and not at_line
    assert (chat.count("first"), chat.count("second"), chat.count(tid)) == (1, 1, 2)


def test_a_lane_notice_planned_again_still_names_the_card_that_broke(one_board, monkeypatch):
    """Two cards fail for one cause. The first, which carries the notice, breaks at an earlier event; the second's
    notice then opens the lane's quiet window, so it has to name both."""
    first = _card(("stalled", {"progress_age_seconds": "soon"}), ("crashed", {"error": "worker unavailable"}))
    second = _card(("crashed", {"error": "worker unavailable"}))
    chat = Chat()
    _run_ticks(monkeypatch, chat, 14)
    notices = [line for line in chat.lines if "worker unavailable" in line]
    assert len(notices) == 1 and first in notices[0] and second in notices[0]


def test_a_line_held_for_the_digest_survives_a_restart_before_the_retry(one_board, monkeypatch, tmp_path):
    """The review line is held in memory for the lifecycle digest, the status send after it fails, and the gateway
    restarts: the new process holds nothing and must make the review line again."""
    out = tmp_path / "digest.jsonl"
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(
        {"kanban": {"lifecycle_channel": f"file:{out}", "lifecycle_digest_seconds": 900}}), encoding="utf-8")
    tid = _card(("review_requested", {"summary": "PR ready"}), ("status", {"status": "ready"}))
    outage = [1]
    chat = Chat(fail=lambda text: bool(outage) and bool(outage.pop()))
    _run_ticks(monkeypatch, chat, 1)
    assert not outage and not chat.lines
    restarted = _gateway(chat)
    _run_ticks(monkeypatch, chat, 1, restarted)
    asyncio.run(restarted._kanban_lifecycle_digest.flush(time.time(), force=True))
    assert len(chat.lines) == 1
    assert sum(tid in json.loads(line)["text"] for line in out.read_text(encoding="utf-8").splitlines()) == 1


def _board_away(monkeypatch, timed_out=()):
    """The board's home is played by this process: every question to it runs its reader here, through JSON. The ssh
    call of each reader named in ``timed_out`` gets no answer in time, once."""
    away = [kco.Pointer(kco.AWAY, "b", "b")]
    timed_out = list(timed_out)
    monkeypatch.setattr(kco, "away", lambda: away[0])

    def send(pointer, verb, payload, **_kwargs):
        ask = json.loads(json.dumps(payload))
        if ask["reader"] in timed_out:
            timed_out.remove(ask["reader"])
            raise subprocess.TimeoutExpired("ssh", 600)
        module, name = kco.READERS[ask["reader"]].split(":")
        away[0] = None
        try:
            answer = getattr(importlib.import_module(module), name)(**ask["kwargs"])
        finally:
            away[0] = pointer
        return subprocess.CompletedProcess("ssh", 0, stdout=json.dumps(answer), stderr="")

    monkeypatch.setattr(kco, "_send", send)
    return timed_out


def test_with_the_board_away_an_unread_input_costs_no_claim(one_board, monkeypatch):
    cards = [_card(("status", {"status": "ready"})) for _ in range(2)]
    _board_away(monkeypatch)
    _fail_once(monkeypatch, _Collector, "_local_inputs", sqlite3.OperationalError("disk I/O error"))
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert sorted(chat.count(tid) for tid in cards) == [0, 1]
    _run_ticks(monkeypatch, chat, 1)
    assert [chat.count(tid) for tid in cards] == [1, 1]


def test_with_the_board_away_a_facts_call_that_times_out_costs_no_claim(one_board, monkeypatch):
    cards = [_card(("status", {"status": "ready"})) for _ in range(2)]
    timed_out = _board_away(monkeypatch, timed_out=["notify-facts"])
    chat = Chat()
    _run_ticks(monkeypatch, chat, 2)
    assert not timed_out, "the call that times out was never made"
    assert [chat.count(tid) for tid in cards] == [1, 1]


def _crash(tid):
    with kbc.connect() as conn:
        kb._append_event(conn, tid, "crashed", {"error": "worker unavailable"})


def test_a_crash_that_is_posted_already_does_not_silence_a_new_cards(one_board, monkeypatch):
    """A's crash line is out and the line after it fails, so A's batch comes again. The lane's quiet window has ended
    by then, and B, collected after A, has crashed for the same cause."""
    a, b = _card(("crashed", {"error": "worker unavailable"}), ("status", {"status": "later"})), _card()
    outage = ["later"]
    chat = Chat(fail=lambda text: bool(outage) and outage[0] in text and bool(outage.pop()))
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 1, runner)
    assert not outage and chat.count("worker unavailable") == 1
    _crash(b)
    late = time.time() + kanban_notify_failures.LANE_WINDOW_SECONDS + 1
    monkeypatch.setattr(kanban_notify_failures, "time", SimpleNamespace(time=lambda: late))
    _run_ticks(monkeypatch, chat, 1, runner)
    notices = [line for line in chat.lines if "worker unavailable" in line]
    assert [(a in line, b in line) for line in notices] == [(True, False), (False, True)]
    assert chat.count("later") == 1


def test_a_crash_whose_line_was_given_up_does_not_silence_a_new_cards(one_board, monkeypatch):
    """A's own crash line can never be made. The lane notice that B carries names A too: nothing else does."""
    a = _card(("crashed", {"error": "worker unavailable"}), ("status", {"status": "later"}))
    b = _card()
    real = kanban_notify_failures.format_failure_notice

    def not_for_a(*args, **kwargs):
        if kwargs["task_id"] == a:
            raise RuntimeError("no line")
        return real(*args, **kwargs)

    monkeypatch.setattr(kanban_notify_failures, "format_failure_notice", not_for_a)
    chat = Chat()
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 12, runner)
    assert not chat.lines
    _crash(b)
    _run_ticks(monkeypatch, chat, 1, runner)
    [notice] = [line for line in chat.lines if "worker unavailable" in line]
    assert a in notice and b in notice and chat.count("later") == 1


def test_a_wake_only_cards_crash_does_not_silence_a_notify_cards(one_board, monkeypatch):
    """Both crash for one cause in one tick and the wake-only card, which posts no line, is collected first. The
    lane's one line was its to carry, so nobody posted it."""
    crash = ("crashed", {"error": "worker unavailable"})
    a, b = _card(crash, mode="wake"), _card(crash)
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    [notice] = [line for line in chat.lines if "worker unavailable" in line]
    assert a in notice and b in notice


def test_a_crash_a_notice_covered_posts_no_line_of_its_own(one_board, monkeypatch):
    """One notice names A, which crashed twice, and B. A later line of each batch fails, and both come again when the
    lane's quiet window has ended."""
    crash = ("crashed", {"error": "worker unavailable"})
    a, b = _card(crash, crash, ("status", {"status": "later"})), _card(crash, ("status", {"status": "later"}))
    down = [1, 1]
    chat = Chat(fail=lambda text: "later" in text and bool(down) and bool(down.pop()))
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 1, runner)
    late = time.time() + kanban_notify_failures.LANE_WINDOW_SECONDS + 1
    monkeypatch.setattr(kanban_notify_failures, "time", SimpleNamespace(time=lambda: late))
    _run_ticks(monkeypatch, chat, 1, runner)
    [notice] = [line for line in chat.lines if "worker unavailable" in line]
    assert a in notice and b in notice and not down and chat.count("later") == 2


@pytest.mark.parametrize("breaks", ["the send fails", "the delivery raises"])
def test_a_gateway_that_stops_midway_ends_the_deliveries_that_wait(one_board, monkeypatch, breaks):
    """``_running`` goes False as the first of three deliveries breaks. All three are claimed: the other two go out and
    are settled, the first is put back for the next gateway."""
    cards = [_card(("status", {"status": "ready"})) for _ in range(3)]
    stopped, real = [], kanban_lifecycle_inbox.foreign_card

    def stop_once():
        if not stopped:
            stopped.append(1)
            runner._running = False
            return True
        return False

    def foreign_card(kind, home_res, sub):
        if breaks == "the delivery raises" and stop_once():
            raise RuntimeError("no route")
        return real(kind, home_res, sub)

    monkeypatch.setattr(kanban_lifecycle_inbox, "foreign_card", foreign_card)
    chat = Chat(fail=lambda text: breaks == "the send fails" and stop_once())
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 5, runner)
    assert stopped and [chat.count(tid) for tid in cards] == [0, 1, 1]
    rows = _subs()
    assert [rows[tid]["open_claim"] for tid in cards] == [None] * 3
    assert [rows[tid]["last_event_id"] >= _event_id(tid, "status") for tid in cards] == [False, True, True]
    _run_ticks(monkeypatch, chat, 2)
    assert [chat.count(tid) for tid in cards] == [1, 1, 1]


def _subs():
    with kbc.connect() as conn:
        return {sub["task_id"]: sub for sub in kbn.list_notify_subs(conn)}


def test_the_put_backs_of_one_tick_share_one_write(one_board, monkeypatch):
    cards = [_card(("status", {"status": "ready"})) for _ in range(5)]
    writes, real, down = [], kb.write_txn, [1] * 5

    def write_txn(*args, **kwargs):
        writes.append(len(down))
        return real(*args, **kwargs)

    monkeypatch.setattr(kb, "write_txn", write_txn)
    chat = Chat(fail=lambda _text: bool(down) and bool(down.pop()))
    runner = _gateway(chat)
    _run_ticks(monkeypatch, chat, 1, runner)
    assert not down and len([left for left in writes if left < 5]) == 1
    _run_ticks(monkeypatch, chat, 1, runner)
    assert [chat.count(tid) for tid in cards] == [1] * 5


def test_a_claim_the_board_will_not_take_back_stops_no_other(one_board, monkeypatch, caplog):
    cards = [_card(("status", {"status": "ready"})) for _ in range(3)]
    with kbc.connect() as conn:
        conn.execute("CREATE TRIGGER refuses BEFORE UPDATE OF last_event_id ON kanban_notify_subs "
                     f"WHEN NEW.task_id = '{cards[1]}' AND NEW.last_event_id < OLD.last_event_id "
                     "BEGIN SELECT RAISE(ABORT, 'this row is not put back'); END")
    down = [1] * 3
    chat = Chat(fail=lambda _text: bool(down) and bool(down.pop()))
    runner = _gateway(chat)
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        _run_ticks(monkeypatch, chat, 1, runner)
    rows = _subs()
    assert [bool(rows[tid]["open_claim"]) for tid in cards] == [False, True, False]
    assert [cards[1] in r.getMessage() for r in caplog.records if "not put back" in r.getMessage()] == [True]
    _run_ticks(monkeypatch, chat, 1, runner)
    assert [chat.count(tid) for tid in cards] == [1, 1, 1]


@pytest.mark.parametrize("raises", [False, True])
def test_a_put_back_does_not_wait_for_a_long_tick(one_board, monkeypatch, raises):
    """A gateway killed during slow sends would leave every claim that waits as one its next has to try again. The second
    delivery is the slow one; ``raises``: it ends with an exception."""
    clock = [0.0]
    monkeypatch.setattr(kanban_notifier_settle, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    first, second, third = (_card(("status", {"status": "ready"})) for _ in range(3))
    seen, real = [], kanban_lifecycle_inbox.foreign_card

    def foreign_card(kind, home_res, sub):
        if sub["task_id"] == second:
            clock[0] += kanban_notifier_settle.PUT_BACK_WAIT_S
            if raises:
                raise RuntimeError("no route")
        return real(kind, home_res, sub)

    def fail(text):
        if third in text:
            seen.append(_subs()[first]["open_claim"])
        return first in text

    monkeypatch.setattr(kanban_lifecycle_inbox, "foreign_card", foreign_card)
    _run_ticks(monkeypatch, Chat(fail=fail), 1)
    assert seen == [None]


@pytest.mark.parametrize("record", ["off", "shadow", "on"])
@pytest.mark.parametrize("mode", ["wake", "notify+wake"])
def test_a_wake_the_chats_queue_refuses_is_kept(one_board, monkeypatch, mode, record):
    """t_2ee46d84, Prism 7dbfc34c9e47: the chat is alive and its saved queue refuses the wake for longer than the
    notifier's 12 strikes. The wake arrives once the queue takes it, and the line beside it is posted once."""
    from persistence.core.errors import AuthorityRefusal

    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"records": {"owed_wakes": record}}), encoding="utf-8")
    _card(("timed_out", {"limit_seconds": 60}), mode=mode)
    refusals = [1] * 13

    class Refusing(Chat):
        async def handle_message(self, event):
            if refusals:
                refusals.pop()
                raise AuthorityRefusal("stale_epoch")
            await super().handle_message(event)

    chat = Refusing()
    _run_ticks(monkeypatch, chat, 16)
    assert not refusals
    assert len(chat.wakes) == 1
    assert len(chat.lines) == (mode == "notify+wake")


@pytest.mark.parametrize("record", ["off", "on"])
def test_a_chat_that_never_accepts_is_not_asked_forever(one_board, monkeypatch, record):
    """No refusal is named: that is a failed delivery, and the notifier's 12 strikes bound it."""
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"records": {"owed_wakes": record}}), encoding="utf-8")
    _card(("timed_out", {"limit_seconds": 60}), mode="wake")
    asked = []

    class Deaf(Chat):
        async def handle_message(self, event):
            asked.append(1)

    _run_ticks(monkeypatch, Deaf(), 16)
    assert len(asked) == 12


@pytest.mark.parametrize("kind", ["completed", "review_requested"])
def test_the_chat_notice_names_the_model_that_really_ran(one_board, monkeypatch, kind):
    line = "Ran on gpt-6.2-sol instead of claude-opus-5-6 from 14:07: rate limit"
    _card((kind, {"summary": "shipped", "ran_on": line}))
    chat = Chat()
    _run_ticks(monkeypatch, chat, 1)
    assert chat.count(f"\nshipped\n{line}") == 1
