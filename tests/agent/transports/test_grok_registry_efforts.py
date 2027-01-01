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


@pytest.mark.parametrize("asked, sent", [("xhigh", "max"), ("high", "high")])
def test_auxiliary_xai_request_stays_inside_the_row(registry, asked, sent):
    from agent.auxiliary_client import _CodexCompletionsAdapter

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    adapter = _CodexCompletionsAdapter(SimpleNamespace(base_url="https://api.x.ai/v1"), NEXT)
    kwargs, _model, _timeout = adapter._build_responses_kwargs({
        "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning": {"effort": asked}},
    })
    assert kwargs["reasoning"]["effort"] == sent
