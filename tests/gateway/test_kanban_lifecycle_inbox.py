"""t_827efc7b: a card lifecycle notice bound for a subscriber chat is the card's agent-inbox item, not a post.

2026-12-01 22:26:44 the notifier posted "🛑 [default] Kanban t_9c1f1ff7 review requested changes/BLOCK ..." to
#apollo (msg 1577571704417288245): the card was created from #apollo (notify+wake subscriber row there) but is
homed in session 20261111_224326_f1a10ee6. Hermetic: a stub fleet agent-inbox library in tmp records calls.
"""
import asyncio
import json

import pytest

from gateway import kanban_lifecycle_inbox as li
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

SESSION_A = "20261111_224326_f1a10ee6"

STUB_LIB = '''
import json
from pathlib import Path

def inbox_dir(root):
    return Path(root) / "inbox"

def stamp_key(k):
    return str(k)

class Inbox:
    def __init__(self, d):
        self.d = Path(d)
        self.d.mkdir(parents=True, exist_ok=True)
        self.f = self.d / "calls.jsonl"
    def _log(self, row):
        with self.f.open("a") as fh:
            fh.write(json.dumps(row) + "\\n")
    def record(self, producer, sev, message, now=None, hold_check=False):
        self._log({"op": "record", "producer": producer, "sev": sev, "message": message})
        return {"id": "item1", "state": "open", "owner": None}
    def ack(self, iid, owner, note=None, now=None, notify=None):
        self._log({"op": "ack", "id": iid, "owner": owner, "note": note})
        return {"id": iid, "state": "acked", "owner": owner}
'''


class RecordingAdapter:
    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


async def _run_one_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


SEND_BACK = {"reason": "SEND-BACK, one round", "reviewer": "human:apollo",
             "implementer": "daedalus", "status": "ready"}


def _event_on_foreign_card(kind="changes_requested", payload=None, mode="notify+wake"):
    """Card homed in session A; the subscriber row is ANOTHER chat (the #apollo shape)."""
    conn = kbc.connect()
    try:
        task_id = kb.create_task(conn, boomerang_wake=False, title="card owned by session A",
                                 assignee="daedalus", session_id=SESSION_A)
        kbn.add_notify_sub(conn, task_id=task_id, platform="telegram", chat_id="apollo-chat",
                           chat_type="group", delivery_mode=mode,
                           delivery_metadata={"chat_type": "group"})
        kb._append_event(conn, task_id, kind=kind, payload=SEND_BACK if payload is None else payload)
        return task_id
    finally:
        conn.close()


def _send_back_on_foreign_card():
    return _event_on_foreign_card()


@pytest.fixture
def fleet_root(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "scripts" / "lib" / "agent_inbox.py").write_text(STUB_LIB)
    import cron.fork_ext.alerts_audience_gate as gate
    monkeypatch.setattr(gate, "_fleet_root", lambda home: root)
    return root


def _calls(root):
    f = root / "inbox" / "calls.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def test_send_back_for_session_a_card_is_an_inbox_record_and_no_chat_post(tmp_path, monkeypatch, fleet_root):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "k.db"))
    kb.init_db()
    task_id = _send_back_on_foreign_card()
    adapter = RecordingAdapter()

    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))

    assert adapter.sent == []                                   # nothing posted to the subscriber chat
    calls = _calls(fleet_root)
    assert [c["op"] for c in calls] == ["record", "ack"]
    rec, ack = calls
    assert rec["producer"] == "kanban-lifecycle" and rec["sev"] == "info"
    assert rec["message"].startswith(f"kanban lifecycle notice for {task_id} (owning session {SESSION_A})\n")
    assert f"Kanban {task_id} review requested changes/BLOCK: SEND-BACK, one round" in rec["message"]
    assert f"-# fault=kanban.{task_id}\n-# family=kanban:lifecycle" in rec["message"]
    assert ack["owner"] == task_id and ack["note"] == f"owning session {SESSION_A}"
    assert len(adapter.handled) == 1                            # the subscription's wake leg is unchanged

    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))   # cursor advanced: no replay
    assert adapter.sent == [] and len(_calls(fleet_root)) == 2


