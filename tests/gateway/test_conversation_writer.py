"""The gateway keeps ``conversations.db`` in step with its routing index (ontology D3-08).

A chat keeps one conversation id whatever happens to its route: /new, a compression, a new key, a restart.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionEntry, SessionSource, SessionStore
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import conversations
from hermes_cli.config_backend import ConfigBackendUnavailable

ROOM = "!room:example.org"
ALICE, BOB = "@alice:example.org", "@bob:example.org"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = rec.isolate(tmp_path, monkeypatch)
    rec.switch(path, conversations="shadow")
    return path


def _open(home, config=None) -> SessionStore:
    return SessionStore(home / "sessions", config or GatewayConfig())


def _settled(store: SessionStore) -> SessionStore:
    assert store._conversations.drain(30)
    return store


def _id(store: SessionStore, key: str, profile="default") -> str | None:
    _settled(store)
    return conversations.of_key(key, profile=profile)


def _rows(sql: str, *args) -> list[tuple]:
    conn = sqlite3.connect(conversations.conversations_db_path())
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _discord(chat="C1", chat_type="group", user="U1", **fields) -> SessionSource:
    return SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type=chat_type, user_id=user, **fields)


def _matrix(chat_type, user=ALICE) -> SessionSource:
    return SessionSource(platform=Platform.MATRIX, chat_id=ROOM, chat_type=chat_type, user_id=user)


def _matrix_config(per_user: bool) -> GatewayConfig:
    return GatewayConfig(platforms={Platform.MATRIX: PlatformConfig(
        enabled=True, token="t", extra={"group_sessions_per_user": per_user})})


def _entry(key: str, session_id: str, source: SessionSource, age_h=0) -> SessionEntry:
    at = datetime.now() - timedelta(hours=age_h)
    return SessionEntry(session_key=key, session_id=session_id, created_at=at, updated_at=at, origin=source,
                        platform=source.platform, chat_type=source.chat_type)


def _seed_routes(home, *entries: SessionEntry) -> None:
    """Routes on disk as an older release left them, past the write guard."""
    store = _open(home)
    store.sessions_dir.mkdir(exist_ok=True)
    raw_holder(store.persistence)._execute_write(lambda conn: conn.executemany(
        "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES (?, ?, ?, 0)",
        [(store._routing_scope(), e.session_key, json.dumps(e.to_dict())) for e in entries]))
    for entry in entries:
        seed_session(store.persistence, entry.session_id, entry.platform.value)


# --- the session changes, the route stays ----------------------------------------------------------

def _new(store, key, sid):
    return store.reset_session(key).session_id


def _resume(store, key, sid):
    seed_session(store.persistence, "resumed", "discord")
    return store.switch_session(key, "resumed").session_id


def _compress(store, key, sid):
    assert store.adopt_compression_child(key, sid, "child")
    return "child"


def _advance(store, key, sid):
    return store.advance_compression_session(key, sid, "child").session_id


def _reroute(store, key, sid):
    store._publish_transcript_reroute(sid, "child")
    return "child"


def _publish(store, key, sid):
    store.publish_external_route(_entry(key, "external", _discord()))
    return "external"


@pytest.mark.parametrize("change", [_new, _resume, _compress, _advance, _reroute, _publish])
def test_a_new_session_keeps_the_conversation_and_a_restart_finds_it(home, change):
    store = _open(home)
    first = store.get_or_create_session(_discord())
    key, before = first.session_key, first.session_id
    cid = _id(store, key)
    assert cid and conversations.get(cid).current_session_id == before

    after = change(store, key, before)

    assert _id(store, key) == cid
    assert after != before and conversations.get(cid).current_session_id == after
    assert conversations.of_session(before) == conversations.of_session(after) == cid
    store._save_index()
    store.close_all_db_handles()
    assert _id(_loaded(_open(home)), key) == cid


def _loaded(store: SessionStore) -> SessionStore:
    store._ensure_loaded()
    return store


def test_a_restart_that_repoints_a_stale_route_records_the_new_session(home):
    store = _open(home)
    first = store.get_or_create_session(_discord())
    cid = _id(store, first.session_key)
    store.persistence.sessions.end(first.session_id, "compression")
    seed_session(store.persistence, "tip", "discord", parent_session_id=first.session_id)
    store._record_gateway_session_peer("tip", first.session_key, _discord())
    store.close_all_db_handles()

    again = _loaded(_open(home))

    assert again.peek_session_id(first.session_key) == "tip"
    assert _id(again, first.session_key) == cid
    assert conversations.get(cid).current_session_id == "tip"


def test_an_api_conversation_has_a_row(owner, monkeypatch):
    from gateway.session_api import bind_api_session
    from hermes_cli import record_switch

    monkeypatch.setattr(record_switch, "mode", lambda name: "on" if name == "conversations" else "off")
    bind_api_session(owner, "api-stable")
    store = _settled(owner.runner.session_store)
    route = owner.sessions["api-stable"].route
    assert conversations.of_session("api-stable") == conversations.of_key(route, profile="default") is not None
    assert store.peek_session_id(route) == "api-stable"


# --- the key changes ----------------------------------------------------------------------------------

def test_a_matrix_room_keeps_its_conversation_when_its_shape_changes(home):
    store = _open(home, _matrix_config(False))
    dm = store.get_or_create_session(_matrix("dm"))
    cid = _id(store, dm.session_key)
    group = store.get_or_create_session(_matrix("group"))
    assert group.session_key != dm.session_key
    assert _id(store, group.session_key) == cid and _id(store, dm.session_key) is None
    assert store.get_or_create_session(_matrix("dm")).session_key == dm.session_key
    assert _id(store, dm.session_key) == cid
    assert _rows("SELECT count(*) FROM conversations") == [(1,)]


def test_two_routes_that_fold_at_load_lead_to_the_surviving_conversation(home):
    """The room becomes one shared conversation: the newest member's session is the one that goes on."""
    store = _open(home, _matrix_config(True))
    old, new = (store.get_or_create_session(_matrix("group", user)) for user in (ALICE, BOB))
    loser, survivor = _id(store, old.session_key), _id(store, new.session_key)
    assert None not in (loser, survivor) and loser != survivor
    store.close_all_db_handles()

    folded = _loaded(_open(home, _matrix_config(False)))

    (route,) = folded.snapshot_entries()
    assert (route.session_key, route.session_id) == (f"agent:main:matrix:group:{ROOM}", new.session_id)
    assert _id(folded, route.session_key) == survivor
    assert conversations.get(loser).conversation_id == conversations.get(survivor).conversation_id == survivor
    assert conversations.of_session(old.session_id) == survivor


