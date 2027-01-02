"""A ``model_by_main`` list gives a background review a second route (t_f716465b).

2027-01-02: every review of a ``fable-t`` session asked Claude Duet for Opus, which answered 503 ``NO_SEAT_FOR_MODEL``
259 times in 6 h; a review could not leave its session's provider, so 11 of them ended on that error. Real agents and
a real config against a loopback server that serves each lane under its own path.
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
from agent import fallback_wiring as fw
from hermes_constants import get_hermes_home

DUET, POOL = "claude-duet", "claude-alr"
ALIASES = {"opus": f"{POOL}/opus", "opus-a": f"{POOL}/opus", "opus-t": f"{DUET}/opus-t"}
# As the lane wrote it (gateway.error.log, 2027-01-02 07:56:24).
NO_SEAT = {"error": {"message": "duet-lane refused (NO_SEAT_FOR_MODEL): no seat free for opus: 3 seats are bound to other "
                                "models (3 fable): this message was not sent; retry later",
                     "type": "duet_refused", "code": "NO_SEAT_FOR_MODEL"}}


@pytest.fixture()
def lanes():
    """``asked``: (lane, model, key) of every request. ``refused``: the (lane, model) pairs that have no seat."""
    state = SimpleNamespace(asked=[], refused=set(), url="")

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, kind, body):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if "messages" not in req:   # a context-length probe
                return self._send(404, "application/json", "{}")
            route = (self.path.split("/")[1], req["model"])
            state.asked.append((*route, self.headers.get("Authorization")))
            if route in state.refused:
                return self._send(503, "application/json", json.dumps(NO_SEAT))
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
    yield state
    srv.shutdown()
    srv.server_close()


def _agent(lanes, routes, main="fable-t"):
    lane = {"api_mode": "chat_completions"}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
        "model": {"provider": DUET, "aliases": ALIASES},
        "providers": {DUET: {**lane, "api_key": "duet-key", "base_url": f"{lanes.url}/duet/v1"},
                      POOL: {**lane, "api_key": "pool-key", "base_url": f"{lanes.url}/pool/v1"}},
        "auxiliary": {"background_review": {"model_by_main": {"fable-t": routes}}},
    }))
    from run_agent import AIAgent
    from hermes_cli.runtime_provider import resolve_runtime_provider

    rt = resolve_runtime_provider(requested=DUET, target_model=main, explicit_base_url=f"{lanes.url}/duet/v1",
                                  explicit_api_key="session-key")
    return AIAgent(
        api_key=rt["api_key"], base_url=rt["base_url"], provider=rt["provider"], api_mode=rt["api_mode"],
        requested_provider=DUET, model=main, max_iterations=3, enabled_toolsets=["skills"], quiet_mode=True,
        skip_context_files=True, skip_memory=True, save_trajectories=False, platform="cli", session_id="sess-routes")


def _review(lanes, routes, before=None):
    """The real review of a ``fable-t`` session on Duet. Returns ``(routes asked, without repeats in a row; what the
    user was told)``."""
    agent, told = _agent(lanes, routes), []
    agent._emit_warning = told.append
    agent._emit_auxiliary_failure = lambda _label, error: told.append(str(error))
    if before:
        before(agent)
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    try:
        target, _prompt = br.spawn_background_review_thread(agent, history, review_skills=True)
        target()
        assert (agent.model, agent._fallback_chain) == ("fable-t", [])   # the session itself never moves
    finally:
        agent.close()
    steps = [row[:2] for row in lanes.asked]
    return [step for i, step in enumerate(steps) if i == 0 or step != steps[i - 1]], told


@pytest.mark.parametrize("second", ["opus-a", f"{POOL}/opus"])
def test_a_refused_first_route_moves_the_review_to_the_second(lanes, caplog, second):
    lanes.refused = {("duet", "opus-t")}
    with caplog.at_level(logging.INFO):
        steps, told = _review(lanes, ["opus-t", second])
    assert steps == [("duet", "opus-t"), ("pool", "opus")] and told == []
    assert [row[2] for row in lanes.asked if row[0] == "pool"] == ["Bearer pool-key"]   # never the session's key
    assert len([r for r in caplog.records if r.getMessage().startswith("Fallback activated: ")]) == 1


def test_a_first_route_that_works_is_the_only_one_asked(lanes):
    steps, told = _review(lanes, ["opus-t", "opus-a"])
    assert steps == [("duet", "opus-t")] and told == []


def test_a_string_still_has_no_second_route(lanes):
    lanes.refused = {("duet", "opus-t")}
    assert _review(lanes, "opus-t")[0] == [("duet", "opus-t")]


def test_a_later_model_on_the_sessions_provider_keeps_the_sessions_key(lanes):
    lanes.refused = {("duet", "opus-t")}
    assert _review(lanes, ["opus-t", "sonnet-t"])[0] == [("duet", "opus-t"), ("duet", "sonnet-t")]
    assert {row[2] for row in lanes.asked} == {"Bearer session-key"}


def test_a_plain_model_name_stays_with_the_session_whatever_lane_its_alias_names(lanes):
    assert _review(lanes, ["opus", "opus-a"])[0] == [("duet", "opus")]


@pytest.mark.parametrize("routes, used, named", [
    (["no-such-lane/opus", "opus-a"], ("pool", "opus"), f"{POOL}/opus"),
    (["opus-t", "no-such-lane/opus"], ("duet", "opus-t"), f"{DUET}/opus-t"),
    (["no-such-lane/opus"], ("duet", "fable-t"), "fable-t"),
])
def test_an_unknown_lane_is_left_out_with_the_routing_warning(lanes, caplog, routes, used, named):
    with caplog.at_level(logging.WARNING, logger="agent.review_routes"):
        steps, told = _review(lanes, routes)
    assert steps == [used]
    assert len(told) == 1 and "no-such-lane" in told[0] and named in told[0]
    assert [r.name for r in caplog.records if "could not be resolved" in r.getMessage()] == ["agent.review_routes"]


def test_a_review_that_moves_leaves_the_sessions_own_fallback_episode_alone(lanes):
    """The fork shares the session's id. On the session's own route its failover would otherwise rewrite the stored
    episode, and the next rebuilt session would resume on the review's fallback."""
    from agent import fallback_policy as fp

    lanes.refused, seen = {("duet", "fable-t")}, {}

    def store_an_episode(agent):
        seen["key"] = fw.key_for(agent)
        route = (seen["key"].primary_provider, seen["key"].primary_model)
        seen["row"] = fp.arm_sticky(fw.store(), seen["key"], cls="pool_pressure", now=1.0, failing=route,
                                    fallback=("cpa", "sol"), fallback_index=0)
        assert seen["row"] is not None

    assert _review(lanes, ["fable-t", "opus-a"], before=store_an_episode)[0] == [("duet", "fable-t"), ("pool", "opus")]
    assert fw._state(seen["key"]) == seen["row"]
