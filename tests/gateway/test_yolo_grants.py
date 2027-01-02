"""A stored /yolo ON counts only with a readable, agreeing record of the owner's own ON; anything else is OFF."""
import asyncio
import json
import logging
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import gateway.run as gateway_run
import gateway.session_persistence as session_persistence
import gateway.session_routing_state as routing_state
from agent.i18n import t
from approval import gate as approval_gate
from approval.gate import clear_session, is_session_yolo_enabled
from approval.yolo import clear_gateway_yolo, restore_gateway_yolo, switch_gateway_yolo
from gateway.platforms.event import MessageEvent
from gateway.session import SessionStore
from gateway.session_busy_controls import busy_config
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from tests.gateway import test_routing_single_store as routing
from tests.gateway.test_manual_reset_sticky_route import _runner_for_manual_reset
from tests.gateway.test_routing_single_store import _discord, _file, _refuse_saves, _routes, _row, _seed_rows, _source

open_store = routing.open_store  # the fixture
KEY = "agent:main:telegram:dm:1"


def _refuse(*_args, **_kwargs):
    raise OSError("no space left on device")


def _refuse_state_db(store, patch):
    _refuse_saves(store, patch)
    patch.setattr(store._routing_persistence.state_meta, "set", _refuse)


def _reopen(open_store, store, **config):
    store.close_all_db_handles()
    store = open_store(**config)
    _routes(store)
    return store


def _switched_on(open_store, **config):
    store = open_store(**config)
    store.get_or_create_session(_source("1"))
    assert store.set_session_yolo(KEY, True)
    return store