@pytest.mark.parametrize("newest", ["thread", "group"])
def test_a_discord_type_merge_keeps_the_conversation_of_the_route_that_survives(home, newest):
    keys = {"thread": "agent:main:discord:thread:T1:T1", "group": "agent:main:discord:group:T1:U1"}
    _seed_routes(home, *(
        _entry(key, f"s-{kind}", _discord("T1", kind, thread_id="T1" if kind == "thread" else None),
               age_h=0 if kind == newest else 5) for kind, key in keys.items()))
    store = _loaded(_open(home))
    ids = {kind: _id(store, key) for kind, key in keys.items()}
    assert None not in ids.values() and len(set(ids.values())) == 2

    assert store.migrate_discord_session_keys({"T1": "thread"}) == 1

    assert _id(store, keys["thread"]) == ids[newest]
    assert {conversations.get(cid).conversation_id for cid in ids.values()} == {ids[newest]}
    assert conversations.get(ids[newest]).current_session_id == f"s-{newest}"


def test_a_slack_route_that_gains_its_workspace_keeps_its_conversation(home):
    store = _open(home)
    plain = SessionSource(platform=Platform.SLACK, chat_id="D1", chat_type="dm", user_id="U1")
    before = store.get_or_create_session(plain)
    old_key, session = before.session_key, before.session_id
    cid = _id(store, old_key)
    after = store.get_or_create_session(SessionSource(
        platform=Platform.SLACK, chat_id="D1", chat_type="dm", user_id="U1", scope_id="T9"))
    assert after.session_id == session and after.session_key != old_key
    assert _id(store, after.session_key) == cid
    assert conversations.get(cid).scope_id == "T9"


def _cli(session, profile):
    source = SessionSource(platform=Platform.LOCAL, chat_id="cli", chat_type="dm")
    return conversations.upsert(source, profile=profile, session_key=None, session_id=session)


def test_a_profile_rename_moves_every_conversation_of_the_profile(home):
    store = _open(home, GatewayConfig(multiplex_profiles=True))
    route = store.get_or_create_session(_discord(profile="old"))
    other = store.get_or_create_session(_discord(profile="bystander"))
    assert route.session_key.startswith("agent:old:")
    cid = _id(store, route.session_key, "old")
    terminal = _cli("cli-1", "old")
    # A deleted profile once had the new name, and this chat.
    leftover = conversations.upsert(_discord(), profile="new", session_id="gone",
                                    session_key=route.session_key.replace(":old:", ":new:"))

    assert store.rekey_profile_routing("old", "new") == 1

    key = route.session_key.replace(":old:", ":new:")
    assert _id(store, key, "new") == cid
    row = conversations.get(cid)
    assert (row.profile, row.current_session_id) == ("new", route.session_id)
    assert conversations.get(leftover).conversation_id == cid
    assert _cli("cli-1", "new") == terminal
    assert conversations.live("old") == []
    assert _id(store, other.session_key, "bystander")


@pytest.mark.parametrize("multiplex", [True, False], ids=["one gateway for all", "its own gateway"])
def test_a_profile_renamed_while_the_gateway_is_down_keeps_its_conversations(home, monkeypatch, multiplex):
    from hermes_cli.profile_identity import _migrate_profile_identity

    def gateway(name):
        if not multiplex:
            monkeypatch.setenv("HERMES_HOME", str(home / "profiles" / name))
        return _open(home if multiplex else home / "profiles" / name,
                     GatewayConfig(multiplex_profiles=multiplex, write_sessions_json=False))

    old, new = home / "profiles" / "old", home / "profiles" / "new"
    old.mkdir(parents=True)
    (old / "config.yaml").write_text("{}\n", encoding="utf-8")
    store = gateway("old")
    key = store.get_or_create_session(_discord(profile="old" if multiplex else None)).session_key
    cid = _id(store, key, "old")
    assert cid
    store.close_all_db_handles()

    old.rename(new)
    assert _migrate_profile_identity("old", "new", live_mux=False)
    store = gateway("new")
    if not multiplex:  # the index names its sessions directory, which moved
        store.get_or_create_session(_discord())

    assert _id(_loaded(store), key.replace(":old:", ":new:"), "new") == cid
    assert conversations.live("old") == []


def test_a_standalone_profile_gateway_writes_under_its_own_name(home, monkeypatch):
    profile = home / "profiles" / "work"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    store = _open(profile)
    key = store.get_or_create_session(_discord()).session_key
    assert key.startswith("agent:main:")
    assert conversations.conversations_db_path().parent.parent == home
    assert _id(store, key, "work") and _id(store, key, "default") is None


# --- backfill, switch, failures ----------------------------------------------------------------------

def test_two_live_routes_of_one_chat_never_lead_to_each_others_conversation(home, caplog):
    """Both routes name one address: the last used one has it. The other has a conversation without an address
    until a fold, so a lookup of its session never answers with the newer route's conversation."""
    older = _entry("agent:main:discord:dm:C1", "s-older", _discord(chat_type="dm"), age_h=5)
    newer = _entry("agent:main:discord:thread:C1:C1", "s-newer", _discord(chat_type="thread", thread_id="C1"))
    _seed_routes(home, older, newer, _entry("agent:main:discord:dm:C2", "s2", _discord("C2", "dm")))
    with caplog.at_level("WARNING"):
        store = _loaded(_open(home))
        cid, other = _id(store, newer.session_key), _id(store, older.session_key)
    assert None not in (cid, other) and cid != other
    assert (conversations.of_session("s-newer"), conversations.of_session("s-older")) == (cid, other)
    assert conversations.get(other).current_session_id == "s-older"
    assert (conversations.get(cid).chat_id, conversations.get(other).chat_id) == ("C1", "")
    assert any("name one chat" in record.message for record in caplog.records)

    # The fold makes them one, and both ids and both sessions lead to it.
    with store._lock:
        kept = store._entries.pop(older.session_key)
        store._conversation_moved(newer.session_key, [(older.session_key, kept),
                                                      (newer.session_key, store._entries[newer.session_key])])
    store._routes_saved()
    assert _id(store, newer.session_key) == cid
    assert conversations.get(other).conversation_id == conversations.of_session("s-older") == cid


