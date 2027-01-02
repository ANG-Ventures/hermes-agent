"""What must hold before ``records.owed_wakes`` leaves off: gateways on older code, a file and rows that disagree, and
a way back to off."""
import asyncio
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from gateway import kanban_home_link as khl, kanban_owner_wake as owner, kanban_wake_defer as defer
from gateway import kanban_watchers_notifier as notifier
from gateway.config import GatewayConfig, Platform
from gateway.kanban_home_link import home_link
from gateway.session import SessionSource, SessionStore
from tests.gateway import test_kanban_notifier_conversation as conversation_board
from tests.gateway.test_kanban_owed_wakes_switch import MODES, Away, block, chat, gateway, mismatches, tick, turns
from tests.gateway.test_kanban_wake_defer import _human_review_task
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import conversations, kanban_db as kb, kanban_db_connect as kbc, kanban_db_notify as kbn
from hermes_cli import kanban_wakes, record_switch

rig = conversation_board.rig
FILE_MODES = pytest.mark.parametrize("mode", ["off", "shadow"])


def handoff(rig, summary="again"):
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, rig.tid, "review_requested", {"summary": summary})


def mixed(rig):
    """One deferred row with a recorded wake and, since the switch went back to off, one without a record."""
    rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="off")
    handoff(rig)
    rig.tick(paused=True)
    row, = defer._state(rig.runner()).rows.values()
    assert row["wake_refs"] and row["has_legacy_wake"]
    return row


def fire(rig):
    runner = rig.runner()
    fired = asyncio.run(defer.tick(runner))
    return fired, defer._state(runner).rows


# --- a gateway on code from before the wake plan -----------------------------


@MODES
def test_older_gateway_gets_its_line_and_its_wake(rig, monkeypatch, caplog, mode):
    rec.switch(rig.home, owed_wakes=mode)
    rig.sql("UPDATE tasks SET boomerang_wake=0")
    away = Away(monkeypatch)
    answer = away.at_home

    def older(reader, pointer, **kwargs):
        if reader == "notify-claim":
            for item in kwargs["items"]:
                del item["wake"]
        return answer(reader, pointer, **kwargs)

    monkeypatch.setattr(away.co, "at_home", older)
    runner = gateway(rig)
    for n in (1, 2):
        tick(rig, monkeypatch, runner)
        assert len(rig.adapter.sent) == n and turns(rig) == ["chat-1"] * n
        handoff(rig)
    assert not rig.states()
    told = [r for r in caplog.records if "sends no wake plan" in r.getMessage()]
    assert len(told) == (0 if mode == "off" else 1)


@pytest.mark.parametrize("profile", ["../../escaped", "..", "/tmp/escaped"])
def test_note_of_an_older_caller_stays_in_its_directory(rig, caplog, profile):
    for _ in range(2):
        notifier._note_old_caller(profile)
    notes = kb.kanban_home() / "kanban" / "notify-callers-without-wake-plan"
    assert len(list(notes.iterdir())) == 1 and not list(rig.home.rglob("escaped"))
    assert len([r for r in caplog.records if f"profile {profile} runs" in r.getMessage()]) == 1


# --- the file and the rows disagree ------------------------------------------


@FILE_MODES
def test_wake_whose_row_is_missing_is_sent_from_the_file(rig, caplog, mode):
    rec.switch(rig.home, owed_wakes="shadow")
    rig.tick(paused=True)
    assert rig.states() == [("deferred",)]
    rig.sql("DELETE FROM owed_wakes")
    rec.switch(rig.home, owed_wakes=mode)
    caplog.clear()
    assert fire(rig) == (1, {})
    assert turns(rig) == ["chat-1"] and len(mismatches(caplog)) == 1
    assert fire(rig) == (0, {})


def refs_of(rig):
    row, = defer._state(rig.runner()).rows.values()
    return row["wake_refs"]


@FILE_MODES
def test_one_missing_row_of_two_is_reported(rig, caplog, mode):
    rec.switch(rig.home, owed_wakes="shadow")
    rig.tick(paused=True)
    handoff(rig)
    rig.tick(paused=True)
    lost, kept = (ref[0] for ref in refs_of(rig))
    rig.sql(f"DELETE FROM owed_wakes WHERE id='{lost}'")
    rec.switch(rig.home, owed_wakes=mode)
    caplog.clear()
    assert fire(rig) == (1, {})
    told, = mismatches(caplog)
    assert lost in told and kept not in told
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


