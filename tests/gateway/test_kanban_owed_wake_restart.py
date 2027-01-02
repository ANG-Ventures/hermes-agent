"""Exercise the gateway watcher with fresh runners sharing only durable state."""
import asyncio

from gateway import kanban_owner_wake as owner, kanban_wake_defer as defer
import pytest
from tests.gateway import test_kanban_notifier_conversation as notifier_tests
from tests.hermes_cli import kanban_records_board as rec


rig = notifier_tests.rig


@pytest.mark.parametrize("mode,profile", [("off", "default"), ("on", "other")])
def test_unavailable_home_not_held(rig, monkeypatch, mode, profile):
    from dataclasses import replace
    from hermes_cli import conversations

    block(rig)
    rec.switch(rig.home, owed_wakes=mode, card_homes="on")
    chat = replace(conversations.get(rig.cid), profile=profile)
    monkeypatch.setattr(conversations, "get", lambda cid: chat)
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    assert scan(rig) == 0
    assert not owner.WakeState(owner.state_path()).pending


def test_loading_local_home_expires(rig, monkeypatch):
    block(rig)
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    state = owner.WakeState(owner.state_path())
    for now, pending in [(10000, True), (10001 + owner.PENDING_MAX_AGE_SECONDS, False)]:
        asyncio.run(owner.tick(rig.runner(), state=state, now=now, use_default_pr_health=False))
        assert bool(state.pending) is pending


def test_legacy_operator_home(rig):
    rec.switch(rig.home, owed_wakes="off", card_homes="on")
    assert owner.resolve_owner(rig.store, "operator:old", None, rig.cid) is None


def block(rig):
    rig.sql(f"UPDATE tasks SET boomerang_wake=0, status='blocked', session_id='{rig.entry.session_key}', "
            f"home_kind='conversation', home_conversation_id='{rig.cid}'")
    rig.sql("""UPDATE task_events SET kind='blocked', payload='{"kind":"needs_input","reason":"choose"}'
               WHERE kind='review_requested'""")


def home_said_on(runner):
    """The board is away, and its home has answered this gateway's notifier."""
    from gateway.kanban_home_link import home_link
    from hermes_cli import kanban_coordinator
    home_link(runner).said_mode(kanban_coordinator.away(), "on")
    return runner


def scan(rig, runner=None):
    runner = runner or rig.runner()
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
    from hermes_cli import kanban_board_home, kanban_coordinator as coordinator, kanban_wakes

    block(rig)
    calls = []
    pointer = coordinator.Pointer(state=coordinator.AWAY, home="b-host", ssh="b")

    readers = {"gateway-wakes": kanban_wakes.gateway_op, "notify-owner-scan": owner.home_scan,
               "helper-board": kanban_board_home.run}

    def rpc(reader, target, **kwargs):
        assert target is pointer
        calls.append(kwargs.get("action") or kwargs.get("op", reader).rpartition(":")[2])
        with monkeypatch.context() as m:
            m.setattr(coordinator, "away", lambda: None)
            answer = readers[reader](**json.loads(json.dumps(kwargs)))
        return json.loads(json.dumps(answer))

    monkeypatch.setattr(coordinator, "away", lambda: pointer)
    monkeypatch.setattr(coordinator, "at_home", rpc)
    assert scan(rig, home_said_on(rig.runner())) == 1
    # A home without the helpers' state file asks the board for their rows; the import among them comes once.
    # Then it asks whether a helper may take the event.
    assert calls == ["notify-owner-scan", "pending", "card", "owner", "boom_read", "boom_write", "boom_read", "boom_read",
                     "_owner_candidates", "finish"]
    calls.clear()
    from gateway.kanban_wake_queue import claim_outcomes
    assert claim_outcomes("default", rig.tid, [1]) == {} and set(calls) == {"boom_read"}


