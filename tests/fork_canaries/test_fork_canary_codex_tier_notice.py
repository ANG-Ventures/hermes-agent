"""Fork canary (A16): the person is told once when a Codex prompt passes the 272K price tier.

``agent/turn_usage.py::record_response_usage`` calls ``agent.codex_tier_notice`` (fork-only, t_a56d83c1) after each
measured response. The notice module has its own tests; none of them noticed the missing call.

RED: in ``record_response_usage`` delete the ``maybe_emit_codex_tier_notice(...)`` call.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import codex_tier_notice, turn_usage
from run_agent import AIAgent

pytestmark = [pytest.mark.real_codex_context_policy, pytest.mark.usefixtures("no_endpoint_probes")]


@pytest.fixture
def agent():
    codex_tier_notice._SEEN_SESSIONS.clear()
    agent = AIAgent(api_key="k", base_url="https://chatgpt.com/backend-api/codex", provider="openai-codex",
                    api_mode="codex_responses", model="gpt-6.1-sol", session_id="tier-canary", quiet_mode=True,
                    skip_context_files=True, skip_memory=True, enabled_toolsets=[])
    agent.shown = []
    agent.status_callback = lambda kind, text: agent.shown.append(text)
    yield agent
    agent.close()
    codex_tier_notice._SEEN_SESSIONS.clear()


def _response(agent, prompt_tokens):
    usage = SimpleNamespace(input_tokens=prompt_tokens, output_tokens=7, total_tokens=prompt_tokens + 7,
                            input_tokens_details=SimpleNamespace(cached_tokens=0), output_tokens_details=None)
    turn_usage.record_response_usage(
        agent, SimpleNamespace(usage=usage, id="r", model=agent.model),
        messages=[{"role": "user", "content": "hi " * prompt_tokens}], api_call_count=1, api_duration=0.1,
        compression_attempts=0, max_compression_attempts=3)
    return [line for line in agent.shown if "context passed 272K" in line]


def test_the_first_prompt_above_the_tier_is_announced_once(agent):
    assert _response(agent, 272_000) == []
    lines = _response(agent, 280_000)
    assert len(lines) == 1, "the person was not told that turns now cost the above-272K price"
    line = lines[0]
    assert "gpt-6.1-sol" in line and "2× input" in line
    assert len(_response(agent, 290_000)) == 1  # not repeated
