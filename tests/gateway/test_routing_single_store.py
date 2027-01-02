"""The routing index has one store, state.db: sessions.json is written only when state.db refused a save (and once
to retire old aliases), and a file nobody rewrites any more never brings a route back."""

import asyncio
import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import utils.files
from approval.gate import clear_session, is_session_yolo_enabled
from approval.yolo import restore_gateway_yolo
from gateway.config import GatewayConfig, Platform
from gateway.mirror import _find_session_id
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.session_persistence import routing_file_finished, routing_file_key
from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_constants import get_hermes_home
from persistence.conversation.sessions import NewSession
from tests.fixtures.storage_holder import raw_holder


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
    broken.set_session_yolo(key, True)
    recover()
    _routes(broken)
    assert broken._entries[key].yolo is True


def _outage_store(open_store, unread, *, file=None, durable=None):
    """A start that cannot read state.db, on one chat. *file*: what sessions.json says of its route (None: no file);
    *durable*: what was saved since, in state.db only. Returns the store, the key, its session and the recovery."""
    old = open_store(write_sessions_json=file is not None)
    entry = old.get_or_create_session(_source("1"))
    for name, value in (file or {}).items():
        setattr(entry, name, value)
    if (file or {}).get("yolo"):  # one nobody said gives way to the row state.db has
        old.set_session_yolo(entry.session_key, True)
    old.flush()
    old.close_all_db_handles()
    assert _file(old).exists() is (file is not None)
    store = open_store()
    _routes(store)
    for name, value in (durable or {}).items():
        setattr(store._entries[entry.session_key], name, value)
    if (durable or {}).get("yolo"):  # an ON is the owner's only with its record
        store.set_session_yolo(entry.session_key, True)
    store.flush()
    store.close_all_db_handles()
    broken = open_store()
    recover = unread(broken)
    _routes(broken)
    return broken, entry.session_key, entry.session_id, recover


def _after(open_store, store: SessionStore, key: str, recover) -> SessionEntry:
    """The route once state.db answers; the next start must read the same one."""
    recover()
    _routes(store)
    entry = store._entries[key]
    store.close_all_db_handles()
    again = open_store()
    _routes(again)
    assert again._entries[key].to_dict() == entry.to_dict()
    return entry


@pytest.mark.parametrize("renamed", [False, True])
@pytest.mark.parametrize("durable", [None, False, True])
def test_a_resume_in_the_outage_does_not_record_an_off_nobody_sent(open_store, unread, durable, renamed):
    """/resume keeps the chat's /yolo. Until state.db answers that is only the OFF the import assumed."""
    profile = "old" if renamed else None
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm", user_id="1", profile=profile)
    old = open_store(write_sessions_json=True, multiplex_profiles=renamed)
    key = old.get_or_create_session(source).session_key
    old.close_all_db_handles()
    store = open_store(multiplex_profiles=renamed)
    _routes(store)
    store.set_session_yolo(key, durable)
    store.close_all_db_handles()

    broken = open_store(multiplex_profiles=renamed)
    recover = unread(broken)
    _routes(broken)
    assert broken.switch_session(key, "first").yolo is False
    assert broken.switch_session(key, "second").yolo is False
    if renamed:
        assert broken.rekey_profile_routing("old", "new") == 1
        key = key.replace("agent:old:", "agent:new:")
    entry = _after(open_store, broken, key, recover)
    assert (entry.session_id, entry.yolo) == ("second", durable)


@pytest.mark.parametrize("sent_first", [False, True])
@pytest.mark.parametrize("sent", [False, True])
def test_a_yolo_sent_around_a_resume_in_the_outage_stays(open_store, unread, sent, sent_first):
    """Also an OFF, which is what the import had assumed anyway."""
    store, key, _, recover = _outage_store(open_store, unread, file={}, durable={"yolo": not sent})
    if sent_first:
        store.set_session_yolo(key, sent)
    store.switch_session(key, "resumed")
    if not sent_first:
        store.set_session_yolo(key, sent)
    assert _after(open_store, store, key, recover).yolo is sent


@pytest.mark.parametrize("file", [None, {}, {"yolo": True}])
def test_a_new_session_of_the_outage_does_not_get_the_old_ones_yolo(open_store, unread, file):
    store, key, old, recover = _outage_store(open_store, unread, file=file, durable={"yolo": True})
    if file is None:  # the start knows no route: the /new finds one after the chat's next message
        store.get_or_create_session(_source("1"))
    new = store.reset_session(key)
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.yolo) == (new.session_id, None)
    assert entry.session_id != old


@pytest.mark.parametrize("sent", [[True, False], [False]])
def test_a_yolo_switched_off_in_the_outage_stays_off(open_store, unread, sent):
    """Also when that leaves the value the start had: the old file's ON already reads as OFF."""
    store, key, _, recover = _outage_store(open_store, unread, file={"yolo": True}, durable={"yolo": True})
    for enabled in sent:
        store.set_session_yolo(key, enabled)
    assert _after(open_store, store, key, recover).yolo is False


@pytest.mark.parametrize("file", [None, {"display_name": "low", "reasoning_override": {"effort": "low"}}])
def test_activity_in_the_outage_keeps_the_durable_settings(open_store, unread, file):
    """Messages, a token count and a metadata write: only those go over state.db's row."""
    high = {"display_name": "high", "reasoning_override": {"effort": "high"}, "yolo": True, "metadata": {"a": 1}}
    store, key, session, recover = _outage_store(open_store, unread, file=file, durable=high)
    held = store.get_or_create_session(_source("1"))
    store.update_session(key, last_prompt_tokens=7)
    store.set_session_metadata(key, "b", 2)
    entry = _after(open_store, store, key, recover)
    assert entry is held, "a running turn holds this entry"
    assert (entry.session_id, entry.display_name, entry.reasoning_override, entry.yolo) == (
        session, "high", {"effort": "high"}, True)
    assert (entry.last_prompt_tokens, entry.metadata) == (7, {"a": 1, "b": 2})


@pytest.mark.parametrize("off", [False, True])
def test_a_session_made_for_want_of_the_index_gives_way(open_store, unread, monkeypatch, off):
    """No file and no session row to find: the chat got a new session. Its /yolo off and /stop still hold."""
    store, key, session, recover = _outage_store(
        open_store, unread, durable={"display_name": "kept", "yolo": True, "resume_pending": True})
    monkeypatch.setattr(store, "_query_recoverable_session", lambda **_: None)
    assert store.get_or_create_session(_source("1")).session_id != session
    if off:
        store.set_session_yolo(key, False)
        store.mark_user_stopped(key)
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.display_name) == (session, "kept")
    assert (entry.yolo, entry.resume_pending, entry.user_stopped_at is None) == (not off, not off, not off)


def test_no_idle_prune_on_the_old_files_ages(open_store, unread):
    long_ago = datetime.now() - timedelta(days=120)
    store, key, session, recover = _outage_store(
        open_store, unread, file={"updated_at": long_ago}, durable={"updated_at": datetime.now()})
    assert store._entries[key].updated_at == long_ago
    assert store.prune_old_entries(90) == 0
    assert _after(open_store, store, key, recover).session_id == session


def test_the_switch_back_on_does_not_prove_the_old_file_current(open_store, unread):
    """/yolo is revoked with the file off; the file is switched on, and that start cannot read state.db."""
    old = open_store(write_sessions_json=True)
    key = old.get_or_create_session(_source("1")).session_key
    old.set_session_yolo(key, True)
    old.close_all_db_handles()
    store = open_store()
    store.set_session_yolo(key, False)
    store.close_all_db_handles()
    assert json.loads(_file(store).read_text())[key]["yolo_toggle"] is True

    broken = open_store(write_sessions_json=True)
    recover = unread(broken)
    _routes(broken)
    assert broken._entries[key].yolo is False
    assert _after(open_store, broken, key, recover).yolo is False


@pytest.mark.parametrize("write", ["save", "strip"])
def test_a_file_replaced_right_after_the_write_is_not_recorded_as_finished(open_store, monkeypatch, write):
    """Nothing here has seen the other process's version, so its routes are still news."""
    routes = _mirrored_store(open_store, "1", "2")
    store = open_store()
    _routes(store)
    store.flush()
    assert routing_file_finished(store._routing_persistence, _file(store))
    real = utils.files.atomic_replace

    def replaced_at_once(tmp_path, target):
        written = real(tmp_path, target)
        if Path(target) == _file(store):
            _file(store).write_text(json.dumps({"theirs": {"session_id": "s"}}))
        return written

    with monkeypatch.context() as race:
        race.setattr(utils.files, "atomic_replace", replaced_at_once)
        if write == "strip":
            gone = next(iter(routes.values()))
            store.persistence.sessions.delete(gone, media_root=str(store.sessions_dir))
            store.strip_retired_mirror_routes([gone])
        else:
            _refuse_saves(store, race)
            store.get_or_create_session(_source("3"))
    assert "theirs" in json.loads(_file(store).read_text())
    store.flush()
    assert not routing_file_finished(store._routing_persistence, _file(store))


def _rename(store):
    assert store.rekey_profile_routing("old", "new") == 1


def _settle_types(store):
    assert store.migrate_discord_session_keys({"9": "thread"}) == 1


def _slack(scope=None):
    return SessionSource(platform=Platform.SLACK, chat_id="D1", chat_type="dm", user_id="U1", scope_id=scope)


def _discord(kind):
    return SessionSource(platform=Platform.DISCORD, chat_id="9", chat_type=kind)


# The key the old file and state.db have, its origin, what moves the route in the outage, and the key it gets.
MOVES = {
    "profile rename": ("agent:old:telegram:dm:1", _source("1"), _rename, "agent:new:telegram:dm:1"),
    "alias at load": ("agent:main:discord:channel:9", _discord("channel"), _routes, "agent:main:discord:group:9"),
    "alias by adapter": ("agent:main:discord:group:9", _discord("group"), _settle_types,
                         "agent:main:discord:thread:9:9"),
    "slack workspace": ("agent:main:slack:dm:D1", _slack(), lambda store: store.get_or_create_session(_slack("T1")),
                        "agent:main:slack:dm:T1:D1"),
}


