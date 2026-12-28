"""A refused background delegate_task is a truthful NON-START, never a synchronous join.

Regression for t_8c4608e6 (2026-11-08): a registry-cap refusal made delegate_task run every child
INLINE, so the parent sat inside one tool call for 70+ minutes with no progress and could only be
freed by a /stop that discarded the children's work. The contract now:

* admission is checked BEFORE any child is built: a refusal costs zero child sessions;
* a refusal that only shows up after construction (a race with another dispatch) closes the built
  children unrun;
* either way the tool returns ``{"status": "rejected", "reason": ...}`` at once and no child work runs.

The tests drive the real ``delegate_task`` entry and the real async registry; only the child build
and run seams are doubles, so "zero child sessions" and "zero child execution" are counted, not assumed.
"""

import json
import threading
import time
from unittest.mock import MagicMock

import pytest
import run_agent  # noqa: F401  Bootstrap recovery before the per-test home-I/O guard.

from gateway.session_context import set_session_vars
from agent.subagents import background as async_delegation
from tools import async_delegation_store
from terminal_backends.process_registry import process_registry


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    async_delegation._reset_for_tests()
    yield
    import gateway.session_context as sc

    for var in sc._VAR_MAP.values():
        var.set(sc._UNSET)
    sc._SESSION_ASYNC_DELIVERY.set(sc._UNSET)
    async_delegation._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "parent-sess"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent.api_mode = "chat_completions"
    parent.quiet_mode = True
    return parent


def _seams(monkeypatch):
    """Count child builds, runs and closes through delegate_tool's real seams."""
    import agent.subagents.spawn as dt

    seen = {"built": [], "ran": [], "closed": []}

    def build(**kw):
        child = MagicMock()
        child._delegate_role = "leaf"
        child._subagent_id = f"s{len(seen['built'])}"
        child.model = "m"
        child.prefill_messages = None
        seen["built"].append(child)
        return child

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        seen["ran"].append(goal)
        return {"task_index": task_index, "status": "completed", "summary": goal, "api_calls": 1,
                "duration_seconds": 0.0, "model": "m", "exit_reason": "completed"}

    monkeypatch.setattr(dt, "_build_child_agent", build)
    monkeypatch.setattr(dt, "_run_single_child", run)
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: {
        "model": "m", "provider": None, "base_url": None, "api_key": None,
        "api_mode": None, "command": None, "args": None})
    monkeypatch.setattr(dt, "_get_detached_background", lambda: False)
    monkeypatch.setattr(dt, "_teardown", lambda c, reason, **kw: seen["closed"].append((c, reason)) or True)
    return dt, seen


def _occupy_pool(max_children):
    """Fill every async slot with units that block until released."""
    release = threading.Event()
    for i in range(max_children):
        handle = async_delegation.dispatch_async_delegation(
            goal=f"occupier {i}", context=None, toolsets=None, role="leaf", model="m",
            session_key="other-session", runner=lambda: (release.wait(30), {"status": "completed"})[1],
            max_async_children=max_children)
        assert handle["status"] == "dispatched", handle
    return release


def _delegate(dt, parent):
    started = time.monotonic()
    out = json.loads(dt.delegate_task(goal="investigate X", background=True, parent_agent=parent))
    return out, time.monotonic() - started


def test_pool_capacity_refusal_is_a_non_start(monkeypatch):
    dt, seen = _seams(monkeypatch)
    monkeypatch.setattr(dt, "_get_max_async_children", lambda: 1)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    release = _occupy_pool(1)
    try:
        out, elapsed = _delegate(dt, _parent())
    finally:
        release.set()

    assert out["status"] == "rejected", out
    assert out["reason"] == "pool_capacity"
    assert out["started"] is False
    # t_cf8d3646 S3: background=false is not honoured for an ungranted model call; the note must not offer it.
    assert "background=false" not in out["note"], out["note"]
    assert seen["built"] == [], "a refused call must not create a child session"
    assert seen["ran"] == [], "a refused call must not run child work"
    assert elapsed < 5


