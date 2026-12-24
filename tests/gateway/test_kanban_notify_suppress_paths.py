"""Notifier + owner-wake integration of kanban.notify_suppress (t_4c7da648).

The predicate's unit coverage is ``test_kanban_notify_suppress.py``; this file drives
the real notifier tick and the owner-wake tick against a temp board.
"""
from __future__ import annotations

import asyncio
import json

import pytest
import yaml

from gateway import kanban_home_route as hr
from gateway import kanban_notify_suppress as ns
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from hermes_constants import get_hermes_home

HOME_SID = "20261011_000000_home"
CHAT = "chat-home"
THREAD_SID = "20261011_000000_thread"
THREAD = "1558761637211803680"


class Adapter:
    def __init__(self):
        self.sent, self.handled = [], []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


def test_receipt_names_the_suppressed_events_reviewer(board):
    """t_9fc68c9f: a hold hand-back's receipt must not read as the later hand-off to the operator."""
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "review_requested", {"reviewer": "_review-hold"})
            kb._append_event(conn, tid, "completed", {"summary": "s"})
        for ev in [e for e in kb.list_events(conn, tid) if e.kind in ("review_requested", "completed")]:
            assert ns.record_suppressed(None, tid, ev, "review-hold", "notifier-wake")
        got = {e.payload["kind"]: e.payload["reviewer"] for e in kb.list_events(conn, tid) if e.kind == ns.EVENT_KIND}
    assert got == {"review_requested": "_review-hold", "completed": None}


def _cfg(**kanban):
    path = get_hermes_home() / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    cfg.setdefault("kanban", {}).update(kanban)
    path.write_text(yaml.safe_dump(cfg))
    from hermes_cli import config as _c
    for name in ("_invalidate_config_cache", "invalidate_config_cache"):
        fn = getattr(_c, name, None)
        if callable(fn):
            fn()


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    for var in ("HERMES_KANBAN_BOARD", "HERMES_SESSION_ID", "HERMES_PROFILE_NAME", "HERMES_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    # the home session's state.db row: a discord group chat on the default profile
    rows = {HOME_SID: {"session_key": f"agent:main:discord:group:{CHAT}:u1", "profile_name": "default",
                       "origin_json": json.dumps({"platform": "discord", "chat_id": CHAT, "chat_type": "group",
                                                  "user_id": "u1"})},
            # t_d654c294: a Discord thread session; origin and sub rows both carry thread_id == chat_id
            THREAD_SID: {"session_key": f"agent:main:discord:thread:{THREAD}:{THREAD}", "profile_name": "default",
                         "origin_json": json.dumps({"platform": "discord", "chat_id": THREAD,
                                                    "thread_id": THREAD, "chat_type": "thread",
                                                    "user_id": "u1"})}}
    monkeypatch.setattr(hr, "read_session_row", lambda sid: rows.get(sid))
    return tmp_path


def _runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.DISCORD: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    runner._active_profile_name = lambda: "default"
    return runner


async def _one_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _card(conn, *, chat=CHAT):
    tid = kb.create_task(conn, boomerang_wake=False, title="self close", assignee="worker", session_id=HOME_SID)
    kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat, chat_type="group",
                       user_id="u1", delivery_mode="notify+wake")
    return tid


def _events(conn, tid, kind):
    return [e for e in kb.list_events(conn, tid) if e.kind == kind]


def test_operator_self_close_posts_nothing_and_leaves_receipt(board, monkeypatch):
    conn = kbc.connect()
    try:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=[HOME_SID], profile="default", surface="gateway"):
            kb.complete_task(conn, tid, summary="closed by the operator itself")
        assert _events(conn, tid, "completed")[0].actor_session_id == HOME_SID
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.sent == [], adapter.sent          # no chat line
    assert adapter.handled == []                     # no wake turn
    conn = kbc.connect()
    try:
        receipts = _events(conn, tid, ns.EVENT_KIND)
        assert len(receipts) == 1
        assert receipts[0].payload["reason"] in ("self-session", "self-operator")
        assert receipts[0].payload["path"] == "notifier"
        # the cursor advanced: the event is consumed, not re-claimed next tick
        _, unseen = kbn.unseen_events_for_sub(conn, task_id=tid, platform="discord", chat_id=CHAT,
                                              kinds=["completed"])
        assert unseen == []
    finally:
        conn.close()


