"""Fork canary: a session stored before message uids existed survives a compaction and a resume (parity slice 3).

Every session of the fleet predates part of the store it is read by. The compactor now matches a held message to its
stored row by ``message_uid`` only (upstream's rule; the fork's match by unique text was not carried, lane 23
decision 1), so these run the case that match used to serve: rows without a uid, held with their stored time or
without it. The kept messages must be live once, and the rows they replace must leave the live history.

RED-proven (t_b61ffeec): ``_archive_and_compact_on_conn`` not archiving the live rows (all four in-place cases), and its
``_carry_uid_timestamps`` call removed (uids minted, held without times).
"""

import sqlite3

import pytest

from persistence_assembly import open_persistence, profile_scope
from tests.agent.test_compaction_failed_summary_donepath import _build_real_agent
from tests.fixtures.storage_seed import seed_messages, seed_session
from hermes_state import SessionDB

SENT_AT = 1_700_000_000.0


def _label(message):
    return str(message["content"]).partition(":")[0]


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place", "new-segment"])
@pytest.mark.parametrize("include_timestamp", [True, False], ids=["default", "include_timestamp=False"])
@pytest.mark.parametrize("backfilled", [True, False], ids=["uids-minted-at-open", "uids-still-missing"])
def test_a_held_message_is_live_once_after_compaction_and_resume(tmp_path, in_place, include_timestamp, backfilled):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "old", "discord")
        seed_messages(store, "old", *[
            {"role": role, "content": f"{role} {turn:02d}: " + "word " * 400,
             "timestamp": SENT_AT + 10 * turn + (role == "assistant")}
            for turn in range(30) for role in ("user", "assistant")])
    # The rows as a release without the column left them. A large store mints the uids over several opens, so a
    # session can also be compacted before its rows have any.
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("UPDATE messages SET message_uid = NULL, tool_call_uids = NULL")
        if backfilled:
            conn.execute("DELETE FROM state_meta WHERE key LIKE 'message_uid_backfill%'")
    conn.close()

    db = SessionDB(tmp_path / "state.db")
    agent = _build_real_agent(db, "old")
    try:
        agent.compression_in_place = in_place
        agent.context_compressor._generate_summary = lambda *a, **k: "summary of the older turns"
        held = db.get_messages_as_conversation("old")
        if not include_timestamp:  # what a caller holds after the runtime store's include_timestamp=False read
            for message in held:
                message.pop("timestamp")
        assert all(bool(m.get("message_uid")) is backfilled and ("timestamp" in m) is include_timestamp for m in held)
        compacted, _prompt = agent._compress_context(held, "system prompt", approx_tokens=50_000, force=True)
        session_id = agent.session_id
    finally:
        agent.close()
        db.close()
    assert len(compacted) < len(held) and (session_id == "old") is in_place, "precondition: it compacted"

    with open_persistence(profile_scope(home=tmp_path)) as store:
        assert store.lineage.resolve_resume_target("old") == session_id
        model = [m.as_openai_message() for m in store.messages.read_resume_conversations(session_id).model]
    db = SessionDB(tmp_path / "state.db")
    try:
        live = db.get_messages_as_conversation(session_id)
        shown = db.get_messages_as_conversation(session_id, include_ancestors=True, include_compacted=True)
    finally:
        db.close()
    labels = [_label(m) for m in live]
    assert len(set(labels)) == len(labels), f"a kept message is live twice: {labels}"
    assert labels == [_label(m) for m in compacted], "the old rows stayed in the live history"
    assert labels[-2:] == ["user 29", "assistant 29"]
    assert [_label(m) for m in model] == labels
    if backfilled:  # with an identity the kept copies also keep their time, and the scrollback shows each once
        assert [m["timestamp"] for m in live[-2:]] == [SENT_AT + 290, SENT_AT + 291]
        every = [_label(m) for m in shown]
        assert len(set(every)) == len(every), f"the scrollback shows a message twice: {every}"