def test_control_metadata(rig):
    from tests.gateway.test_control_socket_wake import RecordingAdapter, _human_turn, _params, _runner
    from gateway import kanban_wake_freshness as fresh

    from hermes_cli import conversations

    entry = _human_turn(rig.store)
    conversations.upsert(entry.origin, profile="default", session_key=entry.session_key, session_id=entry.session_id)
    adapter = RecordingAdapter()
    params = _params(text="opaque", user_id=entry.origin.user_id, card_id=rig.tid, obligation_ids=["ob_123456789abc"])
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
        async def refuse(event):
            event._gateway_accepted = False
        with m.context() as once:
            once.setattr(rig.adapter, "handle_message", refuse)
            asyncio.run(_tick(once, runner))
        assert rig.sql(f"SELECT state FROM owed_wakes WHERE recipient='{ids[0]}'") == [("owed",)]
        rig.sql(f"UPDATE owed_wakes SET state='claimed', gen=gen+1, claim_expires=2147483647 WHERE recipient='{ids[0]}'")
        runner._running = True
        with m.context() as leased:
            asyncio.run(_tick(leased, runner))
        assert rig.sql(f"SELECT attempts FROM owed_wakes WHERE recipient='{ids[1]}'") == [(1,)]
        rig.sql("UPDATE owed_wakes SET claim_expires=0 WHERE state='claimed'")
        runner._running = True
        asyncio.run(_tick(m, runner))
    assert [event.source.chat_id for event in rig.adapter.handled] == [ALERTS]
    assert scan(rig) == 0
    assert rig.sql(f"SELECT state FROM owed_wakes WHERE recipient='{ids[0]}'") == [("delivered",)]


def test_alerts_home_that_refuses_costs_no_attempt(rig, monkeypatch):
    """t_2ee46d84: the home's saved queue refuses the turn; its own claim is given back at once."""
    from gateway import kanban_alerts_home as alerts
    from gateway.wake import WakeRefused
    from persistence.core.errors import AuthorityRefusal

    block(rig)
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter

    async def refuse(event):
        raise AuthorityRefusal("stale_epoch")

    monkeypatch.setattr(rig.adapter, "handle_message", refuse)
    (event_id,), = rig.sql("SELECT id FROM task_events WHERE kind='blocked'")
    with pytest.raises(WakeRefused):
        asyncio.run(alerts.wake_home(runner, rig.entry, "blocked", board=None, task_id=rig.tid, title="t",
                                     kinds={"blocked"}, event_ts=None, events=[(event_id, "blocked")]))
    assert rig.sql("SELECT state, attempts FROM owed_wakes") == [("owed", 0)]


def test_alerts_home_names_only_the_events_it_claimed(rig):
    """t_e50060b2: an event settled before is in no second release-log row."""
    from gateway import kanban_alerts_home as alerts
    from gateway import kanban_wake_freshness as fresh

    block(rig)
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter
    (first,), = rig.sql("SELECT id FROM task_events WHERE kind='blocked'")

    def wake(*ids):
        asyncio.run(alerts.wake_home(runner, rig.entry, "blocked", board=None, task_id=rig.tid, title="t",
                                     kinds={"blocked"}, event_ts=None, events=[(i, "blocked") for i in ids]))
        return rig.adapter.handled[-1].metadata[fresh.META_KEY][0]["events"]

    assert wake(first) == [first]
    assert wake(first, first + 1) == [first + 1]


def _drop_after_restart(rig, monkeypatch, how):
    """A gateway without the notifier's memory scans the blocked event and drops it: its card was archived, or the
    event was held too long. Returns the actions of the event's release-log rows."""
    import json

    runner, state = rig.runner(), owner.WakeState(owner.state_path())
    assert not getattr(runner, "_kanban_red_carried", None)
    times = [10000]
    if how == "stale":
        rig.sql("UPDATE tasks SET status='archived'")
    else:
        monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
        times.append(10001 + owner.PENDING_MAX_AGE_SECONDS)
    for now in times:
        asyncio.run(owner.tick(runner, state=state, now=now, use_default_pr_health=False))
    assert not state.pending
    (event,), = rig.sql("SELECT id FROM task_events WHERE kind='blocked'")
    rows = [json.loads(line) for path in (rig.home / "logs" / "kanban-wake-releases").glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]
    return [row["action"] for row in rows if row["event"] == event]