def test_kill_switch_posts_as_before(tmp_path, monkeypatch, fleet_root):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "k.db"))
    monkeypatch.setattr(li, "resolve_enabled", lambda: False)
    kb.init_db()
    _send_back_on_foreign_card()
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and _calls(fleet_root) == []


def test_no_inbox_library_posts_as_before(tmp_path, monkeypatch):
    """Fail open: a notice is never lost (no fleet root = any non-fleet install)."""
    import cron.fork_ext.alerts_audience_gate as gate
    monkeypatch.setattr(gate, "_fleet_root", lambda home: None)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "k.db"))
    kb.init_db()
    _send_back_on_foreign_card()
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1


@pytest.mark.parametrize("kind,target,enabled,want", [
    ("changes_requested", None, True, True),
    ("changes_requested", ("discord", "logs"), True, False),   # a routed receipt keeps its route
    ("blocked", None, True, False),                            # an ask of a person still posts
    ("block_loop_detected", None, True, False),
    ("changes_requested", None, False, False),
])
def test_wants_inbox(kind, target, enabled, want):
    assert li.wants_inbox(kind, target, enabled) is want


@pytest.mark.parametrize("cfg,want", [({}, True), ({"lifecycle_inbox": False}, False),
                                      ({"lifecycle_inbox": "off"}, False), ({"lifecycle_inbox": "on"}, True),
                                      (None, True)])
def test_parse_enabled(cfg, want):
    assert li.parse_enabled(cfg) is want


def _wake_text(event):
    return str(getattr(event, "text", "") or "")


def test_send_back_wake_still_fires_for_that_event(tmp_path, monkeypatch, fleet_root):
    """Review item 3: notify+wake send-back -> inbox item, no adapter.send, AND the wake for THIS event."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "k.db"))
    kb.init_db()
    task_id = _send_back_on_foreign_card()
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.sent == []
    assert [c["op"] for c in _calls(fleet_root)] == ["record", "ack"]
    assert len(adapter.handled) == 1
    wake = _wake_text(adapter.handled[0])
    assert task_id in wake and "changes" in wake.lower(), wake


def test_crash_is_an_unacked_warn_item_and_no_chat_post(tmp_path, monkeypatch, fleet_root):
    """Review item 1: a fault is not acked, so the inbox age clock escalates it to #alerts if unhandled."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "k.db"))
    kb.init_db()
    task_id = _event_on_foreign_card(kind="crashed", payload={"error": "worker pid 4242 exited 137"})
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    assert adapter.sent == []
    calls = _calls(fleet_root)
    assert [c["op"] for c in calls] == ["record"]               # no ack: the item stays open
    assert calls[0]["sev"] == "warn"
    assert calls[0]["message"].startswith(f"kanban worker fault for {task_id} (owning session {SESSION_A})\n")
    assert f"-# fault=kanban.{task_id}.fault\n" in calls[0]["message"]


@pytest.mark.parametrize("kind,payload", [("changes_requested", None),
                                          ("crashed", {"error": "worker pid 4242 exited 137"})])
def test_notify_only_subscriber_keeps_its_chat_post(tmp_path, monkeypatch, fleet_root, kind, payload):
    """Review item 2: no wake leg -> the chat post is the only delivery, so it stays."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "k.db"))
    kb.init_db()
    task_id = _event_on_foreign_card(kind=kind, payload=payload, mode="notify")
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and task_id in adapter.sent[0]["text"]
    assert _calls(fleet_root) == [] and adapter.handled == []


def test_wants_inbox_needs_a_wake_leg():
    assert li.wants_inbox("changes_requested", None, True, wakes=False) is False
    assert li.wants_inbox("crashed", None, True, wakes=True) is True