@pytest.mark.parametrize("failure", ["registry_cap", "registry_error"])
def test_durable_registry_refusal_is_a_non_start(monkeypatch, failure):
    """The 2026-11-08 trigger: a gateway session whose durable registry refuses a new record."""
    dt, seen = _seams(monkeypatch)
    set_session_vars(platform="discord", chat_id="c", session_key="agent:main:discord:c",
                     session_id="parent-sess", async_delivery=True)
    if failure == "registry_cap":
        monkeypatch.setattr(async_delegation, "_MAX_REGISTRY_RECORDS", 0)
    else:
        def broken(*_a, **_k):
            raise OSError("registry unreadable")

        monkeypatch.setattr(async_delegation_store, "locked_registry", broken)

    out, elapsed = _delegate(dt, _parent())

    assert out["status"] == "rejected", out
    assert out["reason"] == failure
    assert seen["built"] == [] and seen["ran"] == []
    assert elapsed < 5


def test_unreadable_session_context_fails_closed(monkeypatch):
    """Prism 3f3a2c174875: a session-context lookup error during the durability decision must refuse
    the background unit (durable_intent_error), never start it without a restart-safe spec."""
    import sys
    import gateway.session_context as sc

    dt, seen = _seams(monkeypatch)
    set_session_vars(platform="discord", chat_id="c", session_key="agent:main:discord:c",
                     session_id="parent-sess", async_delivery=True)
    real = sc.get_session_env

    def flaky(name, default=""):
        if sys._getframe(1).f_code.co_name in ("_durable_intent_expected", "_build_durable_background_spec"):
            raise RuntimeError("context store unavailable")
        return real(name, default)

    monkeypatch.setattr(sc, "get_session_env", flaky)
    out, elapsed = _delegate(dt, _parent())

    assert out["status"] == "rejected", out
    assert out["reason"] == "durable_intent_error"
    assert seen["ran"] == [], "a refused unit must not run child work"
    assert len(seen["closed"]) == len(seen["built"]), "every built child is closed unrun"
    assert elapsed < 5


@pytest.mark.parametrize("base_url, own_process, status", [
    ("http://127.0.0.1:1/unrouted-claude-alr", True, "rejected"),
    ("http://127.0.0.1:1/unrouted-claude-alr", False, "dispatched"),  # here its fallback chain can still serve it
    ("http://127.0.0.1:1/v1", True, "dispatched"),  # an endpoint of the user's own that happens to use port 1
])
def test_a_unit_on_a_lane_without_an_address_is_not_dispatched(monkeypatch, base_url, own_process, status):
    """t_e3b71296: the gateway had no address for the lane, the unit's process did, and the unit refused the
    difference after the reply had said dispatched."""
    from tools import async_delegation_kanban

    dt, seen = _seams(monkeypatch)
    build = dt._build_child_agent

    def routed(**kw):
        child = build(**kw)
        child._fallback_chain = []
        child.reasoning_config = child.providers_allowed = child.providers_ignored = child.providers_order = None
        child._boomerang_parent_route = {
            "source": "parent", "model": "m", "provider": "claude-alr", "api_mode": "anthropic_messages",
            "base_url": base_url, "fallback_chain": [], "request_overrides": {}}
        return child

    monkeypatch.setattr(dt, "_build_child_agent", routed)
    monkeypatch.setattr(async_delegation_kanban, "ineligible_reason",
                        lambda **kw: None if own_process else "knob_in_process")
    monkeypatch.setattr(async_delegation_kanban, "parent_route", lambda *a: {})
    monkeypatch.setattr(async_delegation, "kanban_launch_runtime", lambda *a: None)
    monkeypatch.setattr(async_delegation, "dispatch_async_delegation_batch",
                        lambda **kw: {"status": "dispatched", "delegation_id": kw["delegation_id"]})
    set_session_vars(platform="discord", chat_id="c", session_key="agent:main:discord:c",
                     session_id="parent-sess", async_delivery=True)
    out, _ = _delegate(dt, _parent())
    assert out["status"] == status, out
    if status == "rejected":
        assert out["reason"] == "route_unavailable" and "claude-alr" in out["error"] and out["started"] is False
        assert len(seen["closed"]) == len(seen["built"]) == 1 and seen["ran"] == []