def test_missing_row_beside_an_expired_claim_is_reported(rig, caplog):
    rig.tick(paused=True)
    handoff(rig)
    rig.tick(paused=True)
    lost, kept = (ref[0] for ref in refs_of(rig))
    assert len(kanban_wakes.gateway_op("take", "default", task_id=rig.tid, refs=refs_of(rig), boot_id="gone")) == 2
    rig.sql(f"DELETE FROM owed_wakes WHERE id='{lost}'")    # and the gateway died before it sent the wake
    rig.sql("UPDATE owed_wakes SET claim_expires=0")
    rec.switch(rig.home, owed_wakes="shadow")
    caplog.clear()
    assert fire(rig) == (1, {})
    told, = mismatches(caplog)
    assert lost in told and kept not in told
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


@FILE_MODES
def test_missing_row_of_a_joined_wake_is_reported(rig, caplog, mode):
    mixed(rig)
    rec.switch(rig.home, owed_wakes=mode)
    rig.sql("DELETE FROM owed_wakes")
    caplog.clear()
    assert fire(rig) == (1, {})
    assert len(mismatches(caplog)) == 1


@FILE_MODES
def test_wake_whose_row_is_missing_is_still_dropped_with_its_card(rig, caplog, mode):
    rec.switch(rig.home, owed_wakes="shadow")
    rig.tick(paused=True)
    rig.sql("DELETE FROM owed_wakes")
    rig.sql("UPDATE tasks SET status='done'")
    rec.switch(rig.home, owed_wakes=mode)
    caplog.clear()
    assert fire(rig) == (0, {})
    assert not turns(rig) and not mismatches(caplog)


@FILE_MODES     # on ends only what it has taken itself
@pytest.mark.parametrize("end", ["delivered", "card done", "platform gone"])
def test_claim_of_another_holder_is_not_settled(rig, mode, end):
    mixed(rig)
    rec.switch(rig.home, owed_wakes=mode)
    # The file was written, the gateway died before the row was deferred, and another took the wake after the lease.
    rig.sql("UPDATE owed_wakes SET state='claimed', holder='owner_wake', holder_boot_id='other', claim_expires=9999999999")
    if end == "card done":
        rig.sql("UPDATE tasks SET status='done'")
    elif end == "platform gone":
        state = defer._state(rig.runner())
        for row in state.rows.values():
            row["platform"] = "no-such-platform"
        state.write()
    assert fire(rig) == (int(end == "delivered"), {})
    assert rig.sql("SELECT state, holder FROM owed_wakes") == [("claimed", "owner_wake")]


# --- the route of a wake that joined a recorded one --------------------------


@FILE_MODES
@pytest.mark.parametrize("gone", ["row", "chat", "both"])
def test_joined_wake_keeps_its_own_route(rig, monkeypatch, mode, gone):
    mixed(rig)
    rec.switch(rig.home, owed_wakes=mode)
    if gone != "chat":
        rig.sql("DELETE FROM owed_wakes")
    if gone != "row":
        monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    assert fire(rig) == (1, {})
    event, = rig.adapter.handled
    assert event.source.chat_id == "chat-1" and "gateway_session_key" not in event.metadata


def test_first_wake_keeps_its_route_when_a_recorded_one_joins(rig):
    pending = defer.PendingWakes(rig.home / "pending.json")
    sub = dict(task_id=rig.tid, platform="telegram", chat_id="chat-1", conversation_id=rig.cid)
    common = dict(board="default", sub_profile=None, kinds=["blocked"], text="t", reason="busy", owner="human:a",
                  home_sid=None, event_ts=1)
    pending.add(sub=sub, cursor=1, session_key="creator", **common)
    for cursor in (2, 3):
        row = pending.add(sub={**sub, "_wake_key": "stored"}, cursor=cursor, session_key="stored",
                          wake_refs=[["ow", cursor, 1]], **common)
        assert (row["session_key"], row["legacy_session_key"]) == ("stored", "creator")
    row = pending.add(sub=sub, cursor=4, session_key="creator-2", **common)
    assert (row["session_key"], row["legacy_session_key"]) == ("stored", "creator-2")


