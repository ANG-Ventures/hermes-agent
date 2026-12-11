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

from agent.turn_context import substitute_api_content
from hermes_state import SessionDB
from tests.agent.test_api_content_sidecar import _FakeAgent, _build

SENT = "[Thu 2026-12-10 22:15:21 PST] [Continuing toward your standing goal]\nGoal: x"
CLEAN = "[Continuing toward your standing goal]\nGoal: x"


def _in_place_preflight_agent(db, sid):
    agent = _FakeAgent()
    agent.session_id = sid
    agent._session_db = db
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
        # compress_context in in_place mode: archive_and_compact inserts the compacted set,
        # including the surviving copy of this turn's LIVE user dict, before the stamp.
        compacted = [{"role": "assistant", "content": "compaction summary"}, dict(messages[-1])]
        db.archive_and_compact(sid, compacted)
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
                patch.object(db, "set_latest_user_api_content", wraps=db.set_latest_user_api_content) as spy:
            ctx = _build(agent, user_message=SENT, persist_user_message=CLEAN,
                         conversation_history=history)
        assert spy.call_count == 1, "positional branch was not exercised"
        sent = ctx.messages[ctx.current_turn_user_idx]
        reloaded = [m for m in db.get_messages_as_conversation(sid) if m.get("role") == "user"][-1]
        substitute_api_content(reloaded)
        assert reloaded["content"] == sent["api_content"] == SENT + "\n\nPLUGIN-CTX"
    finally:
        db.close()


def _stamp_agent(db, sid, *, in_place):
    return types.SimpleNamespace(
        session_id=sid, _session_db=db, _persist_user_message_override=CLEAN,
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
        _stamp_api_content_sidecar(_stamp_agent(db, sid, in_place=False), [msg], 0, "", "PLUGIN-CTX",
                                   preflight_compressed=False)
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
                                           "PLUGIN-CTX", preflight_compressed=in_place)
            hits = [r for r in caplog.records if "matched 0 rows" in r.getMessage()]
            assert len(hits) == 1, [r.getMessage() for r in caplog.records]
            assert sid in hits[0].getMessage()
            assert (str(row_id) if not in_place else "latest-active-user") in hits[0].getMessage()
            assert "PLUGIN-CTX" not in hits[0].getMessage()
        assert db.get_messages_as_conversation(sid)[-1].get("api_content") is None
    finally:
        db.close()