DAMAGE = {"empty": lambda raw: b"", "torn": lambda raw: raw[:len(raw) // 2], "a list": lambda raw: b"[]",
          "not text": lambda raw: b"\xff" * len(raw)}


@pytest.mark.parametrize("damage", [*DAMAGE, "deleted"])
def test_an_off_outlives_the_loss_of_the_only_file_that_had_it(open_store, monkeypatch, damage):
    store = _switched_on(open_store)
    with monkeypatch.context() as down:
        _refuse_state_db(store, down)
        store.set_session_yolo(KEY, False)
        store.close_all_db_handles()
    if damage == "deleted":
        _file(store).unlink()
    else:
        _file(store).write_bytes(DAMAGE[damage](_file(store).read_bytes()))
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is False


@pytest.mark.parametrize("outage", [False, True])
@pytest.mark.parametrize("damage", DAMAGE)
def test_every_stored_on_reads_as_off_beside_an_unreadable_file_and_the_next_save_replaces_it(
        open_store, monkeypatch, damage, outage):
    """An older release's off takes no record back, so it may be in that file alone. An ON said after that stays."""
    store = _switched_on(open_store)
    _file(store).write_bytes(DAMAGE[damage](json.dumps({KEY: "x"}).encode()))
    store.close_all_db_handles()
    store = open_store()
    if outage:
        with monkeypatch.context() as down:
            down.setattr(store._routing_persistence.routing, "load_routing_entries", _refuse)
            store.get_or_create_session(_source("2"))  # its save replaces the file, and says what was lost
        store = open_store()
    _routes(store)
    assert store._entries[KEY].yolo is False
    store.set_session_yolo(KEY, True)
    assert isinstance(json.loads(_file(store).read_text()), dict)
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is True


@pytest.mark.parametrize("newer, kept", [(True, False), (False, True)])
def test_an_older_releases_file_without_a_choice_beats_an_on_only_if_its_route_is_newer(open_store, newer, kept):
    """Newer than state.db's row: a /new in an outage. Else the file just was not written with the ON."""
    now = datetime.now() - timedelta(hours=1)
    store = open_store()
    for session in ("a", "b"):
        store.persistence.sessions.create(NewSession(session_id=session, source="telegram", session_key=KEY))
    _seed_rows(store, {KEY: _row(KEY, _source("1"), "b", now + timedelta(minutes=newer))},
               {KEY: _row(KEY, _source("1"), "a", now, yolo=True)})
    store = open_store()
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is kept


@pytest.mark.parametrize("on_is_newest", [False, True])
@pytest.mark.parametrize("other", [False, None])
def test_two_spellings_of_a_chat_that_disagree_read_as_off(open_store, other, on_is_newest):
    now, alias, key = datetime.now(), "agent:main:discord:channel:9", "agent:main:discord:group:9"
    store = open_store()
    for session, route in (("a", alias), ("b", key)):
        store.persistence.sessions.create(NewSession(session_id=session, source="discord", session_key=route))
    _seed_rows(store, {}, {
        alias: _row(alias, _discord("channel"), "a", now + timedelta(minutes=on_is_newest), yolo=True),
        key: _row(key, _discord("group"), "b", now, yolo=other)})
    store = open_store()
    assert list(_routes(store)) == [key]
    assert not store._entries[key].yolo


@pytest.mark.parametrize("act", ["off", "new"])
def test_an_off_that_neither_file_takes_holds_after_a_restart(open_store, monkeypatch, act):
    store = _switched_on(open_store)
    with monkeypatch.context() as full_disk:
        _refuse_state_db(store, full_disk)
        full_disk.setattr(session_persistence, "write_routing_file", _refuse)
        if act == "off":
            assert store.set_session_yolo(KEY, False)
        else:
            with pytest.raises(OSError):
                store.reset_session(KEY)
    assert not _reopen(open_store, store)._entries[KEY].yolo


def _older_ons(open_store, *chats):
    """What an older release left: each chat is ON in state.db, and no row names a record."""
    store = open_store()
    for chat in chats:
        store.persistence.sessions.create(NewSession(session_id=chat, source="telegram", session_key=f"{KEY[:-1]}{chat}"))
    _seed_rows(store, {}, {f"{KEY[:-1]}{chat}": _row(f"{KEY[:-1]}{chat}", _source(chat), chat, datetime.now(), yolo=True)
                           for chat in chats})
    return store


def _state_db_row(store, change=None):
    """state.db's row of the chat, after *change* of it."""
    routing_rows, scope = store._routing_persistence.routing, store._routing_scope()
    if change is not None:
        row = json.loads(routing_rows.load_routing_entries(routing_scope=scope)[KEY])
        change(row)
        routing_rows.upsert_routing_entry(KEY, json.dumps(row), routing_scope=scope)
    return json.loads(routing_rows.load_routing_entries(routing_scope=scope)[KEY])


def _unreadable(store, patch):
    _refuse_state_db(store, patch)
    patch.setattr(store._routing_persistence.routing, "load_routing_entries", _refuse)
    patch.setattr(SessionStore, "_promote_session_reset", lambda *_a, **_k: None)
    patch.setattr(SessionStore, "_create_session_row", lambda *_a, **_k: None)


def _off_or_new(store, act, key=KEY):
    return store.set_session_yolo(key, False) if act == "off" else store.reset_session(key)


def test_an_on_from_before_the_records_gets_one_at_the_first_start_only(open_store, caplog):
    store = _older_ons(open_store, "1", "2")
    with caplog.at_level(logging.INFO, "gateway.session"):
        store = _reopen(open_store, store)
    assert "2 /yolo ON from an older release got a record: telegram 1, telegram 2" in caplog.text
    store = _reopen(open_store, store)
    assert [entry.yolo for entry in store._entries.values()] == [True, True]
    store.set_session_yolo(KEY, False)

    def back_on(row):
        row.update(yolo=True, yolo_toggle=True)
        row.pop("yolo_grant", None)
    _state_db_row(store, back_on)
    assert _reopen(open_store, store)._entries[KEY].yolo is False


def test_an_on_whose_name_an_older_release_dropped_keeps_its_record(open_store, monkeypatch):
    store = _switched_on(open_store)
    _state_db_row(store, lambda row: row.pop("yolo_grant"))
    store = _reopen(open_store, store)
    assert store._entries[KEY].yolo is True
    with monkeypatch.context() as full_disk:
        _refuse_state_db(store, full_disk)
        full_disk.setattr(session_persistence, "write_routing_file", _refuse)
        assert store.set_session_yolo(KEY, False)
    assert _reopen(open_store, store)._entries[KEY].yolo is False


@pytest.mark.parametrize("act", ["off", "new"])
def test_an_off_before_the_first_start_that_reads_state_db_holds(open_store, monkeypatch, act):
    store = _older_ons(open_store, "1", "2")
    store = open_store()
    with monkeypatch.context() as down:
        _unreadable(store, down)
        store.get_or_create_session(_source("1"))
        _off_or_new(store, act)
        store.close_all_db_handles()
    _file(store).unlink()
    for _ in range(2):
        store = _reopen(open_store, store)
        assert not store._entries[KEY].yolo and store._entries[f"{KEY[:-1]}2"].yolo is True


@pytest.mark.parametrize("act", ["off", "new"])
def test_a_resume_in_an_outage_start_keeps_the_name_of_the_record(open_store, monkeypatch, act):
    store = _switched_on(open_store, write_sessions_json=True)
    store.persistence.sessions.create(NewSession(session_id="other", source="telegram", session_key=KEY))
    store.flush()
    store.close_all_db_handles()
    store = open_store(write_sessions_json=True)
    with monkeypatch.context() as down:
        _unreadable(store, down)
        assert store.switch_session(KEY, "other").session_id == "other"
    _routes(store)
    assert store._entries[KEY].yolo is True and store._yolo_grants.holds(_state_db_row(store)["yolo_grant"])
    with monkeypatch.context() as down:
        _refuse_state_db(store, down)
        _off_or_new(store, act)
    _file(store).unlink()
    assert not _reopen(open_store, store)._entries[KEY].yolo


@pytest.mark.parametrize("name", routing.MOVES)
@pytest.mark.parametrize("act", ["off", "new"])
def test_an_off_in_an_outage_start_finds_the_record_of_a_chat_that_moved(open_store, monkeypatch, name, act):
    """state.db cannot be read and sessions.json is deleted later: the OFF is in the record alone."""
    key, origin, move, new_key = routing.MOVES[name]
    store = open_store()
    store.persistence.sessions.create(NewSession(session_id="s", source=origin.platform.value, session_key=key))
    _seed_rows(store, {}, {key: _row(key, origin, "s", datetime.now() - timedelta(hours=1))})
    store = _reopen(open_store, store)
    store.set_session_yolo(new_key if name == "alias at load" else key, True)
    move(store)
    store.flush()
    assert store._entries[new_key].yolo is True
    store = _reopen(open_store, store)
    assert store._entries[new_key].yolo is True
    store.close_all_db_handles()
    store = open_store(multiplex_profiles=name == "profile rename")  # the message is to the renamed profile's chat
    with monkeypatch.context() as down:
        _unreadable(store, down)
        now = routing._slack("T1") if name == "slack workspace" else store._entries[new_key].origin if (
            new_key in _routes(store)) else replace(origin, profile="new") if name == "profile rename" else origin
        assert store.get_or_create_session(now).session_key == new_key
        _off_or_new(store, act, new_key)
        store.close_all_db_handles()
    _file(store).unlink(missing_ok=True)
    store = _reopen(open_store, store)
    assert not any(entry.yolo for entry in store._entries.values())


def test_an_automatic_reset_in_an_outage_start_takes_the_record_back(open_store, monkeypatch):
    store = _switched_on(open_store)
    store.close_all_db_handles()
    store = open_store()
    with monkeypatch.context() as down:
        _unreadable(store, down)
        store.get_or_create_session(_source("1")).suspended = True
        assert not store.get_or_create_session(_source("1")).yolo
        store.close_all_db_handles()
    _file(store).unlink()
    assert not _reopen(open_store, store)._entries[KEY].yolo


def test_a_record_name_from_a_row_deletes_nothing_else(open_store, tmp_path):
    store, other = _switched_on(open_store), tmp_path / "other"
    other.touch()
    store._yolo_grants.revoke(KEY, str(other), "../../other")
    assert other.exists()


def test_an_on_beside_an_unreadable_file_that_could_not_be_replaced_says_so(open_store, monkeypatch):
    store = _switched_on(open_store)
    _file(store).write_bytes(b"torn")
    store.close_all_db_handles()
    store = open_store()
    with monkeypatch.context() as full_disk:
        full_disk.setattr(session_persistence, "write_routing_file", _refuse)
        _routes(store)
        store.set_session_yolo(KEY, True)
        assert not store.yolo_on_is_stored()
    store.set_session_yolo(KEY, True)
    assert store.yolo_on_is_stored()
    assert _reopen(open_store, store)._entries[KEY].yolo is True


@pytest.fixture
def chat(open_store, monkeypatch):
    """The gateway over one store: ``(runner, event, route key)``, no /yolo live as after a start."""
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config, runner.session_store = None, open_store()
    event = MessageEvent(text="/yolo", source=_source("1"))
    runner.session_store.get_or_create_session(event.source)
    clear_session(KEY)
    yield runner, event
    clear_session(KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault, on, off", [
    (None, "enabled", "disabled"), ("state.db", "enabled_unsaved", "disabled"), ("no record", "enable_refused", None),
    ("disk", "enable_refused", "disabled"), ("disk, old ON", None, "disabled"),
    ("disk, no note, old ON", None, "disabled_unsaved")])