def test_joined_wake_of_an_older_file_outlives_its_stored_chat(rig, monkeypatch):
    mixed(rig)
    state = defer._state(rig.runner())
    for row in state.rows.values():
        del row["legacy_session_key"]       # written before the row kept it
    state.write()
    rig.sql(f"UPDATE owed_wakes SET attempts={notifier.MAX_SEND_FAILURES - 1}")
    get = conversations.get
    monkeypatch.setattr(conversations, "get", lambda cid: (c := get(cid)) and replace(c, state="gone"))
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    rec.switch(rig.home, owed_wakes="on")
    assert fire(rig) == (1, {})
    assert turns(rig) == ["chat-1"] and ("dead",) not in rig.states()


def test_imported_wake_keeps_its_route_when_a_recorded_one_joins(rig, monkeypatch):
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="on")
    defer.prepare(rig.runner())
    handoff(rig)
    rig.tick(paused=True)
    row, = defer._state(rig.runner()).rows.values()
    assert len(row["wake_refs"]) == 2 and not row.get("has_legacy_wake")
    rig.sql(f"UPDATE owed_wakes SET attempts={notifier.MAX_SEND_FAILURES - 1}")
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    assert fire(rig) == (1, {})
    assert turns(rig) == ["chat-1"] and set(rig.states()) == {("delivered",)}


def test_imported_wake_without_its_rows_goes_by_its_own_route(rig):
    mixed(rig)
    rec.switch(rig.home, owed_wakes="on")
    defer.prepare(rig.runner())
    row, = defer._state(rig.runner()).rows.values()
    assert "_wake_key" in row["sub"] and not row.get("has_legacy_wake")
    rec.switch(rig.home, owed_wakes="off")
    rig.sql("DELETE FROM owed_wakes")
    assert fire(rig) == (1, {})
    event, = rig.adapter.handled
    assert "gateway_session_key" not in event.metadata      # the stored chat still resolves


def test_wake_deferred_in_shadow_keeps_its_route_when_one_of_on_joins(rig, monkeypatch):
    rec.switch(rig.home, owed_wakes="shadow")
    rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="on")
    handoff(rig)
    rig.tick(paused=True)
    row, = defer._state(rig.runner()).rows.values()
    assert len(row["wake_refs"]) == 2 and "_wake_key" in row["sub"]
    rig.sql(f"UPDATE owed_wakes SET attempts={notifier.MAX_SEND_FAILURES - 1}")
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    assert fire(rig) == (1, {})
    assert turns(rig) == ["chat-1"] and set(rig.states()) == {("delivered",)}


def test_recorded_wake_follows_its_conversation_to_a_new_key(rig, monkeypatch):
    rig.tick(paused=True)
    moved = rig.store.get_or_create_session(replace(rig.entry.origin, user_id="renamed")).session_key
    old, lookup = rig.entry.session_key, rig.store.lookup_by_session_key
    assert moved != old and conversations.rekey(rig.cid, moved)
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None if key == old else lookup(key))
    rig.sql(f"UPDATE owed_wakes SET attempts={notifier.MAX_SEND_FAILURES - 1}")
    assert fire(rig) == (1, {})
    event, = rig.adapter.handled
    assert event.metadata["gateway_session_key"] == moved and rig.states() == [("delivered",)]


def test_recorded_wake_whose_chat_is_gone_ends(rig, monkeypatch):
    rig.tick(paused=True)
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    fired, rows = fire(rig)
    assert not fired and rows and rig.states() == [("deferred",)]
    rig.sql(f"UPDATE owed_wakes SET attempts={notifier.MAX_SEND_FAILURES - 1}")
    assert fire(rig) == (0, {})
    assert rig.states() == [("dead",)] and not rig.adapter.handled


# --- a store that cannot be read says nothing about a route ------------------


@pytest.fixture
def unread_routes(rig, monkeypatch):
    """The gateway started again while state.db's routing index cannot be read, and sessions.json lacks the chat."""
    routing = type(rig.store._routing_persistence.routing)
    (rig.home / "sessions" / "sessions.json").unlink(missing_ok=True)
    outage = pytest.MonkeyPatch()

    def unread(*args, **kwargs):
        raise OSError("state.db cannot be read")

    outage.setattr(routing, "load_routing_entries", unread)
    rig.store = SessionStore(rig.home / "sessions", GatewayConfig())
    runner = rig.runner

    def restarted(paused=False):
        made = runner(paused)
        made.session_store = rig.store
        return made

    rig.runner = restarted
    yield outage.undo
    outage.undo()


