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
from plugins.context_engine.lcm.tools import lcm_expand, lcm_grep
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
    monkeypatch.setenv("LCM_DATABASE_PATH", str(launch / "lcm.db"))

    token = set_hermes_home_override(staff) if already_bound else None  # a gateway request is; the CLI is not
    try:
        session_retention.emit_session_deleted(staff, ["same-id"], reason="delete")
    finally:
        if token is not None:
            reset_hermes_home_override(token)

    assert chats.found("plover") == ["same-id"]
    if theirs:
        assert Chats(None, theirs).found("plover") == []
        theirs.shutdown()
    else:
        assert not (staff / "lcm.db").exists()


def test_a_delete_in_the_process_s_own_profile_follows_the_database_override(chats, monkeypatch, tmp_path):
    moved = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "moved.db")), hermes_home=str(get_hermes_home()))
    moved._store.append("s", {"role": "user", "content": "the dunlin note"}, source="cli")
    monkeypatch.setenv("LCM_DATABASE_PATH", str(tmp_path / "moved.db"))
    session_retention.emit_session_deleted(chats.store.scope.profile_dir, ["s"], reason="delete")
    assert Chats(None, moved).found("dunlin") == []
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