async def test_the_reply_says_what_was_stored(chat, monkeypatch, fault, on, off):
    runner, event = chat
    store = runner.session_store

    def break_it():
        if fault:
            _refuse_state_db(store, monkeypatch)
        if fault and fault.startswith("disk"):
            monkeypatch.setattr(session_persistence, "write_routing_file", _refuse)
        if fault == "no record":
            monkeypatch.setattr(store._yolo_grants, "give", _refuse)
        if fault and "no note" in fault:
            monkeypatch.setattr(store._yolo_grants, "_touch", _refuse)

    if on is not None:
        if fault != "disk":
            break_it()
        else:
            with monkeypatch.context() as full_disk:
                _refuse_state_db(store, full_disk)
                full_disk.setattr(session_persistence, "write_routing_file", _refuse)
                assert await runner._handle_yolo_command(event) == t("gateway.yolo.enable_refused")
                assert is_session_yolo_enabled(KEY) is False
            on = "enabled"
        assert await runner._handle_yolo_command(event) == t(f"gateway.yolo.{on}")
        assert is_session_yolo_enabled(KEY) is (on != "enable_refused")
    if off is None:
        return
    if on is None:  # an ON from before the records
        _state_db_row(store, lambda row: row.update(yolo=True, yolo_toggle=True))
        store._entries[KEY].yolo = True
    break_it()
    assert await runner._handle_yolo_command(event) == t(f"gateway.yolo.{off}")
    assert is_session_yolo_enabled(KEY) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("was_on", [False, True])
@pytest.mark.parametrize("words, reply, on", [
    ("on", "enabled", True), ("OFF", "disabled", False), ("status", None, None), ("of", "usage", None),
    ("on please", "usage", None)])
async def test_only_a_bare_yolo_toggles(chat, words, reply, on, was_on):
    runner, event = chat
    if was_on:
        await runner._handle_yolo_command(event)
    event.text = f"/yolo {words}"
    expected = reply or ("status_on" if was_on else "status_off")
    assert await runner._handle_yolo_command(event) == t(f"gateway.yolo.{expected}")
    on = was_on if on is None else on
    assert is_session_yolo_enabled(KEY) is on and (runner.session_store._entries[KEY].yolo is True) is on


@pytest.mark.asyncio
async def test_an_off_is_done_also_when_no_save_of_the_chat_works(chat, monkeypatch):
    runner, event = chat
    await runner._handle_yolo_command(event)
    monkeypatch.setattr(runner.session_store, "get_or_create_session", _refuse)
    _refuse_state_db(runner.session_store, monkeypatch)
    monkeypatch.setattr(session_persistence, "write_routing_file", _refuse)
    assert await runner._handle_yolo_command(event) == t("gateway.yolo.disabled")
    assert is_session_yolo_enabled(KEY) is False