@pytest.mark.parametrize("how", ["stale", "held too long"])
@pytest.mark.parametrize("delivered", [True, False])
def test_no_drop_row_for_an_event_with_a_delivered_receipt(rig, monkeypatch, how, delivered):
    """t_59c188f2: the receipt is on the board; the gateway's own set is empty."""
    from gateway import kanban_wake_freshness as fresh

    fresh._LOGGED.clear()
    block(rig)
    if delivered:
        with monkeypatch.context() as m:
            m.setattr(owner, "resolve_settings", lambda: (False, ()))
            rig.tick()
        (wake,) = rig.adapter.handled
        assert rig.states() == [("delivered",)]
        fresh.filter_event(wake)
    assert _drop_after_restart(rig, monkeypatch, how) == (["delivered"] if delivered else ["dropped"])


@pytest.mark.parametrize("how", ["stale", "held too long"])
def test_receipts_that_cannot_be_read_write_no_drop_row(rig, monkeypatch, caplog, how):
    import sqlite3
    from gateway import kanban_wake_freshness as fresh
    from hermes_cli import kanban_wakes

    fresh._LOGGED.clear()
    block(rig)
    real = kanban_wakes.gateway_op

    def unreadable(action, board=None, **args):
        if action == "delivered":
            raise sqlite3.OperationalError("disk I/O error")
        return real(action, board, **args)

    monkeypatch.setattr(kanban_wakes, "gateway_op", unreadable)
    assert _drop_after_restart(rig, monkeypatch, how) == []
    assert len([r for r in caplog.records if "disk I/O error" in r.getMessage()]) == 1


def test_legacy_commit_failure_and_replay(rig):
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    runner = rig.runner()
    pending = runner._kanban_pending_wakes
    row, = pending.rows.values()
    row["has_legacy_wake"] = True
    rec.switch(rig.home, owed_wakes="on")
    rig.sql("CREATE TRIGGER fail BEFORE UPDATE ON owed_wakes BEGIN SELECT RAISE(ABORT, 'full'); END")
    assert asyncio.run(defer.tick(runner)) == 0
    assert not rig.states() and not row.get("wake_refs")
    rig.sql("DROP TRIGGER fail")
    defer.prepare(runner)
    mirror = pending.path.read_bytes()
    assert asyncio.run(defer.tick(runner)) == 1
    pending.path.write_bytes(mirror)
    assert asyncio.run(defer.tick(rig.runner())) == 0


def test_mirror_unwritable(rig, monkeypatch):
    rig.tick(paused=True)
    runner = rig.runner()
    def fail():
        raise OSError("read only")
    monkeypatch.setattr(runner._kanban_pending_wakes, "write", fail)
    assert asyncio.run(defer.tick(runner)) == 1
    assert runner._kanban_pending_wakes.unsaved
    assert rig.states() == [("delivered",)]


def test_stale_receipt(rig):
    from hermes_cli import kanban_wakes as wakes
    rig.tick(paused=True)
    row, = rig.runner()._kanban_pending_wakes.rows.values()
    rig.sql("UPDATE owed_wakes SET gen=gen+2")
    assert not wakes.gateway_op("take", row["board"], task_id=rig.tid, refs=row["wake_refs"], boot_id="old")
    assert rig.states() == [("deferred",)]


def test_failed_admission_rollback(rig, monkeypatch):
    rig.tick(paused=True)
    async def refuse(event):
        event._gateway_accepted = False
    with monkeypatch.context() as m:
        m.setattr(rig.adapter, "handle_message", refuse)
        assert asyncio.run(defer.tick(rig.runner())) == 0
    rec.switch(rig.home, owed_wakes="off")
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert rig.states() == [("delivered",)]