def test_refusal_after_construction_closes_children_unrun(monkeypatch):
    """Preflight passed, then another dispatch took the slot: the built child is closed, never joined."""
    dt, seen = _seams(monkeypatch)
    monkeypatch.setattr(dt, "_get_max_async_children", lambda: 1)
    monkeypatch.setattr(async_delegation, "preflight_admission", lambda **_k: None)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    release = _occupy_pool(1)
    try:
        out, elapsed = _delegate(dt, _parent())
    finally:
        release.set()

    assert out["status"] == "rejected", out
    assert out["reason"] == "pool_capacity"
    assert len(seen["built"]) == 1
    assert seen["ran"] == [], "the refused unit was joined synchronously"
    assert [c for c, _ in seen["closed"]] == seen["built"]
    assert elapsed < 5


def test_finite_session_keeps_its_synchronous_contract(monkeypatch):
    """A session that cannot receive a later completion still runs inline (unchanged contract)."""
    dt, seen = _seams(monkeypatch)
    monkeypatch.setattr(dt, "_get_max_async_children", lambda: 1)
    set_session_vars(platform="api_server", chat_id="c", session_key="k", session_id="",
                     async_delivery=False)
    monkeypatch.setattr(async_delegation, "_current_origin_session_id", lambda: "")  # no wake target
    release = _occupy_pool(1)  # capacity is irrelevant: a finite session never asks for admission
    try:
        out, _ = _delegate(dt, _parent())
    finally:
        release.set()

    assert out.get("status") != "rejected", out
    assert seen["ran"] == ["investigate X"]


def test_refusal_note_offers_the_foreground_only_when_the_caller_can_use_it():
    """t_cf8d3646 S3: only a call carrying a sign_grant can rerun in this turn with background=false."""
    import agent.subagents.spawn as dt

    granted = json.loads(dt._background_not_started({"reason": "pool_capacity"}, ["g"], foreground_ok=True))
    ungranted = json.loads(dt._background_not_started({"reason": "pool_capacity"}, ["g"]))
    assert "pass background=false to run it in this turn" in granted["note"]
    assert "background=false" not in ungranted["note"]
    assert ungranted["note"].endswith("Retry later, or do the work yourself.")


def test_background_completion_carries_output_schema_failure(monkeypatch):
    """t_cf8d3646 S1 (Prism fadbcaca6370): a background batch whose child failed output_schema validation tells the
    parent so in the completion message, as the foreground tool result does (schema_valid/errors/note)."""
    from agent.completion_notices.rendering import _format_async_delegation

    dt, seen = _seams(monkeypatch)

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        return {"task_index": task_index, "status": "completed", "summary": "not json at all", "api_calls": 1,
                "duration_seconds": 0.0, "model": "m", "exit_reason": "completed", "schema_valid": False,
                "schema_retries": 1, "schema_errors": ["$: expected object"],
                "schema_note": "Final answer does not satisfy the declared output_schema (after 1 retry)"}

    monkeypatch.setattr(dt, "_run_single_child", run)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    out = json.loads(dt.delegate_task(goal="investigate X", background=True, parent_agent=_parent()))
    assert out["status"] == "dispatched", out
    evt = process_registry.completion_queue.get(timeout=10)
    while evt.get("delegation_id") != out["delegation_id"]:  # an earlier test's occupier may finish late
        evt = process_registry.completion_queue.get(timeout=10)
    text = _format_async_delegation(evt)
    assert "schema_valid=false" in text, text
    assert "OUTPUT_SCHEMA NOT SATISFIED (after 1 retry)" in text
    assert "schema error: $: expected object" in text
    assert "Final answer does not satisfy the declared output_schema" in text
    assert "--- ⚠ TASK 1/1" in text