def _client(runner, event):
    """A terminal or desktop client of the chat: ``(connection, ref, params)``."""
    authority = SimpleNamespace(authorize=lambda *_a: None, profile_id="p", runner=runner,
                                sessions={"sid": SimpleNamespace(route=KEY, source=event.source)})
    return (SimpleNamespace(actor="a", authority=authority), SimpleNamespace(session_id="sid"),
            {"session_id": "sid", "key": "yolo"})


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["1", None])
async def test_a_client_is_refused_an_on_that_was_not_stored(chat, monkeypatch, value):
    """The terminal and desktop clients show only on or off."""
    runner, event = chat
    _refuse_state_db(runner.session_store, monkeypatch)
    armed = []
    monkeypatch.setattr(approval_gate, "enable_session_yolo", armed.append)
    connection, ref, params = _client(runner, event)
    params.update({"value": value} if value else {})
    with pytest.raises(AuthorityRefusal, match="storage_unavailable"):
        await busy_config(connection, ref, params, write=True)
    assert is_session_yolo_enabled(KEY) is False and runner.session_store._entries[KEY].yolo is False
    assert not armed, "not even for a moment"


def _stored_on(open_store, key, source, **config):
    """A chat that is ON, and no gateway runs. Its route is *key*'s."""
    store = open_store(**config)
    assert store.get_or_create_session(source).session_key == key
    assert store.set_session_yolo(key, True)
    store.flush()
    store.close_all_db_handles()
    return store


@pytest.mark.parametrize("words", [["off"], ["new"], ["on", "off"], ["off", "on"]])
@pytest.mark.parametrize("recovers", ["in the same process", "after a restart"])
def test_an_off_before_state_db_is_read_reaches_an_on_whose_record_has_another_chats_name(
        open_store, monkeypatch, words, recovers):
    """A profile renamed while the gateway was stopped. An ON said there lasts until the restart, as the reply says."""
    source, new = replace(_source("1"), profile="old"), "agent:new:telegram:dm:1"
    store = _stored_on(open_store, "agent:old:telegram:dm:1", source, multiplex_profiles=True)
    store._routing_persistence.profile_identity.rekey_profile("old", "new")
    store = open_store(multiplex_profiles=True)
    with monkeypatch.context() as down:
        _unreadable(store, down)
        store._ensure_loaded()
        for word in words:
            stored = store.set_session_yolo(new, {"on": True, "off": False, "new": None}[word])
            assert stored is (word != "on")  # no route yet, so nothing takes an ON
    if recovers == "in the same process":
        store._state.routing_db_retry_at = 0.0
        assert not _routes(store) == {} and not store._entries[new].yolo
    for _ in range(2):
        store = _reopen(open_store, store, multiplex_profiles=True)
        assert not store._entries[new].yolo
    store.set_session_yolo(new, True)  # and the note does not outlive a later ON
    for _ in range(2):
        store = _reopen(open_store, store, multiplex_profiles=True)
        assert store._entries[new].yolo is True


@pytest.mark.asyncio
async def test_the_reply_to_an_off_that_nothing_took_says_so(chat, monkeypatch):
    runner, event = chat
    event.text = "/yolo off"
    store = runner.session_store
    monkeypatch.setattr(store._yolo_grants, "_touch", _refuse)
    with store._lock:
        del store._entries[KEY]
    assert await runner._handle_yolo_command(event) == t("gateway.yolo.disabled")  # no ON anywhere: nothing to store
    store.get_or_create_session(_source("2"))
    store._entries[KEY[:-1] + "2"].yolo = True
    assert await runner._handle_yolo_command(event) == t("gateway.yolo.disabled_unsaved")


def test_an_off_before_a_workspaces_first_message_holds_when_its_old_route_is_claimed(open_store):
    """State.db is readable, but the chat has no route under its own key yet."""
    key, origin, _move, new_key = routing.MOVES["slack workspace"]
    store = open_store()
    store.persistence.sessions.create(NewSession(session_id="s", source="slack", session_key=key))
    _seed_rows(store, {}, {key: _row(key, origin, "s", datetime.now() - timedelta(hours=1))})
    store = _reopen(open_store, store)
    store.set_session_yolo(key, True)
    assert store.set_session_yolo(new_key, False)
    entry = store.get_or_create_session(routing._slack("T1"))
    assert (entry.session_key, entry.session_id, entry.yolo) == (new_key, "s", False)
    assert _reopen(open_store, store)._entries[new_key].yolo is False


def _said_to_the_other_gateway(row):
    """What an older release saves of an OFF: it does not know of records, and its /yolo does not touch the route."""
    row.update(yolo=False, yolo_toggle=False)
    row.pop("yolo_grant", None)


