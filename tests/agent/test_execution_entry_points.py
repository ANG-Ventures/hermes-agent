"""Every way of starting work says what it is (design note D3, slice D3-15).

Each entry point is run, not imitated: the process ones in a process of their own, stopped by a probe at the first call
after the grant is claimed.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent import delegation_context as dc
from agent import execution as ex

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PREDICATES = (dc.is_delegated_child_context, dc.owns_kanban_worker_authority, dc.is_dispatcher_owned_worker_context,
               dc.owned_kanban_task, dc.is_delegated_child_process_context, dc.explicit_board_intent_is_pinned)


@pytest.fixture
def clean(monkeypatch, tmp_path):
    for key in (*dc.KANBAN_ENV_KEYS, dc.DELEGATED_CHILD_ENV_MARKER, "HERMES_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ex, "_PROCESS", ex._UNKNOWN, raising=False)
    monkeypatch.setattr(ex, "_OWNER_PID", None, raising=False)
    monkeypatch.setattr(dc, "_LOGGED_MISMATCHES", set(), raising=False)
    return monkeypatch


@pytest.fixture
def worker(clean):
    """This process, booted as the worker of card t_1."""
    clean.setenv("HERMES_KANBAN_TASK", "t_1")
    clean.setenv(dc.KANBAN_OWNER_PID_ENV, dc.KANBAN_OWNER_PID_PENDING)
    dc.claim_kanban_worker_authority()
    ex.enter_process(ex.from_process_env())
    return clean


def _switch(mode: str) -> None:
    (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(f"records: {{executions: '{mode}'}}\n", encoding="utf-8")


def _answers() -> list:
    return [predicate() for predicate in _PREDICATES]


_REPORT = """
import json, os, subprocess, sys
def report(*_a, **_k):
    from agent.execution import current
    now = current()
    print("REPORT", json.dumps([now.kind, now.owns_card, now.task_id]), flush=True)
    if len(sys.argv) < 2 or sys.argv[1] != "nested":
        subprocess.run([sys.executable, "-c", "import sys; sys.argv = ['hermes', 'nested']\\n" + NESTED], check=True)
    os._exit(0)
