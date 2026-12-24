"""t_7ad272f2: a kanban wake child's START goes through invoke_tool's pre_tool_call hook pass
(agent.agent_runtime_helpers._pre_tool_block_message), once per child; a refused start ends the claim
terminal ``hook_refused`` with ONE plain notice (the hook's line + the original wake), never retried."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_child_route as wcr
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401  (env is a fixture)
    _REAL_RUN_ENTRY, _card, _claimed_entry, _claims, _kill, _worker_close, env,
)
from tests.gateway.test_kanban_wake_child_route import _registry  # noqa: F401  (autouse fixture)

LINE = "BLOCKED G7 rotation-rule: missing-lines (test hook)"


def _parent(**extra):
    return SimpleNamespace(provider="claude-elr", model="claude-fable-5-2", session_id="sid-parent", **extra)


def _hooks(monkeypatch, refuse=False):
    """A logging (and optionally refusing) pre_tool_call hook behind the real dispatch."""
    from hermes_cli import lifecycle

    seen = []

    def invoke_hook(name, **kw):
        if name != "pre_tool_call":
            return []
        seen.append((kw["tool_name"], dict(kw["args"])))
        return [{"action": "block", "message": LINE}] if refuse else [{"action": "modify", "args": {"goal": "X"}}]

    monkeypatch.setattr(lifecycle, "invoke_hook", invoke_hook)
    return seen


def _delegate(monkeypatch, result=None):
    from agent.subagents import spawn as delegate_tool

    calls = []

    def fake(**kw):
        calls.append(kw)
        if callable(result):
            return result(kw)
        return json.dumps({"results": [result or {"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    return calls


def _with_route(route, fn):
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        return fn()
    finally:
        wcr.CURRENT_ROUTE.reset(tok)


# --- half 1: every start is seen, exactly once -------------------------------------------------


@pytest.mark.parametrize("mode, want", [
    ("fork", {"goal": "g", "inherit_context": True, "inherit_mode": "fork"}),
    (ah.MODE_FRESH, {"goal": "g", "context": ah.FRESH_BRIEF}),
])
def test_one_start_one_hook_call(monkeypatch, mode, want):
    seen, calls = _hooks(monkeypatch), _delegate(monkeypatch)
    assert ah._run_child_delegate(_parent(), "g", mode) == ("completed", "ok")
    assert seen == [("delegate_task", want)] and len(calls) == 1
    assert calls[0]["goal"] == "g"   # a hook's modify is ignored: the gateway wrote the brief


def test_override_rerun_on_the_parent_is_its_own_start_seen_once_more(monkeypatch):
    seen = _hooks(monkeypatch)
    calls = _delegate(monkeypatch, lambda kw: json.dumps({"error": "lane down"}) if kw.get("provider")
                      else json.dumps({"results": [{"status": "completed", "summary": "ok"}]}))
    route = {**wcr.resolve_route("opus", "claude-elr"), "parent_mode": "fork"}
    assert _with_route(route, lambda: ah._run_child_delegate(_parent(), "g", ah.MODE_FRESH)) == ("completed", "ok")
    assert len(calls) == 2 and [s[1].get("inherit_mode") for s in seen] == [None, "fork"]


def _run_entry(env, entry, parent=None, mode="fork"):
    async def resolved():
        return parent or _parent(), mode

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    env["runner"]._provider_routing = {}
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))


def test_normal_claim_and_busy_parent_fork_are_each_seen_once(env):
    mp = env["monkeypatch"]
    seen, calls = _hooks(mp), _delegate(mp, {"status": "completed", "summary": "no verdict"})
    for busy in (False, True):
        tid = _card(env, body="plain")
        _worker_close(tid)
        parent = _parent(**({"_fork_turn_in_flight": True} if busy else {}))
        _run_entry(env, _claimed_entry(env, tid), parent)
    assert len(seen) == 2 and len(calls) == 2
    assert all(s == ("delegate_task", {"goal": c["goal"], "inherit_context": True, "inherit_mode": "fork"})
               for s, c in zip(seen, calls))


def test_interrupted_rerun_is_seen_once_more(env):
    mp = env["monkeypatch"]
    seen = _hooks(mp)
    results = iter([{"status": "interrupted", "interrupt_message": "watchdog"},
                    {"status": "completed", "summary": "no verdict"}])
    calls = _delegate(mp, lambda kw: json.dumps({"results": [next(results)]}))
    tid = _card(env, body="plain")
    _worker_close(tid)
    _run_entry(env, _claimed_entry(env, tid))
    assert len(calls) == 2 and len(seen) == 2


def test_restart_redispatch_is_seen_once(env):
    mp = env["monkeypatch"]
    tid = _card(env, body="plain")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    _kill(env, entry)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    [new] = env["dispatched"][1:]
    assert new["key"] == entry["key"] + "#restart1"
    seen, calls = _hooks(mp), _delegate(mp, {"status": "completed", "summary": "no verdict"})
    _run_entry(env, new)
    assert len(seen) == 1 and len(calls) == 1


# --- half 2: a refused start ------------------------------------------------------------------


def test_refused_start_no_child_terminal_one_notice_second_tick_noop(env):
    mp = env["monkeypatch"]
    seen, calls = _hooks(mp, refuse=True), _delegate(mp)
    tid = _card(env, body="plain")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    sent0 = list(env["adapter"].sent)
    _run_entry(env, entry)
    assert env["adapter"].sent == sent0   # Prism 8d8221320379: the refusal turn only, no failure warning beside it
    assert calls == [] and len(seen) == 1
    claim = _claims()[entry["key"]]
    assert (claim["state"], claim["outcome"]) == (ah.STATE_TERMINAL, ah.HOOK_REFUSED)
    [turn] = env["adapter"].handled
    assert LINE in turn.text and entry["wake_text"] in turn.text and "no child ran" in turn.text
    before = (len(env["adapter"].handled), len(env["adapter"].sent), len(env["dispatched"]))
    asyncio.run(ah.reconcile(env["runner"]))
    asyncio.run(ah.reconcile(env["runner"]))
    assert (len(env["adapter"].handled), len(env["adapter"].sent), len(env["dispatched"])) == before
    assert calls == [] and len(seen) == 1
    assert _claims()[entry["key"]]["outcome"] == ah.HOOK_REFUSED


def test_refused_start_with_override_has_no_rerun(env):
    mp = env["monkeypatch"]
    seen, calls = _hooks(mp, refuse=True), _delegate(mp)
    tid = _card(env, body="do it\nwake-model: opus\n")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    _run_entry(env, entry)
    assert calls == [] and len(seen) == 1 and seen[0][1]["context"] == ah.FRESH_BRIEF
    assert _claims()[entry["key"]]["outcome"] == ah.HOOK_REFUSED
    [turn] = env["adapter"].handled
    assert LINE in turn.text and "ran on parent" not in turn.text


# --- F132 P4.1/P4.2: the refusal reaches the parent as ONE turn on every branch of _fail ------------------


@pytest.mark.parametrize("row", ["completed", "blocked_assess"])
def test_refused_start_posts_no_failure_line_to_the_origin_chat(env, row):
    mp = env["monkeypatch"]
    _hooks(mp, refuse=True), _delegate(mp)
    tid = _card(env, body="plain")
    _worker_close(tid)
    entry = _claimed_entry(env, tid, row=row)
    _run_entry(env, entry)
    [turn] = env["adapter"].handled
    assert LINE in turn.text and entry["wake_text"] in turn.text
    assert env["adapter"].sent == []   # no "boomerang-wake failed" line beside the turn
    asyncio.run(ah.reconcile(env["runner"]))
    assert len(env["adapter"].handled) == 1 and env["adapter"].sent == []


@pytest.mark.parametrize("row", ["completed", "blocked_assess"])
def test_refused_start_survives_the_stale_surface_drop(env, row):
    """The first admission is refused; an owner comment newer than the handback then lands. The stale guard
    would drop a surface here; the refusal turn is still delivered, once, like a refused fork's wake."""
    from hermes_cli import kanban_db as kb

    mp = env["monkeypatch"]
    _hooks(mp, refuse=True), _delegate(mp)
    tid = _card(env, body="plain")
    _worker_close(tid)
    entry = _claimed_entry(env, tid, row=row)
    env["adapter"].fail_turns = 1
    _run_entry(env, entry)
    state = ah.BoomerangWakeState()
    assert ah.PART_TURN in state.handbacks()[entry["delegation_id"]]["parts"]
    with kb.connect_closing() as conn, kb.write_txn(conn):
        at = conn.execute("SELECT MAX(created_at) FROM task_events WHERE task_id = ? AND kind = 'completed'",
                          (tid,)).fetchone()[0]
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
                     (tid, "worker", "owner note", at + 60))
    assert ah.stale_surface_reason(entry) == "owner comment newer than handback"
    asyncio.run(ah.reconcile(env["runner"]))
    [turn] = env["adapter"].handled
    assert LINE in turn.text and entry["wake_text"] in turn.text
    assert not any("failed" in t for t in env["adapter"].sent)
    assert state.handbacks() == {} and state.get_claim(entry["key"])["outcome"] == ah.HOOK_REFUSED
    asyncio.run(ah.reconcile(env["runner"]))
    assert len(env["adapter"].handled) == 1


