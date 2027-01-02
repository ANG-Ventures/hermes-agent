"""mem0 recall on the CURRENT message (t_0b8b363a, ownership redo t_6149c231).

The block injected on a turn comes from a search on that turn's own message, started in
on_turn_start() and waited for at most ``prefetch_wait_s``. on_turn_start()
returns a handle; the turn passes that same object to prefetch(turn_handle=...). The provider keeps
no table of turn searches, so nothing else can reach one. Over budget: no block, never a stale one.
The gbrain document leg is warmed from the previous message (per non-empty session id) and never
waited on. ``prefetch_on_current_turn: false`` restores the previous-message lookup.
"""

import itertools
import json
import logging
import socket
import threading
import time
import urllib.error
from types import SimpleNamespace

import pytest

import plugins.memory.mem0 as mem0_mod
from agent.memory_context import build_memory_context_block
from agent.memory_manager import MemoryManager
from plugins.memory.mem0 import Mem0MemoryProvider, gbrain_recall, hindsight_backend, turn_search


def _provider(monkeypatch, tmp_path, **cfg):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "apollo")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    # The current-turn path ships off (absent key = previous-message lookup), so these tests opt in.
    (tmp_path / "mem0.json").write_text(json.dumps({"rerank": "off", "prefetch_on_current_turn": True, **cfg}))
    p = Mem0MemoryProvider()
    p.initialize("test-session")
    monkeypatch.setattr(p, "_drop_forgotten", lambda x: x)
    monkeypatch.setattr(p, "_read_filters", lambda: {})
    return p


class _Client:
    """Answers each query with one row naming it; optionally blocks a query until released."""

    def __init__(self, *, delay=0.0, hold=None):
        self.calls, self.delay, self.hold = [], delay, hold or {}

    def search(self, **kw):
        self.calls.append(kw)
        q = kw["query"]
        if q in self.hold:
            self.hold[q].wait(timeout=10)
        elif self.delay:
            time.sleep(self.delay)
        return {"results": [{"memory": f"row for <{q}>", "score": 1.0}]}


_TURNS = itertools.count(1)


def _turn(p, message, session_id=""):
    """One host turn: on_turn_start at the top of build_turn_context, prefetch before the model
    with the handle that start returned (as agent/turn_context.py passes it)."""
    h = p.on_turn_start(next(_TURNS), message, session_id=session_id)
    return p.prefetch(MemoryManager._strip_skill_scaffolding(message), session_id=session_id, turn_handle=h)