def test_passive_is_not_a_turn(rig, monkeypatch):
    block(rig)
    rig.sql("UPDATE tasks SET assignee='worker'")
    with monkeypatch.context() as m:
        m.setattr(owner, "resolve_settings", lambda: (False, ()))
        rig.tick(paused=True)
    assert rig.adapter.sent and not rig.adapter.handled
    assert scan(rig) == 1
    assert rig.states() == [("delivered",)]


def test_structured_board_overrides_rendered_claim():
    from gateway import kanban_wake_freshness as fresh
    text = ("[obligations] card t_aaa has 1 open decision(s); claim one to hold it:\n"
            "- ob_abc (open): choose\n  claim: hermes kanban --board default obligation claim ob_abc")
    sent, meta = fresh.obligation_wake(text, board="ops", detail=dict(card_id="t_aaa", obligation_ids=["ob_abc"]))
    row, = meta[fresh.OBLIGATION_META_KEY]["rows"]
    assert row["board"] == "ops" and sent == meta[fresh.OBLIGATION_META_KEY]["text"]
    assert "hermes kanban --board ops obligation claim ob_abc" in sent and "--board default" not in sent


def test_structured_control_preserves_claim_rows():
    from gateway import kanban_wake_freshness as fresh
    ids = ["ob_abc", "ob_def"]
    body = "\n".join(f"- {i} (open): choose\n  claim: hermes kanban --board default obligation claim {i}" for i in ids)
    text = "[obligations] card t_aaa has 2 open decision(s); claim one to hold it:\n" + body
    _, meta = fresh.obligation_wake(text, detail=dict(card_id="t_aaa", obligation_ids=ids))
    assert [r["text"] for r in meta[fresh.OBLIGATION_META_KEY]["rows"]] == [
        f"- {i} (open): choose\n  claim: hermes kanban --board default obligation claim {i}" for i in ids]


def pinned_copy(rig, monkeypatch):
    """A file to pin. It is a copy of the default board: a write meant for the one finds its card on the other too."""
    import sqlite3
    from contextlib import closing
    from hermes_cli import kanban_db as kb

    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — it turns every pin off; the home is a tmp one
    path = rig.home.parent / "pinned.db"
    with closing(sqlite3.connect(kb.kanban_db_path())) as src, closing(sqlite3.connect(path)) as dst:
        src.backup(dst)
    return path


@pytest.mark.parametrize("then,now", [("default", "copy"), ("copy", "default"), ("copy", None)])
def test_import_waits_for_the_pin_its_wake_was_deferred_under(rig, monkeypatch, then, now):
    import sqlite3
    from contextlib import closing
    from hermes_cli import kanban_db as kb

    def wakes(path):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT state FROM owed_wakes").fetchall()

    def fire():
        runner = rig.runner()       # a restarted gateway
        return asyncio.run(defer.tick(runner)), defer._state(runner)

    files = {"default": kb.kanban_db_path(), "copy": pinned_copy(rig, monkeypatch)}
    pin, other = files[then], files[now or "default"]
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pin))
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="on")
    if now:
        monkeypatch.setenv("HERMES_KANBAN_DB", str(other))
    else:
        monkeypatch.delenv("HERMES_KANBAN_DB")
    for _ in range(2):
        fired, state = fire()
        (key, row), = state.rows.items()
        assert fired == 0 and state.unimported == {key} and "wake_refs" not in row and row["db_pin"] == str(pin)
        assert wakes(other) == wakes(pin) == []
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pin))
    for fired in (1, 0):
        sent, state = fire()
        assert sent == fired and not state.rows
        assert len(rig.adapter.handled) == 1 and wakes(pin) == [("delivered",)]
    assert wakes(other) == []


# What ``PendingWakes.add`` must be given to make a row again.
ROW_FIELDS = ("board", "sub", "sub_profile", "cursor", "kinds", "text", "reason", "owner", "home_sid", "session_key",
              "event_ts")


def deferred_under(rig, monkeypatch, pin, mode="off"):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pin))
    rec.switch(rig.home, owed_wakes=mode)
    rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="on")


def restarted(rig, now=None):
    """``(wakes sent, rows left)`` of the first tick of a new gateway."""
    runner = rig.runner()
    return asyncio.run(defer.tick(runner, now=now)), list(defer._state(runner).rows.values())


