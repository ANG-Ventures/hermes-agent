"""A claimed batch is neither lost nor posted twice (t_5aae3059).

The notifier moves a subscription's cursor BEFORE it reads and sends. Every test here drives the real loop
(``GatewayRunner._kanban_notifier_watcher``) over a real board, breaks one step after the claim, and counts what the
chat got.
"""

import asyncio
import logging
import sqlite3

import pytest

from gateway import kanban_notify_suppress
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn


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


def _run_ticks(monkeypatch, chat, ticks):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: chat}
    runner._kanban_dispatcher_lock_handle = object()
    real_sleep, slept = asyncio.sleep, []

    async def fake_sleep(delay):
        if delay == 1:      # the pause that ends a tick (the start-up delay is 5)
            slept.append(delay)
            runner._running = len(slept) < ticks
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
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
    _run_ticks(monkeypatch, chat, 1)
    assert (chat.count("first"), chat.count(good)) == (1, 1)
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        _run_ticks(monkeypatch, chat, 13)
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
