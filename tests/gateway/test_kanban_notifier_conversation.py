"""Real watcher ticks against an isolated board and conversation store."""
import asyncio
from types import SimpleNamespace

import pytest

from gateway import kanban_wake_defer as defer, kanban_watchers_notifier as notifier
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from hermes_cli import conversations, kanban_db as kb, kanban_db_connect as kbc
from tests.gateway.test_kanban_wake_defer import (
    FakeDispatcher, RecordingAdapter, _human_review_task, _runner, _tick,
)
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def rig(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, owed_wakes="on")
    monkeypatch.setattr(conversations, "conversations_db_path", lambda: home / "chats.db")
    kb.init_db()
    store = SessionStore(home / "sessions", GatewayConfig())
    source = SessionSource(Platform.TELEGRAM, "chat-1", chat_type="group", user_id="member")
    entry = store.get_or_create_session(source)
    cid = conversations.upsert(source, profile="default", session_key=entry.session_key, session_id=entry.session_id)
    tid = _human_review_task()
    adapter = RecordingAdapter()
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE kanban_notify_subs SET conversation_id=?, user_id=NULL WHERE task_id=?", (cid, tid))

    def runner(paused=False):
        r = _runner(adapter, 184 if paused else 1, home,
                    dispatcher=FakeDispatcher("proc_paused" if paused else "admitting"))
        r.session_store = store
        return r

    def tick(paused=False):
        with monkeypatch.context() as m:
            asyncio.run(_tick(m, runner(paused)))

    def sql(stmt):
        with kbc.connect_closing() as conn:
            return [tuple(row) for row in conn.execute(stmt)]

    return SimpleNamespace(home=home, tid=tid, cid=cid, adapter=adapter, tick=tick, runner=runner, sql=sql,
                           entry=entry, store=store, states=lambda: sql("SELECT state FROM owed_wakes"))


def test_stored_key_and_duplicate(rig, monkeypatch):
    monkeypatch.setattr(type(rig.runner()), "_live_chat_participants", lambda *a: pytest.fail("guessed"))
    rig.tick()
    event, = rig.adapter.handled
    assert rig.store.get_or_create_session(event.source).session_id == rig.entry.session_id
    rig.sql("UPDATE kanban_notify_subs SET last_event_id=0")
    rig.tick()
    assert rig.states() == [("delivered",)] and len(rig.adapter.handled) == 1


def test_missing_is_passive(rig, caplog):
    rig.sql("UPDATE kanban_notify_subs SET conversation_id='missing', delivery_mode='wake'")
    rig.tick()
    assert not rig.adapter.handled and len(rig.adapter.sent) == 1
    assert "missing conversation" in caplog.text


def test_unreadable_keeps_cursor(rig, monkeypatch):
    def unavailable(cid):
        raise conversations.ConversationStoreUnavailable(cid)
    monkeypatch.setattr(conversations, "get", unavailable)
    before = rig.sql("SELECT last_event_id FROM kanban_notify_subs")
    rig.tick()
    assert not rig.adapter.handled and before == rig.sql("SELECT last_event_id FROM kanban_notify_subs")


def test_owe_failure_rolls_back(rig):
    rig.sql("CREATE TRIGGER fail BEFORE INSERT ON owed_wakes BEGIN SELECT RAISE(ABORT, 'full'); END")
    before = rig.sql("SELECT last_event_id FROM kanban_notify_subs")
    rig.tick()
    assert not rig.adapter.handled and before == rig.sql("SELECT last_event_id FROM kanban_notify_subs")


def collect(rig):
    batch, = notifier._notifier_collect(rig.runner(), kb, notifier_profile="default", gc_due=False, gc_retention_days=0)
    rig.sql("UPDATE kanban_notify_subs SET open_claim=NULL")  # only the outbox can recover this
    return batch


def test_restart_after_owe(rig):
    collect(rig)
    assert rig.states() == [("owed",)]
    rig.tick()
    assert len(rig.adapter.handled) == 1 and rig.states() == [("delivered",)]


def test_restart_after_claim(rig):
    from hermes_cli import kanban_wakes as wakes
    collect(rig)
    with kbc.connect_closing() as conn:
        row, = wakes.open_for(conn)
        assert wakes.claim(conn, row.id, holder="notifier", boot_id="gone", expected_gen=row.gen, lease_s=300)
    rig.tick()
    assert not rig.adapter.handled
    rig.sql("UPDATE owed_wakes SET claim_expires=0")
    rig.tick()
    assert len(rig.adapter.handled) == 1 and rig.states() == [("delivered",)]


def test_restart_after_settle(rig):
    rig.tick()
    assert rig.states() == [("delivered",)]
    rig.tick()
    assert len(rig.adapter.handled) == 1


