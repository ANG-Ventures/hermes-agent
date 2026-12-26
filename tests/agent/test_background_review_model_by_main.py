"""``auxiliary.background_review.model_by_main``: the review's model follows the session's main model (t_d7225315).

A Fable session's review runs on Opus on the same provider; the main turns keep Fable, and a session on any
other model is reviewed as before. Asserted on the requests a loopback endpoint receives from real agents.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import yaml

from agent import background_review as br
from hermes_constants import get_hermes_home

OPUS_FOR_FABLE = {"fable": "opus", "fable-t": "opus-t"}


@pytest.fixture()
def endpoint():
    seen: list[tuple[str, str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if "messages" in req:
                seen.append((req["model"], json.dumps(req["messages"][0]), self.headers.get("x-hermes-session"),
                             self.headers.get("Authorization")))
            usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
            if req.get("stream"):
                chunks = [{"id": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "DONE"},
                                                   "finish_reason": None}]},
                          {"id": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                          {"id": "m", "choices": [], "usage": usage}]
                kind, body = "text/event-stream", "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            else:
                message = {"role": "assistant", "content": "DONE"}
                kind, body = "application/json", json.dumps(
                    {"id": "m", "choices": [{"index": 0, "message": message, "finish_reason": "stop"}], "usage": usage})
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{srv.server_address[1]}/v1", seen=seen)
    srv.shutdown()
    srv.server_close()


def _main_review_main(endpoint, model: str, saved_url: str = "", **block) -> list[tuple[str, str, str, str]]:
    """One main turn, the real review of it, then another main turn, all against the loopback endpoint.
    ``saved_url``: the provider's saved endpoint, when the session itself overrides it with ``endpoint``."""
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
        "providers": {"claude-duet": {"base_url": saved_url or endpoint.url, "api_key": "saved-key",
                                      "api_mode": "chat_completions"}},
        "auxiliary": {"background_review": block},
    }))
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    rt = resolve_runtime_provider(requested="claude-duet", target_model=model,
                                  explicit_base_url=endpoint.url, explicit_api_key="session-key")
    agent = AIAgent(
        api_key=rt["api_key"], base_url=rt["base_url"], provider=rt["provider"], api_mode=rt["api_mode"],
        requested_provider="claude-duet", model=model, max_iterations=3, enabled_toolsets=["skills"],
        quiet_mode=True, skip_context_files=True, skip_memory=True, save_trajectories=False, platform="cli",
        session_id="sess-by-main",
    )
    try:
        first = agent.run_conversation("hello", conversation_history=[])
        target, _prompt = br.spawn_background_review_thread(agent, first["messages"], review_skills=True)
        target()
        agent.run_conversation("again", conversation_history=first["messages"])
    finally:
        agent.close()
    return endpoint.seen


def test_a_fable_session_is_reviewed_on_opus_and_keeps_fable_itself(endpoint):
    first, review, second = _main_review_main(endpoint, "fable-t", model_by_main=OPUS_FOR_FABLE)
    assert [first[0], review[0], second[0]] == ["fable-t", "opus-t", "fable-t"]
    assert first[1] == second[1]  # the main turn's system prompt, so its cache prefix, is untouched
    assert [first[2], review[2]] == ["sess-by-main", "sess-by-main-review"]  # the review keeps its own Duet room


def test_the_review_goes_to_the_sessions_endpoint_with_its_key_not_the_saved_ones(endpoint):
    rows = _main_review_main(endpoint, "fable-t", saved_url="http://127.0.0.1:9/v1", model_by_main=OPUS_FOR_FABLE)
    assert [(row[0], row[3]) for row in rows] == [
        ("fable-t", "Bearer session-key"), ("opus-t", "Bearer session-key"), ("fable-t", "Bearer session-key")]


@pytest.mark.parametrize("model, block", [
    ("sonnet-t", {"model_by_main": OPUS_FOR_FABLE}),
    ("fable-t", {}),
])
def test_without_a_match_the_review_stays_on_the_main_model(endpoint, model, block):
    assert [row[0] for row in _main_review_main(endpoint, model, **block)] == [model] * 3