@pytest.fixture(params=MOVES)
def moved(request, open_store, unread):
    """A route that gets another key while state.db cannot be read: ``(store, new key, recovery)``."""
    def _moved(durable, *, finished=False, row_moved=False):
        key, origin, move, new_key = MOVES[request.param]
        now = datetime.now()

        def row(key=key, **settings):
            return json.dumps(SessionEntry(
                session_key=key, session_id="s", created_at=now, updated_at=now, origin=origin, platform=origin.platform,
                chat_type=origin.chat_type, **settings).to_dict())

        seed = open_store()
        seed.sessions_dir.mkdir(exist_ok=True)
        _file(seed).write_text(json.dumps({key: json.loads(row(reasoning_override={"effort": "low"}, metadata={"a": 0}))}))
        store = seed._routing_persistence
        if durable:
            stored = new_key if row_moved else key
            raw_holder(store)._execute_write(lambda conn: conn.execute(
                "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES (?, ?, ?, ?)",
                (seed._routing_scope(), stored, row(stored, **durable), now.timestamp())))
        if finished:
            store.state_meta.set(routing_file_key(seed.sessions_dir), hashlib.sha256(_file(seed).read_bytes()).hexdigest())
        seed.close_all_db_handles()
        broken = open_store()
        recover = unread(broken)
        _routes(broken)
        move(broken)
        assert _routes(broken) == {new_key: "s"}
        return broken, new_key, recover

    return _moved


@pytest.mark.parametrize("row_moved", [False, True])
def test_a_route_moved_in_the_outage_keeps_its_durable_settings(open_store, moved, row_moved):
    """state.db has the route under its old key, or already under the new one: its row wins but for what was set here."""
    high = {"reasoning_override": {"effort": "high"}, "yolo": True, "metadata": {"a": 1}}
    store, key, recover = moved(high, row_moved=row_moved)
    store.update_session(key, last_prompt_tokens=7)
    store.set_session_metadata(key, "b", 2)
    entry = _after(open_store, store, key, recover)
    assert (entry.session_key, entry.session_id, entry.last_prompt_tokens) == (key, "s", 7)
    assert (entry.reasoning_override, entry.yolo, entry.metadata) == ({"effort": "high"}, True, {"a": 1, "b": 2})
    assert _rows(open_store()) == {key: "s"}


def test_a_new_session_after_the_move_stays_whole(open_store, moved):
    store, key, recover = moved({"yolo": True, "metadata": {"a": 1}})
    new = store.reset_session(key)
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.yolo, entry.metadata) == (new.session_id, None, {})


def test_a_dropped_route_does_not_come_back_under_its_new_key(moved, request):
    """Only the finished file has it. A message in the outage keeps it (the Slack move is one)."""
    store, key, recover = moved(None, finished=True)
    recover()
    assert _routes(store) == ({key: "s"} if "slack" in request.node.name else {})


def test_a_session_found_under_its_old_slack_key_is_one_route(open_store, unread):
    """No file: the chat's next message finds its session by the old key, which is still the key of state.db's row."""
    old = open_store()
    entry = old.get_or_create_session(_slack())
    old.set_session_yolo(entry.session_key, True)
    old.close_all_db_handles()
    store = open_store()
    recover = unread(store)
    key = store.get_or_create_session(_slack("T1")).session_key
    assert key != entry.session_key
    assert _after(open_store, store, key, recover).yolo is True
    assert _rows(open_store()) == {key: entry.session_id}


@pytest.mark.parametrize("outage", [False, True])
def test_a_yolo_on_in_the_file_is_never_believed(open_store, unread, tmp_path, outage):
    """Not when state.db cannot be read, and not when it was deleted or moved: a new one has no row to say it was
    revoked. The decoder reads ``yolo_toggle`` before the older ``yolo``, so an ON there counts too."""
    old = open_store(write_sessions_json=True)
    key = old.get_or_create_session(_source("1")).session_key
    old.set_session_yolo(key, True)
    old.close_all_db_handles()
    data = json.loads(_file(old).read_text())
    data[key]["yolo"] = False
    _file(old).write_text(json.dumps(data))
    store = open_store()
    store.set_session_yolo(key, False)
    store.close_all_db_handles()
    if not outage:
        for part in get_hermes_home().glob("state.db*"):
            part.unlink()

    again = open_store(write_sessions_json=True)
    recover = unread(again) if outage else None
    assert _routes(again) == {key: data[key]["session_id"]}
    assert again._routing_db_loaded is (recover is None)
    assert again._entries[key].yolo is False


def _seed_rows(store, file: dict, rows: dict, *, finished=False) -> None:
    """*file* as sessions.json and *rows* in state.db, as an earlier run left them."""
    store.sessions_dir.mkdir(exist_ok=True)
    _file(store).write_text(json.dumps(file))
    for key, row in rows.items():  # raw: the write guard refuses two aliases of one chat, an older release did not
        raw_holder(store._routing_persistence)._execute_write(lambda conn, key=key, row=row: conn.execute(
            "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES (?, ?, ?, ?)",
            (store._routing_scope(), key, json.dumps(row), 0.0)))
    if finished:
        version = hashlib.sha256(_file(store).read_bytes()).hexdigest()
        store._routing_persistence.state_meta.set(routing_file_key(store.sessions_dir), version)
    store.close_all_db_handles()


def _row(key: str, source: SessionSource, sid: str, at: datetime, **settings) -> dict:
    return SessionEntry(session_key=key, session_id=sid, created_at=at, updated_at=at, origin=source,
                        platform=source.platform, chat_type=source.chat_type, **settings).to_dict()


def test_a_name_used_again_in_the_outage_keeps_each_routes_own_row(open_store, unread):
    """old -> new, other -> old, new -> final: the row under "old" is still the first profile's."""
    now, keys = datetime.now(), {name: f"agent:{name}:telegram:dm:1" for name in ("old", "other", "final")}
    file = {keys[name]: _row(keys[name], _source("1"), name, now) for name in ("old", "other")}
    rows = {keys[name]: _row(keys[name], _source("1"), name, now + timedelta(minutes=later),
                             reasoning_override={"effort": effort})
            for name, later, effort in (("old", 2, "high"), ("other", 1, "low"))}
    _seed_rows(open_store(), file, rows)
    store = open_store()
    recover = unread(store)
    for old, new in (("old", "new"), ("other", "old"), ("new", "final")):
        assert store.rekey_profile_routing(old, new) == 1
    recover()
    want = {keys["final"]: ("old", {"effort": "high"}), keys["old"]: ("other", {"effort": "low"})}
    assert _routes(store) == {key: sid for key, (sid, _) in want.items()}
    assert {key: entry.reasoning_override for key, entry in store._entries.items()} == {
        key: effort for key, (_, effort) in want.items()}
    assert _rows(store) == _routes(store)


@pytest.mark.parametrize("changed", [False, True])
def test_a_held_route_renamed_in_the_outage_does_not_come_back(open_store, unread, changed):
    """Its platform's plugin is not registered and state.db dropped it: only a verdict given here keeps it."""
    key, new_key = "agent:old:yuanbao:dm:U1", "agent:new:yuanbao:dm:U1"
    row = _row(key, _source("U1"), "held", datetime.now())
    row = {**row, "platform": "yuanbao", "origin": {**row["origin"], "platform": "yuanbao", "profile": "old"}}
    _seed_rows(open_store(), {key: row}, {}, finished=True)
    store = open_store()
    recover = unread(store)
    _routes(store)
    if changed:
        store._unparsed_routes[key] = {**store._unparsed_routes[key], "suspended": True}
    assert store.rekey_profile_routing("old", "new") == 1
    assert set(store._unparsed_routes) == {new_key}
    recover()
    _routes(store)
    store.flush()
    assert set(store._unparsed_routes) == set(_rows(store)) == ({new_key} if changed else set())


def test_a_held_route_renamed_in_the_outage_keeps_its_durable_settings(open_store, unread):
    key, new_key = "agent:old:yuanbao:dm:U1", "agent:new:yuanbao:dm:U1"
    row = _row(key, _source("U1"), "held", datetime.now())
    row = {**row, "platform": "yuanbao", "origin": {**row["origin"], "platform": "yuanbao", "profile": "old"}}
    durable = {**row, "reasoning_override": {"effort": "high"}, "origin": {**row["origin"], "chat_name": "newer"}}
    _seed_rows(open_store(), {key: row}, {key: durable})
    store = open_store()
    recover = unread(store)
    assert store.rekey_profile_routing("old", "new") == 1
    recover()
    _routes(store)
    assert set(store._unparsed_routes) == {new_key}
    held = store._unparsed_routes[new_key]
    assert (held["session_key"], held["reasoning_override"]) == (new_key, {"effort": "high"})
    assert (held["origin"]["profile"], held["origin"]["chat_name"]) == ("new", "newer")


def test_the_newest_of_two_folded_rows_is_picked_by_instant(open_store, unread):
    """10:00+02:00 is earlier than 09:30+00:00, though its text sorts later. Recent times: a start drops an old stub."""
    canonical, alias = "agent:main:discord:group:9", "agent:main:discord:channel:9"
    early = datetime.now(timezone(timedelta(hours=2))) - timedelta(hours=3)
    at = {alias: early, canonical: early.astimezone(timezone.utc) + timedelta(minutes=90)}
    kinds = {alias: "channel", canonical: "group"}
    rows = {key: _row(key, _discord(kinds[key]), "s", at[key],
                      reasoning_override={"effort": kinds[key]}) for key in at}
    _seed_rows(open_store(), {alias: _row(alias, _discord("channel"), "s", at[alias])}, rows)
    store = open_store()
    recover = unread(store)
    assert _routes(store) == {canonical: "s"}
    assert _after(open_store, store, canonical, recover).reasoning_override == {"effort": "group"}


