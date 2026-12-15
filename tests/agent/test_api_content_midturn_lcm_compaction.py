"""Mid-turn LCM compaction drops the current turn's api_content sidecar (t_1bd794a7, step 1 repro).

Live shape (default gateway, 12-14, 27 signatures; e.g. session dbe0955f rows 6443022 -> 6443297):
a notice turn (display_kind=internal_notification, timestamped wire text, clean persist override)
is stamped and flushed at turn start with its sidecar. LCM's turn-start ``should_compress_preflight``
ingested the row BEFORE the stamp and cached a copy of it. A mid-turn compaction (pre_api_pressure
or threshold) then served that cached copy as the fresh-tail row: no ``api_content``, no
``message_uid``. ``archive_and_compact`` stored it with ``api_content = NULL``, so the next turn
replays the message bare and the prompt-cache prefix breaks at that row.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from tests.agent.test_api_content_sidecar import (  # noqa: F401  (wire_env is a fixture)
    _chat_requests, _tc_resp, _text_resp, wire_env,
)

SENT = "[Mon 2026-12-14 05:51:35 PST] [ASYNC DELEGATION BATCH COMPLETE - deleg_x] notice body"
CLEAN = "[ASYNC DELEGATION BATCH COMPLETE - deleg_x] notice body"


def _history():
    big = " ".join(f"w{j}" for j in range(700))
    rows = []
    for i in range(8):
        calls = [{"id": f"call_{i}_{k}", "type": "function",
                  "function": {"name": "read_file", "arguments": "{}"}} for k in range(2)]
        rows += [{"role": "user", "content": f"u{i} {big}"},
                 {"role": "assistant", "content": "", "tool_calls": calls},
                 *({"role": "tool", "tool_call_id": c["id"], "content": f"result {c['id']} {big}"} for c in calls),
                 {"role": "assistant", "content": "Done."}]
    return rows


def _lcm(agent, sid, tmp_path):
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine

    cc = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), fresh_tail_count=8,
                                    leaf_chunk_tokens=1, context_threshold=0.9),
                   hermes_home=str(tmp_path))
    cc.update_model("test-model", 200_000, provider="unit-test")
    cc.on_session_start(sid, hermes_home=str(tmp_path), model="test-model", provider="unit-test",
                        context_length=200_000, platform="pytest")
    cc._fresh_tail_token_budget = 0  # the fixed fresh_tail_count, not a token-sized tail of a 200K window
    agent.context_compressor = cc
    agent.compression_enabled = True
    return cc


def _sent_copy(req):
    hits = [m["content"] for m in req["messages"]
            if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].startswith(SENT)]
    assert len(hits) == 1, hits
    return hits[0]


import pytest


@pytest.mark.parametrize(("engine", "trigger", "times"), [
    ("lcm", "threshold", 1), ("lcm", "pre_api_pressure", 1), ("lcm", "threshold", 2),
    ("lcm-no-turn-start-ingest", "threshold", 1), ("builtin", "threshold", 1), ("lcm-cli-staged", "threshold", 1),
], ids=["live-shape", "live-shape-pre-api-pressure", "two-midturn-compactions", "control-no-turn-start-ingest",
        "builtin-compressor", "classic-cli-staged-row"])
def test_midturn_lcm_compaction_next_turn_replays_the_bytes_sent(
        wire_env, tmp_path, monkeypatch, caplog, engine, trigger, times):
    make_agent, handler, db, sid = wire_env
    db.create_session(sid, source="discord")
    history = _history()
    for m in history:
        db.append_message(sid, m["role"], content=m.get("content"), tool_calls=m.get("tool_calls"),
                          tool_call_id=m.get("tool_call_id"))
    history = db.get_messages_as_conversation(sid)

    # ── Turn N: a notice turn; one tool round, then a mid-turn compaction, then the answer ──
    agent = make_agent()
    if engine == "builtin":
        cc = agent.context_compressor
        agent.compression_enabled = True
    else:
        cc = _lcm(agent, sid, tmp_path)
    if engine == "lcm-cli-staged":
        # Prism f35a537021be: the classic CLI stages a timestamped row with NO uid and the turn reuses that dict.
        from agent.message_metadata import stamp_message_timestamp
        staged = stamp_message_timestamp({"role": "user", "content": CLEAN})
        agent._pending_cli_user_message = staged
    fired = {"n": 0}

    def _should_compress(_tokens=None):
        # Never at turn start (the preflight still runs and ingests); once after each of the first *times* calls.
        if fired["n"] < len(_chat_requests(handler)) <= times:
            fired["n"] += 1
            return True
        return False

    if trigger == "threshold":
        cc.should_compress = _should_compress
    else:  # the pre-API request-pressure gate (turn_preflight.py), before the second call
        cc.should_compress = lambda _tokens=None: False
        monkeypatch.setattr("agent.turn_preflight._should_compress_request",
                            lambda *_a, **_k: _should_compress())
    if engine == "lcm-no-turn-start-ingest":
        # Control: LCM does not see the row before the stamp (no turn-start ingest, so no cached copy).
        cc.should_compress_preflight = lambda _messages: False
    reasons = []
    _orig_compress = agent._compress_context

    def _recording_compress(*a, **k):
        reasons.append(k.get("trigger_reason"))
        return _orig_compress(*a, **k)

    agent._compress_context = _recording_compress
    import agent.turn_context as tc
    carried, _orig_carry = [], getattr(tc, "carry_turn_sidecar_into_compacted", None)  # absent at base

    def _recording_carry(ag, compressed):
        # Non-staged (gateway) input: the engine's pre-stamp copy must carry the anchor's uid, minted at creation.
        anchor = ag._turn_user_row
        carried.append([m.get("message_uid") == anchor["message_uid"] for m in compressed
                        if m is not anchor and m.get("role") == "user" and m.get("content") == SENT])
        return _orig_carry(ag, compressed)

    monkeypatch.setattr(tc, "carry_turn_sidecar_into_compacted", _recording_carry, raising=False)
    handler.response_queue += [_tc_resp("read_file", '{"file_path": "/nonexistent"}')] * times + [_text_resp("done")]
    summary = MagicMock()
    summary.choices = [MagicMock()]
    summary.choices[0].message.content = "compacted summary"
    summary.usage = None
    with patch("agent.auxiliary_client.call_llm", return_value=summary), \
            caplog.at_level("WARNING", logger="agent.turn_context"):
        agent.run_conversation(SENT, conversation_history=history, task_id="n",
                               persist_user_message=CLEAN, persist_user_display_kind="internal_notification")
    assert fired["n"] == times and cc.compression_count > 0, "mid-turn compaction did not run"
    assert len(reasons) == times and reasons[0] == trigger, reasons  # a 2nd may come via the pre-API gate
    assert "api_content not carried" not in caplog.text
    assert agent._last_compaction_in_place is True
    sent_n = _sent_copy(_chat_requests(handler)[-1])
    assert sent_n == SENT + "\n\nPLUGIN-CTX"  # the turn sent the injected context after the compaction

    # ── Turn N+1: history reloaded from the store ──
    handler.captured_requests = []
    handler.response_queue[:] = [_text_resp("second")]
    agent2 = make_agent()
    agent2.compression_enabled = False
    agent2.run_conversation("next question", conversation_history=db.get_messages_as_conversation(sid),
                            task_id="n1")
    replayed = _sent_copy(_chat_requests(handler)[0])
    assert replayed == sent_n, f"next turn resent {len(replayed)} B, the turn sent {len(sent_n)} B"
    if engine in ("lcm", "lcm-cli-staged"):
        assert carried and carried[0] == [True], carried  # the turn-start copy carries this turn's uid


# ── carry_turn_sidecar_into_compacted, unit arms ──

class _Agent:
    session_id = "sess-unit"

    def __init__(self, anchor):
        self._turn_user_row = anchor


def _anchor(**extra):
    return {"role": "user", "content": SENT, "api_content": SENT + "\n\nCTX", "message_uid": "uid-anchor", **extra}


def _warned(caplog):
    return "api_content not carried into the compacted copy of the current turn" in caplog.text


def _carry(anchor, compressed, caplog):
    from agent.turn_context import carry_turn_sidecar_into_compacted

    with caplog.at_level("WARNING", logger="agent.turn_context"):
        carry_turn_sidecar_into_compacted(_Agent(anchor), compressed)


def test_carry_stamps_the_one_row_carrying_the_anchor_uid(caplog):
    """Non-staged and staged input alike: the copy carries the anchor's uid (minted at creation)."""
    copy = {"role": "user", "content": SENT, "message_uid": "uid-anchor"}
    earlier = {"role": "user", "content": SENT, "message_uid": "uid-earlier"}
    _carry(_anchor(), [earlier, {"role": "assistant", "content": "ok"}, copy], caplog)
    assert copy == {"role": "user", "content": SENT, "api_content": SENT + "\n\nCTX", "message_uid": "uid-anchor"}
    assert earlier == {"role": "user", "content": SENT, "message_uid": "uid-earlier"}
    assert not _warned(caplog)


