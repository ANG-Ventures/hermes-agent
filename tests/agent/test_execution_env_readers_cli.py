"""The turn loop, the CLI and the worker's exit code ask ``execution.current()`` which card they run under, never the
process environment (design note D3, slice D3-17).

Each reader is called in the five places it can run in. The expected answers are those of the commit before the slice,
where each reader read ``HERMES_KANBAN_TASK`` itself.
"""
from __future__ import annotations

import ast
import importlib.util
import logging
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import delegation_context as dc
from agent import execution as ex
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_identity
from hermes_cli.kanban_db_connect import connect

_REPO = Path(__file__).resolve().parents[2]
_TASK = "HERMES_KANBAN_TASK"
_LISTED = {str(_REPO / name) for name in (
    "agent/activity_tracking.py", "agent/kanban_stop.py", "agent/kanban_turn_recovery.py", "agent/lsp/workspace.py",
    "agent/skill_utils.py", "agent/title_generator.py", "agent/transports/codex_app_server.py",
    "agent/turn_finalizer.py", "agent/turn_iteration_prep.py", "agent/turn_stop_gates.py", "cli.py",
    "cron/lifecycle_journal.py", "hermes_cli/cli_agent_setup_mixin.py", "hermes_cli/cli_single_query.py",
    "hermes_cli/goals/manager.py", "hermes_cli/kanban_identity.py", "hermes_cli/kanban_priority.py",
    "hermes_cli/kanban_work_obligations.py", "hermes_cli/kanban_worker_exit.py", "hermes_cli/kanban_worker_route.py",
    "hermes_cli/observability/shared_metrics_startup.py", "hermes_cli/plugins_context.py",
    "hermes_cli/quiet_single_query.py", "hermes_cli/single_query_steer.py",
    "plugins/kanban-home-cards/__init__.py", "agent/fork_ext/bridge_envelope.py", "gateway/session_context.py",
    "gateway/session_local_inventory.py", "hermes_cli/doctor_tools.py", "hermes_cli/kanban_branch_base.py",
    "hermes_cli/kanban_coordinator.py", "hermes_cli/kanban_survivor.py", "hermes_cli/kanban_worker_hosts.py",
    "hermes_cli/kanban_resume_guard.py", "hermes_cli/kanban_worker_policy.py")}
_PLACES = ("worker", "nested", "delegate", "cron", "chat")


class _Stop(BaseException):
    """Ends a reader at the first thing after its question."""


def _stop(*_a, **_k):
    raise _Stop


@pytest.fixture(scope="module")
def boards():
    """The first test's board and card, for the others to copy: a new board takes a second."""
    return {}


@pytest.fixture
def card(monkeypatch, boards):
    """A running card on a board of its own; nothing in the environment says so yet."""
    for key in (*dc.KANBAN_ENV_KEYS, dc.DELEGATED_CHILD_ENV_MARKER, "HERMES_KANBAN_DB", "HERMES_SESSION_ID",
                "_HERMES_GATEWAY", "HERMES_GATEWAY_SESSION", "KANBAN_WORKER_PLACEMENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ex, "_PROCESS", ex._UNKNOWN)
    path = kb.kanban_db_path()
    if not boards:
        kb.init_db()
        with closing(connect()) as conn:
            body = "look at https://example.com/a.png"
            boards["card"] = kb.claim_task(
                conn, kb.create_task(conn, title="x", body=body, assignee="default", goal_mode=True))
        with closing(sqlite3.connect(path)) as conn:
            boards["db"] = conn.serialize()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(boards["db"])
    return boards["card"]


def _run_in(place: str, card, monkeypatch, ask):
    """What *ask* answers in *place*: a worker, a Hermes it started, its delegate child, a cron job in it, or a chat."""
    if place != "chat":
        monkeypatch.setenv(_TASK, card.id)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(card.current_run_id))
        monkeypatch.setenv(dc.KANBAN_OWNER_PID_ENV, "1" if place == "nested" else str(os.getpid()))
    ex.enter_process(ex.from_process_env())
    if place == "delegate":
        with dc.delegated_child_context("s_child"):
            return ask()
    if place == "cron":
        with dc.non_dispatcher_owned_context():
            return ask()
    return ask()


def _events(card) -> list[str]:
    with closing(connect()) as conn:
        return [e.kind for e in kb.list_events(conn, card.id)]


def _status(card) -> str:
    with closing(connect()) as conn:
        return kb.get_task(conn, card.id).status


def _logged(caplog, logger: str, call) -> str:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=logger):
        call()
    return caplog.text


# ── The readers: each takes the rig and answers what it decided ─────────────

def _heartbeat(rig):
    from agent.activity_tracking import ActivityTrackingMixin
    from tools import kanban_tools

    beats = []
    rig.mp.setattr(kanban_tools, "heartbeat_current_worker_from_env", lambda **_k: beats.append(1))
    rig.mp.setattr(kanban_tools, "inject_new_comments_from_env", lambda _agent: None)
    ActivityTrackingMixin()._touch_activity("x")
    return bool(beats)


