"""``kanban.notify_chat_redirect``: a card created from a project channel subscribes
the redirect chat on every auto path, including the boomerang-wake path that skips
``kanban.cli_auto_subscribe`` (hermes_cli/kanban.py ``_maybe_cli_auto_subscribe``).

Before this knob a hermes-home cron (kanban-notify-route-sweep, every 30 min) moved
#alerts subs to Home after the fact; 3 moved on 2026-12-18 (t_99c61b3c row 2j).
"""
from __future__ import annotations

import sqlite3

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

ALERTS = "1480528231286181948"
HOME = "1502228850338435153"
GUILD = "1480524732964278294"
OTHER = "1553876718639390760"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "kanban.db"))
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    kbn._CHAT_LIVENESS_CACHE.clear()
    kb.init_db()
    db = sqlite3.connect(home / "state.db")
    db.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, session_key TEXT,"
        " chat_id TEXT, thread_id TEXT, started_at REAL, last_activity_at REAL,"
        " effective_last_active REAL)"
    )
    db.commit()
    db.close()
    import tools.kanban_tools as kt
    cfg = {"kanban": {"notify_chat_redirect": {
        f"discord:{ALERTS}": {"chat_id": HOME, "scope_id": GUILD}}}}
    monkeypatch.setattr(kt, "load_config", lambda: cfg)
    return home


def _env(monkeypatch, chat, thread=""):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", chat)
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "group")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", "u1")
    monkeypatch.setenv("HERMES_SESSION_THREAD_ID", thread)


def _subs(conn, tid):
    return [(s["chat_id"], s["thread_id"] or "") for s in kbn.list_notify_subs(conn, tid)]


def test_boomerang_create_from_alerts_subscribes_home(board, monkeypatch):
    _env(monkeypatch, ALERTS, thread="1580000000000000001")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker")
        assert kc._maybe_cli_auto_subscribe(conn, tid, boomerang_wake=True)
        assert _subs(conn, tid) == [(HOME, "")]


def test_thread_under_redirected_channel_subscribes_home(board, monkeypatch):
    """Prism ff1618bf0463. The Discord adapter's thread shape (plugins/platforms/discord/
    adapter.py build_source): chat_id AND thread_id are the thread, chat_type 'thread',
    parent_chat_id the channel. The redirect keyed on the channel must still apply."""
    thread = "1580000000000000002"
    _env(monkeypatch, thread, thread=thread)
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "thread")
    monkeypatch.setenv("HERMES_SESSION_PARENT_CHAT_ID", ALERTS)
    monkeypatch.setenv("HERMES_SESSION_SCOPE_ID", GUILD)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker")
        assert kc._maybe_cli_auto_subscribe(conn, tid, boomerang_wake=True)
        assert _subs(conn, tid) == [(HOME, "")]


def test_thread_exact_key_wins_over_parent_channel(board, monkeypatch):
    """A redirect keyed on the thread itself is matched before the parent channel's."""
    import tools.kanban_tools as kt
    thread = "1580000000000000003"
    cfg = {"kanban": {"notify_chat_redirect": {
        f"discord:{ALERTS}": {"chat_id": HOME, "scope_id": GUILD},
        f"discord:{thread}": {"chat_id": OTHER, "scope_id": GUILD}}}}
    monkeypatch.setattr(kt, "load_config", lambda: cfg)
    _env(monkeypatch, thread, thread=thread)
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "thread")
    monkeypatch.setenv("HERMES_SESSION_PARENT_CHAT_ID", ALERTS)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker")
        assert kc._maybe_cli_auto_subscribe(conn, tid, boomerang_wake=True)
        assert _subs(conn, tid) == [(OTHER, "")]