def test_schema_diagnostics_are_bounded():
    """Prism a3078664a189 / f51910001a50: a jsonschema message can quote the whole rejected value; the block keeps the
    failure marker and the first errors, each capped, and counts the rest."""
    from agent.completion_notices.rendering import _schema_lines

    huge = "$: " + "x" * 200_000 + " is not of type 'object'"
    lines = _schema_lines({"schema_valid": False, "schema_retries": 1,
                           "schema_errors": [huge] + [f"$.f{i}: bad" for i in range(40)], "schema_note": "n" * 50_000})
    text = "\n".join(lines)
    assert lines[0].startswith("OUTPUT_SCHEMA NOT SATISFIED (after 1 retry)")
    assert "schema error: $: xxx" in text
    assert "schema error: $.f0: bad" in text
    assert "more schema error(s) omitted" in text
    assert len(text) < 3_000, len(text)


def test_single_event_completion_carries_output_schema_failure():
    """S1 gap (t_d2f74bed): a recovery-built single-goal event (is_batch False, no results list) renders the schema
    outcome too, not the raw answer as if it satisfied the schema."""
    from agent.completion_notices.rendering import _format_async_delegation

    text = _format_async_delegation({"delegation_id": "d-1", "goal": "investigate X", "status": "completed",
                                     "summary": "not json at all", "schema_valid": False,
                                     "schema_errors": ["$: expected object"]})
    assert "[ASYNC DELEGATION COMPLETE" in text
    assert "OUTPUT_SCHEMA NOT SATISFIED" in text, text
    assert "schema error: $: expected object" in text
    assert text.index("OUTPUT_SCHEMA NOT SATISFIED") < text.index("not json at all")


def _schema_failed_result():
    return {"status": "completed", "summary": "not json at all", "api_calls": 2, "duration_seconds": 1.0,
            "schema_valid": False, "schema_retries": 1, "schema_errors": ["$: expected object"],
            "schema_note": "Final answer does not satisfy the declared output_schema"}


def test_single_goal_completion_builders_carry_the_schema_outcome(monkeypatch):
    """Prism c13e41309c6f: both single-goal event builders (the in-memory push and the durable terminal payload) keep
    the child's schema fields, so the single-event formatter can say the answer is unvalidated."""
    from agent.subagents import background as ad
    from tools import async_delegation_store as store
    from terminal_backends.process_registry import process_registry
    from agent.completion_notices.rendering import _format_async_delegation

    record = {"delegation_id": "d-s1", "attempt": {"attempt_id": "a1"}, "created_at": 1.0,
              "source": {"kind": "single", "tasks": [{"goal": "investigate X"}]}, "route": {}, "execution": {}}
    durable = store._terminal_payload(record, _schema_failed_result(), "completed")
    assert not durable.get("is_batch")
    assert durable["schema_errors"] == ["$: expected object"] and durable["schema_valid"] is False

    pushed = []
    monkeypatch.setattr(ad, "_persist_completion", lambda evt, result: None)
    monkeypatch.setattr(process_registry.completion_queue, "put", pushed.append)
    ad._push_completion_event({"delegation_id": "d-s2", "goal": "investigate X"}, _schema_failed_result(), "completed")
    assert pushed and pushed[0]["schema_errors"] == ["$: expected object"]

    for evt in (durable, pushed[0]):
        text = _format_async_delegation(evt)
        assert "OUTPUT_SCHEMA NOT SATISFIED (after 1 retry)" in text, text
        assert text.index("OUTPUT_SCHEMA NOT SATISFIED") < text.index("not json at all")


def test_clipped_schema_error_keeps_the_reason():
    """Prism 4cad3b84ff97: jsonschema puts the reason after the quoted value; a clipped line keeps both ends."""
    from agent.completion_notices.rendering import _schema_lines

    text = "\n".join(_schema_lines({"schema_valid": False, "schema_errors": ["$: " + "x" * 10_000 + " is not of type 'object'"]}))
    assert "is not of type 'object'" in text
    assert "chars omitted" in text and len(text) < 1_000