@pytest.fixture
def deferred(rig):
    rig.tick(paused=True)
    rig.sql(f"UPDATE owed_wakes SET attempts={2 * notifier.MAX_SEND_FAILURES}")


def test_deferred_wake_outlives_an_unread_routing_index(rig, deferred, unread_routes):
    for _ in range(2):
        fired, rows = fire(rig)
        assert not fired and rows and rig.states() == [("deferred",)] and not rig.adapter.handled
    unread_routes()
    assert fire(rig) == (1, {})
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


def test_new_wake_outlives_an_unread_routing_index(rig, unread_routes, monkeypatch):
    conversation_board.collect(rig)
    rig.sql(f"UPDATE owed_wakes SET attempts={2 * notifier.MAX_SEND_FAILURES}")
    runner = gateway(rig)
    runner.session_store = rig.store
    tick(rig, monkeypatch, runner)
    assert rig.states() == [("owed",)] and not rig.adapter.handled
    unread_routes()
    tick(rig, monkeypatch, runner)
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


@pytest.fixture(params=["deferred", "owed"])
def three_wakes(rig, request):
    """One wake each for three chats: parked by the load gate, or left on the board by a gateway that died."""
    for n in (2, 3):
        _entry, cid = chat(rig, f"chat-{n}")
        rig.sql(f"UPDATE kanban_notify_subs SET chat_id='chat-{n}', conversation_id='{cid}', user_id=NULL "
                f"WHERE task_id='{_human_review_task()}'")
    if request.param == "deferred":
        rig.tick(paused=True)
    else:
        notifier._notifier_collect(rig.runner(), kb, notifier_profile="default", gc_due=False, gc_retention_days=0)
        rig.sql("UPDATE kanban_notify_subs SET open_claim=NULL")
    assert rig.states() == [(request.param,)] * 3


