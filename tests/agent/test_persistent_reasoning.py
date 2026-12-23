"""Persistent reasoning (GPT-6.3 Astra): explicit session-only mode, App Server only, explicit refusals (t_470c9456).

Trial scope (operator ruling 2026-12-13): the native ChatGPT subscription through the official Codex App Server.
Direct Responses (api.openai.com, the openai-elr credit relay, Hermes's own ChatGPT client) and chat/completions
routes (cpa) are refused at selection and at execution, never clamped or rerouted.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent import persistent_reasoning as pr

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
_TOOLS = [{"type": "function", "function": {"name": "t1", "description": "d", "parameters": {"type": "object", "properties": {}}}}]
_API = "https://api.openai.com/v1"
_CHATGPT = "https://chatgpt.com/backend-api/codex"


@pytest.fixture
def slots(monkeypatch):
    """Point the slot view at a dict the test controls (slot ``astra``)."""
    view = {"astra": "gpt-6.3-astra"}
    monkeypatch.setattr("hermes_cli.model_registry.slot_view", lambda: dict(view))
    return view


# --- route verdict ---------------------------------------------------------------------------------------

def test_app_server_route_is_supported():
    v = pr.route_verdict(provider="openai-codex", model="gpt-6.3-astra", api_mode="codex_app_server", base_url=_CHATGPT)
    assert v.supported, v.reason


def test_slot_astra_resolves_to_63_and_is_supported(slots):
    assert pr.route_verdict(provider="openai-codex", model="astra", api_mode="codex_app_server", base_url=_CHATGPT).supported
    slots["astra"] = "gpt-6.2-astra"  # a registry move off 6.3 must stop persistent on the next check
    v = pr.route_verdict(provider="openai-codex", model="astra", api_mode="codex_app_server", base_url=_CHATGPT)
    assert not v.supported and "gpt-6.2-astra" in v.reason


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.2-sol", "claude-fable-5-2", ""])
def test_unsupported_model_is_refused(model):
    v = pr.route_verdict(provider="openai-codex", model=model, api_mode="codex_app_server", base_url=_CHATGPT)
    assert not v.supported and "6.3 Astra" in v.reason


@pytest.mark.parametrize("provider", ["openai", "openai-elr", "openai-codex"])
def test_direct_responses_is_refused_with_route_guidance(provider):
    """api.openai.com, the credit relay and Hermes's own ChatGPT client: not part of the trial."""
    v = pr.route_verdict(provider=provider, model="gpt-6.3-astra", api_mode="codex_responses", base_url=_CHATGPT)
    assert not v.supported and "not part of this trial" in v.reason
    assert "--provider openai-codex" in v.reason and "Codex App Server" in v.reason


def test_cpa_chat_completions_is_refused_with_route_guidance():
    v = pr.route_verdict(provider="cpa", model="cpa/gpt-6.3-astra", api_mode="chat_completions")
    assert not v.supported and "chat/completions" in v.reason and "--provider openai-codex" in v.reason


def test_session_api_mode_moves_only_a_persistent_openai_codex_session():
    on = pr.persistent_config()
    assert pr.session_api_mode("openai-codex", "codex_responses", on, _CHATGPT) == "codex_app_server"
    assert pr.session_api_mode("openai-codex", "codex_responses", {"enabled": True, "effort": "medium"}) \
        == "codex_responses"
    assert pr.session_api_mode("openai-codex", "codex_responses", None) == "codex_responses"
    assert pr.session_api_mode("openai", "codex_responses", on) == "codex_responses"  # never the paid API
    assert pr.session_api_mode("cpa", "chat_completions", on) == "chat_completions"


def test_selection_verdict_accepts_openai_codex_and_refuses_the_rest():
    assert pr.selection_verdict("openai-codex", "gpt-6.3-astra", api_mode="codex_responses", base_url=_CHATGPT).supported
    assert not pr.selection_verdict("openai", "gpt-6.3-astra", api_mode="codex_responses").supported
    assert not pr.selection_verdict("openai-elr", "gpt-6.3-astra", api_mode="codex_responses").supported
    assert not pr.selection_verdict("cpa", "astra", api_mode="chat_completions").supported