@pytest.mark.parametrize("save", ["a message", "another chat", "flush", "none"])
@pytest.mark.parametrize("choice", [False, None])
def test_an_off_said_to_another_gateway_on_the_store_wins_over_a_later_save(open_store, save, choice):
    store = _switched_on(open_store)
    approval_gate.enable_session_yolo(KEY)
    _state_db_row(store, lambda row: (_said_to_the_other_gateway(row), row.update(yolo_toggle=choice)))
    if save == "a message":
        assert store.get_or_create_session(_source("1")).yolo is False
    elif save == "another chat":
        store.get_or_create_session(_source("2"))
    if save == "flush":
        store._save_index()
    if save != "none":
        assert store._entries[KEY].yolo is False and is_session_yolo_enabled(KEY) is False
    clear_session(KEY)
    for _ in range(2):
        store = _reopen(open_store, store)
        assert not store._entries[KEY].yolo
    _state_db_row(store, lambda row: row.update(yolo=True, yolo_toggle=True))  # the other one's older copy of the route
    assert not _reopen(open_store, store)._entries[KEY].yolo


@pytest.mark.parametrize("write", ["replace_routing_entries", "upsert_routing_entry"])
def test_an_off_another_gateway_saves_between_the_look_and_the_write_wins(open_store, monkeypatch, write):
    store = _switched_on(open_store)
    rows, real = store._routing_persistence.routing, getattr(store._routing_persistence.routing, write)
    with monkeypatch.context() as raced:
        def race(*args, **kwargs):
            raced.undo()
            _state_db_row(store, _said_to_the_other_gateway)
            return real(*args, **kwargs)
        raced.setattr(rows, write, race)
        store._save_index() if write == "replace_routing_entries" else store._save_entry(KEY)
    assert _state_db_row(store)["yolo_toggle"] is False and store._entries[KEY].yolo is False


@pytest.mark.parametrize("newer", [False, True])
def test_an_on_in_an_outage_gives_way_only_to_an_off_said_after_it(open_store, monkeypatch, newer):
    store = open_store()
    store.get_or_create_session(_source("1"))
    store.set_session_yolo(KEY, False)
    with monkeypatch.context() as down:
        _refuse_state_db(store, down)
        assert store.set_session_yolo(KEY, True)
    if newer:
        _state_db_row(store, lambda row: row.update(updated_at=(datetime.now() + timedelta(seconds=1)).isoformat()))
    store._save_index()
    assert store._entries[KEY].yolo is not newer
    assert _reopen(open_store, store)._entries[KEY].yolo is not newer


def test_the_rename_of_a_stopped_profile_takes_the_records_along(open_store):
    store = _stored_on(open_store, "agent:old:telegram:dm:1", replace(_source("1"), profile="old"), multiplex_profiles=True)
    grants, new = store._yolo_grants, "agent:new:telegram:dm:1"
    grants.profile_renamed([new, KEY], "agent:old:", "agent:new:")
    assert grants.revoke(new) is False and not any(grants.folder.iterdir())


def test_notes_go_once_no_on_is_left_that_one_could_be_for(open_store, monkeypatch):
    store = _switched_on(open_store)
    store.close_all_db_handles()
    store = open_store()
    with monkeypatch.context() as down:
        _unreadable(store, down)
        assert store.set_session_yolo(KEY, False)
    assert [path.name.partition("-")[2] for path in store._yolo_grants.folder.iterdir()] == ["off"]
    left = []
    for _ in range(2):  # the first start still finds the ON in state.db, and its save may yet fail
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is False
        store._ensure_loaded()  # the next look-up saves what the load owes
        left.append(len([*store._yolo_grants.folder.iterdir(), *store.sessions_dir.glob(".yolo-*")]))
    assert left == [2, 0]


def _unlistable(store, patch):
    listdir = os.listdir

    def refuse(path="."):
        if Path(path) == store._yolo_grants.folder:
            raise OSError("too many open files")
        return listdir(path)
    patch.setattr(os, "listdir", refuse)


def _started_again(chat, open_store):
    """The owner said ON, and the gateway starts again: its index is not read yet."""
    runner, event = chat
    runner.session_store.set_session_yolo(KEY, True)
    runner.session_store.close_all_db_handles()
    runner.session_store = open_store()
    runner.__dict__.pop("_async_session_store", None)
    clear_session(KEY)
    return runner, event, runner.session_store


async def _say(runner, words):
    return await runner._handle_yolo_command(MessageEvent(text=f"/yolo {words}", source=_source("1")))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["state.db", "records"])
async def test_the_status_says_when_the_stored_choice_could_not_be_read(chat, open_store, monkeypatch, fault):
    runner, event, store = _started_again(chat, open_store)
    connection, ref, params = _client(runner, event)
    with monkeypatch.context() as down:
        _unreadable(store, down) if fault == "state.db" else _unlistable(store, down)
        assert await _say(runner, "status") == t("gateway.yolo.status_unread")
        answer = await busy_config(connection, ref, params)
        assert answer["value"] == "0" and answer["warning"] == t("gateway.yolo.status_unread").replace("**", "").replace("`", "")
        assert await _say(runner, "off") == t("gateway.yolo.disabled")
        assert await _say(runner, "status") == t("gateway.yolo.status_off")  # noted: it stays off
        assert "warning" not in await busy_config(connection, ref, params)
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is False


@pytest.mark.asyncio
async def test_the_status_after_an_off_that_was_not_stored_says_so(chat, monkeypatch):
    runner, _event = chat
    await _say(runner, "on")
    with monkeypatch.context() as full_disk:
        _refuse_state_db(runner.session_store, full_disk)
        full_disk.setattr(session_persistence, "write_routing_file", _refuse)
        full_disk.setattr(runner.session_store._yolo_grants, "_touch", _refuse)
        full_disk.setattr(runner.session_store._yolo_grants, "drop", lambda _name: False)
        assert await _say(runner, "off") == await _say(runner, "status") == t("gateway.yolo.disabled_unsaved")
    runner.session_store._save_index()
    assert await _say(runner, "status") == t("gateway.yolo.status_off")