@pytest.fixture
def episode(rig, monkeypatch, caplog):
    """``at(runner, seconds)``: one tick then. ``pages`` sent, and what was ``said()`` in the log about wakes."""
    clock, pages = [1000.0], []
    monkeypatch.setattr(khl, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr("hermes_cli.kanban._notify_script_path", lambda: "notify.py")
    monkeypatch.setattr(khl, "subprocess", SimpleNamespace(
        DEVNULL=None, SubprocessError=OSError,
        run=lambda cmd, **kw: pages.append(cmd[cmd.index("--send") + 1]) or SimpleNamespace(returncode=0)))

    def at(runner, seconds):
        clock[0] = 1000.0 + seconds
        tick(rig, monkeypatch, runner)
        for thread in threading.enumerate():
            if thread.name == "kanban-held-wakes-page":
                thread.join()

    def said():
        return [r for r in caplog.records if r.name.startswith("gateway") and "wake" in r.getMessage()
                and r.levelname in ("WARNING", "ERROR")]

    return SimpleNamespace(at=at, pages=pages, said=said)


def test_wakes_held_for_an_unread_routing_index_are_paged_once(rig, three_wakes, unread_routes, episode, caplog):
    pages, said = episode.pages, episode.said
    runner = gateway(rig)
    runner.session_store = rig.store

    def at(seconds):
        episode.at(runner, seconds)

    for seconds in (0, 5, 299):
        at(seconds)
    line, = said()
    assert "3 wake(s) held" in line.getMessage() and str(rig.home / "state.db") in line.getMessage()
    assert not pages and not turns(rig)
    for seconds in (301, 306, 599):
        at(seconds)
    page, = pages
    assert "3 wake(s) held" in page and str(rig.home / "state.db") in page
    assert len(said()) == 2
    # The store tries the index for every wake of every tick: its start has the traceback, then one line.
    faults = [bool(r.exc_info) for r in caplog.records if r.name == "gateway.session"]
    assert faults == [True, False] and not [r for r in caplog.records if r.exc_info and r.name != "gateway.session"]
    unread_routes()
    at(604)
    assert turns(rig) == ["chat-1", "chat-2", "chat-3"] and rig.states() == [("delivered",)] * 3
    assert "read again after 604s" in said()[-1].getMessage()
    at(1000)
    assert len(pages) == 1 and len(said()) == 3


@pytest.mark.parametrize("restarted, damaged", [(False, "file"), (True, "file"), (False, "rows")])
def test_wakes_held_for_an_unread_conversation_store_are_paged_once(rig, episode, monkeypatch, caplog, restarted,
                                                                    damaged):
    pages, said, store = episode.pages, episode.said, str(rig.home / "chats.db")
    _entry, cid = chat(rig, "chat-2")
    rig.sql(f"UPDATE kanban_notify_subs SET chat_id='chat-2', conversation_id='{cid}', user_id=NULL "
            f"WHERE task_id='{_human_review_task()}'")
    rig.tick(paused=True)
    runner = gateway(rig)
    if not restarted:
        defer.prepare(runner)       # the store is lost while the gateway runs
    with monkeypatch.context() as outage:
        def unavailable(cid):
            if cid or damaged == "file":
                raise conversations.ConversationStoreUnavailable("chats.db cannot be read")
        outage.setattr(conversations, "get", unavailable)
        outage.setattr(rig.store, "lookup_by_session_key", lambda key: None)
        for seconds in (0, 5, 299):
            episode.at(runner, seconds)
        line, = said()
        assert "2 wake(s) held" in line.getMessage() and store in line.getMessage() and not pages
        for seconds in (301, 306, 599):
            episode.at(runner, seconds)
        page, = pages
        assert "2 wake(s) held" in page and store in page and len(said()) == 2
        assert not [r for r in caplog.records if r.exc_info] and not turns(rig)
        assert rig.states() == [("deferred",)] * 2
    episode.at(runner, 604)
    assert turns(rig) == ["chat-1", "chat-2"] and rig.states() == [("delivered",)] * 2
    assert "read again after 604s" in said()[-1].getMessage()
    episode.at(runner, 1000)
    assert len(pages) == 1 and len(said()) == 3


def unread_store(monkeypatch, *reads):
    def unavailable(*args, **kwargs):
        raise conversations.ConversationStoreUnavailable("chats.db cannot be read")

    for read in reads:
        monkeypatch.setattr(conversations, read, unavailable)


def one_episode(rig, runner, episode, caplog, outage, wakes):
    """The store cannot be read for 599 s: one line, one page, one line more, and nothing else is logged."""
    def told():
        return [r.getMessage() for r in caplog.records if r.name.startswith("gateway") and r.levelname in ("WARNING", "ERROR")]

    caplog.clear()
    for seconds in (0, 5, 299):
        episode.at(runner, seconds)
    line, = told()
    assert f"{wakes} wake(s) held, the conversation store" in line and not episode.pages
    for seconds in (301, 306, 599):
        episode.at(runner, seconds)
    page, = episode.pages
    assert f"{wakes} wake(s) held" in page and len(told()) == 2 and not turns(rig)
    outage.undo()
    episode.at(runner, 604)
    assert len(episode.pages) == 1 and "read again after 604s" in told()[-1]


@pytest.mark.parametrize("away", [False, True])
def test_new_wakes_held_for_an_unread_conversation_store_are_paged_once(rig, episode, monkeypatch, caplog, away):
    _entry, cid = chat(rig, "chat-2")
    rig.sql(f"UPDATE kanban_notify_subs SET chat_id='chat-2', conversation_id='{cid}', user_id=NULL "
            f"WHERE task_id='{_human_review_task()}'")
    rig.sql(f"UPDATE kanban_notify_subs SET conversation_id='{cid}', last_event_id=999 "      # nothing waits for it
            f"WHERE task_id='{_human_review_task()}'")
    if away:
        Away(monkeypatch)
    with pytest.MonkeyPatch.context() as outage:
        unread_store(outage, "get")
        one_episode(rig, gateway(rig), episode, caplog, outage, 2)
    assert turns(rig) == ["chat-1", "chat-2"] and rig.states() == [("delivered",)] * 2


@pytest.mark.parametrize("reads", [("get", "of_key"), ("of_key",)])
def test_owner_wakes_held_for_an_unread_conversation_store_are_paged_once(rig, episode, monkeypatch, caplog, reads):
    block(rig)
    rig.sql("DELETE FROM kanban_notify_subs")
    with pytest.MonkeyPatch.context() as outage:
        unread_store(outage, *reads)
        one_episode(rig, gateway(rig), episode, caplog, outage, 1)
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


def test_alerts_home_wake_waits_for_the_conversation_store(rig, episode, monkeypatch, caplog):
    """Its session is known, its conversation cannot be read: no strike against the subscription."""
    from tests.gateway.test_kanban_notify_alerts_home_wake import ALERTS, HUMAN

    entry, _cid = chat(rig, ALERTS, HUMAN, Platform.DISCORD)
    block(rig)
    rig.sql(f"UPDATE tasks SET session_id='{entry.session_key}', home_conversation_id=NULL")
    monkeypatch.setattr(owner, "resolve_settings", lambda: (False, ()))
    runner = gateway(rig)
    runner.adapters[Platform.DISCORD] = rig.adapter
    with pytest.MonkeyPatch.context() as outage:
        unread_store(outage, "of_key")
        one_episode(rig, runner, episode, caplog, outage, 1)
    assert turns(rig) == [ALERTS]


def test_joined_wake_waits_for_the_conversation_store(rig, monkeypatch):
    mixed(rig)
    rec.switch(rig.home, owed_wakes="on")
    defer.prepare(rig.runner())
    moved = rig.store.get_or_create_session(replace(rig.entry.origin, user_id="renamed")).session_key
    old, lookup = rig.entry.session_key, rig.store.lookup_by_session_key
    assert moved != old and conversations.rekey(rig.cid, moved)
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None if key == old else lookup(key))
    with monkeypatch.context() as outage:
        def unavailable(cid):
            raise conversations.ConversationStoreUnavailable(cid)
        outage.setattr(conversations, "get", unavailable)
        fired, rows = fire(rig)
        assert not fired and rows and set(rig.states()) == {("deferred",)} and not rig.adapter.handled
    assert fire(rig) == (1, {})
    event, = rig.adapter.handled
    assert event.metadata["gateway_session_key"] == moved and set(rig.states()) == {("delivered",)}


