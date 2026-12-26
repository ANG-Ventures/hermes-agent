"""``messages.origin``: who wrote a user row, kept by every path that copies the row and never sent to a provider."""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import SCHEMA_VERSION
from persistence.sqlite.conversation._store.messages import (
    append_message, append_messages_batch, archive_and_compact, get_messages, get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.sessions import create_session
from session_rules import origin as origin_rules
from session_rules.origin import ORIGIN_SPANS, ORIGINS, is_human, legacy_origin, origin_of, spans_of, stamp

SID = "s"


def _user(content, origin=None, **extra):
    return {"role": "user", "content": content, **({"origin": origin} if origin else {}), **extra}


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "state.db"


@pytest.fixture()
def db(path):
    holder = StoreHolder(path)
    create_session(holder, SID, "cli")
    yield holder
    holder.close()


def _column(db, sid=SID, where="active = 1"):
    with db._read_ctx() as conn:
        return [row[0] for row in conn.execute(
            f"SELECT origin FROM messages WHERE session_id = ? AND {where} ORDER BY id", (sid,))]


def _columns(path):
    conn = sqlite3.connect(path)
    try:
        return [row[1] for row in conn.execute("PRAGMA table_info(messages)")]
    finally:
        conn.close()


# ── the module ──


def test_stamp_refuses_an_unknown_value_and_never_overwrites():
    msg = _user("hi")
    for bad in ("person", "", None, 3):
        with pytest.raises(ValueError, match="unknown message origin"):
            stamp(msg, bad)
    assert "origin" not in msg
    stamp(msg, "wake")
    stamp(msg, "human")
    assert msg["origin"] == "wake" == origin_of(msg)


def test_unknown_counts_as_a_persons_words():
    assert is_human(None) and is_human(_user("please deploy")) and origin_of(_user("please deploy")) is None
    assert [o for o in ORIGINS if is_human(_user("x", o))] == ["human", "steer"]
    assert is_human(_user("x", "written_by_a_newer_release"))
    assert is_human(_user("[CONTEXT COMPACTION] pasted by a person", "human")), "a stored origin beats the wording"
    assert not is_human({"role": "assistant", "content": "x"})


def test_every_name_g1_gives_queued_input_is_mapped():
    mapping = dict(line.split("->") for line in origin_rules.__doc__.splitlines() if "->" in line)
    targets = {name.strip(): target.split("(")[0].strip() for name, target in mapping.items()}
    assert set(targets) == {"person", "wake", "goal", "cron", "api", "plugin", "resume"}
    assert set(targets.values()) <= set(ORIGINS)


def test_the_wording_check_covers_every_list_that_exists_today():
    from agent import context_compressor, conversation_compression_scaffolding, title_generator
    from hermes_cli.goals import manager as goals
    from session_rules import turns

    openings = (*context_compressor._SYNTHETIC_USER_ROW_PREFIXES, *conversation_compression_scaffolding._SYNTHETIC_USER_PREFIXES,
                *title_generator._MACHINE_PREFIXES, goals.GOAL_GATE_FAILED_PREFIX, goals.GOAL_CHECKIN_PREFIX,
                "[Continuing toward your standing goal]\nGoal:", turns.TODO_INJECTION_HEADER + "\n",
                turns._BACKGROUND_PROCESS_NOTIFICATION_PREFIX, turns._LENGTH_CONTINUATION_DROPPED_TOOLS_PREFIX)
    texts = [opening + " more" for opening in openings] + [
        value for name, value in vars(turns).items()
        if isinstance(value, str) and (name.endswith(("_NUDGE", "_NUDGE_CONTENT", "_STUB", "_OUTPUT_LIMIT", "CONTINUATION_USER_CONTENT"))
                                       or name == "MAX_ITERATIONS_SUMMARY_REQUEST")]
    assert len(texts) > 25
    assert [text for text in texts if legacy_origin(_user(text)) is None] == []
    for text in texts:
        assert legacy_origin({"role": "assistant", "content": text}) is None
        assert legacy_origin(_user("look at this: " + text)) is None
    assert legacy_origin(_user("Cronjob Response: nightly")) == "cron"
    assert legacy_origin(_user("[OUT-OF-BAND USER MESSAGE] stop")) == "steer" and is_human(_user("[OUT-OF-BAND USER MESSAGE] stop"))


def test_a_row_that_also_holds_a_persons_words_is_not_decided_by_its_opening():
    from session_rules.turns import SUMMARY_PREFIX, _SUMMARY_END_MARKER

    carrier = f"{SUMMARY_PREFIX}\nwork so far\n\n{_SUMMARY_END_MARKER}"
    assert legacy_origin(_user(carrier)) == "summary"
    assert legacy_origin(_user(f"{carrier}\n\nand now ship it")) is None
    wake = "[IMPORTANT: Background process 1 finished]"
    assert legacy_origin(_user(wake)) == "wake"
    assert legacy_origin(_user(f"{wake}\n\nship it", _absorbed_message_uids=["b"])) is None
    assert legacy_origin(_user(f"{wake}\n\nship it", _merged_turn_prefix=wake)) is None


def test_spans_must_tile_the_text():
    text = "summary\n\nship it"
    spans = [["summary", "a", 7], ["human", None, 7]]
    row = _user(text, "summary", display_metadata={ORIGIN_SPANS: spans})
    assert spans_of(row) == [("summary", "a", 7), ("human", None, 7)] and is_human(row)
    assert not is_human(_user(text, "summary", display_metadata={ORIGIN_SPANS: [["summary", "a", 7], ["wake", None, 7]]}))
    for bad in ([], [["summary", "a", 7]], [["summary", "a", 8], ["human", None, 6]], [["summary", "a", -1]], [["summary", 7]], "x"):
        broken = _user(text, "summary", display_metadata={ORIGIN_SPANS: bad})
        assert spans_of(broken) is None
        assert is_human(broken), "a joined row whose layout is lost is read by its words"
    assert spans_of(_user(text)) is None and spans_of(None) is None


# ── the store ──


def test_an_origin_survives_store_restart_and_in_place_compaction(db, path):
    append_message(db, SID, "user", "one", origin="human")
    append_messages_batch(db, SID, [
        {"role": "assistant", "content": "a"}, _user("two", "wake"), {"role": "assistant", "content": "b"}, _user("old")])
    assert _column(db) == ["human", None, "wake", None, None]
    db.close()

    again = StoreHolder(path)
    try:
        held = get_messages_as_conversation(again, SID, repair_alternation=True, include_row_ids=True)
        assert [m.get("origin") for m in held] == ["human", None, "wake", None, None]
        assert "origin" not in held[-1], "a row stored without one gains no key"
        # The kept tail is re-inserted from the live dicts; a row that arrived during the summary is cloned in SQL.
        watermark = held[-1]["_row_id"]
        append_messages_batch(again, SID, [{"role": "assistant", "content": "c"}, _user("late", "steer")])
        archive_and_compact(again, SID, [_user("summary", "summary", _compressed_summary=True), *held[2:]], watermark=watermark, tail_count=3)
        assert _column(again) == ["summary", "wake", None, None, None, "steer"]
        assert [m.get("origin") for m in get_messages_as_conversation(again, SID)] == _column(again)
    finally:
        again.close()


def test_an_unknown_value_is_refused_at_the_write_and_read_as_unknown(db):
    from persistence.conversation.messages import NewMessage

    with pytest.raises(ValueError, match="unknown message origin"):
        append_message(db, SID, "user", "x", origin="person")
    with pytest.raises(ValueError, match="unknown message origin"):
        append_messages_batch(db, SID, [_user("fine", "human"), _user("x", "person")])
    assert NewMessage.from_live(_user("x", "wake")).origin == "wake"
    assert _column(db) == []
    # What a newer release stored: every read and the next compaction still work.
    append_message(db, SID, "user", "from the future", origin="human")
    db._execute_write(lambda conn: conn.execute("UPDATE messages SET origin = 'telepathy'"))
    held = get_messages_as_conversation(db, SID, include_row_ids=True)
    assert "origin" not in held[0] and "origin" not in get_messages(db, SID)[0]
    archive_and_compact(db, SID, held)
    assert _column(db) == [None]


def test_the_flush_the_branches_and_the_gateway_history_carry_it(db):
    from agent.message_metadata import message_identity
    from agent.session_persistence import _db_flush_row, _new_message
    from gateway.run import _build_replay_entry
    from gateway.session_transcript import transcript_append_kwargs
    from gateway.slash_commands_session import _branch_message
    from tui_gateway.session_workdir import _new_message as tui_message

    live = _user("wake up", "wake", timestamp=1.0)
    assert _new_message(_db_flush_row(SimpleNamespace(), dict(live), False)).origin == "wake"
    assert _branch_message(live).origin == tui_message(live).origin == "wake"
    assert message_identity(dict(live))["origin"] == "wake"  # the CLI and Desktop branch copies
    assert _build_replay_entry("user", "wake up", live)["origin"] == "wake"
    assert transcript_append_kwargs(SID, live)["origin"] == "wake"
    assert transcript_append_kwargs(SID, {**live, "origin": {"a": 1}})["origin"] is None  # a spool file is any JSON
    assert "origin" not in message_identity(_user("x", "nonsense"))


def test_a_moved_and_an_imported_session_keep_it(backend, scope_a, scope_b):
    from hermes_cli.session_export import to_legacy_export_dict
    from tests.fixtures.storage_holder import raw_holder

    source, target = backend.open(scope_a), backend.open(scope_b)
    create_session(raw_holder(source), SID, "cli")
    append_messages_batch(raw_holder(source), SID, [_user("one", "cron"), {"role": "assistant", "content": "a"}, _user("old")])
    exported = to_legacy_export_dict(source.maintenance.export_session(SID))
    assert [m.get("origin", "absent") for m in exported["messages"]] == ["cron", "absent", "absent"]
    exported["messages"][2]["origin"] = "person"  # a name this release does not know
    target.maintenance.import_sessions([exported])
    assert _column(raw_holder(target)) == ["cron", None, None]


def test_repair_keeps_the_stored_origin_unless_it_folds_another_row_in(db):
    append_messages_batch(db, SID, [_user("one", "wake"), {"role": "assistant", "content": "a"}, _user("two", "wake")])
    first, _, last = get_messages_as_conversation(db, SID, repair_alternation=True)
    edited = {k: v for k, v in first.items() if k != "origin"} | {"content": "one, redacted"}
    append_messages_batch(db, SID, [edited])
    assert _column(db) == ["wake", None, "wake"] and edited["origin"] == "wake"

    from session_rules.turns import record_absorbed_message
    record_absorbed_message(last, _user("and ship it", "human", message_uid="f" * 32))
    last["content"] += "\n\nand ship it"
    append_messages_batch(db, SID, [last])
    assert _column(db) == ["wake", None, None], "a wake row that now holds a person's words is no longer a wake"
    assert is_human(get_messages_as_conversation(db, SID)[-1])


def test_a_reordered_absorbed_list_is_not_a_new_fold(db):
    append_messages_batch(db, SID, [_user("one", "wake", _absorbed_message_uids=["a" * 32, "b" * 32])])
    held = get_messages_as_conversation(db, SID, repair_alternation=True)[0]
    edited = {k: v for k, v in held.items() if k != "origin"} | {
        "content": "one, redacted", "_absorbed_message_uids": ["b" * 32, "a" * 32]}
    append_messages_batch(db, SID, [edited])
    assert get_messages(db, SID)[0]["content"] == "one, redacted" and _column(db) == ["wake"]


@pytest.mark.parametrize("own, folded, content, left", [
    ("wake", "wake", "x", "wake"), ("wake", "human", "x", None), ("human", None, "x", None), ("wake", "human", " ", "wake")])
def test_a_fold_keeps_an_origin_only_when_it_is_true_of_the_whole_row(own, folded, content, left):
    from session_rules.turns import record_absorbed_message

    survivor = _user("a", own)
    record_absorbed_message(survivor, _user(content, folded))
    assert survivor.get("origin") == left


# ── what must not see it ──


def test_no_identity_version_or_estimate_reads_it(db):
    from agent.model_metadata import estimate_messages_tokens_rough
    from persistence.sqlite.conversation._store.transcript_repair import transcript_row_snapshot
    from plugins.context_engine.lcm.reconcile import ReconcileMixin

    append_messages_batch(db, SID, [_user("same", timestamp=5.0), _user("same", "human", timestamp=5.0)])
    with db._read_ctx() as conn:
        plain, stamped = conn.execute("SELECT * FROM messages ORDER BY id").fetchall()
    assert plain["display_identity"] == stamped["display_identity"]
    assert transcript_row_snapshot(plain) == transcript_row_snapshot(stamped)
    assert estimate_messages_tokens_rough([_user("same")]) == estimate_messages_tokens_rough([_user("same", "human")])
    engine = type("Engine", (ReconcileMixin,), {"_config": SimpleNamespace()})()
    identities = [engine._message_replay_identity(m) for m in (_user("same"), _user("same", "human"))]
    assert identities[0] == identities[1]


def _requests(messages):
    from agent.transports import get_transport

    out = {}
    for mode in ("chat_completions", "anthropic_messages", "codex_responses", "bedrock_converse"):
        out[mode] = json.dumps(get_transport(mode).convert_messages(copy.deepcopy(messages)), sort_keys=True, default=str)
    return out


def test_no_request_byte_changes():
    from agent.conversation_loop import _apply_context_engine_selection
    from agent.message_metadata import without_persistence_fields

    plain = [_user("q"), {"role": "assistant", "content": "a"}, _user("again")]
    stamped = [_user("q", "human"), {"role": "assistant", "content": "a"}, _user("again", "wake")]
    assert _requests(stamped) == _requests(plain)
    assert [without_persistence_fields(m) for m in stamped] == plain

    class _Engine:
        def select_context(self, api_messages, conversation_messages=None, **_kwargs):
            return list(conversation_messages)

    agent = SimpleNamespace(context_compressor=_Engine(), session_id=SID)
    sent = _apply_context_engine_selection(agent, plain, stamped, stamped[0], logger=logging.getLogger("t"))
    assert not any("origin" in m for m in sent)


# ── stores of the previous release ──


def _previous_release_store(path):
    """The store as schema 35 left it: no ``origin`` column."""
    holder = StoreHolder(path)
    create_session(holder, SID, "cli")
    append_messages_batch(holder, SID, [_user("one"), {"role": "assistant", "content": "a"}])
    holder.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE messages DROP COLUMN origin")
    conn.execute("UPDATE schema_version SET version = 35")
    conn.commit()
    conn.close()
    assert "origin" not in _columns(path)


def test_a_writable_open_adds_the_column_and_changes_no_row(path):
    _previous_release_store(path)
    db = StoreHolder(path)
    try:
        assert _columns(path)[-1] == "origin"
        with db._read_ctx() as conn:
            assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION >= 36
        assert _column(db) == [None, None]
        assert [(m["content"], "origin" in m) for m in get_messages(db, SID)] == [("one", False), ("a", False)]
        append_message(db, SID, "user", "two", origin="human")
        assert _column(db) == [None, None, "human"]
    finally:
        db.close()


def test_a_read_only_open_of_that_store_leaves_it_alone(path):
    _previous_release_store(path)
    db = StoreHolder(path, read_only=True)
    try:
        assert [m["content"] for m in get_messages(db, SID)] == ["one", "a"]
        assert [m["content"] for m in get_messages_as_conversation(db, SID)] == ["one", "a"]
    finally:
        db.close()
    assert "origin" not in _columns(path)
