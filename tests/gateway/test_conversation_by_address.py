"""Inbound route continuity across changes in room shape (G1-21)."""
import sqlite3
from dataclasses import replace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.routing_identity import SessionKeyConflict, assert_unique_routing_entries
from gateway.session import SessionSource, SessionStore, build_session_key, parse_session_key
from hermes_cli import conversations as db, record_switch
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, conversations="on", conversation_address="on")
    db.ensure()
    return home


def room(platform=Platform.MATRIX):
    return SessionSource(platform, "!room:example.org", user_id="@a:example.org")


def test_room_changes_shape_without_changing_key_session_or_conversation(home):
    store = SessionStore(home / "sessions", GatewayConfig(group_sessions_per_user=False))
    first = store.get_or_create_session(room())
    assert store._conversations.drain()
    cid = db.of_key(first.session_key, profile="default")
    assert cid
    group = replace(room(), chat_type="group", user_id="@b:example.org")
    assert store._generate_session_key(group) == first.session_key
    second = store.get_or_create_session(group)
    assert store._conversations.drain()
    assert (second.session_key, second.session_id) == (first.session_key, first.session_id)
    assert db.by_address("default", db.address_of(group, shared=True)).conversation_id == cid
    assert parse_session_key(first.session_key)["chat_id"] == group.chat_id


def test_platform_profile_and_member_isolation(home):
    for platform in (Platform.MATRIX, Platform.TELEGRAM):
        source = room(platform)
        key = build_session_key(source)
        cid = db.upsert(source, profile="default", session_key=key, session_id=platform.value)
        address = db.address_of(source, shared=True)
        assert db.by_address("default", address).conversation_id == cid
        assert db.by_address("other", address) is None
        group = replace(source, chat_type="group")
        assert build_session_key(group).endswith(":" + source.user_id)
        assert build_session_key(group, profile="other", group_sessions_per_user=False).startswith("agent:other:")
    assert len(db.live()) == 2


def test_discord_thread_ignores_parent_and_guild_but_slack_keeps_workspace(home):
    src = SessionSource(Platform.DISCORD, "parent", chat_type="group", prospective_thread_id="T", scope_id="G")
    key = build_session_key(src)
    db.upsert(src, profile="default", session_key=key, session_id="s")
    follow = SessionSource(Platform.DISCORD, "T", chat_type="thread", thread_id="T")
    assert build_session_key(follow) == key
    assert db.address_of(follow, shared=True) == db.Address("discord", "", "T", "", "")
    assert db.address_of(replace(src, platform=Platform.SLACK), shared=True).scope_id == "G"


def test_address_index_refuses_the_same_shape_duplicate_as_the_guard(home):
    source = room()
    key = build_session_key(source)
    other = key.replace(":dm:", ":group:")
    with pytest.raises(SessionKeyConflict):
        assert_unique_routing_entries({key: {}, other: {}})
    db.upsert(source, profile="default", session_key=key, session_id="s")
    with sqlite3.connect(db.conversations_db_path()) as conn, pytest.raises(sqlite3.IntegrityError, match="participant_id"):
        conn.execute("INSERT INTO conversations SELECT 'other',profile,?,platform,scope_id,chat_id,thread_id,"
                     "participant_id,participant_alt_id,'group',transport_profile,current_session_id,state,merged_into,"
                     "created_at,updated_at FROM conversations", (other,))


def test_shadow_reports_difference_but_keeps_legacy_key(home, caplog):
    source = room()
    db.upsert(source, profile="default", session_key=build_session_key(source), session_id="s")
    rec.switch(home, conversations="on", conversation_address="shadow")
    assert record_switch.mode("conversation_address", fresh=True) == "shadow"
    assert ":group:" in build_session_key(replace(source, chat_type="group"), group_sessions_per_user=False)
    assert "conversation_address" in caplog.text


def test_unreadable_is_not_absence_and_off_never_reads(home):
    db.conversations_db_path().unlink()
    with pytest.raises(db.ConversationStoreUnavailable):
        build_session_key(room())
    rec.switch(home, conversation_address="off")
    assert record_switch.mode("conversation_address", fresh=True) == "off"
    assert build_session_key(room()) == "agent:main:matrix:dm:!room:example.org"

@pytest.mark.parametrize("owner", [None, "work", "default"])
def test_backfill_checks_both_stores_before_writing(home, monkeypatch, caplog, owner):
    from gateway import status

    peer = home / "profiles" / "work"
    peer.mkdir(parents=True)
    (peer / "config.yaml").write_text("{}")
    rec.switch(home, conversations="off", conversation_address="off")
    record_switch.mode("conversations", fresh=True)
    root = SessionStore(home / "sessions", GatewayConfig(multiplex_profiles=True))
    source = SessionSource(Platform.TELEGRAM, "private-chat")
    old = root.get_or_create_session(replace(source, profile="work"))
    monkeypatch.setenv("HERMES_HOME", str(peer))
    standalone = SessionStore(peer / "sessions", GatewayConfig(multiplex_profiles=False))
    new = standalone.get_or_create_session(source)
    assert old.session_key != new.session_key
    for path in (home, peer):
        rec.switch(path, conversations="on", conversation_address="on")
    record_switch.mode("conversations", fresh=True)
    serving = {"work": peer, "default": home}.get(owner)
    monkeypatch.setattr(status, "live_gateway_pid_for_home", lambda path: 42 if path == serving else None)
    monkeypatch.setattr(status, "read_runtime_status", lambda path: {"pid": 42, "served_profiles": ["work"]})
    for store in (root, standalone, root):
        store._conversations.kick()
        assert store._conversations.drain()
    row = db.by_address("work", db.address_of(source, shared=True))
    if owner is None:
        assert row is None and not db.live()
    else:
        winner = new if owner == "work" else old
        assert (row.session_key, row.current_session_id) == (winner.session_key, winner.session_id)
        assert len(db.live()) == 1
    assert old.session_id in caplog.text and new.session_id in caplog.text
    assert "private-chat" not in caplog.text
    assert root.peek_session_id(old.session_key) == old.session_id
    assert standalone.peek_session_id(new.session_key) == new.session_id