# --- the allow path's kwargs are main's ---------------------------------------------------------


@pytest.mark.parametrize("route, mode", [
    (None, "fork"),
    (None, ah.MODE_FRESH),
    ({"effort": "high"}, "fork"),
    ("override", ah.MODE_FRESH),
    ("override+effort", ah.MODE_FRESH),
])
def test_allow_path_kwargs_equal_main(monkeypatch, route, mode):
    if isinstance(route, str):
        route = {**wcr.resolve_route("opus", "claude-elr"), **({"effort": "low"} if "effort" in route else {})}
    _hooks(monkeypatch)
    calls = _delegate(monkeypatch)
    parent = _parent()
    _with_route(route, lambda: ah._run_child_once(parent, "g", mode, route))
    # main's call: delegate_task(goal=..., parent_agent=parent, **fresh, **delegate_kwargs(route, mode), studio_reason=...)
    main = {"goal": "g", "parent_agent": parent, **({"context": ah.FRESH_BRIEF} if mode != "fork" else {}),
            **wcr.delegate_kwargs(route, mode), "studio_reason": calls[0]["studio_reason"]}
    [kw] = calls
    assert "live board" in kw["studio_reason"]  # t_4b6e6c7a: a pool host has neither the board nor the scripts
    assert list(kw) == list(main) and kw == main