def test_inherited_notify_row_on_redirected_chat_ends_with_home_waker(board, monkeypatch):
    """Prism 2e282da38334. The parent's #alerts row is notify-only and #alerts is live, so
    the one-subscriber rule kept it and refused the redirected Home row: the child ended
    with the old ping and no waker. The redirect wins over the inherited row."""
    import time
    db = sqlite3.connect(board / "state.db")
    db.execute("INSERT INTO sessions (id, source, chat_id, started_at, last_activity_at)"
               " VALUES ('s1', 'discord', ?, ?, ?)", (ALERTS, time.time(), time.time()))
    db.commit()
    db.close()
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        kbn.add_notify_sub(conn, task_id=parent, platform="discord", chat_id=ALERTS,
                           chat_type="group", delivery_mode="notify")
        child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
        assert _subs(conn, child) == [(ALERTS, "")]  # inherited, notify-only
        _env(monkeypatch, ALERTS)
        assert kc._maybe_cli_auto_subscribe(conn, child, boomerang_wake=True)
        subs = kbn.list_notify_subs(conn, child)
        assert [(s["chat_id"], s["delivery_mode"] in kbn.NOTIFY_WAKE_MODES) for s in subs] \
            == [(HOME, True)]


def test_thread_redirected_row_is_not_thread_typed(board, monkeypatch):
    """Prism 789d15ccfc26. The Home row has no thread, so a 'thread' chat_type would make
    the wake rebuild a thread-shaped session on a channel. It is stored 'group'."""
    thread = "1580000000000000004"
    _env(monkeypatch, thread, thread=thread)
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "thread")
    monkeypatch.setenv("HERMES_SESSION_PARENT_CHAT_ID", ALERTS)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker")
        assert kc._maybe_cli_auto_subscribe(conn, tid, boomerang_wake=True)
        [sub] = kbn.list_notify_subs(conn, tid)
        assert (sub["chat_id"], sub["chat_type"]) == (HOME, "group")
        assert (sub["delivery_metadata"] or {}).get("chat_type") in (None, "group")


def _live(board, chat):
    import time
    db = sqlite3.connect(board / "state.db")
    db.execute("INSERT INTO sessions (id, source, chat_id, started_at, last_activity_at)"
               " VALUES (?, 'discord', ?, ?, ?)", (f"s-{chat}", chat, time.time(), time.time()))
    db.commit()
    db.close()


@pytest.mark.parametrize("inherited", ["sibling_thread", "other_redirected_channel"])
def test_inherited_row_redirected_to_same_home_is_dropped(board, monkeypatch, inherited):
    """Prism 6b3f440643e1. The inherited row may sit on a sibling thread of the redirected
    channel, or on another channel redirected to the same Home; both are rows the redirect
    moves to this destination, so they lose to it and the child ends with a Home waker."""
    import tools.kanban_tools as kt
    cfg = {"kanban": {"notify_chat_redirect": {
        f"discord:{ALERTS}": {"chat_id": HOME, "scope_id": GUILD},
        f"discord:{OTHER}": {"chat_id": HOME, "scope_id": GUILD}}}}
    monkeypatch.setattr(kt, "load_config", lambda: cfg)
    sibling = "1580000000000000005"
    row_chat = sibling if inherited == "sibling_thread" else OTHER
    _live(board, row_chat)
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        kbn.add_notify_sub(conn, task_id=parent, platform="discord", chat_id=row_chat,
                           thread_id=sibling if inherited == "sibling_thread" else None,
                           chat_type="thread" if inherited == "sibling_thread" else "group",
                           delivery_mode="notify",
                           delivery_metadata={"parent_chat_id": ALERTS}
                           if inherited == "sibling_thread" else None)
        child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
        assert [s["chat_id"] for s in kbn.list_notify_subs(conn, child)] == [row_chat]
        _env(monkeypatch, ALERTS)
        assert kc._maybe_cli_auto_subscribe(conn, child, boomerang_wake=True)
        subs = kbn.list_notify_subs(conn, child)
        assert [(s["chat_id"], s["delivery_mode"] in kbn.NOTIFY_WAKE_MODES) for s in subs] \
            == [(HOME, True)]


def test_unlisted_chat_is_unchanged(board, monkeypatch):
    _env(monkeypatch, OTHER)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker")
        assert kc._maybe_cli_auto_subscribe(conn, tid, boomerang_wake=True)
        assert _subs(conn, tid) == [(OTHER, "")]
