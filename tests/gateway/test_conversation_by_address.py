"""Inbound route continuity across changes in room shape (G1-21)."""
import json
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


@pytest.fixture
def two_gateways(home, monkeypatch):
    """The root gateway and the standalone one of ``work`` hold a route to one Telegram chat, not written yet."""
    from gateway import status

    peer = home / "profiles" / "work"
    peer.mkdir(parents=True)
    rec.switch(home, conversations="off", conversation_address="off")
    record_switch.mode("conversations", fresh=True)

    class Rig:
        root_home, work_home, serving = home, peer, set()
        source = SessionSource(Platform.TELEGRAM, "private-chat")

        def root(self):
            monkeypatch.setenv("HERMES_HOME", str(home))
            return SessionStore(home / "sessions", GatewayConfig(multiplex_profiles=True))

        def work(self, sessions=None):
            monkeypatch.setenv("HERMES_HOME", str(peer))
            return SessionStore(sessions or peer / "sessions", GatewayConfig(multiplex_profiles=False))

        def switch(self, mode):
            monkeypatch.setenv("HERMES_HOME", str(home))
            for path in (home, peer):
                rec.switch(path, conversations=mode, conversation_address=mode)
            assert record_switch.mode("conversation_address", fresh=True) == mode

        def sync(self, store):
            store._conversations.kick()
            assert store._conversations.drain()

        def row(self):
            return db.by_address("work", db.address_of(self.source, shared=True))

    rig = Rig()
    monkeypatch.setattr(status, "live_gateway_pid_for_home", lambda path: 42 if path in rig.serving else None)
    monkeypatch.setattr(status, "read_runtime_status", lambda path: {"pid": 42, "served_profiles": ["work"]})
    return rig


def test_a_skipped_route_is_read_and_logged_once_until_its_owner_changes(two_gateways, monkeypatch, caplog):
    import persistence_assembly

    rig = two_gateways
    rig.work().get_or_create_session(rig.source)
    root = rig.root()
    route = root.get_or_create_session(replace(rig.source, profile="work"))
    rig.switch("on")
    rig.serving = {rig.work_home}
    opened, real = [], persistence_assembly.open_persistence_reader
    monkeypatch.setattr(persistence_assembly, "open_persistence_reader",
                        lambda home, *a, **k: opened.append(home) or real(home, *a, **k))

    def skips():
        return [r.getMessage() for r in caplog.records if "skipping" in r.getMessage()]

    for _ in range(3):
        rig.sync(root)
    assert opened == [rig.work_home] and len(skips()) == 1 and "owner=work" in skips()[0]
    rig.serving = set()
    rig.sync(root), rig.sync(root)
    assert opened == [rig.work_home] and len(skips()) == 2 and "owner=unresolved" in skips()[1]
    rig.serving = {rig.root_home}
    rig.sync(root)
    assert rig.row().session_key == route.session_key and len(skips()) == 2 and len(opened) == 1


def test_a_peer_with_its_own_sessions_directory_still_holds_its_claim(two_gateways, tmp_path):
    """Prism 27920ca0f406: its routes are not saved under ``<home>/sessions``."""
    rig, sessions = two_gateways, tmp_path / "elsewhere"
    (rig.work_home / "gateway.json").write_text(json.dumps({"sessions_dir": str(sessions)}))
    work, root = rig.work(sessions), rig.root()
    mine = work.get_or_create_session(rig.source)
    root.get_or_create_session(replace(rig.source, profile="work"))
    rig.switch("on")
    rig.serving = {rig.work_home}
    rig.sync(work), rig.sync(root)
    assert (rig.row().session_key, rig.row().current_session_id) == (mine.session_key, mine.session_id)


def test_a_chat_follows_its_profile_to_the_gateway_that_serves_it_now(two_gateways, monkeypatch):
    """Prism a5b70d0bae27, cf04729a1662: the former gateway's row must not refuse every message of the chat."""
    rig = two_gateways
    root = rig.root()
    old = root.get_or_create_session(replace(rig.source, profile="work"))
    rig.switch("on")
    rig.serving = {rig.root_home}
    rig.sync(root)
    before = rig.row()
    assert before.session_key == old.session_key
    rig.serving = {rig.root_home, rig.work_home}  # not settled yet: refused, not a second conversation
    work = rig.work()
    with pytest.raises(db.ConversationStoreUnavailable, match="namespace"):
        work.get_or_create_session(rig.source)
    rig.serving = {rig.work_home}
    new = work.get_or_create_session(rig.source)
    assert new.session_key == "agent:main:telegram:dm:private-chat"
    rig.sync(work), rig.sync(root)
    after = rig.row()
    assert (after.conversation_id, after.session_key) == (before.conversation_id, new.session_key)
    assert work.get_or_create_session(rig.source).session_id == new.session_id


def test_a_chat_moves_to_the_multiplexer_whose_own_bot_has_the_same_dm(two_gateways):
    """Prism 2e9b4d0afd63: a person has one Telegram chat id with every bot, and each gateway's own profile is ``main``."""
    rig = two_gateways
    work = rig.work()
    work.get_or_create_session(rig.source)
    rig.switch("on")
    rig.serving = {rig.work_home}
    rig.sync(work)
    before = rig.row()
    root = rig.root()
    own = root.get_or_create_session(rig.source)
    assert own.session_key == before.session_key  # the default profile's, not the row's
    rig.serving = {rig.root_home}
    new = root.get_or_create_session(replace(rig.source, profile="work"))
    rig.sync(root)
    after = rig.row()
    assert (after.conversation_id, after.session_key) == (before.conversation_id, new.session_key)
    assert db.of_key(own.session_key, profile="default") not in (None, after.conversation_id)
    assert root.get_or_create_session(replace(rig.source, profile="work")).session_id == new.session_id


def test_a_move_waits_until_the_owner_of_its_address_is_known(two_gateways):
    """Prism 8588b32eac14: dropped, the two rows would stay two conversations for good."""
    rig = two_gateways
    rig.work().get_or_create_session(rig.source)
    root = rig.root()
    kept = root.get_or_create_session(replace(rig.source, profile="work"))
    gone = root.get_or_create_session(replace(rig.source, chat_id="old-chat", profile="work"))
    rig.switch("on")
    rig.serving = {rig.root_home}
    rig.sync(root)
    one, other = (db.of_key(entry.session_key, profile="work") for entry in (kept, gone))
    assert one and other and one != other
    rig.serving = set()
    root._conversations.moved(kept.session_key, [(gone.session_key, gone), (kept.session_key, kept)])
    rig.sync(root), rig.sync(root)
    assert db.of_key(gone.session_key, profile="work") == other
    rig.serving = {rig.root_home}
    rig.sync(root)
    assert db.get(one).conversation_id == db.get(other).conversation_id