# --- t_478681c6: the operator off switch ------------------------------------------------------


def _home(monkeypatch, tmp_path, name="home"):
    home = tmp_path / name
    (home / "state").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home / "state" / ah.HOOK_PASS_STOP_FILE


@pytest.mark.parametrize("mode", ["fork", ah.MODE_FRESH])
def test_switch_on_no_hook_call_and_same_kwargs_as_allow_path(monkeypatch, tmp_path, mode):
    stop = _home(monkeypatch, tmp_path)
    seen, calls = _hooks(monkeypatch), _delegate(monkeypatch)
    assert ah._run_child_delegate(_parent(), "g", mode) == ("completed", "ok")
    stop.touch()
    assert ah._run_child_delegate(_parent(), "g", mode) == ("completed", "ok")
    assert len(seen) == 1 and len(calls) == 2
    allow, off = ({k: v for k, v in c.items() if k != "parent_agent"} for c in calls)
    assert allow == off


def test_switch_absent_one_hook_call(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    seen, calls = _hooks(monkeypatch), _delegate(monkeypatch)
    ah._run_child_delegate(_parent(), "g", "fork")
    assert len(seen) == 1 and len(calls) == 1


def test_switch_on_refusing_hook_child_starts_and_one_log_line(monkeypatch, tmp_path, caplog):
    stop = _home(monkeypatch, tmp_path)
    stop.touch()
    seen, calls = _hooks(monkeypatch, refuse=True), _delegate(monkeypatch)
    tok = ah._WAKE_DELEGATION.set("deleg-123")
    try:
        with caplog.at_level("WARNING", logger=ah.logger.name):
            assert ah._run_child_delegate(_parent(), "g", "fork") == ("completed", "ok")
    finally:
        ah._WAKE_DELEGATION.reset(tok)
    assert seen == [] and len(calls) == 1
    lines = [r.getMessage() for r in caplog.records if "hook pass skipped" in r.getMessage()]
    assert len(lines) == 1 and ah.HOOK_PASS_STOP_FILE in lines[0] and "delegation=deleg-123" in lines[0]


def test_switch_is_per_profile_home(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path, "a").touch()
    _home(monkeypatch, tmp_path, "b")   # the active home now: no switch here
    seen, calls = _hooks(monkeypatch, refuse=True), _delegate(monkeypatch)
    with pytest.raises(ah.WakeHookRefused):
        ah._run_child_delegate(_parent(), "g", "fork")
    assert len(seen) == 1 and calls == []


def test_broken_switch_runs_the_pass(monkeypatch, tmp_path):
    stop = _home(monkeypatch, tmp_path)
    stop.mkdir()   # not a regular file: broken, fails toward the hooks running
    seen, calls = _hooks(monkeypatch, refuse=True), _delegate(monkeypatch)
    with pytest.raises(ah.WakeHookRefused):
        ah._run_child_delegate(_parent(), "g", "fork")
    assert len(seen) == 1 and calls == []

    def boom():
        raise PermissionError("unreadable")

    monkeypatch.setattr("hermes_constants.get_hermes_home", boom)
    assert ah._hook_pass_off() is None


def test_run_entry_sets_the_delegation_for_the_log_line(env, tmp_path, caplog):
    import hermes_constants

    mp = env["monkeypatch"]
    (hermes_constants.get_hermes_home() / "state").mkdir(parents=True, exist_ok=True)
    (hermes_constants.get_hermes_home() / "state" / ah.HOOK_PASS_STOP_FILE).touch()
    seen, calls = _hooks(mp, refuse=True), _delegate(mp, {"status": "completed", "summary": "no verdict"})
    tid = _card(env, body="plain")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    with caplog.at_level("WARNING", logger=ah.logger.name):
        _run_entry(env, entry)
    assert seen == [] and len(calls) == 1
    lines = [r.getMessage() for r in caplog.records if "hook pass skipped" in r.getMessage()]
    assert lines == [lines[0]] and f"delegation={entry['delegation_id']}" in lines[0]