def _stop_nudge(rig):
    from agent.kanban_stop import build_kanban_stop_nudge

    return f"`{rig.card.id}`" in (build_kanban_stop_nudge(messages=[]) or "")


def _stop_nudge_without_tools(rig):
    from agent.kanban_stop import build_kanban_stop_nudge

    return rig.card.id in _logged(rig.caplog, "agent.kanban_stop", lambda: build_kanban_stop_nudge(tools=[]))


def _stop_gate(rig):
    from agent import turn_finite_completions, turn_stop_gates as gates

    for name in ("_late_lsp_verdicts", "_verify_on_stop_nudge", "_pre_verify_nudge"):
        rig.mp.setattr(gates, name, lambda *_a: None)
    rig.mp.setattr(turn_finite_completions, "finite_completion_note", lambda *_a: None)
    agent = SimpleNamespace(tools=None, _flush_messages_to_session_db=lambda *_a: None,
                            _interim_content_was_streamed=lambda _t: False, _emit_diagnostic_status=lambda _t: None)
    verdicts = []
    log = _logged(rig.caplog, "agent.conversation_loop", lambda: verdicts.append(gates.apply_stop_gates(
        agent, {"role": "assistant", "content": "bye"}, final_response="bye", messages=[], conversation_history=[],
        pending_verification_response=None, pending_verification_response_previewed=False)))
    return verdicts[0].continue_turn and f"task={rig.card.id}" in log


def _recovery_card(rig):
    from agent.kanban_turn_recovery import kanban_task_id

    return kanban_task_id() == rig.card.id


def _trusts_the_launch_dir(rig):
    from agent.lsp import workspace

    rig.mp.setattr(workspace, "find_git_worktree", lambda _path: "/some/repo")
    return bool(workspace.operator_workspace_roots())


def _kanban_skills(rig):
    from agent import skill_utils
    from tools import kanban_tools

    rig.mp.setattr(kanban_tools, "_profile_has_kanban_toolset", lambda: False)
    return skill_utils._detect_kanban()


def _session_title(rig):
    from agent.title_generator import _kanban_task_title

    return _kanban_task_title() == "x"


def _codex_may_write_the_board(rig):
    from agent.transports import codex_app_server as codex

    seen = []

    def popen(cmd, **_k):
        seen.extend(cmd)
        raise _Stop

    rig.mp.setattr(codex.subprocess, "Popen", popen)
    with pytest.raises(_Stop):
        codex.CodexAppServerClient()
    return 'sandbox_mode="workspace-write"' in seen


def _spent_budget_fails_the_card(rig):
    from agent import turn_finalizer

    failed = []
    rig.mp.setattr(turn_finalizer, "_record_kanban_budget_exhausted", lambda task_id, *_a: failed.append(task_id))
    turn_finalizer._resolve_budget_fallback(
        SimpleNamespace(max_iterations=1, iteration_budget=SimpleNamespace(remaining=0)), final_response="x",
        api_call_count=1, interrupted=False, failed=False, messages=[], _turn_exit_reason="x",
        _pending_verification_response=None, _pending_verification_response_previewed=False, logger=logging.getLogger())
    return failed == [rig.card.id]


def _budget_warning(rig):
    from agent.turn_iteration_prep import _maybe_inject_iteration_budget_warning

    agent = SimpleNamespace(valid_tool_names=("kanban_complete",), iteration_budget=SimpleNamespace(max_total=10, used=9))
    return _maybe_inject_iteration_budget_warning(agent, [{"role": "tool", "content": "x"}])


def _goal_loop_run(rig):
    import cli

    return cli._goal_loop_run_id(rig.card.id) == rig.card.current_run_id


def _goal_loop(rig):
    from hermes_cli import goals
    from hermes_cli.cli_single_query import _run_kanban_goal_loop_q

    ran = []
    rig.mp.setattr(goals, "run_kanban_goal_loop", lambda **kwargs: ran.append(kwargs["task_id"]))
    _run_kanban_goal_loop_q(SimpleNamespace(), "x")
    return ran == [rig.card.id]


def _preload_skills_at_once(rig):
    import cli

    started = []
    rig.mp.setattr(cli, "HermesCLI", lambda **_k: SimpleNamespace(
        session_id="s", system_prompt="", start_preloaded_skills=lambda: started.append(1), show_banner=lambda: None,
        show_tools=lambda: None))
    with pytest.raises(SystemExit):
        cli.main(skills="some-skill", list_tools=True)
    return bool(started)


def _journal_names_the_card(rig):
    from cron.lifecycle_journal import caller_attribution

    return f"card {rig.card.id}" in caller_attribution()


def _own_turn(rig):
    from hermes_cli.cli_agent_setup_mixin import kanban_worker_in_process

    return kanban_worker_in_process()


