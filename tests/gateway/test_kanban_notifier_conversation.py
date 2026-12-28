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