def test_off_writes_nothing_and_switching_on_needs_no_restart(home):
    rec.switch(home, conversations="off")
    store = _open(home, _matrix_config(False))
    first = store.get_or_create_session(_matrix("dm"))
    group = store.get_or_create_session(_matrix("group"))
    quiet = store.get_or_create_session(_discord())
    assert first.session_id == group.session_id
    store.reset_session(group.session_key)
    _settled(store)
    assert not conversations.conversations_db_path().exists()

    rec.switch(home, conversations="shadow")
    store.update_session(group.session_key)

    assert _id(store, group.session_key) and _id(store, quiet.session_key), "only the saved route was written"
    # The undo: off, and the file moved aside. Switched on again, a new file gets every route.
    path = conversations.conversations_db_path()
    path.rename(path.with_suffix(".aside"))
    store.update_session(group.session_key)
    assert _id(store, group.session_key) and _id(store, quiet.session_key)


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_a_thread_that_cannot_start_never_reaches_the_save(home, monkeypatch, caplog, mode):
    rec.switch(home, conversations=mode)
    store = _open(home, _matrix_config(False))
    real, refused = threading.Thread.start, []

    def start(thread):
        if thread.name == "conversation-writer":
            refused.append(thread)
            raise RuntimeError("can't start new thread")
        real(thread)
    monkeypatch.setattr(threading.Thread, "start", start)
    with caplog.at_level("WARNING"):
        dm = store.get_or_create_session(_matrix("dm"))
        group = store.get_or_create_session(_matrix("group"))
        fresh = store.reset_session(group.session_key)
    assert store.peek_session_id(group.session_key) == fresh.session_id != dm.session_id
    assert bool(refused) is (mode == "shadow"), "off starts no thread"
    assert store._conversations.drain(0), "nothing is running, so nothing may wait for it"
    assert len([r for r in caplog.records if "can't start new thread" in r.message]) == (mode == "shadow")

    monkeypatch.setattr(threading.Thread, "start", real)
    store.update_session(group.session_key)
    _settled(store)
    assert conversations.conversations_db_path().exists() is (mode == "shadow")
    if mode == "shadow":
        assert conversations.get(_id(store, group.session_key)).current_session_id == fresh.session_id


@pytest.mark.parametrize("error", [RuntimeError("boom"), ConfigBackendUnavailable("config plane is down")])
def test_a_switch_that_cannot_be_read_never_reaches_the_save(home, monkeypatch, error):
    """The config backend reports its outage as a SystemExit, which would end the caller's turn."""
    from hermes_cli import kanban_db

    def fail(_path):
        raise error
    monkeypatch.setattr(kanban_db, "_board_home_config_raw", fail)
    store = _open(home)
    key = store.get_or_create_session(_discord()).session_key
    assert store.reset_session(key).session_id == store.peek_session_id(key)
    assert not conversations.conversations_db_path().exists()


def test_off_queues_nothing(home):
    rec.switch(home, conversations="off")
    store = _open(home, _matrix_config(False))
    store.get_or_create_session(_matrix("dm"))
    store.get_or_create_session(_matrix("group"))
    writer = store._conversations
    assert (writer._thread, writer._waiting, writer._due) == (None, [], False)


def test_a_store_from_a_newer_release_is_left_alone_with_one_warning(home, caplog):
    path = conversations.conversations_db_path()
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    for statement in (*conversations._SCHEMA, "PRAGMA user_version = 9999"):
        conn.execute(statement)
    conn.commit()
    conn.close()
    before = path.read_bytes()
    with caplog.at_level("WARNING"):
        store = _open(home)
        key = store.get_or_create_session(_discord()).session_key
        for _ in range(3):
            _settled(store)
            fresh = store.reset_session(key)
        _settled(store)
    assert store.peek_session_id(key) == fresh.session_id
    assert path.read_bytes() == before
    assert len([r for r in caplog.records if "9999" in r.message]) == 1
    with pytest.raises(conversations.ConversationStoreUnavailable):  # not "no such conversation"
        conversations.of_session("s1")


def test_a_failed_write_is_logged_and_the_next_save_repairs_it(home, monkeypatch, caplog):
    store = _open(home, _matrix_config(False))
    dm = store.get_or_create_session(_matrix("dm"))
    cid = _id(store, dm.session_key)
    working = conversations._write

    def refuse(**_kwargs):
        raise conversations.ConversationStoreUnavailable("disk full")
    monkeypatch.setattr(conversations, "_write", refuse)
    with caplog.at_level("WARNING"):
        group = store.get_or_create_session(_matrix("group"))  # a new key, and then a new session
        fresh = store.reset_session(group.session_key)
        _settled(store)
    assert any("disk full" in record.message for record in caplog.records)

    monkeypatch.setattr(conversations, "_write", working)
    store.update_session(group.session_key)

    assert _id(store, group.session_key) == cid
    assert conversations.get(cid).current_session_id == fresh.session_id


def test_a_key_change_whose_move_was_never_written_keeps_the_id(home):
    """The gateway died between the save of the new key and the write to the conversation store."""
    store = _open(home, _matrix_config(False))
    dm = store.get_or_create_session(_matrix("dm"))
    cid = _id(store, dm.session_key)
    rec.switch(home, conversations="off")
    group = store.get_or_create_session(_matrix("group"))
    _settled(store).close_all_db_handles()
    rec.switch(home, conversations="on")
    assert _id(_loaded(_open(home, _matrix_config(False))), group.session_key) == cid


def test_routes_another_process_changed_while_off_have_rows_after_a_reload(home):
    """This process cannot see them before: it does not route by them either. So the check of the live step
    runs after a restart."""
    mine = _open(home)
    changed, quiet = (mine.get_or_create_session(_discord(chat)) for chat in ("A", "B"))
    cid = _id(mine, changed.session_key)
    rec.switch(home, conversations="off")
    other = _loaded(_open(home))
    fresh = other.reset_session(changed.session_key)
    added = other.get_or_create_session(_discord("C"))
    other.close_all_db_handles()
    rec.switch(home, conversations="shadow")

    reloaded = _loaded(_open(home))

    assert _id(reloaded, changed.session_key) == cid
    assert conversations.get(cid).current_session_id == fresh.session_id
    assert {row.session_key for row in conversations.live()} == {
        changed.session_key, quiet.session_key, added.session_key}


def test_a_rename_made_while_the_switch_was_off_leaves_no_record(home):
    """Off is complete: it writes nothing beside the store either. The renamed chats start with an id of their own."""
    config = GatewayConfig(multiplex_profiles=True)
    store = _open(home, config)
    routes = [store.get_or_create_session(_discord(chat, profile="old")) for chat in ("A", "B")]
    ids = [_id(store, route.session_key, "old") for route in routes]
    store.close_all_db_handles()
    rec.switch(home, conversations="off")
    other = _loaded(_open(home, config))
    assert other.rekey_profile_routing("old", "new") == 2
    other.close_all_db_handles()
    assert not conversations.renames_path().exists()
    rec.switch(home, conversations="shadow")

    store = _loaded(_open(home, config))

    now = [_id(store, route.session_key.replace(":old:", ":new:"), "new") for route in routes]
    assert None not in now and not set(now) & set(ids)
    assert [conversations.get(cid).current_session_id for cid in ids] == ["", ""]


