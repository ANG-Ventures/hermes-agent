"""Preflight compaction must not wait forever for a provider reading it keeps discarding.

Scratch-home run 2026-12-10 (gemini-bridge declared at 200,000 tokens, a fake bridge that reports
summed usage): every reply's prompt figure exceeded the window, so turn_usage discarded each one
(usage_anchor.implausible_prompt_reading -> exceeds_window). No anchor, no real reading, and the
provider does send usage, so should_defer_preflight_to_real_usage() deferred every over-threshold
rough estimate "to the next response". The next response was discarded too; the session grew
uncompacted until the provider answered HTTP 413 at 848 KB.

A discarded reading is no reading: from then on the local estimate decides, the same as for a
provider that omits usage (#2153). A later plausible reading restores the deferral.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from openai import OpenAI

from run_agent import AIAgent
from hermes_state import SessionDB

CTX = 200_000
THRESHOLD = 100_000


def _config() -> dict:
    return {
        "compression": {"enabled": True, "threshold": 0.50, "target_ratio": 0.20,
                        "protect_first_n": 3, "protect_last_n": 20},
        "prompt_caching": {"cache_ttl": "5m"},
        "sessions": {},
        "bedrock": {},
    }


def _response(prompt_tokens: int):
    msg = SimpleNamespace(content="done", reasoning_content=None, reasoning=None, tool_calls=None)
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=50,
                            total_tokens=prompt_tokens + 50)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                           model="test/model", usage=usage)


def _make_agent(monkeypatch, tmp_path: Path) -> AIAgent:
    from hermes_cli import config as config_mod

    monkeypatch.setattr(config_mod, "load_config", _config)
    monkeypatch.setattr(config_mod, "load_config_readonly", _config)
    monkeypatch.setattr("agent.model_metadata.fetch_model_metadata", lambda: {})
    monkeypatch.setattr("agent.usage_pricing.fetch_model_metadata", lambda: {})
    db = SessionDB(db_path=tmp_path / "state.db")
    with (
        contextlib.redirect_stdout(io.StringIO()),
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(base_url="https://openrouter.ai/api/v1", api_key="test-key",
                        model="test/model", enabled_toolsets=[], disabled_toolsets=[],
                        quiet_mode=True, skip_memory=True, skip_context_files=True,
                        session_db=db, session_id="implausible-usage-preflight")
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent._disable_streaming = True
    agent.tool_delay = 0
    agent.save_trajectories = False
    comp = agent.context_compressor
    comp.context_length = CTX
    comp.threshold_tokens = THRESHOLD
    return agent


def _turn(agent, history, *, estimate: int, reported_prompt: int):
    """One run_conversation turn whose request estimates ``estimate`` tokens and whose reply
    reports ``reported_prompt``. Returns (result, compress_calls)."""
    compress_calls = []

    def _fake_compress(messages, system_message, **_kwargs):
        compress_calls.append(len(messages))
        return messages[:2] + messages[-4:], "compressed prompt"

    agent.client.chat.completions.create.return_value = _response(reported_prompt)
    with (
        patch("agent.turn_context.estimate_request_tokens_rough", return_value=estimate),
        patch.object(agent, "_compress_context", side_effect=_fake_compress),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello", conversation_history=history)
    return result, compress_calls


def _history(n=60):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(n)]


def test_preflight_compacts_on_estimate_once_every_reading_is_implausible(monkeypatch, tmp_path):
    agent = _make_agent(monkeypatch, tmp_path)
    try:
        # Turn 1: under threshold; the bridge reports a summed figure past the window -> discarded.
        result, calls = _turn(agent, _history(), estimate=60_000, reported_prompt=260_000)
        assert result["completed"] is True and calls == []
        comp = agent.context_compressor
        assert comp.last_real_prompt_tokens == 0, "summed figure adopted as a real reading"
        assert agent._usage_anchor is None

        # Turn 2: the local estimate crosses the threshold but is still inside the window. Every
        # provider reading so far was discarded, so waiting for "the next response" waits forever:
        # compaction must fire now, before the request exceeds the window.
        result, calls = _turn(agent, result["messages"], estimate=150_000, reported_prompt=380_000)
        assert 150_000 < CTX
        assert calls, "preflight deferred to a provider reading that is always discarded"
    finally:
        agent.close()


def test_plausible_reading_restores_deferral(monkeypatch, tmp_path):
    agent = _make_agent(monkeypatch, tmp_path)
    try:
        comp = agent.context_compressor
        result, _ = _turn(agent, _history(), estimate=60_000, reported_prompt=260_000)
        assert comp.should_defer_preflight_to_real_usage(150_000) is False
        # A plausible reading re-establishes the provider as the judge of context pressure.
        result, _ = _turn(agent, result["messages"], estimate=60_000, reported_prompt=61_000)
        assert comp.last_real_prompt_tokens == 61_000
        assert comp.should_defer_preflight_to_real_usage(150_000) is True
    finally:
        agent.close()


@pytest.mark.parametrize("subcalls", [1, 2], ids=["per-request", "summed"])
def test_long_lcm_tool_turn_does_not_hit_413(monkeypatch, tmp_path, caplog, subcalls):
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine

    window = 50_000
    body_limit = 175_000

    def no_network(*_args, **_kwargs):
        pytest.fail("unexpected real HTTP request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    statuses = []
    rounds = 0
    billed_prompt = 0

    def respond(request):
        nonlocal rounds, billed_prompt
        if len(request.content) > body_limit:
            statuses.append(413)
            return httpx.Response(413, json={"error": {
                "message": "Prompt too large", "type": "invalid_request_error",
                "code": "prompt_too_large",
            }})
        statuses.append(200)
        # The bridge executes the same prompt twice (e.g. a retry), then reports the sum.
        prompt = (len(request.content) * 2 // 7) * subcalls
        billed_prompt += prompt
        if rounds == 16:
            message = {"role": "assistant", "content": "done"}
            finish_reason = "stop"
        else:
            rounds += 1
            message = {"role": "assistant", "tool_calls": [{
                "id": f"call_{rounds}", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]}
            finish_reason = "tool_calls"
        return httpx.Response(200, json={
            "id": f"completion-{len(statuses)}", "object": "chat.completion",
            "created": 0, "model": "test/model",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": 10, "total_tokens": prompt + 10},
        })

    def read_file(assistant_message, messages, *_args):
        messages.append({"role": "tool", "tool_call_id": assistant_message.tool_calls[0].id,
                         "content": "lorem ipsum " * 4166})

    agent = _make_agent(monkeypatch, tmp_path)
    engine = LCMEngine(config=LCMConfig(context_threshold=0.7, leaf_chunk_tokens=200),
                       hermes_home=str(tmp_path))
    engine.update_model(agent.model, window)
    engine.on_session_start(agent.session_id)
    agent.context_compressor = engine
    agent.max_compression_attempts = 3
    agent.valid_tool_names = {"read_file"}

    def make_client(**_kwargs):
        return OpenAI(api_key="test-key", base_url="https://provider.invalid/v1", max_retries=0,
                      http_client=httpx.Client(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(agent, "_create_request_openai_client", make_client)
    monkeypatch.setattr(agent, "_execute_tool_calls", read_file)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **kw: None)
    monkeypatch.setattr("agent.turn_preflight.ensure_compression_feasibility_checked", lambda *_: None)
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda *a, **kw: None)
    monkeypatch.setattr("plugins.context_engine.lcm.engine.summarize_with_escalation",
                        lambda **kw: ("Earlier files were read.", 5))
    try:
        result = agent.run_conversation("Read the next batch of files.")
        assert result["completed"] and result["final_response"] == "done", (
            f"HTTP {statuses}; {result['final_response']}"
        )
        assert statuses == [200] * 17
        assert agent.session_prompt_tokens == billed_prompt
        local_rearm = "Compression budget rearmed after recovery: local estimate="
        assert (local_rearm in caplog.text) == (subcalls == 2)
    finally:
        agent.close()