def test_restart_after_send(rig, monkeypatch):
    from hermes_cli import kanban_wakes as wakes
    with monkeypatch.context() as m:
        m.setattr(wakes, "settle", lambda *a, **kw: (_ for _ in ()).throw(OSError("interrupted")))
        rig.tick()
    assert len(rig.adapter.handled) == 1 and rig.states() == [("claimed",)]
    rig.sql("UPDATE owed_wakes SET claim_expires=0")
    rig.tick()
    assert rig.states() == [("delivered",)] and len(rig.adapter.handled) == 2


def test_deferred_restart(rig):
    rig.tick(paused=True)
    assert rig.states() == [("deferred",)] and not rig.adapter.handled
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert rig.states() == [("delivered",)] and len(rig.adapter.handled) == 1

def test_off_recorded_sequence(rig):
    import hashlib
    rec.switch(rig.home, owed_wakes="off")
    runner = rig.runner()
    pending = runner._kanban_pending_wakes
    sub = dict(task_id=rig.tid, platform="telegram", chat_id="chat-1", conversation_id=rig.cid,
               chat_type="dm", delivery_mode="notify+wake")
    for cursor in (100, 101):
        pending.add(board="default", sub=sub, sub_profile=None, cursor=cursor, kinds=["review_requested"],
                    text="review", reason="busy", owner="human:apollo", home_sid=None, session_key="route",
                    event_ts=80, now=cursor)
        pending.write()
    data = pending.path.read_bytes().replace(rig.tid.encode(), b"t_fixture")
    # Captured by running the same sequence on the parent before the deferred-row change.
    assert hashlib.sha256(data).hexdigest() == "4ae08efc62a12c00f29322ee23b864a11096de5963f4d1a3ea3721ea6ec62d91"
    assert [asyncio.run(defer.tick(runner, now=105, downgrade=lambda row: reason))
            for reason in ("busy", None, None)] == [0, 1, 0]
    assert pending.path.read_bytes() == b'{"pending": {}}'
    assert not rig.states()


def test_shadow_uses_legacy_and_compares_route(rig, caplog):
    rec.switch(rig.home, owed_wakes="shadow")
    rig.tick()
    assert rig.adapter.handled[0].source.chat_type == "dm"
    assert rig.states() == [("delivered",)]
    assert "record_mismatch name=owed_wakes key=" in caplog.text


def test_merged_recipient(rig):
    source = SessionSource(Platform.TELEGRAM, "chat-1", chat_type="group", user_id="survivor")
    entry = rig.store.get_or_create_session(source)
    survivor = conversations.upsert(source, profile="default", session_key=entry.session_key, session_id=entry.session_id)
    assert conversations.merge(rig.cid, survivor)
    rig.tick()
    assert rig.sql("SELECT recipient FROM owed_wakes") == [(survivor,)]
    assert rig.store.get_or_create_session(rig.adapter.handled[0].source).session_id == entry.session_id


def test_retry_and_failure_limit(rig, monkeypatch):
    async def fail(event):
        raise OSError("offline")
    monkeypatch.setattr(rig.adapter, "handle_message", fail)
    rig.tick()
    assert rig.states() == [("owed",)]
    rig.sql("UPDATE owed_wakes SET attempts=11")
    rig.tick()
    assert rig.sql("SELECT state, attempts FROM owed_wakes") == [("dead", 12)]


def test_recovered_stale_wake(rig):
    collect(rig)
    rig.sql("UPDATE tasks SET status='done'")
    rig.tick()
    assert not rig.adapter.handled and rig.states() == [("dropped",)]


def test_one_turn_settles_both(rig):
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, rig.tid, "review_requested", {"summary": "second"})
    rig.tick()
    assert len(rig.adapter.handled) == 1
    assert rig.states() == [("delivered",), ("delivered",)]

def test_saved_helper_claim_handles_wake(rig, monkeypatch):
    from gateway import kanban_boomerang_wake as helper
    monkeypatch.setattr(helper, "state_path", lambda: rig.home / "helper.json")
    batch = collect(rig)
    event, = batch["events"]
    key = helper.claim_key(batch["board"], rig.tid, event.id)
    assert helper.BoomerangWakeState().claim(key, {"task_id": rig.tid, "state": "handled"})
    rig.tick()
    assert rig.states() == [("handled",)] and not rig.adapter.handled


def test_deferred_drop(rig):
    rig.tick(paused=True)
    rig.sql("UPDATE tasks SET status='done'")
    assert asyncio.run(defer.tick(rig.runner())) == 0
    assert rig.states() == [("dropped",)] and not rig.adapter.handled


def test_coordinator_recovery(rig):
    import json
    collect(rig)
    item, = notifier.home_pending(["default"], True)
    assert not item["news"]
    batch, = json.loads(json.dumps(notifier.home_claim([
        {"board": item["board"], **notifier._sub_key(item["sub"]), "how": {"stamp": notifier._stamp()}}
    ])))
    assert batch["wake"]["recipient"] == rig.cid
    assert batch["wake"]["replay"] == [batch["events"][0]["id"]]