def test_a_copy_of_a_profile_that_still_exists_never_takes_its_conversations(home):
    (home / "profiles" / "work").mkdir(parents=True)
    (home / "profiles" / "work" / "config.yaml").write_text("{}\n", encoding="utf-8")
    theirs = conversations.upsert(_discord(), profile="work", session_id="s1", session_key="agent:work:discord:group:C1:U1")
    _seed_routes(home, _entry("agent:copy:discord:group:C1:U1", "s1", _discord(profile="copy")))
    mine = _id(_loaded(_open(home, GatewayConfig(multiplex_profiles=True))), "agent:copy:discord:group:C1:U1", "copy")
    assert mine not in (None, theirs)
    assert conversations.get(theirs).profile == "work"


def test_an_empty_file_left_by_a_crash_becomes_the_store(home):
    path = conversations.conversations_db_path()
    path.parent.mkdir()
    path.touch(mode=0o600)
    store = _open(home)
    assert _id(store, store.get_or_create_session(_discord()).session_key)


def test_a_slow_store_holds_up_neither_the_turn_nor_the_event_loop(home, monkeypatch):
    store = _open(home)
    entered, release, seen = threading.Event(), threading.Event(), []
    real = conversations.upsert

    def slow(*args, **kwargs):
        seen.append(threading.current_thread().name)
        entered.set()
        assert release.wait(30)
        return real(*args, **kwargs)
    monkeypatch.setattr(conversations, "upsert", slow)
    try:
        first = store.get_or_create_session(_discord())
        assert entered.wait(30)
        assert store._lock.acquire(timeout=5), "the write holds the index lock"
        store._lock.release()

        async def on_the_loop():
            store.publish_external_route(_entry(first.session_key, "external", _discord()))
        asyncio.run(on_the_loop())
        assert store.reset_session(first.session_key).session_id
    finally:
        release.set()
    _settled(store)
    assert set(seen) == {"conversation-writer"}


def test_a_route_that_its_save_has_not_accepted_gets_no_row(home):
    store = _open(home)
    store.get_or_create_session(_discord())
    _settled(store)
    with store._lock:
        store._entries["agent:main:discord:group:C9:U1"] = _entry("agent:main:discord:group:C9:U1", "s9", _discord("C9"))
    store._routes_saved()
    assert _id(store, "agent:main:discord:group:C9:U1") is None


def test_a_restored_route_keeps_the_receiving_bot(home):
    entry = _entry("agent:main:discord:dm:C1", "s1", _discord(chat_type="dm"))
    entry.transport_profile = "relay-bot"
    _seed_routes(home, entry)
    cid = _id(_loaded(_open(home)), entry.session_key)
    assert conversations.get(cid).transport_profile == "relay-bot"


# --- what a save took is never lost: the operator's ruling of 2026-12-27 -----------------------------

def _paused(store: SessionStore) -> threading.Event:
    """The writer takes no further look at the index until the event is set."""
    release, real = threading.Event(), store._conversations._sync

    def wait_then_sync():
        assert release.wait(30)
        real()
    store._conversations._sync = wait_then_sync
    return release


def test_a_session_replaced_before_the_writer_looks_still_leads_to_its_chat(home):
    """e63361f93d18, af9c877a21a5: only the last of the sessions between two looks had a row."""
    store = _open(home, _matrix_config(False))
    dm = store.get_or_create_session(_matrix("dm"))
    cid = _id(store, dm.session_key)
    release = _paused(store)
    ran = [dm.session_id, *(store.reset_session(dm.session_key).session_id for _ in range(2))]
    group = store.get_or_create_session(_matrix("group"))  # a new key in between
    ran += [store.reset_session(group.session_key).session_id for _ in range(2)]
    release.set()
    assert _id(store, group.session_key) == cid
    assert len(set(ran)) == 5 and [conversations.of_session(session) for session in ran] == [cid] * 5
    assert conversations.get(cid).current_session_id == ran[-1]


def test_the_session_a_restart_loaded_is_listed_when_it_is_replaced_at_once(home):
    entry = _entry("agent:main:discord:dm:C1", "loaded", _discord(chat_type="dm"))
    _seed_routes(home, entry)
    store = _open(home)
    release = _paused(store)
    store.reset_session(entry.session_key)
    release.set()
    assert _id(store, entry.session_key) == conversations.of_session("loaded") is not None


def _slack(scope=None) -> SessionSource:
    return SessionSource(platform=Platform.SLACK, chat_id="D1", chat_type="dm", user_id="U1", scope_id=scope)