@pytest.mark.asyncio
async def test_the_status_of_a_chat_that_is_just_off_is_plain(chat):
    runner, _event = chat
    runner.session_store.get_or_create_session(_source("2"))
    runner.session_store.set_session_yolo(KEY[:-1] + "2", True)
    assert await _say(runner, "status") == t("gateway.yolo.status_off")
    with runner.session_store._lock:
        del runner.session_store._entries[KEY]  # no route yet, while another chat is ON
    assert await _say(runner, "status") == t("gateway.yolo.status_off")


def test_an_off_with_no_record_to_look_up_and_no_note_goes_into_the_route(open_store, monkeypatch):
    store = _switched_on(open_store)
    store.close_all_db_handles()
    store = open_store()
    with monkeypatch.context() as down:
        _unlistable(store, down)
        down.setattr(store._yolo_grants, "_touch", _refuse)
        _routes(store)
        assert store.set_session_yolo(KEY, False)
    assert _state_db_row(store)["yolo_toggle"] is False
    assert _reopen(open_store, store)._entries[KEY].yolo is False


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["off", "new"])
async def test_an_on_that_is_overtaken_by_what_came_after_it_does_nothing(chat, monkeypatch, later):
    """Messages of one chat are handled side by side: here the ON still waits for its route."""
    runner, event = chat
    store, waits, goes_on = runner.session_store, asyncio.Event(), asyncio.Event()
    found = store.get_or_create_session(event.source)

    async def slow(_source):
        waits.set()
        await goes_on.wait()
        return found
    monkeypatch.setattr(runner.async_session_store, "get_or_create_session", slow, raising=False)
    on = asyncio.create_task(_say(runner, "on"))
    await waits.wait()
    if later == "off":
        assert await _say(runner, "off") == t("gateway.yolo.disabled")
    else:
        runner._clear_session_boundary_security_state(KEY)
    goes_on.set()
    assert await on == t("gateway.yolo.status_off")
    assert not is_session_yolo_enabled(KEY) and not store._entries[KEY].yolo
    assert await _say(runner, "on") == t("gateway.yolo.enabled")  # one that comes later is done


@pytest.mark.asyncio
async def test_two_toggles_in_one_burst_end_where_they_began(chat):
    runner, _event = chat
    replies = await asyncio.gather(_say(runner, ""), _say(runner, ""))
    assert replies == [t("gateway.yolo.enabled"), t("gateway.yolo.disabled")]
    assert not is_session_yolo_enabled(KEY) and not runner.session_store._entries[KEY].yolo


@pytest.mark.parametrize("later", ["off", "new"])
def test_an_off_while_an_on_is_being_stored_waits_for_it(open_store, monkeypatch, later):
    """The store write and the live flip are two steps."""
    import threading
    store = open_store()
    store.get_or_create_session(_source("1"))
    stored, goes_on, real = threading.Event(), threading.Event(), store.yolo_on_is_stored

    def pause():
        stored.set()
        goes_on.wait(10)
        return real()
    monkeypatch.setattr(store, "yolo_on_is_stored", pause)
    on = threading.Thread(target=switch_gateway_yolo, args=(KEY, True, store))
    off = threading.Thread(target=switch_gateway_yolo, args=(KEY, False, store)) if later == "off" else threading.Thread(
        target=clear_gateway_yolo, args=(KEY, store, 1))
    on.start()
    stored.wait(10)
    off.start()
    off.join(0.2)
    monkeypatch.undo()
    goes_on.set()
    on.join(10)
    off.join(10)
    assert not is_session_yolo_enabled(KEY) and not store._entries[KEY].yolo


def test_a_turn_that_read_the_stored_on_before_the_off_does_not_arm_it(open_store):
    store = _switched_on(open_store)
    clear_session(KEY)
    read = store._entries[KEY].yolo
    switch_gateway_yolo(KEY, False, store)
    restore_gateway_yolo(KEY, read)
    assert is_session_yolo_enabled(KEY) is False
    clear_session(KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_new_tells_the_chat_when_its_clear_was_not_stored(chat, monkeypatch, fails, stored):
    runner, event = chat
    await _say(runner, "on")
    store = runner.session_store
    if not stored:
        _refuse_state_db(store, monkeypatch)
        monkeypatch.setattr(session_persistence, "write_routing_file", _refuse)
        monkeypatch.setattr(store._yolo_grants, "_touch", _refuse)
        monkeypatch.setattr(store._yolo_grants, "drop", lambda _name: False)

    async def body(_event):
        runner._clear_session_boundary_security_state(KEY)
        if fails:
            raise OSError("no space left on device")
        return "fresh"
    monkeypatch.setattr(runner, "_reset_session_command", body, raising=False)
    if fails and stored:
        with pytest.raises(OSError):
            await runner._handle_reset_command(event)
        return
    told = "" if stored else "\n\n" + t("gateway.yolo.disabled_unsaved")
    assert await runner._handle_reset_command(event) == (t("gateway.reset.failed") if fails else "fresh") + told


def test_every_load_names_the_chats_that_are_on(open_store, caplog):
    store = _switched_on(open_store)
    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.INFO, "gateway.session"):
            store = _reopen(open_store, store)
        assert caplog.text.count("1 chat(s) have /yolo ON as stored: telegram 1") == 1