def test_worker_review_requested_still_posts_and_wakes(board, monkeypatch):
    conn = kbc.connect()
    try:
        tid = _card(conn)
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        with kb.mutation_actor(session_ids=["20261011_000001_worker"], profile="worker", surface="worker"):
            assert kb.request_review(conn, tid, summary="PR open", expected_run_id=run_id) is True
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and "review" in adapter.sent[0]["text"].lower()
    assert len(adapter.handled) == 1
    conn = kbc.connect()
    try:
        assert _events(conn, tid, ns.EVENT_KIND) == []
    finally:
        conn.close()


def test_kill_switch_restores_the_echo(board, monkeypatch):
    _cfg(notify_suppress={"enabled": False})
    conn = kbc.connect()
    try:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=[HOME_SID], profile="default", surface="gateway"):
            kb.complete_task(conn, tid, summary="closed by the operator itself")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1                    # the passive line is back
    conn = kbc.connect()
    try:
        assert _events(conn, tid, ns.EVENT_KIND) == []
    finally:
        conn.close()


def test_worker_completed_is_not_suppressed(board, monkeypatch):
    conn = kbc.connect()
    try:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=["20261011_000001_worker"], profile="worker", surface="worker"):
            kb.complete_task(conn, tid, summary="worker finished")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and len(adapter.handled) == 1


def test_foreign_subscriber_gets_no_echo_of_the_home_operators_close(board, monkeypatch):
    """t_68aa9e4a (supersedes Prism 03f8b8156055 for the home's OWN events): another chat
    subscribed to the card is not the home, but the home session made this close itself, so it
    is no news. No line, no inbox item, no wake; one wake receipt. The line-suppression rule
    (t_4c7da648) still applies only in the home chat: its receipt is not written here."""
    conn = kbc.connect()
    try:
        tid = _card(conn, chat="chat-other")
        with kb.mutation_actor(session_ids=[HOME_SID], profile="default", surface="gateway"):
            kb.complete_task(conn, tid, summary="closed by the home operator")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.sent == [] and adapter.handled == []
    conn = kbc.connect()
    try:
        receipts = _events(conn, tid, ns.EVENT_KIND)
        assert [(r.payload["reason"], r.payload["path"]) for r in receipts] == [(ns.REASON_OWN_ECHO, "notifier-wake")]
    finally:
        conn.close()


def test_kill_switch_is_read_from_the_real_config_file(board, monkeypatch):
    """Prism 2637ae1a04f9: the loader import must resolve; prove the knob through config.yaml."""
    _cfg(notify_suppress={"enabled": False})
    assert ns.resolve_config().enabled is False
    _cfg(notify_suppress={"enabled": True, "self_window_min": 5, "kinds": ["completed"]})
    cfg = ns.resolve_config()
    assert cfg.enabled is True and cfg.self_window_s == 300 and cfg.kinds == {"completed"}


def test_receipt_failure_keeps_the_event_deliverable(board, monkeypatch):
    """Prism 91fac1e92097: no persisted notify_suppressed row -> the line and wake go out."""
    monkeypatch.setattr(ns, "record_suppressed", lambda *a, **k: False)
    conn = kbc.connect()
    try:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=[HOME_SID], profile="default", surface="gateway"):
            kb.complete_task(conn, tid, summary="closed by the operator itself")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and len(adapter.handled) == 1


def _thread_card(conn, *, chat=THREAD, thread=THREAD):
    tid = kb.create_task(conn, boomerang_wake=False, title="thread self close", assignee="worker", session_id=THREAD_SID)
    kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat, thread_id=thread,
                       chat_type="thread", user_id="u1", delivery_mode="notify+wake")
    return tid


