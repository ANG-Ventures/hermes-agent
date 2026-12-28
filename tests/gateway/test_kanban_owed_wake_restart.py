"""Exercise the gateway watcher with fresh runners sharing only durable state."""
import asyncio

from gateway import kanban_owner_wake as owner, kanban_wake_defer as defer
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401
from tests.hermes_cli import kanban_records_board as rec


def block(rig):
    rig.sql(f"UPDATE tasks SET boomerang_wake=0, status='blocked', session_id='{rig.entry.session_key}', "
            f"home_kind='conversation', home_conversation_id='{rig.cid}'")
    rig.sql("""UPDATE task_events SET kind='blocked', payload='{"kind":"needs_input","reason":"choose"}'
               WHERE kind='review_requested'""")


def scan(rig):
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter
    return asyncio.run(owner.tick(runner, use_default_pr_health=False))


def test_notifier_restart_then_owner(rig, monkeypatch):
    block(rig)
    with monkeypatch.context() as m:
        m.setattr(owner, 'resolve_settings', lambda: (False, ()))
        rig.tick()
    assert len(rig.adapter.handled) == 1
    turns = scan(rig)
    print(f"notifier=1 fresh_owner={turns} total={len(rig.adapter.handled)} states={rig.states()}")
    assert turns == 0
    assert len(rig.adapter.handled) == 1
    assert rig.states() == [('delivered',)]


def test_owner_only_follows_conversation(rig):
    block(rig)
    rig.sql("UPDATE tasks SET session_id='operator:old'")
    assert scan(rig) == 1
    assert rig.sql('SELECT recipient,state FROM owed_wakes') == [(rig.cid, 'delivered')]


def test_deferred_restart_stale_json(rig):
    rig.tick(paused=True)
    pending = rig.runner()._kanban_pending_wakes
    before = pending.path.read_bytes()
    assert rig.sql("SELECT not_before > 0, reason != '' FROM owed_wakes") == [(1, 1)]
    assert asyncio.run(defer.tick(rig.runner())) == 1
    pending.path.write_bytes(before)  # died after settle, before mirror cleanup
    replay = asyncio.run(defer.tick(rig.runner()))
    print(f"deferred=1 stale_mirror_replay={replay} total={len(rig.adapter.handled)} states={rig.states()}")
    assert replay == 0
    assert len(rig.adapter.handled) == 1


def test_legacy_import_before_claim(rig):
    rec.switch(rig.home, owed_wakes='off')
    rig.tick(paused=True)
    assert not rig.states()
    rec.switch(rig.home, owed_wakes='on')
    rig.sql('UPDATE kanban_notify_subs SET last_event_id=0')
    rig.tick()
    assert len(rig.adapter.handled) == 1
    assert 'deferred' in rig.adapter.handled[0].text.lower()
    assert rig.states() == [('delivered',)]

def test_board_outage_then_recovery_without_mirror(rig, monkeypatch):
    from hermes_cli import kanban_db_connect as db

    rig.tick(paused=True)
    path = rig.runner()._kanban_pending_wakes.path
    runner = rig.runner()
    with monkeypatch.context() as m:
        def unavailable(*args, **kwargs):
            raise OSError("unreadable board")
        m.setattr(db, "connect_closing", unavailable)
        assert asyncio.run(defer.tick(runner)) == 0
        assert path.exists() and runner._kanban_pending_wakes.rows
    assert rig.states() == [("deferred",)]
    path.unlink()
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert asyncio.run(defer.tick(rig.runner())) == 0
    assert rig.sql("SELECT state, attempts FROM owed_wakes") == [("delivered", 2)]


def test_due_and_lease_fence(rig):
    rig.tick(paused=True)
    rig.sql("UPDATE owed_wakes SET not_before=not_before+3600")
    assert asyncio.run(defer.tick(rig.runner())) == 0
    rig.sql("UPDATE owed_wakes SET state='claimed', claim_expires=not_before, gen=gen+1")
    assert asyncio.run(defer.tick(rig.runner())) == 0
    rig.sql("UPDATE owed_wakes SET claim_expires=0")
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert len(rig.adapter.handled) == 1


def test_owner_write_failure_keeps_pending(rig):
    block(rig)
    rig.sql("CREATE TRIGGER fail BEFORE INSERT ON owed_wakes BEGIN SELECT RAISE(ABORT, 'full'); END")
    assert scan(rig) == 0
    assert owner.WakeState(owner.state_path()).pending
    rig.sql("DROP TRIGGER fail")
    assert scan(rig) == 1
    assert rig.states() == [("delivered",)]


def test_away_owner_round_trip(rig, monkeypatch):
    import json
    from hermes_cli import kanban_coordinator as coordinator, kanban_wakes

    block(rig)
    calls = []
    pointer = object()

    def rpc(reader, target, **kwargs):
        assert target is pointer and coordinator.READERS[reader] == "hermes_cli.kanban_wakes:gateway_op"
        calls.append(kwargs["action"])
        with monkeypatch.context() as m:
            m.setattr(coordinator, "away", lambda: None)
            answer = kanban_wakes.gateway_op(**json.loads(json.dumps(kwargs)))
        return json.loads(json.dumps(answer))

    monkeypatch.setattr(coordinator, "away", lambda: pointer)
    monkeypatch.setattr(coordinator, "at_home", rpc)
    assert scan(rig) == 1
    assert calls == ["pending", "scan", "card", "owner", "finish"]


def test_control_metadata(rig):
    from tests.gateway.test_control_socket_wake import RecordingAdapter, _human_turn, _params, _runner
    from gateway import kanban_wake_freshness as fresh

    _human_turn(rig.store)
    adapter = RecordingAdapter()
    params = _params(text="opaque", card_id=rig.tid, obligation_ids=["ob_123456789abc"])
    assert asyncio.run(_runner(rig.store, adapter)._deliver_control_wake(params))["delivered"]
    event, = adapter.handled
    assert event.metadata["obligation_ids"] == params["obligation_ids"]
    assert event.metadata[fresh.OBLIGATION_META_KEY]["rows"] == [{"id": "ob_123456789abc", "board": "default"}]

def test_alerts_redirect_owns_home_event(rig, monkeypatch):
    from gateway.config import Platform
    from gateway.session import SessionSource
    from hermes_cli import conversations
    from tests.gateway.test_kanban_notify_alerts_home_wake import ALERTS, APOLLO, HUMAN

    block(rig)
    runner = rig.runner()
    runner.adapters = {Platform.DISCORD: rig.adapter}
    runner._adapter_for_source = lambda source: rig.adapter
    ids = []
    for chat in (ALERTS, APOLLO):
        source = SessionSource(Platform.DISCORD, chat, chat_type="group", user_id=HUMAN)
        entry = rig.store.get_or_create_session(source)
        ids.append(conversations.upsert(source, profile="default", session_key=entry.session_key,
                                        session_id=entry.session_id))
    rig.sql(f"UPDATE tasks SET home_conversation_id='{ids[0]}'")
    rig.sql(f"UPDATE kanban_notify_subs SET platform='discord', chat_id='{APOLLO}', conversation_id='{ids[1]}'")
    from tests.gateway.test_kanban_wake_defer import _tick
    with monkeypatch.context() as m:
        m.setattr(owner, "resolve_settings", lambda: (False, ()))
        asyncio.run(_tick(m, runner))
    assert [event.source.chat_id for event in rig.adapter.handled] == [ALERTS]
    assert scan(rig) == 0
    assert rig.sql(f"SELECT state FROM owed_wakes WHERE recipient='{ids[0]}'") == [("delivered",)]
