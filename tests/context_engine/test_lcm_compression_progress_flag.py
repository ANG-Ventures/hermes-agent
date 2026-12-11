"""LCMEngine.compress() reports whether it made progress (t_d28c7380).

The host arms the in-turn rearm latch only when the engine's
``_last_compression_made_progress`` is true (agent/conversation_compression.py).
Before this flag existed LCM never set it, so a long tool turn under LCM got at
most ``compression.max_attempts`` compactions and then grew until the provider
refused it. Only a real ``compacted`` result counts as progress.
"""

import plugins.context_engine.lcm.engine as lcm_engine
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.tokens import count_messages_tokens


def _engine(tmp_path):
    config = LCMConfig(
        database_path=str(tmp_path / "lcm.db"),
        fresh_tail_count=1,
        leaf_chunk_tokens=1,
        context_threshold=0.01,
        fresh_tail_token_budget_enabled=False,
    )
    engine = LCMEngine(config=config, hermes_home=str(tmp_path))
    engine.update_model("unit-test-model", 100_000, provider="unit-test")
    engine.on_session_start(
        "session-1",
        hermes_home=str(tmp_path),
        model="unit-test-model",
        provider="unit-test",
        context_length=100_000,
        platform="pytest",
    )
    return engine


def _messages():
    msgs = [{"role": "system", "content": "You are testing LCM."}]
    for i in range(6):
        msgs.append({"role": "user", "content": f"question {i} " + "x " * 200})
        msgs.append({"role": "assistant", "content": f"answer {i} " + "y " * 200})
    return msgs


def test_compacted_result_reports_progress(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))
    messages = _messages()

    out = engine.compress(messages, current_tokens=count_messages_tokens(messages))

    assert engine._last_compression_status == "compacted"
    assert len(out) < len(messages)
    assert engine._last_compression_made_progress is True


def test_no_progress_compaction_clears_a_previous_progress_verdict(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))
    messages = _messages()
    out = engine.compress(messages, current_tokens=count_messages_tokens(messages))
    assert engine._last_compression_made_progress is True

    # Nothing left outside the fresh tail: this pass changes nothing.
    again = engine.compress(out, current_tokens=count_messages_tokens(out))

    assert engine._last_compression_status != "compacted"
    assert len(again) == len(out)
    assert engine._last_compression_made_progress is False


def test_empty_noop_reports_no_progress(tmp_path):
    engine = _engine(tmp_path)
    engine._last_compression_made_progress = True

    engine.compress([])

    assert engine._last_compression_status == "noop"
    assert engine._last_compression_made_progress is False


def test_fail_open_reports_no_progress(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    engine._last_compression_made_progress = True
    messages = _messages()

    def _raise_summary(*_args, **_kwargs):
        raise RuntimeError("summary exploded")

    monkeypatch.setattr(engine, "_summarize_leaf_chunk_with_rescue", _raise_summary)

    returned = engine.compress(messages, current_tokens=count_messages_tokens(messages))

    assert returned == messages
    assert engine._last_compression_status == "degraded_fail_open"
    assert engine._last_compression_made_progress is False


def test_usage_reading_consumes_the_rearm_latch(tmp_path):
    """Only the first reading after a completed compaction may rearm the budget.

    The host arms ``_verify_compaction_cleared_threshold`` on a compaction that made
    progress and reads it before ``update_from_response``. If LCM kept it, a later
    no-progress compaction followed by a reading just under the threshold would rearm
    the budget again, and a turn of no-op compactions would not run out of attempts.
    """
    engine = _engine(tmp_path)
    engine._verify_compaction_cleared_threshold = True  # host arms it after progress

    engine.update_from_response({"prompt_tokens": 1_000, "completion_tokens": 10, "total_tokens": 1_010})

    assert engine._verify_compaction_cleared_threshold is False
