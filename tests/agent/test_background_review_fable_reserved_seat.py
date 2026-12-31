"""A background review never asks a seat reserved for Fable for another model (t_4db89772).

12-31: 24 reviews of Fable sessions pinned to claude-alx-27 asked that seat for Opus (``model_by_main: {fable: opus}``
keeps the session's provider) and got 503 ``fable_reserved``. Real agents and a real config against loopback servers:
the seat, the lane ``model.aliases`` names for Opus, and the relay ``/health`` that lists the reserved seats.
"""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import yaml

from agent import background_review as br
from hermes_constants import get_hermes_home

pytestmark = pytest.mark.usefixtures("claude_lane_table")

SEAT, POOL = "claude-alx-27", "claude-alr"
FABLE = "claude-fable-5-2"


@pytest.fixture()
def relay(monkeypatch):
    """``/seat`` and ``/pool`` record the models asked; ``/health`` names the reserved seats."""
    from hermes_cli import kanban_provider_health as ph

    state = SimpleNamespace(asked=[], paths=[], keys=[], accounts=[], bodies=[], reserved=["sub-vps-27"], url="")

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, kind, body):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            self._send(200, "application/json", json.dumps({"fable_enforced_keys": state.reserved}))

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            lane = self.path.split("/")[1]
            if "messages" in req:
                state.asked.append((lane, req["model"]))
                state.paths.append(self.path)
                state.keys.append(self.headers.get("Authorization"))
                state.accounts.append(self.headers.get("X-Account"))
                state.bodies.append(req)
            if lane == "seat" and "sub-vps-27" in state.reserved and "fable" not in req["model"]:
                return self._send(503, "application/json", json.dumps(
                    {"error": "pinned sub unavailable: fable_reserved; a pinned request is never re-routed"}))
            message = {"role": "assistant", "content": "DONE"}
            if req.get("stream"):
                chunk = {"id": "m", "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}]}
                return self._send(200, "text/event-stream", f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
            self._send(200, "application/json", json.dumps(
                {"id": "m", "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}))

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(ph, "_SEAT_TABLES", {})
    yield state
    srv.shutdown()
    srv.server_close()


def _seat_agent(relay, *, aliases=None, main=FABLE, resolved=False, providers=None, pins=None,
                base_url=None, api_mode="chat_completions", **block):
    """A session's agent on the seat. ``resolved``: built from what the resolver returns for the ``providers:``
    entry (``provider="custom"``, the lane only in ``requested_provider``), asked for by that name (True: the
    lane's); else as a plugin's lane, by name. ``base_url``, ``api_mode``: the session's own."""
    lane = {"api_key": "k", "api_mode": "chat_completions"}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({  # as written: the seat is listed first
        "model": {"provider": "cpa", "aliases": aliases or {}},
        "providers": {SEAT: {**lane, "base_url": f"{relay.url}/seat/v1"}, POOL: {**lane, "base_url": f"{relay.url}/pool/v1"},
                      **(providers or {})},
        "kanban": {"pool_health_urls": {"claude-apr": f"{relay.url}/health"}},
        "auxiliary": {"background_review": block or {"model_by_main": {"fable": "opus"}}},
    }, sort_keys=False))
    from run_agent import AIAgent

    route = {"provider": SEAT, "api_key": "k", "base_url": base_url or f"{relay.url}/seat/v1", "api_mode": api_mode}
    if resolved:
        from hermes_cli.runtime_provider import resolve_runtime_provider

        name = SEAT if resolved is True else resolved
        rt = resolve_runtime_provider(requested=name, target_model=main, explicit_base_url=base_url)
        assert (rt["provider"], rt["requested_provider"]) == ("custom", name)
        route = {key: rt[key] for key in (*route, "requested_provider")}
    return AIAgent(**route, **(pins or {}), model=main, max_iterations=3, enabled_toolsets=["skills"], quiet_mode=True, skip_context_files=True,
                   skip_memory=True, save_trajectories=False, platform="cli", session_id="sess-seat")


def _review(relay, *, explicit=False, **config):
    """The real review of a session on the seat. Returns what the user was told."""
    agent, told = _seat_agent(relay, **config), []
    agent._emit_warning = told.append
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    try:
        run = br.prepare_background_review_run(agent)
        target, _prompt = br.spawn_background_review_thread(
            agent, history, review_skills=True, review_run=run, explicit=explicit)
        target()
        assert run.request_done.is_set()   # the next turn never waits for a skipped review
    finally:
        agent.close()
    return told


@pytest.mark.parametrize("resolved", [False, True, f"custom:{SEAT}"])
def test_the_review_runs_on_the_lane_the_config_names_for_its_model(relay, resolved):
    assert _review(relay, aliases={"opus": f"{POOL}/opus"}, resolved=resolved) == []
    assert relay.asked == [("pool", "opus")]


def test_a_seat_that_is_not_reserved_keeps_its_review(relay):
    relay.reserved = ["sub-vps-3"]
    _review(relay, aliases={"opus": f"{POOL}/opus"})
    assert relay.asked == [("seat", "opus")]


@pytest.mark.parametrize("aliases", [
    {},                                 # no lane named
    {"opus": "opus"},                   # no provider: the loader would fill in model.provider
    {"opus": f"{SEAT}/opus"},           # the reserved seat itself
    {"opus": f"custom:{SEAT}/opus"},    # the same seat, spelled the other way
    {"opus": "no-such-lane/opus"},      # a lane that cannot be resolved
])
@pytest.mark.parametrize("explicit", [False, True])
def test_with_no_other_lane_the_review_is_skipped_with_one_line(relay, caplog, aliases, explicit):
    with caplog.at_level(logging.WARNING, logger="agent.fable_seat_route"):
        told = _review(relay, aliases=aliases, explicit=explicit)
    assert relay.asked == []            # neither the seat nor Fable, the model the config moved reviews off
    lines = [r.getMessage() for r in caplog.records if r.name == "agent.fable_seat_route"]
    assert len(lines) == 1 and lines[0].startswith("Background review skipped: ") and "reserved for Fable" in lines[0]
    assert len(told) == explicit        # only /refine, which was told the review started


@pytest.mark.parametrize("resolved", [False, True])
def test_a_session_on_another_endpoint_than_its_lane_keeps_its_review(relay, resolved):
    """The lane's name with a ``base_url`` of its own is not on the seat: moved, the review would leave the user's
    endpoint; with no alias it would be lost."""
    _review(relay, resolved=resolved, base_url=f"{relay.url}/own/v1")
    assert relay.asked == [("own", "opus")]


@pytest.mark.parametrize("lane_mode", ["anthropic_messages", "chat_completions"])
def test_a_messages_session_on_the_seats_url_without_its_v1_is_still_on_the_seat(relay, lane_mode):
    """The Messages client adds ``/v1`` itself, so such a session carries the URL without it."""
    seat = {"api_key": "k", "api_mode": lane_mode, "base_url": f"{relay.url}/seat/v1"}
    _review(relay, aliases={"opus": f"{POOL}/opus"}, providers={SEAT: seat},
            base_url=f"{relay.url}/seat", api_mode="anthropic_messages")
    assert relay.asked == [("pool", "opus")]


@pytest.mark.parametrize("aliases", [{}, {"opus": f"{POOL}/opus"}])
def test_a_chat_session_on_the_seats_url_without_its_v1_is_on_another_endpoint(relay, aliases):
    """Chat Completions adds no ``/v1``: ``/seat/chat/completions`` need not be ``/seat/v1/chat/completions``."""
    _review(relay, aliases=aliases, base_url=f"{relay.url}/seat")
    assert relay.paths == ["/seat/chat/completions"]


def test_the_seats_url_spelled_localhost_is_still_the_seat(relay):
    _review(relay, resolved=True, aliases={"opus": f"{POOL}/opus"},
            base_url=relay.url.replace("127.0.0.1", "localhost") + "/seat/v1")
    assert relay.asked == [("pool", "opus")]


@pytest.mark.parametrize("path,asked", [("own", "own"), ("seat", "pool")])
def test_a_lane_without_a_key_of_its_own_still_has_an_endpoint(relay, monkeypatch, path, asked):
    """The session brought its own key; in a routed profile the resolver refuses the lane for its unset ``key_env``."""
    from hermes_cli.auth import AuthError
    from hermes_cli.runtime_provider import resolve_runtime_provider

    monkeypatch.delenv("SEAT_LANE_KEY", raising=False)
    monkeypatch.setattr("agent.secret_scope.serves_routed_profile", lambda: True)
    seat = {"key_env": "SEAT_LANE_KEY", "api_mode": "chat_completions", "base_url": f"{relay.url}/seat/v1"}
    _review(relay, aliases={"opus": f"{POOL}/opus"}, providers={SEAT: seat}, base_url=f"{relay.url}/{path}/v1")
    with pytest.raises(AuthError):
        resolve_runtime_provider(requested=SEAT, target_model=FABLE)
    assert relay.asked == [(asked, "opus")]


def test_an_alias_under_the_exact_model_id_names_the_lane(relay, monkeypatch):
    monkeypatch.setattr("hermes_cli.model_registry.slot_view", lambda: {"opus": "claude-opus-5-6"})
    _review(relay, aliases={"claude-opus-5-6": f"{POOL}/claude-opus-5-6"}, model_by_main={"fable": "claude-opus-5-6"})
    assert relay.asked == [("pool", "claude-opus-5-6")]


def test_the_aliass_own_key_goes_with_it(relay, monkeypatch):
    row = {"provider": POOL, "model": "opus"}
    _review(relay, aliases={"opus": {**row, "api_key": "alias-key"}})
    assert relay.asked == [("pool", "opus")] and relay.keys == ["Bearer alias-key"]
    monkeypatch.delenv("REVIEW_ALIAS_KEY", raising=False)
    _review(relay, aliases={"opus": {**row, "api_key": "${REVIEW_ALIAS_KEY}"}})
    _review(relay, aliases={"opus": {**row, "key_env": "REVIEW_ALIAS_KEY"}})
    assert len(relay.asked) == 1        # an empty key: skipped, not sent with the lane's
    monkeypatch.setenv("REVIEW_ALIAS_KEY", "env-key")
    _review(relay, aliases={"opus": {**row, "key_env": "REVIEW_ALIAS_KEY"}})
    assert relay.keys[1:] == ["Bearer env-key"]


def test_an_alias_back_to_the_sessions_own_model_still_brings_its_key(relay):
    _review(relay, aliases={"opus": {"provider": SEAT, "model": FABLE, "api_key": "alias-key"}})
    assert relay.asked == [("seat", FABLE)] and relay.keys == ["Bearer alias-key"]


def test_a_moved_review_keeps_the_sessions_openrouter_restrictions(relay, monkeypatch):
    """The pins live on the agent, not in the route: the request of a review moved to OpenRouter carries them."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("OPENROUTER_BASE_URL", f"{relay.url}/openrouter/v1")
    _review(relay, aliases={"opus": "openrouter/anthropic/claude-opus-4.6"},
            pins={"providers_allowed": ["anthropic"], "provider_data_collection": "deny"})
    assert relay.asked == [("openrouter", "anthropic/claude-opus-4.6")]
    assert relay.bodies[0]["provider"] == {"only": ["anthropic"], "data_collection": "deny"}


def test_a_moved_review_sends_the_new_lanes_headers(relay):
    """Seat and pool on one URL, the key on neither entry: only the lane's name tells whose headers go out."""
    shared = {"api_key": "k", "api_mode": "chat_completions", "base_url": f"{relay.url}/shared/v1"}
    _review(relay, resolved=True, aliases={"opus": {"provider": POOL, "model": "opus", "api_key": "alias-key"}},
            providers={SEAT: {**shared, "extra_headers": {"X-Account": "seat"}},
                       POOL: {**shared, "extra_headers": {"X-Account": "pool"}}})
    assert relay.asked == [("shared", "opus")] and relay.keys == ["Bearer alias-key"]
    assert relay.accounts == ["pool"]


@pytest.mark.asyncio
async def test_a_refused_refine_of_a_stored_transcript_reaches_the_chat(relay, monkeypatch):
    """No cached agent: the side agent has the review callback and neither a status callback nor a printer."""
    from contextlib import nullcontext

    from gateway import session_local_recovery, session_policy, session_refine, session_tui_side
    from gateway.session_authority import LiveSession

    live = LiveSession(SimpleNamespace(chat_id="s"), "route")
    frames, threads = [], []
    live.event_stream = SimpleNamespace(publish=lambda _sid, payload, event_type: frames.append((event_type, payload["text"])))
    row = SimpleNamespace(as_openai_message=lambda: {"role": "user", "content": "hello"})
    authority = SimpleNamespace(profile_id="p", sessions={"s": live}, persistence=SimpleNamespace(
        messages=SimpleNamespace(read_conversation=lambda *_a, **_k: [row])))
    monkeypatch.setattr(session_refine, "_local_session", lambda *_a: (authority, live))
    monkeypatch.setattr(session_policy, "policy_for_source", lambda *_a: object())
    monkeypatch.setattr(session_local_recovery, "transcript_target", lambda *_a: "s")
    monkeypatch.setattr(session_tui_side, "_side_scope", lambda *_a: nullcontext())
    monkeypatch.setattr(session_tui_side, "_side_agent", lambda *_a, **_k: _seat_agent(relay, resolved=True))

    def spawn(_authority, _ref, _task, _event, body, **_kw):
        threads.append(threading.Thread(target=body, daemon=True))
        threads[0].start()

    monkeypatch.setattr(session_tui_side, "_spawn", spawn)
    await session_refine.refine_local_session(object(), live.source, None)
    threads[0].join(30)
    assert relay.asked == []
    assert len(frames) == 1 and frames[0][0] == "review.summary" and "reserved for Fable" in frames[0][1]


def test_a_parent_that_cannot_call_tools_is_skipped_the_same_way(relay, monkeypatch, caplog):
    monkeypatch.setattr(br, "_parent_can_emit_tool_calls", lambda _agent: False)
    _review(relay)
    assert relay.asked == [] and "Background review skipped: " in caplog.text


def test_a_review_that_stays_on_fable_keeps_the_seat(relay):
    _review(relay, aliases={"opus": f"{POOL}/opus"}, model_by_main={})
    assert relay.asked == [("seat", FABLE)]