def test_a_store_that_is_locked_at_the_first_pass_loses_no_move(home, monkeypatch):
    """42d92acfff75: the move was off the queue before the store was found locked. Its address changes too, so
    nothing else leads the route back to its conversation."""
    store = _open(home)
    before = store.get_or_create_session(_slack())
    old_key, session, cid = before.session_key, before.session_id, _id(store, before.session_key)
    store.close_all_db_handles()

    monkeypatch.setattr(conversations, "_BUSY_TIMEOUT_S", 0.1)
    store = _open(home)
    other = sqlite3.connect(conversations.conversations_db_path(), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        after = store.get_or_create_session(_slack("T9"))
        fresh = store.reset_session(after.session_key)
        _settled(store)
    finally:
        other.close()
    monkeypatch.setattr(conversations, "_BUSY_TIMEOUT_S", 5.0)
    assert after.session_key != old_key
    store.update_session(after.session_key)
    assert _id(store, after.session_key) == cid
    assert conversations.of_session(session) == conversations.of_session(fresh.session_id) == cid
    assert _id(store, old_key) is None


def test_a_full_waiting_list_is_a_logged_gap_and_never_reaches_the_save(home, monkeypatch, caplog):
    from gateway import session_persistence

    monkeypatch.setattr(session_persistence, "_MAX_WAITING", 3)
    store = _open(home, _matrix_config(False))
    dm = store.get_or_create_session(_matrix("dm"))
    cid = _id(store, dm.session_key)
    release = _paused(store)
    with caplog.at_level("WARNING"):
        ran = [store.reset_session(dm.session_key).session_id for _ in range(3)]
        group = store.get_or_create_session(_matrix("group"))  # a move and a session: the two oldest go
        ran.append(store.reset_session(group.session_key).session_id)
        assert len(store._conversations._waiting) == 3
        release.set()
        assert _id(store, group.session_key) == cid, "a key change goes last"
    known = [conversations.of_session(session) for session in ran]
    assert known[-1] == cid and None in known
    assert conversations.get(cid).current_session_id == ran[-1]
    gaps = [r.getMessage() for r in caplog.records if "waiting" in r.message]
    assert len(gaps) == 2, gaps  # when it starts, and how many it was


def test_a_session_of_a_route_whose_save_is_still_running_waits_for_it(home, monkeypatch):
    """Another chat's save wakes the writer meanwhile: the new route has no row before its save landed."""
    store = _open(home)
    other = store.get_or_create_session(_discord("C2"))
    _settled(store)
    seen, real = [], store._persist_routing_data

    def slow(data, generation, **kwargs):
        if not seen:
            seen.append(None)
            store._conversations.kick()
            _settled(store)
            seen.append(conversations.live())
        return real(data, generation, **kwargs)
    monkeypatch.setattr(store, "_persist_routing_data", slow)
    route = store.get_or_create_session(_discord("C1"))
    assert [row.session_key for row in seen[1]] == [other.session_key]
    assert _id(store, route.session_key)


# --- a profile's rows move on a recorded rename only ---------------------------------------------------

def _profile(home, name):
    path = home / "profiles" / name
    path.mkdir(parents=True)
    (path / "config.yaml").write_text("{}\n", encoding="utf-8")
    return path


def test_a_name_that_was_used_again_and_deleted_keeps_its_own_history(home):
    """3fb15524ae8d: "no profile is called red" is not "every row of red is blue's"."""
    from hermes_cli.profile_identity import _record_profile_rename

    config = GatewayConfig(multiplex_profiles=True)
    red = _profile(home, "red")
    store = _open(home, config)
    first = store.get_or_create_session(_discord(profile="red"))
    cid = _id(store, first.session_key, "red")
    red.rename(home / "profiles" / "blue")
    _record_profile_rename(home / "profiles" / "blue", "red")
    store.rekey_profile_routing("red", "blue")
    again = _profile(home, "red")
    theirs = _id(store, store.get_or_create_session(_discord(profile="red")).session_key, "red")
    assert theirs not in (None, cid)
    store.purge_profile_routing("red")
    (again / "config.yaml").unlink()
    again.rmdir()
    store.close_all_db_handles()

    store = _settled(_loaded(_open(home, config)))

    assert (conversations.get(cid).profile, conversations.get(theirs).profile) == ("blue", "red")
    assert conversations.get(theirs).conversation_id == theirs


def test_a_clone_whose_source_was_deleted_gets_its_own_conversations(home):
    """c09a20992398: the same chats and sessions under another name, and the source is gone."""
    lanes = ("discord:group:C1:U1", "discord:group:C2:U1")
    theirs = [conversations.upsert(_discord(lane.split(":")[2]), profile="alpha", session_key=f"agent:alpha:{lane}",
                                   session_id=f"s{i}") for i, lane in enumerate(lanes)]
    _profile(home, "beta")
    _seed_routes(home, *(_entry(f"agent:beta:{lane}", f"s{i}", _discord(lane.split(":")[2], profile="beta"))
                         for i, lane in enumerate(lanes)))
    store = _loaded(_open(home, GatewayConfig(multiplex_profiles=True)))
    mine = [_id(store, f"agent:beta:{lane}", "beta") for lane in lanes]
    assert None not in mine and not set(mine) & set(theirs)
    assert [conversations.get(cid).profile for cid in theirs] == ["alpha", "alpha"]


def test_a_rename_is_followed_when_the_gateway_dies_before_it_is_written(home):
    config = GatewayConfig(multiplex_profiles=True)
    store = _open(home, config)
    route = store.get_or_create_session(_discord(profile="old"))
    cid = _id(store, route.session_key, "old")
    _paused(store)  # and never released
    store.rekey_profile_routing("old", "new")

    store = _loaded(_open(home, config))

    assert _id(store, route.session_key.replace(":old:", ":new:"), "new") == cid
    assert conversations.live("old") == []


@pytest.mark.parametrize("off_meanwhile", [False, True])
def test_a_rename_never_overtakes_the_sessions_of_the_old_name(home, off_meanwhile):
    """They wait on the list when the rename is recorded: written after it, they would found a second chat."""
    store = _open(home, GatewayConfig(multiplex_profiles=True))
    route = store.get_or_create_session(_discord(profile="old"))
    cid = _id(store, route.session_key, "old")
    release = _paused(store)
    late = store.reset_session(route.session_key)
    if off_meanwhile:
        rec.switch(home, conversations="off")
    store.rekey_profile_routing("old", "new")
    rec.switch(home, conversations="shadow")
    key = route.session_key.replace(":old:", ":new:")
    fresh = store.reset_session(key)
    release.set()
    assert _id(store, key, "new") == cid
    assert conversations.of_session(late.session_id) == conversations.of_session(fresh.session_id) == cid
    assert _rows("SELECT count(*) FROM conversations") == [(1,)]


def test_a_rename_writes_no_record_while_there_is_no_store(home):
    rec.switch(home, conversations="off")
    store = _open(home, GatewayConfig(multiplex_profiles=True))
    store.get_or_create_session(_discord(profile="old"))
    assert store.rekey_profile_routing("old", "new") == 1
    assert not list(home.glob("gateway/conversations*"))


def _renamed(old, new):
    return conversations.Rename(conversations.new_rename(old, new).rename_id, old, new, moved=True)


def _follow(rename):
    """What the writer of another gateway does with a rename it finds recorded."""
    return conversations.rename_profile(rename, f"agent:{rename.old}:", f"agent:{rename.new}:")


@pytest.mark.parametrize("shape_changes", [False, True])
def test_a_rename_that_another_gateway_follows_first_founds_no_second_chat(home, shape_changes):
    """4022f99f0212: the sessions that still wait here were written under the old name after the rows had left it."""
    config = _matrix_config(False)
    config.multiplex_profiles = True

    def source(kind):
        return SessionSource(platform=Platform.MATRIX, chat_id=ROOM, chat_type=kind, user_id=ALICE, profile="old")
    store = _open(home, config)
    route = store.get_or_create_session(source("dm"))
    cid = _id(store, route.session_key, "old")
    release = _paused(store)
    ran = [route.session_id, store.reset_session(route.session_key).session_id]
    if shape_changes:
        route = store.get_or_create_session(source("group"))
    ran.append(store.reset_session(route.session_key).session_id)
    store.rekey_profile_routing("old", "new")
    (recorded,) = conversations.recorded_renames()
    _follow(recorded)
    release.set()
    assert _id(store, route.session_key.replace(":old:", ":new:"), "new") == cid
    assert len(set(ran)) == 3 and [conversations.of_session(session) for session in ran] == [cid] * 3
    assert conversations.get(cid).current_session_id == ran[-1]
    assert _rows("SELECT count(*) FROM conversations") == [(1,)]


def test_a_session_that_is_being_written_while_its_profile_is_renamed_joins_the_chat(home, monkeypatch):
    """The same, with the write already on its way: the rename overtakes it between the list and the store."""
    store = _open(home, GatewayConfig(multiplex_profiles=True))
    route = store.get_or_create_session(_discord(profile="old"))
    cid = _id(store, route.session_key, "old")
    real, overtaken = conversations.upsert, []

    def upsert(*args, **kwargs):
        if not overtaken:
            overtaken.append(kwargs["session_id"])
            store.rekey_profile_routing("old", "new")
            _follow(conversations.recorded_renames()[0])
        return real(*args, **kwargs)
    monkeypatch.setattr(conversations, "upsert", upsert)
    late = store.reset_session(route.session_key)
    assert _id(store, route.session_key.replace(":old:", ":new:"), "new") == cid
    assert overtaken == [late.session_id]
    assert conversations.of_session(late.session_id) == conversations.of_session(late.session_id, profile="new") == cid
    assert conversations.live("old") == []


@pytest.mark.parametrize("purged", [True, False], ids=["its routes are gone", "its routes are live"])
@pytest.mark.parametrize("live", [False, True], ids=["no gateway", "live gateway"])
def test_a_repeated_identity_migration_moves_nothing_of_a_later_profile(home, monkeypatch, live, purged):
    """46bdb83154b0, 9430cc96a2bc, 048ad2eb03a5: ``migrate-identity red blue`` once more, after a second red had chats
    of its own. Neither their rows, nor a session that still waits for the writer, nor their routes move."""
    from types import SimpleNamespace

    from gateway.run_profile_reconcile import migrate_profile_identity_verb
    from hermes_cli import profile_identity, profiles

    config = GatewayConfig(multiplex_profiles=True, write_sessions_json=False)
    _profile(home, "red").rename(home / "profiles" / "blue")
    store = _open(home, config)
    monkeypatch.setattr(profiles, "_live_default_multiplexer", lambda: live)
    monkeypatch.setattr("gateway.control_socket.query_gateway_control", lambda _home, _verb, *, params, timeout:
                        migrate_profile_identity_verb(SimpleNamespace(session_store=store))(params))

    def migrate(again, release=None):
        nonlocal store
        if not live:
            store.close_all_db_handles()
        if again:
            assert profile_identity.migrate_profile_identity("red", "blue")
        else:
            assert profile_identity._migrate_profile_identity("red", "blue", live)
        if not live:
            store = _loaded(_open(home, config))
        if release:
            release.set()
        _settled(store)

    first = store.get_or_create_session(_discord("C1", profile="red"))
    cid = _id(store, first.session_key, "red")
    migrate(again=False)
    assert conversations.get(cid).profile == "blue"
    _profile(home, "red")
    second = store.get_or_create_session(_discord("C2", profile="red"))
    theirs = _id(store, second.session_key, "red")
    release = _paused(store) if live else None
    late = store.reset_session(second.session_key).session_id  # still waits when the repeat comes
    if purged:
        store.purge_profile_routing("red")

    migrate(again=True, release=release)

    assert (conversations.get(cid).profile, conversations.get(theirs).profile) == ("blue", "red")
    assert store.peek_session_id(second.session_key) == (None if purged else late)
    assert _id(store, second.session_key, "red") == conversations.of_session(late, profile="red") == theirs
    assert conversations.of_session(late, profile="blue") is None
    assert len(conversations.recorded_renames()) == 1


def test_a_repeat_finds_the_rename_that_it_repeats(home):
    """0b29161a4e05: blue has its name from another rename by now, and red is another profile. Only a rename whose
    own migration failed is still to be done."""
    from hermes_cli.profile_identity import _migrate_profile_identity

    first = _keyed("C1", "s1", "red")
    _profile(home, "red")
    for old, new in (("red", "blue"), ("blue", "green"), ("green", "blue")):
        (home / "profiles" / old).rename(home / "profiles" / new)
        assert _migrate_profile_identity(old, new, live_mux=False)
    _settled(_loaded(_open(home))).close_all_db_handles()
    later = _keyed("C2", "s2", "red")
    red = _profile(home, "red")
    assert _migrate_profile_identity("red", "blue", live_mux=False, retry=True)
    store = _open(home)
    store.get_or_create_session(_discord("C9"))
    _settled(store)
    assert [conversations.get(cid).profile for cid in (first, later)] == ["blue", "red"]
    assert len(conversations.recorded_renames()) == 3

    # blue is deleted, and the later red takes the name. That fails half-way, and the repeat finishes it.
    made = conversations.new_rename("red", "blue")
    blue = home / "profiles" / "blue"
    shutil.rmtree(blue)
    red.rename(blue)
    conversations.record_rename(made, blue)
    store.reset_session("agent:main:discord:group:C9:U1")
    _settled(store)
    assert conversations.get(later).profile == "red", "its routes have not moved yet"
    store.close_all_db_handles()
    assert _migrate_profile_identity("red", "blue", live_mux=False, retry=True)
    assert conversations.last_rename("red", "blue") == conversations.recorded_renames()[-1]
    assert conversations.last_rename("red", "blue").rename_id == made.rename_id
    _settled(_loaded(_open(home)))
    assert conversations.get(later).profile == "blue"


def test_a_late_write_is_told_from_a_new_profile_with_the_same_chat(home):
    """14b36dc809c9: both rows have the old key. The session says whose it is."""
    rename = _renamed("red", "blue")
    cid = conversations.upsert(_discord(), profile="red", session_key="agent:red:C1", session_id="s1")
    _follow(rename)
    theirs = conversations.upsert(_discord(), profile="red", session_key="agent:red:C1", session_id="s9")
    assert conversations.rename_profile(rename, "agent:red:", "agent:blue:", {"agent:red:C1": "s1"}) == []
    assert (conversations.get(theirs).profile, conversations.get(theirs).conversation_id) == ("red", theirs)
    assert conversations.rename_profile(rename, "agent:red:", "agent:blue:", {"agent:red:C1": "s9"}) == [(theirs, cid)]


def test_a_damaged_record_is_left_out_and_never_read_as_another_rename(home):
    """d99aeac9b27b: with the bad byte replaced, the id would be a new one and the rename would be followed again."""
    cid = conversations.upsert(_discord(), profile="red", session_key="agent:red:discord:group:C1:U1", session_id="s1")
    rename = _renamed("red", "blue")
    conversations.record_rename(rename)
    _settled(_loaded(_open(home, GatewayConfig(multiplex_profiles=True)))).close_all_db_handles()
    store = _open(home)
    store.get_or_create_session(_discord("C9"))
    _settled(store).close_all_db_handles()
    assert conversations.get(cid).profile == "blue"
    theirs = _keyed("C2", "s2", "red")
    data = conversations.renames_path().read_bytes()
    at = data.index(rename.rename_id.encode()) + 6
    other = _renamed("grey", "white")
    conversations.renames_path().write_bytes(data[:at] + b"\xff" + data[at + 1:])
    conversations.record_rename(other)
    store = _open(home)
    store.reset_session(store.get_or_create_session(_discord("C9")).session_key)
    _settled(store)
    assert conversations.recorded_renames() == [other]
    assert conversations.get(theirs).profile == "red"


# --- a route that goes, and routes that change before the first save ---------------------------------

def test_a_topic_whose_session_was_handed_on_no_longer_runs_it(home, tmp_path):
    """ac716e8006c5: only topic 702 routes to the session, so it leads there. 701 keeps its own conversation."""
    from unittest.mock import AsyncMock

    from gateway.session import build_session_key
    from tests.gateway.test_telegram_topic_handoff_move import _handoff, _make_source, _real_runner

    runner, store, _db = _real_runner(tmp_path)
    runner.adapters[Platform.TELEGRAM].create_handoff_thread = AsyncMock(side_effect=["701", "702"])
    keys = [build_session_key(_make_source(thread_id=topic)) for topic in ("701", "702")]
    assert asyncio.run(_handoff(runner)) is None
    left = _id(store, keys[0])
    assert conversations.of_session("cli-a") == left

    assert asyncio.run(_handoff(runner)) is None

    assert [store.peek_session_id(key) for key in keys] == [None, "cli-a"]
    now = _id(store, keys[1])
    assert conversations.of_session("cli-a") == now != left
    assert conversations.get(left).current_session_id == ""
    fresh = store.get_or_create_session(_make_source(thread_id="701"))
    assert _id(store, keys[0]) == left == conversations.of_session(fresh.session_id)


def test_a_chat_whose_session_was_deleted_no_longer_runs_it(home):
    """1b05c0d3cb3d: the delete drops the route from the index without a save, and nothing else happens here."""
    store = _open(home)
    route = store.get_or_create_session(_discord())
    cid = _id(store, route.session_key)
    store.retire_runtime_sessions([route.session_id])
    assert _id(store, route.session_key) == cid
    assert conversations.get(cid).current_session_id == ""


def test_a_route_that_takes_the_address_of_one_that_is_gone_stays_a_chat_of_its_own(home):
    """65aa7d5f3716: that the holder's route is gone does not say that the two were folded."""
    dm = _entry("agent:main:discord:dm:C1", "s-dm", _discord(chat_type="dm", user="U2"), age_h=5)
    thread = _entry("agent:main:discord:thread:C1:C1", "s-thread", _discord(chat_type="thread", thread_id="C1"))
    _seed_routes(home, dm, thread)
    store = _loaded(_open(home))
    ids = [_id(store, entry.session_key) for entry in (dm, thread)]
    assert [conversations.get(cid).chat_id for cid in ids] == ["", "C1"]
    assert store.release_route(thread.session_key, "s-thread")
    _settled(store)
    fresh = store.reset_session(dm.session_key)
    _settled(store)
    assert [conversations.get(cid).conversation_id for cid in ids] == ids
    assert [conversations.get(cid).chat_id for cid in ids] == ["C1", ""]
    assert [conversations.of_session(session) for session in (fresh.session_id, "s-thread")] == ids


def test_routes_that_fold_before_the_first_backfill_keep_their_sessions(home):
    """2e590b4b0056: there is no row yet when they fold, and the fold is all that still names the older session."""
    rec.switch(home, conversations="off")
    store = _open(home, _matrix_config(True))
    old, new = (store.get_or_create_session(_matrix("group", user)) for user in (ALICE, BOB))
    store.close_all_db_handles()
    rec.switch(home, conversations="shadow")

    folded = _loaded(_open(home, _matrix_config(False)))

    (route,) = folded.snapshot_entries()
    cid = _id(folded, route.session_key)
    assert conversations.of_session(old.session_id) == conversations.of_session(new.session_id) == cid is not None
    assert conversations.get(cid).current_session_id == new.session_id
    assert _rows("SELECT count(*) FROM conversations") == [(1,)]


def test_a_route_repointed_before_the_first_backfill_keeps_its_session(home):
    rec.switch(home, conversations="off")
    store = _open(home)
    first = store.get_or_create_session(_discord())
    store.persistence.sessions.end(first.session_id, "compression")
    seed_session(store.persistence, "tip", "discord", parent_session_id=first.session_id)
    store._record_gateway_session_peer("tip", first.session_key, _discord())
    store.close_all_db_handles()
    rec.switch(home, conversations="shadow")
    again = _loaded(_open(home))
    cid = _id(again, first.session_key)
    assert conversations.of_session(first.session_id) == conversations.of_session("tip") == cid is not None
    assert conversations.get(cid).current_session_id == "tip"


# --- the store: review findings on D3-01 (hermes-agent PR 1626) -------------------------------------

def test_a_merged_row_never_hands_out_a_survivor_of_another_profile(home):
    """51610b817ffe: the survivor moved on; its merged row, left behind, still named it."""
    alias, survivor = _cli("s1", "old"), _cli("s2", "old")
    conversations.merge(alias, survivor)
    conversations.rekey(survivor, None, profile="new")
    with conversations._write() as conn:
        conn.execute("UPDATE conversations SET profile = 'old' WHERE conversation_id = ?", (alias,))
    assert _cli("s1", "old") != survivor


def test_a_profile_move_takes_the_merged_rows_along(home):
    """373159e47ab2: the renamed profile still finds its merged chat by session."""
    alias, survivor = _cli("s1", "old"), _cli("s2", "old")
    conversations.merge(alias, survivor)
    conversations.upsert(_discord(), profile="old", session_key="k", session_id="s1")  # the index names another chat
    conversations.rekey(survivor, None, profile="new")
    assert _rows("SELECT profile FROM conversations WHERE conversation_id = ?", alias) == [("new",)]
    assert _cli("s1", "new") == survivor


def test_a_keyless_move_sees_a_keyed_chat_that_holds_its_session(home):
    """08f524bd5d99: in the new profile the session already leads to a chat with a key."""
    moving = _cli("s1", "old")
    conversations.upsert(_discord(), profile="old", session_key="k", session_id="s1")
    there = conversations.upsert(_discord(), profile="new", session_key="k", session_id="s1")
    with pytest.raises(conversations.ConversationConflict) as refused:
        conversations.rekey(moving, None, profile="new")
    assert (refused.value.conversation_id, refused.value.holder_id) == (moving, there)
    assert conversations.get(moving).profile == "old"


# --- the store: one session, several chats --------------------------------------------------------------

def _keyed(chat, session, profile="default"):
    return conversations.upsert(_discord(chat), profile=profile, session_key=f"k-{chat}", session_id=session)


def test_a_session_that_several_chats_ran_is_never_guessed(home):
    first, second = _keyed("C1", "s1"), _keyed("C2", "s1")
    with pytest.raises(conversations.ConversationConflict) as unknown:
        conversations.of_session("s1")
    assert {unknown.value.conversation_id, unknown.value.holder_id} == {first, second}
    _keyed("C2", "s2")
    assert conversations.of_session("s1") == first, "only one of them still runs it"
    _keyed("C1", "s3")
    with pytest.raises(conversations.ConversationConflict):
        conversations.of_session("s1")
    conversations.merge(first, second)
    assert conversations.of_session("s1") == second


def test_a_rename_keeps_two_chats_that_share_a_session_apart(home):
    ids = [_keyed("C1", "s1", "old"), _keyed("C2", "s1", "old"), _cli("s1", "old")]
    assert conversations.rename_profile(_renamed("old", "new"), "agent:old:", "agent:new:") == []
    assert [conversations.get(cid).conversation_id for cid in ids] == ids
    assert {conversations.get(cid).profile for cid in ids} == {"new"}


def test_a_session_without_a_key_that_gains_a_route_is_one_conversation(home):
    """The same platform and session: the chat got a key. A chat of another platform that resumes it is another."""
    def keyless(session):
        return conversations.upsert(_discord("X"), profile="default", session_key=None, session_id=session)
    first = keyless("solo")
    assert _keyed("X", "solo") == first == keyless("solo")
    assert conversations.get(first).session_key == "k-X"

    second = keyless("later")  # and the route exists already
    assert second != first and _keyed("X", "later") == first
    assert conversations.get(second).conversation_id == conversations.of_session("later") == first

    terminal = _cli("tty", "default")
    assert _keyed("X", "tty") == first
    assert conversations.get(terminal).conversation_id == terminal


def test_a_rename_merges_only_a_chat_with_the_same_key_or_address(home):
    """0bf93c9e7174: a deleted profile's chat C2 once ran s1 too. That does not make it the renamed profile's C1."""
    moving, other = _keyed("C1", "s1", "old"), _keyed("C2", "s1", "new")
    assert conversations.rename_profile(_renamed("old", "new"), "agent:old:", "agent:new:") == []
    assert [conversations.get(cid).conversation_id for cid in (moving, other)] == [moving, other]
    assert [conversations.get(cid).chat_id for cid in (moving, other)] == ["C1", "C2"]
    # A terminal chat has no key: its session is what it is known by, so there the same session is the same chat.
    first, second = _cli("tty", "newer"), _cli("tty", "new")
    assert conversations.rename_profile(_renamed("new", "newer"), "agent:new:", "agent:newer:") == [(first, second)]


def test_a_session_of_two_profiles_whose_chats_were_merged_leads_to_the_survivor(home):
    """208f05358f7b: it is listed once per profile, and both lines name one conversation."""
    first, second = _keyed("C1", "s1", "a"), _keyed("C1", "s1", "b")
    conversations.merge(first, second)
    assert conversations.of_session("s1") == second
    assert conversations.of_session("s1", profile="a") == conversations.of_session("s1", profile="b") == second


# The two tables of the release before this one (hermes-agent PR 1626), whose session belongs to one chat.
_VERSION_0 = """
CREATE TABLE conversations (
  conversation_id TEXT PRIMARY KEY, profile TEXT NOT NULL, session_key TEXT, platform TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '', chat_id TEXT NOT NULL DEFAULT '', thread_id TEXT NOT NULL DEFAULT '',
  participant_id TEXT NOT NULL DEFAULT '', participant_alt_id TEXT, chat_type TEXT, transport_profile TEXT,
  current_session_id TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('live','dead')), merged_into TEXT,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE (profile, session_key));
CREATE UNIQUE INDEX idx_conversations_address ON conversations
  (profile, platform, scope_id, chat_id, thread_id, participant_id) WHERE chat_id <> '';
CREATE TABLE conversation_sessions (
  profile TEXT NOT NULL, session_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  started_at INTEGER NOT NULL, PRIMARY KEY (session_id, profile));
INSERT INTO conversations VALUES ('cnv_a','default','k-A','discord','','A','','',NULL,'group',NULL,'s1','live',NULL,1,2);
INSERT INTO conversations VALUES ('cnv_b','default','k-B','discord','','B','','',NULL,'group',NULL,'s1','live',NULL,1,3);
INSERT INTO conversation_sessions VALUES ('default','s0','cnv_a',1), ('default','s1','cnv_a',2);
"""


def _version_0() -> None:
    path = conversations.conversations_db_path()
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript(_VERSION_0)
    conn.close()


def test_a_store_of_the_first_release_is_migrated_with_its_rows(home):
    """58e8adca2c38: under the old primary key the second chat of a session was skipped without a word."""
    _version_0()
    with pytest.raises(conversations.ConversationStoreUnavailable):
        conversations.of_session("s1")  # the old table names one chat only: no answer before it is migrated
    first, second = _keyed("C1", "s2"), _keyed("C2", "s2")
    with pytest.raises(conversations.ConversationConflict) as unknown:
        conversations.of_session("s2")
    assert {unknown.value.conversation_id, unknown.value.holder_id} == {first, second}
    assert conversations.of_session("s0") == "cnv_a"
    with pytest.raises(conversations.ConversationConflict) as unknown:
        conversations.of_session("s1")  # cnv_b runs it too, as its own row always said
    assert {unknown.value.conversation_id, unknown.value.holder_id} == {"cnv_a", "cnv_b"}
    assert _rows("PRAGMA user_version") == [(1,)]
    assert _rows("SELECT started_at FROM conversation_sessions WHERE session_id = 's0'") == [(1,)]


def test_a_migration_that_fails_changes_nothing(home, monkeypatch):
    _version_0()
    def rows():
        return _rows("SELECT * FROM conversation_sessions ORDER BY 2"), _rows("SELECT name, sql FROM sqlite_master ORDER BY 1")
    before = rows()
    monkeypatch.setattr(conversations, "_SCHEMA", (*conversations._SCHEMA, "CREATE TABLE broken ("))
    with pytest.raises(conversations.ConversationStoreUnavailable):
        _keyed("C1", "s2")
    assert rows() == before and _rows("PRAGMA user_version") == [(0,)]
