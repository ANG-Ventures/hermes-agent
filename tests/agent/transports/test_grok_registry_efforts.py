"""The native xAI lane's effort dial follows the registry (t_32476a80).

A new Grok ships as a registry row (``family: grok``, optional ``efforts``) with no runtime edit: the row makes
the id effort-capable and its ``efforts`` bound what is sent. Built-in ids never read their row.
"""
import json
from types import SimpleNamespace

import pytest

from agent.transports.codex import ResponsesApiTransport

NEXT = "grok-9.1"
EFFORTS = ["low", "medium", "high", "max"]


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """Install ``{id: row}`` and ``{slot: id}`` as the home's rendered views."""
    config = tmp_path / "vhome" / "config"
    config.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(config.parent))

    def install(rows, slots=None):
        (config / "model-meta.json").write_text(json.dumps({"models": rows}), encoding="utf-8")
        (config / "model-slots.json").write_text(json.dumps({"slots": slots or {}}), encoding="utf-8")

    return install


def _sent(model, effort):
    """``reasoning`` of the request the xai-oauth route builds, or None when it carries no dial."""
    kwargs = ResponsesApiTransport().build_kwargs(
        model=model, messages=[{"role": "user", "content": "hi"}], tools=[], provider="xai-oauth",
        base_url="https://api.x.ai/v1", is_xai_responses=True, reasoning_config={"enabled": True, "effort": effort},
    )
    return kwargs.get("reasoning")


@pytest.mark.parametrize("asked, sent", [
    ("minimal", "low"), ("high", "high"), ("xhigh", "max"), ("max", "max"), ("ultra", "max"),
])
def test_family_grok_row_sends_only_its_listed_efforts(registry, asked, sent):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert _sent(NEXT, asked) == {"effort": sent}


@pytest.mark.parametrize("row_efforts", [None, [], "high", ["none"], ["bogus"]])
def test_family_grok_row_without_usable_efforts_gets_the_current_generation_ladder(registry, row_efforts):
    registry({NEXT: {"family": "grok"} | ({} if row_efforts is None else {"efforts": row_efforts})})
    assert _sent(NEXT, "max") == {"effort": "high"}


def test_none_in_a_row_is_never_sent(registry):
    registry({NEXT: {"family": "grok", "efforts": ["none", "high"]}})
    assert _sent(NEXT, "none") == {"effort": "high"}


def test_slot_name_answers_as_its_target(registry):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}}, {"grok": NEXT})
    assert _sent("grok", "xhigh") == {"effort": "max"}


@pytest.mark.parametrize("rows", [{}, {"grok-4.7": {"family": "grok-fast", "efforts": ["low"]}}])
def test_current_flagship_is_built_in_and_never_reads_its_row(registry, rows):
    registry(rows)
    assert _sent("grok-4.7", "high") == {"effort": "high"}
    assert _sent("x-ai/grok-4.7", "xhigh") == {"effort": "high"}


@pytest.mark.parametrize("model, rows", [
    (NEXT, {}),
    (NEXT, {NEXT: {"context": 576000, "efforts": EFFORTS}}),
    ("grok-4.20-0309-non-reasoning", {"grok-4.20-0309-non-reasoning": {"family": "grok-fast"}}),
    ("grok-4.7-build", {}),  # a sibling product of the flagship, not verified to take the dial
    ("grok-4", {"grok-4": {"family": "grok", "efforts": EFFORTS}}),  # built-in and not in the table
])
def test_no_dial_without_a_grok_row_or_a_table_entry(registry, model, rows):
    registry(rows)
    assert _sent(model, "high") is None


@pytest.mark.parametrize("model", [NEXT, "grok-4.7"])
def test_an_unknown_effort_string_sends_no_dial(registry, model):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert _sent(model, "thinking") is None
    assert _sent(model, " HIGH ") == {"effort": "high"}


def _aux_kwargs(model, effort):
    """The auxiliary request built for ``extra_body.reasoning.effort`` on the xAI host."""
    from agent.auxiliary_client import _CodexCompletionsAdapter

    adapter = _CodexCompletionsAdapter(SimpleNamespace(base_url="https://api.x.ai/v1"), model)
    return adapter._build_responses_kwargs({
        "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning": {"effort": effort}},
    })[0]


@pytest.mark.parametrize("asked, sent", [("xhigh", "max"), ("high", "high")])
def test_auxiliary_xai_request_stays_inside_the_row(registry, asked, sent):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert _aux_kwargs(NEXT, asked)["reasoning"]["effort"] == sent


@pytest.mark.parametrize("model, asked", [("grok-4", "high"), ("grok-9.9-norow", "high"), (NEXT, "thinking")])
def test_auxiliary_xai_request_carries_no_dial_the_main_transport_would_not_send(registry, model, asked):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert _sent(model, asked) is None
    assert "reasoning" not in _aux_kwargs(model, asked)


@pytest.mark.parametrize("model, sent", [
    ("grok-4.3", "none"), ("x-ai/grok-4.3", "none"),  # the one built-in Grok that accepts it
    ("grok-4.7", "low"), (NEXT, "low"), ("grok-4.3-next", "low"),  # a row never makes ``none`` sendable
])
def test_auxiliary_none_reaches_only_the_built_in_grok_that_accepts_it(registry, model, sent):
    row = {"family": "grok", "efforts": ["none", *EFFORTS]}
    registry({NEXT: row, "grok-4.3-next": row})
    assert _aux_kwargs(model, "none")["reasoning"]["effort"] == sent


@pytest.mark.parametrize("model, asked", [
    (NEXT, "xhigh"), (NEXT, "ultra"), (NEXT, "high"), ("grok-4.7", "xhigh"), ("grok-4.6", "xhigh"), ("grok-4", "high"),
])
@pytest.mark.parametrize("route", [
    ("xai-oauth", "codex_responses", "https://cli-chat-proxy.grok.com/v1"), ("xai", None, None),
    ("xai-oauth", "auto", None),  # the CLI before its first turn: no agent, the configured runtime
    ("custom", "codex_responses", "https://api.x.ai/v1"),
])
def test_reported_wire_level_is_the_one_sent(registry, model, asked, route):
    from agent.reasoning_effort import effort_display_label, session_effort_wire

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    provider, api_mode, base_url = route
    sent = (_sent(model, asked) or {}).get("effort")
    assert session_effort_wire(asked, provider, model, api_mode, base_url) == (sent or "")
    label = asked if sent == asked else f"{asked} (sends {sent or 'no effort level'} on this route)"
    assert effort_display_label(asked, provider, model, api_mode, base_url) == label


def test_other_routes_serving_a_grok_keep_their_own_vocabulary(registry):
    from agent.reasoning_effort import session_effort_wire

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert session_effort_wire("xhigh", "openrouter", f"x-ai/{NEXT}", "chat_completions") == "xhigh"
