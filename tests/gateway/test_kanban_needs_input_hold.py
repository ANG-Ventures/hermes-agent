"""The first needs-input page waits 20 min for the wake the same block sent (t_9edec8ad).

2026-12-29: six pages told the operator of blocks whose wake was already on its way; all six
cards were unblocked 0.5 to 13 min after the block. A card nobody is woken for still pages at once.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gateway import kanban_watchers as kw
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

CHAN = "1553876718639390760"
ORIGIN = f"origin: discord Daemonarchy / #cc-native ({CHAN}) · session s1 · 2026-12-30"
BOUND = 20 * 60  # the longest a woken block may stay untold; a wider hold must fail here


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    kb.init_db()


def _blocked(*, mode="notify+wake", platform="discord", reason="A or B?"):
    """A blocked card, its waker chat, and the time of its block."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="p4", body=ORIGIN, priority=150, assignee=None)
        if mode:
            kbn.add_notify_sub(conn, task_id=tid, platform=platform, chat_id=CHAN, delivery_mode=mode)
        assert kb.block_task(conn, tid, reason=reason, kind="needs_input")
        return tid, _block_time(conn, tid)


def _block_time(conn, tid):
    return conn.execute("SELECT MAX(created_at) FROM task_events WHERE task_id = ? AND kind IN "
                        "('blocked', 'block_loop_detected')", (tid,)).fetchone()[0]


def _tick(pager, now, *, dependency=False):
    cards, boards = kw._needs_input_cards([("default", object())], dependency)
    sent = []
    pager.observe(cards, lambda _b, item, _w: sent.append(item["task_id"]) or True, boards, now=now)
    return sent


def test_woken_block_pages_once_it_is_20_min_old_and_not_before(home):
    tid, at = _blocked()
    pager = kw._NeedsInputPager()
    assert [_tick(pager, at + age) for age in (0, 60, BOUND - 1)] == [[], [], []]
    assert _tick(pager, at + BOUND) == [tid]
    assert _tick(pager, at + BOUND + 60) == []


def test_block_answered_inside_the_hold_never_pages(home):
    tid, at = _blocked()
    pager = kw._NeedsInputPager()
    assert _tick(pager, at + 60) == []
    with kb.connect_closing() as conn:
        assert kb.unblock_task(conn, tid)
    assert _tick(pager, at + BOUND) == []


@pytest.mark.parametrize("mode,platform", [
    (None, "discord"),                 # no subscription
    ("notify", "discord"),             # a line in a chat gives no session a turn
    ("notify+wake", "api_server"),     # not a chat the notifier can wake
])
def test_card_with_no_session_to_wake_pages_at_once(home, mode, platform):
    tid, at = _blocked(mode=mode, platform=platform)
    assert _tick(kw._NeedsInputPager(), at) == [tid]


def test_hold_is_measured_from_the_block_so_a_restart_does_not_extend_it(home, tmp_path):
    tid, at = _blocked()
    state = tmp_path / "pages.json"
    assert _tick(kw._NeedsInputPager(state), at + BOUND - 1) == []
    assert _tick(kw._NeedsInputPager(state), at + BOUND) == [tid]


def test_block_stamped_in_the_future_is_not_held_past_the_bound(home):
    """A clock step must not keep a page back for as long as the clock was wrong."""
    tid, at = _blocked()
    assert _tick(kw._NeedsInputPager(), at - 3600) == [tid]


def test_a_held_card_does_not_hold_another_cards_page(home):
    held, at = _blocked()
    unwoken, _ = _blocked(mode=None)
    assert _tick(kw._NeedsInputPager(), at + 5) == [unwoken]
    assert held != unwoken


def test_new_block_gets_its_own_hold(home):
    tid, at = _blocked()
    pager = kw._NeedsInputPager()
    assert _tick(pager, at + BOUND) == [tid]
    with kb.connect_closing() as conn:
        assert kb.unblock_task(conn, tid)
        assert kb.block_task(conn, tid, reason="C or D?", kind="needs_input")
        conn.execute("UPDATE task_events SET created_at = ? WHERE id = (SELECT MAX(id) FROM task_events "
                     "WHERE task_id = ? AND kind IN ('blocked', 'block_loop_detected'))", (at + 5000, tid))
        conn.commit()
    assert _tick(pager, at + 5000 + BOUND - 1) == []
    assert _tick(pager, at + 5000 + BOUND) == [tid]


def test_dependency_wait_is_not_held(home):
    """It has no block of its own, so no wake of its own either."""
    parent, at = _blocked(mode=None)
    with kb.connect_closing() as conn:
        child = kb.create_task(conn, title="child", body=ORIGIN, priority=150, assignee=None)
        kbn.add_notify_sub(conn, task_id=child, platform="discord", chat_id=CHAN, delivery_mode="notify+wake")
        kb.link_tasks(conn, parent, child)
        conn.execute("UPDATE tasks SET status='todo', block_kind='dependency' WHERE id=?", (child,))
        conn.commit()
    assert child in _tick(kw._NeedsInputPager(), at, dependency=True)