# --- the board's home has the switch -----------------------------------------


@pytest.fixture
def away_on(rig, monkeypatch):
    """The board is away, its home has *on* and this gateway's own config *off*. A wake waits here."""
    away = Away(monkeypatch)
    monkeypatch.setattr(record_switch, "mode", lambda name, **kw: "on" if away.co.away() is None else "off")
    rig.tick(paused=True)
    assert rig.states() == [("deferred",)]
    return away


def test_away_gateway_defers_by_the_switch_of_the_boards_home(rig, monkeypatch, away_on):
    runner = gateway(rig)
    tick(rig, monkeypatch, runner)      # the home answers
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


def test_away_gateway_keeps_a_wake_whose_chat_is_gone(rig, monkeypatch, away_on):
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    runner = gateway(rig)
    for _ in range(2):
        tick(rig, monkeypatch, runner)
        assert not turns(rig) and rig.states() == [("deferred",)]


def test_away_gateway_waits_until_it_knows_the_switch(rig, monkeypatch, away_on):
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    fired, rows = fire(rig)     # a gateway that has just started: its home has not answered yet
    assert not fired and rows and not turns(rig) and rig.states() == [("deferred",)]


def test_away_gateway_leaves_the_wake_of_another_computer(rig, monkeypatch, away_on):
    rig.sql(f"UPDATE owed_wakes SET attempts={2 * notifier.MAX_SEND_FAILURES}")
    defer.state_path().unlink()         # this gateway serves the same profile and has neither the wake nor its chat
    monkeypatch.setattr(rig.store, "lookup_by_session_key", lambda key: None)
    with monkeypatch.context() as other:
        other.setattr(conversations, "get", lambda cid: None)
        runner = gateway(rig)
        for _ in range(2):
            tick(rig, monkeypatch, runner)
        assert not turns(rig) and rig.states() == [("deferred",)] and not defer._state(runner).rows


def test_wake_on_the_board_waits_for_the_conversation_store(rig, monkeypatch, away_on):
    defer.state_path().unlink()
    runner = gateway(rig)
    with monkeypatch.context() as outage:
        def unavailable(cid):
            raise conversations.ConversationStoreUnavailable(cid)
        outage.setattr(conversations, "get", unavailable)
        tick(rig, monkeypatch, runner)
        assert not turns(rig) and rig.states() == [("deferred",)]
    tick(rig, monkeypatch, runner)
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


@pytest.mark.parametrize("moved", [{"home": "c-host"}, {"epoch": 1}])
def test_away_gateway_forgets_the_switch_of_an_earlier_home(rig, monkeypatch, away_on, moved):
    runner = gateway(rig)
    defer._state(runner)
    home_link(runner).said_mode(away_on.pointer, "on")
    away_on.pointer = replace(away_on.pointer, **moved)
    monkeypatch.setattr(record_switch, "mode", lambda name, **kw: "off")
    rig.sql("DELETE FROM owed_wakes")       # the new home has *off* and not the row: the file is all there is
    assert asyncio.run(defer.tick(runner)) == 0 and defer._state(runner).rows and not turns(rig)
    tick(rig, monkeypatch, runner)          # the new home answers
    assert turns(rig) == ["chat-1"]