def test_thread_home_operator_self_close_is_suppressed(board, monkeypatch):
    """t_d654c294: a Discord-thread sub keeps thread_id == chat_id while the home target
    normalises it to ""; the home check must still see the sub as the home chat."""
    conn = kbc.connect()
    try:
        tid = _thread_card(conn)
        with kb.mutation_actor(session_ids=[THREAD_SID], profile="default", surface="gateway"):
            kb.complete_task(conn, tid, summary="closed from the thread session")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.sent == [], adapter.sent
    assert adapter.handled == []
    conn = kbc.connect()
    try:
        receipts = _events(conn, tid, ns.EVENT_KIND)
        assert len(receipts) == 1
        assert receipts[0].payload["reason"] == "self-session"
        assert receipts[0].payload["path"] == "notifier"
    finally:
        conn.close()


def test_thread_home_foreign_actor_close_is_delivered(board, monkeypatch):
    conn = kbc.connect()
    try:
        tid = _thread_card(conn)
        with kb.mutation_actor(session_ids=["20261011_000001_worker"], profile="worker", surface="worker"):
            kb.complete_task(conn, tid, summary="worker finished")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and len(adapter.handled) == 1
    conn = kbc.connect()
    try:
        assert _events(conn, tid, ns.EVENT_KIND) == []
    finally:
        conn.close()


def test_thread_home_close_is_no_echo_in_a_foreign_thread_subscriber(board, monkeypatch):
    """t_68aa9e4a holds for threads: the home thread's own close is no news to another thread."""
    conn = kbc.connect()
    try:
        tid = _thread_card(conn, chat="1558761637211800000", thread="1558761637211800000")
        with kb.mutation_actor(session_ids=[THREAD_SID], profile="default", surface="gateway"):
            kb.complete_task(conn, tid, summary="closed by the home operator")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.sent == [] and adapter.handled == []
    conn = kbc.connect()
    try:
        assert [r.payload["path"] for r in _events(conn, tid, ns.EVENT_KIND)] == ["notifier-wake"]
    finally:
        conn.close()


def test_foreign_subscriber_still_gets_another_sessions_close(board, monkeypatch):
    """Prism 03f8b8156055 still holds for any actor that is not the home session."""
    conn = kbc.connect()
    try:
        tid = _card(conn, chat="chat-other")
        with kb.mutation_actor(session_ids=["20261204_000000_worker"], profile="worker", surface="cli"):
            kb.complete_task(conn, tid, summary="closed by the assignee's session")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and adapter.sent[0]["chat_id"] == "chat-other"
    assert len(adapter.handled) == 1
    conn = kbc.connect()
    try:
        assert _events(conn, tid, ns.EVENT_KIND) == []
    finally:
        conn.close()


# --- t_fa08b93d: operator-homed cards (``--home operator``) -------------------
OP_HOME = "operator:apollo"
OP_SID = "20261106_113450_09aa5a58"


def _operator_card(conn):
    tid = kb.create_task(conn, boomerang_wake=False, title="operator-homed", assignee="worker", session_id=OP_HOME)
    kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=CHAT, chat_type="group",
                       user_id="u1", delivery_mode="notify+wake")
    return tid


def test_operator_homed_self_block_is_withheld_as_own_echo(board, monkeypatch):
    """An operator's own block on an operator-homed card: no wake, one own-echo receipt.
    Before the fix the home resolved to ``operator-home`` (no chat), so is_own_echo was
    never asked and every block woke the chat it was typed in (6/6 on 2026-11-06)."""
    conn = kbc.connect()
    try:
        tid = _operator_card(conn)
        with kb.mutation_actor(session_ids=[OP_SID], profile="default", surface="gateway"):
            assert kb.block_task(conn, tid, reason="waiting on Ace", kind="needs_input") is True
        assert _events(conn, tid, "blocked")[0].actor_profile == "default"
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.handled == [], adapter.handled        # no wake turn
    conn = kbc.connect()
    try:
        receipts = _events(conn, tid, ns.EVENT_KIND)
        assert len(receipts) == 1
        assert receipts[0].payload["reason"] == ns.REASON_OWN_ECHO
        assert receipts[0].payload["path"] == "notifier-wake"
    finally:
        conn.close()


