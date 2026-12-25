"""In-place preflight compaction + persist override: the sidecar must reach the row (t_1bd794a7).

The gateway sends a rendered ``[timestamp]`` prefix and persists the clean text (the persist
override). In-place preflight compaction inserts the current turn's user row from the LIVE dict,
so the row holds the prefixed bytes. The prologue's sidecar stamp then matched the row on the
override's clean bytes, the content guard matched 0 rows, and the row kept ``api_content = NULL``:
the next turn replayed the row bare and the prompt-cache prefix broke at that message
(state.db rows 6231234 / 6234093, session 20261201_232346_16a13b62).
"""

from __future__ import annotations

import types
from unittest.mock import patch

from agent.conversation_compression_archive import commit_compaction
from agent.turn_context import substitute_api_content
from hermes_state import SessionDB
from tests.agent.test_api_content_sidecar import _FakeAgent, _build

SENT = "[Thu 2026-12-10 22:15:21 PST] [Continuing toward your standing goal]\nGoal: x"
CLEAN = "[Continuing toward your standing goal]\nGoal: x"


def _in_place_preflight_agent(db, sid):
    agent = _FakeAgent()
    agent.session_id = sid
    agent._session_db, agent.persistence = db, db._store
    agent.compression_enabled = True
    calls = {"n": 0}

    def _should_compress(_tokens):
        calls["n"] += 1
        return calls["n"] == 1

    agent.context_compressor = types.SimpleNamespace(
        protect_first_n=0, protect_last_n=0, threshold_tokens=1, context_length=1000,
        last_prompt_tokens=-1, should_compress=_should_compress,
        should_defer_preflight_to_real_usage=lambda _t: False,
        get_active_compression_failure_cooldown=lambda: None,
        note_rough_sent=lambda _r: None, calibrated_tokens=lambda r: r, _current_skew=lambda: 1.0,
    )
    agent.context_compressor.should_compress_calibrated = (
        lambda _tokens=None: agent.context_compressor.should_compress(_tokens))

    def _compress(messages, _system, approx_tokens=None, task_id=None, **_kwargs):
        # compress_context in in_place mode: commit_compaction inserts the compacted set,
        # including the surviving copy of this turn's LIVE user dict, before the stamp.
        compacted = [{"role": "assistant", "content": "compaction summary"}, dict(messages[-1])]
        commit_compaction(db, db._store, sid, compacted)
        agent._last_compaction_in_place = True
        return compacted, "SYSTEM"

    agent._compress_context = _compress
    return agent