def test_carry_prism_repro_uidless_older_row_beside_a_stamped_copy_is_untouched(caplog):
    """Prism 693a5b3f3aa4 at eee19b1a16fd: an older identical row with NO uid, and this turn's copy already
    stamped. Nothing is written and nothing is logged."""
    older = {"role": "user", "content": SENT}
    copy = dict(_anchor())
    _carry(_anchor(), [older, {"role": "assistant", "content": "ok"}, copy], caplog)
    assert older == {"role": "user", "content": SENT}
    assert copy == _anchor()
    assert not _warned(caplog)


def test_carry_earlier_identical_history_row_with_its_own_uid_is_untouched(caplog):
    """F201 C1: this turn's copy is absent; an earlier turn's row with the same content carries its own uid."""
    earlier = {"role": "user", "content": SENT, "message_uid": "uid-earlier"}
    _carry(_anchor(), [earlier, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "summary"}], caplog)
    assert earlier == {"role": "user", "content": SENT, "message_uid": "uid-earlier"}
    assert not _warned(caplog)


def test_carry_unidentifiable_stale_copy_is_logged_not_written(caplog):
    """No row carries the anchor's uid, and a uid-less sidecar-less row equals the anchor: a copy the uid
    never reached. Logged, never written."""
    stale = {"role": "user", "content": SENT}
    _carry(_anchor(), [stale], caplog)
    assert stale == {"role": "user", "content": SENT}
    assert _warned(caplog) and "(0 rows carry its uid)" in caplog.text


