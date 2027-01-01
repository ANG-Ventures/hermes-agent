"""The native xAI lane's effort dial follows the registry (t_32476a80, t_64826912).

One rule, no per-release table: a model takes the dial only when its registry row says ``family: grok``; the row's
``efforts`` (else low/medium/high) bound what is sent; ``none`` and unknown levels send no dial.
"""
import json
from types import SimpleNamespace

import pytest

from agent.transports.codex import ResponsesApiTransport

NEXT = "grok-9.1"
FLAGSHIP = "grok-4.7"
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


@pytest.mark.parametrize("row", [{"efforts": EFFORTS}, {"efforts": ["none", "high"]}, {}])
def test_none_sends_no_dial_on_either_path(registry, row):
    registry({NEXT: {"family": "grok", **row}})
    assert _sent(NEXT, "none") is None
    assert "reasoning" not in _aux_kwargs(NEXT, {"effort": "none"})
    assert "reasoning" not in _aux_kwargs(NEXT, {"enabled": False})  # auxiliary.<task>.reasoning_effort: none


def test_slot_name_answers_as_its_target(registry):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}}, {"grok": NEXT})
    assert _sent("grok", "xhigh") == {"effort": "max"}


def test_a_built_in_id_follows_its_row_too(registry):
    registry({FLAGSHIP: {"family": "grok", "context": 500000}})
    assert _sent(FLAGSHIP, "high") == {"effort": "high"}
    assert _sent(f"x-ai/{FLAGSHIP}", "xhigh") == {"effort": "high"}
    registry({FLAGSHIP: {"family": "grok", "efforts": EFFORTS}})
    assert _sent(FLAGSHIP, "xhigh") == {"effort": "max"}


@pytest.mark.parametrize("model, rows", [
    (NEXT, {}), (FLAGSHIP, {}), ("grok-4.6", {}), ("grok-4.3", {}),
    (NEXT, {NEXT: {"context": 576000, "efforts": EFFORTS}}),
    (FLAGSHIP, {FLAGSHIP: {"family": "grok-fast", "efforts": EFFORTS}}),
    (f"{FLAGSHIP}-build", {FLAGSHIP: {"family": "grok"}}),  # a sibling product: no prefix matching
])
def test_no_dial_without_a_grok_row(registry, model, rows):
    registry(rows)
    assert _sent(model, "high") is None
    assert "reasoning" not in _aux_kwargs(model, {"effort": "high"})


def test_an_unreadable_registry_sends_no_dial(registry, monkeypatch):
    registry({NEXT: {"family": "grok"}})
    monkeypatch.setattr("hermes_cli.model_registry.model_meta_view", lambda: 1 / 0)
    assert _sent(NEXT, "high") is None


@pytest.mark.parametrize("model", [NEXT, FLAGSHIP])
def test_an_unknown_effort_string_sends_no_dial(registry, model):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}, FLAGSHIP: {"family": "grok"}})
    assert _sent(model, "thinking") is None
    assert "reasoning" not in _aux_kwargs(model, {"enabled": True, "effort": "thinking"})
    assert _sent(model, " HIGH ") == {"effort": "high"}


def _aux_kwargs(model, reasoning):
    """The auxiliary request built for ``extra_body.reasoning`` on the xAI host."""
    from agent.auxiliary_client import _CodexCompletionsAdapter

    adapter = _CodexCompletionsAdapter(SimpleNamespace(base_url="https://api.x.ai/v1"), model)
    return adapter._build_responses_kwargs({
        "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning": reasoning},
    })[0]


@pytest.mark.parametrize("asked, sent", [("xhigh", "max"), ("high", "high")])
def test_auxiliary_xai_request_stays_inside_the_row(registry, asked, sent):
    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert _aux_kwargs(NEXT, {"effort": asked})["reasoning"]["effort"] == sent


@pytest.mark.parametrize("model, asked", [
    (NEXT, "xhigh"), (NEXT, "ultra"), (NEXT, "high"), (FLAGSHIP, "xhigh"), ("grok-norow", "high"),
])
@pytest.mark.parametrize("route", [
    ("xai-oauth", "codex_responses", "https://cli-chat-proxy.grok.com/v1"), ("xai", None, None),
    ("xai-oauth", "auto", None),  # the CLI before its first turn: no agent, the configured runtime
    ("custom", "codex_responses", "https://api.x.ai/v1"),
])
def test_reported_wire_level_is_the_one_sent(registry, model, asked, route):
    from agent.reasoning_effort import effort_display_label, session_effort_wire

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}, FLAGSHIP: {"family": "grok"}})
    provider, api_mode, base_url = route
    sent = (_sent(model, asked) or {}).get("effort")
    assert session_effort_wire(asked, provider, model, api_mode, base_url) == (sent or "")
    label = asked if sent == asked else f"{asked} (sends {sent or 'no effort level'} on this route)"
    assert effort_display_label(asked, provider, model, api_mode, base_url) == label


def test_other_routes_serving_a_grok_keep_their_own_vocabulary(registry):
    from agent.reasoning_effort import session_effort_wire

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    assert session_effort_wire("xhigh", "openrouter", f"x-ai/{NEXT}", "chat_completions") == "xhigh"


def test_reported_level_applies_a_custom_entrys_declared_levels_first(registry, tmp_path):
    """The request path clamps to ``reasoning_efforts`` of the matching custom entry before the xAI rule."""
    from agent.custom_provider_efforts import clamp_custom_reasoning_config
    from agent.reasoning_effort import effort_display_label, session_effort_wire
    from hermes_cli.config import get_compatible_custom_providers, load_config_readonly

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})
    url = "https://api.x.ai/v1"
    (tmp_path / "vhome" / "config.yaml").write_text(json.dumps({"providers": {"my-xai": {
        "base_url": url, "api_mode": "codex_responses", "models": {NEXT: {}}, "reasoning_efforts": ["low", "high"],
    }}}), encoding="utf-8")
    entries = get_compatible_custom_providers(load_config_readonly())
    clamped = clamp_custom_reasoning_config({"enabled": True, "effort": "xhigh"}, "my-xai", NEXT, url, entries)
    assert _sent(NEXT, clamped["effort"]) == {"effort": "high"}
    assert session_effort_wire("xhigh", "my-xai", NEXT, "codex_responses", url) == "high"
    assert effort_display_label("xhigh", "my-xai", NEXT, "codex_responses", url) == "xhigh (sends high on this route)"


def test_voice_off_still_becomes_the_lowest_level(registry):
    """xAI cannot switch reasoning off: a voice turn with effort off asks for the row's lowest level."""
    from agent.voice_turn_route import _voice_reasoning

    registry({NEXT: {"family": "grok", "efforts": EFFORTS}})

    def voice(model):
        agent = SimpleNamespace(provider="xai-oauth", model=model, base_url="https://api.x.ai/v1", api_mode="codex_responses")
        return _voice_reasoning(agent, {"enabled": False})

    assert voice(NEXT) == {"enabled": True, "effort": "low"}
    assert voice("grok-norow") == {"enabled": False}


def test_stale_timeout_floor_follows_the_grok_row(registry):
    from agent.reasoning_timeouts import get_reasoning_stale_timeout_floor as floor

    registry({NEXT: {"family": "grok"}, FLAGSHIP: {"family": "grok"}, "grok-9.1-fast": {"family": "grok-fast"}}, {"grok": NEXT})
    assert [floor(m) for m in (NEXT, FLAGSHIP, f"x-ai/{FLAGSHIP}", "grok")] == [300.0] * 4
    assert floor("grok-9.1-fast") is None and floor("grok-norow") is None