def test_inplace_preflight_with_persist_override_replays_sent_bytes(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-inplace-override"
    db.create_session(sid, source="discord")
    try:
        big = "x" * 4000
        db.append_message(sid, "user", content=big)
        db.append_message(sid, "assistant", content=big)
        history = db.get_messages_as_conversation(sid)
        agent = _in_place_preflight_agent(db, sid)
        with patch("hermes_cli.plugins.invoke_hook", return_value=[{"context": "PLUGIN-CTX"}]):
            ctx = _build(agent, user_message=SENT, persist_user_message=CLEAN,
                         conversation_history=history)
        sent = ctx.messages[ctx.current_turn_user_idx]
        assert sent["api_content"] == SENT + "\n\nPLUGIN-CTX"

        reloaded = [m for m in db.get_messages_as_conversation(sid) if m.get("role") == "user"][-1]
        substitute_api_content(reloaded)
        assert reloaded["content"] == sent["api_content"]
    finally:
        db.close()


def test_inplace_preflight_positional_branch_replays_sent_bytes(tmp_path):
    """Same, when the compacted copy carries no ``_row_id`` (positional set_latest_user_api_content)."""
    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-inplace-positional"
    db.create_session(sid, source="discord")
    try:
        big = "x" * 4000
        db.append_message(sid, "user", content=big)
        db.append_message(sid, "assistant", content=big)
        history = db.get_messages_as_conversation(sid)
        agent = _in_place_preflight_agent(db, sid)
        _compress = agent._compress_context

        def _compress_no_row_id(*args, **kwargs):
            compacted, system = _compress(*args, **kwargs)
            compacted[-1].pop("_row_id", None)
            return compacted, system

        agent._compress_context = _compress_no_row_id
        with patch("hermes_cli.plugins.invoke_hook", return_value=[{"context": "PLUGIN-CTX"}]), \
                patch.object(type(db._store.messages), "set_latest_user_api_content", autospec=True,
                             side_effect=type(db._store.messages).set_latest_user_api_content) as spy:
            ctx = _build(agent, user_message=SENT, persist_user_message=CLEAN,
                         conversation_history=history)
        assert spy.call_count == 1, "positional branch was not exercised"
        sent = ctx.messages[ctx.current_turn_user_idx]
        reloaded = [m for m in db.get_messages_as_conversation(sid) if m.get("role") == "user"][-1]
        substitute_api_content(reloaded)
        assert reloaded["content"] == sent["api_content"] == SENT + "\n\nPLUGIN-CTX"
    finally:
        db.close()


def _idle_in_place_agent(db, sid):
    """Idle compaction fires and commits in place; preflight never runs (``compressed`` stays False)."""
    import time

    agent = _in_place_preflight_agent(db, sid)
    agent.context_compressor.should_compress = lambda _tokens=None: False
    agent.context_compressor.summary_target_ratio = 0.2
    agent.context_compressor.awaiting_real_usage_after_compression = False
    agent.context_compressor.last_compression_rough_tokens = 0
    agent.compression_idle_compact_after_seconds = 60
    agent.idle_compaction_in_background = False
    agent._idle_gap_anchor_ts = time.time() - 3600
    calls = []
    _compress = agent._compress_context

    def _spy(*args, **kwargs):
        calls.append(kwargs.get("trigger_reason"))
        return _compress(*args, **kwargs)

    agent._compress_context = _spy
    return agent, calls


def test_idle_inplace_compaction_with_persist_override_replays_sent_bytes(tmp_path):
    """Live shape of the 22/22 post-#900 warnings (row 6367794): an IDLE in-place commit wrote the
    prefixed row, the stamp keyed on the preflight-only ``compressed`` flag, guarded on the clean
    override and matched 0 rows. Through the real turn-start path, then a reload."""
    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-idle-inplace"
    db.create_session(sid, source="discord")
    try:
        big = "x" * 4000
        db.append_message(sid, "user", content=big)
        db.append_message(sid, "assistant", content=big)
        history = db.get_messages_as_conversation(sid)
        agent, calls = _idle_in_place_agent(db, sid)
        with patch("hermes_cli.plugins.invoke_hook", return_value=[{"context": "PLUGIN-CTX"}]):
            ctx = _build(agent, user_message=SENT, persist_user_message=CLEAN,
                         conversation_history=history)
        assert calls == ["idle_resume"], calls
        sent = ctx.messages[ctx.current_turn_user_idx]
        assert sent["api_content"] == SENT + "\n\nPLUGIN-CTX"

        reloaded = [m for m in db.get_messages_as_conversation(sid) if m.get("role") == "user"][-1]
        substitute_api_content(reloaded)
        assert reloaded["content"] == sent["api_content"]
    finally:
        db.close()


IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


def test_idle_inplace_compaction_multimodal_row_keeps_the_parts_sent(tmp_path):
    """List-content sibling (outside read F186): an IDLE in-place commit stores the part list;
    ``_append_multimodal_context`` keyed in-place on the preflight-only flag and overwrote the row
    with the text projection, while the request carried the parts. Preflight in-place list turn:
    test_api_content_sidecar.py::...::test_in_place_compaction_multimodal_context_part_survives_reload;
    no-compaction list turn: ...::test_multimodal_turn_sends_persists_and_replays_context_part."""
    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-idle-inplace-mm"
    db.create_session(sid, source="discord")
    turn = [{"type": "text", "text": "what is this"}, IMAGE]
    try:
        big = "x" * 4000
        db.append_message(sid, "user", content=big)
        db.append_message(sid, "assistant", content=big)
        history = db.get_messages_as_conversation(sid)
        agent, calls = _idle_in_place_agent(db, sid)
        with patch("hermes_cli.plugins.invoke_hook", return_value=[{"context": "PLUGIN-CTX"}]):
            ctx = _build(agent, user_message=list(turn), conversation_history=history,
                         summarize_user_message_for_log=lambda _m: "[image]")
        assert calls == ["idle_resume"], calls
        live = ctx.messages[ctx.current_turn_user_idx]["content"]
        assert live == [*turn, {"type": "text", "text": "PLUGIN-CTX"}]
        reloaded = [m for m in db.get_messages_as_conversation(sid) if m.get("role") == "user"][-1]
        substitute_api_content(reloaded)
        assert reloaded["content"] == live
    finally:
        db.close()


def test_no_compaction_turn_start_is_unchanged(tmp_path):
    """Normal-path control through the same turn-start path: no compaction, so the stamp writes no
    row (the turn-start persist inserts clean content + this sidecar), exactly as on main."""
    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-no-compaction-path"
    db.create_session(sid, source="discord")
    try:
        db.append_message(sid, "user", content="earlier")
        db.append_message(sid, "assistant", content="reply")
        history = db.get_messages_as_conversation(sid)
        before = db.get_messages(sid)
        agent = _FakeAgent()
        agent.session_id = sid
        agent._session_db, agent.persistence = db, db._store
        with patch("hermes_cli.plugins.invoke_hook", return_value=[{"context": "PLUGIN-CTX"}]), \
                patch.object(type(db._store.messages), "set_latest_user_api_content", autospec=True,
                             side_effect=type(db._store.messages).set_latest_user_api_content) as spy:
            ctx = _build(agent, user_message=SENT, persist_user_message=CLEAN,
                         conversation_history=history)
        sent = ctx.messages[ctx.current_turn_user_idx]
        assert sent["content"] == SENT
        assert sent["api_content"] == SENT + "\n\nPLUGIN-CTX"
        assert agent.api_content_at_persist == sent["api_content"]
        assert spy.call_count == 0
        assert db.get_messages(sid) == before
    finally:
        db.close()


def _stamp_agent(db, sid, *, in_place):
    return types.SimpleNamespace(
        session_id=sid, _session_db=db, persistence=db._store, _persist_user_message_override=CLEAN,
        _last_compaction_in_place=in_place,
    )


def test_no_inplace_compaction_stamps_the_clean_flushed_row(tmp_path):
    """No in-place compaction: the guard still matches the flushed (clean, override) row, as on main."""
    from agent.turn_context import _stamp_api_content_sidecar

    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-no-compaction"
    db.create_session(sid, source="discord")
    try:
        row_id = db.append_message(sid, "user", content=CLEAN)
        msg = {"role": "user", "content": SENT, "_row_id": row_id}
        _stamp_api_content_sidecar(_stamp_agent(db, sid, in_place=False), [msg], 0, "", "PLUGIN-CTX")
        reloaded = db.get_messages_as_conversation(sid)[-1]
        assert reloaded["content"] == CLEAN
        assert reloaded["api_content"] == SENT + "\n\nPLUGIN-CTX"
    finally:
        db.close()


def test_zero_row_sidecar_update_logs_one_warning(tmp_path, caplog):
    """A sidecar update that matches no row is never silent (either branch)."""
    import logging

    from agent.turn_context import _stamp_api_content_sidecar

    db = SessionDB(db_path=tmp_path / "state.db")
    sid = "sess-zero-row"
    db.create_session(sid, source="discord")
    try:
        row_id = db.append_message(sid, "user", content="racing rewrite changed this row")
        for msg, in_place in (({"role": "user", "content": SENT, "_row_id": row_id}, False),
                              ({"role": "user", "content": SENT}, True)):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="agent.turn_context"):
                _stamp_api_content_sidecar(_stamp_agent(db, sid, in_place=in_place), [msg], 0, "",
                                           "PLUGIN-CTX")
            hits = [r for r in caplog.records if "matched 0 rows" in r.getMessage()]
            assert len(hits) == 1, [r.getMessage() for r in caplog.records]
            assert sid in hits[0].getMessage()
            assert (str(row_id) if not in_place else "latest-active-user") in hits[0].getMessage()
            assert "PLUGIN-CTX" not in hits[0].getMessage()
        assert db.get_messages_as_conversation(sid)[-1].get("api_content") is None
    finally:
        db.close()