def test_the_config_word_never_selects_the_forks_session_mode():
    """Upstream (e87dbf2c2f7) made ``persistent`` a route-gated effort word, so config parses it. It is upstream's
    wire effort, not the fork's session mode, and a kanban card still refuses it (slice 3 ruling on lane 26)."""
    from hermes_cli.kanban_db import normalize_reasoning_effort
    from hermes_constants import parse_reasoning_effort

    parsed = parse_reasoning_effort("persistent")
    assert parsed == {"enabled": True, "effort": "persistent"}
    assert not pr.is_persistent_config(parsed) and pr.is_persistent_config(pr.persistent_config())
    with pytest.raises(ValueError):
        normalize_reasoning_effort("persistent")


# --- transport: a direct Responses request never carries the mode ---------------------------------------

def _build(reasoning_config, **extra):
    from agent.transports.codex import ResponsesApiTransport

    params = dict(reasoning_config=reasoning_config, base_url=_API, provider="openai", session_id="s1", timeout=600)
    params.update(extra)
    return ResponsesApiTransport().build_kwargs(model="gpt-6.3-astra", messages=_MSGS, tools=_TOOLS, **params)


@pytest.mark.parametrize("route", [
    dict(),  # api.openai.com
    dict(provider="openai-elr", base_url="http://127.0.0.1:18829/v1"),  # credit relay
    dict(provider="openai-codex", base_url=_CHATGPT, is_codex_backend=True),  # Hermes's own ChatGPT client
])
def test_transport_refuses_persistent_on_every_direct_responses_route(route):
    with pytest.raises(pr.PersistentReasoningUnsupported, match="not part of this trial"):
        _build(pr.persistent_config(), **route)


def test_medium_is_untouched_on_the_direct_route():
    kw = _build({"enabled": True, "effort": "medium"})
    assert kw["reasoning"]["effort"] == "medium"
    assert "experimental" not in kw["reasoning"]
    assert not any(t.get("type") == "clock" for t in kw.get("tools", []))
    assert kw["timeout"] == 600


# --- agent choke points: request build, rejected-effort retry, watchdogs, children ------------------------

