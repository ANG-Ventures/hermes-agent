"""A compaction summary that stopped at the output cap is partial and is never stored (t_beec42bd).

It is shorter than its source, so the length check alone accepted it and the end of the segment was lost.
"""
from types import SimpleNamespace

import pytest

from plugins.context_engine.lcm import escalation
from plugins.context_engine.lcm.escalation import SummaryCircuitBreaker, summarize_with_escalation

SEGMENT = "user: list every decision\nassistant: " + ("x " * 3000)
PARTIAL = "Decisions: 1. keep the relay. 2. move the"


def _reply(text, finish_reason):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish_reason)])


@pytest.fixture
def send(monkeypatch):
    """Route call_llm to ``replies(model, max_tokens)`` and record each call's kwargs and attempt label."""
    calls = []

    def install(replies):
        def call_llm(**kw):
            response = replies(kw.get("model") or "", kw["max_tokens"])
            calls.append((kw.get("model"), kw["max_tokens"], kw["response_validator"](response)))
            return response
        monkeypatch.setattr("agent.auxiliary_client.call_llm", call_llm)
        return calls

    escalation._SUMMARY_REFUSALS.clear()
    yield install
    escalation._SUMMARY_REFUSALS.clear()


def _run(**kw):
    return summarize_with_escalation(
        text=SEGMENT, source_tokens=3000, token_budget=600, l3_truncate_tokens=64, model="m1", **kw)


def test_cut_off_summary_is_retried_as_bullets(send):
    calls = send(lambda model, cap: _reply(PARTIAL, "length") if cap == 1200 else _reply("- whole", "stop"))
    assert _run() == ("- whole", 2)
    assert [label for _m, _cap, label in calls] == ["truncated", None]


def test_cut_off_summary_moves_to_the_fallback_model(send):
    send(lambda model, cap: _reply(PARTIAL, "length") if model == "m1" else _reply("whole summary", "stop"))
    assert _run(fallback_models=["m2"]) == ("whole summary", 1)


def test_cut_off_at_every_level_stores_the_marked_excerpt_and_keeps_the_route_open(send):
    calls = send(lambda model, cap: _reply(PARTIAL, "length"))
    breaker = SummaryCircuitBreaker(failure_threshold=1, cooldown_seconds=300)
    summary, level = _run(circuit_breaker=breaker)
    assert level == 3 and PARTIAL not in summary
    assert len(calls) == 2  # both levels were sent: a long segment does not close the route for the others
    assert breaker.allows("m1")


def test_reasoning_cut_off_before_any_summary_still_counts_against_the_route(send):
    send(lambda model, cap: _reply("<think>still thinking", "length"))
    breaker = SummaryCircuitBreaker(failure_threshold=1, cooldown_seconds=300)
    assert _run(circuit_breaker=breaker)[1] == 3
    assert not breaker.allows("m1")


def test_a_fallback_that_was_cut_off_is_not_reported_as_a_refusal(send, monkeypatch):
    """The marker and the page say every route refused; one that ran into the cap did not."""
    pages = []
    monkeypatch.setattr(escalation, "_send_summary_unavailable_page", pages.append)
    send(lambda model, cap: _reply("", "content_filter") if model == "m1" else _reply(PARTIAL, "length"))
    summary, level = _run(fallback_models=["m2"], session_id="s-mixed")
    assert level == 3 and not summary.startswith(escalation.SUMMARY_UNAVAILABLE_MARKER) and not pages


@pytest.mark.parametrize("wire", ["MAX_TOKENS", "max_tokens", "length"])
def test_every_wire_spelling_of_the_cap_reaches_the_summarizers_as_length(wire):
    from agent.auxiliary_client import _validate_llm_response

    response = _validate_llm_response(_reply(PARTIAL, wire), "compression")
    assert escalation._summary_cut_off(response)
    assert _validate_llm_response(_reply("whole", "STOP"), "compression").choices[0].finish_reason == "stop"