def test_operator_homed_worker_block_still_wakes(board, monkeypatch):
    conn = kbc.connect()
    try:
        tid = _operator_card(conn)
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        with kb.mutation_actor(session_ids=["20261106_000001_worker"], profile="worker", surface="worker"):
            assert kb.block_task(conn, tid, reason="need creds", expected_run_id=run_id, kind="needs_input") is True
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.handled) == 1
    conn = kbc.connect()
    try:
        assert _events(conn, tid, ns.EVENT_KIND) == []
    finally:
        conn.close()


def test_operator_own_echo_predicate():
    ev = {"kind": "blocked", "actor_profile": "default", "actor_session_id": OP_SID}
    assert ns.is_operator_own_echo(ev, OP_HOME, "default") is True
    assert ns.is_operator_own_echo(ev, "operator:aegis", "default") is False   # another operator's card
    assert ns.is_operator_own_echo(ev, OP_HOME, "aegis") is False              # another operator's chat
    assert ns.is_operator_own_echo(ev, HOME_SID, "default") is False           # chat-homed: is_own_echo's job
    assert ns.is_operator_own_echo({**ev, "actor_profile": "worker"}, OP_HOME, "default") is False
    assert ns.is_operator_own_echo({**ev, "actor_profile": None}, OP_HOME, "default") is False
    assert ns.is_operator_own_echo({**ev, "kind": "completed"}, OP_HOME, "default") is False
    for kind in ("archived", "changes_requested", "review_requested"):
        assert ns.is_operator_own_echo({**ev, "kind": kind}, OP_HOME, "default") is True


# --- t_0b3f66c2: display.kanban_own_echo_muted_chats ------------------------


def _display_cfg(**display):
    path = get_hermes_home() / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    cfg.setdefault("display", {}).update(display)
    path.write_text(yaml.safe_dump(cfg))
    _cfg()  # invalidate the config cache


_COVERAGE = json.dumps({"lenses": {"contract": "done", "execution": "done", "cross-vendor": "done", "mutation": "done"},
                        "findings": 1, "items": ["rebase onto main"], "review_minutes": 1,
                        "batch_id": "n/a: test", "head_sha": "n/a: test"})


def _sendback(conn, *, actor_sid, actor_profile):
    """A card in review (worker handback), then a send-back by ``actor_sid``."""
    tid = _card(conn)
    kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    with kb.mutation_actor(session_ids=["20261204_000001_worker"], profile="worker", surface="worker"):
        assert kb.request_review(conn, tid, summary="PR open", reviewer="argus", expected_run_id=run_id) is True
    kbn.claim_unseen_events_for_sub(conn, task_id=tid, platform="discord", chat_id=CHAT, kinds=["review_requested"])
    with kb.mutation_actor(session_ids=[actor_sid], profile=actor_profile, surface="gateway"):
        assert kb.claim_review_task(conn, tid) is not None
        review_run = kb.get_task(conn, tid).current_run_id
        ok, _err = kb.request_changes(conn, tid, reason="Operator send-back: rebase. PUSH.",
                                      expected_run_id=review_run, coverage=_COVERAGE)
        assert ok, _err
    return tid


def _sendback_lines(adapter):
    return [m for m in adapter.sent if "review requested changes" in m["text"]]


def test_own_sendback_line_posts_without_the_setting(board, monkeypatch):
    """Baseline (the 2026-12-04 #logs echo): the wake is withheld, the line still posts."""
    conn = kbc.connect()
    try:
        tid = _sendback(conn, actor_sid=HOME_SID, actor_profile="default")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(_sendback_lines(adapter)) == 1, adapter.sent
    assert adapter.handled == []