def test_dispatch_and_completion_say_where_each_task_runs(monkeypatch):
    """t_8c9f70c0: an unplaced task is visible at dispatch, inside the JSON; the completion names the real host."""
    from tools import delegate_pool_placement as dpp
    from agent.completion_notices.rendering import _format_async_delegation

    dt, _seen = _seams(monkeypatch)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OPT_IN)
    monkeypatch.setattr(dpp, "_unplaced_host", lambda: "mac-studio-m3u")
    ran = dt._run_single_child

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        host = dpp.Outcome("ace-ai", True) if task_index else dpp.Outcome("mac-studio-m3u", False)
        child._placement_label = host.label
        return ran(task_index, goal, child=child, parent_agent=parent_agent, **kw)

    monkeypatch.setattr(dt, "_run_single_child", run)
    out = json.loads(dt.delegate_task(background=True, parent_agent=_parent(), tasks=[
        {"goal": "read the vendor changelog"}, {"goal": "read the upstream tracker", "placement": "pool"}]))
    assert out["status"] == "dispatched", out
    assert out["placement"][0] == "studio (not requested)" and out["placement"][1].startswith("pool (requested")
    evt = process_registry.completion_queue.get(timeout=30)
    assert [r["placement"] for r in evt["results"]] == ["studio (not requested)", "ace-ai (pool)"]
    text = _format_async_delegation(evt)
    assert "ran on studio (not requested)" in text and "ran on ace-ai (pool)" in text


def test_a_local_fallback_opens_the_dispatch_reply_and_the_batch_result(monkeypatch):
    """t_4b6e6c7a: in ``opt_in`` mode a pool outage runs the child here; both messages say so before all else."""
    from tools import async_delegation_store as store
    from tools import delegate_pool_placement as dpp
    from agent.completion_notices.rendering import _format_async_delegation

    dt, _seen = _seams(monkeypatch)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OPT_IN)
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: [])
    monkeypatch.setattr(dpp, "_pager", lambda *_a: None)
    ran = dt._run_single_child

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        child._placement_outcome = dpp.acquire(f"sa-{task_index}", child._delegate_placement,
                                               studio_reason=child._delegate_studio_reason)[2]
        child._placement_label = child._placement_outcome.label
        return ran(task_index, goal, child=child, parent_agent=parent_agent, **kw)

    monkeypatch.setattr(dt, "_run_single_child", run)
    raw = dt.delegate_task(background=True, parent_agent=_parent(), tasks=[
        {"goal": "read the vendor changelog", "placement": "pool"},
        {"goal": "read the gateway log", "placement": "studio", "studio_reason": "gateway.log is here"}])
    assert raw.startswith('{"placement_warning": "POOL FALLBACK: 1 of 2 children will run on '), raw
    out = json.loads(raw)
    assert out["status"] == "dispatched" and "studio_reason: gateway.log is here" in out["placement"][1]
    evt = process_registry.completion_queue.get(timeout=30)
    assert evt["local_fallbacks"] == 1
    assert _format_async_delegation(evt).splitlines()[1].startswith("POOL FALLBACK: 1 of 2 children ran on ")
    assert store.preview_result({"results": [], "local_fallbacks": 1})["local_fallbacks"] == 1


def test_one_task_can_take_the_studio_override(monkeypatch):
    """Prism da47c9f50a5e claimed a one-entry ``tasks`` list is rejected; it is the canonical single-task shape."""
    from tools import delegate_pool_placement as dpp

    dt, _seen = _seams(monkeypatch)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_DEFAULT)
    out = json.loads(dt.delegate_task(background=True, parent_agent=_parent(), tasks=[
        {"goal": "Review the uncommitted diff", "placement": "studio", "studio_reason": "The checkout exists only here"}]))
    assert out["status"] == "dispatched" and "studio_reason: The checkout exists only here" in out["placement"][0]
    process_registry.completion_queue.get(timeout=30)