def _exit_trailer_of_a_turn(rig):
    from hermes_cli.cli_single_query import _raise_worker_exit

    with pytest.raises(SystemExit):
        _raise_worker_exit(None, {"final_response": "x"}, 0)
    return "[kanban-worker-exit] rc=0" in rig.capsys.readouterr().err


def _exit_trailer(rig):
    from hermes_cli.quiet_single_query import exit_single_query

    with pytest.raises(SystemExit):
        exit_single_query(3)
    return "[kanban-worker-exit] rc=3" in rig.capsys.readouterr().err


def _images_of_the_card(rig):
    from hermes_cli.cli_single_query import _collect_kanban_task_images

    return _collect_kanban_task_images([]) == ["https://example.com/a.png"]


def _sigterm_ends_the_process(rig):
    import cli
    from hermes_cli import cli_single_query as sq

    handlers, joined = {}, []
    rig.mp.setattr(signal, "signal", handlers.__setitem__)
    rig.mp.setattr(signal, "alarm", lambda _s: None, raising=False)
    rig.mp.setattr(cli, "_arm_exit_watchdog_on_shutdown_signal", lambda: None)
    rig.mp.setattr(cli, "_interrupt_agent_for_signal", lambda *_a: None)
    rig.mp.setattr(cli, "_finalize_signaled_kanban_worker", lambda *_a, **_k: None)
    rig.mp.setattr(cli, "_flush_logging_and_stdio", lambda: None)
    rig.mp.setattr(sq, "_start_abandoned_turn_record",
                   lambda *_a: SimpleNamespace(join=lambda timeout=None: joined.append("before" if not exited else "after")))
    exited = []

    def leave(_code):
        exited.append(1)
        raise _Stop

    rig.mp.setattr(os, "_exit", leave)
    sq._install_single_query_signal_handlers(SimpleNamespace(agent=None))
    with pytest.raises((_Stop, KeyboardInterrupt)):
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    return bool(exited)


def _registers_as_the_worker(rig):
    from hermes_cli import cli_single_query as sq
    from tools import kanban_tools

    asked = []
    rig.mp.setattr(kanban_tools, "register_current_worker_from_env", lambda: asked.append(1))
    with pytest.raises((_Stop, SystemExit)):
        sq._run_single_query_mode(SimpleNamespace(_claim_active_session=_stop), "x", None, True, True)
    return bool(asked)


def _judge_fault_refuses_the_handoff(rig):
    from hermes_cli.goals.manager import kanban_handoff_rejection

    def judge(**_k):
        raise RuntimeError("no judge")

    return "handoff refused" in (kanban_handoff_rejection(
        rig.card, "done", task_id=rig.card.id, worker_run_id_for=lambda _t: None, judge_available=lambda: True,
        judge=judge) or "")


def _chat_identity(rig):
    from hermes_cli.kanban_identity import resolve_kanban_worker_chat_identity

    return resolve_kanban_worker_chat_identity()[0] == rig.card.id


def _comment_names_the_run(rig):
    from hermes_cli.kanban_identity import resolve_comment_provenance

    return resolve_comment_provenance(rig.card.id)[0] == rig.card.current_run_id


def _asap_refused_at_once(rig):
    from hermes_cli import kanban_priority

    rig.mp.setattr(kanban_priority, "_refuse_worker_ancestry", _stop)  # the next check
    try:
        kanban_priority.set_asap(None, rig.card.id, True)
    except PermissionError:
        return True
    except _Stop:
        return False
    raise AssertionError("no check refused")


def _own_obligation(rig):
    from hermes_cli import kanban_work_obligations as kwo

    rig.mp.setattr(kwo, "current_actor", lambda: None)
    rig.mp.setattr(kwo, "operator_refusal", lambda _actor: "not an operator")
    rig.mp.setattr(kwo, "get", lambda *_a: SimpleNamespace(id=1, task_id=rig.card.id, to_dict=lambda _t: {}))
    rig.mp.setattr(kwo, "progress", lambda *_a, **_k: SimpleNamespace(to_dict=lambda _t: {}))
    return kwo._dispatch(None, "progress", SimpleNamespace(obligation_id=1, line=["x"]), 0, None) == kwo.RC_OK


def _parks_the_card(rig):
    from hermes_cli.kanban_worker_exit import _park_needs_input

    try:
        parked = _park_needs_input("x")
    except PermissionError:  # it asked the board, which takes no write from a delegate child
        parked = "refused"
    assert (parked is True) == (_status(rig.card) == "blocked")
    return parked


def _refusal_parks_the_card(rig):
    from hermes_cli.kanban_worker_exit import block_on_safeguard_refusal

    block_on_safeguard_refusal({"failed": True, "error_code": "safeguard_refusal", "error": "x"})
    return _status(rig.card) == "blocked"