def test_own_sendback_line_is_muted_in_a_listed_chat(board, monkeypatch):
    _display_cfg(kanban_own_echo_muted_chats=[CHAT])
    conn = kbc.connect()
    try:
        tid = _sendback(conn, actor_sid=HOME_SID, actor_profile="default")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert _sendback_lines(adapter) == [], adapter.sent
    assert adapter.sent == [] and adapter.handled == []
    conn = kbc.connect()
    try:
        receipts = [r for r in _events(conn, tid, ns.EVENT_KIND) if r.payload["path"] == "notifier"]
        assert len(receipts) == 1 and receipts[0].payload["reason"] == ns.REASON_OWN_ECHO
        _, unseen = kbn.unseen_events_for_sub(conn, task_id=tid, platform="discord", chat_id=CHAT,
                                              kinds=["changes_requested"])
        assert unseen == []
    finally:
        conn.close()



def test_own_sendback_is_silent_when_the_muted_chat_is_also_the_lifecycle_channel(board, monkeypatch):
    """Prism 2a2c4c89aa93: #logs is both the operator's chat and kanban.lifecycle_channel.
    The suppressed path must not re-post the tagged line into the same muted chat."""
    _cfg(lifecycle_channel=f"discord:{CHAT}", lifecycle_digest_seconds=0)
    _display_cfg(kanban_own_echo_muted_chats=[CHAT])
    conn = kbc.connect()
    try:
        tid = _sendback(conn, actor_sid=HOME_SID, actor_profile="default")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert _sendback_lines(adapter) == [], adapter.sent
    conn = kbc.connect()
    try:
        receipts = [r for r in _events(conn, tid, ns.EVENT_KIND) if r.payload["path"] == "notifier"]
        assert len(receipts) == 1 and receipts[0].payload["reason"] == ns.REASON_OWN_ECHO
    finally:
        conn.close()


def test_muted_own_sendback_still_goes_tagged_to_a_different_lifecycle_channel(board, monkeypatch):
    _cfg(lifecycle_channel="discord:chat-log", lifecycle_digest_seconds=0)
    _display_cfg(kanban_own_echo_muted_chats=[CHAT])
    conn = kbc.connect()
    try:
        _sendback(conn, actor_sid=HOME_SID, actor_profile="default")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    lines = _sendback_lines(adapter)
    assert [m["chat_id"] for m in lines] == ["chat-log"], adapter.sent
    assert "suppressed:" + ns.REASON_OWN_ECHO in lines[0]["text"]

def test_someone_elses_sendback_still_posts_in_a_listed_chat(board, monkeypatch):
    _display_cfg(kanban_own_echo_muted_chats=[CHAT])
    conn = kbc.connect()
    try:
        _sendback(conn, actor_sid="20261204_000002_reviewer", actor_profile="argus")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(_sendback_lines(adapter)) == 1, adapter.sent


def test_own_sendback_line_posts_in_an_unlisted_chat(board, monkeypatch):
    _display_cfg(kanban_own_echo_muted_chats=["some-other-chat"])
    conn = kbc.connect()
    try:
        _sendback(conn, actor_sid=HOME_SID, actor_profile="default")
    finally:
        conn.close()
    adapter = Adapter()
    asyncio.run(_one_tick(monkeypatch, _runner(adapter)))
    assert len(_sendback_lines(adapter)) == 1, adapter.sent


def test_own_echo_line_muted_predicate():
    ev = {"id": 7, "kind": "changes_requested", "actor_session_id": HOME_SID}
    assert ns.own_echo_line_muted(ev, HOME_SID, (), CHAT, {CHAT}) is True
    assert ns.own_echo_line_muted(ev, HOME_SID, (), CHAT, set()) is False          # unset: unchanged
    assert ns.own_echo_line_muted(ev, HOME_SID, (), "elsewhere", {CHAT}) is False
    assert ns.own_echo_line_muted({**ev, "actor_session_id": "x"}, HOME_SID, (), CHAT, {CHAT}) is False
    assert ns.own_echo_line_muted({**ev, "actor_session_id": "x"}, HOME_SID, {7}, CHAT, {CHAT}) is True
    assert ns.own_echo_line_muted({**ev, "kind": "blocked"}, HOME_SID, (), CHAT, {CHAT}) is False
    assert ns.own_echo_muted_chats({}) == frozenset()
    assert ns.own_echo_muted_chats({"display": {"kanban_own_echo_muted_chats": [123, "abc"]}}) == {"123", "abc"}
