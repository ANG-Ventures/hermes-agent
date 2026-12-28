"""The routing index has one store, state.db: sessions.json is written only when state.db refused a save (and once
to retire old aliases), and a file nobody rewrites any more never brings a route back."""

import asyncio
import json
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.mirror import _find_session_id
from gateway.session import SessionEntry, SessionSource, SessionStore
from hermes_cli.config_defaults import DEFAULT_CONFIG


@pytest.fixture
def open_store(tmp_path):
    """Open the gateway's store over one sessions folder, as each start does."""
    stores = []

    def _open(**config) -> SessionStore:
        store = SessionStore(tmp_path / "sessions", GatewayConfig(**config))
        stores.append(store)
        return store

    yield _open
    for store in stores:
        store.close_all_db_handles()


def _source(chat: str) -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, chat_id=chat, chat_type="dm", user_id=chat)


def _file(store: SessionStore) -> Path:
    return store.sessions_dir / "sessions.json"


def _routes(store: SessionStore) -> dict:
    store._ensure_loaded()
    return {key: entry.session_id for key, entry in store._entries.items()}


def _rows(store: SessionStore) -> dict:
    rows = store._routing_persistence.routing.load_routing_entries(routing_scope=store._routing_scope())
    return {key: json.loads(row)["session_id"] for key, row in rows.items()}


def _refuse_saves(store: SessionStore, monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise OSError("state.db refused the save")

    monkeypatch.setattr(store._routing_persistence.routing, "replace_routing_entries", refuse)


def _expire(store: SessionStore, key: str) -> None:
    """The hourly prune drops an idle route. Its session does not end, and nothing fences it."""
    store._entries[key].updated_at = datetime.now() - timedelta(days=400)
    assert store.prune_old_entries(90) == 1


def _mirrored_store(open_store, *chats: str) -> dict:
    """An install from before the change: state.db and sessions.json both hold *chats*. Returns their routes."""
    old = open_store(write_sessions_json=True)
    for chat in chats:
        old.get_or_create_session(_source(chat))
    old.close_all_db_handles()
    assert _file(old).exists()
    return _routes(old)


def test_with_no_setting_a_route_change_writes_no_file(open_store):
    assert DEFAULT_CONFIG["gateway"]["write_sessions_json"] is False
    assert GatewayConfig.from_dict({}).write_sessions_json is False
    store = open_store()
    entry = store.get_or_create_session(_source("1"))
    reset = store.reset_session(entry.session_key)
    store.flush()
    assert not _file(store).exists()
    assert _rows(store) == {entry.session_key: reset.session_id}
    assert _routes(open_store()) == {entry.session_key: reset.session_id}


def test_a_refused_state_db_save_still_writes_the_file(open_store, monkeypatch):
    """The file is then the only copy, on a loop thread too, and the next start routes by it."""
    store = open_store()
    kept = store.get_or_create_session(_source("1"))
    _refuse_saves(store, monkeypatch)

    async def on_the_loop():
        return store.get_or_create_session(_source("2"))

    entry = asyncio.run(on_the_loop())
    assert json.loads(_file(store).read_text())[entry.session_key]["session_id"] == entry.session_id
    assert entry.session_key not in _rows(store)
    assert _routes(open_store()) == {kept.session_key: kept.session_id, entry.session_key: entry.session_id}


def test_an_old_installs_file_is_imported_once(open_store, tmp_path):
    now = datetime.now()
    key = "agent:main:telegram:dm:7"
    entry = SessionEntry(session_key=key, session_id="old_7", created_at=now, updated_at=now, origin=_source("7"),
                         platform=Platform.TELEGRAM, chat_type="dm")
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "sessions.json").write_text(json.dumps({key: entry.to_dict()}))

    first = open_store()
    assert _routes(first) == {key: "old_7"}
    first.flush()
    assert _rows(first) == {key: "old_7"}
    before = _file(first).read_bytes()
    _expire(first, key)
    assert _routes(open_store()) == {}, "the file was imported a second time"
    assert _file(first).read_bytes() == before


def test_a_stale_file_adds_no_retired_route(open_store):
    routes = _mirrored_store(open_store, "1", "2")
    gone, kept = routes
    store = open_store()
    _routes(store)
    _expire(store, gone)
    moved = store.reset_session(kept)
    assert _routes(open_store()) == {kept: moved.session_id}


def test_a_stale_file_adds_no_retired_route_through_an_unreadable_state_db(open_store, monkeypatch):
    """A start that cannot read state.db routes by the file. Once state.db answers, a route only the stale file has
    goes, and one changed meanwhile stays."""
    routes = _mirrored_store(open_store, "1", "2", "3")
    gone, used, kept = routes
    store = open_store()
    _routes(store)
    _expire(store, gone)
    _expire(store, used)
    store.close_all_db_handles()

    broken = open_store()
    routing = broken._routing_persistence.routing
    real = routing.load_routing_entries

    def unreadable(**_kwargs):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as outage:
        outage.setattr(routing, "load_routing_entries", unreadable)
        assert _routes(broken) == routes
        broken._entries[used].updated_at = datetime.now() + timedelta(seconds=1)
    assert routing.load_routing_entries == real
    assert _routes(broken) == {used: routes[used], kept: routes[kept]}
    assert _rows(broken) == {used: routes[used], kept: routes[kept]}