def test_a_backup_leaves_the_records_out_so_a_restored_home_is_off(open_store, tmp_path):
    from hermes_cli.backup import _should_exclude
    assert _should_exclude(Path("sessions/.yolo/0123456789abcdef-0123456789abcdef"))
    assert not _should_exclude(Path("sessions/.yolo_settled"))
    store = _switched_on(open_store)
    store.close_all_db_handles()
    for record in store._yolo_grants.folder.iterdir():
        record.unlink()
    assert _reopen(open_store, store)._entries[KEY].yolo is False


def _without_search(folder, aside):
    folder.chmod(0o600)  # its names can be listed, but no file in it can be looked up
    yield
    folder.chmod(0o700)


def _away(folder, aside):
    folder.rename(aside)
    yield
    if folder.exists():
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()
    aside.rename(folder)


def _away_for_a_link(folder, aside):
    folder.rename(aside)
    folder.symlink_to(folder.parent / "nowhere")
    yield
    folder.unlink()
    aside.rename(folder)


_record_folder = contextmanager(lambda fault, store: fault(store._yolo_grants.folder, store.sessions_dir / "aside"))
LOST = pytest.mark.parametrize("fault", [_without_search, _away, _away_for_a_link])


@pytest.mark.asyncio
@LOST
async def test_an_off_while_the_records_cannot_be_looked_up_holds_when_they_are_back(chat, open_store, fault):
    """state.db is fine, and its row is still ON."""
    runner, _event, store = _started_again(chat, open_store)
    with _record_folder(fault, store):
        assert await _say(runner, "status") == t("gateway.yolo.status_unread")
        assert await _say(runner, "off") == t("gateway.yolo.disabled")
        assert await _say(runner, "status") == t("gateway.yolo.status_off")
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is False


@pytest.mark.asyncio
@pytest.mark.parametrize("beside", [True, False])
async def test_an_off_noted_only_in_a_folder_that_was_lost_is_not_called_saved(chat, open_store, monkeypatch, beside):
    """The folder that comes back in its place does not have the note; the one *beside* it stays."""
    runner, _event, store = _started_again(chat, open_store)
    with _record_folder(_away, store), monkeypatch.context() as down:
        _unreadable(store, down)
        if not beside:
            touch = Path.touch
            down.setattr(Path, "touch", lambda path, **kw: touch(path, **kw) if path.parent.name == ".yolo" else _refuse())
        said = t("gateway.yolo.disabled" if beside else "gateway.yolo.disabled_unsaved")
        assert await _say(runner, "off") == said
        assert await _say(runner, "status") == (t("gateway.yolo.status_off") if beside else said)
    if beside:
        assert _reopen(open_store, store)._entries[KEY].yolo is False


@pytest.mark.parametrize("off_at", [0, 1])
def test_an_off_holds_over_two_starts_without_the_record_folder(open_store, monkeypatch, off_at):
    """Both starts cannot read state.db; the second one finds a new folder. Then the old one is put back."""
    store = _switched_on(open_store)
    store.close_all_db_handles()
    with _record_folder(_away, store):
        for start in range(2):
            store = open_store()
            with monkeypatch.context() as down:
                _unreadable(store, down)
                _routes(store)
                if start == off_at:
                    assert switch_gateway_yolo(KEY, False, store) == "disabled"
                assert store.yolo_off_doubt(KEY) == ("" if start >= off_at else "unread")
            store._yolo_grants.folder.mkdir(exist_ok=True)  # as the ON of another chat does
            store.close_all_db_handles()
        _file(store).unlink(missing_ok=True)
    for _ in range(3):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is False


def test_an_on_switched_off_for_want_of_its_record_is_not_called_off_before_that_is_saved(open_store, monkeypatch):
    store = _switched_on(open_store)
    store.close_all_db_handles()
    with _record_folder(_away, store):
        store._yolo_grants.folder.mkdir()
        store = open_store()
        with monkeypatch.context() as down:
            _refuse_state_db(store, down)
            _routes(store)
            assert store.yolo_off_doubt(KEY) == "unread"
        store._state.routing_db_retry_at = 0.0
        store._ensure_loaded()
        assert store.yolo_off_doubt(KEY) == "" and _state_db_row(store)["yolo_toggle"] is False


