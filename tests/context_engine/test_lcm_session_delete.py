"""Deleting a chat removes its text from the LCM store too (t_2adbaa81).

The delete runs in a process that built no agent (``hermes sessions delete``), so nothing here loads the engine through
the plugin loader before the delete.
"""
import json

import pytest

import session_retention
from persistence_assembly import open_persistence, profile_scope
from persistence.conversation.sessions import NewSession
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.externalize import externalize_ingest_payload, maybe_externalize_tool_output
from plugins.context_engine.lcm.tools import lcm_expand, lcm_grep
from session_rules.turns import _DB_PERSISTED_MARKER
from hermes_cli import sessions_cmd
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override


class Chats:
    def __init__(self, store, engine):
        self.store, self.engine = store, engine

    def say(self, session_id, text):
        """A chat with one message; returns the message's id in lcm.db."""
        self.store.sessions.create(NewSession(session_id=session_id, source="cli"))
        return self.engine._store.append(session_id, {"role": "user", "content": text}, source="cli")

    def summarize(self, session_id, text, source_ids, source_type="messages"):
        return self.engine._dag.add_node(SummaryNode(
            session_id=session_id, depth=int(source_type == "nodes"), summary=text, source_ids=source_ids,
            source_type=source_type, created_at=1.0))

    def found(self, word):
        answer = json.loads(lcm_grep({"query": word, "session_scope": "all"}, engine=self.engine))
        # An all-sessions lcm_grep answers with messages only; summary nodes are searched in the DAG.
        return sorted([hit["session_id"] for hit in answer["results"]]
                      + [f"node {node.node_id}" for node in self.engine._dag.search(word)])


@pytest.fixture
def chats():
    home = get_hermes_home()
    (home / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(home))
    with open_persistence(profile_scope()) as store:
        yield Chats(store, engine)
    engine.shutdown()


def test_a_deleted_chat_is_not_found_by_a_search_over_all_sessions(chats):
    gone = chats.say("gone", "the walrus password")
    leaf = chats.summarize("gone", "walrus summary", [gone])
    chats.summarize("gone", "walrus overview", [leaf], "nodes")
    kept = chats.say("kept", "another walrus")
    node = chats.summarize("kept", "kept walrus summary", [kept])
    assert len(chats.found("walrus")) == 5

    assert sessions_cmd._delete(chats.store, "gone")

    assert chats.found("walrus") == ["kept", f"node {node}"]


@pytest.fixture
def carried(chats):
    """``/new`` hands the old chat's deep summary to the new chat, which then summarizes both together."""
    old, new = chats.say("old", "heron one"), chats.say("new", "heron two")
    carried = chats.summarize("new", "heron carried", [old])
    own = chats.summarize("new", "heron own", [new])
    return carried, own, chats.summarize("new", "heron mixed", [carried, own], "nodes")


def test_a_deleted_chat_keeps_the_summaries_it_shares_with_a_living_one(chats, carried):
    handed_over, _own, mixed = carried
    assert sessions_cmd._delete(chats.store, "new")
    assert chats.found("heron") == sorted(["old", f"node {handed_over}", f"node {mixed}"])


def test_a_living_chat_keeps_the_summary_it_took_over(chats, carried):
    assert sessions_cmd._delete(chats.store, "old")
    assert chats.found("heron") == sorted(["new", *(f"node {node}" for node in carried)])
    chats.engine.on_session_start("new", platform="cli", context_length=200_000)
    answer = lcm_expand({"node_id": carried[0]}, engine=chats.engine)
    assert "error" not in json.loads(answer) and "heron one" not in answer


def test_a_hook_that_edits_its_ids_does_not_change_what_is_forgotten(chats, monkeypatch):
    for session_id in ("a", "b", "kept"):
        chats.say(session_id, "the bittern note")
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook",
                        lambda _name, **payload: payload["deleted_ids"].append("kept"))
    session_retention.emit_session_deleted(chats.store.scope.profile_dir, ["a", "b"], reason="delete")
    assert chats.found("bittern") == ["kept"]


def test_an_agent_still_open_on_the_deleted_chat_does_not_write_it_back(chats):
    live = [{"role": "user", "content": "the osprey note"}, {"role": "assistant", "content": "osprey noted"}]
    chats.store.sessions.create(NewSession(session_id="open", source="cli"))
    chats.engine.on_session_start("open", platform="cli", context_length=200_000)
    chats.engine.ingest(live)
    assert chats.found("osprey") == ["open", "open"]

    assert sessions_cmd._delete(chats.store, "open")
    chats.engine.on_session_end("open", live)

    assert chats.found("osprey") == []