@pytest.mark.parametrize("home, own", [("off", "on"), ("on", "on"), ("on", "off")])
def test_away_gateway_imports_when_the_home_says_on(rig, monkeypatch, home, own):
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    _entry, other = chat(rig, "chat-2")
    rig.sql(f"UPDATE kanban_notify_subs SET conversation_id='{other}'")
    away = Away(monkeypatch)
    monkeypatch.setattr(record_switch, "mode", lambda name, **kw: home if away.co.away() is None else own)
    runner = gateway(rig)
    away.silent = True
    tick(rig, monkeypatch, runner)      # not known yet: neither imported nor sent
    assert not turns(rig) and "import" not in away.calls and defer._state(runner).rows
    away.silent = False
    tick(rig, monkeypatch, runner)
    assert turns(rig) == ["chat-1" if home == "off" else "chat-2"]
    assert rig.states() == ([] if home == "off" else [("delivered",)])


SWITCHES = pytest.mark.parametrize("home, own", [("on", "off"), ("off", "on")])


def switched(monkeypatch, home, own):
    away = Away(monkeypatch)
    monkeypatch.setattr(record_switch, "mode", lambda name, **kw: home if away.co.away() is None else own)
    return away


@SWITCHES
def test_control_wake_goes_by_the_switch_of_the_boards_home(rig, monkeypatch, home, own):
    from tests.gateway.test_control_socket_wake import HUMAN, RecordingAdapter, _human_turn, _params, _runner

    away = switched(monkeypatch, home, own)
    entry = _human_turn(rig.store)
    conversations.upsert(entry.origin, profile="default", session_key=entry.session_key, session_id=entry.session_id)
    adapter = RecordingAdapter()
    runner = _runner(rig.store, adapter)
    home_link(runner).said_mode(away.pointer, home)
    params = _params(text="opaque", user_id=HUMAN, card_id=rig.tid, obligation_ids=["ob_123456789abc"])
    assert asyncio.run(runner._deliver_control_wake(params))["delivered"]
    event, = adapter.handled
    assert event.metadata.get("obligation_ids") == (params["obligation_ids"] if home == "on" else None)


# A subscription whose chat was not recorded is woken without a record of the wake, also in *on*.
RECORDED_SUB = pytest.mark.parametrize("recorded_sub", [True, False])


@SWITCHES
@RECORDED_SUB
def test_away_owner_is_woken_once_by_the_switch_of_the_boards_home(rig, monkeypatch, home, own, recorded_sub):
    block(rig)
    rig.sql("UPDATE kanban_notify_subs SET user_id='member', chat_type='group', delivery_metadata=NULL")
    if not recorded_sub:
        rig.sql("UPDATE kanban_notify_subs SET conversation_id=NULL")
    switched(monkeypatch, home, own)
    runner = gateway(rig)
    for _ in range(2):
        tick(rig, monkeypatch, runner)
    assert turns(rig) == ["chat-1"]
    assert rig.states() == ([("delivered",)] if home == "on" and recorded_sub else [])


@SWITCHES
@RECORDED_SUB
def test_away_alerts_home_is_woken_once_by_the_switch_of_the_boards_home(rig, monkeypatch, home, own, recorded_sub):
    from tests.gateway.test_kanban_notify_alerts_home_wake import ALERTS, HUMAN

    entry, cid = chat(rig, ALERTS, HUMAN, Platform.DISCORD)
    block(rig)
    # Off goes by the session; only the recorded home still finds the chat of a session that is gone.
    sid = "operator:old" if home == "on" else entry.session_key
    rig.sql(f"UPDATE tasks SET session_id='{sid}', home_conversation_id='{cid}'")
    if not recorded_sub:
        rig.sql("UPDATE kanban_notify_subs SET conversation_id=NULL")
    switched(monkeypatch, home, own)
    runner = gateway(rig)
    runner.adapters[Platform.DISCORD] = rig.adapter
    with monkeypatch.context() as notifier_only:
        notifier_only.setattr(owner, "resolve_settings", lambda: (False, ()))
        tick(rig, monkeypatch, runner)
    assert turns(rig) == [ALERTS]
    assert rig.sql(f"SELECT state FROM owed_wakes WHERE recipient='{cid}'") == ([("delivered",)] if home == "on" else [])
    tick(rig, monkeypatch, runner)
    assert turns(rig) == [ALERTS]