def _quota_wall_is_retried(rig):
    from hermes_cli.kanban_worker_exit import WorkerExit

    return WorkerExit({"failed": True, "failure_reason": "rate_limit"}).code == kb.KANBAN_RATE_LIMIT_EXIT_CODE


def _traceback_in_the_worker_log(rig):
    from hermes_cli.kanban_worker_exit import WorkerExit

    assert WorkerExit({"failed": True, "error_traceback": "Traceback: boom"}).code == 1
    return "Traceback: boom" in rig.capsys.readouterr().err


def _substitution_on_the_board(rig):
    from hermes_cli import kanban_worker_route as route

    log = _logged(rig.caplog, route.__name__, lambda: route.record_worker_route_substitution(
        stage="auth", from_provider="a", from_model="m", to_provider="b", to_model="m"))
    return f"task={rig.card.id}" in log, route.WORKER_ROUTE_SUBSTITUTED_EVENT in _events(rig.card)


def _pin_refusal_on_the_board(rig):
    from hermes_cli import kanban_worker_route as route

    log = _logged(rig.caplog, route.__name__, lambda: route.record_worker_route_pin_refused(
        provider="a", model="m", reason=None, rate_limited=False))
    return f"task={rig.card.id}" in log, route.WORKER_ROUTE_PIN_REFUSED_EVENT in _events(rig.card)


def _card_pin(rig):
    from hermes_cli import kanban_worker_route as route

    rig.mp.setattr(route, "_card_pin_cache", {})
    rig.mp.setenv(route.CLAIMED_CARD_PIN_ENV, '{"model": "m", "provider": "a"}')
    return route.card_pinned_route() == ("m", "a")


def _flagship_asked_for_the_card(rig):
    from hermes_cli import config, kanban_worker_route as route, model_policy

    asked = []
    rig.mp.setattr(config, "read_host_root_config", lambda: {"x": 1})
    rig.mp.setattr(model_policy, "is_firepower_model", lambda *_a: True)
    rig.mp.setattr(kb, "_card_flagship_authorized", lambda _conn, task_id: asked.append(task_id))
    assert route._fallback_flagship_unauthorized("m")
    return asked == [rig.card.id]


def _pinned_failure_names_the_card(rig, error=""):
    from hermes_cli import kanban_worker_route as route

    agent = SimpleNamespace(_kanban_pin_refused_failover={"provider": "a"})
    log = _logged(rig.caplog, route.__name__, lambda: route.apply_pin_refusal_to_result(
        agent, {"failed": True, "failure_retryable": True, "failure_reason": "x", "error": error}))
    assert "PHASE=kanban_worker_pin" in log
    return f"task={rig.card.id}" in log


def _rejected_pin_names_the_card(rig):
    from hermes_cli import kanban_worker_exit

    rig.mp.setattr(kanban_worker_exit, "provider_rejected_status", lambda _error: 404)
    return _pinned_failure_names_the_card(rig, "HTTP 404")


def _live_route_unsupported_on_the_board(rig):
    from hermes_cli import kanban_worker_route as route

    retried = []
    rig.mp.setattr(route, "_bound_live_agent", lambda _agent: True)
    rig.mp.setattr(route, "_start_marker_retry", lambda *_a: retried.append(1))
    route.mark_live_route_unsupported(None, reason="x")
    return "refused" if retried else kb.ROUTE_LIVE_UNSUPPORTED_EVENT in _events(rig.card)


def _looks_for_a_live_route(rig):
    from hermes_cli import kanban_worker_route as route

    looked = []
    rig.mp.setattr(route, "_bound_live_agent", lambda _agent: True)
    rig.mp.setattr(route, "card_pinned_route", lambda: looked.append(1))
    assert route.apply_pending_live_route(None, iteration=1, active_system_prompt="p") == "p"
    return bool(looked)


def _startup_is_measured(rig):
    from hermes_cli.observability import shared_metrics_startup as startup

    ready = []
    rig.mp.setattr(startup, "record_process_ready", ready.append)
    startup.record_cli_one_shot_ready()
    return ready == ["cli"]


def _process_role(rig):
    from hermes_cli import plugins

    return plugins.PluginContext(plugins.PluginManifest(name="x"), plugins.PluginManager()).process_role()


def _steer_turns(rig):
    from hermes_cli.single_query_steer import may_run_steer_turns

    return may_run_steer_turns({"final_response": "x"})


def _no_home_cards(rig):
    from hermes_cli import plugins

    spec = importlib.util.spec_from_file_location("home_cards_env_readers", _REPO / "plugins/kanban-home-cards/__init__.py")
    home_cards = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(home_cards)
    home_cards.register(plugins.PluginContext(plugins.PluginManifest(name="kanban-home-cards"), plugins.PluginManager()))
    return home_cards._excluded("cli")


def _detached_work_reaches_the_session(rig):
    from gateway.session_context import async_delivery_supported

    return async_delivery_supported()