@pytest.fixture
def open_by_id(chats):
    """An agent that tells rows apart by the host's message id, bound to the host's session store like every agent."""
    engine = LCMEngine(config=LCMConfig(replay_identity="uid"), hermes_home=str(get_hermes_home()))
    engine.bind_session_state(None, "open", persistence=chats.store)
    engine.on_session_start("open", platform="cli", context_length=200_000)
    yield engine
    engine.shutdown()


SAVED = [{"role": "user", "content": "the osprey note", "message_uid": "a" * 32, _DB_PERSISTED_MARKER: True},
         {"role": "assistant", "content": "osprey noted", "message_uid": "b" * 32, _DB_PERSISTED_MARKER: True}]


@pytest.mark.parametrize("stored_before", [True, False])
def test_an_agent_that_goes_by_message_id_does_not_write_a_deleted_chat_back(chats, open_by_id, stored_before):
    chats.store.sessions.create(NewSession(session_id="open", source="cli"))
    if stored_before:
        open_by_id.ingest(SAVED)
        assert chats.found("osprey") == ["open", "open"]
    assert sessions_cmd._delete(chats.store, "open")
    open_by_id.on_session_end("open", SAVED)
    assert chats.found("osprey") == []


def test_a_late_end_of_a_deleted_chat_does_not_write_it_back(chats, open_by_id):
    """The engine has moved on to another chat, so the end takes the path that appends what the store lacks."""
    open_by_id._append_off_current_session_end_suffix("open", SAVED, source="cli", conversation_id="c")
    assert chats.found("osprey") == []


def test_the_end_of_a_living_chat_stores_its_last_messages(chats, open_by_id):
    chats.store.sessions.create(NewSession(session_id="open", source="cli"))
    open_by_id.on_session_end("open", SAVED)
    assert chats.found("osprey") == ["open", "open"]


@pytest.mark.parametrize("never_saved", [True, False])
def test_messages_are_kept_unless_the_chat_is_known_to_be_deleted(chats, open_by_id, monkeypatch, never_saved):
    """No row in the session store proves nothing for a chat the host never saved, and a failed read proves nothing.
    A message has its id before its first save, so the id is no proof of one."""
    live = [{k: v for k, v in row.items() if k != _DB_PERSISTED_MARKER} for row in SAVED] if never_saved else SAVED
    if not never_saved:
        monkeypatch.setattr(open_by_id, "_persistence", object())  # any read through it raises
    open_by_id.on_session_end("open", live)
    assert chats.found("osprey") == ["open", "open"]


def test_a_deleted_chat_takes_its_saved_tool_outputs_with_it(chats):
    home = str(get_hermes_home())
    config = LCMConfig(large_output_externalization_enabled=True, large_output_externalization_threshold_chars=10)
    for session_id in ("gone", "kept"):
        chats.say(session_id, "text")
        assert maybe_externalize_tool_output("the dipper output " * 9, tool_call_id="c", session_id=session_id,
                                             config=config, hermes_home=home)
        assert externalize_ingest_payload("the dipper paste", session_id=session_id, config=config, hermes_home=home)
    folder = get_hermes_home() / "lcm-large-outputs"
    (folder / "broken.json").write_bytes(b"\xff{")
    (folder / "export.json").write_text('{"kind": "export", "session_id": "gone", "content": "not LCM\'s"}',
                                       encoding="utf-8")
    not_ours = {folder / "broken.json", folder / "export.json"}

    assert sessions_cmd._delete(chats.store, "gone")

    left = set(folder.iterdir())
    assert not_ours < left and len(left) == 4
    assert {json.loads(path.read_text(encoding="utf-8"))["session_id"] for path in left - not_ours} == {"kept"}


@pytest.mark.parametrize("linked", [True, False])
def test_a_delete_leaves_a_payload_folder_that_profiles_share(chats, monkeypatch, tmp_path, linked):
    """Another profile can have a chat of the same id, and its files look the same."""
    shared, staff = tmp_path / "shared", get_hermes_home() / "profiles" / "staff"
    if linked:  # cloning a profile keeps such a link
        shared.mkdir()
        staff.mkdir(parents=True)
        for home in (get_hermes_home(), staff):
            (home / "lcm-large-outputs").symlink_to(shared, target_is_directory=True)
    else:
        monkeypatch.setenv("LCM_LARGE_OUTPUT_EXTERNALIZATION_PATH", str(shared))
    chats.say("same-id", "text")
    theirs = externalize_ingest_payload("the staff paste", session_id="same-id", config=LCMConfig.from_env(),
                                        hermes_home=str(staff))
    assert sessions_cmd._delete(chats.store, "same-id")
    assert theirs["path"].exists()