def _agent(tmp_path: Path, monkeypatch, *, provider="openai", base_url=_API, model="gpt-6.3-astra",
           api_mode="codex_responses"):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / ".env").write_text("", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    from run_agent import AIAgent

    agent = AIAgent(model=model, provider=provider, api_key="sk-dummy", base_url=base_url, quiet_mode=True,
                    skip_context_files=True, skip_memory=True, platform="cli")
    agent.api_mode = api_mode
    agent.reasoning_config = pr.persistent_config()
    return agent


@pytest.mark.parametrize("route", [
    dict(),  # api.openai.com: refused at execution, no request built
    dict(provider="openai-codex", base_url=_CHATGPT),  # a codex_responses openai-codex agent (e.g. a fallback)
    dict(provider="cpa", base_url="http://127.0.0.1:18812/v1", api_mode="chat_completions"),
    dict(model="gpt-6.2-astra"),  # model switched under a persistent session
])
def test_build_api_kwargs_refuses_unsupported_routes(tmp_path, monkeypatch, route):
    from agent.chat_completion_helpers import build_api_kwargs

    with pytest.raises(pr.PersistentReasoningUnsupported, match="/reasoning medium"):
        build_api_kwargs(_agent(tmp_path, monkeypatch, **route), [{"role": "user", "content": "hi"}])


def test_rejected_effort_never_silently_drops_persistent(tmp_path, monkeypatch):
    from agent.chat_completion_helpers import _reasoning_config_for_wire

    agent = _agent(tmp_path, monkeypatch)
    agent._reasoning_effort_rejected = True
    with pytest.raises(pr.PersistentReasoningUnsupported):
        _reasoning_config_for_wire(agent)


def test_children_never_inherit_persistent():
    assert pr.strip_for_child(pr.persistent_config()) is None
    assert pr.strip_for_child({"enabled": True, "effort": "high"}) == {"enabled": True, "effort": "high"}


def test_delegate_child_kwargs_drop_persistent(monkeypatch):
    from types import SimpleNamespace

    from agent.subagents import config as dtc

    parent = SimpleNamespace(reasoning_config=pr.persistent_config())
    src = Path(dtc.__file__).read_text(encoding="utf-8")
    assert "strip_for_child" in src  # the inheritance site routes through the guard
    assert pr.strip_for_child(parent.reasoning_config) is None


def test_fork_and_background_review_drop_persistent():
    from types import SimpleNamespace

    from agent.background_review import _same_model_parity_kwargs
    from tools.delegate_tool_fork import build_fork_runtime

    parent = SimpleNamespace(reasoning_config=pr.persistent_config(), provider="openai", max_tokens=None)
    assert _same_model_parity_kwargs(parent)["reasoning_config"] is None
    assert build_fork_runtime({"provider": "openai", "base_url": _API}, parent)["reasoning_config"] is None


def test_unresolvable_route_is_refused_not_guessed():
    v = pr.selection_verdict("no-such-provider", "gpt-6.3-astra")
    assert not v.supported and "could not be resolved" in v.reason


def test_session_model_tool_cannot_set_persistent_even_when_the_user_names_it():
    """Explicit-only: the agent's own session_model tool never selects the mode; only a typed /reasoning does."""
    from tools.session_model_tool import normalize_effort

    level, refusal = normalize_effort("persistent", "please use persistent reasoning")
    assert level is None and refusal


# --- auto-title stays local for a persistent session (Prism 6fa643d770d7, operator ruling run 111047) ------------

def _title_harness(monkeypatch, reasoning_config):
    """Real ``_maybe_title_session_at_turn_start`` + real ``maybe_auto_title``; every remote title path recorded."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import agent.memory_provider as memory_provider
    import agent.title_generator as tg
    from agent.turn_context import _maybe_title_session_at_turn_start

    sends: list = []
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(tg, "_auto_title_enabled", lambda: True)
    monkeypatch.setattr(tg, "_model_title_upgrade_enabled", lambda: True)
    monkeypatch.setattr(tg, "_derived_only_platform", lambda platform: False)
    monkeypatch.setattr(tg, "auto_title_session", lambda *a, **k: sends.append(("auto_title_session", a)))
    monkeypatch.setattr(tg, "call_llm", lambda *a, **k: sends.append(("call_llm", a)), raising=False)
    monkeypatch.setattr(memory_provider, "spawn_context_thread",
                        lambda fn, **kw: sends.append(("spawn", kw.get("name"))) or MagicMock(ident=1))
    instant: list = []
    monkeypatch.setattr(tg, "apply_instant_title", lambda db, sid, msg, cb, **kw: instant.append(msg))
    agent = SimpleNamespace(_session_db=MagicMock(), session_id="sid-1", platform="telegram", _session_db_created=True,
                            model="gpt-6.3-astra", provider="openai-codex", base_url=_CHATGPT,
                            api_key="SENTINELSENTINEL", api_mode="codex_app_server", reasoning_config=reasoning_config)
    opener = "Plan the migration of the billing service to the new region"
    _maybe_title_session_at_turn_start(agent, [{"role": "user", "content": opener}])
    return sends, instant


def test_persistent_session_titles_locally_and_sends_nothing(monkeypatch):
    sends, instant = _title_harness(monkeypatch, pr.persistent_config())
    assert sends == []  # no auxiliary title thread, no model call: nothing leaves before admission
    assert instant and "billing service" in instant[0]  # the local instant title still applies


def test_normal_session_still_gets_the_model_title_upgrade(monkeypatch):
    sends, instant = _title_harness(monkeypatch, {"enabled": True, "effort": "medium"})
    assert ("spawn", "auto-title") in sends and instant