def _outage(open_store, unread, file: dict, rows: dict):
    """A start that reads *file* and cannot read *rows*, each ``{key: (source, session, minute)}``."""
    day = datetime.now() - timedelta(hours=3)  # a start drops a stub older than 24 h
    _seed_rows(open_store(), *(
        {key: _row(key, source, sid, day + timedelta(minutes=minute)) for key, (source, sid, minute) in index.items()}
        for index in (file, rows)))
    store = open_store()
    return store, unread(store)


@pytest.mark.parametrize("kind, scope", [("dm", None), ("dm", "T1"), ("group", "T1")])
def test_another_slack_workspaces_row_stays_under_the_old_key(open_store, unread, kind, scope):
    """One old key, two workspaces: the file says T1's (or nobody's), state.db says T2's. Each chat gets its own."""
    def source(scope):
        return SessionSource(platform=Platform.SLACK, chat_id="C1", chat_type=kind, user_id="U1", scope_id=scope)

    old = open_store()._generate_session_key(source(None))
    store, recover = _outage(open_store, unread, {old: (source(scope), "s1", 0)}, {old: (source("T2"), "s2", 1)})
    key = store.get_or_create_session(source("T1")).session_key
    recover()
    assert _routes(store) == {key: "s1", old: "s2"}
    store.flush()
    assert _rows(store) == _routes(open_store()) == {key: "s1", old: "s2"}
    assert store.get_or_create_session(source("T2")).session_id == "s2"
    assert store.get_or_create_session(source("T1")).session_id == "s1"


@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
@pytest.mark.parametrize("scope", [None, "T1"])
def test_a_slack_session_state_db_gives_another_workspace_leaves_the_claiming_chat(
        open_store, unread, scope, first, second):
    """The file and state.db name one session, state.db says it is T2's: T1's chat does not stay on it."""
    old = MOVES["slack workspace"][0]
    store, recover = _outage(open_store, unread, {old: (_slack(scope), "s", 0)}, {old: (_slack("T2"), "s", 1)})
    store.get_or_create_session(_slack("T1"))
    recover()
    assert _routes(store) == {old: "s"}
    store.flush()
    assert _rows(store) == _routes(open_store()) == {old: "s"}
    sessions = {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)}
    assert sessions["T2"] == "s" != sessions["T1"]


def test_a_rejected_slack_claim_does_not_come_back_at_the_next_outage(open_store, unread):
    """The claim was saved to sessions.json, which the next start that cannot read state.db loads again."""
    old = MOVES["slack workspace"][0]
    store, recover = _outage(open_store, unread, {old: (_slack(), "s", 0)}, {old: (_slack("T2"), "s", 1)})
    store.get_or_create_session(_slack("T1"))
    recover()
    assert _routes(store) == {old: "s"}
    store.flush()
    store.close_all_db_handles()
    store = open_store()
    recover = unread(store)
    assert store.get_or_create_session(_slack("T1")).session_id != "s"
    recover()
    assert store.get_or_create_session(_slack("T2")).session_id == "s"
    assert store.get_or_create_session(_slack("T1")).session_id != "s"


@pytest.mark.parametrize("newer", ["A", "B"])
@pytest.mark.parametrize("move", ["profile rename", "slack workspace"])
def test_a_move_onto_a_key_state_db_had_given_away_loses_neither_session(open_store, unread, move, newer):
    """With state.db readable the move is not made: the new key has a session of its own."""
    old, source, make, new = MOVES[move]
    rows = {old: (source, "A", 1 + (newer == "A")), new: (source, "B", 1 + (newer == "B"))}
    store, recover = _outage(open_store, unread, {old: (source, "A", 0)}, rows)
    make(store)
    assert _routes(store) == {new: "A"}
    recover()
    assert _routes(store) == {old: "A", new: "B"}
    store.flush()
    assert _rows(store) == _routes(open_store()) == {old: "A", new: "B"}


def test_the_newest_folded_row_wins_over_the_files_choice(open_store, unread):
    """The file's newest was the other spelling's session: that choice was the old file's, not one made here."""
    alias, canonical = "agent:main:discord:channel:9", "agent:main:discord:group:9"
    sources = {alias: _discord("channel"), canonical: _discord("group")}
    store, recover = _outage(open_store, unread,
                             {alias: (sources[alias], "s1", 0), canonical: (sources[canonical], "s2", 60)},
                             {alias: (sources[alias], "s1", 120), canonical: (sources[canonical], "s2", 60)})
    assert _routes(store) == {canonical: "s2"}
    assert _after(open_store, store, canonical, recover).session_id == "s1"
    assert _rows(open_store()) == {canonical: "s1"}


@pytest.mark.parametrize("alias, kind, canonical, chat_type", [
    ("agent:main:discord:channel:9", "channel", "agent:main:discord:group:9", "group"),
    ("agent:main:discord:thread:9:9", "thread", "agent:main:discord:dm:9", "dm"),
])
def test_a_row_folded_after_the_outage_names_the_chat_of_its_new_key(open_store, unread, alias, kind, canonical, chat_type):
    """The file's newest already had the new address, so the fold changed nothing of it: the row still needs it."""
    was = SessionSource(platform=Platform.DISCORD, chat_id="9", chat_type=kind, thread_id="9" if kind == "thread" else None)
    store, recover = _outage(open_store, unread,
                             {alias: (was, "s1", 0), canonical: (_discord(chat_type), "s2", 1)}, {alias: (was, "s3", 2)})
    _routes(store)
    store.migrate_discord_session_keys({"9": chat_type})
    assert _routes(store) == {canonical: "s2"}
    entry = _after(open_store, store, canonical, recover)
    assert (entry.session_id, entry.chat_type, entry.origin.chat_type) == ("s3", chat_type, chat_type)
    assert store._generate_session_key(entry.origin) == canonical


def test_a_scopeless_row_claimed_in_the_outage_names_its_workspace(open_store, unread):
    """The file's row had the workspace already, state.db's has not."""
    old, _, _, key = MOVES["slack workspace"]
    store, recover = _outage(open_store, unread, {old: (_slack("T1"), "s", 0)}, {old: (_slack(), "s", 1)})
    store.get_or_create_session(_slack("T1"))
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.origin.scope_id) == ("s", "T1")


def test_a_dm_session_of_another_slack_workspace_is_not_recovered(open_store):
    """No outage needed: the old key finds T2's session row, which names T2. Two workspaces never share a transcript."""
    old = open_store()
    entry = old.get_or_create_session(_slack())
    entry.origin = _slack("T2")
    old._record_gateway_session_peer(entry.session_id, entry.session_key, entry.origin)
    old.flush()
    old.close_all_db_handles()
    store = open_store()
    assert store.get_or_create_session(_slack("T1")).session_id != entry.session_id
    assert store.get_or_create_session(_slack("T2")).session_id == entry.session_id


@pytest.mark.parametrize("launched_with_yolo", [False, True])
def test_a_file_with_no_yolo_choice_reads_as_off_after_an_outage_start(open_store, unread, launched_with_yolo):
    """The file is older than the /yolo off, so a ``--yolo`` launch must not switch it on again. No choice in
    state.db's own row still means the launch decides."""
    old = open_store(write_sessions_json=True)
    key = old.get_or_create_session(_source("1")).session_key
    old.close_all_db_handles()
    assert json.loads(_file(old).read_text())[key]["yolo_toggle"] is None
    store = open_store()
    _routes(store)
    assert store._entries[key].yolo is None
    store.set_session_yolo(key, False)
    store.close_all_db_handles()

    broken = open_store()
    recover = unread(broken)
    _routes(broken)
    clear_session(key)
    restore_gateway_yolo(key, broken._entries[key].yolo, launch=launched_with_yolo)
    assert not is_session_yolo_enabled(key)
    assert _after(open_store, broken, key, recover).yolo is False


def test_an_outage_start_does_not_record_an_off_nobody_chose(open_store, unread):
    """state.db has the route with no choice: once it answers, the launch decides again at the next start."""
    (key,) = _mirrored_store(open_store, "1")
    broken = open_store()
    recover = unread(broken)
    _routes(broken)
    assert broken._entries[key].yolo is False
    assert _after(open_store, broken, key, recover).yolo is None


def test_a_file_with_no_yolo_choice_reads_as_off_when_state_db_was_made_new(open_store, tmp_path):
    """A new state.db can be read, but cannot say whether the chat's /yolo was switched off after the file was written."""
    (key,) = _mirrored_store(open_store, "1")
    store = open_store()
    store.set_session_yolo(key, False)
    store.close_all_db_handles()
    for part in get_hermes_home().glob("state.db*"):
        part.rename(tmp_path / part.name)
    again = open_store()
    assert set(_routes(again)) == {key}
    assert again._entries[key].yolo is False


def _slack_dm_of_t2(open_store, *, scoped: bool) -> str:
    """A DM session from before keys named the workspace: sessions.json does not say whose it is, state.db says T2's,
    under the old key or (*scoped*) already under T2's own. Returns the session."""
    old = open_store(write_sessions_json=True)
    entry = old.get_or_create_session(_slack())
    old.close_all_db_handles()
    store = open_store()
    _routes(store)
    if scoped:
        assert store.get_or_create_session(_slack("T2")).session_id == entry.session_id
    else:
        store._entries[entry.session_key].origin = _slack("T2")
        store._record_gateway_session_peer(entry.session_id, entry.session_key, _slack("T2"))
    store.flush()
    store.close_all_db_handles()
    return entry.session_id


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
def test_a_slack_workspace_does_not_claim_a_session_that_names_another(open_store, unread, scoped, compressed):
    """The routing index cannot be read, the session row can: it says T2, so T1 never gets on that transcript."""
    session = _slack_dm_of_t2(open_store, scoped=scoped)
    store = open_store()
    recover = unread(store)
    claimed = store.get_or_create_session(_slack("T1"))
    if compressed:
        parent = claimed.session_id
        sessions = store.persistence.sessions
        sessions.end(parent, "compression")
        sessions.create(NewSession(session_id="child", source="slack", parent_session_id=parent))
        assert store.adopt_compression_child(claimed.session_key, parent, "child")
    recover()
    sessions = {team: store.get_or_create_session(_slack(team)).session_id for team in ("T2", "T1")}
    assert sessions["T2"] == session != sessions["T1"]