def _inventory_of_a_worker(rig):
    from gateway import session_local_inventory as inventory

    for part in ("_policy_inventory_key", "_agent_inventory_key", "_config_file_fingerprint", "_mcp_runtime_signature"):
        rig.mp.setattr(inventory, part, lambda *_a: None)
    return any(part is True for part in inventory._inventory_cache_key(None, None, None, "/"))


def _bridge_purpose(rig):
    from agent.fork_ext.bridge_envelope import _purpose

    return _purpose(SimpleNamespace(), "main") == "kanban"


def _doctor_excuses_the_kanban_tools(rig):
    from hermes_cli.doctor_tools import _is_kanban_worker_env_gate

    return _is_kanban_worker_env_gate({"name": "kanban", "tools": ["kanban_show"]})


def _doctor_explains_the_kanban_tools(rig):
    from hermes_cli.doctor_tools import _doctor_tool_availability_detail

    return bool(_doctor_tool_availability_detail("kanban"))


def _write_is_forwarded(rig):
    from hermes_cli import kanban_coordinator as kco

    return not kco._not_forwarded(kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd="hermes", epoch=1), reads=False)


def _shows_the_override(rig):
    from hermes_cli.kanban_survivor import SurvivorUnavailable, render_override_hint

    rig.mp.delenv("HERMES_KANBAN_RUN_ID", raising=False)  # it hides the hint too, by itself
    refusal = SurvivorUnavailable("x")
    refusal.override_hint = "the way round"
    return "the way round" in render_override_hint(refusal)


def _failed_placement_on_the_run(rig):
    from hermes_cli import kanban_worker_hosts as hosts

    hosts._record_reapply_failure(3)
    with closing(connect()) as conn:
        return (kb.latest_run(conn, rig.card.id).metadata or {}).get(hosts.REAPPLY_FAILED_KEY) == 3


def _base_check_reads_the_card(rig):
    import argparse

    from hermes_cli.kanban_branch_base import add_arguments

    parser = argparse.ArgumentParser()
    add_arguments(parser)
    return parser.parse_args([]).task == rig.card.id


def _resumes_a_worker_transcript(rig):
    from hermes_cli.kanban_resume_guard import kanban_resume_refusal

    return kanban_resume_refusal(SimpleNamespace(is_kanban_owned_session=lambda _s: True), "s_worker") is None


def _created_card_parks(rig):
    from hermes_cli import kanban_worker_policy as policy

    rig.mp.setattr(policy, "_load_config", dict)
    parked = policy.resolve_park_status(initial_status="running") == "triage"
    payloads = (policy.park_event_payload("triage"), policy.ruled_mint_event_payload({}))
    assert {payload["worker_task_id"] for payload in payloads} == {rig.card.id if parked else None}
    return parked


def _placeholder_assignee_is_remapped(rig):
    from hermes_cli import kanban_worker_policy as policy

    rig.mp.setattr(policy, "_load_config", lambda: {"kanban": {"default_assignee": "daedalus"}})
    named = [policy.resolve_worker_assignee("default", parent_lane=lane) for lane in (None, "argus")]
    remapped = [assignee for assignee, _payload, _error in named] == ["daedalus", "argus"]
    assert [(payload or {}).get("worker_task_id") for _a, payload, _e in named] == [rig.card.id if remapped else None] * 2
    return remapped


def _sibling_of_its_own_ruled_mint(rig):
    from hermes_cli import kanban_worker_policy as policy

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("CREATE TABLE tasks (id, status, assignee); CREATE TABLE task_comments (id, task_id, author);"
                           "CREATE TABLE task_events (id, task_id, kind, payload); INSERT INTO tasks VALUES ('t_p', 'todo', 'x')")
        conn.execute("INSERT INTO task_events VALUES (1, 't_p', ?, ?)",
                     (policy.RULED_MINT_EVENT, f'{{"worker_task_id": "{rig.card.id}"}}'))
        return policy.find_ruled_parent(conn, ["t_p"]) is not None