@pytest.mark.parametrize("act", ["off", "new"])
def test_a_gateway_killed_before_state_db_has_the_off_starts_with_it(open_store, monkeypatch, act):
    """The record cannot be deleted, and the folder takes no note."""
    store = _switched_on(open_store)
    folder = store._yolo_grants.folder

    class Killed(BaseException):
        pass

    def kill(*_args, **_kwargs):
        raise Killed
    folder.chmod(0o500)
    with monkeypatch.context() as patch:
        for name in ("replace_routing_entries", "upsert_routing_entry"):
            patch.setattr(store._routing_persistence.routing, name, kill)
        with pytest.raises(Killed):
            _off_or_new(store, act)
    folder.chmod(0o700)
    for _ in range(3):
        store = _reopen(open_store, store)
        assert not store._entries[KEY].yolo


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [False, True])
async def test_an_off_is_done_although_the_start_cannot_save_its_own_repair(chat, open_store, monkeypatch, client):
    """A full disk; the first look-up loads the index and prunes the route of an old session that never ran."""
    runner, event = chat
    store, old, ghost = runner.session_store, datetime.now() - timedelta(days=3), KEY[:-1] + "99"
    store.set_session_yolo(KEY, True)
    with store._lock:
        store._entries[ghost] = replace(store._entries[KEY], session_key=ghost, session_id="ghost", yolo=None,
                                        yolo_grant=None, created_at=old, updated_at=old)
    store._save_index()
    store.close_all_db_handles()
    store = runner.session_store = open_store()
    runner.__dict__.pop("_async_session_store", None)
    clear_session(KEY)
    with monkeypatch.context() as full_disk:
        _refuse_state_db(store, full_disk)
        full_disk.setattr(session_persistence, "write_routing_file", _refuse)
        if client:
            connection, ref, params = _client(runner, event)
            assert (await busy_config(connection, ref, {**params, "value": "0"}, write=True))["value"] == "0"
        else:
            assert await _say(runner, "off") == t("gateway.yolo.disabled")
    for _ in range(2):
        store = _reopen(open_store, store)
        assert not store._entries[KEY].yolo


def test_a_turn_that_restores_while_the_off_lets_go_of_its_tools_does_not_arm_it(open_store, monkeypatch):
    store = _switched_on(open_store)
    clear_session(KEY)
    read = store._entries[KEY].yolo
    monkeypatch.setattr(approval_gate, "_release_permission_mode_dependents", lambda key: restore_gateway_yolo(key, read))
    switch_gateway_yolo(KEY, False, store)
    assert is_session_yolo_enabled(KEY) is False


def test_an_on_found_without_its_record_stays_off_when_the_record_is_put_back(open_store):
    store = _switched_on(open_store)
    store.close_all_db_handles()
    with _record_folder(_away, store):
        store = _reopen(open_store, store)
        store._yolo_grants.folder.mkdir()  # as the ON of another chat does
        store = _reopen(open_store, store)
        assert store.yolo_off_doubt(KEY) == ""
        _routes(store)
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is False


def test_a_lost_folder_with_no_on_to_bring_back_is_made_anew(open_store):
    store = open_store()
    store.get_or_create_session(_source("1"))
    store.close_all_db_handles()
    store._yolo_grants.folder.rmdir()
    store = _reopen(open_store, store)
    assert store._yolo_grants.folder.is_dir() and not store._yolo_grants.doubted()


def test_every_spelling_of_a_stored_on_reads_as_off_beside_an_unreadable_file():
    state = routing_state.RoutingIndexState(file_unread=True)
    row = json.dumps({"yolo_toggle": True, "yolo_grant": "0123456789abcdef-0123456789abcdef"})
    [(_key, _entry, raw)] = state.file_offs_over_rows([(KEY, None, row)])
    assert json.loads(raw)["yolo_toggle"] is False


@pytest.mark.parametrize("recovers", ["after a restart", "in the same process"])
def test_a_move_state_db_has_taken_is_not_made_again_by_a_later_outages_file(open_store, monkeypatch, recovers):
    """A profile rename in an outage; its file, then finished, stays. The route goes, and a new chat has the old name."""
    old, new = "agent:old:telegram:dm:1", "agent:new:telegram:dm:1"

    def full_outage(store, patch):
        _unreadable(store, patch)
        patch.setattr(store._routing_persistence.state_meta, "get", _refuse)
    store = open_store(multiplex_profiles=True)
    store.get_or_create_session(replace(_source("1"), profile="old"))
    with monkeypatch.context() as down:
        _refuse_state_db(store, down)
        assert store.rekey_profile_routing("old", "new") == 1
    store._save_index()
    with store._lock:
        store._state.drop_routes_locked([new])
    store._save_index()
    other = store.get_or_create_session(replace(_source("1"), profile="old"))
    assert store.set_session_yolo(old, True)
    store.close_all_db_handles()
    store = open_store(multiplex_profiles=True)
    with monkeypatch.context() as down:
        full_outage(store, down)
        store._ensure_loaded()
        store._save_index()
        if recovers == "after a restart":  # which writes the file once more
            store.close_all_db_handles()
            store = open_store(multiplex_profiles=True)
            full_outage(store, down)
            store._ensure_loaded()
            store._save_index()
    if recovers == "after a restart":
        store = _reopen(open_store, store, multiplex_profiles=True)
    store._state.routing_db_retry_at = 0.0
    _routes(store)
    assert store._entries[old].session_id == other.session_id
    assert new not in store._entries or not store._entries[new].yolo


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_the_whole_of_new_tells_the_chat_when_its_clear_was_not_stored(open_store, monkeypatch, stored):
    store = _switched_on(open_store)
    runner = _runner_for_manual_reset(store)
    del runner._clear_session_boundary_security_state
    with monkeypatch.context() as full_disk:
        if not stored:
            _refuse_state_db(store, full_disk)
            full_disk.setattr(store._yolo_grants, "_touch", _refuse)
            full_disk.setattr(store._yolo_grants, "drop", lambda _name: False)
        reply = str(await runner._handle_reset_command(MessageEvent(text="/new", source=_source("1"))))
    assert (t("gateway.yolo.disabled_unsaved") in reply) is not stored
    if stored:
        assert not _reopen(open_store, store)._entries[KEY].yolo