# ---------------------------------------------------------------------------------------------
# The route note is the third writer of that row (t_d3198186). Live shape: session
# 20261130_071930_b10f5142, 2026-12-25 07:02:00, "route-note commit failed ... matched no active row":
# the next request of the same turn said "[quoted route note:" where the first had said "[Route note:",
# and the reloaded turn had no note at all, so a prefix-keyed cache wrote the whole transcript twice.
# ---------------------------------------------------------------------------------------------

NOTE = "[Route note: effort none → medium (restored).]"


def _noted_turn(db, sid):
    """An idle in-place commit at turn start, then the first request's note persisted on the user row."""
    db.create_session(sid, source="discord")
    big = "x" * 4000
    db.append_message(sid, "user", content=big)
    db.append_message(sid, "assistant", content=big)
    agent, _calls = _idle_in_place_agent(db, sid)
    with patch("hermes_cli.plugins.invoke_hook", return_value=[{"context": "PLUGIN-CTX"}]):
        ctx = _build(agent, user_message=SENT, persist_user_message=CLEAN,
                     conversation_history=db.get_messages_as_conversation(sid))
    agent._flush_messages_to_session_db = lambda *_a, **_k: True
    state = types.SimpleNamespace(messages=ctx.messages, current_turn_user_idx=ctx.current_turn_user_idx)
    return agent, state, ctx.messages[ctx.current_turn_user_idx]


def _wire(row):
    """The bytes a request carries for a stored or live user row (build_api_messages' two steps)."""
    from agent.message_metadata import recorded_route_note_prefix
    from agent.route_note_ingest import relabel_replayed_user_content
    row = dict(row)
    substitute_api_content(row)
    return relabel_replayed_user_content(row["content"], recorded_route_note_prefix(row))


def test_route_note_lands_on_the_row_an_inplace_compaction_wrote(tmp_path):
    from agent.route_identity import _persist_note
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        agent, state, live = _noted_turn(db, "sess-note-inplace")
        sent = f"{NOTE}\n\n{_wire(live)}"
        _persist_note(agent, state, NOTE)
        assert _wire(live) == sent
        reloaded = [m for m in db.get_messages_as_conversation("sess-note-inplace") if m.get("role") == "user"][-1]
        assert _wire(reloaded) == sent
    finally:
        db.close()


def test_a_route_note_whose_write_fails_still_replays_the_bytes_sent(tmp_path):
    import pytest
    from agent.route_identity import TranscriptWriteFailed, _persist_note
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        agent, state, live = _noted_turn(db, "sess-note-failed")
        sent = f"{NOTE}\n\n{_wire(live)}"
        with patch("agent.session_persistence.write_user_row_content", return_value=0), \
                pytest.raises(TranscriptWriteFailed):
            _persist_note(agent, state, NOTE)
        assert _wire(live) == sent
    finally:
        db.close()