_OWNER = (True, False, False, False, False)  # what only the worker itself does
_BELOW = (True, True, True, True, False)  # what everything that runs under a card does
_NOT_BELOW = (False, False, False, False, True)
_PROCESS = (True, False, True, True, False)  # the worker's process, whatever runs in it
_NO_CHILD = (True, False, False, True, False)  # the same, but the board takes no write from a delegate child
_LOGGED_AND_RECORDED = ((True, True), (True, False), (True, False), (True, True), (False, False))
_ANSWERS = {
    _heartbeat: _BELOW,
    _stop_nudge: _OWNER,
    _stop_nudge_without_tools: _OWNER,
    _stop_gate: _OWNER,
    _recovery_card: _BELOW,
    _trusts_the_launch_dir: _NOT_BELOW,
    _kanban_skills: _OWNER,
    _session_title: _OWNER,
    _codex_may_write_the_board: _OWNER,
    _spent_budget_fails_the_card: _OWNER,
    _budget_warning: _OWNER,
    _goal_loop_run: _BELOW,
    _goal_loop: _BELOW,
    _preload_skills_at_once: _NOT_BELOW,
    _journal_names_the_card: _BELOW,
    _own_turn: _BELOW,
    _exit_trailer_of_a_turn: _BELOW,
    _exit_trailer: _BELOW,
    _images_of_the_card: _BELOW,
    _sigterm_ends_the_process: _BELOW,
    _registers_as_the_worker: _BELOW,
    _judge_fault_refuses_the_handoff: _BELOW,
    _chat_identity: _BELOW,
    _comment_names_the_run: _OWNER,
    _asap_refused_at_once: _BELOW,
    _own_obligation: _OWNER,
    _parks_the_card: (True, False, "refused", True, False),
    _refusal_parks_the_card: _NO_CHILD,
    _quota_wall_is_retried: _PROCESS,
    _traceback_in_the_worker_log: _BELOW,
    _substitution_on_the_board: _LOGGED_AND_RECORDED,
    _pin_refusal_on_the_board: _LOGGED_AND_RECORDED,
    _card_pin: _PROCESS,
    _flagship_asked_for_the_card: _BELOW,
    _pinned_failure_names_the_card: _BELOW,
    _rejected_pin_names_the_card: _BELOW,
    _live_route_unsupported_on_the_board: (True, False, "refused", True, False),
    _looks_for_a_live_route: _PROCESS,
    _startup_is_measured: _NOT_BELOW,
    _process_role: ("worker", "worker", "worker", "worker", "cli"),
    _steer_turns: _NOT_BELOW,
    _no_home_cards: ("kanban-worker", "kanban-worker", "kanban-worker", "kanban-worker", None),
    _detached_work_reaches_the_session: _NOT_BELOW,
    _inventory_of_a_worker: _BELOW,
    _bridge_purpose: _BELOW,
    _doctor_excuses_the_kanban_tools: _NOT_BELOW,
    _doctor_explains_the_kanban_tools: _NOT_BELOW,
    _write_is_forwarded: _NOT_BELOW,
    _shows_the_override: _NOT_BELOW,
    _failed_placement_on_the_run: (True, True, False, True, False),  # the board takes no write from a delegate child
    _base_check_reads_the_card: _BELOW,
    _resumes_a_worker_transcript: _OWNER,  # was _BELOW: a card without its grant let a TUI resume a worker (t_3fbd5608)
    _created_card_parks: _BELOW,
    _placeholder_assignee_is_remapped: _BELOW,
    _sibling_of_its_own_ruled_mint: _BELOW,
}


@pytest.fixture
def rig(card, monkeypatch, caplog, capsys):
    return SimpleNamespace(card=card, mp=monkeypatch, caplog=caplog, capsys=capsys)


@pytest.mark.parametrize("place", _PLACES)
@pytest.mark.parametrize("reader", _ANSWERS, ids=lambda reader: reader.__name__.strip("_"))
def test_a_reader_answers_as_it_did_before(rig, reader, place):
    assert _run_in(place, rig.card, rig.mp, lambda: reader(rig)) == _ANSWERS[reader][_PLACES.index(place)]


# Codex's tools server acts for the worker, so its start command carries the worker's variables. Not listed here because
# it is no question about this process: ``kanban_work_obligations.current_actor``, which refuses on any worker variable,
# also in a script that entered no execution. Nor is the blackbox plugin: it asks only the ownership predicate, and
# its own tests/plugins folder (test_placement_host.py) asks that in these five places.
_HANDED_ON = {_codex_may_write_the_board: ["codex_app_server.py:__init__ in", "codex_app_server.py:__init__[]"]}


