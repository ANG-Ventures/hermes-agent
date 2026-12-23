"""A compaction is graded on two estimates of the SAME request.

``compress_context`` sized the request before a compaction without the built system prompt (live callers
pass ``system_message=None``) and, for ``/compress here N``, without the kept tail, while the size after it
had both. A pass that really shrank the request by more than 10% then read as growth and took an
anti-thrash strike. The passes here run through the real ``_compress_context``; only the summary text and
the built system prompt are stubbed.
"""

from __future__ import annotations

import pytest

from agent.conversation_compression_manual import CompressRequest, compress_now
from agent.model_metadata import estimate_request_tokens_rough
from hermes_state import SessionDB
from tests.agent.test_compaction_failed_summary_donepath import _build_real_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

SID = "SCORE"
BIG_PROMPT = "rule " * 20_000  # about 25K tokens


def _agent(threshold_tokens, *, db=None, prompt="short prompt", in_place=True):
    agent = _build_real_agent(db, SID)
    agent.compression_in_place = in_place
    agent._build_system_prompt = lambda *a, **k: prompt
    agent._cached_system_prompt = prompt
    compressor = agent.context_compressor
    compressor.protect_last_n = 2
    compressor.threshold_tokens = threshold_tokens
    compressor._generate_summary = lambda *a, **k: "summary of the middle"
    return agent


def _rows(middle_words, tail_words=10_000, turn=0):
    """Ten exchanges that can be summarized, then one large exchange that always stays."""
    rows = [{"role": role, "content": f"{turn} {i} " + "mid " * middle_words}
            for i in range(10) for role in ("user", "assistant")]
    return [*rows, {"role": "user", "content": "recent " * tail_words},
            {"role": "assistant", "content": "reply " * tail_words}]


def _size(agent, messages):
    """The whole request, as the provider receives it."""
    return estimate_request_tokens_rough(
        messages, system_prompt=agent._cached_system_prompt, tools=agent.tools or None)


def _compact(agent, messages):
    """One automatic pass; returns (request before, request after)."""
    before = _size(agent, messages)
    assert agent.context_compressor.should_compress(before)
    after, _prompt = agent._compress_context(messages, None, approx_tokens=before)
    return before, _size(agent, after)


def test_passes_that_really_save_leave_no_strike_and_the_next_turn_still_compacts():
    agent = _agent(50_000, prompt=BIG_PROMPT)
    try:
        compressor = agent.context_compressor
        for turn in range(2):
            before, after = _compact(agent, _rows(800, turn=turn))
            assert after >= compressor.threshold_tokens and (before - after) / before > 0.10
            assert compressor._ineffective_compression_count == 0
        before, after = _compact(agent, _rows(800, turn=2))
        assert after < before * 0.9
    finally:
        agent.close()


@pytest.mark.parametrize("middle_words, strikes", [(800, 1), (50, 2)], ids=["really_saved", "useless"])
def test_strikes_after_one_pass_and_one_real_reading_over_the_trigger(middle_words, strikes):
    """The reading always adds one strike; the score adds its own only when the pass was useless."""
    agent = _agent(50_000, prompt=BIG_PROMPT)
    try:
        before, after = _compact(agent, _rows(middle_words))
        assert ((before - after) / before > 0.10) is (strikes == 1)
        agent.context_compressor.update_from_response({"prompt_tokens": after})
        assert agent.context_compressor._ineffective_compression_count == strikes
    finally:
        agent.close()


def _keep_tail_compress(tmp_path, *, in_place, middle_words, tail_words, threshold_tokens):
    """``/compress here 1`` on a stored session; returns (request before, request after, strikes)."""
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(SID, source="cli")
    for row in _rows(middle_words, tail_words):
        db.append_message(SID, row["role"], row["content"])
    history = db.get_messages_as_conversation(SID)
    agent = _agent(threshold_tokens, db=db, in_place=in_place)
    try:
        result = compress_now(agent, history, CompressRequest(partial=True, keep_last=1))
        assert agent._last_compaction_in_place is in_place
        assert result.after_messages[-1]["content"] == history[-1]["content"]
        return (_size(agent, history), _size(agent, result.after_messages),
                agent.context_compressor._ineffective_compression_count)
    finally:
        agent.close()
        db.close()


def test_keep_tail_compress_that_really_saves_adds_no_strike(tmp_path):
    before, after, strikes = _keep_tail_compress(
        tmp_path, in_place=True, middle_words=1_500, tail_words=20_000, threshold_tokens=50_000)
    assert after >= 50_000 and (before - after) / before > 0.10
    assert strikes == 0


def test_rotating_keep_tail_compress_does_not_count_the_tail_as_saved(tmp_path):
    """Rotation returns the head alone, so a tail added only to the size before would read as a saving."""
    before, after, strikes = _keep_tail_compress(
        tmp_path, in_place=False, middle_words=10, tail_words=20_000, threshold_tokens=1)
    assert (before - after) / before < 0.10
    assert strikes == 1
