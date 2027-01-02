"""A stored /yolo ON counts only with a readable, agreeing record of the owner's own ON; anything else is OFF."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import gateway.run as gateway_run
import gateway.session_persistence as session_persistence
from agent.i18n import t
from approval.gate import clear_session, is_session_yolo_enabled
from gateway.platforms.event import MessageEvent
from gateway.session_busy_controls import busy_config
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from tests.gateway import test_routing_single_store as routing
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


def test_an_on_from_before_the_records_stands(open_store):
    store = open_store()
    store.persistence.sessions.create(NewSession(session_id="a", source="telegram", session_key=KEY))
    _seed_rows(store, {}, {KEY: _row(KEY, _source("1"), "a", datetime.now(), yolo=True)})
    for _ in range(2):
        store = _reopen(open_store, store)
        assert store._entries[KEY].yolo is True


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
    ("disk", "enable_refused", "disabled"), ("disk, old ON", None, "disabled_unsaved")])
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
        store._entries[KEY].yolo = True
        store.flush()
    break_it()
    assert await runner._handle_yolo_command(event) == t(f"gateway.yolo.{off}")
    assert is_session_yolo_enabled(KEY) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["1", None])
async def test_a_client_is_refused_an_on_that_was_not_stored(chat, monkeypatch, value):
    """The terminal and desktop clients show only on or off."""
    runner, event = chat
    _refuse_state_db(runner.session_store, monkeypatch)
    authority = SimpleNamespace(authorize=lambda *_a: None, profile_id="p", runner=runner,
                                sessions={"sid": SimpleNamespace(route=KEY, source=event.source)})
    connection, ref = SimpleNamespace(actor="a", authority=authority), SimpleNamespace(session_id="sid")
    params = {"session_id": "sid", "key": "yolo", **({"value": value} if value else {})}
    with pytest.raises(AuthorityRefusal, match="storage_unavailable"):
        await busy_config(connection, ref, params, write=True)
    assert is_session_yolo_enabled(KEY) is False and runner.session_store._entries[KEY].yolo is False