def test_carry_two_rows_with_the_anchor_uid_untouched_and_warns(caplog):
    a = {"role": "user", "content": SENT, "message_uid": "uid-anchor"}
    b = dict(a)
    _carry(_anchor(), [a, b], caplog)
    assert a == b == {"role": "user", "content": SENT, "message_uid": "uid-anchor"}
    assert "(2 rows carry its uid)" in caplog.text


def test_carry_row_with_the_anchor_uid_but_other_content_is_not_written(caplog):
    """A merge survivor can take the anchor's uid (record_absorbed_message, dropped_leads) with merged text:
    the anchor's sidecar does not describe that row."""
    merged = {"role": "user", "content": SENT + "\n\nother", "message_uid": "uid-anchor"}
    _carry(_anchor(), [merged], caplog)
    assert merged == {"role": "user", "content": SENT + "\n\nother", "message_uid": "uid-anchor"}
    assert "(1 rows carry its uid)" in caplog.text


def test_carry_copy_already_with_a_sidecar_is_not_overwritten(caplog):
    row = {"role": "user", "content": SENT, "api_content": "older bytes", "message_uid": "uid-anchor"}
    _carry(_anchor(), [row], caplog)
    assert row == {"role": "user", "content": SENT, "api_content": "older bytes", "message_uid": "uid-anchor"}
    assert not _warned(caplog)


def test_carry_no_uid_or_no_sidecar_on_the_anchor_or_anchor_in_set_changes_nothing(caplog):
    copy = {"role": "user", "content": SENT}
    anchor = _anchor()
    for a, compressed in ((_anchor(message_uid=None), [copy]), ({"role": "user", "content": SENT,
                          "message_uid": "uid-anchor"}, [copy]), (None, [copy]), (anchor, [copy, anchor])):
        _carry(a, compressed, caplog)
    assert copy == {"role": "user", "content": SENT}
    assert caplog.text == ""


def test_stage_turn_user_message_mints_the_uid_on_a_fresh_row():
    from agent.turn_context import _stage_turn_user_message

    class _A:
        _pending_cli_user_message = None

    user_msg, _ = _stage_turn_user_message(_A(), SENT, CLEAN, None, None, None, None)
    assert isinstance(user_msg.get("message_uid"), str) and user_msg["message_uid"]