@pytest.mark.parametrize("push", [True, False])
def test_owner_is_told_once_that_the_pin_of_its_wake_stays_away(rig, monkeypatch, push):
    from hermes_cli import kanban_db as kb

    first, second = kb.kanban_db_path(), pinned_copy(rig, monkeypatch)
    deferred_under(rig, monkeypatch, first)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(second))
    told = rig.adapter.sent
    if not push:        # an adapter without lines: the chat is reached by a turn
        from gateway import wake
        told = []

        async def deliver(adapter, *, text, **kwargs):
            told.append(text)
        monkeypatch.setattr(rig.adapter, "supports_async_delivery", False, raising=False)
        monkeypatch.setattr(wake, "deliver_wake", deliver)
    told.clear()
    _, (row,) = restarted(rig)
    due = row["first_seen"] + 24 * 3600
    assert restarted(rig, due - 1) == (0, [row]) and not told
    for now in (due, due + 5, due + 90000):
        assert restarted(rig, now) == (0, [{**row, "pin_told": True}])
        text, = told
        assert all(name in text for name in (rig.tid, str(first), str(second)))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(first))
    rig.sql("UPDATE kanban_notify_subs SET last_event_id=0")
    deferred_under(rig, monkeypatch, first)     # a later event joins the row
    told.clear()
    monkeypatch.setenv("HERMES_KANBAN_DB", str(second))
    assert restarted(rig, due + 90000)[0] == 0 and not told
    for path in (second, first):
        monkeypatch.setenv("HERMES_KANBAN_DB", str(path))
        assert not rig.states()
    assert restarted(rig, due + 90001) == (1, [])       # the pin is back


def test_owner_is_told_once_about_a_wake_that_has_a_receipt(rig, monkeypatch):
    """The open file is a copy with the same receipt, and the board's name was removed since."""
    from hermes_cli import kanban_db as kb, kanban_wakes

    first = kb.kanban_db_path()
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — as in pinned_copy
    deferred_under(rig, monkeypatch, first, mode="on")
    second = pinned_copy(rig, monkeypatch)
    row, = defer._state(rig.runner()).rows.values()
    assert row["wake_refs"] and row["db_pin"] == str(first)
    due, told = row["first_seen"] + defer.PIN_NOTICE_S, rig.adapter.sent
    told.clear()

    def away_from_pin(now):
        with monkeypatch.context() as m:
            m.setenv("HERMES_KANBAN_DB", str(second))
            m.setattr(kanban_wakes, "_board_slug", lambda board: None)
            return restarted(rig, now)

    assert away_from_pin(due - 1) == (0, [row]) and not told
    for now in (due, due + 5):
        assert away_from_pin(now) == (0, [{**row, "pin_told": True}]) and len(told) == 1
    defer.prepare(rig.runner())     # the pin is back, and the board's own copy of the row is read
    assert away_from_pin(due + 10) == (0, [{**row, "pin_told": True}]) and len(told) == 1
    assert restarted(rig, due + 11) == (1, []) and rig.states() == [("delivered",)]
    told.clear()
    assert away_from_pin(due + 12) == (0, []) and not told      # sent since: the copy's old row is no wake


@pytest.mark.parametrize("pinned", [False, True])
def test_a_failed_write_puts_back_the_row_held_before(rig, monkeypatch, pinned):
    from hermes_cli import kanban_db as kb

    if pinned:
        monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — as in pinned_copy
        deferred_under(rig, monkeypatch, kb.kanban_db_path())
    else:
        rec.switch(rig.home, owed_wakes="off")
        rig.tick(paused=True)
    runner = rig.runner()
    state = defer._state(runner)
    (key, row), = state.rows.items()
    before = {key: dict(row)}

    def full():
        raise OSError("disk full")
    monkeypatch.setattr(state, "write", full)
    with pytest.raises(OSError):
        asyncio.run(defer.record(runner, **{**{f: row[f] for f in ROW_FIELDS}, "text": "a later event"}))
    assert state.rows == before


