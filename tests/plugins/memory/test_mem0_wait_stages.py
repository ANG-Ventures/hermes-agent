"""The mem0.prefetch_wait line says where a turn's time went (t_34114ac8): request sent, answer read, waiter awake.

Every exchange here is a real one over loopback; only the late waiter is a stand-in."""

import logging
import re
import socket
import threading
import time

import pytest

from tests.plugins.memory.test_mem0_hindsight_backend import make, stores  # noqa: F401 (fixtures)
from tests.plugins.memory.test_mem0_prefetch_current_turn import _Client, _provider, _TrickleServer

# The pattern of hermes-home var/oneshot/hs-missrate.py, which counts the turns without memory from this line.
HS_MISSRATE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d):\d\d,\d+ .*mem0\.prefetch_wait outcome=(\w+) waited_ms=(\d+)(.*)$")
FIELDS = re.compile(r"mem0\.prefetch_wait outcome=\w+ waited_ms=(?P<waited>\d+) elapsed_ms=(?P<elapsed>\d+) budget_ms=\d+ "
                    r"inflight=\d+ q=\w+ qlen=\d+(?: late=\w+)?(?: error=\w+ status=\S+)? "
                    r"sent_ms=(?P<sent>\d+|-) recv_ms=(?P<recv>\d+|-) woke_late_ms=(?P<late>\d+)"
                    r"(?: loadavg_1m=(?P<load>[\d.]+|-) threads=(?P<threads>\d+))?$")
NAS = "where is the backup schedule for the nas"


def _turn(caplog, p, q, *, ends=True, done=None):
    """One turn: (what hs-missrate.py reads of its line, the line's fields)."""
    caplog.clear()
    h = p.on_turn_start(1, q)
    if ends:   # the search is over before the turn asks, so a busy test host cannot make it a timeout
        assert h.done.wait(20)
    if done:
        h.done = done(h.done)
    p.prefetch(q, turn_handle=h)
    (line,) = [m for r in caplog.records if "mem0.prefetch_wait" in (m := r.getMessage())]
    parsed, fields = HS_MISSRATE.match(f"2027-01-01 07:20:21,871 INFO [s] plugins.memory.mem0: {line}"), FIELDS.fullmatch(line)
    assert parsed and fields, line
    assert parsed[3] == fields["waited"] and q not in line
    return parsed, fields


@pytest.fixture
def server(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    caplog.set_level(logging.INFO)
    srv = _TrickleServer("body")
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.3, prefetch_grace_ms=200)
    p._host, p._client = f"http://127.0.0.1:{srv.port}", None
    yield p
    srv.close()


def _in_order(f):
    return 0 <= int(f["sent"]) <= int(f["recv"]) <= int(f["elapsed"])


def test_an_answered_turn_was_sent_then_received(server, caplog):
    parsed, f = _turn(caplog, server, NAS)
    assert parsed[2] == "ok" and _in_order(f) and f["late"] == "0" and f["load"] is None


def test_an_answer_from_keywords_has_the_same_fields_after_its_mark(stores, make, monkeypatch, caplog):  # health: allow F811 -- pytest fixtures imported from a sibling test
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the NAS is at 10.0.0.10"})
    from plugins.memory.mem0 import hindsight_backend
    request = hindsight_backend.HindsightClient._request
    monkeypatch.setattr(hindsight_backend.HindsightClient, "_request",
                        lambda self, *a, **kw: {**request(self, *a, **kw), "fleet": {"late": "keywords"}})
    caplog.set_level(logging.INFO)
    parsed, f = _turn(caplog, make("hindsight", prefetch_on_current_turn=True, prefetch_wait_s=60), "where is the NAS in the house")
    assert parsed[2] == "ok" and "late=keywords" in parsed[4]   # as hs-missrate.py counts it
    assert _in_order(f) and f["late"] == "0" and f["load"] is None


def test_a_timeout_says_sent_not_received_and_the_load(server, caplog):
    parsed, f = _turn(caplog, server, "where is the backup schedule trickle", ends=False)
    assert parsed[2] == "timeout" and f["sent"].isdigit() and f["recv"] == "-"
    # Late is counted past all the time the turn asked for, here 300 ms and 200 ms of grace: the grace is not lateness.
    assert int(f["late"]) <= int(f["elapsed"]) - 500 + 1
    assert f["load"] and int(f["threads"]) >= 2


def test_a_store_that_is_not_there_was_sent_nothing(server, caplog):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))   # bound, not listening: refused
        server._host, server._client = f"http://127.0.0.1:{free.getsockname()[1]}", None
        parsed, f = _turn(caplog, server, NAS)
    assert parsed[2] == "error" and (f["sent"], f["recv"], f["load"]) == ("-", "-", None)


def test_a_waiter_that_wakes_late_is_named(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.05)
    release = threading.Event()
    monkeypatch.setattr(p, "_get_client", lambda: _Client(hold={NAS: release}))
    caplog.set_level(logging.INFO)

    class Slow:
        def __init__(self, real):
            self.set = real.set

        def wait(self, timeout):
            time.sleep(timeout + 0.3)  # health: allow HX013 -- the late wake is the behaviour under test
            return False
    try:
        parsed, f = _turn(caplog, p, NAS, ends=False, done=Slow)
    finally:
        release.set()
    assert parsed[2] == "timeout" and 300 <= int(f["late"]) <= int(f["waited"])
