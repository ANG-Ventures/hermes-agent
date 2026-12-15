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


@pytest.mark.parametrize("turn_start_ingest", [True, False], ids=["live-shape", "control-no-turn-start-ingest"])
def test_midturn_lcm_compaction_next_turn_replays_the_bytes_sent(wire_env, tmp_path, turn_start_ingest):
    make_agent, handler, db, sid = wire_env
    db.create_session(sid, source="discord")
    history = _history()
    for m in history:
        db.append_message(sid, m["role"], content=m.get("content"), tool_calls=m.get("tool_calls"),
                          tool_call_id=m.get("tool_call_id"))
    history = db.get_messages_as_conversation(sid)

    # ── Turn N: a notice turn; one tool round, then a mid-turn compaction, then the answer ──
    agent = make_agent()
    cc = _lcm(agent, sid, tmp_path)
    fired = {"n": 0}

    def _should_compress(_tokens=None):
        # Never at turn start (the preflight still runs and ingests); once after the first call.
        if fired["n"] == 0 and _chat_requests(handler):
            fired["n"] += 1
            return True
        return False

    cc.should_compress = _should_compress
    if not turn_start_ingest:
        # Control: LCM does not see the row before the stamp (no turn-start ingest, so no cached copy).
        cc.should_compress_preflight = lambda _messages: False
    handler.response_queue += [_tc_resp("read_file", '{"file_path": "/nonexistent"}'), _text_resp("done")]
    summary = MagicMock()
    summary.choices = [MagicMock()]
    summary.choices[0].message.content = "compacted summary"
    summary.usage = None
    with patch("agent.auxiliary_client.call_llm", return_value=summary):
        agent.run_conversation(SENT, conversation_history=history, task_id="n",
                               persist_user_message=CLEAN, persist_user_display_kind="internal_notification")
    assert fired["n"] == 1 and cc.compression_count > 0, "mid-turn compaction did not run"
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