def test_a_row_added_while_the_board_is_away_has_the_key_of_a_row_without_a_pin(rig, monkeypatch):
    from hermes_cli import kanban_coordinator as coordinator

    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned_copy(rig, monkeypatch)))
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    state = defer._state(rig.runner())
    row, = state.rows.values()
    state.rows.clear()
    monkeypatch.setattr(coordinator, "away",
                        lambda *_a: coordinator.Pointer(state=coordinator.AWAY, home="b-host", ssh="b"))
    new = state.add(**{f: row[f] for f in ROW_FIELDS})
    assert "db_pin" not in new and list(state.rows) == [defer.row_key(new["board"], new["sub"])]


def test_notice_that_failed_is_tried_again_later(rig, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import kanban_db as kb

    other = pinned_copy(rig, monkeypatch)
    deferred_under(rig, monkeypatch, kb.kanban_db_path())
    monkeypatch.setenv("HERMES_KANBAN_DB", str(other))
    runner, tries = rig.runner(), []

    async def send(chat_id, text, metadata=None):
        assert metadata["_interim_send"]    # a turn that streams in the chat goes on
        tries.append(text)
        return SimpleNamespace(success=len(tries) > 1, error="chat is down")

    monkeypatch.setattr(rig.adapter, "send", send)
    row, = defer._state(runner).rows.values()
    due = row["first_seen"] + defer.PIN_NOTICE_S
    for now, sent in [(due, 1), (due + 5, 1), (due + defer.PIN_NOTICE_RETRY_S, 2), (due + 90000, 2)]:
        asyncio.run(defer.tick(runner, now=now))
        assert len(tries) == sent


@pytest.mark.parametrize("mirror", ["kept", "lost"])
def test_wakes_of_two_files_with_one_board_name_are_both_sent(rig, monkeypatch, mirror):
    from hermes_cli import kanban_db as kb

    first, second = kb.kanban_db_path(), pinned_copy(rig, monkeypatch)
    deferred_under(rig, monkeypatch, first)
    before = defer.state_path().read_bytes()
    deferred_under(rig, monkeypatch, second, mode="off" if mirror == "kept" else "on")
    if mirror == "lost":    # the second wake is in the rows of its board only
        defer.state_path().write_bytes(before)
    sent, rows = restarted(rig)
    assert sent == 1 and [row["db_pin"] for row in rows] == [str(first)] and rig.states() == [("delivered",)]
    monkeypatch.setenv("HERMES_KANBAN_DB", str(first))
    assert restarted(rig) == (1, []) and rig.states() == [("delivered",)]
    assert len(rig.adapter.handled) == 2


def test_a_copy_of_the_board_does_not_stand_in_for_the_file_a_wake_waits_for(rig, monkeypatch):
    """The copy has the recorded part of a mixed wake too, and the board's name was removed since."""
    import json
    from hermes_cli import kanban_db as kb, kanban_wakes

    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — as in pinned_copy
    first = kb.kanban_db_path()
    deferred_under(rig, monkeypatch, first, mode="on")
    saved = json.loads(defer.state_path().read_text(encoding="utf-8"))
    row, = saved["pending"].values()
    row["has_legacy_wake"] = True
    defer.state_path().write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned_copy(rig, monkeypatch)))
    monkeypatch.setattr(kanban_wakes, "_board_gone", lambda board: True)
    assert restarted(rig) == (0, [row]) and rig.states() == [("deferred",)]


def test_a_pinned_row_from_before_the_pin_was_in_its_key(rig, monkeypatch):
    import json
    from hermes_cli import kanban_db as kb

    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — as in pinned_copy
    deferred_under(rig, monkeypatch, kb.kanban_db_path())
    (key, row), = json.loads(defer.state_path().read_text(encoding="utf-8"))["pending"].items()
    defer.state_path().write_text(json.dumps({"pending": {defer.row_key(row["board"], row["sub"]): row}}), encoding="utf-8")
    assert defer._state(rig.runner()).rows == {key: row}