class _WatchedEnviron(dict):
    """``os.environ`` that notes which of the listed files asks it for the task variable."""

    def __init__(self, real):
        super().__init__(real)
        self.readers: list[str] = []

    def _note(self, key, how=""):
        frame = sys._getframe(2)
        if key == _TASK and frame.f_code.co_filename == os.getenv.__code__.co_filename:
            frame = frame.f_back
        if key == _TASK and frame.f_code.co_filename in _LISTED:
            self.readers.append(f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}{how}")

    def get(self, key, default=None):
        self._note(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._note(key, "[]")
        return super().__getitem__(key)

    def __contains__(self, key):
        self._note(key, " in")
        return super().__contains__(key)

    def copy(self):
        return dict(self)


@pytest.mark.parametrize("reader", _ANSWERS, ids=lambda reader: reader.__name__.strip("_"))
def test_no_listed_file_reads_the_task_variable(rig, reader):
    watched = []

    def ask():
        environ = _WatchedEnviron(os.environ)
        watched.append(environ)
        with rig.mp.context() as mp:
            mp.setattr(os, "environ", environ)
            reader(rig)

    _run_in("worker", rig.card, rig.mp, ask)
    assert watched[0].readers == _HANDED_ON.get(reader, [])


# Every other place under agent, cli.py, cron, gateway, hermes_cli and plugins that names the task variable, itself or
# through a constant that holds it. A new one asks ``execution.current()``, or comes in here with its reason.
_BOOT = "an entry point (D3-15), reading what it was started with"
_STARTS = "what a child process is started with, or not"
_OTHER = "another process's variables, not this one's"
_LATER = "left out by D3-17; no slice of the design note names it yet"
_MAY_NAME_IT = {
    "agent/execution.py": ("the one reader", {"from_process_env"}),
    "agent/delegation_context.py": (
        "the predicates' old answers, until records.executions is on everywhere; and " + _STARTS,
        {"_env_grant_is_ours", "explicit_board_intent_is_pinned", "given_with_the_card",
         "owned_kanban_task",
         "delegated_child_subprocess_env", "scrub_kanban_env"}),
    "agent/transports/codex_app_server.py": (_STARTS, {"CodexAppServerClient.__init__"}),
    "agent/turn_lineage.py": ("the lineage tag guards against a nested process: it stays", {"<module>", "_carries_marker"}),
    "gateway/kanban_boomerang_yes.py": (_STARTS, {"_default_stamp"}),
    "gateway/kanban_wake_pool.py": (_STARTS, {"_env"}),
    "gateway/kanban_wake_wide.py": (_STARTS, {"_closer_script"}),
    "gateway/session_kanban.py": ("sets it for the managed worker, which enters right after", {"bind_worker_context"}),
    "hermes_cli/gateway_runtime_start.py": (_STARTS, {"<module>", "spawn_unmanaged_gateway"}),
    "hermes_cli/kanban.py": (_LATER, {
        "_agent_resume_refusal", "_cmd_create", "_cmd_link", "_cmd_unblock", "_non_owner_lifecycle_refusal",
        "_worker_run_id_for"}),
    "hermes_cli/kanban_coordinator.py": ("drops it, then enters again as the caller", {"_as_caller"}),
    "hermes_cli/kanban_db.py": (_LATER + "; and " + _OTHER, {
        "_caller_holds_grant_for", "_caller_inside_task_worker", "_env_names_run", "_minted_by",
        "_resolve_birth_session", "classify_create_origin", "sweep_terminal_workspace_orphans"}),
    "hermes_cli/kanban_db_dispatch.py": (_STARTS, {"_default_spawn"}),
    "hermes_cli/kanban_dispatcher_gone.py": (_OTHER, {"_Table.read"}),
    "hermes_cli/kanban_identity.py": (_OTHER, {"resolve_comment_provenance", "resolve_kanban_worker_chat_identity"}),
    "hermes_cli/kanban_loop_stub.py": (_BOOT + "; and " + _STARTS, {"<module>", "Stub.__init__", "loop_env"}),
    "hermes_cli/kanban_native_worker.py": (_BOOT, {"_keep_message", "run"}),
    "hermes_cli/kanban_proc_bounds.py": (_OTHER, {"census_worker_trees"}),
    "hermes_cli/kanban_work_obligations.py": (
        "refuses on any worker variable, also in a script that entered no execution", {"<module>", "current_actor"}),
    "hermes_cli/kanban_worker_client.py": (_BOOT, {"_submit"}),
    "hermes_cli/main.py": (_BOOT, {"_chat_runs_at_gateway", "_set_process_title"}),
    "hermes_constants.py": ("the list of a card's variables, which no .env may set", {"<module>"}),
}


def _names_it(texts: dict[str, str]) -> dict[str, set[str]]:
    """File -> the functions that name the task variable, or a module constant whose value holds it."""
    trees = {name: ast.parse(text) for name, text in texts.items() if _TASK in text}
    constants = {
        target.id for tree in trees.values() for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value
        and any(isinstance(part, ast.Constant) and part.value == _TASK for part in ast.walk(node.value))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target]) if isinstance(target, ast.Name)}
    found: dict[str, set[str]] = {}

    def walk(node: ast.AST, name: str, where: str, held: set[str]) -> None:
        for part in ast.iter_child_nodes(node):
            if (isinstance(part, ast.Constant) and part.value == _TASK
                    or getattr(part, "id", None) in held or getattr(part, "attr", None) in held):
                found.setdefault(name, set()).add(where or "<module>")
            scope = isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            walk(part, name, f"{where}.{part.name}".lstrip(".") if scope else where, held)

    for name, text in texts.items():
        if name in trees or any(constant in text for constant in constants):
            tree = trees.get(name) or ast.parse(text)
            renamed = {part.asname for part in ast.walk(tree)
                       if isinstance(part, ast.alias) and part.asname and part.name in constants}
            walk(tree, name, "", constants | renamed)
    return found


