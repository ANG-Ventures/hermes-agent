"""A plan limit (Nous usage-window 402) on the first route must not end the turn while the chain is healthy.

Operator ruling, parity slice 2: upstream v0.23 ends the turn with a limit card; the fork fails over.
"""
import httpx
import openai
import pytest

from tests.run_agent.test_same_pool_fallback import CHAIN, FakeClock, StubPool, _make_agent, _run

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

NOUS = "https://inference-api.nousresearch.com/v1"
BODY = {"status": 402, "code": "usage_window_and_credits_exhausted",
        "message": "Your included Hermes usage for today is used up and you have no top-up credits. It resets at 18:00."}


class WindowLimited(StubPool):
    def call(self, provider, model):
        if provider != "nous":
            return super().call(provider, model)
        self.calls.append((provider, model))
        resp = httpx.Response(402, request=httpx.Request("POST", f"{NOUS}/chat/completions"), json=BODY)
        raise openai.APIStatusError(f"Error code: 402 - {BODY}", response=resp, body=BODY)


def _nous_agent(chain):
    agent = _make_agent()
    agent.provider, agent.base_url, agent.model = "nous", NOUS, "example/model-c"
    agent._fallback_chain = [dict(e) for e in chain]
    agent._primary_runtime = {**(getattr(agent, "_primary_runtime", None) or {}),
                              "provider": "nous", "base_url": NOUS, "model": "example/model-c"}
    return agent


def test_the_turn_completes_on_the_second_route():
    clock = FakeClock()
    pool = WindowLimited(clock)
    result, _ = _run(_nous_agent(CHAIN[-1:]), pool, clock)
    assert result["completed"] is True, result.get("error")
    assert result["final_response"] == "served by claude-elr/claude-opus-5-5"
    assert pool.calls == [("nous", "example/model-c"), ("claude-elr", "claude-opus-5-5")]


def test_without_a_chain_the_limit_still_ends_the_turn():
    clock = FakeClock()
    pool = WindowLimited(clock)
    result, _ = _run(_nous_agent([]), pool, clock)
    assert result.get("completed") is not True
    assert {p for p, _ in pool.calls} == {"nous"}
