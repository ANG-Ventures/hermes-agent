"""A main-lane call on a lane we serve ourselves (``spark-*``) has no account seat: its receipt is ``local:<host>`` and
an attempt id, both proven by the one HTTP request that carried the id (t_8b61acb4).

Every call goes from config.yaml over a real socket, with the real SDK client, to the real Blackbox store.
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import aux_accounting, auxiliary_client as ac
from agent.fork_ext import relay_headers as rh, self_served
from tests.run_agent import test_named_custom_billing as billing
from tests.run_agent.test_named_custom_billing import MODEL, URL, _configure

home = billing.home   # the fixture: a temporary home with the real Blackbox hooks
SPARK = "spark-ds41f"


def _entry(url, **extra):
    return {"base_url": url, "api_key": "k-spark-1234", **extra}


def _calls(home):
    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        return conn.execute("SELECT provider, sub_key, attribution, route_id, route_id_origin, http_status"
                            " FROM turn_api_calls ORDER BY turn_id, seq").fetchall()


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
def _gate(refusals=0):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gate)
    server.seen, server.refusals = [], refusals
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", server.seen
    finally:
        server.shutdown()
        server.server_close()


def _turn(runtime, streaming=False, before=None):
    """One main-lane turn on a resolved ``runtime``."""
    from run_agent import AIAgent

    with patch("tools.schemas.get_tool_definitions", return_value=[]):
        agent = AIAgent(model=MODEL, quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="s", platform="cli",
                        **{k: runtime.get(k) for k in ("api_key", "base_url", "provider", "requested_provider", "api_mode")})
    agent._disable_streaming = not streaming
    if before:
        before(agent)
    assert agent.run_conversation("hello")["final_response"] == "done"


def _resolved(requested, **kwargs):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    return resolve_runtime_provider(requested=requested, target_model=MODEL, **kwargs)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("agent.turn_api_error.jittered_backoff", lambda *_a, **_k: 0.0, raising=False)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("requested", [SPARK, "custom:spark-ds41f", "Spark DS"])
def test_each_attempt_is_recorded_under_the_id_the_gate_received(home, requested, streaming):
    """The refused attempt has its own row, id and host."""
    with _gate(refusals=1) as (url, seen):
        _configure(home, {SPARK: _entry(url, name="Spark DS")})
        _turn(_resolved(requested), streaming)
    rows = _calls(home)
    assert [(r[0], r[1], r[2], r[4], r[5]) for r in rows] == [
        (SPARK, "local:127.0.0.1", "wire", "harness", status) for status in (503, 200)]
    assert [r[3] for r in rows] == seen and len(set(seen)) == 2 and all(rh.ROUTE_ID_RE.fullmatch(i) for i in seen)


def _assert_nothing_recorded(home):
    rows = _calls(home)
    assert rows and [(r[1], r[3]) for r in rows] == [(None, None)] * len(rows)


@pytest.mark.parametrize("key,display", [("my-box", "my-box"), ("my-box", SPARK), ("sparkling", "sparkling")])
def test_an_entry_whose_key_is_not_a_spark_lane_gets_neither(home, key, display):
    with _gate() as (url, seen):
        _configure(home, {key: _entry(url, name=display)})
        _turn(_resolved(display))
    _assert_nothing_recorded(home)
    assert seen == [None]


def test_an_entry_dialled_at_an_address_it_does_not_name_gets_neither(home):
    with _gate() as (url, seen):
        _configure(home, {SPARK: _entry(URL)})
        _turn(_resolved(SPARK, explicit_base_url=url))
    _assert_nothing_recorded(home)
    assert seen == [None]


@pytest.mark.parametrize("own_address", [True, False])
def test_a_delegated_child_gets_neither(home, own_address):
    from agent.subagents.config import _resolve_delegation_credentials

    with _gate() as (url, seen):
        _configure(home, {SPARK: _entry(url if own_address else URL)})
        creds = _resolve_delegation_credentials({"provider": SPARK, "base_url": url, "model": MODEL}, None)
        _turn(creds, before=lambda agent: setattr(agent, "_delegate_depth", 1))
    _assert_nothing_recorded(home)
    assert seen == [None]


def test_a_child_that_inherits_the_route_gets_neither(home):
    with _gate() as (url, seen):
        _configure(home, {SPARK: _entry(url)})
        _turn(_resolved(SPARK), before=lambda agent: setattr(agent, "_delegate_depth", 1))
    _assert_nothing_recorded(home)
    assert seen == [None]


@pytest.mark.parametrize("own_address", [True, False])
def test_an_auxiliary_call_gets_neither(home, own_address):
    with _gate() as (url, seen):
        _configure(home, {SPARK: _entry(url if own_address else URL)})
        token = aux_accounting.set_blackbox_turn(SimpleNamespace(session_id="s"), "t1")
        try:
            ac.call_llm(task="title_generation", provider=SPARK, model=MODEL, base_url=url,
                        messages=[{"role": "user", "content": "hello"}])
        finally:
            aux_accounting.reset_blackbox_turn(token)
    _assert_nothing_recorded(home)
    assert seen == [None]


def test_a_request_that_went_elsewhere_records_neither(home):
    """The agent's own base_url still names the entry: only the request shows where the call went."""
    def _dial_elsewhere(agent):
        agent._client_kwargs = {**agent._client_kwargs, "base_url": other}

    with _gate() as (other, seen), _gate() as (url, unused):
        _configure(home, {SPARK: _entry(url)})
        _turn(_resolved(SPARK), before=_dial_elsewhere)
    assert rh.ROUTE_ID_RE.fullmatch(seen[0]) and not unused
    _assert_nothing_recorded(home)


@pytest.mark.parametrize("sent,seat", [
    ([], None),                                                           # it never left
    (["http://10.0.0.7:8010/v1/chat/completions"], "local:10.0.0.7"),
    (["http://10.0.0.7:8010/v1/chat/completions"] * 2, None),             # resent under the same id
    (["http://10.0.0.8:8010/v1/chat/completions"], None),
    (["http://10.0.0.7:8011/v1/chat/completions"], None),
    (["http://10.0.0.7:8010/v2/chat/completions"], None),
])
def test_only_one_request_to_the_entrys_own_address_is_a_receipt(sent, seat):
    assert self_served._Attempt(URL, sent).seat() == seat


@pytest.mark.parametrize("base,seat", [
    ("http://[fd00::7]:8010/v1", "local:fd00::7"),
    ("https://api.example.com/v1", None),   # the name on somebody else's host proves nothing
])
def test_the_host_is_named_whole_and_only_on_our_own_network(base, seat):
    assert self_served._Attempt(base, [f"{base}/chat/completions"]).seat() == seat


def test_the_glm_gate_keeps_the_call_id_as_its_one_attempt_id():
    """The usage ledger joins that gate's rows by the call id, and only while the row has no route id."""
    agent, kwargs = SimpleNamespace(provider="custom", requested_provider="spark-glm53", base_url=URL, model="glm",
                                    api_mode="chat_completions"), {}
    assert rh.stamp_call_id(agent, kwargs)
    assert rh.stamp_correlation_headers(agent, kwargs) is None
    assert rh.ROUTE_ID_HEADER not in kwargs["extra_headers"]