"""
_CLI = "import hermes_cli.main\nreport()"


@pytest.mark.parametrize(("start", "kind"), [
    pytest.param(_CLI, "dispatched_worker", id="cli"),
    pytest.param("from hermes_cli import kanban_loop_stub as m, pinned_imports; m.loop_env = report\n"
                 "pinned_imports.pin_imports = lambda *_: None  # else it runs the last commit, not this tree\n"
                 "m.main()", "dispatched_worker", id="loop-stub"),
    pytest.param("from hermes_cli import kanban_native_worker as m; m.worker_command = report; m.run()",
                 "dispatched_worker", id="native"),
    pytest.param("import hermes_cli.main; from tools import delegation_unit_worker as m; m.read_unit = report; m.run()",
                 "delegation_unit", id="unit"),
])
def test_a_worker_process_owns_its_card_and_a_hermes_started_from_it_does_not(clean, start, kind):
    nested = f"NESTED = ''\n{_REPORT}\n{_CLI}"
    done = subprocess.run(
        [sys.executable, "-c", f"NESTED = {nested!r}\n{_REPORT}\nsys.argv = ['hermes']\n{start}"], cwd=_REPO_ROOT,
        env={**os.environ, "HERMES_KANBAN_TASK": "t_1", dc.KANBAN_OWNER_PID_ENV: dc.KANBAN_OWNER_PID_PENDING},
        capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    reports = [json.loads(line[7:]) for line in done.stdout.splitlines() if line.startswith("REPORT ")]
    assert reports == [[kind, True, "t_1"], ["nested", False, "t_1"]], done.stderr[-3000:]


def test_a_delegate_child_is_a_child_of_what_started_it(worker):
    parent = ex.current()
    with dc.delegated_child_context("s_child"):
        child = ex.current()
        with dc.delegated_child_context("s_grandchild"):
            grandchild = ex.current()
    assert (child.kind, child.parent_id, child.session_id, child.task_id, child.owns_card) == (
        "delegate_child", parent.execution_id, "s_child", "t_1", False)
    assert (grandchild.kind, grandchild.parent_id) == ("delegate_child", child.execution_id)
    assert ex.current() is parent and parent.owns_card


def test_a_cron_job_run_inside_a_worker_does_not_own_the_card(worker):
    from cron.scheduler import _CronRunScope

    scope = _CronRunScope({}, "job-1", "x")
    scope.enter("cron_job-1_now")
    job = ex.current()
    scope.exit()
    assert (job.kind, job.session_id, job.owns_card) == ("cron_job", "cron_job-1_now", False)
    assert job.parent_id == ex.current().execution_id and ex.current().owns_card


def test_a_gateway_turn_lasts_as_long_as_its_session_binding(clean):
    from gateway import session_context as sc

    ex.enter_process(ex.from_process_env())
    process = ex.current()
    tokens = sc.set_session_vars(session_key="k1", session_id="s_1")
    first = ex.current()
    assert (first.kind, first.session_id, first.parent_id, first.owns_card) == (
        "gateway_turn", "s_1", process.execution_id, False)

    def next_message():  # its task starts with a copy of the first turn's context
        sc.set_session_vars(session_key="k2", session_id="s_2")
        second = [e.session_id for e in ex.lineage()[1:]]
        sc.reset_session_vars()
        return second, ex.current()

    assert contextvars.copy_context().run(next_message) == (["s_2"], process)
    inner = sc.set_session_vars(session_key="k3", session_id="s_3")
    sc.restore_session_vars(inner)
    assert ex.current() is first
    sc.clear_session_vars(tokens)
    assert ex.current() is process


def test_a_worker_that_binds_the_chat_it_reports_to_keeps_its_card(worker):
    from gateway import session_context as sc

    tokens = sc.set_session_vars(session_key="k1", session_id="s_1")
    assert ex.current().owns_card
    sc.restore_session_vars(tokens)


def test_a_new_thread_is_still_the_process_and_a_copied_context_still_the_child(worker):
    seen = {}

    def look(name):
        seen[name] = (ex.current().kind, ex.current().owns_card)

    with dc.delegated_child_context("s_child"):
        threads = [threading.Thread(target=look, args=("bare",)),
                   threading.Thread(target=contextvars.copy_context().run, args=(look, "copied"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    assert seen == {"bare": ("dispatched_worker", True), "copied": ("delegate_child", False)}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("entered", ["process", "context"])
def test_a_forked_child_of_a_worker_owns_nothing(worker, entered):
    """Prism f09196ad711f: the child inherits the value, and a context copied before the fork, but not the pid."""
    _switch("on")
    parent = ex.current()
    if entered == "context":
        worker.setattr(ex, "_PROCESS", ex._UNKNOWN)
        ex.push(parent)
    copied = contextvars.copy_context()

    def look():
        now = ex.current()
        return [now.kind, now.owns_card, now.parent_id, any(e.owns_card for e in ex.lineage()),
                dc.owns_kanban_worker_authority(), dc.is_dispatcher_owned_worker_context(), dc.owned_kanban_task()]

    assert look()[3:] == [True, True, True, "t_1"]
    read, write = os.pipe()
    pid = os.fork()  # windows-footgun: ok — posix-only test
    if pid == 0:
        try:
            os.write(write, json.dumps([look(), copied.run(look)]).encode())
        finally:
            os._exit(0)
    os.close(write)
    os.waitpid(pid, 0)
    with os.fdopen(read, encoding="utf-8") as pipe:
        answers = json.loads(pipe.read())
    assert answers == [["nested", False, parent.execution_id, False, False, False, ""]] * 2
    assert look()[3:] == [True, True, True, "t_1"]


def _in_delegate(ask):
    with dc.delegated_child_context("s_child"):
        return ask()


def _in_cron(ask):
    with dc.non_dispatcher_owned_context():
        return ask()


def _in_turn(ask):
    from gateway import session_context as sc

    tokens = sc.set_session_vars(session_key="k", session_id="s")
    try:
        return ask()
    finally:
        sc.clear_session_vars(tokens)


def _in_thread(ask):
    out = []
    thread = threading.Thread(target=lambda: out.append(ask()))
    thread.start()
    thread.join(10)
    return out[0]


_PLACES = {
    "process": lambda ask: ask(), "delegate": _in_delegate, "cron": _in_cron, "turn": _in_turn, "thread": _in_thread,
    "cron in delegate": lambda ask: _in_delegate(lambda: _in_cron(ask)),
    "delegate in cron": lambda ask: _in_cron(lambda: _in_delegate(ask)),
    "delegate in turn": lambda ask: _in_turn(lambda: _in_delegate(ask)),
    "turn in delegate": lambda ask: _in_delegate(lambda: _in_turn(ask)),
}


@pytest.mark.parametrize("place", _PLACES)
@pytest.mark.parametrize("marker", [None, "/some/root"])
@pytest.mark.parametrize(("task", "owner"), [
    (None, None), ("t_1", None), ("t_1", "pending"), ("t_1", "claimed"), ("t_1", "1"), ("t_1", "junk")])
def test_both_answers_agree_in_every_case(clean, caplog, task, owner, marker, place):
    for key, value in (("HERMES_KANBAN_TASK", task), (dc.DELEGATED_CHILD_ENV_MARKER, marker),
                       (dc.KANBAN_OWNER_PID_ENV, str(os.getpid()) if owner == "claimed" else owner)):
        if value is not None:
            clean.setenv(key, value)
    ex.enter_process(ex.from_process_env())
    answers = {}
    for mode in ("off", "shadow", "on"):
        _switch(mode)
        answers[mode] = _PLACES[place](_answers)
    assert answers["off"] == answers["shadow"] == answers["on"]
    assert "record_mismatch" not in caplog.text


def test_shadow_logs_a_difference_once_per_caller_and_keeps_the_old_answer(clean, caplog):
    clean.setenv("HERMES_KANBAN_TASK", "t_1")  # and no entry point ran
    _switch("shadow")
    with caplog.at_level(logging.WARNING, logger=dc.__name__):
        assert [dc.owned_kanban_task() for _ in range(3)] == ["t_1"] * 3
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith("record_mismatch name=executions key=owned_kanban_task old='t_1' new='' kind=unknown")
    assert Path(__file__).name in line
    _switch("on")
    assert dc.owned_kanban_task() == ""


def test_the_switch_is_the_active_profiles_and_no_board_record(clean, tmp_path):
    from hermes_cli import record_switch
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    clean.setenv("HERMES_KANBAN_TASK", "t_1")
    _switch("on")
    assert "executions" not in record_switch.modes()
    assert dc.owned_kanban_task() == ""
    other = tmp_path / "profiles" / "other"
    other.mkdir(parents=True)
    token = set_hermes_home_override(other)
    try:
        assert dc.owned_kanban_task() == "t_1"
    finally:
        reset_hermes_home_override(token)


def test_a_process_that_may_not_read_the_profiles_config_does_not(clean):
    from agent import safe_worker_policy as policy

    clean.setenv("HERMES_KANBAN_TASK", "t_1")
    _switch("on")
    clean.setenv("HERMES_IGNORE_USER_CONFIG", "1")
    assert dc.owned_kanban_task() == "t_1"
    clean.delenv("HERMES_IGNORE_USER_CONFIG")
    for frozen, answer in (("{}", "t_1"), ('{"records": {"executions": "on"}}', "")):  # a managed worker's own copy
        clean.setattr(policy, "_policy", policy._SafeWorkerPolicy(os.getpid(), False, False, frozen))
        assert dc.owned_kanban_task() == answer