def test_a_file_written_after_the_import_is_read_again(open_store, monkeypatch):
    """Only the version state.db has outlived is skipped: a later refused save's routes still come back."""
    _mirrored_store(open_store, "1")
    store = open_store()
    store.get_or_create_session(_source("2"))  # state.db takes this save: the old file is done with
    with monkeypatch.context() as outage:
        _refuse_saves(store, outage)
        late = store.get_or_create_session(_source("3"))
    assert _routes(open_store())[late.session_key] == late.session_id


def test_a_delete_keeps_a_finished_file_finished(open_store):
    """The delete rewrites the old file without its route. That is a new version of it, but not news."""
    routes = _mirrored_store(open_store, "1", "2", "3")
    expired, deleted, kept = routes
    store = open_store()
    _routes(store)
    _expire(store, expired)
    store.persistence.sessions.delete(routes[deleted], media_root=str(store.sessions_dir))
    store.retire_runtime_sessions([routes[deleted]])
    store.strip_retired_mirror_routes([routes[deleted]])
    assert deleted not in json.loads(_file(store).read_text())
    assert _routes(open_store()) == {kept: routes[kept]}


def test_old_aliases_leave_the_file_off_the_loop(open_store, monkeypatch):
    store = open_store()
    now = datetime.now()
    key = "agent:main:discord:channel:9"
    entry = SessionEntry(session_key=key, session_id="s9", created_at=now, updated_at=now)
    store.sessions_dir.mkdir(exist_ok=True)
    _file(store).write_text(json.dumps({key: entry.to_dict()}))
    threads = []
    real = store._save_sessions_json
    monkeypatch.setattr(store, "_save_sessions_json",
                        lambda *a, **k: (threads.append(threading.current_thread()), real(*a, **k)))

    async def load():
        store._ensure_loaded()

    asyncio.run(load())
    assert store.drain_sessions_json_writes()
    assert threads and threading.main_thread() not in threads
    assert [k for k in json.loads(_file(store).read_text()) if k[0] != "_"] == ["agent:main:discord:group:9"]


@pytest.fixture
def unread(monkeypatch):
    """Make a store's routing reads fail; the returned context ends the outage."""
    def _unread(store: SessionStore):
        def unreadable(**_kwargs):
            raise OSError("state.db cannot be read")

        outage = monkeypatch.context()
        outage.__enter__().setattr(store._routing_persistence.routing, "load_routing_entries", unreadable)
        return lambda: outage.__exit__(None, None, None)

    return _unread


def test_a_stale_file_rewritten_during_an_outage_stays_finished(open_store, unread):
    """The outage save makes a new version of the file, from routes state.db had already dropped."""
    (gone,) = _mirrored_store(open_store, "1")
    store = open_store()
    old = json.loads(_file(store).read_text())
    _file(store).write_text(json.dumps({**old, "_README": "an older release's text"}))
    _routes(store)
    _expire(store, gone)
    store.close_all_db_handles()

    broken = open_store()
    before = _file(broken).read_bytes()
    recover = unread(broken)
    assert gone in _routes(broken)
    broken.flush()
    assert _file(broken).read_bytes() != before
    recover()
    assert _routes(broken) == {}
    broken.close_all_db_handles()
    assert _routes(open_store()) == {}


def test_a_delivery_does_not_pick_a_participant_from_a_stale_file(open_store, tmp_path, monkeypatch):
    """Two people talk in one group, the file knows only the first: a send that names neither goes to neither."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def person(user):
        return SessionSource(platform=Platform.TELEGRAM, chat_id="-1001", chat_type="group", user_id=user)

    old = open_store(write_sessions_json=True)
    first = old.get_or_create_session(person("a"))
    old.close_all_db_handles()
    assert _find_session_id("telegram", "-1001") == first.session_id
    second = open_store().get_or_create_session(person("b"))
    assert _find_session_id("telegram", "-1001") is None
    assert _find_session_id("telegram", "-1001", user_id="b") == second.session_id


@pytest.mark.parametrize("durable", [False, True])
def test_an_outage_start_does_not_bring_back_a_revoked_yolo(open_store, unread, durable):
    """The file still says ON. It is not believed while state.db cannot be read, and state.db's value stands after."""
    old = open_store(write_sessions_json=True)
    key = old.get_or_create_session(_source("1")).session_key
    old.set_session_yolo(key, True)
    old.flush()
    old.close_all_db_handles()
    assert json.loads(_file(old).read_text())[key]["yolo_toggle"] is True
    store = open_store()
    store.set_session_yolo(key, durable)
    store.close_all_db_handles()

    broken = open_store()
    recover = unread(broken)
    _routes(broken)
    assert broken._entries[key].yolo is False
    broken._entries[key].display_name = "changed in the outage"
    recover()
    _routes(broken)
    assert (broken._entries[key].yolo, broken._entries[key].display_name) == (durable, "changed in the outage")
    broken.close_all_db_handles()
    again = open_store()
    _routes(again)
    assert again._entries[key].yolo is durable


def test_a_yolo_set_during_the_outage_stays(open_store, unread):
    (key,) = _mirrored_store(open_store, "1")
    broken = open_store()
    recover = unread(broken)
    _routes(broken)
    broken._entries[key].yolo = True
    recover()
    _routes(broken)
    assert broken._entries[key].yolo is True
