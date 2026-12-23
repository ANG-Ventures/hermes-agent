"""t_311416a3: a bridge 409 ``error.code=fork_seed_refused`` (claude-bpx#611) on a fork child's first call is ONE
refusal line with our own reason (``bridge_seed_refused``): no retry, no fallback lane, no fresh child, no second
request to the bridge. Any other 409, and the same code on a call that is not a fork child's first call, run as before.

Driven end to end over loopback: a fake bridge and a fake fallback endpoint (real HTTP, real OpenAI client, real
``_build_child_agent`` + ``_run_single_child``); requests are counted on both.
"""
from __future__ import annotations

import copy
import json
import logging
import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import agent.fork_ext.relay_headers as rh
from agent.subagents import spawn as dt
from tools import delegate_tool_fork as fork

_BRIDGE_REASON = "parent_only_reply_no_thinking"
_LINE = ("fork refused: the bridge cannot seed the fork from the parent's session, so it would run without the "
         "parent's cache; drop the override to fork, or report this line; a brief-only child only when the person "
         "asked for one by name [lane=claude-btpr reason=bridge_seed_refused]")
_TOOLS = [{"type": "function", "function": {"name": n, "description": n,
                                            "parameters": {"type": "object", "properties": {}}}}
          for n in ("read_file", "terminal")]


def _refusal(code, reason=_BRIDGE_REASON):
    return {"error": {"type": "invalid_request_error", "code": code, "reason": reason, "retryable": False,
                      "message": f"refused before any upstream turn ({reason})"}}


def _handler(name, log, script):
    """``script(name, body, n)`` -> ``(status, payload)``; ``n`` counts this server's chat calls."""
    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if not self.path.endswith("/chat/completions"):
                self.send_response(404)
                self.end_headers()
                return
            log.append(name)
            status, payload = script(name, body, log.count(name))
            if status == 200 and body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                msg = payload["choices"][0]["message"]
                for ch in ({"id": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": msg["content"]},
                                                    "finish_reason": None}]},
                           {"id": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}):
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if status == 409:
                self.send_header("x-should-retry", "false")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a, **k):
            pass
    return H