def test_an_idle_prune_does_not_give_a_refused_slack_session_back(open_store, unread):
    """The claim used to rewrite the session row, which outlives the route the refusal looked at."""
    session = _slack_dm_of_t2(open_store, scoped=False)
    store = open_store()
    recover = unread(store)
    store.get_or_create_session(_slack("T1"))
    recover()
    _routes(store)
    for entry in store._entries.values():
        entry.updated_at = datetime.now() - timedelta(days=400)
    store.prune_old_entries(90)
    assert _routes(store) == {}
    assert store.get_or_create_session(_slack("T1")).session_id != session
    assert store.get_or_create_session(_slack("T2")).session_id == session


def test_a_refused_slack_lookup_leaves_the_session_to_its_owner(open_store):
    """No outage and no route, only the session row, which names T2: T1 asks first, T2 still finds it."""
    session = _slack_dm_of_t2(open_store, scoped=False)
    store = open_store()
    _routes(store)
    _expire(store, MOVES["slack workspace"][0])
    store.close_all_db_handles()
    store = open_store()
    assert _routes(store) == {}
    assert store.get_or_create_session(_slack("T1")).session_id != session
    assert store.get_or_create_session(_slack("T2")).session_id == session


@pytest.mark.parametrize("move", ["profile rename", "slack workspace"])
def test_a_move_rolled_back_by_state_db_leaves_the_file_too(open_store, unread, move):
    """The outage saved new -> A. state.db had given the new key to B, and the next outage start must read that."""
    old, source, make, new = MOVES[move]
    store, recover = _outage(open_store, unread, {old: (source, "A", 0)}, {old: (source, "A", 1), new: (source, "B", 2)})
    make(store)
    recover()
    assert _routes(store) == {old: "A", new: "B"}
    store.flush()
    store.close_all_db_handles()
    again = open_store()
    recover = unread(again)
    assert _routes(again) == {old: "A", new: "B"}
    recover()


def test_a_profile_rename_leaves_each_slack_row_its_own_workspace(open_store, unread):
    """The file says T1, state.db T2. The rename gives the row its new key, not the file's workspace."""
    old, new = "agent:old:slack:dm:D1", "agent:new:slack:dm:D1"
    store, recover = _outage(open_store, unread, {old: (_slack("T1"), "A", 0)}, {old: (_slack("T2"), "B", 1)})
    _rename(store)
    entry = _after(open_store, store, new, recover)
    assert (entry.session_id, entry.origin.scope_id) == ("B", "T2")


def test_an_old_files_slack_route_is_no_proof_when_the_index_can_be_read(open_store):
    """No outage: the unfinished file says the old key is T1's, state.db routes that session under T2's own key."""
    session = _slack_dm_of_t2(open_store, scoped=True)
    old, later = MOVES["slack workspace"][0], open_store()
    _file(later).write_text(json.dumps({old: _row(old, _slack("T1"), session, datetime.now())}))
    assert _routes(later) == {"agent:main:slack:dm:T2:D1": session}
    assert later.get_or_create_session(_slack("T1")).session_id != session
    assert later.get_or_create_session(_slack("T2")).session_id == session


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("outage", [False, True])
def test_an_old_files_slack_route_does_not_outrank_the_session_row(open_store, unread, outage, restarted):
    """Only the unfinished file has a route, and it says T1. The session's own row says T2. A save in between must not
    make the file's word state.db's."""
    session = _slack_dm_of_t2(open_store, scoped=True)
    pruned, old = open_store(), MOVES["slack workspace"][0]
    _routes(pruned)
    _expire(pruned, "agent:main:slack:dm:T2:D1")
    pruned.close_all_db_handles()
    _file(pruned).write_text(json.dumps({old: _row(old, _slack("T1"), session, datetime.now())}))
    store = open_store()
    if outage:
        recover = unread(store)
        _routes(store)
        recover()
    _routes(store)
    if restarted:
        store.flush()
        store.close_all_db_handles()
        store = open_store()
    assert store.get_or_create_session(_slack("T1")).session_id != session
    assert store.get_or_create_session(_slack("T2")).session_id == session


def test_a_new_session_under_a_disputed_slack_route_survives_the_outage(open_store, unread):
    """The file gives T1's own key a session of T2. T1 starts a new one in the outage: only the old one is disputed."""
    session, key = _slack_dm_of_t2(open_store, scoped=True), "agent:main:slack:dm:T1:D1"
    store = open_store()
    _file(store).write_text(json.dumps({key: _row(key, _slack("T1"), session, datetime.now())}))
    recover = unread(store)
    _routes(store)
    new = store.reset_session(key).session_id
    recover()
    assert _routes(store) == {key: new, "agent:main:slack:dm:T2:D1": session}


def _slack_sessions(store, **sessions) -> None:
    """Session rows by id, each ``(key, workspace)``, the last one the newest."""
    for minute, (sid, (key, scope)) in enumerate(sessions.items()):
        store.persistence.sessions.create(NewSession(session_id=sid, source="slack", session_key=key))
        store._record_gateway_session_peer(sid, key, _slack(scope))
        store.persistence.sessions.touch_activity(sid, 2e9 + 60 * minute)


@pytest.mark.parametrize("newest", ["T1", "T2"])
@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
def test_two_sessions_under_one_old_slack_key_each_go_to_their_workspace(open_store, newest, first, second):
    """No outage and no route: each workspace finds the session row that names it, in whatever order they write."""
    old, store = MOVES["slack workspace"][0], open_store()
    _slack_sessions(store, **{team: (old, team) for team in sorted(("T1", "T2"), key=lambda team: team == newest)})
    assert {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)} == {
        "T1": "T1", "T2": "T2"}


@pytest.mark.parametrize("scoped", [False, True])
def test_an_old_files_slack_route_does_not_refuse_the_sessions_owner(open_store, unread, scoped):
    """The file says T1, the session row T2. state.db's index cannot be read: T2 keeps its session, T1 gets another."""
    session, old = _slack_dm_of_t2(open_store, scoped=scoped), MOVES["slack workspace"][0]
    store = open_store()
    _file(store).write_text(json.dumps({old: _row(old, _slack("T1"), session, datetime.now())}))
    recover = unread(store)
    for _ in ("in the outage", "after it"):
        assert store.get_or_create_session(_slack("T2")).session_id == session
        assert store.get_or_create_session(_slack("T1")).session_id != session
        recover()
        recover = lambda: None


def _set_durable_route(store, session: str, route) -> None:
    """state.db's only route: *session* under the old key for the workspace *route* (None: unnamed), or none ("absent")."""
    key = MOVES["slack workspace"][0]
    row = json.dumps(_row(key, _slack(route), session, datetime.now()))

    def write(conn):
        conn.execute("DELETE FROM gateway_routing")
        if route != "absent":
            conn.execute("INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES (?,?,?,0)",
                         (store._routing_scope(), key, row))

    raw_holder(store._routing_persistence)._execute_write(write)


@pytest.mark.parametrize("durable", ["T2", "absent"])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("compressed", [False, True])
def test_a_slack_claim_saved_in_the_old_file_does_not_refuse_the_sessions_owner(
        open_store, unread, monkeypatch, durable, scoped, restarted, compressed):
    """T1 claims while state.db cannot be used at all, so the gateway itself saves T2's session under T1's own key. The
    session row still names T2: once it can be read, T2 is on its session, and T1 is off it when the index answers,
    also where a turn of T1 *compressed* it meanwhile."""
    session, old = _slack_dm_of_t2(open_store, scoped=scoped), MOVES["slack workspace"][0]
    store = open_store()
    if durable == "absent":
        _set_durable_route(store, session, durable)
    recover = unread(store)

    def unusable(*_args, **_kwargs):
        raise OSError("state.db cannot be used")

    with monkeypatch.context() as full:
        persistence = store._persistence_for_key(old)
        full.setattr(persistence.sessions, "get", unusable)
        full.setattr(persistence.routing, "record_session_peer", unusable)
        full.setattr(persistence.routing, "latest_session_for_peer", unusable)
        assert store.get_or_create_session(_slack("T1")).session_id == session
    assert json.loads(_file(store).read_text())["agent:main:slack:dm:T1:D1"]["session_id"] == session
    if restarted:
        store.close_all_db_handles()
        store = open_store()
        recover = unread(store)
    assert store.get_or_create_session(_slack("T2")).session_id == session
    if compressed:
        parent, session, sessions = session, "child", store.persistence.sessions
        sessions.end(parent, "compression")
        sessions.create(NewSession(session_id=session, source="slack", parent_session_id=parent))
        assert store.adopt_compression_child("agent:main:slack:dm:T1:D1", parent, session)
        assert store.get_or_create_session(_slack("T2")).session_id == session
    recover()
    for _ in ("after the outage", "after a restart"):
        assert store.get_or_create_session(_slack("T1")).session_id != session
        assert store.get_or_create_session(_slack("T2")).session_id == session
        store.flush()
        store.close_all_db_handles()
        store = open_store()


@pytest.mark.parametrize("durable, recovered_between", [("T2", False), (None, True), ("absent", False), ("absent", True)])
def test_an_old_files_slack_route_refuses_another_workspace_when_the_row_names_none(
        open_store, unread, durable, recovered_between):
    """The session row names nobody, so the old file's route is all there is, and it says T2: T1 never gets it."""
    old = open_store(write_sessions_json=True)
    entry = old.get_or_create_session(_slack())
    session, key = entry.session_id, entry.session_key
    old.close_all_db_handles()
    store = open_store()
    _file(store).write_text(json.dumps({key: _row(key, _slack("T2"), session, datetime.now())}))
    _set_durable_route(store, session, durable)
    recover = unread(store)
    assert store.get_or_create_session(_slack("T1")).session_id != session
    if recovered_between:
        recover()
    assert store.get_or_create_session(_slack("T2")).session_id == session
    if not recovered_between:
        recover()
    for _ in ("after the outage", "after a restart"):
        assert store.get_or_create_session(_slack("T1")).session_id != session
        assert store.get_or_create_session(_slack("T2")).session_id == session
        store.flush()
        store.close_all_db_handles()
        store = open_store()