@MODES
def test_alerts_home_that_is_not_listed_is_woken_once(rig, monkeypatch, mode):
    """A live #alerts session from before the conversation store: no wake can be recorded for it."""
    from tests.gateway.test_kanban_notify_alerts_home_wake import ALERTS, HUMAN

    entry = rig.store.get_or_create_session(SessionSource(Platform.DISCORD, ALERTS, chat_type="group", user_id=HUMAN))
    block(rig)
    rig.sql(f"UPDATE tasks SET session_id='{entry.session_key}', home_conversation_id=NULL")
    rec.switch(rig.home, owed_wakes=mode)
    runner = gateway(rig)
    runner.adapters[Platform.DISCORD] = rig.adapter
    for _ in range(2):
        tick(rig, monkeypatch, runner)
    assert turns(rig) == [ALERTS]
    assert not rig.sql("SELECT 1 FROM owed_wakes WHERE state NOT IN ('delivered', 'handled')")


def test_away_owner_waits_until_the_switch_is_known(rig, monkeypatch):
    """A home whose scan does not say its switch, before the notifier has heard from it."""
    block(rig)
    away = switched(monkeypatch, "on", "off")
    answer = away.at_home
    monkeypatch.setattr(away.co, "at_home", lambda reader, pointer, **kw: {
        k: v for k, v in answer(reader, pointer, **kw).items() if k != "owed_wakes"})
    runner = gateway(rig)
    assert asyncio.run(owner.tick(runner, use_default_pr_health=False)) == 0 and not turns(rig)
    home_link(runner).said_mode(away.pointer, "on")
    monkeypatch.setattr(away.co, "at_home", answer)
    assert asyncio.run(owner.tick(runner, use_default_pr_health=False)) == 1
    assert turns(rig) == ["chat-1"] and rig.states() == [("delivered",)]


# --- the claim on the board --------------------------------------------------


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_subscription_deleted_before_the_claim(rig, mode):
    rec.switch(rig.home, owed_wakes=mode)
    with kbc.connect_closing() as conn:
        sub, = kbn.list_notify_subs(conn, rig.tid)
        plan = notifier._wake_plan(sub, mode, [])
        conn.execute("DELETE FROM kanban_notify_subs")
        assert kbn.claim_unseen_events_for_sub(conn, **notifier._sub_key(sub), wake=plan)[2] == []
    assert not rig.states()


@MODES
def test_board_that_will_not_open_costs_the_other_no_wake(rig, monkeypatch, mode):
    conversation_board.collect(rig)      # owed, and its gateway died
    rig.sql("UPDATE kanban_notify_subs SET last_event_id=0")
    rec.switch(rig.home, owed_wakes=mode)
    kb.create_board("sick")
    connect = kbc.connect

    def broken(*args, board=None, **kwargs):
        if board == "sick":
            raise OSError("will not open")
        return connect(*args, board=board, **kwargs)

    monkeypatch.setattr(kbc, "connect", broken)
    listed = json.loads(json.dumps(notifier.home_pending(["default"], True)))
    item, = listed["items"]
    assert list(listed["left_out"]) == ["sick"] and item["board"] == "default"
    ask = {**notifier._sub_key(item["sub"]), "how": {"stamp": notifier._stamp()},
           "wake": notifier._wake_plan(item["sub"], item["wake_mode"], item["candidates"])}
    got = json.loads(json.dumps(notifier.home_claim([{"board": "sick", **ask}, {"board": "default", **ask}])))
    row, = got["rows"]
    assert row["i"] == 1 and row["events"] and list(got["left_out"]) == ["sick"]
    if mode == "off":      # the answer of a home that knows no wakes
        assert (item["wake_mode"], item["candidates"]) == ("off", []) and "wake" not in row
        assert rig.states() == [("owed",)]
        return
    d = {"sub": item["sub"], "board": "default", "wake": row["wake"], "events": [kb.Event(**e) for e in row["events"]]}
    asyncio.run(notifier.take_wakes(d))
    assert len(d["held"]) == 1 and rig.states() == [("claimed",)]
    asyncio.run(notifier.finish_wakes(d, "delivered"))
    assert rig.states() == [("delivered",)]