def _ok(text, tool_call=False):
    msg = {"role": "assistant", "content": text}
    if tool_call:
        msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": "/nonexistent-t311416a3"})}}]}
    return 200, {"id": "m", "object": "chat.completion", "model": "m",
                 "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tool_call else "stop"}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}


def _run(script, *, stream=False, chain=True, as_fork=True):
    """Fork (or the parent itself, ``as_fork=False``) against the fake bridge; returns ``(log, result, agent)``."""
    log: list = []
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _handler(n, log, script)) for n in ("bridge", "fallback")]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    bridge, fallback = (f"http://127.0.0.1:{s.server_address[1]}/v1" for s in servers)
    rh.reset_affinity_relay_origins()
    try:
        with ExitStack() as st:
            st.enter_context(patch.object(rh, "_provider_base_url", lambda n: bridge if n == "claude-btpr" else None))
            st.enter_context(patch("tools.schemas.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
            st.enter_context(patch("tools.schemas.check_toolset_requirements", return_value={}))
            st.enter_context(patch("agent.subagents.config._load_config", return_value={}))
            st.enter_context(patch("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **k: None))
            st.enter_context(patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", lambda *a, **k: None))
            from run_agent import AIAgent
            parent = AIAgent(api_key="test-key", base_url=bridge, provider="claude-btpr", model="claude-fable-5-2",
                             api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
                             session_id="20261215_074000_a1b2c3",
                             fallback_model=[{"provider": "custom", "model": "fallback-model", "base_url": fallback,
                                              "api_key": "k2"}] if chain else [])
            parent._cached_system_prompt = "SYS"
            parent._cache_ttl = "1h"
            parent._session_messages = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
            rh.note_main_turn_served_by(parent, "claude-btpr", {"x-pool-served-by": "sub-vps-5"})
            parent.last_served_at -= 60
            if not as_fork:
                parent._disable_streaming = not stream
                return log, parent.run_conversation("hi", conversation_history=[]), parent
            child = dt._build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                          max_iterations=3, task_count=1, parent_agent=parent, inherit_mode="fork")
            child._disable_streaming = not stream
            assert child._fork_pin_armed is True and child._inherit_mode == "fork"
            return log, dt._run_single_child(0, "verify", child, parent), child
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()


def _bridge_refuses(code, payload=None):
    return lambda name, body, n: (409, payload or _refusal(code)) if name == "bridge" else _ok("served by fallback")


@pytest.mark.parametrize("chain", [True, False], ids=["chain", "no-chain"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_seed_refusal_on_the_first_call_is_one_refusal_line_and_nothing_else(caplog, stream, chain):
    with caplog.at_level(logging.INFO):
        log, result, child = _run(_bridge_refuses("fork_seed_refused"), stream=stream, chain=chain)
    assert result["error"] == _LINE
    assert _BRIDGE_REASON not in result["error"]               # nothing copied from the bridge's reason text
    assert log == ["bridge"]                                    # one bridge call, no retry, fallback endpoint: 0
    assert (child.provider, child.model) == ("claude-btpr", "claude-fable-5-2")
    assert "boomerang.fork_ineligible reason=bridge_seed_refused" in caplog.text   # the refused-fork record
    # Route record: requested fork, got refused; not counted as a cold first call, not a route mismatch.
    assert (child._inherit_route_requested, child._inherit_route) == ("fork", "refused")
    assert "blackbox.fork_first_call_cold" not in caplog.text
    assert "blackbox.fork_route_mismatch" not in caplog.text


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_seed_refusal_is_decided_before_text_recovery_can_resend(caplog, stream):
    """Prism f5004ae70f7a: a reason text the image-rejection heuristic recognises never drives a resend."""
    with caplog.at_level(logging.INFO):
        log, result, child = _run(_bridge_refuses("fork_seed_refused", _refusal("fork_seed_refused",
                                                                                "image_url is not supported")),
                                  stream=stream)
    assert result["error"] == _LINE and log == ["bridge"]
    assert not child._image_rejecting_models                    # no state changed by a recovery heuristic
    assert "blackbox.fork_first_call_cold" not in caplog.text


def test_an_alias_code_is_not_a_seed_refusal(caplog):
    """Prism f790549b7d5c: ``error_code`` (no ``error.code``) is a plain 409, handled as on main."""
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        log, result, child = _run(_bridge_refuses(None, {"error": {"error_code": "fork_seed_refused",
                                                                   "message": "session conflict"}}))
    assert result["error"].startswith("fork refused: the fork's first call failed on the parent's lane")
    assert "bridge_seed_refused" not in result["error"] and log == ["bridge"] and child._inherit_route == "fork"
    assert "boomerang.fork_ineligible reason=pin_refused:format_error" in caplog.text


def test_another_409_code_on_the_first_call_is_handled_as_before(caplog):
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        log, result, _ = _run(_bridge_refuses("some_other_conflict"))
    # As on main (t_855481e7): the unserved first call is refused at the fallback step, never sent elsewhere.
    assert result["error"].startswith("fork refused: the fork's first call failed on the parent's lane")
    assert "bridge_seed_refused" not in result["error"] and log == ["bridge"]
    assert "boomerang.fork_ineligible reason=pin_refused:format_error" in caplog.text


def test_the_code_on_a_non_fork_call_is_handled_as_before():
    log, result, agent = _run(_bridge_refuses("fork_seed_refused"), as_fork=False)
    assert log == ["bridge", "fallback"] and agent.provider == "custom"   # main: an unlisted 4xx falls back
    assert "fork refused" not in str(result.get("error") or "")


def test_the_code_on_a_later_child_turn_is_handled_as_before():
    """The bridge's stated limit (parent not on that bridge): a later child turn can draw the same code. After the
    first call is served the child falls back as any child (t_855481e7), with the fallback announced; unchanged."""
    def script(name, body, n):
        if name == "fallback":
            return _ok("served by fallback")
        return _ok(None, tool_call=True) if n == 1 else (409, _refusal("fork_seed_refused"))
    log, result, child = _run(script)
    assert log == ["bridge", "bridge", "fallback"]
    assert result["status"] == "completed" and result["model"] == "fallback-model" and child.provider == "custom"


@pytest.mark.parametrize("agent,status,body,hit", [
    ({}, 409, _refusal("fork_seed_refused"), True),
    ({}, 409, {"error": {"code": "FORK_SEED_REFUSED"}}, True),                         # code only, no reason
    ({}, 409, {"error": {"code": "other", "reason": "fork_seed_refused"}}, False),     # never on the reason
    ({}, 409, {"type": "invalid_request_error", "code": "fork_seed_refused"}, True),   # SDK-unwrapped error object
    ({}, 409, {"error": {"error_code": "fork_seed_refused"}}, False),                  # no alias
    ({}, 409, {"error_code": "fork_seed_refused"}, False),
    ({}, 409, {"error": {"message": json.dumps({"error": {"code": "fork_seed_refused"}})}}, False),  # no JSON in text
    ({}, 400, _refusal("fork_seed_refused"), False),
    ({"_fork_first_served": True}, 409, _refusal("fork_seed_refused"), False),
    ({"_inherit_mode": None}, 409, _refusal("fork_seed_refused"), False),
    ({"_fork_pin_armed": False}, 409, _refusal("fork_seed_refused"), False),
])
def test_match_is_a_fork_childs_unserved_first_call_and_the_code(agent, status, body, hit):
    a = SimpleNamespace(**{"_inherit_mode": "fork", "_fork_pin_armed": True, "provider": "claude-btpr", **agent})
    err = SimpleNamespace(status_code=status, body=body, response=SimpleNamespace(headers={}))
    if hit:
        with pytest.raises(fork.ForkSeedRefused) as exc:
            fork.raise_if_fork_seed_refused(a, err)
        assert exc.value.reason == "bridge_seed_refused" and str(exc.value) == _LINE and a._inherit_route == "refused"
    else:
        assert fork.raise_if_fork_seed_refused(a, err) is None and not hasattr(a, "_inherit_route")
