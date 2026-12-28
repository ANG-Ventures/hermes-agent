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
    assert scan(rig) == 0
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
    assert asyncio.run(defer.tick(rig.runner())) == 0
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