def _drop_route_origins(store) -> None:
    raw_holder(store._routing_persistence)._execute_write(lambda conn: conn.execute(
        "UPDATE gateway_routing SET entry_json = json_remove(entry_json, '$.origin')"))


def _restarted_in_outage(open_store, unread, store) -> tuple:
    """*store* opened again from sessions.json alone, and what ends the outage."""
    store.flush()
    store.close_all_db_handles()
    store = open_store()
    recover = unread(store)
    assert _routes(store)
    return store, recover


def _restarted_after_outage(open_store, store, recover) -> SessionStore:
    """*store* opened again once state.db answers: the outage's sessions.json was never reconciled."""
    store.flush()
    store.close_all_db_handles()
    recover()
    return open_store()


@pytest.mark.parametrize("scoped", [False, True, "no origin"])
@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
@pytest.mark.parametrize("restart", [None, "start", "outage start", "in the outage", "unreconciled"])
def test_a_slack_claim_made_blind_is_undone(open_store, unread, monkeypatch, scoped, first, second, restart):
    """Neither the index nor the session row can be read when T1 claims: once the index says the session is T2's, under
    the old key or T2's own, T1 is off it for good, though its claim rewrote the row. A route under T2's own key says so
    by that key alone, when it has no origin."""
    session = _slack_dm_of_t2(open_store, scoped=bool(scoped))
    store = open_store()
    if scoped == "no origin":
        _drop_route_origins(store)
    recover = unread(store)

    def unreadable(_session_id):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as blind:
        blind.setattr(store._persistence_for_key(MOVES["slack workspace"][0]).sessions, "get", unreadable)
        store._adopt_legacy_slack_entry(_slack("T1"), MOVES["slack workspace"][3])
    assert store.get_or_create_session(_slack("T1")).session_id == session
    if restart == "in the outage":
        store, recover = _restarted_in_outage(open_store, unread, store)
    elif restart == "unreconciled":
        store, recover = _restarted_after_outage(open_store, store, recover), lambda: None
    recover()
    _routes(store)
    store.flush()
    if restart in ("start", "outage start"):
        store.close_all_db_handles()
        store = open_store()
        if restart == "outage start":
            unread(store)
    sessions = {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)}
    assert sessions["T2"] == session != sessions["T1"]


def test_an_undone_slack_claim_holds_when_the_row_could_not_be_given_back(open_store, unread, monkeypatch):
    """The session row still names T1, which claimed it; the route of T2 decides, and T2's next message mends the row."""
    old = MOVES["slack workspace"][0]
    store, recover = _outage(open_store, unread, {old: (_slack(), "s", 0)}, {old: (_slack("T2"), "s", 1)})
    assert store.get_or_create_session(_slack("T1")).session_id == "s"
    recover()
    with monkeypatch.context() as failing:
        failing.setattr(store, "_record_gateway_session_peer", lambda *_args, **_kwargs: None)
        _routes(store)
    assert store.get_or_create_session(_slack("T1")).session_id != "s"
    assert store.get_or_create_session(_slack("T2")).session_id == "s"
    assert store.persistence.sessions.get("s").origin["scope_id"] == "T2"


@pytest.mark.parametrize("retried", [False, True])
def test_a_failed_give_back_of_a_slack_session_is_tried_again(open_store, unread, monkeypatch, retried):
    """T2's route is gone before T2 writes again, so only the session row can say whose the session is. T1 does not get
    it while the row still names T1, and after the retry the row names T2 for good."""
    old = MOVES["slack workspace"][0]
    store, recover = _outage(open_store, unread, {old: (_slack(), "s", 0)}, {old: (_slack("T2"), "s", 1)})
    assert store.get_or_create_session(_slack("T1")).session_id == "s"
    recover()

    def refuse(*_args, **_kwargs):
        raise OSError("state.db refused the write")

    with monkeypatch.context() as failing:
        failing.setattr(store._persistence_for_key(old).routing, "record_session_peer", refuse)
        assert _routes(store) == {old: "s"}
    _expire(store, old)
    assert store.persistence.sessions.get("s").origin["scope_id"] == "T1"
    if retried:
        store._state.routing_db_retry_at = 0.0  # the spacing between two tries is over
        assert _routes(store) == {}
        assert store.persistence.sessions.get("s").origin["scope_id"] == "T2"
        store.flush()
        store.close_all_db_handles()
        store = open_store()
    assert store.get_or_create_session(_slack("T1")).session_id != "s"
    if retried:
        assert store.get_or_create_session(_slack("T2")).session_id == "s"


@pytest.mark.parametrize("route_origin", ["no workspace", "none"])
@pytest.mark.parametrize("claimed", ["session row", "old file"])
def test_another_workspaces_unnamed_route_does_not_follow_a_slack_claim(open_store, unread, claimed, route_origin):
    """state.db's route under the old key names no workspace, or has no origin at all, but the row of its session does:
    T2's. T1 is on a session of its own, found in the outage by its row or by the old file."""
    old, store = MOVES["slack workspace"][0], open_store()
    _slack_sessions(store, mine=(old, "T1"), theirs=(old, "T2"))
    store.close_all_db_handles()
    file = {old: (_slack(), "mine", 0)} if claimed == "old file" else {}
    store, recover = _outage(open_store, unread, file, {old: (_slack(), "theirs", 1)})
    if route_origin == "none":
        _drop_route_origins(store)
    for _ in ("in the outage", "after it"):
        assert store.get_or_create_session(_slack("T1")).session_id == "mine"
        recover()
        recover = lambda: None
    assert store.get_or_create_session(_slack("T2")).session_id == "theirs"
    store.flush()
    assert _rows(store) == _routes(open_store()) == {
        "agent:main:slack:dm:T1:D1": "mine", "agent:main:slack:dm:T2:D1": "theirs"}


@pytest.mark.parametrize("rounds", [1, 2])
@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
@pytest.mark.parametrize("scoped, then", [(False, None), (True, None), (False, "restart"), (False, "idle prune"),
                                          (False, "restart in the outage"), (True, "restart in the outage"),
                                          (False, "unreconciled"), (True, "unreconciled")])
def test_a_blind_slack_claim_is_undone_after_a_compression(
        open_store, unread, monkeypatch, scoped, then, first, second, rounds):
    """T1 claimed T2's session blind and compressed it before the index could be read: T1's route names the child, the
    index still names the parent. The child continues T2's conversation, so T2 gets it and T1 is off it for good."""
    session = _slack_dm_of_t2(open_store, scoped=scoped)
    store = open_store()
    recover = unread(store)

    def unreadable(_session_id):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as blind:
        blind.setattr(store._persistence_for_key(MOVES["slack workspace"][0]).sessions, "get", unreadable)
        store._adopt_legacy_slack_entry(_slack("T1"), MOVES["slack workspace"][3])
    claimed = store.get_or_create_session(_slack("T1"))
    assert claimed.session_id == session
    sessions, lineage = store.persistence.sessions, [session]
    for number in range(rounds):
        child = f"child{number}"
        sessions.end(lineage[-1], "compression")
        sessions.create(NewSession(session_id=child, source="slack", parent_session_id=lineage[-1]))
        assert store.adopt_compression_child(claimed.session_key, lineage[-1], child)
        store._record_gateway_session_peer(child, claimed.session_key, _slack("T1"))
        lineage.append(child)
    if then == "restart in the outage":
        store, recover = _restarted_in_outage(open_store, unread, store)
    elif then == "unreconciled":
        store, recover = _restarted_after_outage(open_store, store, recover), lambda: None
    recover()
    _routes(store)
    store.flush()
    if then == "restart":
        store.close_all_db_handles()
        store = open_store()
    elif then == "idle prune":  # only the session rows are left to say whose the conversation is
        _expire(store, MOVES["slack workspace"][0])
    got = {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)}
    assert got["T2"] == lineage[-1]
    assert got["T1"] not in lineage


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("restarted", [False, True])
def test_a_compressed_slack_claim_is_undone_after_its_owner_started_fresh(open_store, unread, monkeypatch, scoped, restarted):
    """As above, but T2 sent /new in the outage, so no route is on the child any more. It is still T2's, not T1's."""
    session, old = _slack_dm_of_t2(open_store, scoped=scoped), MOVES["slack workspace"][0]
    store = open_store()
    recover = unread(store)

    def unreadable(_session_id):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as blind:
        blind.setattr(store._persistence_for_key(old).sessions, "get", unreadable)
        claimed = store.get_or_create_session(_slack("T1"))
    assert claimed.session_id == session
    sessions = store.persistence.sessions
    sessions.end(session, "compression")
    sessions.create(NewSession(session_id="child", source="slack", parent_session_id=session))
    assert store.adopt_compression_child(claimed.session_key, session, "child")
    store._record_gateway_session_peer("child", claimed.session_key, _slack("T1"))
    if restarted:
        store, recover = _restarted_in_outage(open_store, unread, store)
    fresh = store.get_or_create_session(_slack("T2"), force_new=True).session_id
    recover()
    for _ in ("after the outage", "after a restart"):
        assert store.get_or_create_session(_slack("T1")).session_id not in (session, "child", fresh)
        assert store.get_or_create_session(_slack("T2")).session_id == fresh
        assert store.persistence.sessions.get("child").origin["scope_id"] == "T2"
        store.flush()
        store.close_all_db_handles()
        store = open_store()