def test_import_without_a_pin(rig):
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    (key, row), = defer._state(rig.runner()).rows.items()
    assert "db_pin" not in row and key == f"{row['board']}|{rig.tid}|telegram|chat-1|"
    rec.switch(rig.home, owed_wakes="on")
    runner = rig.runner()
    assert asyncio.run(defer.tick(runner)) == 1 and not defer._state(runner).rows
    assert len(rig.adapter.handled) == 1 and rig.states() == [("delivered",)]


def test_a_wake_deferred_while_the_board_was_away_is_imported_when_it_is_back(rig, monkeypatch):
    """Prism cb72325ca39d: the pin of then named a file of this computer, and the wake was another computer's board's."""
    from hermes_cli import kanban_coordinator as coordinator

    add = defer.PendingWakes.add

    def add_away(*args, **kwargs):
        with monkeypatch.context() as m:
            m.setattr(coordinator, "away",
                      lambda *_a: coordinator.Pointer(state=coordinator.AWAY, home="b-host", ssh="b"))
            return add(*args, **kwargs)

    rec.switch(rig.home, owed_wakes="off")
    with monkeypatch.context() as then:
        then.setenv("HERMES_KANBAN_DB", str(pinned_copy(rig, then)))
        then.setattr(defer.PendingWakes, "add", add_away)
        rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="on")
    runner = rig.runner()       # restarted without the pin, and the board is here again
    row, = defer._state(runner).rows.values()
    assert "db_pin" not in row
    assert asyncio.run(defer.tick(runner)) == 1 and not defer._state(runner).rows
    assert len(rig.adapter.handled) == 1 and rig.states() == [("delivered",)]


@pytest.mark.parametrize("pinned", [False, True])
def test_away_import_uses_gateway_store(rig, monkeypatch, pinned):
    import json
    from hermes_cli import conversations, kanban_coordinator as coordinator, kanban_wakes

    rec.switch(rig.home, owed_wakes="off")
    if pinned:      # the pin of this computer says nothing about the file of the board's home
        monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned_copy(rig, monkeypatch)))
    rig.tick(paused=True)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    rec.switch(rig.home, owed_wakes="on")

    def rpc(reader, target, **kwargs):
        def unavailable(*args):
            raise conversations.ConversationStoreUnavailable("board has no chats")
        with monkeypatch.context() as m:
            m.setattr(coordinator, "away", lambda: None)
            m.setattr(conversations, "get", unavailable)
            return kanban_wakes.gateway_op(**json.loads(json.dumps(kwargs)))

    pointer = coordinator.Pointer(state=coordinator.AWAY, home="b-host", ssh="b")
    monkeypatch.setattr(coordinator, "away", lambda: pointer)
    monkeypatch.setattr(coordinator, "at_home", rpc)
    defer.prepare(home_said_on(rig.runner()))
    assert rig.states() == [("deferred",)]


def test_shadow_finish_failure_does_not_repeat(rig, monkeypatch):
    from hermes_cli import kanban_wakes
    block(rig)
    rec.switch(rig.home, owed_wakes="shadow")
    original = kanban_wakes.gateway_op
    def fail(action, *args, **kwargs):
        if action == "finish":
            raise OSError("board offline")
        return original(action, *args, **kwargs)
    monkeypatch.setattr(kanban_wakes, "gateway_op", fail)
    assert scan(rig) == 1
    assert not owner.WakeState(owner.state_path()).pending


def test_missing_home_not_held(rig):
    block(rig)
    rig.sql("UPDATE tasks SET home_conversation_id='gone'")
    assert scan(rig) == 0
    assert not owner.WakeState(owner.state_path()).pending