# ---- 1. current message ---------------------------------------------------------------------
def test_each_message_gets_its_own_block(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    a = _turn(p, "where is the backup schedule for the nas")
    b = _turn(p, "what did we decide about the deploy pipeline")
    assert a == "## Fleet Memory\n- row for <where is the backup schedule for the nas>"
    assert b == "## Fleet Memory\n- row for <what did we decide about the deploy pipeline>"
    assert [k["query"] for k in c.calls] == ["where is the backup schedule for the nas",
                                              "what did we decide about the deploy pipeline"]


def test_harness_decoration_is_stripped_the_same_way_as_the_prefetch_query(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    out = _turn(p, "[Thu 2026-12-10 20:12:24 PST] [Triggering message id: 1] which vlan is the nas on")
    assert out.endswith("row for <which vlan is the nas on>")
    assert c.calls[0]["query"] == "which vlan is the nas on"


def test_a_result_for_another_query_is_never_injected(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    caplog.set_level(logging.INFO)
    h = p.on_turn_start(1, "where is the backup schedule for the nas")
    assert p.prefetch("something else entirely", turn_handle=h) == ""
    assert any("mem0.prefetch_wait outcome=mismatch" in r.getMessage() for r in caplog.records)


# ---- 2. bounded wait --------------------------------------------------------------------------
def test_over_budget_injects_nothing_and_the_next_turn_never_gets_it(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.2)
    release = threading.Event()
    slow_q = "where is the backup schedule for the nas"
    c = _Client(hold={slow_q: release})
    monkeypatch.setattr(p, "_get_client", lambda: c)
    caplog.set_level(logging.INFO)
    t0 = time.monotonic()
    out = _turn(p, slow_q)
    waited = time.monotonic() - t0
    assert out == ""
    assert waited < 0.2 + 0.25
    line = next(r.getMessage() for r in caplog.records if "outcome=timeout" in r.getMessage())
    assert "elapsed_ms=" in line and "budget_ms=200" in line
    assert slow_q not in line  # no query text on the new line (hash only)
    assert p._consecutive_failures == 1  # counts for the breaker like a join timeout
    release.set()  # the late result lands now...
    time.sleep(0.1)
    nxt = _turn(p, "what did we decide about the deploy pipeline")
    assert nxt == "## Fleet Memory\n- row for <what did we decide about the deploy pipeline>"
    assert slow_q[:20] not in nxt  # ...and is never injected


@pytest.mark.parametrize("grace, used", [(5000, True), (0, False), (None, False), (-5, False), ("soon", False)],
                         ids=["on", "off", "absent", "negative", "not-a-number"])
def test_an_answer_just_after_the_wait_is_used_only_with_a_grace(monkeypatch, tmp_path, caplog, grace, used):
    """t_1816c4cb: the store answered in time, the busy process read it just after the turn had given up."""
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.05, **({} if grace is None else {"prefetch_grace_ms": grace}))
    release = threading.Event()
    q = "where is the backup schedule for the nas"
    monkeypatch.setattr(p, "_get_client", lambda: _Client(hold={q: release}))
    caplog.set_level(logging.INFO)
    h = p.on_turn_start(1, q)
    real, asked = h.done, []

    class Done:
        """The search ends while the turn is in its second wait."""
        set = staticmethod(real.set)

        @staticmethod
        def wait(timeout):
            asked.append(timeout)
            if len(asked) == 1:
                return False
            release.set()
            return real.wait(5)
    h.done = Done
    out = p.prefetch(q, turn_handle=h)
    release.set()
    line = next(r.getMessage() for r in caplog.records if "mem0.prefetch_wait" in r.getMessage())
    assert (out == f"## Fleet Memory\n- row for <{q}>") is used
    assert ("outcome=ok" in line and " grace=1 sent_ms=" in line) is used
    assert ("outcome=timeout" in line) is not used
    assert p._consecutive_failures == (0 if used else 1)
    assert asked[1:] == ([1.0] if used else [])   # 5000 ms asked for: capped at one second


def test_wait_is_counted_from_the_search_start_not_from_prefetch(monkeypatch, tmp_path):
    """Work between on_turn_start and prefetch (prompt assembly) uses up the budget, never extends it."""
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.3)
    release = threading.Event()
    q = "where is the backup schedule for the nas"
    monkeypatch.setattr(p, "_get_client", lambda: _Client(hold={q: release}))
    h = p.on_turn_start(1, q)
    time.sleep(0.25)
    t0 = time.monotonic()
    assert p.prefetch(q, turn_handle=h) == ""
    assert time.monotonic() - t0 < 0.2
    release.set()


def test_search_finished_during_prompt_assembly_costs_no_wait(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    q = "where is the backup schedule for the nas"
    h = p.on_turn_start(1, q)
    time.sleep(0.1)
    t0 = time.monotonic()
    assert p.prefetch(q, turn_handle=h).startswith("## Fleet Memory")
    assert time.monotonic() - t0 < 0.05


# ---- 3. gbrain documents off the waiting path -------------------------------------------------
def _gbrain_on(p):
    p._gbrain_cfg = gbrain_recall.load_gbrain_config(
        {"enabled": True, "url": "http://127.0.0.1:1", "creds_path": "/nonexistent"})
    p._gbrain_enabled = p._gbrain_prefetch_enabled = True


def test_documents_are_the_previous_message_warm_with_a_label(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    _gbrain_on(p)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    seen = []

    def fake_gb(q, **k):
        seen.append(q)
        return [{"file": "ai/doc", "title": "Doc", "score": 0.9, "line": 0, "docid": "gbrain:1"}]

    monkeypatch.setattr(gbrain_recall, "gbrain_search", fake_gb)
    p.queue_prefetch("where is the local dns split documented", session_id="s1")  # previous turn
    p._prefetch_future.result(timeout=5)
    out = _turn(p, "what did we decide about the deploy pipeline", session_id="s1")
    mem0_part, docs_part = out.split("\n\n")
    assert mem0_part == "## Fleet Memory\n- row for <what did we decide about the deploy pipeline>"
    assert docs_part.splitlines()[:2] == ["## Local Docs (gbrain)", mem0_mod._DOCS_PREVIOUS_LABEL]
    assert seen == ["where is the local dns split documented"]


def test_a_slow_document_leg_is_never_waited_on(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    _gbrain_on(p)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    gate = threading.Event()

    def slow_gb(q, **k):
        if q.startswith("what did"):
            return []  # the newer message has no documents
        gate.wait(timeout=10)
        return [{"file": f"doc-for-{q[:10]}", "title": "Doc", "score": 0.9, "line": 0, "docid": "g:1"}]

    monkeypatch.setattr(gbrain_recall, "gbrain_search", slow_gb)
    p.queue_prefetch("where is the local dns split documented", session_id="s1")
    t0 = time.monotonic()
    out = _turn(p, "what did we decide about the deploy pipeline", session_id="s1")
    assert time.monotonic() - t0 < 0.5
    assert "Local Docs" not in out
    # The next turn's end queues a new warm; the old one finishing late must not land.
    p.queue_prefetch("what did we decide about the deploy pipeline", session_id="s1")
    gate.set()
    p._prefetch_future.result(timeout=5)
    time.sleep(0.1)
    later = _turn(p, "which vlan is the nas on", session_id="s1")
    assert "Local Docs" not in later  # the older message's documents never land


@pytest.mark.parametrize("docs_leg", [False, True])
def test_end_of_turn_makes_no_mem0_search(monkeypatch, tmp_path, docs_leg):
    """4. same search count: one /search per non-trivial turn, at turn start."""
    p = _provider(monkeypatch, tmp_path)
    if docs_leg:
        _gbrain_on(p)
        monkeypatch.setattr(gbrain_recall, "gbrain_search", lambda *a, **k: [])
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    mm = MemoryManager()
    mm.add_provider(p)
    q, q2 = "where is the backup schedule for the nas", "what did we decide about the deploy pipeline"
    for n, msg in ((1, q), (2, q2)):
        handles = mm.on_turn_start(n, msg)
        assert "row for <" + msg in mm.prefetch_all(msg, turn_handles=handles)
        mm.queue_prefetch_all(msg, session_id="s1")  # end of turn
    assert mm.flush_pending(timeout=5)
    assert [k["query"] for k in c.calls] == [q, q2]
    assert all(not k.get("no_recall_log") for k in c.calls)  # one question = one recall row


# ---- 4. existing gates on the current message -------------------------------------------------
def test_trivial_turn_then_a_real_one(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    h = p.on_turn_start(1, "ok")  # the host skips prefetch_all on a trivial turn
    assert h.status == "gated" and h.reason == "trivial" and c.calls == []
    out = _turn(p, "where is the backup schedule for the nas")
    assert out.endswith("row for <where is the backup schedule for the nas>")


def test_specificity_gate_applies_to_the_current_message(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_relevance_floor={"enabled": True})
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    assert _turn(p, "status?") == ""
    assert c.calls == []


def test_breaker_open_makes_no_search_and_no_wait(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    p._consecutive_failures = mem0_mod._BREAKER_THRESHOLD
    p._breaker_open_until = time.monotonic() + 60
    t0 = time.monotonic()
    assert _turn(p, "where is the backup schedule for the nas") == ""
    assert time.monotonic() - t0 < 0.05 and c.calls == []


def test_over_budget_turns_against_a_wedged_store_hold_at_most_the_bound(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.05)
    release = threading.Event()

    class _Wedged:
        def search(self, **kw):
            release.wait(timeout=10)
            return {"results": []}

    monkeypatch.setattr(p, "_get_client", lambda: _Wedged())
    caplog.set_level(logging.INFO)
    try:
        blocked = []
        for i in range(mem0_mod._TURN_SEARCH_MAX_INFLIGHT + 3):
            t0 = time.monotonic()
            assert _turn(p, f"where is the backup schedule for the nas {i}") == ""
            blocked.append(time.monotonic() - t0)
        assert max(blocked) < 0.05 + 0.2
        assert max(blocked[mem0_mod._TURN_SEARCH_MAX_INFLIGHT:]) < 0.01  # bound full: no search, no wait
        assert p._consecutive_failures == mem0_mod._TURN_SEARCH_MAX_INFLIGHT
        assert sum("outcome=busy" in r.getMessage() for r in caplog.records) == 3
        assert sum("outcome=timeout" in r.getMessage() for r in caplog.records) == 4
    finally:
        release.set()


def test_forgotten_rows_are_dropped(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    monkeypatch.setattr(p, "_drop_forgotten", Mem0MemoryProvider._drop_forgotten)

    class _C:
        def search(self, **kw):
            return {"results": [{"memory": "kept", "score": 1.0},
                                {"memory": "gone", "score": 1.0, "metadata": {"forgotten": True}}]}

    monkeypatch.setattr(p, "_get_client", lambda: _C())
    assert _turn(p, "where is the backup schedule for the nas") == "## Fleet Memory\n- kept"


# ---- 5. query cap ------------------------------------------------------------------------------
def test_a_250k_message_makes_one_capped_search(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_relevance_floor={"enabled": True})
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    msg = "where is the nas backup " + "x" * 250_000 + " tail words"
    out = _turn(p, msg)
    assert out.startswith("## Fleet Memory")
    assert len(c.calls) == 1
    sent = c.calls[0]["query"]
    assert len(sent) == 4000 and sent == msg[:2000] + msg[-2000:]


def test_mem0_search_tool_caps_the_query(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    msg = "a" * 3000 + "b" * 3000
    json.loads(p.handle_tool_call("memory_search", {"query": msg}))
    assert [len(k["query"]) for k in c.calls] == [4000]
    assert c.calls[0]["query"] == "a" * 2000 + "b" * 2000
    c.calls.clear()
    p.handle_tool_call("memory_search", {"query": "short query"})
    assert c.calls[0]["query"] == "short query"


# ---- 6. kill switch ----------------------------------------------------------------------------
def test_kill_switch_restores_the_previous_message_lookup(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_on_current_turn=False)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    assert p._prefetch_current_turn is False
    assert p.on_turn_start(1, "what did we decide about the deploy pipeline") is None
    assert c.calls == []  # no turn-start search, no handle
    p.queue_prefetch("where is the backup schedule for the nas")  # end of the previous turn
    out = p.prefetch("what did we decide about the deploy pipeline")
    # Today's behaviour: the block answers the PREVIOUS message.
    assert out == "## Fleet Memory\n- row for <where is the backup schedule for the nas>"
    assert [k["query"] for k in c.calls] == ["where is the backup schedule for the nas"]


def test_current_turn_lookup_ships_off_when_the_key_is_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "apollo")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    (tmp_path / "mem0.json").write_text(json.dumps({"rerank": "off"}))  # no prefetch_on_current_turn
    p = Mem0MemoryProvider()
    p.initialize("test-session")
    monkeypatch.setattr(p, "_drop_forgotten", lambda x: x)
    monkeypatch.setattr(p, "_read_filters", lambda: {})
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    assert p._prefetch_current_turn is False
    assert p.on_turn_start(1, "what did we decide about the deploy pipeline") is None
    assert c.calls == []  # no turn-start search, no handle
    p.queue_prefetch("where is the backup schedule for the nas")
    out = p.prefetch("what did we decide about the deploy pipeline")
    assert out == "## Fleet Memory\n- row for <where is the backup schedule for the nas>"
    assert [k["query"] for k in c.calls] == ["where is the backup schedule for the nas"]


def test_a_provider_built_but_not_initialized_takes_the_legacy_path(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "mem0.json").write_text(json.dumps({"prefetch_on_current_turn": True}))
    p = Mem0MemoryProvider()  # initialize() never runs, so the config is never read
    monkeypatch.setattr(p, "_drop_forgotten", lambda x: x)
    monkeypatch.setattr(p, "_read_filters", lambda: {})
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    assert p._prefetch_current_turn is False
    assert p.on_turn_start(1, "what did we decide about the deploy pipeline") is None
    assert c.calls == []  # no turn handle, no turn-start search
    p.queue_prefetch("where is the backup schedule for the nas")
    future = p._prefetch_future
    assert future is not None  # the legacy previous-message future
    p.prefetch("what did we decide about the deploy pipeline")
    assert future.done()  # prefetch joined the old future, not a turn handle


def test_config_keys_validate():
    from plugins.memory.mem0 import config_schema
    assert config_schema.KEYS["prefetch_on_current_turn"]
    assert config_schema.KEYS["prefetch_wait_s"]
    assert config_schema.KEYS["prefetch_grace_ms"]
    assert config_schema.KEYS["prefetch_query_chars"]


def test_bad_wait_value_falls_back_to_the_default(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s="soon")
    assert p._prefetch_wait_s == 1.5
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=-1)
    assert p._prefetch_wait_s == 1.5


# ---- prefetch_query_chars (t_fbeb9f50): a long message is cut before it is sent -------------------
_LONG = ("why did the nas backup fail " * 200).strip()
_CAPPED = _LONG[:2000] + _LONG[-2000:]  # today's 4,000-character cap alone


@pytest.mark.parametrize("chars, sent", [
    (1400, _LONG[:1400]), (0, _CAPPED), (None, _CAPPED), (-5, _CAPPED), ("many", _CAPPED)],
    ids=["cut", "off", "absent", "negative", "not-a-number"])
def test_prefetch_query_chars_cuts_what_the_automatic_search_sends(monkeypatch, tmp_path, chars, sent):
    p = _provider(monkeypatch, tmp_path, **({} if chars is None else {"prefetch_query_chars": chars}))
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    assert _turn(p, _LONG).startswith("## Fleet Memory")
    assert [k["query"] for k in c.calls] == [sent]


def test_prefetch_query_chars_leaves_the_search_tool_and_short_messages_alone(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_query_chars=40)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    _turn(p, "which vlan is the nas on")
    p.handle_tool_call("memory_search", {"query": "which vlan is the nas on, and which one is the printer on"})
    assert [k["query"] for k in c.calls] == ["which vlan is the nas on",
                                             "which vlan is the nas on, and which one is the printer on"]


# ---- ownership: a search is held by the turn that started it (t_6149c231) ------------------------
class _Numbered:
    """Numbers each /search in arrival order; every query waits on ``gate`` until released."""

    def __init__(self):
        self.calls, self.gate, self.lock = [], threading.Event(), threading.Lock()

    def search(self, **kw):
        with self.lock:
            self.calls.append(kw["query"])
            n = len(self.calls)
        self.gate.wait(timeout=10)
        return {"results": [{"memory": f"row-{n}", "score": 1.0}]}

    def wait_calls(self, n):
        deadline = time.monotonic() + 5
        while len(self.calls) < n and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(self.calls) >= n


def _agent_on(p, session_id):
    from tests.agent.test_turn_context import _FakeAgent

    a = _FakeAgent()
    a.session_id = session_id
    a._memory_manager = MemoryManager()
    a._memory_manager.add_provider(p)
    return a


def _overlapping_builds(monkeypatch, c, agent_a, agent_b, q_a, q_b, *, release_first="a",
                        between=None):
    """Two REAL build_turn_context() calls, each parked in its pre_llm_call hooks (after its turn
    start, before its prefetch) until both searches are on the wire; then released one by one."""
    import agent.turn_context as tc
    from tests.agent.test_turn_context import _build

    parked = {"a": threading.Event(), "b": threading.Event()}
    go = {"a": threading.Event(), "b": threading.Event()}
    real = tc._collect_pre_llm_call_context

    def hooks(a, *args, **kwargs):
        who = threading.current_thread().name
        parked[who].set()
        assert go[who].wait(5)
        if between is not None:
            between(who, a)
        return real(a, *args, **kwargs)

    monkeypatch.setattr(tc, "_collect_pre_llm_call_context", hooks)
    out = {}
    threads = {
        "a": threading.Thread(name="a", target=lambda: out.update(a=_build(agent_a, user_message=q_a).ext_prefetch_cache)),
        "b": threading.Thread(name="b", target=lambda: out.update(b=_build(agent_b, user_message=q_b).ext_prefetch_cache)),
    }
    threads["a"].start()
    assert parked["a"].wait(5)
    c.wait_calls(1)
    threads["b"].start()
    assert parked["b"].wait(5)
    c.wait_calls(2)
    c.gate.set()
    for who in (release_first, "b" if release_first == "a" else "a"):
        go[who].set()
        threads[who].join(5)
        assert not threads[who].is_alive()
    return out


@pytest.mark.parametrize("release_first", ["a", "b"])
def test_two_overlapping_turns_of_one_agent_and_session_same_text(monkeypatch, tmp_path, release_first):
    """Reader case (replay-read 1, parallel-build): one agent, one session, same text, two
    overlapping build_turn_context() calls. Each injects the search IT started."""
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"
    agent = _agent_on(p, "session-A")
    out = _overlapping_builds(monkeypatch, c, agent, agent, q, q, release_first=release_first)
    assert out == {"a": "## Fleet Memory\n- row-1", "b": "## Fleet Memory\n- row-2"}


@pytest.mark.parametrize("sid_a,sid_b", [
    ("", ""), (None, None), ("", None), ("session-S", "session-S"), ("session-A", "session-B")])
@pytest.mark.parametrize("same_text", [True, False])
def test_two_agents_sharing_a_provider_same_count_each_get_their_own_row(
        monkeypatch, tmp_path, sid_a, sid_b, same_text):
    """Reader cases: two agents on one provider, both at turn 1, session ids ''/'', None/None,
    ''/None, equal and different. Each turn injects only its own row."""
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    qa = "where is the backup schedule for the nas"
    qb = qa if same_text else "what did we decide about the deploy pipeline"
    aa, bb = _agent_on(p, sid_a), _agent_on(p, sid_b)
    out = _overlapping_builds(monkeypatch, c, aa, bb, qa, qb)
    assert aa._user_turn_count == bb._user_turn_count == 1
    assert out == {"a": "## Fleet Memory\n- row-1", "b": "## Fleet Memory\n- row-2"}


def test_session_id_rotating_between_start_and_consume_keeps_the_turns_own_row(monkeypatch, tmp_path):
    """Reader case (t54_edges): the session id changes inside the prologue (compaction rotates it).
    Both turns keep their own row; neither loses it, neither gets the other's."""
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"
    aa, bb = _agent_on(p, "session-A"), _agent_on(p, "session-B")

    def rotate(who, agent):
        agent.session_id = "session-B" if who == "a" else "session-A"   # swap mid-prologue

    out = _overlapping_builds(monkeypatch, c, aa, bb, q, q, between=rotate)
    assert out == {"a": "## Fleet Memory\n- row-1", "b": "## Fleet Memory\n- row-2"}


def test_resume_with_a_reused_turn_count_never_gets_the_aborted_turns_search(monkeypatch, tmp_path):
    """Reader case (lifecycle seam): turn 1 starts its search and aborts before consuming it; the
    session resumes and turn 1 runs again. The resumed turn injects its own search only."""
    import agent.turn_context as tc
    from tests.agent.test_turn_context import _build

    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    c.gate.set()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"
    agent = _agent_on(p, "session-A")
    real = tc._collect_pre_llm_call_context
    calls = []

    def hooks(a, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            c.wait_calls(1)
            time.sleep(0.05)              # row-1 is ready and unconsumed
            raise RuntimeError("turn aborted before its prefetch")
        return real(a, *args, **kwargs)

    monkeypatch.setattr(tc, "_collect_pre_llm_call_context", hooks)
    with pytest.raises(RuntimeError):
        _build(agent, user_message=q)
    assert agent._user_turn_count == 1
    agent._user_turn_count = 0            # resume: the count is reused
    out = _build(agent, user_message=q).ext_prefetch_cache
    assert agent._user_turn_count == 1
    assert out == "## Fleet Memory\n- row-2"


def test_a_handle_is_consumed_once_and_a_caller_without_one_gets_nothing(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    c.gate.set()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"
    h = p.on_turn_start(1, q, session_id="s")
    assert h.done.wait(5)
    assert p.prefetch(q, session_id="s") == ""                         # no handle: no block
    assert p.prefetch(q, session_id="s", turn_handle=object()) == ""   # not a handle of ours
    other = _provider(monkeypatch, tmp_path)
    assert other.prefetch(q, session_id="s", turn_handle=h) == ""      # another provider's handle
    assert p.prefetch(q, session_id="s", turn_handle=h) == "## Fleet Memory\n- row-1"
    assert p.prefetch(q, session_id="s", turn_handle=h) == ""          # consumed once
    assert not hasattr(p, "_turn_jobs")                                # no lookup table at all


def test_manager_passes_handles_only_to_a_provider_that_returned_one():
    """Other providers keep their signatures: prefetch(query, session_id=...) as before."""
    from agent.memory_provider import MemoryProvider

    class _Plain(MemoryProvider):
        name = "plain"
        seen = []

        def is_available(self):
            return True

        def initialize(self, session_id, **kwargs):
            pass

        def get_tool_schemas(self):
            return []

        def prefetch(self, query, *, session_id=""):
            self.seen.append((query, session_id))
            return "PLAIN"

    mm = MemoryManager()
    plain = _Plain()
    mm.add_provider(plain)
    handles = mm.on_turn_start(1, "where is the backup schedule for the nas", session_id="s")
    assert handles == {}
    assert mm.prefetch_all("where is the backup schedule for the nas", session_id="s",
                           turn_handles=handles) == "PLAIN"
    assert plain.seen == [("where is the backup schedule for the nas", "s")]


# ---- documents: per non-empty session id only -------------------------------------------------------
def _docs_on(monkeypatch, p, title="DOC_A"):
    _gbrain_on(p)
    monkeypatch.setattr(gbrain_recall, "gbrain_search", lambda q, **k: [
        {"file": "ai/doc", "title": title, "score": 0.9, "line": 0, "docid": "gbrain:1"}])


def test_documents_warmed_by_another_session_are_never_injected(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    _docs_on(monkeypatch, p)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    p.queue_prefetch("where is the local dns split documented", session_id="session-A")
    p._prefetch_future.result(timeout=5)
    other = _turn(p, "what did we decide about the deploy pipeline", session_id="session-B")
    assert "DOC_A" not in other and "Local Docs" not in other
    own = _turn(p, "what did we decide about the deploy pipeline", session_id="session-A")
    assert "DOC_A" in own


@pytest.mark.parametrize("warm_sid,consume_sid", [(None, ""), ("", ""), ("", None), (None, None)])
def test_a_document_warm_with_an_empty_session_id_is_never_stored_or_injected(
        monkeypatch, tmp_path, warm_sid, consume_sid):
    """Reader case (replay-read 2): warm with None, consume on another agent with ''."""
    from tests.agent.test_turn_context import _build

    p = _provider(monkeypatch, tmp_path)
    _docs_on(monkeypatch, p, title="DOC_SESSION_A")
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    p.queue_prefetch("where is the local dns split documented", session_id=warm_sid)
    if p._prefetch_future is not None:
        p._prefetch_future.result(timeout=5)
    assert p._docs_warm == {} and p._docs_ready == {}
    out = _build(_agent_on(p, consume_sid),
                 user_message="what did we decide about the deploy pipeline").ext_prefetch_cache
    assert "DOC_SESSION_A" not in out and "Local Docs" not in out


@pytest.mark.parametrize("rotate_to", ["session-B", "", None])
def test_a_document_is_injected_only_into_the_session_that_warmed_it(monkeypatch, tmp_path, rotate_to):
    """Reader case (t_033794f2): warm a document under session A, start a REAL
    build_turn_context() under A, rotate the id before consume. The built message carries the
    turn's own mem0 row and no document; without the rotation it carries A's document."""
    import agent.turn_context as tc
    from tests.agent.test_turn_context import _build

    p = _provider(monkeypatch, tmp_path)
    _docs_on(monkeypatch, p, title="DOC_SESSION_A")
    c = _Numbered()
    c.gate.set()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "what did we decide about the deploy pipeline"
    real = tc._collect_pre_llm_call_context
    rotate = {"on": True}

    def hooks(a, *args, **kwargs):
        if rotate["on"]:
            a.session_id = rotate_to          # after the turn start, before the prefetch
        return real(a, *args, **kwargs)

    monkeypatch.setattr(tc, "_collect_pre_llm_call_context", hooks)
    agent = _agent_on(p, "session-A")
    p.queue_prefetch("where is the local dns split documented", session_id="session-A")
    p._prefetch_future.result(timeout=5)
    assert "session-A" in p._docs_ready
    out = _build(agent, user_message=q).ext_prefetch_cache
    assert out == "## Fleet Memory\n- row-1"                     # own row survives the rotation
    assert "DOC_SESSION_A" not in out and "Local Docs" not in out

    rotate["on"] = False                                          # control: same id at consume
    agent.session_id = "session-A"
    p.queue_prefetch("where is the local dns split documented", session_id="session-A")
    p._prefetch_future.result(timeout=5)
    own = _build(agent, user_message=q).ext_prefetch_cache
    assert own.startswith("## Fleet Memory\n- row-") and "DOC_SESSION_A" in own


def test_a_turn_that_found_the_cap_full_injects_no_documents(monkeypatch, tmp_path, caplog):
    """Reader case (t54_edges): a saturated fifth turn with its own ready document got it injected."""
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.05)
    _docs_on(monkeypatch, p)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    caplog.set_level(logging.INFO)
    try:
        held = [p.on_turn_start(i, f"where is the backup schedule for the nas {i}", session_id=f"x{i}")
                for i in range(mem0_mod._TURN_SEARCH_MAX_INFLIGHT)]
        c.wait_calls(mem0_mod._TURN_SEARCH_MAX_INFLIGHT)
        p.queue_prefetch("where is the local dns split documented", session_id="s5")
        p._prefetch_future.result(timeout=5)
        assert "s5" in p._docs_ready
        out = _turn(p, "what did we decide about the deploy pipeline", session_id="s5")
        assert out == ""
        assert any("outcome=busy" in r.getMessage() for r in caplog.records)
        assert all(h.status == "started" for h in held)
    finally:
        c.gate.set()


# ---- in-flight bound, end-to-end deadline, breaker ---------------------------------------------------
def test_32_starts_against_a_hung_store_leave_at_most_4_workers(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.1)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    caplog.set_level(logging.INFO)
    before = sum(t.name == "mem0-turn-search" for t in threading.enumerate())
    try:
        handles = [p.on_turn_start(i, f"where is the backup schedule for the nas burst {i}", session_id=f"s{i}")
                   for i in range(32)]
        c.wait_calls(4)
        time.sleep(0.05)
        workers = sum(t.name == "mem0-turn-search" for t in threading.enumerate()) - before
        assert workers <= 4 and len(c.calls) == 4
        assert sum("outcome=busy" in r.getMessage() for r in caplog.records) == 28
        assert p.prefetch("where is the backup schedule for the nas burst 31",
                          session_id="s31", turn_handle=handles[31]) == ""   # a busy turn injects nothing
        assert p._consecutive_failures == 0                                  # nobody waited: no failure
    finally:
        c.gate.set()


class _TrickleServer:
    """Loopback HTTP server. A /search whose query contains ``trickle`` gets its headers (mode
    ``headers``) or a body promised at 1 MB (mode ``body``) one byte every 50 ms until the client
    goes away; any other query is answered at once with one row naming it."""

    def __init__(self, mode):
        import socket as _socket
        self.mode = mode
        self.srv = _socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.stop = threading.Event()
        self.open_conns = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with self.lock:
            self.open_conns += 1
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(65536)
            head, _, body = data.partition(b"\r\n\r\n")
            length = int(next((l.split(b":")[1] for l in head.split(b"\r\n")
                               if l.lower().startswith(b"content-length")), b"0"))
            while len(body) < length:
                body += conn.recv(65536)
            query = json.loads(body).get("query", "")
            if "trickle" not in query:
                payload = json.dumps({"results": [{"memory": f"row for <{query}>", "score": 1.0}]}).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)
                return
            if self.mode == "body":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             b"Content-Length: 1000000\r\nConnection: close\r\n\r\n{")
                chunk = b" "
            else:
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                chunk = b"X"
            while not self.stop.is_set():
                conn.sendall(chunk)
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            with self.lock:
                self.open_conns -= 1
            conn.close()

    def close(self):
        self.stop.set()
        self.srv.close()


@pytest.mark.parametrize("mode", ["body", "headers"])
def test_four_trickling_responses_free_all_four_slots_by_the_deadline(monkeypatch, tmp_path, mode):
    """Reader case (replay-read 3): a body that never completes kept all four slots at 33 s. Each
    worker now ends by its deadline (30 s in production, 1 s here) whatever the server sends."""
    monkeypatch.setattr(mem0_mod, "_TURN_SEARCH_DEADLINE_S", 1.0)
    srv = _TrickleServer(mode)
    try:
        p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.1)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        p._host = f"http://127.0.0.1:{srv.port}"
        p._client = None
        # A test before this one may have let its workers go without waiting for them to end.
        earlier = {t for t in threading.enumerate() if t.name == "mem0-turn-search"}
        queries = [f"where is the backup schedule trickle {i}" for i in range(4)]
        handles = [p.on_turn_start(i, q, session_id=f"t{i}") for i, q in enumerate(queries)]
        assert [h.status for h in handles] == ["started"] * 4
        workers = {t for t in threading.enumerate() if t.name == "mem0-turn-search"} - earlier
        for i, (q, h) in enumerate(zip(queries, handles)):
            assert p.prefetch(q, session_id=f"t{i}", turn_handle=h) == ""
        # The server trickles until close(), so only the deadline can end a worker; 20 s is a hang guard.
        for worker in workers:
            worker.join(timeout=20)
        assert not any(worker.is_alive() for worker in workers)
        assert all(h.done.is_set() for h in handles) and p._turn_inflight == 0
        # The store is still trickling to nobody; the next turn has a slot and its own row.
        monkeypatch.setattr(mem0_mod, "_TURN_SEARCH_DEADLINE_S", 30.0)
        q = "what did we decide about the deploy pipeline"
        h = p.on_turn_start(4, q, session_id="n")
        assert h.status == "started" and h.done.wait(timeout=20)
        assert p.prefetch(q, session_id="n", turn_handle=h) == f"## Fleet Memory\n- row for <{q}>"
    finally:
        srv.close()


def test_a_late_success_after_five_timeouts_does_not_reopen_the_breaker(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.05)
    holds = {}

    class _PerQuery:
        def search(self, **kw):
            holds.setdefault(kw["query"], threading.Event()).wait(timeout=10)
            return {"results": [{"memory": "late row", "score": 1.0}]}

    monkeypatch.setattr(p, "_get_client", lambda: _PerQuery())
    qs = [f"where is the backup schedule for the nas {i}" for i in range(5)]
    for q in qs:
        holds[q] = threading.Event()
    try:
        for i, q in enumerate(qs[:4]):
            assert _turn(p, q) == ""
        assert p._consecutive_failures == 4
        holds[qs[0]].set()                       # a late success frees one slot...
        deadline = time.monotonic() + 5
        while p._turn_inflight >= 4 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert p._consecutive_failures == 4      # ...and resets nothing
        assert _turn(p, qs[4]) == ""
        assert p._consecutive_failures == 5 and p._is_breaker_open()
        for e in holds.values():
            e.set()                              # every late success lands now
        deadline = time.monotonic() + 5
        while p._turn_inflight and time.monotonic() < deadline:
            time.sleep(0.005)
        assert p._turn_inflight == 0
        assert p._is_breaker_open() and p._consecutive_failures == 5
    finally:
        for e in holds.values():
            e.set()


# ---- the wait line: one per turn, the true outcome, no text ------------------------------------------
def _wait_lines(caplog):
    return [r.getMessage() for r in caplog.records if "mem0.prefetch_wait" in r.getMessage()]


def test_every_turn_outcome_writes_one_wait_line_with_its_true_reason(monkeypatch, tmp_path, caplog):
    from tests.agent.test_turn_context import _build

    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.05, prefetch_relevance_floor={"enabled": True})
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    agent = _agent_on(p, "s")
    caplog.set_level(logging.INFO)

    def outcome(msg):
        caplog.clear()
        _build(agent, user_message=msg)
        lines = _wait_lines(caplog)
        assert len(lines) == 1, lines
        return lines[0]

    assert "outcome=ok " in outcome("where is the backup schedule for the nas")
    line = outcome("ok")
    assert "outcome=gated reason=trivial" in line and "outcome=ok" not in line
    line = outcome("status?")
    assert "outcome=gated reason=specificity" in line and "outcome=ok" not in line
    p._consecutive_failures, p._breaker_open_until = mem0_mod._BREAKER_THRESHOLD, time.monotonic() + 60
    assert "outcome=breaker_open" in outcome("where is the backup schedule for the nas")
    p._consecutive_failures, p._breaker_open_until = 0, 0.0
    release = threading.Event()
    c.hold = {"what did we decide about the deploy pipeline": release}
    try:
        assert "outcome=timeout" in outcome("what did we decide about the deploy pipeline")
    finally:
        release.set()
    assert c.calls and all(k["query"] != "status?" for k in c.calls)   # gated: no search


def test_the_current_turn_success_line_carries_length_and_hash_never_text(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    caplog.set_level(logging.DEBUG, logger=mem0_mod.__name__)
    q = "where is the backup schedule for the nas QUERY_CANARY"
    assert _turn(p, q).startswith("## Fleet Memory")
    lines = [r.getMessage() for r in caplog.records]
    ok = [l for l in lines if l.startswith("mem0.prefetch injected=")]
    assert len(ok) == 1 and f"qlen={len(q)}" in ok[0] and "qtext=" not in ok[0]
    assert all("QUERY_CANARY" not in l for l in lines)


def test_legacy_mode_success_line_is_unchanged(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_on_current_turn=False)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    caplog.set_level(logging.INFO)
    p.queue_prefetch("where is the backup schedule for the nas")
    p._prefetch_future.result(timeout=5)
    ok = [r.getMessage() for r in caplog.records if r.getMessage().startswith("mem0.prefetch injected=")]
    assert len(ok) == 1 and "qtext=where is the backup schedule for the nas" in ok[0]


def _http_502(**kw):
    try:
        raise urllib.error.HTTPError("http://mem0.test/search", 502, "Bad Gateway", {}, None)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP 502: echo {kw['query']} MEMORY_CANARY") from e


def _dropped(**kw):
    raise ConnectionResetError(f"reset while sending {kw['query']}")


@pytest.mark.parametrize("fail,error_type,status", [
    (_http_502, "RuntimeError", "502"), (_dropped, "ConnectionResetError", "-")])
def test_a_fast_failure_logs_an_error_outcome_with_type_and_status_only(
        monkeypatch, tmp_path, caplog, fail, error_type, status):
    p = _provider(monkeypatch, tmp_path)

    class _Failing:
        def search(self, **kw):
            return fail(**kw)

    monkeypatch.setattr(p, "_get_client", lambda: _Failing())
    caplog.set_level(logging.DEBUG, logger=mem0_mod.__name__)
    q = "where is the backup schedule for the nas"
    assert _turn(p, q) == ""
    wait = _wait_lines(caplog)
    assert len(wait) == 1 and "outcome=error" in wait[0] and "outcome=ok" not in wait[0]
    assert f"error={error_type} status={status}" in wait[0]
    assert p._consecutive_failures == 1
    for r in caplog.records:
        assert q not in r.getMessage() and "MEMORY_CANARY" not in r.getMessage()


# ---- Prism round 1 (#892) ------------------------------------------------------------------------
def test_overlapping_consumers_on_one_manager_each_get_their_own_result(monkeypatch, tmp_path):
    """Turn A waits on its held search inside prefetch_all while turn B, on the same manager,
    consumes its ready search: B gets its row (the manager's one-prefetch-per-provider guard no
    longer drops a handle consumer)."""
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=1.0)
    qa, qb = "where is the backup schedule for the nas", "what did we decide about the deploy pipeline"
    release = threading.Event()
    c = _Client(hold={qa: release})
    monkeypatch.setattr(p, "_get_client", lambda: c)
    mm = MemoryManager()
    mm.add_provider(p)
    ha = mm.on_turn_start(1, qa, session_id="s")
    hb = mm.on_turn_start(2, qb, session_id="s")
    out = {}
    ta = threading.Thread(target=lambda: out.update(a=mm.prefetch_all(qa, session_id="s", turn_handles=ha)))
    ta.start()
    time.sleep(0.2)                      # A is inside prefetch_all, waiting on its held search
    assert ta.is_alive()
    t0 = time.monotonic()
    out["b"] = mm.prefetch_all(qb, session_id="s", turn_handles=hb)
    assert time.monotonic() - t0 < 0.3
    release.set()
    ta.join(5)
    assert out["b"] == f"## Fleet Memory\n- row for <{qb}>"
    assert out["a"] == f"## Fleet Memory\n- row for <{qa}>"


# ---- late join (t_bd473853): the full answer reaches a turn that went on without it ------------------
class _LateStore:
    """Answers in order; an item is a list of rows, an exception, or (rows, "keywords")."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def search(self, **kw):
        self.calls.append(kw)
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        rows, late = a if isinstance(a, tuple) else (a, "")
        return {"results": [{"memory": m, "score": 1.0} for m in rows], **({"late": late} if late else {})}


def _late_turn(monkeypatch, tmp_path, client, *, before=lambda p: None, ended=None, asks="", waited=True, waits=(0.0, 0.01),
               **cfg):
    """One host turn with its late offer. Returns (block, what was handed over); waits for the late search.
    ``before`` sets the provider's state just before the turn; ``ended``: the turn's end; ``asks``: the text the turn asks
    with when it is not the one it began with (``waited``: once the first search is in)."""
    p = _provider(monkeypatch, tmp_path, **cfg)
    before(p)
    monkeypatch.setattr(p, "_get_client", lambda: client)
    monkeypatch.setattr(turn_search, "_LATE_JOIN_WAITS_S", waits)
    threads, real = [], mem0_mod.spawn_context_thread

    def spawn(*a, **kw):
        threads.append(real(*a, **kw))
        return threads[-1]
    monkeypatch.setattr(mem0_mod, "spawn_context_thread", spawn)
    monkeypatch.setattr(turn_search, "spawn_context_thread", spawn)
    manager, got = MemoryManager(), []
    manager.add_provider(p)
    q = "where is the backup schedule for the nas"
    handles = manager.on_turn_start(1, q, session_id="s")
    if asks and waited:
        assert handles[id(p)].done.wait(10)   # its keyword answer is in
    block = manager.prefetch_all(asks or q, session_id="s", turn_handles=handles)
    notes = SimpleNamespace(put=lambda text: got.append(text) or True, ended=ended or threading.Event())
    manager.follow_late_recall(handles, notes, session_id="s")

    def finish():
        for t in threads:
            t.join(10)
            assert not t.is_alive()
        return got
    return p, block, finish


def test_a_keyword_answer_is_completed_by_the_full_one_without_repeating_a_line(monkeypatch, tmp_path):
    c = _LateStore((["by words", "both"], "keywords"), ["both", "by meaning"])
    p, block, finish = _late_turn(monkeypatch, tmp_path, c, prefetch_late_join=True)
    assert block == "## Fleet Memory\n- by words\n- both"
    (late,) = finish()
    assert late == build_memory_context_block(f"## Fleet Memory\n{turn_search.LATE_JOIN_LABEL}\n- by meaning")


def test_an_answer_from_keywords_does_not_end_the_search_for_the_full_one(monkeypatch, tmp_path):
    c = _LateStore((["by words"], "keywords"), (["by words"], "keywords"), ["by words", "by meaning"])
    _, _, finish = _late_turn(monkeypatch, tmp_path, c, prefetch_late_join=True)
    (late,) = finish()
    assert late == build_memory_context_block(f"## Fleet Memory\n{turn_search.LATE_JOIN_LABEL}\n- by meaning")


def test_a_turn_without_memory_gets_the_keyword_answer_at_once_and_the_rest_later(monkeypatch, tmp_path, caplog):
    down = urllib.error.HTTPError("http://mem0.test", 502, "Bad Gateway", {}, None)
    c = _LateStore(down, (["by words"], "keywords"), ["by words", "by meaning"])
    with caplog.at_level(logging.INFO, logger="plugins.memory.mem0"):
        _, block, finish = _late_turn(monkeypatch, tmp_path, c, prefetch_late_join=True)
        got = finish()
    assert block == "" and len(got) == 2
    assert "- by words\n" in got[0] and "- by meaning\n" in got[1] and "- by words" not in got[1]
    assert [r.getMessage().split()[1] for r in caplog.records if "prefetch_late " in r.getMessage()] == ["outcome=handed_over"]


def test_a_search_that_outlasts_the_wait_is_handed_over_and_not_asked_again(monkeypatch, tmp_path):
    q, release = "where is the backup schedule for the nas", threading.Event()
    c = _Client(hold={q: release})
    p, block, finish = _late_turn(monkeypatch, tmp_path, c, prefetch_late_join=True, prefetch_wait_s=0.05)
    assert block == ""
    release.set()
    (late,) = finish()
    assert f"- row for <{q}>\n" in late and len(c.calls) == 1


def test_a_turn_that_met_a_restarting_store_gets_its_memory_once_it_is_back(monkeypatch, tmp_path):
    down = urllib.error.HTTPError("http://mem0.test", 502, "Bad Gateway", {}, None)
    c = _LateStore(down, down, ["the row"])
    p, block, finish = _late_turn(monkeypatch, tmp_path, c, prefetch_late_join=True)
    assert block == "" and "- the row\n" in finish()[0]
    assert p._consecutive_failures == 1   # the turn's own failure; the late searches count for nothing


@pytest.mark.parametrize("cfg, first", [({}, (["by words"], "keywords")), ({"prefetch_late_join": True}, ["full"])],
                         ids=["off-by-default", "nothing-was-missed"])
def test_no_second_search_when_off_or_when_the_turn_had_the_full_answer(monkeypatch, tmp_path, cfg, first):
    c = _LateStore(first, ["never asked"])
    _, _, finish = _late_turn(monkeypatch, tmp_path, c, **cfg)
    assert finish() == [] and len(c.calls) == 1


def test_a_late_memory_of_many_lines_stays_whole(monkeypatch, tmp_path):
    c = _LateStore((["staging backup\n  disabled", "both\n  lines"], "keywords"),
                   ["production backup\n  stored offsite", "staging backup\n  runs at 02:00", "both\n  lines"])
    _, _, finish = _late_turn(monkeypatch, tmp_path, c, prefetch_late_join=True)
    (late,) = finish()
    assert late == build_memory_context_block(
        f"## Fleet Memory\n{turn_search.LATE_JOIN_LABEL}\n"
        "- production backup\n  stored offsite\n- staging backup\n  runs at 02:00")


def test_late_memories_that_share_a_line_each_keep_it(monkeypatch, tmp_path):
    rows = ["staging backup\n- disabled", "production backup\n- disabled"]
    down = urllib.error.HTTPError("http://mem0.test", 502, "Bad Gateway", {}, None)
    _, _, finish = _late_turn(monkeypatch, tmp_path, _LateStore(down, rows), prefetch_late_join=True)
    (late,) = finish()
    assert "\n- staging backup\n- disabled\n- production backup\n- disabled\n</memory-context>" in late


def test_the_end_of_the_turn_stops_the_late_search_and_frees_its_slot(monkeypatch, tmp_path):
    down = urllib.error.HTTPError("http://mem0.test", 502, "Bad Gateway", {}, None)
    c, ended = _LateStore(down, down, ["never asked"]), threading.Event()
    monkeypatch.setattr(turn_search, "_LATE_JOINS", threading.BoundedSemaphore(1))
    _, _, finish = _late_turn(monkeypatch, tmp_path, c, ended=ended, waits=(0.0, 60.0), prefetch_late_join=True)
    ended.set()
    assert finish() == [] and len(c.calls) <= 2
    assert turn_search._LATE_JOINS.acquire(blocking=False)


def test_a_search_the_turn_did_not_take_is_not_followed(monkeypatch, tmp_path):
    c = _LateStore((["by words"], "keywords"), ["never asked"])
    _, block, finish = _late_turn(monkeypatch, tmp_path, c, asks="which printer is in the garage", prefetch_late_join=True)
    assert block == "" and finish() == [] and len(c.calls) == 1


def _breaker_open(p):
    p._consecutive_failures, p._breaker_open_until = mem0_mod._BREAKER_THRESHOLD, time.monotonic() + 60


def _all_busy(p):
    p._turn_inflight = mem0_mod._TURN_SEARCH_MAX_INFLIGHT


@pytest.mark.parametrize("refuse", [_breaker_open, _all_busy])
def test_a_turn_whose_search_was_never_sent_gets_its_memory_late(monkeypatch, tmp_path, refuse):
    down = urllib.error.HTTPError("http://mem0.test", 502, "Bad Gateway", {}, None)
    c = _LateStore(down, ["the row"])
    state = []

    def before(p):
        refuse(p)
        state.append((p._consecutive_failures, p._breaker_open_until, p._turn_inflight))
    p, block, finish = _late_turn(monkeypatch, tmp_path, c, before=before, prefetch_late_join=True)
    assert block == "" and "- the row\n" in finish()[0]
    # neither the late failure nor the late answer moved the breaker or took a slot
    assert (p._consecutive_failures, p._breaker_open_until, p._turn_inflight) == state[0]


@pytest.mark.parametrize("refuse", [_breaker_open, _all_busy])
def test_a_refused_search_stays_unsent_when_the_late_join_is_off(monkeypatch, tmp_path, refuse):
    c = _LateStore(["never asked"])
    _, block, finish = _late_turn(monkeypatch, tmp_path, c, before=refuse)
    assert block == "" and finish() == [] and c.calls == []


def test_the_turn_whose_own_failure_opens_the_breaker_still_gets_its_memory(monkeypatch, tmp_path):
    down = urllib.error.HTTPError("http://mem0.test", 502, "Bad Gateway", {}, None)
    c = _LateStore(down, ["the row"])

    def one_short(p):
        p._consecutive_failures = mem0_mod._BREAKER_THRESHOLD - 1
    p, block, finish = _late_turn(monkeypatch, tmp_path, c, before=one_short, prefetch_late_join=True)
    assert block == "" and "- the row\n" in finish()[0]
    assert p._is_breaker_open()   # the turn's failure opened it; the late answer did not close it


@pytest.mark.parametrize("refuse", [_breaker_open, _all_busy])
def test_a_refused_search_the_turn_did_not_take_is_not_followed(monkeypatch, tmp_path, refuse):
    c = _LateStore(["never asked"])
    _, block, finish = _late_turn(monkeypatch, tmp_path, c, before=refuse, asks="which printer is in the garage",
                                  waited=False, prefetch_late_join=True)
    assert block == "" and finish() == [] and c.calls == []


# ---- a turn that has ended gives its late-join slot back (Prism 5c8a8a506820) ------------------------
def _silent_store(request, *, accepts=True):
    """A store on loopback that never answers. Returns (its url, accept: wait for the next connection)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16 if accepts else 0)
    held = [server]

    def accept(timeout=10):
        server.settimeout(timeout)
        held.append(server.accept()[0])

    def connect():
        held.append(socket.socket())
        held[-1].setblocking(False)
        held[-1].connect_ex(server.getsockname())
    if not accepts:
        for _ in range(4):   # its queue is full: the next connect gets no reply
            connect()
    request.addfinalizer(lambda: [s.close() for s in held])
    return f"http://127.0.0.1:{server.getsockname()[1]}", accept


def _late_only(p, delivered):
    """A turn whose own search was never sent, so it only has the late one. Returns the turn's end."""
    handle, ended = turn_search._TurnSearch(p, "s", "where is the backup schedule for the nas", 1.5, status="busy"), threading.Event()
    handle.asked = True
    handle.on_late(lambda text: delivered.append(text) or True, ended)
    return ended


def test_four_ended_turns_on_a_silent_store_leave_room_for_a_fifth(monkeypatch, tmp_path, request, caplog):
    url, accept = _silent_store(request)
    monkeypatch.setattr(turn_search, "_LATE_JOINS", threading.BoundedSemaphore(4))
    p = _provider(monkeypatch, tmp_path, prefetch_late_join=True)
    monkeypatch.setattr(p, "_get_client", lambda: mem0_mod._DirectRestMem0Client(url, "k", "apollo", "ace"))
    caplog.set_level(logging.INFO, logger="plugins.memory.mem0")
    delivered = []
    turns = [_late_only(p, delivered) for _ in range(4)]
    for _ in turns:
        accept()   # all four searches are at the store
    for ended in turns:
        ended.set()
    assert turn_search._LATE_JOINS.acquire(timeout=2)
    turn_search._LATE_JOINS.release()
    fifth = _late_only(p, delivered)
    accept(timeout=2)
    fifth.set()
    assert all(turn_search._LATE_JOINS.acquire(timeout=10) for _ in range(4))   # every search has stopped
    assert delivered == [] and "outcome=busy" not in caplog.text


@pytest.mark.platforms("linux")   # how a full accept queue looks to the next connect differs per OS
def test_an_ended_turn_frees_its_slot_while_the_store_does_not_even_accept(monkeypatch, tmp_path, request):
    url, _ = _silent_store(request, accepts=False)
    monkeypatch.setattr(turn_search, "_LATE_JOINS", threading.BoundedSemaphore(1))
    p = _provider(monkeypatch, tmp_path, prefetch_late_join=True)
    asked = threading.Event()
    client = mem0_mod._DirectRestMem0Client(url, "k", "apollo", "ace")
    monkeypatch.setattr(p, "_get_client", lambda: asked.set() or client)
    ended = _late_only(p, [])
    assert asked.wait(10)
    ended.set()
    assert turn_search._LATE_JOINS.acquire(timeout=3)


def test_a_late_search_stopped_by_its_turn_says_nothing_about_hindsight(monkeypatch, tmp_path, request):
    """recall_backend hindsight: no failure for its breaker, and mem0 is not asked in its place."""
    url, accept = _silent_store(request)
    monkeypatch.setattr(turn_search, "_LATE_JOINS", threading.BoundedSemaphore(1))
    p = _provider(monkeypatch, tmp_path, prefetch_late_join=True)
    mem0 = _LateStore()
    recall = hindsight_backend.RecallClient({"hindsight_host": url}, user_id="ace", agent_id="apollo",
                                            mem0_client=lambda: mem0, turn_wait_s=30)
    monkeypatch.setattr(p, "_get_recall_client", lambda: recall)
    ended = _late_only(p, [])
    accept()
    ended.set()
    assert turn_search._LATE_JOINS.acquire(timeout=2)
    assert recall._breaker._consecutive_failures == 0 and mem0.calls == []
