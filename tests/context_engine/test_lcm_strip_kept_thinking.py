"""A compaction replaces the start of the conversation, so the thinking signed against it is dead: LCM strips it
from the turns it keeps, as the built-in compressor does (t_e46cb4ed)."""

import copy

import pytest

import agent.preserved_thinking as pt
import plugins.context_engine.lcm.engine as lcm_engine
from agent.anthropic_adapter import build_anthropic_kwargs
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.tokens import count_messages_tokens

RELAY = "http://127.0.0.1:18810/anthropic"
MODEL = "claude-opus-5-6"
THINKING = ("thinking", "redacted_thinking")


@pytest.fixture
def make_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_load_providers_config", lambda: {"relay": {"preserve_thinking": True}, "other": {}})
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))
    engines = []

    def make(provider="relay", **config):
        engine = lcm_engine.LCMEngine(config=LCMConfig(**{
            "database_path": str(tmp_path / "lcm.db"), "fresh_tail_count": 6, "leaf_chunk_tokens": 1,
            "context_threshold": 0.01, "fresh_tail_token_budget_enabled": False, **config,
        }), hermes_home=str(tmp_path))
        engine.update_model(MODEL, 100_000, base_url=RELAY, provider=provider)
        engine.on_session_start("s1", hermes_home=str(tmp_path), context_length=100_000, platform="pytest")
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.shutdown()


def _tool_turn(i):
    """An assistant turn as the Anthropic transport stores it, then its result."""
    signed = {"type": "thinking", "thinking": f"plan {i}", "signature": f"sig-{i}"}
    sealed = {"type": "redacted_thinking", "data": f"sealed-{i}"}
    return [
        {"role": "assistant", "content": f"looking {i}", "reasoning": f"plan {i}", "reasoning_content": f"plan {i}",
         "tool_calls": [{"id": f"toolu_{i}", "type": "function",
                         "function": {"name": "read_file", "arguments": '{"path": "a"}'}}],
         "reasoning_details": [signed, sealed],
         "anthropic_content_blocks": [
             signed, {"type": "text", "text": f"looking {i}"}, sealed,
             {"type": "tool_use", "id": f"toolu_{i}", "name": "read_file", "input": {"path": "a"}}]},
        {"role": "tool", "tool_call_id": f"toolu_{i}", "content": f"result {i}"},
    ]


def _history():
    """Old turns, then a tool loop that still waits for the model: the last assistant turn has a result after it."""
    rows = [{"role": "system", "content": "You are testing LCM."}]
    for i in range(6):
        rows += [{"role": "user", "content": f"question {i} " + "x " * 200},
                 {"role": "assistant", "content": f"answer {i} " + "y " * 200,
                  "reasoning_details": [{"type": "thinking", "thinking": "old", "signature": f"old-{i}"}]}]
    return [*rows, {"role": "user", "content": "do it"}, *_tool_turn(1), *_tool_turn(2)]


def _carried(rows):
    return [b for m in rows for key in ("reasoning_details", "anthropic_content_blocks")
            for b in m.get(key) or [] if b["type"] in THINKING]


def _wire(rows):
    return build_anthropic_kwargs(
        MODEL, copy.deepcopy(rows), [{"type": "function", "function": {"name": "read_file", "parameters": {}}}], 1024,
        {"effort": "medium"}, base_url=RELAY, preserve_thinking=True, thinking_window="contiguous")


def test_kept_turns_lose_their_thinking_and_stay_a_valid_tool_loop(make_engine):
    messages = _history()
    before = copy.deepcopy(messages)
    engine = make_engine()

    out = engine.compress(messages, current_tokens=count_messages_tokens(messages))

    assert engine._last_compression_status == "compacted" and len(out) < len(messages)
    assert _carried(messages) and _carried(out) == []
    assert messages == before, "the caller's rows were mutated"
    request = _wire(out)
    assert request["thinking"]["type"] == "adaptive"  # the mode in which no turn has to open with thinking
    loop = request["messages"][-4:]
    assert [m["role"] for m in loop] == ["assistant", "user", "assistant", "user"]
    for i, (call, result) in enumerate(zip(loop[::2], loop[1::2]), start=1):
        assert [{k: v for k, v in b.items() if k != "cache_control"} for b in call["content"]] == [
            {"type": "text", "text": f"looking {i}"},
            {"type": "tool_use", "id": f"toolu_{i}", "name": "read_file", "input": {"path": "a"}}]
        assert [(b["type"], b["tool_use_id"]) for b in result["content"]] == [("tool_result", f"toolu_{i}")]


def test_a_pass_that_changes_nothing_keeps_every_block(make_engine):
    messages = _history()
    engine = make_engine(leaf_chunk_tokens=50_000)
    out = engine.compress(messages, current_tokens=10)
    assert engine._last_compression_status == "noop"
    assert _carried(out) == _carried(messages)


def test_a_cleaned_up_row_costs_only_the_turns_from_there_on(make_engine):
    messages = [*_history()[:-2], {"role": "assistant", "content": "<think>hm</think>noted"},
                {"role": "user", "content": "go on"}, *_tool_turn(2)]
    engine = make_engine(leaf_chunk_tokens=50_000)
    out = engine.compress(messages, current_tokens=10)
    assert engine._last_compression_status == "sanitized"
    assert _carried(out) == _carried(messages[:-2]) != []


def test_a_later_pass_that_rewrites_the_summary_row_strips_the_newer_turns(make_engine):
    """No new summary: the preserved objective leaves the summary row, so what was signed after it is dead."""
    engine = make_engine()
    messages = _history()
    out = engine.compress(messages, current_tokens=count_messages_tokens(messages)) + _tool_turn(3)
    engine._config.leaf_chunk_tokens = 50_000
    again = engine.compress(out, current_tokens=10)
    assert engine._last_compression_status == "sanitized" and again[1]["content"] != out[1]["content"]
    assert _carried(out) and _carried(again) == []


def test_a_route_that_does_not_replay_signed_thinking_is_left_alone(make_engine):
    messages = _history()
    out = make_engine("other").compress(messages, current_tokens=count_messages_tokens(messages))
    assert _carried(out) == _carried(messages[-6:])


def test_dropping_old_rows_without_a_summary_strips_too(make_engine):
    """Overflow recovery replaces the start as well; it writes no summary node."""
    messages = _history()
    engine = make_engine(fresh_tail_count=len(_history()), max_assembly_tokens=400)
    out = engine.compress(messages, current_tokens=count_messages_tokens(messages))
    assert engine._last_compression_status == "overflow_recovery" and len(out) < len(messages)
    assert any(m.get("tool_calls") for m in out) and _carried(out) == []