@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("restarted", [False, True])
def test_both_slack_workspaces_recovered_in_one_outage_keep_their_settings(
        open_store, unread, first, second, reset, restarted):
    """No file: each finds its session by its row under the one old key. state.db's route under that key is T2's, also
    when T1 came first. A /new of T2 in the outage starts without them, and leaves no route on the old session."""
    old, now = MOVES["slack workspace"][0], datetime.now()
    keys = {team: f"agent:main:slack:dm:{team}:D1" for team in ("T1", "T2")}
    store = open_store()
    _slack_sessions(store, mine=(old, "T1"), theirs=(old, "T2"))
    _seed_rows(store, {}, {
        keys["T1"]: _row(keys["T1"], _slack("T1"), "mine", now, yolo=True, reasoning_override={"effort": "low"}),
        old: _row(old, _slack("T2"), "theirs", now, yolo=False, reasoning_override={"effort": "high"})})
    _file(store).unlink()
    store = open_store()
    recover = unread(store)
    got = {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)}
    assert got == {"T1": "mine", "T2": "theirs"}
    if restarted:
        store, recover = _restarted_in_outage(open_store, unread, store)
    want = {"T1": ("mine", True, {"effort": "low"}), "T2": ("theirs", False, {"effort": "high"})}
    if reset:
        want["T2"] = (store.reset_session(keys["T2"]).session_id, None, None)
    recover()
    for _ in ("after the outage", "after a restart"):
        _routes(store)
        assert {key: (entry.session_id, entry.yolo, entry.reasoning_override) for key, entry in store._entries.items()} == {
            keys[team]: settings for team, settings in want.items()}
        store.flush()
        store.close_all_db_handles()
        store = open_store()


@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
def test_a_slack_row_under_the_old_key_does_not_replace_a_session_of_the_new_key(open_store, unread, first, second):
    """T2's session was found under T2's own key, not under the old one: the route left there is not its row."""
    old, now = MOVES["slack workspace"][0], datetime.now()
    keys = {team: f"agent:main:slack:dm:{team}:D1" for team in ("T1", "T2")}
    store = open_store()
    _slack_sessions(store, mine=(old, "T1"), theirs=(old, "T2"), recent=(keys["T2"], "T2"))
    _seed_rows(store, {}, {old: _row(old, _slack("T2"), "theirs", now, yolo=False)})
    _file(store).unlink()
    store = open_store()
    recover = unread(store)
    for _ in ("in the outage", "after it"):
        got = {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)}
        assert got == {"T1": "mine", "T2": "recent"}
        recover()
        recover = lambda: None


@pytest.mark.parametrize("first, second", [("T1", "T2"), ("T2", "T1")])
@pytest.mark.parametrize("choice, restarts, kept", [(False, 1, False), (False, 2, False), (None, 1, True), (None, 2, True)])
def test_a_yolo_off_before_a_restart_in_the_outage_outranks_the_slack_row_under_the_old_key(
        open_store, unread, first, second, choice, restarts, kept):
    """T2 switches the /yolo of its row off in the outage: the restart reads that from the file, where a route without
    a choice reads as off too, but gets its row's."""
    old, now = MOVES["slack workspace"][0], datetime.now()
    key = "agent:main:slack:dm:T2:D1"
    store = open_store()
    _slack_sessions(store, mine=(old, "T1"), theirs=(old, "T2"))
    _seed_rows(store, {}, {old: _row(old, _slack("T2"), "theirs", now, yolo=True, reasoning_override={"effort": "high"})})
    _file(store).unlink()
    store = open_store()
    recover = unread(store)
    got = {team: store.get_or_create_session(_slack(team)).session_id for team in (first, second)}
    assert got == {"T1": "mine", "T2": "theirs"}
    if choice is not None:
        store.set_session_yolo(key, choice)
    for _ in range(restarts):
        store, recover = _restarted_in_outage(open_store, unread, store)
    recover()
    for _ in ("after the outage", "after a restart"):
        _routes(store)
        entry = store._entries[key]
        assert (entry.session_id, entry.yolo, entry.reasoning_override) == ("theirs", kept, {"effort": "high"})
        store.flush()
        store.close_all_db_handles()
        store = open_store()


@pytest.mark.parametrize("durable, sent, restarts, recovered, kept", [
    (True, [False], 1, "after the start", False), (True, [False], 1, "before it", False),
    (None, [False], 1, "after the start", False), (None, [False], 1, "before it", False),
    (True, [True, False], 2, "after the start", False), (True, [False, True], 1, "after the start", False),
    (True, [], 2, "after the start", True), (True, [], 1, "before it", True), (None, [], 2, "before it", None)])
def test_a_yolo_off_before_a_restart_in_the_outage_holds_for_a_route_that_never_moved(
        open_store, unread, durable, sent, restarts, kept, recovered):
    """Telegram. The file has the off then, state.db's row does not: also when the next start can read state.db again. An
    off that the start only assumed is not one, and the file's on is not believed: state.db's own value stands then. An on
    after an off is in the file alone: the reply said that it lasts until the next restart."""
    store, key, session, recover = _outage_store(
        open_store, unread, file={"yolo": durable}, durable={"yolo": durable, "reasoning_override": {"effort": "high"}})
    store.get_or_create_session(_source("1"))
    for enabled in sent:
        store.set_session_yolo(key, enabled)
    for _ in range(restarts):
        store, recover = _restarted_in_outage(open_store, unread, store)
    if recovered == "before it":
        recover()
        store.close_all_db_handles()
        store, recover = open_store(), lambda: None
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.yolo) == (session, kept)
    assert entry.reasoning_override == {"effort": "high"}


@pytest.mark.parametrize("outage", [False, True])
def test_a_yolo_switched_on_after_the_file_was_finished_stays(open_store, unread, outage):
    """The old file has an off, state.db is recorded to have replaced that file: its later ON is the newer word."""
    store, key, _, recover = _outage_store(open_store, unread, file={"yolo": False}, durable={"yolo": True})
    if not outage:
        store.close_all_db_handles()
        recover()
        store = open_store()
    assert _after(open_store, store, key, recover if outage else lambda: None).yolo is True


def test_the_same_yolo_off_again_in_the_outage_is_newer_than_the_finished_file(open_store, unread):
    """The off changes nothing the finished file said, so only the save itself can tell that it is from this outage."""
    store, key, _, recover = _outage_store(open_store, unread, file={"yolo": False}, durable={"yolo": True})
    assert store.set_session_yolo(key, False)
    store, recover = _restarted_in_outage(open_store, unread, store)
    assert _after(open_store, store, key, recover).yolo is False


@pytest.mark.parametrize("recovered", ["after the start", "before it"])
@pytest.mark.parametrize("readable", [False, True])
@pytest.mark.parametrize("sent", [["off", "new"], ["new"], ["off", "auto reset"]])
def test_a_yolo_on_does_not_come_back_after_a_new_that_state_db_took_nothing_of(
        open_store, unread, monkeypatch, sent, readable, recovered):
    """The old session's row could not be ended, so the chat is on it again after the restart: without its ON. Also where
    the start could read state.db (*readable*), and only the writes fail."""
    store, key, old, recover = _outage_store(open_store, unread, file={"yolo": True}, durable={"yolo": True})
    if readable:
        store.close_all_db_handles()
        recover()
        store = open_store()
        _routes(store)
    with monkeypatch.context() as down:
        down.setattr(SessionStore, "_promote_session_reset", lambda *_args, **_kwargs: None)
        down.setattr(SessionStore, "_create_session_row", lambda *_args, **_kwargs: None)
        _refuse_saves(store, down)
        down.setattr(store._routing_persistence.routing, "upsert_routing_entry", store._routing_persistence.routing.replace_routing_entries)
        for act in sent:
            if act == "off":
                store.set_session_yolo(key, False)
            elif act == "new":
                store.reset_session(key)
                store.set_session_yolo(key, None)
            else:
                store._entries[key].suspended = True
                store.get_or_create_session(_source("1"))
        assert store._entries[key].session_id != old
        store._state.routing_db_retry_at = float("inf")
        store.close_all_db_handles()
    recover()
    store = open_store()
    recover = unread(store) if recovered == "after the start" else lambda: None
    _routes(store)
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.yolo) == (old, False)


def test_the_same_yolo_off_again_is_newer_than_the_finished_file_when_only_writes_fail(open_store, monkeypatch):
    """Off, on, off: state.db refuses both offs, and the second leaves the very routes that the finished file has."""
    store = open_store()
    key = store.get_or_create_session(_source("1")).session_key
    store.set_session_yolo(key, True)
    for again in (False, True):
        with monkeypatch.context() as down:
            _refuse_saves(store, down)
            store.set_session_yolo(key, False)
        if not again:
            store._state.routing_db_retry_at = 0.0
            _routes(store)
            assert routing_file_finished(store._routing_persistence, _file(store))
            store.set_session_yolo(key, True)
    store.close_all_db_handles()
    store = open_store()
    _routes(store)
    assert _after(open_store, store, key, lambda: None).yolo is False


@pytest.mark.parametrize("restarted", [False, True])
def test_a_yolo_off_sent_to_an_older_session_is_kept_where_the_row_has_no_choice(open_store, unread, restarted):
    """No choice would follow a ``--yolo`` launch, which is ON."""
    key, now = "agent:main:telegram:dm:1", datetime.now()
    store = open_store()
    for session in ("a", "b"):
        store.persistence.sessions.create(NewSession(session_id=session, source="telegram", session_key=key))
    _seed_rows(store, {key: _row(key, _source("1"), "a", now)}, {key: _row(key, _source("1"), "b", now)})
    store = open_store()
    recover = unread(store)
    store.set_session_yolo(key, False)
    if restarted:
        store, recover = _restarted_in_outage(open_store, unread, store)
    entry = _after(open_store, store, key, recover)
    assert (entry.session_id, entry.yolo) == ("b", False)


