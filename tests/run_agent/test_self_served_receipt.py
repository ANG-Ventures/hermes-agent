"""A lane we serve ourselves (``spark-*``) has no account seat: its receipt is ``local:<host dialled>`` and an
attempt id the agent mints per upstream attempt (t_8b61acb4).

As in ``test_named_custom_billing``, a turn starts at config.yaml and ends in the real Blackbox store.
"""
import asyncio
import json
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from agent import aux_accounting, auxiliary_client as ac, chat_completion_helpers as cch
from agent.fork_ext import relay_headers as rh, self_served
from tests.run_agent import test_named_custom_billing as billing
from tests.run_agent.test_named_custom_billing import MODEL, URL, _agent, _configure, _response

OTHER_COPY = "http://10.0.0.8:8010/v1"
home = billing.home   # the fixture: a temporary home with the real Blackbox hooks


def _entry(url=URL, **extra):
    return {"base_url": url, "api_key": "k-spark-1234", **extra}


def _calls(home):
    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        return conn.execute("SELECT provider, sub_key, attribution, route_id, route_id_origin, http_status"
                            " FROM turn_api_calls ORDER BY turn_id, seq").fetchall()


def _sent_ids(agent):
    return [(c.kwargs.get("extra_headers") or {}).get(rh.ROUTE_ID_HEADER)
            for c in agent.client.chat.completions.create.call_args_list]


@pytest.mark.parametrize("requested,entry,url", [
    ("spark-ds41f", {}, URL),
    ("custom:spark-ds41f", {}, OTHER_COPY),   # the same lane on another host: the address decides, not the name
    ("Spark DS", {"name": "Spark DS"}, URL),
])
def test_each_call_records_the_dialled_host_and_its_own_attempt_id(home, requested, entry, url):
    _configure(home, {"spark-ds41f": _entry(url, **entry)})
    agent = _agent(requested)
    replies = iter([True, False])
    agent.client.chat.completions.create.side_effect = lambda *_a, **_k: _response(tool=next(replies))
    agent.run_conversation("hello")
    rows, seat = _calls(home), f"local:{httpx.URL(url).host}"
    assert [(r[0], r[1], r[2], r[4]) for r in rows] == [("spark-ds41f", seat, "wire", "harness")] * 2
    ids = [r[3] for r in rows]
    assert len(set(ids)) == 2 and all(rh.ROUTE_ID_RE.fullmatch(i) for i in ids)
    assert ids == _sent_ids(agent)


@pytest.mark.parametrize("name,url", [
    ("my-box", URL),                              # a private address alone does not say we serve it
    ("spark-ds41f", "https://api.example.com/v1"),   # nor does the name on somebody else's host
    ("sparkling", URL),
])
def test_any_other_named_endpoint_gets_neither(home, name, url):
    _configure(home, {name: _entry(url)})
    agent = _agent(name)
    agent.run_conversation("hello")
    assert [(r[0], r[1], r[3]) for r in _calls(home)] == [(name, None, None)]
    assert _sent_ids(agent) == [None]


def test_an_entry_dialled_at_an_address_it_does_not_name_gets_neither(home):
    _configure(home, {"spark-ds41f": _entry()})
    agent = _agent("spark-ds41f", explicit_base_url=OTHER_COPY)
    agent.run_conversation("hello")
    assert [(r[0], r[1], r[3]) for r in _calls(home)] == [("custom", None, None)]
    assert _sent_ids(agent) == [None]


def test_a_switch_away_mid_call_keeps_the_host_that_was_dialled(home):
    _configure(home, {"spark-ds41f": _entry()})
    agent = _agent("spark-ds41f")

    def _create(*_a, **_k):
        agent.base_url = OTHER_COPY
        return _response()

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    assert _calls(home)[0][:2] == ("spark-ds41f", "local:10.0.0.7")


