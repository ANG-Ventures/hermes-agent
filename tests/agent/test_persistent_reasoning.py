"""Persistent reasoning (GPT-6.3 Astra): explicit session-only mode, official wire, explicit refusals (t_470c9456).

Contract: https://developers.openai.com/api/docs/guides/persistent-reasoning — ``reasoning.experimental.persistent
.deadline = "24h"``, hosted ``{"type": "clock"}`` tool, ``reasoning.effort`` unset. Routes that cannot carry it
(ChatGPT Codex backend, chat/completions relays such as cpa, other models) are refused, never clamped.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent import persistent_reasoning as pr

_MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
_TOOLS = [{"type": "function", "function": {"name": "t1", "description": "d", "parameters": {"type": "object", "properties": {}}}}]
_API = "https://api.openai.com/v1"


@pytest.fixture
def slots(monkeypatch):
    """Point the slot view at a dict the test controls (slot ``astra``)."""
    view = {"astra": "gpt-6.3-astra"}
    monkeypatch.setattr("hermes_cli.model_registry.slot_view", lambda: dict(view))
    return view


# --- route verdict ---------------------------------------------------------------------------------------

def test_official_api_route_is_supported():
    v = pr.route_verdict(provider="openai", model="gpt-6.3-astra", base_url=_API, api_mode="codex_responses")
    assert v.supported, v.reason


def test_slot_astra_resolves_to_63_and_is_supported(slots):
    assert pr.route_verdict(provider="openai", model="astra", base_url=_API, api_mode="codex_responses").supported
    slots["astra"] = "gpt-6.2-astra"  # a registry move off 6.3 must stop persistent on the next check
    v = pr.route_verdict(provider="openai", model="astra", base_url=_API, api_mode="codex_responses")
    assert not v.supported and "gpt-6.2-astra" in v.reason


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.2-sol", "claude-fable-5-2", ""])
def test_unsupported_model_is_refused(model):
    v = pr.route_verdict(provider="openai", model=model, base_url=_API, api_mode="codex_responses")
    assert not v.supported and "6.3 Astra" in v.reason


def test_codex_backend_is_refused_with_the_encoding_reason():
    v = pr.route_verdict(provider="openai-codex", model="gpt-6.3-astra",
                         base_url="https://chatgpt.com/backend-api/codex", api_mode="codex_responses",
                         is_codex_backend=True)
    assert not v.supported and "effort=disabled" in v.reason


def test_cpa_chat_completions_is_refused():
    v = pr.route_verdict(provider="cpa", model="cpa/gpt-6.3-astra", base_url="http://127.0.0.1:18812/v1",
                         api_mode="chat_completions")
    assert not v.supported and "chat/completions" in v.reason


def test_relay_needs_a_declared_passthrough(monkeypatch):
    class _P:
        persistent_reasoning_passthrough = False

    prof = _P()
    monkeypatch.setattr(pr, "_profile", lambda provider: prof)
    kw = dict(provider="openai-elr", model="gpt-6.3-astra", base_url="http://127.0.0.1:18829/v1",
              api_mode="codex_responses")
    assert not pr.route_verdict(**kw).supported
    prof.persistent_reasoning_passthrough = True
    assert pr.route_verdict(**kw).supported


def test_selection_verdict_resolves_native_openai_and_refuses_codex():
    assert pr.selection_verdict("openai", "gpt-6.3-astra").supported
    assert not pr.selection_verdict("openai-codex", "gpt-6.3-astra").supported


def test_persistent_is_not_an_effort_level_anywhere_config_can_reach():
    from hermes_constants import VALID_REASONING_EFFORTS, parse_reasoning_effort

    assert "persistent" not in VALID_REASONING_EFFORTS
    assert parse_reasoning_effort("persistent") is None  # config/cron/kanban/--reasoning paths cannot set it


# --- transport serialization ------------------------------------------------------------------------------

def _build(reasoning_config, **extra):
    from agent.transports.codex import ResponsesApiTransport

    params = dict(reasoning_config=reasoning_config, base_url=_API, provider="openai", session_id="s1", timeout=600)
    params.update(extra)
    return ResponsesApiTransport().build_kwargs(model="gpt-6.3-astra", messages=_MSGS, tools=_TOOLS, **params)


def test_transport_sends_the_documented_persistent_shape():
    kw = _build(pr.persistent_config())
    assert "effort" not in kw["reasoning"]
    assert kw["reasoning"]["experimental"] == {"persistent": {"deadline": "24h"}}
    assert [t for t in kw["tools"] if t.get("type") == "clock"] == [{"type": "clock"}]
    assert any(t.get("name") == "t1" for t in kw["tools"])  # session tools kept
    assert "truncation" not in kw
    assert kw["timeout"] == pr.PERSISTENT_REQUEST_TIMEOUT_S


def test_transport_persistent_overrides_cannot_reintroduce_effort_or_dup_clock():
    kw = _build(pr.persistent_config(), request_overrides={"reasoning": {"effort": "max"}, "truncation": "auto",
                                                           "tools": [{"type": "clock"}]})
    assert "effort" not in kw["reasoning"] and "truncation" not in kw
    assert sum(1 for t in kw["tools"] if t.get("type") == "clock") == 1


def test_back_to_medium_drops_every_persistent_field():
    kw = _build({"enabled": True, "effort": "medium"})
    assert kw["reasoning"]["effort"] == "medium"
    assert "experimental" not in kw["reasoning"]
    assert not any(t.get("type") == "clock" for t in kw.get("tools", []))
    assert kw["timeout"] == 600


def test_transport_refuses_persistent_on_codex_backend():
    with pytest.raises(pr.PersistentReasoningUnsupported):
        _build(pr.persistent_config(), base_url="https://chatgpt.com/backend-api/codex", provider="openai-codex",
               is_codex_backend=True)


class _Capture(BaseHTTPRequestHandler):
    bodies: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        type(self).bodies.append(json.loads(body))
        self.send_response(400)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":{"message":"captured","type":"invalid_request_error"}}')

    def log_message(self, *a):
        pass


def test_openai_sdk_serializes_the_persistent_request_verbatim():
    """Fake transport capture: the real openai SDK puts our kwargs on the wire unchanged (no live call)."""
    import openai

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = openai.OpenAI(api_key="sk-test", base_url=f"http://127.0.0.1:{srv.server_port}/v1", max_retries=0)
        kw = _build(pr.persistent_config())
        with pytest.raises(openai.BadRequestError):
            client.responses.create(**kw)
    finally:
        srv.shutdown()
    body = _Capture.bodies[-1]
    assert body["model"] == "gpt-6.3-astra"
    assert body["reasoning"]["experimental"] == {"persistent": {"deadline": "24h"}}
    assert "effort" not in body["reasoning"]
    assert {"type": "clock"} in body["tools"]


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


def test_build_api_kwargs_persistent_on_official_route(tmp_path, monkeypatch):
    from agent.chat_completion_helpers import build_api_kwargs

    kw = build_api_kwargs(_agent(tmp_path, monkeypatch), [{"role": "user", "content": "hi"}])
    assert kw["reasoning"]["experimental"]["persistent"]["deadline"] == "24h" and "effort" not in kw["reasoning"]


@pytest.mark.parametrize("route", [
    dict(provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex"),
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


def test_watchdogs_bound_at_the_persistent_deadline(tmp_path, monkeypatch):
    from agent.chat_completion_helpers import _resolve_nonstream_watchdogs

    agent = _agent(tmp_path, monkeypatch)
    wd = _resolve_nonstream_watchdogs(agent, pr.apply_wire({"model": "gpt-6.3-astra", "input": []}))
    assert wd.stale_timeout == pr.PERSISTENT_REQUEST_TIMEOUT_S
    assert wd.idle_timeout == pr.PERSISTENT_REQUEST_TIMEOUT_S
    assert wd.progress_stall_timeout in (0.0, pr.PERSISTENT_REQUEST_TIMEOUT_S)
    medium = _resolve_nonstream_watchdogs(agent, {"model": "gpt-6.3-astra", "input": [],
                                                  "reasoning": {"effort": "medium"}})
    assert medium.stale_timeout < pr.PERSISTENT_REQUEST_TIMEOUT_S


def test_children_never_inherit_persistent():
    assert pr.strip_for_child(pr.persistent_config()) is None
    assert pr.strip_for_child({"enabled": True, "effort": "high"}) == {"enabled": True, "effort": "high"}


def test_delegate_child_kwargs_drop_persistent(monkeypatch):
    from types import SimpleNamespace

    from tools import delegate_tool_config as dtc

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


def test_request_preflight_keeps_the_hosted_clock_and_experimental_reasoning():
    """Found by the scratch run: preflight 400'd every persistent turn on ``tools[n].type == 'clock'``."""
    from agent.codex_responses_adapter import _preflight_codex_api_kwargs

    out = _preflight_codex_api_kwargs(_build(pr.persistent_config()))
    assert {"type": "clock"} in out["tools"]
    assert out["reasoning"]["experimental"] == {"persistent": {"deadline": "24h"}}
    assert out["timeout"] == pr.PERSISTENT_REQUEST_TIMEOUT_S


def test_session_model_tool_cannot_set_persistent_even_when_the_user_names_it():
    """Explicit-only: the agent's own session_model tool never selects the mode; only a typed /reasoning does."""
    from tools.session_model_tool import normalize_effort

    level, refusal = normalize_effort("persistent", "please use persistent reasoning")
    assert level is None and refusal