@pytest.mark.parametrize("recovered", ["in the same process", "after a restart"])
def test_a_yolo_off_holds_when_the_route_it_was_sent_to_had_ended(open_store, unread, recovered):
    """The old file's session had ended, so routing replaces it in the outage; state.db has the chat on another, ON."""
    key, now = "agent:main:telegram:dm:1", datetime.now()
    store = open_store()
    for session in ("a", "b"):
        store.persistence.sessions.create(NewSession(session_id=session, source="telegram", session_key=key))
    _seed_rows(store, {key: _row(key, _source("1"), "a", now)}, {key: _row(key, _source("1"), "b", now, yolo=True)})
    store = open_store()
    recover = unread(store)
    store.set_session_yolo(key, False)
    store.persistence.sessions.end("a", "session_reset")
    assert store.get_or_create_session(_source("1")).session_id != "a"
    if recovered == "after a restart":
        store, recover = _restarted_in_outage(open_store, unread, store)
    assert _after(open_store, store, key, recover).yolo is False


@pytest.mark.parametrize("recovered", ["after the start", "before it"])
@pytest.mark.parametrize("sent", ["off", "new", None])
@pytest.mark.parametrize("name", MOVES)
def test_a_route_moved_before_a_restart_in_the_outage_still_takes_its_row_along(
        open_store, unread, monkeypatch, name, sent, recovered):
    """Only sessions.json can say that state.db's row under the old key is this chat's. Left there its ON stays too, and
    a Discord chat has two spellings, which every later message of it is refused for."""
    key, origin, move, new_key = MOVES[name]
    now = datetime.now() - timedelta(minutes=30)
    store = open_store()
    store.persistence.sessions.create(NewSession(session_id="s", source=origin.platform.value, session_key=key))
    _seed_rows(store, {key: _row(key, origin, "s", now)},
               {key: _row(key, origin, "s", now, yolo=True, reasoning_override={"effort": "high"})})
    store = open_store()
    recover = unread(store)
    _routes(store)
    move(store)
    with monkeypatch.context() as down:  # the session's row takes no write either
        down.setattr(SessionStore, "_promote_session_reset", lambda *_args, **_kwargs: None)
        down.setattr(SessionStore, "_create_session_row", lambda *_args, **_kwargs: None)
        if sent == "off":
            store.set_session_yolo(new_key, False)
        elif sent == "new":
            store.reset_session(new_key)
            store.set_session_yolo(new_key, None)
    if recovered == "before it":
        store, recover = _restarted_after_outage(open_store, store, recover), lambda: None
    else:
        for _ in range(2):  # the second restart has the move from the first one's file
            store, recover = _restarted_in_outage(open_store, unread, store)
    entry = _after(open_store, store, new_key, recover)
    assert _routes(store) == _rows(open_store()) == {new_key: "s"}
    assert (entry.yolo, entry.reasoning_override) == (sent is None, {"effort": "high"})
    if name != "profile rename":  # its source here names no profile
        assert store.get_or_create_session(entry.origin).session_key == new_key


@pytest.mark.parametrize("recovered", ["after the start", "before it"])
def test_names_used_again_before_a_restart_in_the_outage_keep_each_routes_own_row(open_store, unread, recovered):
    """old -> new, other -> old, a restart, new -> final: the row under "old" is still the first profile's."""
    now, keys = datetime.now(), {name: f"agent:{name}:telegram:dm:1" for name in ("old", "other", "new", "final")}
    _seed_rows(open_store(), {keys[name]: _row(keys[name], _source("1"), name, now) for name in ("old", "other")}, {
        keys[name]: _row(keys[name], _source("1"), name, now, yolo=name == "old") for name in ("old", "other")})
    store = open_store()
    recover = unread(store)
    for old, new in (("old", "new"), ("other", "old")):
        assert store.rekey_profile_routing(old, new) == 1
    store, recover = _restarted_in_outage(open_store, unread, store)
    assert store.rekey_profile_routing("new", "final") == 1
    if recovered == "before it":
        store, recover = _restarted_after_outage(open_store, store, recover), lambda: None
    recover()
    _routes(store)
    assert {key: (entry.session_id, entry.yolo) for key, entry in store._entries.items()} == {
        keys["final"]: ("old", True), keys["old"]: ("other", False)}
    store.flush()
    assert _rows(store) == _routes(store)


def test_a_move_that_state_db_took_is_not_made_again(open_store, unread, monkeypatch):
    """The finished file still names it. Another chat has the old name since, with a row of its own."""
    old, _, _, new = MOVES["profile rename"]
    store = open_store()
    _seed_rows(store, {}, {old: _row(old, _source("1"), "A", datetime.now())})
    store = open_store()
    _routes(store)
    with monkeypatch.context() as down:
        _refuse_saves(store, down)
        _rename(store)
    store.flush()
    assert routing_file_finished(store._routing_persistence, _file(store))
    assert json.loads(_file(store).read_text())["_README"][-1]["moved"] == {old: new}
    _expire(store, new)
    store._entries[old] = SessionEntry.from_dict(_row(old, _source("1"), "B", datetime.now(), yolo=True))
    store.flush()
    for outage in (False, True):
        store.close_all_db_handles()
        store = open_store()
        recover = unread(store) if outage else lambda: None
        _routes(store)
        recover()
        assert _routes(store) == {old: "B"}
        with monkeypatch.context() as down:
            _refuse_saves(store, down)
            store.set_session_metadata(old, "a", 1)
            store._save_index()
        assert json.loads(_file(store).read_text())["_README"][-1]["moved"] == {}
        store.flush()


def test_a_discord_fold_that_state_db_refused_is_taken_by_the_retry(open_store, monkeypatch):
    """Only its first save knew which spelling it retires: every later one was refused for the two of them."""
    old, origin, _, new = MOVES["alias by adapter"]
    store = open_store()
    _seed_rows(store, {}, {old: _row(old, origin, "s", datetime.now())})
    store = open_store()
    with monkeypatch.context() as down:
        _refuse_saves(store, down)
        _settle_types(store)
    store._state.routing_db_retry_at = 0.0
    assert _routes(store) == {new: "s"}
    assert _rows(store) == {new: "s"}


@pytest.mark.parametrize("who, other", [("T1", "T2"), ("T2", "T1")])
def test_two_slack_workspaces_do_not_share_a_session_when_the_files_row_has_no_origin(open_store, who, other):
    """No outage at this start. The session's row names *who*, which had claimed it; state.db routes it for *other*."""
    mine, theirs = (f"agent:main:slack:dm:{team}:D1" for team in (who, other))
    store = open_store()
    _slack_sessions(store, s=(mine, who))
    row = {**_row(mine, _slack(who), "s", datetime.now()), "origin": None}
    _seed_rows(store, {mine: row}, {theirs: _row(theirs, _slack(other), "s", datetime.now(), yolo=True)})
    store = open_store()
    assert _routes(store) == {theirs: "s"}
    claimer, owner = store.get_or_create_session(_slack(who)), store.get_or_create_session(_slack(other))
    assert (owner.session_id, owner.yolo) == ("s", True)
    assert claimer.session_id != "s" and claimer.yolo is None
    assert store.persistence.sessions.get("s").origin["scope_id"] == other


@pytest.mark.parametrize("recovered", [False, True])
def test_an_outage_save_leaves_only_routes_beside_the_readme(open_store, unread, recovered):
    """The fleet's strict reader of the file (hermes-home's ``mirror_routes``) takes ``_README`` out and refuses the whole
    file for any other value that is no route. The file stays as the outage left it after state.db is back."""
    store, key, _, recover = _outage_store(open_store, unread, file={"yolo": True}, durable={"yolo": True})
    store.set_session_yolo(key, False)
    store.flush()
    if recovered:
        recover()
        for _ in range(2):
            store.get_or_create_session(_source("2"))
            store.flush()
            store.close_all_db_handles()
            store = open_store()
            _routes(store)
    assert "saved_at" in _file(store).read_text()  # this is the outage's version of the file
    saved = json.loads(_file(store).read_text())
    assert saved.pop("_README") and key in saved
    assert [name for name, row in saved.items() if not (isinstance(row, dict) and row.get("session_id"))] == []


def test_a_yolo_on_after_the_files_off_was_taken_over_stays(open_store, unread):
    """A start with state.db readable takes the off from the file once: the user's next ON is not undone by it."""
    store, key, _, recover = _outage_store(open_store, unread, file={"yolo": True}, durable={"yolo": True})
    store.set_session_yolo(key, False)
    store.close_all_db_handles()
    recover()
    store = open_store()
    _routes(store)
    assert store._entries[key].yolo is False
    store.set_session_yolo(key, True)
    assert _after(open_store, store, key, lambda: None).yolo is True


def test_an_old_releases_file_without_a_yolo_choice_switches_nothing(open_store):
    """Its ``yolo: false`` also meant no choice, so a ``--yolo`` launch still decides after the update."""
    key = "agent:main:telegram:dm:1"
    row = _row(key, _source("1"), "s", datetime.now())
    del row["yolo_toggle"]
    store = open_store()
    _seed_rows(store, {key: row}, {key: row})
    store = open_store()
    _routes(store)
    assert store._entries[key].yolo is None


@pytest.mark.parametrize("recovered", ["after the start", "before it"])
@pytest.mark.parametrize("durable, kept", [(None, None), (True, False)])
def test_an_old_releases_yolo_false_stays_no_choice_when_an_outage_saves_the_file(
        open_store, unread, durable, kept, recovered):
    """The outage start reads it as off and saves that. It is still an off against an on only, after two restarts."""
    key, now = "agent:main:telegram:dm:1", datetime.now()
    row = _row(key, _source("1"), "s", now)
    del row["yolo_toggle"]
    store = open_store()
    store.persistence.sessions.create(NewSession(session_id="s", source="telegram", session_key=key))
    _seed_rows(store, {key: row}, {key: _row(key, _source("1"), "s", now, yolo=durable)})
    store = open_store()
    recover = unread(store)
    for _ in range(2):
        assert store.get_or_create_session(_source("1")).session_id == "s"
        assert store._entries[key].yolo is False
        store, recover = _restarted_in_outage(open_store, unread, store)
    if recovered == "before it":
        store, recover = _restarted_after_outage(open_store, store, recover), lambda: None
    assert _after(open_store, store, key, recover).yolo is kept


