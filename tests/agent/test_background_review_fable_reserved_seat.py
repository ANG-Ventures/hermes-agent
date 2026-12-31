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

    state = SimpleNamespace(asked=[], reserved=["sub-vps-27"], url="")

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


def _review(relay, *, aliases=None, explicit=False, main=FABLE, **block):
    """The real review of a session on the seat. Returns what the user was told."""
    lane = {"api_key": "k", "api_mode": "chat_completions"}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
        "model": {"provider": "cpa", "aliases": aliases or {}},
        "providers": {SEAT: {**lane, "base_url": f"{relay.url}/seat/v1"}, POOL: {**lane, "base_url": f"{relay.url}/pool/v1"}},
        "kanban": {"pool_health_urls": {"claude-apr": f"{relay.url}/health"}},
        "auxiliary": {"background_review": block or {"model_by_main": {"fable": "opus"}}},
    }))
    from run_agent import AIAgent

    agent = AIAgent(api_key="k", base_url=f"{relay.url}/seat/v1", provider=SEAT, api_mode="chat_completions", model=main,
                    max_iterations=3, enabled_toolsets=["skills"], quiet_mode=True, skip_context_files=True,
                    skip_memory=True, save_trajectories=False, platform="cli", session_id="sess-seat")
    told = []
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


def test_the_review_runs_on_the_lane_the_config_names_for_its_model(relay):
    assert _review(relay, aliases={"opus": f"{POOL}/opus"}) == []
    assert relay.asked == [("pool", "opus")]


def test_a_seat_that_is_not_reserved_keeps_its_review(relay):
    relay.reserved = ["sub-vps-3"]
    _review(relay, aliases={"opus": f"{POOL}/opus"})
    assert relay.asked == [("seat", "opus")]


@pytest.mark.parametrize("aliases", [
    {},                                 # no lane named
    {"opus": "opus"},                   # no provider: the loader would fill in model.provider
    {"opus": f"{SEAT}/opus"},           # the reserved seat itself
    {"opus": "no-such-lane/opus"},      # a lane that cannot be resolved
])
@pytest.mark.parametrize("explicit", [False, True])
def test_with_no_other_lane_the_review_is_skipped_with_one_line(relay, caplog, aliases, explicit):
    with caplog.at_level(logging.WARNING, logger="agent.background_review"):
        told = _review(relay, aliases=aliases, explicit=explicit)
    assert relay.asked == []            # neither the seat nor Fable, the model the config moved reviews off
    lines = [r.getMessage() for r in caplog.records if r.name == "agent.background_review"]
    assert len(lines) == 1 and lines[0].startswith("Background review skipped: ") and "reserved for Fable" in lines[0]
    assert len(told) == explicit        # only /refine, which was told the review started


def test_a_static_route_onto_a_reserved_seat_moves_too(relay):
    _review(relay, aliases={"opus": f"{POOL}/opus"}, provider=SEAT, model="opus")
    assert relay.asked == [("pool", "opus")]


def test_a_parent_that_cannot_call_tools_is_skipped_the_same_way(relay, monkeypatch, caplog):
    monkeypatch.setattr(br, "_parent_can_emit_tool_calls", lambda _agent: False)
    _review(relay)
    assert relay.asked == [] and "Background review skipped: " in caplog.text


def test_a_review_that_stays_on_fable_keeps_the_seat(relay):
    _review(relay, aliases={"opus": f"{POOL}/opus"}, model_by_main={})
    assert relay.asked == [("seat", FABLE)]
