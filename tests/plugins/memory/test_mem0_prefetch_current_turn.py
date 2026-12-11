"""mem0 recall on the CURRENT message (t_0b8b363a).

The block injected on a turn comes from a search on that turn's own message, started in
on_turn_start() and waited for at most ``prefetch_wait_s`` (search plus Gate B). Over budget: no
block, never a stale one. The gbrain document leg is warmed from the previous message and never
waited on. ``prefetch_on_current_turn: false`` restores the previous-message lookup.
"""

import itertools
import json
import logging
import math
import threading
import time
import urllib.error

import pytest

import plugins.memory.mem0 as mem0_mod
from agent.memory_manager import MemoryManager
from plugins.memory.mem0 import Mem0MemoryProvider, gbrain_recall


def _provider(monkeypatch, tmp_path, **cfg):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "apollo")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    (tmp_path / "mem0.json").write_text(json.dumps({"rerank": "off", **cfg}))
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
    """One host turn: on_turn_start at the top of build_turn_context, prefetch before the model,
    both with this turn's session id and turn number (as agent/turn_context.py passes them)."""
    n = next(_TURNS)
    p.on_turn_start(n, message, session_id=session_id)
    return p.prefetch(MemoryManager._strip_skill_scaffolding(message), session_id=session_id, turn_number=n)


def _unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


# ---- 1. current message ---------------------------------------------------------------------
def test_each_message_gets_its_own_block(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    a = _turn(p, "where is the backup schedule for the nas")
    b = _turn(p, "what did we decide about the deploy pipeline")
    assert a == "## Mem0 Memory\n- row for <where is the backup schedule for the nas>"
    assert b == "## Mem0 Memory\n- row for <what did we decide about the deploy pipeline>"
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
    p.on_turn_start(1, "where is the backup schedule for the nas")
    assert p.prefetch("something else entirely", turn_number=1) == ""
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
    line = next(r.getMessage() for r in caplog.records if "outcome=over_budget" in r.getMessage())
    assert "elapsed_ms=" in line and "budget_ms=200" in line
    assert slow_q not in line  # no query text on the new line (hash only)
    assert p._consecutive_failures == 1  # counts for the breaker like a join timeout
    release.set()  # the late result lands now...
    time.sleep(0.1)
    nxt = _turn(p, "what did we decide about the deploy pipeline")
    assert nxt == "## Mem0 Memory\n- row for <what did we decide about the deploy pipeline>"
    assert slow_q[:20] not in nxt  # ...and is never injected


def test_wait_is_counted_from_the_search_start_not_from_prefetch(monkeypatch, tmp_path):
    """Work between on_turn_start and prefetch (prompt assembly) uses up the budget, never extends it."""
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.3)
    release = threading.Event()
    q = "where is the backup schedule for the nas"
    monkeypatch.setattr(p, "_get_client", lambda: _Client(hold={q: release}))
    p.on_turn_start(1, q)
    time.sleep(0.25)
    t0 = time.monotonic()
    assert p.prefetch(q, turn_number=1) == ""
    assert time.monotonic() - t0 < 0.2
    release.set()