def _session(model: str, provider: str = "claude-alr", api_mode: str = "chat_completions", **attrs):
    live = {"api_key": "live-key", "base_url": attrs.pop("base_url", "http://live/v1"), "api_mode": api_mode}
    return SimpleNamespace(provider=provider, model=model, _current_main_runtime=lambda: live, platform="cli",
                           session_id="s", _credential_pool="live-pool", **attrs)


def _route(main: str, task: dict, monkeypatch) -> tuple:
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kw: {"provider": kw["requested"], "base_url": kw["explicit_base_url"]})
    rt = br._resolve_review_runtime(_session(main), task)
    return rt["provider"], rt["model"], rt["routed"], rt["base_url"]


@pytest.mark.parametrize("main, reviewed", [
    ("claude-fable-5-2", ("claude-alr", "opus", True, "http://live/v1")),
    ("Fable-T", ("claude-alr", "opus-t", True, "http://live/v1")),
    ("opus", ("claude-alr", "opus", False, "http://live/v1")),
])
def test_the_longest_key_wins_on_the_sessions_own_provider(main, reviewed, monkeypatch):
    assert _route(main, {"model_by_main": OPUS_FOR_FABLE}, monkeypatch) == reviewed


def test_a_match_wins_over_the_static_route_and_the_rest_still_use_it(monkeypatch):
    task = {"provider": "cpa", "model": "sol", "base_url": "http://static", "model_by_main": OPUS_FOR_FABLE}
    assert _route("fable", task, monkeypatch) == ("claude-alr", "opus", True, "http://live/v1")
    assert _route("sonnet", task, monkeypatch) == ("cpa", "sol", True, "http://static")


@pytest.mark.parametrize("value", [None, "opus", ["fable"], {"fable": ""}, {"": "opus"}, {"fable": None}])
def test_a_malformed_map_changes_nothing(value, monkeypatch):
    assert _route("fable", {"model_by_main": value}, monkeypatch) == ("claude-alr", "fable", False, "http://live/v1")


def test_a_match_changes_the_model_and_drops_only_what_was_chosen_for_the_main_model():
    main = _session("fable", max_tokens=999, request_overrides={"speed": "fast"}, provider_data_collection="deny",
                    providers_allowed=["anthropic"], requested_provider="named")
    rt = br._resolve_review_runtime(main, {"model_by_main": OPUS_FOR_FABLE})
    kwargs = br._fork_init_kwargs(main, rt, True, 3, {})
    assert (kwargs["model"], kwargs["api_key"], kwargs["credential_pool"]) == ("opus", "live-key", "live-pool")
    assert kwargs["request_overrides"] == {} and "max_tokens" not in kwargs
    # The operator's OpenRouter restrictions and the provider's configured name still hold.
    assert (kwargs["provider_data_collection"], kwargs["providers_allowed"]) == ("deny", ["anthropic"])
    assert kwargs["requested_provider"] == "named"


def test_a_static_route_to_another_provider_gets_no_restrictions_from_the_session(monkeypatch):
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kw: {"provider": "cpa"})
    main, task = _session("fable", provider_data_collection="deny"), {"provider": "cpa", "model": "sol"}
    kwargs = br._fork_init_kwargs(main, br._resolve_review_runtime(main, task), True, 3, task)
    assert "provider_data_collection" not in kwargs and "requested_provider" not in kwargs


@pytest.mark.parametrize("provider, main, review, live, wire", [
    # The app server cannot dispatch the review's memory/skill tools.
    ("openai-codex", "gpt-a", "gpt-b", ("codex_app_server", "http://live/v1"), ("codex_responses", "http://live/v1")),
    # OpenCode picks the wire format and URL per model.
    ("opencode-go", "minimax-m2.7", "deepseek-v4-flash", ("anthropic_messages", "https://opencode.ai/zen/go"),
     ("chat_completions", "https://opencode.ai/zen/go/v1")),
])
def test_the_review_model_gets_a_wire_format_it_can_use(provider, main, review, live, wire):
    session = _session(main, provider=provider, api_mode=live[0], base_url=live[1])
    rt = br._resolve_review_runtime(session, {"model_by_main": {main: review}})
    assert (rt["model"], rt["api_mode"], rt["base_url"]) == (review, *wire)


def test_the_knob_ships_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["auxiliary"]["background_review"]["model_by_main"] == {}