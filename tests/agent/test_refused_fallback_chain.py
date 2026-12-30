"""A turn whose providers refuse the connection (t_cfa9ff56, measured 2026-12-30): 39 connection attempts over
198 s and no reply, because the auto-recovery ladder kept retrying the last dead rung after the chain was spent,
and a fallback on the address that had just refused waited 20 s for it again. Fake transport; the ports are nobody's lane door."""

import json

import httpx
import pytest
import yaml

from agent import auxiliary_client as ac
from agent.refused_routes import is_connection_refused

DEAD, DEAD_2, GOOD = "http://localhost:9", "http://localhost:11", "http://localhost:13"
OPUS = [{"provider": "claude-alr", "model": "opus"}, {"provider": "claude-elr", "model": "opus"}]


def _healthy(request):
    base = {"id": "c1", "created": 1, "model": "opus"}
    if not json.loads(request.content).get("stream"):
        return httpx.Response(200, request=request, json={**base, "object": "chat.completion", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "healthy"}, "finish_reason": "stop"}]})
    chunks = [{"index": 0, "delta": {"role": "assistant", "content": "healthy"}, "finish_reason": None},
              {"index": 0, "delta": {}, "finish_reason": "stop"}]
    body = "".join(f"data: {json.dumps({**base, 'object': 'chat.completion.chunk', 'choices': [c]})}\n\n" for c in chunks)
    return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                          content=(body + "data: [DONE]\n\n").encode())


class _Cut(httpx.SyncByteStream):
    """A relay that dies after it accepted the request, before the first token."""

    def __iter__(self):
        raise httpx.ReadError("connection reset")
        yield


@pytest.fixture
def run(tmp_path, monkeypatch):
    """``run(chain, elr=..., elr_replies=[...])`` plays one turn (``elr_replies``: DEAD_2's statuses, "cut" or "timeout", then it refuses); returns (result, relay waits, ports asked, other waits)."""
    def _run(chain, *, elr=DEAD_2, elr_replies=(), listening=(), elr_wire="chat_completions"):
        home = tmp_path / "home"
        home.mkdir()
        lanes = {"relay": DEAD, "claude-alr": DEAD, "claude-elr": elr}
        (home / "config.yaml").write_text(yaml.safe_dump({
            "model": {"provider": "relay", "default": "m"}, "fallback_providers": chain,
            "providers": {name: {"base_url": url, "api_key": "test-key",
                                 "api_mode": elr_wire if name == "claude-elr" else "chat_completions",
                                 "models": {m: {"context_length": 200000} for m in ("m", "opus")}}
                          for name, url in lanes.items()}}))
        monkeypatch.setenv("HERMES_HOME", str(home))
        ac._reset_aux_unhealthy_cache()
        relay_waits, ports, ladder, replies = [], [], [], list(elr_replies)

        def send(self, request, **kwargs):
            if not request.url.path.endswith(("/chat/completions", "/responses")):
                raise httpx.ConnectError("refused", request=request) from ConnectionRefusedError(111, "refused")
            ports.append(request.url.port)
            if request.url.port == 13:
                return _healthy(request)
            if request.url.port == 11 and replies:
                if replies[0] == "timeout":
                    replies.clear()
                    raise httpx.ConnectTimeout("timed out", request=request)
                if replies[0] == "cut":
                    replies.clear()
                    return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"}, stream=_Cut())
                return httpx.Response(replies.pop(0), request=request, json={"error": {"message": "down"}})
            raise httpx.ConnectError("refused", request=request) from ConnectionRefusedError(111, "refused")

        monkeypatch.setattr(httpx.Client, "send", send)
        monkeypatch.setattr("agent.turn_recovery._wait_for_local_relay",
                            lambda url, budget, **k: relay_waits.append(url) or (False, budget))
        monkeypatch.setattr("agent.refused_routes._tcp_listening", lambda host, port: port in listening)
        monkeypatch.setattr("agent.turn_recovery_autorecover.ladder_wait_seconds",
                            lambda *a, **k: ladder.append("ladder") or 0.0)
        from run_agent import AIAgent
        agent = AIAgent(api_key="test-key", base_url=DEAD, provider="relay", model="m", api_mode="chat_completions",
                        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[],
                        fallback_model=chain)
        monkeypatch.setattr(agent, "_try_recover_primary_transport", lambda *a, **k: ladder.append("rebuild"))
        return agent.run_conversation("hello"), relay_waits, ports, ladder
    yield _run
    ac._reset_aux_unhealthy_cache()


def test_every_rung_refused_ends_the_turn_naming_the_providers(run):
    result, relay_waits, _ports, ladder = run(OPUS)

    assert result["failed"]
    for name in ("relay, claude-alr (localhost:9)", "claude-elr (localhost:11)"):
        assert name in result["final_response"]
    assert ladder == [], "the turn kept retrying after every rung was refused"
    assert relay_waits == [DEAD, DEAD_2], "one restart wait per dead address"


def test_a_chain_on_the_dead_address_only_is_not_walked_again(run):
    result, relay_waits, _ports, ladder = run(OPUS[:1])

    assert "relay, claude-alr (localhost:9)" in result["final_response"]
    assert (relay_waits, ladder) == ([DEAD], [])


def test_a_rung_on_the_refused_address_is_skipped_for_the_healthy_one(run):
    result, relay_waits, ports, _ladder = run(OPUS, elr=GOOD)

    assert result["final_response"] == "healthy"
    assert relay_waits == [DEAD], "the second rung on the dead address waited again"
    assert ports[-1] == 13


@pytest.mark.parametrize("reply", [503, "cut"])
def test_a_last_rung_that_fails_another_way_keeps_the_recovery_ladder(run, reply):
    """It counts even when the same rung refuses its next connection, also when a stream was cut
    and its retry inside the same API call is refused (the turn then only sees the refusal)."""
    result, _waits, _ports, ladder = run(OPUS, elr_replies=[reply])

    assert "ladder" in ladder
    assert "No model provider accepted" not in result["final_response"]


@pytest.mark.parametrize("reply", ["cut", "timeout"])
def test_a_failure_the_responses_stream_retried_keeps_the_recovery_ladder(run, reply):
    """The Responses runtime retries inside one API call: once for a cut stream, once for a failed connect."""
    result, _waits, ports, ladder = run(OPUS, elr_replies=[reply], elr_wire="codex_responses")

    assert 11 in ports
    assert "ladder" in ladder
    assert "No model provider accepted" not in result["final_response"]


def test_a_responses_rung_that_only_refuses_still_ends_the_turn(run):
    result, _waits, ports, ladder = run(OPUS, elr_wire="codex_responses")

    assert 11 in ports
    assert "claude-elr (localhost:11)" in result["final_response"]
    assert ladder == []


def test_a_refused_address_that_listens_again_is_tried(run):
    _result, relay_waits, _ports, _ladder = run(OPUS[:1], listening={9})

    assert relay_waits == [DEAD, DEAD], "the rung on the live address was skipped"


def test_only_a_refused_socket_counts_as_refused():
    wrapped = httpx.ConnectError("x")
    wrapped.__cause__ = ConnectionRefusedError(111, "refused")
    assert is_connection_refused(wrapped)
    assert not is_connection_refused(httpx.ConnectTimeout("x"))
    assert not is_connection_refused(httpx.ConnectError("name resolution failed"))