def test_search_finished_during_prompt_assembly_costs_no_wait(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    q = "where is the backup schedule for the nas"
    p.on_turn_start(1, q)
    time.sleep(0.1)
    t0 = time.monotonic()
    assert p.prefetch(q, turn_number=1).startswith("## Mem0 Memory")
    assert time.monotonic() - t0 < 0.05


def test_gate_b_runs_inside_the_budget(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_relevance_floor={"enabled": True, "min_cosine": 0.5})
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    budgets = []

    def embed(texts, *, timeout=15):
        budgets.append(timeout)
        return [_unit([1, 0, 0]), _unit([0, 1, 0])]  # the one row is orthogonal -> dropped

    monkeypatch.setattr(p, "_dedup_embed", embed)
    assert _turn(p, "where is the backup schedule for the nas") == ""
    assert budgets and budgets[0] <= 1.5


def test_too_little_time_for_gate_b_fails_open(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=1.0,
                  prefetch_relevance_floor={"enabled": True, "min_cosine": 0.5})
    monkeypatch.setattr(p, "_get_client", lambda: _Client(delay=0.3))
    monkeypatch.setattr(p, "_dedup_embed", lambda *a, **k: pytest.fail("no time left: must not embed"))
    caplog.set_level(logging.INFO)
    out = _turn(p, "where is the backup schedule for the nas")
    assert out.startswith("## Mem0 Memory\n- row for")  # un-floored rows, as Gate B fails open today
    assert any("outcome=failed_open reason=no_budget" in r.getMessage() for r in caplog.records)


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
    p.queue_prefetch("where is the local dns split documented")  # end of the previous turn
    p._prefetch_future.result(timeout=5)
    out = _turn(p, "what did we decide about the deploy pipeline")
    mem0_part, docs_part = out.split("\n\n")
    assert mem0_part == "## Mem0 Memory\n- row for <what did we decide about the deploy pipeline>"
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
    p.queue_prefetch("where is the local dns split documented")
    t0 = time.monotonic()
    out = _turn(p, "what did we decide about the deploy pipeline")
    assert time.monotonic() - t0 < 0.5
    assert "Local Docs" not in out
    # The next turn's end queues a new warm; the old one finishing late must not land.
    p.queue_prefetch("what did we decide about the deploy pipeline")
    gate.set()
    p._prefetch_future.result(timeout=5)
    time.sleep(0.1)
    later = _turn(p, "which vlan is the nas on")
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
        mm.on_turn_start(n, msg)
        assert "row for <" + msg in mm.prefetch_all(msg, turn_number=n)
        mm.queue_prefetch_all(msg)  # end of turn
    assert mm.flush_pending(timeout=5)
    assert [k["query"] for k in c.calls] == [q, q2]
    assert all(not k.get("no_recall_log") for k in c.calls)  # one question = one recall row


# ---- 4. existing gates on the current message -------------------------------------------------
def test_trivial_turn_then_a_real_one(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    p.on_turn_start(1, "ok")  # the host skips prefetch_all on a trivial turn
    assert p._turn_jobs == {} and c.calls == []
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
    assert _turn(p, "where is the backup schedule for the nas") == "## Mem0 Memory\n- kept"


# ---- 5. query cap ------------------------------------------------------------------------------
def test_a_250k_message_makes_one_capped_search(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_relevance_floor={"enabled": True})
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    embedded = []
    monkeypatch.setattr(p, "_dedup_embed",
                        lambda texts, *, timeout=15: embedded.append(texts[0]) or [_unit([1, 0])] * len(texts))
    msg = "where is the nas backup " + "x" * 250_000 + " tail words"
    out = _turn(p, msg)
    assert out.startswith("## Mem0 Memory")
    assert len(c.calls) == 1
    sent = c.calls[0]["query"]
    assert len(sent) == 4000 and sent == msg[:2000] + msg[-2000:]
    assert embedded and len(embedded[0]) == 4000  # Gate B embeds the capped query too


def test_mem0_search_tool_caps_the_query(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    msg = "a" * 3000 + "b" * 3000
    json.loads(p.handle_tool_call("mem0_search", {"query": msg}))
    assert [len(k["query"]) for k in c.calls] == [4000]
    assert c.calls[0]["query"] == "a" * 2000 + "b" * 2000
    c.calls.clear()
    p.handle_tool_call("mem0_search", {"query": "short query"})
    assert c.calls[0]["query"] == "short query"


# ---- 6. kill switch ----------------------------------------------------------------------------
def test_kill_switch_restores_the_previous_message_lookup(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_on_current_turn=False)
    c = _Client()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    assert p._prefetch_current_turn is False
    p.on_turn_start(1, "what did we decide about the deploy pipeline")
    assert c.calls == [] and p._turn_jobs == {}  # no turn-start search
    p.queue_prefetch("where is the backup schedule for the nas")  # end of the previous turn
    out = p.prefetch("what did we decide about the deploy pipeline")
    # Today's behaviour: the block answers the PREVIOUS message.
    assert out == "## Mem0 Memory\n- row for <where is the backup schedule for the nas>"
    assert [k["query"] for k in c.calls] == ["where is the backup schedule for the nas"]


def test_config_keys_validate():
    from plugins.memory.mem0 import config_schema
    assert config_schema.KEYS["prefetch_on_current_turn"]
    assert config_schema.KEYS["prefetch_wait_s"]


def test_bad_wait_value_falls_back_to_the_default(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s="soon")
    assert p._prefetch_wait_s == 1.5
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=-1)
    assert p._prefetch_wait_s == 1.5


# ---- send-back 1: a search belongs to one turn ---------------------------------------------------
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


@pytest.mark.parametrize("same_text", [True, False])
def test_two_sessions_on_one_provider_each_get_their_own_search(monkeypatch, tmp_path, same_text):
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    qa = "where is the backup schedule for the nas"
    qb = qa if same_text else "what did we decide about the deploy pipeline"
    p.on_turn_start(1, qa, session_id="session-A")
    c.wait_calls(1)                                  # A's search is row-1
    p.on_turn_start(1, qb, session_id="session-B")
    c.wait_calls(2)                                  # B's search is row-2
    c.gate.set()
    assert p.prefetch(qa, session_id="session-A", turn_number=1) == "## Mem0 Memory\n- row-1"
    assert p.prefetch(qb, session_id="session-B", turn_number=1) == "## Mem0 Memory\n- row-2"


def test_session_switch_between_start_and_consume_injects_nothing(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    c.gate.set()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"
    p.on_turn_start(3, q, session_id="session-A")
    job = p._turn_jobs["session-A"]
    assert job.done.wait(5)
    p.on_session_switch("session-C")
    assert p.prefetch(q, session_id="session-C", turn_number=3) == ""
    assert p._turn_jobs["session-A"] is job          # not consumed or cancelled by the other session


def test_a_job_from_another_turn_of_the_same_session_is_not_consumed(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    c.gate.set()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"
    p.on_turn_start(1, q, session_id="s")
    assert p._turn_jobs["s"].done.wait(5)
    assert p.prefetch(q, session_id="s", turn_number=2) == ""   # turn 2 never started it
    assert p.prefetch(q, session_id="s") == ""                  # nor a caller that names no turn
    assert p.prefetch(q, session_id="s", turn_number=1) == "## Mem0 Memory\n- row-1"


def test_documents_warmed_by_another_session_are_never_injected(monkeypatch, tmp_path):
    p = _provider(monkeypatch, tmp_path)
    _gbrain_on(p)
    monkeypatch.setattr(p, "_get_client", lambda: _Client())
    monkeypatch.setattr(gbrain_recall, "gbrain_search", lambda q, **k: [
        {"file": "ai/doc", "title": "DOC_A", "score": 0.9, "line": 0, "docid": "gbrain:1"}])
    p.queue_prefetch("where is the local dns split documented", session_id="session-A")
    p._prefetch_future.result(timeout=5)
    other = _turn(p, "what did we decide about the deploy pipeline", session_id="session-B")
    assert "DOC_A" not in other and "Local Docs" not in other
    own = _turn(p, "what did we decide about the deploy pipeline", session_id="session-A")
    assert "DOC_A" in own


def test_two_agents_sharing_a_provider_through_build_turn_context(monkeypatch, tmp_path):
    """The outside reader's harness: two sessions, same text, A's turn parked in prompt assembly
    while B's turn starts. Each turn injects only its own search."""
    import agent.turn_context as tc
    from tests.agent.test_turn_context import _FakeAgent, _build

    p = _provider(monkeypatch, tmp_path)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    q = "where is the backup schedule for the nas"

    def _agent(sid):
        a = _FakeAgent()
        a.session_id = sid
        a._memory_manager = MemoryManager()
        a._memory_manager.add_provider(p)
        return a

    aa, bb = _agent("session-A"), _agent("session-B")
    a_parked, a_go, b_parked, b_go = (threading.Event() for _ in range(4))
    real = tc._collect_pre_llm_call_context

    def hooks(a, *args, **kwargs):
        if a.session_id == "session-A":
            a_parked.set()
            assert a_go.wait(5)
        else:
            b_parked.set()
            assert b_go.wait(5)
        return real(a, *args, **kwargs)

    out = {}
    monkeypatch.setattr(tc, "_collect_pre_llm_call_context", hooks)
    ta = threading.Thread(target=lambda: out.update(a=_build(aa, user_message=q).ext_prefetch_cache))
    ta.start()
    assert a_parked.wait(5)
    c.wait_calls(1)
    tb = threading.Thread(target=lambda: out.update(b=_build(bb, user_message=q).ext_prefetch_cache))
    tb.start()
    assert b_parked.wait(5)
    c.wait_calls(2)
    c.gate.set()
    a_go.set()
    ta.join(5)
    b_go.set()
    tb.join(5)
    assert out == {"a": "## Mem0 Memory\n- row-1", "b": "## Mem0 Memory\n- row-2"}


# ---- send-back 2: in-flight bound, and the breaker moves only for a turn that waits ---------------
def test_32_starts_against_a_hung_store_leave_at_most_4_workers(monkeypatch, tmp_path, caplog):
    p = _provider(monkeypatch, tmp_path, prefetch_wait_s=0.1)
    c = _Numbered()
    monkeypatch.setattr(p, "_get_client", lambda: c)
    caplog.set_level(logging.INFO)
    before = sum(t.name == "mem0-turn-search" for t in threading.enumerate())
    try:
        for i in range(32):
            p.on_turn_start(i, f"where is the backup schedule for the nas burst {i}", session_id=f"s{i}")
        c.wait_calls(4)
        time.sleep(0.05)
        workers = sum(t.name == "mem0-turn-search" for t in threading.enumerate()) - before
        assert workers <= 4 and len(c.calls) == 4
        assert sum("outcome=busy" in r.getMessage() for r in caplog.records) == 28
        assert p.prefetch("where is the backup schedule for the nas burst 31",
                          session_id="s31", turn_number=31) == ""   # a busy turn injects nothing
        assert p._consecutive_failures == 0                         # and nobody waited: no failure
    finally:
        c.gate.set()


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


# ---- send-back 3 and 4: the wait line says what happened, and carries no text ---------------------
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
    wait = [r.getMessage() for r in caplog.records if "mem0.prefetch_wait" in r.getMessage()]
    assert len(wait) == 1 and "outcome=error" in wait[0] and "outcome=ok" not in wait[0]
    assert f"error={error_type} status={status}" in wait[0]
    assert p._consecutive_failures == 1
    for r in caplog.records:
        assert q not in r.getMessage() and "MEMORY_CANARY" not in r.getMessage()