class _Gate(BaseHTTPRequestHandler):
    """Refuses the first ``server.refusals`` model calls with a 503, then answers."""

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(self.headers.get(rh.ROUTE_ID_HEADER))
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        base = {"id": "c", "created": 1, "model": MODEL}
        if len(self.server.seen) <= self.server.refusals:
            status, kind, out = 503, "application/json", b'{"error": {"message": "busy"}}'
        elif body.get("stream"):
            chunks = [{**base, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]},
                {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}]
            status, kind = 200, "text/event-stream"
            out = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"
        else:
            status, kind = 200, "application/json"
            out = json.dumps({**base, "object": "chat.completion", "usage": usage, "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("x-pool-route-id", "0" * 32)   # no relay is in front: only the id we sent counts
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *_a):
        pass


@contextmanager
def _gate(refusals):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gate)
    server.seen, server.refusals = [], refusals
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", server.seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("streaming", [False, True])
def test_the_gate_receives_the_id_each_attempt_is_recorded_under(home, monkeypatch, streaming):
    """Over a real socket with the real SDK client: the refused attempt has its own row, id and host."""
    from run_agent import AIAgent

    monkeypatch.setattr("agent.turn_api_error.jittered_backoff", lambda *_a, **_k: 0.0, raising=False)
    with _gate(refusals=1) as (url, seen):
        _configure(home, {"spark-ds41f": _entry(url)})
        with patch("tools.schemas.get_tool_definitions", return_value=[]):
            agent = AIAgent(model=MODEL, quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="s",
                            platform="cli", api_key="k-spark-1234", base_url=url, provider="custom",
                            requested_provider="spark-ds41f", api_mode="chat_completions")
        agent._disable_streaming = not streaming
        assert agent.run_conversation("hello")["final_response"] == "done"
    rows = _calls(home)
    assert [(r[1], r[5]) for r in rows] == [("local:127.0.0.1", 503), ("local:127.0.0.1", 200)]
    assert [r[3] for r in rows] == seen and len(set(seen)) == 2


def _aux_call(use_async=False, **route):
    """One auxiliary call inside a turn, from the public entry point to the Blackbox row."""
    ask = {"task": "title_generation", "provider": "spark-ds41f", "model": MODEL,
           "messages": [{"role": "user", "content": "hello"}], **route}
    token = aux_accounting.set_blackbox_turn(SimpleNamespace(session_id="s"), "t1")
    try:
        return asyncio.run(ac.async_call_llm(**ask)) if use_async else ac.call_llm(**ask)
    finally:
        aux_accounting.reset_blackbox_turn(token)


@pytest.mark.parametrize("use_async", [False, True])
def test_an_auxiliary_retry_sends_a_new_id_and_records_the_one_that_was_served(home, monkeypatch, use_async):
    monkeypatch.setattr(ac, "_TRANSIENT_RETRY_BACKOFF_BASE", 0.0)
    with _gate(refusals=1) as (url, seen):
        _configure(home, {"spark-ds41f": _entry(url)})
        _aux_call(use_async)
    assert len(set(seen)) == 2 and all(rh.ROUTE_ID_RE.fullmatch(i or "") for i in seen)
    (row,) = _calls(home)
    assert (row[0], row[1], row[3], row[4]) == ("spark-ds41f", "local:127.0.0.1", seen[1], "harness")


def test_an_auxiliary_call_at_an_address_the_entry_does_not_name_gets_neither(home):
    with _gate(refusals=0) as (url, seen):
        _configure(home, {"spark-ds41f": _entry()})
        _aux_call(base_url=url)
    assert seen == [None]
    (row,) = _calls(home)
    assert (row[0], row[1], row[3]) == ("spark-ds41f", None, None)


def test_an_ipv6_host_is_named_whole():
    assert self_served.self_served_seat("spark-ds41f", "http://[fd00::7]:8010/v1") == "local:fd00::7"


def test_the_glm_gate_keeps_the_call_id_as_its_one_attempt_id():
    """The usage ledger joins that gate's rows by the call id, and only while the row has no route id."""
    agent, kwargs = SimpleNamespace(provider="spark-glm53", base_url=URL, model="glm", api_mode="chat_completions"), {}
    assert cch.stamp_call_id(agent, kwargs)
    assert cch.stamp_correlation_headers(agent, kwargs) is None
    assert rh.ROUTE_ID_HEADER not in kwargs["extra_headers"]