def test_a_yolo_off_of_the_file_holds_when_its_slack_route_moves_after_a_restart(open_store, unread):
    """The off is under the chat's old key in the file, and T2's key takes the route: the next save has it as an off."""
    old, now = MOVES["slack workspace"][0], datetime.now()
    store = open_store()
    _slack_sessions(store, s=(old, "T2"))
    _seed_rows(store, {old: _row(old, _slack("T2"), "s", now, yolo=False)},
               {old: _row(old, _slack("T2"), "s", now, yolo=True)})
    store = open_store()
    recover = unread(store)
    entry = store.get_or_create_session(_slack("T2"))
    key = entry.session_key
    assert key != old and entry.session_id == "s"
    store, recover = _restarted_in_outage(open_store, unread, store)
    assert _after(open_store, store, key, recover).yolo is False


@pytest.mark.parametrize("outage", [False, True])
def test_a_yolo_off_under_a_workspaces_own_slack_key_holds_over_a_row_with_another_origin(open_store, unread, outage):
    """The key names T1 in the file and in state.db: whatever the row's origin says, it is the same chat."""
    key, now = MOVES["slack workspace"][3], datetime.now()
    _seed_rows(open_store(), {key: _row(key, _slack("T1"), "s", now, yolo=False)},
               {key: _row(key, _slack("T2"), "s", now, yolo=True)})
    store = open_store()
    recover = unread(store) if outage else lambda: None
    _routes(store)
    assert _after(open_store, store, key, recover).yolo is False


@pytest.mark.parametrize("team", ["T1", "T2"])
def test_a_slack_row_ahead_of_an_old_files_route_does_not_go_back(open_store, unread, monkeypatch, team):
    """The start could read no session row either, so it kept the file's route on a compressed session. The file is a compression behind state.db's row of T2, and the next child is not adopted yet: T2's route goes on
    from its row, and where the file gives the older session to T1, T1 is off it."""
    store, key = open_store(), "agent:main:slack:dm:T2:D1"
    sessions, lineage = store.persistence.sessions, ["a", "b", "c"]
    for parent, sid in zip([None, *lineage], lineage):
        if parent:
            sessions.end(parent, "compression")
        sessions.create(NewSession(session_id=sid, source="slack", session_key=key, parent_session_id=parent))
    store.close_all_db_handles()
    store, recover = _outage(
        open_store, unread, {f"agent:main:slack:dm:{team}:D1": (_slack(team), "a", 0)}, {key: (_slack("T2"), "b", 1)})

    def unreadable(_session_id):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as blind:
        blind.setattr(store._persistence_for_key(key).sessions, "get", unreadable)
        assert list(_routes(store).values()) == ["a"]
    recover()
    assert _routes(store) == {key: "b"}
    assert store.get_or_create_session(_slack("T1")).session_id not in lineage
    assert store.get_or_create_session(_slack("T2")).session_id == "c"


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("restarted", [False, True])
def test_a_compression_child_published_as_state_db_recovers_goes_to_the_owner(
        open_store, unread, monkeypatch, scoped, restarted):
    """T1 claimed T2's session blind and compresses it again. The index can be read after the last child is published,
    before T1's route is on it: the adoption finds the conversation is T2's."""
    session, old = _slack_dm_of_t2(open_store, scoped=scoped), MOVES["slack workspace"][0]
    store = open_store()
    recover = unread(store)

    def unreadable(_session_id):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as blind:
        blind.setattr(store._persistence_for_key(old).sessions, "get", unreadable)
        claimed = store.get_or_create_session(_slack("T1"))
    assert claimed.session_id == session
    lineage, key = [session], claimed.session_key
    for number in range(2):
        sessions, child = store.persistence.sessions, f"child{number}"
        if number == 1:
            if restarted:
                store, recover = _restarted_in_outage(open_store, unread, store)
                sessions = store.persistence.sessions
            recover()
        sessions.end(lineage[-1], "compression")
        sessions.create(NewSession(session_id=child, source="slack", session_key=key, parent_session_id=lineage[-1]))
        store._record_gateway_session_peer(child, key, _slack("T1"))
        assert store.adopt_compression_child(key, lineage[-1], child) is (number == 0)
        lineage.append(child)
    assert store.persistence.sessions.get(lineage[-1]).origin["scope_id"] == "T2"
    for _ in ("after the outage", "after a restart"):
        assert store.get_or_create_session(_slack("T1")).session_id not in lineage
        assert store.get_or_create_session(_slack("T2")).session_id == lineage[-1]
        store.flush()
        store.close_all_db_handles()
        store = open_store()


def test_a_child_published_as_state_db_recovers_is_adopted_by_its_own_workspace(open_store, unread):
    """Nobody else's conversation: the owner's route is a compression behind for a moment, and still moves on."""
    session, key = _slack_dm_of_t2(open_store, scoped=True), "agent:main:slack:dm:T2:D1"
    store = open_store()
    recover = unread(store)
    assert store.get_or_create_session(_slack("T2")).session_id == session
    lineage, sessions = [session], store.persistence.sessions
    for number in range(2):
        child = f"child{number}"
        if number:
            recover()
        sessions.end(lineage[-1], "compression")
        sessions.create(NewSession(session_id=child, source="slack", session_key=key, parent_session_id=lineage[-1]))
        assert store.adopt_compression_child(key, lineage[-1], child)
        lineage.append(child)
    assert _routes(store) == {key: "child1"}


@pytest.mark.parametrize("restarted", [False, True, "unreconciled"])
@pytest.mark.parametrize("compressed", [False, True])
def test_a_claimed_slack_session_goes_back_when_the_claimer_has_a_route_of_its_own(
        open_store, unread, monkeypatch, restarted, compressed):
    """state.db has T1 on its own session, which the old file does not know, so T1 claims T2's blind. T2 starts fresh.
    T1 is back on its own, and once that route is pruned T1 does not find the session it had claimed."""
    session, old = _slack_dm_of_t2(open_store, scoped=True), MOVES["slack workspace"][0]
    key, now = MOVES["slack workspace"][3], datetime.now()
    store = open_store()
    _slack_sessions(store, mine=(key, "T1"))
    raw_holder(store._routing_persistence)._execute_write(lambda conn: conn.execute(
        "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES (?, ?, ?, 0)",
        (store._routing_scope(), key, json.dumps(_row(key, _slack("T1"), "mine", now)))))
    recover = unread(store)

    def unreadable(_session_id):
        raise OSError("state.db cannot be read")

    with monkeypatch.context() as blind:
        blind.setattr(store._persistence_for_key(old).sessions, "get", unreadable)
        assert store.get_or_create_session(_slack("T1")).session_id == session
    claimed, sessions = session, store.persistence.sessions
    if compressed:
        claimed = "child"
        sessions.end(session, "compression")
        sessions.create(NewSession(session_id=claimed, source="slack", session_key=key, parent_session_id=session))
        assert store.adopt_compression_child(key, session, claimed)
        store._record_gateway_session_peer(claimed, key, _slack("T1"))
    store.persistence.sessions.touch_activity(claimed, 3e9)  # the newest of T1's rows while it names T1
    if restarted == "unreconciled":
        store, recover = _restarted_after_outage(open_store, store, recover), lambda: None
    elif restarted:
        store, recover = _restarted_in_outage(open_store, unread, store)
    fresh = store.get_or_create_session(_slack("T2"), force_new=True).session_id
    recover()
    assert _routes(store) == {key: "mine", "agent:main:slack:dm:T2:D1": fresh}
    assert store.persistence.sessions.get(claimed).origin["scope_id"] == "T2"
    _expire(store, key)
    assert store.get_or_create_session(_slack("T1")).session_id == "mine"


@pytest.mark.parametrize("outage", [False, True])
@pytest.mark.parametrize("owner, claimer", [("T1", "T1"), (None, "T1"), ("T2", "T2"), ("T2", None)])
def test_a_slack_key_says_whose_route_it_is_when_its_origin_does_not(open_store, unread, outage, owner, claimer):
    """T1 claimed T2's session, in the file only, and the claim rewrote the session's row. Each key names its
    workspace; the origin of one of the two names the other workspace, or none. T1 still gets off the session."""
    key, mine = "agent:main:slack:dm:T2:D1", MOVES["slack workspace"][3]
    store = open_store()
    _slack_sessions(store, s=(mine, "T1"))
    store.close_all_db_handles()
    now = datetime.now()
    _seed_rows(store, {mine: _row(mine, _slack(claimer), "s", now)}, {key: _row(key, _slack(owner), "s", now)})
    store = open_store()
    recover = unread(store) if outage else lambda: None
    _routes(store)
    recover()
    assert _routes(store) == {key: "s"}
    store.flush()
    assert store.persistence.sessions.get("s").origin["scope_id"] == "T2"
    assert store.get_or_create_session(_slack("T1")).session_id != "s"
    assert store.get_or_create_session(_slack("T2")).session_id == "s"


@pytest.mark.parametrize("moved", [False, True])
def test_a_slack_row_with_a_text_origin_does_not_stop_the_reconcile(open_store, unread, caplog, moved):
    """The row stays as it is, with one line in the log, and the other chats get their rows."""
    slack, chat, now = MOVES["slack workspace"][0], "agent:main:telegram:dm:1", datetime.now()
    rows = {slack: {**_row(slack, _slack(), "s", now, yolo=False), "origin": "legacy"},
            chat: _row(chat, _source("1"), "t", now, reasoning_override={"effort": "high"})}
    _seed_rows(open_store(), {slack: _row(slack, _slack(), "s", now)} if moved else {}, rows)
    store = open_store()
    recover = unread(store)
    _routes(store)
    if moved:
        slack = store.get_or_create_session(_slack("T1")).session_key
    recover()
    assert _routes(store) == {slack: "s", chat: "t"}
    assert store._entries[chat].reasoning_override == {"effort": "high"}
    assert store._entries[slack].yolo is False
    assert len([record for record in caplog.records if "is no object" in record.getMessage()]) == 1
    store.flush()
    assert _rows(store) == {slack: "s", chat: "t"}
