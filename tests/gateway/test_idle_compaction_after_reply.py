"""The gateway answers an idle chat first and compacts it afterwards.

An idle compaction (``compression.idle_compact_after_seconds``) used to run at turn start, in front of the
reply: a chat idle for over an hour waited for a summary before its first word. On the gateway the
background run (``gateway/run_watchers_idle.py``) owns it now. The ordinary pre-flight compaction, which
fires on the request's size and not on the clock, still runs before the call.

Every arm drives the real ``TurnRunner`` and the real agent loop; only the provider call and the summary are
faked.
"""

import asyncio
import time

import pytest

from gateway.run import GatewayRunner
from gateway.run_watchers_idle import idle_due
from tests.gateway.test_route_change_turn_contract import (
    RecordingAdapter, isolate_auxiliary_route, make_agent, make_turn_owner, response, run_turn,
)

IDLE_AFTER = 3600
KEY = "test-session-key"


def _history(age_s):
    now = time.time()
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " + "context payload " * 2_000,
             "timestamp": now - age_s} for i in range(12)]


@pytest.fixture
def idle_chat(monkeypatch):
    """``(owner, agent, events)``: a chat of ~50k tokens; *events* is the order of summaries and model calls."""
    agent, events = make_agent(monkeypatch), []

    def call(*_args, **_kwargs):
        events.append("model")
        return response()

    def compress(messages, _system, *, trigger, **_kwargs):
        events.append(trigger)
        return [{"role": "assistant", "content": "summary"}, messages[-1]], "SYSTEM"

    monkeypatch.setattr(agent, "_interruptible_api_call", call)
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", call)
    monkeypatch.setattr(agent, "_compress_context", compress)
    agent.context_compressor.threshold_tokens = 150_000
    owner = make_turn_owner(agent, None, cached=False)
    owner._idle_compact_after_for_source.return_value = IDLE_AFTER
    owner._stamp_idle_policy = GatewayRunner._stamp_idle_policy.__get__(owner)
    owner._stamp_idle_gap_anchor = GatewayRunner._stamp_idle_gap_anchor
    return owner, agent, events


def test_a_chat_idle_past_its_policy_is_answered_before_it_is_compacted(idle_chat):
    owner, agent, events = idle_chat

    asyncio.run(run_turn(owner, agent, RecordingAdapter(), history=_history(2 * IDLE_AFTER)))

    assert events == ["model"]
    # Still compacted: the agent that answered is one the background run claims once the chat is quiet again.
    owner.adapters, owner._profile_adapters = {}, {}
    ended = agent._last_activity_ts
    assert not idle_due(owner, KEY, agent, ended + IDLE_AFTER - 60)
    assert idle_due(owner, KEY, agent, ended + IDLE_AFTER + 1)


def test_a_policy_longer_than_the_agent_cache_ttl_still_compacts_at_turn_start(idle_chat, tmp_path, monkeypatch):
    """The cache drops the agent before the chat is due, so the background run never sees it."""
    owner, agent, events = idle_chat
    (tmp_path / "config.yaml").write_text(
        f"agent: {{agent_cache: {{idle_ttl_secs: {IDLE_AFTER - 1}}}}}\n", encoding="utf-8")
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)

    asyncio.run(run_turn(owner, agent, RecordingAdapter(), history=_history(2 * IDLE_AFTER)))

    assert events == ["idle", "model"]


def test_a_request_over_the_threshold_is_still_compacted_before_the_call(idle_chat):
    """The same idle chat, too big for its model: the size trigger is untouched."""
    owner, agent, events = idle_chat
    agent.context_compressor.threshold_tokens = 20_000
    agent.context_compressor.last_real_prompt_tokens = 50_000  # the provider's own count said so too

    asyncio.run(run_turn(owner, agent, RecordingAdapter(), history=_history(2 * IDLE_AFTER)))

    assert events == ["turn_start_threshold", "model"]