def test_rollback_during_deferred_claim(rig):
    from hermes_cli import kanban_wakes
    rig.tick(paused=True)
    row, = rig.runner()._kanban_pending_wakes.rows.values()
    assert kanban_wakes.gateway_op("take", row["board"], task_id=rig.tid, refs=row["wake_refs"], boot_id="gone")
    rec.switch(rig.home, owed_wakes="off")
    runner = rig.runner()
    assert asyncio.run(defer.tick(runner)) == 0
    assert runner._kanban_pending_wakes.rows
    rig.sql("UPDATE owed_wakes SET claim_expires=0")
    assert asyncio.run(defer.tick(runner)) == 1
    assert rig.states() == [("delivered",)]


def test_a_later_event_on_one_file_leaves_the_wake_of_the_other(rig, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import kanban_db as kb

    first, second = kb.kanban_db_path(), pinned_copy(rig, monkeypatch)
    for path in (first, second):
        deferred_under(rig, monkeypatch, path)
    runner = rig.runner()
    rows = defer._state(runner).rows
    assert len(rows) == 2
    later = {"board": next(iter(rows.values()))["board"], "sub": next(iter(rows.values()))["sub"],
             "events": [SimpleNamespace(id=10**6)]}
    asyncio.run(defer.retire(runner, later))
    assert [row["db_pin"] for row in rows.values()] == [str(first)]


def notice_through(rig, monkeypatch, adapter, sub_profile=None):
    """The tick of a restarted gateway in which the notice of a wake held for its pin is due, sent by *adapter*."""
    from gateway import kanban_watchers_notifier as notifier
    from hermes_cli import kanban_db as kb

    other = pinned_copy(rig, monkeypatch)
    deferred_under(rig, monkeypatch, kb.kanban_db_path())
    monkeypatch.setenv("HERMES_KANBAN_DB", str(other))
    monkeypatch.setattr(notifier, "_adapter_for_subscription", lambda *a: adapter)
    runner = rig.runner()
    row, = defer._state(runner).rows.values()
    row["sub_profile"] = sub_profile
    return runner, lambda: asyncio.run(defer.tick(runner, now=row["first_seen"] + defer.PIN_NOTICE_S)), row


def test_notice_through_a_relay_names_the_platform_of_its_chat(rig, monkeypatch):
    """No inbound message told the relay the chat's platform since the restart."""
    from gateway.config import PlatformConfig
    from gateway.relay.adapter import RelayAdapter
    from tests.gateway.relay.stub_connector import StubConnector
    from tests.gateway.relay.test_relay_adapter import make_desc

    connector = StubConnector(make_desc(platform="slack"))
    connector._identities.append(("telegram", ""))
    _, tick, row = notice_through(rig, monkeypatch, RelayAdapter(PlatformConfig(), connector._descriptor, connector))
    tick()
    assert row["pin_told"] and connector.sent_platforms == ["telegram"]
    assert "_relay_logical_platform" not in connector.sent[0]["metadata"]


def test_notice_turn_runs_in_the_home_of_the_served_profile(rig, monkeypatch):
    from types import SimpleNamespace
    from hermes_constants import get_hermes_home

    ops, homes = rig.home / "profiles" / "ops", []
    ops.mkdir(parents=True)

    async def turn(*, session_id, text, profile, **_):
        homes.append((profile, get_hermes_home()))
    monkeypatch.setattr(rig.adapter, "supports_async_delivery", False, raising=False)
    monkeypatch.setattr(rig.adapter, "run_internal_session_turn", turn, raising=False)
    runner, tick, row = notice_through(rig, monkeypatch, rig.adapter, "ops")
    runner.config = SimpleNamespace(multiplex_profiles=True)
    runner._resolve_profile_home_for_source = lambda source: ops
    tick()
    assert row["pin_told"] and homes == [("ops", ops)]


@pytest.mark.parametrize("folder", ["/b", "/home/someone/" + "deep/" * 40])
def test_notice_line_of_a_local_chat_tells_the_two_files_apart(folder):
    from gateway.wake import _RECEIPT_CHARS

    line = defer._pin_receipt({"task_id": "t_0123abcd", "db_pin": f"{folder}/one/kanban.db"}, 90000, f"{folder}/two/kanban.db")
    assert len(line) <= _RECEIPT_CHARS and "/one/kanban.db" in line and "/two/kanban.db" in line