def test_an_agent_of_another_profile_never_uses_this_process_s_database_override(chats, monkeypatch, tmp_path):
    launch, staff = get_hermes_home(), get_hermes_home() / "profiles" / "staff"
    staff.mkdir(parents=True)
    monkeypatch.setenv("LCM_DATABASE_PATH", str(tmp_path / "moved.db"))
    theirs = LCMEngine(config=LCMConfig.from_env(), hermes_home=str(staff))
    ours = LCMEngine(config=LCMConfig.from_env(), hermes_home=str(launch))
    assert (theirs._store.db_path, ours._store.db_path) == (staff / "lcm.db", tmp_path / "moved.db")
    assert theirs.get_runtime_identity()["database_path_source"] == "hermes_home"
    for home, path in ((staff, staff / "lcm.db"), (launch, tmp_path / "moved.db")):  # one engine, reused
        ours.on_session_start("s", platform="cli", context_length=200_000, hermes_home=str(home))
        assert ours._store.db_path == path
    theirs.shutdown()
    ours.shutdown()


@pytest.mark.parametrize("already_bound", [False, True])
@pytest.mark.parametrize("staff_has_store", [True, False])
def test_a_delete_in_another_profile_never_uses_this_process_s_database_override(
        chats, monkeypatch, already_bound, staff_has_store):
    """One process deletes for many profiles; ``LCM_DATABASE_PATH`` in its environment is the launch profile's."""
    launch, staff = get_hermes_home(), get_hermes_home() / "profiles" / "staff"
    staff.mkdir(parents=True)
    (staff / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    chats.say("same-id", "the launch plover")
    theirs = LCMEngine(config=LCMConfig(), hermes_home=str(staff)) if staff_has_store else None
    if theirs:
        theirs._store.append("same-id", {"role": "user", "content": "the staff plover"}, source="cli")
    payload = externalize_ingest_payload("the plover paste", session_id="same-id", config=LCMConfig(),
                                         hermes_home=str(staff))["path"]
    monkeypatch.setenv("LCM_DATABASE_PATH", str(launch / "lcm.db"))

    token = set_hermes_home_override(staff) if already_bound else None  # a gateway request is; the CLI is not
    try:
        session_retention.emit_session_deleted(staff, ["same-id"], reason="delete")
    finally:
        if token is not None:
            reset_hermes_home_override(token)

    assert chats.found("plover") == ["same-id"]
    assert not payload.exists()
    if theirs:
        assert Chats(None, theirs).found("plover") == []
        theirs.shutdown()
    else:
        assert not (staff / "lcm.db").exists()


def test_a_delete_in_the_process_s_own_profile_leaves_the_file_of_the_database_override(chats, monkeypatch, tmp_path):
    moved = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "moved.db")), hermes_home=str(get_hermes_home()))
    moved._store.append("s", {"role": "user", "content": "the dunlin note"}, source="cli")
    monkeypatch.setenv("LCM_DATABASE_PATH", str(tmp_path / "moved.db"))
    session_retention.emit_session_deleted(chats.store.scope.profile_dir, ["s"], reason="delete")
    assert Chats(None, moved).found("dunlin") == ["s"]
    moved.shutdown()


@pytest.mark.parametrize("reason", ["archive", "prune", "profile_repair"])
def test_a_chat_the_user_did_not_delete_stays_searchable(chats, reason):
    chats.say("s", "the ibex note")
    session_retention.emit_session_deleted(chats.store.scope.profile_dir, ["s"], reason=reason)
    assert chats.found("ibex") == ["s"]


def test_a_store_that_cannot_be_cleaned_never_fails_the_delete(chats, monkeypatch, caplog):
    chats.say("s", "text")
    monkeypatch.setattr("plugins.context_engine.lcm.forget_sessions",
                        lambda *_: (_ for _ in ()).throw(RuntimeError("database is locked")))
    assert sessions_cmd._delete(chats.store, "s")
    assert "still holds the text of 1 deleted session(s): database is locked" in caplog.text