def test_only_the_named_places_name_the_task_variable():
    files = [_REPO / "cli.py", _REPO / "hermes_constants.py", *(path for root in ("agent", "cron", "gateway", "hermes_cli", "plugins")
                                 for path in (_REPO / root).rglob("*.py"))]
    texts = {path.relative_to(_REPO).as_posix(): path.read_text(encoding="utf-8") for path in files}
    assert _names_it(texts) == {name: places for name, (_reason, places) in _MAY_NAME_IT.items()}


@pytest.mark.parametrize("reader", [
    "import os\ndef f(): return os.environ.get('HERMES_KANBAN_TASK')",
    "from os import getenv\nclass C:\n    async def f(self): return getenv('HERMES_KANBAN_TASK')",
    "from hermes_cli.x import MARK\ndef f(env): return MARK in env",
    "def f(env):\n    from hermes_cli.x import MARK as M\n    return M in env", "import x\ndef f(env): return env[x.KEYS[1]]"])
def test_a_new_reader_is_found(reader):
    marks = "MARK = 'HERMES_KANBAN_TASK'\nKEYS: tuple = ('A', 'HERMES_KANBAN_TASK')"
    [found] = _names_it({"hermes_cli/x.py": marks, "gateway/new.py": reader})["gateway/new.py"]
    assert found in ("f", "C.f")


def test_a_text_that_only_mentions_it_is_no_reader():
    assert _names_it({"a.py": "'Reads HERMES_KANBAN_TASK.'  # HERMES_KANBAN_TASK\nx = 'unset HERMES_KANBAN_TASK'"}) == {}


@pytest.mark.parametrize("guard", [_trusts_the_launch_dir, _asap_refused_at_once, _judge_fault_refuses_the_handoff,
                                   _detached_work_reaches_the_session, _write_is_forwarded, _shows_the_override,
                                   _base_check_reads_the_card, _bridge_purpose, _created_card_parks,
                                   _placeholder_assignee_is_remapped],
                         ids=lambda guard: guard.__name__.strip("_"))
def test_a_guard_refuses_a_process_that_entered_no_execution(rig, guard):
    """A script that imports our modules, under a worker: its variables still refuse it, also in a cron job it starts."""
    rig.mp.setenv(_TASK, rig.card.id)
    assert ex.current().kind == "unknown"
    refused = _ANSWERS[guard][_PLACES.index("nested")]
    assert guard(rig) == refused
    with dc.non_dispatcher_owned_context():
        assert ex.current().kind == "cron_job"
        assert guard(rig) == refused


def test_the_card_an_execution_names_outranks_the_variables(rig):
    with ex.enter(replace(ex.from_process_env(), kind="nested", task_id=rig.card.id)):
        assert ex.lineage()[0].kind == "unknown"
        assert kanban_identity.inherited_card() == rig.card.id
        rig.mp.setenv(_TASK, "t_other")
        assert kanban_identity.inherited_card() == rig.card.id


def test_a_described_environment_is_still_read(card):
    """The dashboard hands these two another process's environment: that one is not this process's execution."""
    from hermes_cli.kanban_identity import resolve_comment_provenance, resolve_kanban_worker_chat_identity

    described = {_TASK: "t_other", "HERMES_KANBAN_RUN_ID": "9"}
    assert resolve_kanban_worker_chat_identity(described)[0] == "t_other"
    assert resolve_comment_provenance("t_other", env=described)[0] == 9


_EXIT = """
import os, subprocess, sys
import hermes_cli.main
from agent.kanban_stop import build_kanban_stop_nudge
from hermes_cli.kanban_worker_exit import WorkerExit
def report():
    end = WorkerExit({"failed": True, "failure_reason": "rate_limit", "error": "429"})
    return [bool(build_kanban_stop_nudge(messages=[])), end.code]
seen = [report()]
if sys.argv[1:] == ["outer"]:
    from agent.delegation_context import delegated_child_context
    with delegated_child_context("s_child"):
        seen.append(report())
print("REPORT", seen, flush=True)
if sys.argv[1:] == ["outer"]:
    subprocess.run([sys.executable, "-c", os.environ["EXIT_SCRIPT"]], check=True)
"""


def test_only_the_dispatched_process_must_close_its_card(card):
    """Real processes: the worker boots, asks for itself and for a delegate child, then starts a nested Hermes."""
    env = {**os.environ, _TASK: card.id, "HERMES_KANBAN_RUN_ID": str(card.current_run_id), "EXIT_SCRIPT": _EXIT,
           dc.KANBAN_OWNER_PID_ENV: dc.KANBAN_OWNER_PID_PENDING}
    done = subprocess.run([sys.executable, "-c", _EXIT, "outer"], cwd=_REPO, env=env, capture_output=True, text=True,
                          encoding="utf-8", timeout=120, check=False)
    reports = [line[7:] for line in done.stdout.splitlines() if line.startswith("REPORT ")]
    assert reports == ["[[True, 75], [False, 75]]", "[[False, 1]]"], done.stderr[-3000:]
