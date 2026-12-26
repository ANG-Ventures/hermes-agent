"""A batch child starts when it is built, not when its last sibling is (t_0cfa34c0).

Child builds queue behind every other session's builds, so a call that started nothing until its last
child was built held 8 ready children for 32 minutes. Only the child build and run seams are doubles.
"""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import run_agent  # Bootstrap recovery before the per-test home-I/O guard.

from agent.subagents import background as ad
from agent.subagents.child_starter import ChildStarter
from approval import notify_lease
from gateway.session_context import restore_session_vars, set_session_vars
from terminal_backends.process_registry import process_registry
from tests.tools.test_delegate_apiserver_background import _drain_one, _fake_parent, _patch_delegate

GOALS = ["inspect the alpha module", "inspect the beta module", "inspect the gamma module"]


class _Rig:
    def __init__(self, monkeypatch, mode):
        builders = []
        for _ in GOALS:  # one distinct child double per task
            self.dt = _patch_delegate(monkeypatch)
            builders.append(self.dt._build_child_agent)
        self.running = [threading.Event() for _ in GOALS]
        self.release = threading.Event()
        self.runs, self.stopped, self.children = [], [], []
        self.early = None  # was child 0 running while the last child was still being built?
        self.fail_last = None
        self.early_wait = 10

        def build(*, task_index, **kw):
            if task_index == len(GOALS) - 1:
                self.early = self.running[0].wait(self.early_wait)
                if self.fail_last is not None:
                    raise self.fail_last
            child = builders[task_index](task_index=task_index, **kw)
            child._subagent_id = f"s{task_index}"
            child._inherit_mode = mode
            child._interrupt_requested = False
            child.hard_interrupt.side_effect = lambda *a, **k: self.stopped.append(task_index)
            child.interrupt.side_effect = lambda *a, **k: self.stopped.append(task_index)
            self.children.append(child)
            return child

        def run(task_index, goal, child=None, parent_agent=None, **kw):
            self.runs.append(task_index)
            self.running[task_index].set()
            assert self.release.wait(30)
            if task_index == 1:
                raise RuntimeError("beta broke")
            return {"task_index": task_index, "status": "completed", "summary": goal, "api_calls": 1,
                    "duration_seconds": 0.0}

        monkeypatch.setattr(self.dt, "_build_child_agent", build)
        monkeypatch.setattr(self.dt, "_run_single_child", run)

    def call(self, parent=None, **kw):
        return json.loads(self.dt.delegate_task(
            tasks=[{"goal": g} for g in GOALS], parent_agent=parent or _fake_parent(), **kw))


@pytest.fixture
def rig(monkeypatch):
    ad._reset_for_tests()
    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {"background_runtime": "kanban"})
    monkeypatch.setattr("tools.async_delegation_kanban.ineligible_reason", lambda **kw: "test")
    tokens, rigs = [], []

    def make(mode=None, platform="telegram", source=""):
        tokens.append(set_session_vars(platform=platform, source=source, chat_id="c", session_key="k",
                                       session_id="parent-test", async_delivery=True))
        rigs.append(_Rig(monkeypatch, mode))
        return rigs[-1]

    yield make
    for r in rigs:
        r.release.set()
    ad._reset_for_tests()
    for t in tokens:
        restore_session_vars(t)


def _assert_results(results):
    """Input order, each child run once, and a raising child reported as that task's error."""
    assert [r["task_index"] for r in results] == [0, 1, 2]
    assert [r["status"] for r in results] == ["completed", "error", "completed"]
    assert "beta broke" in results[1]["error"]


def test_foreground_first_child_runs_before_the_last_is_built(rig):
    r = rig()
    threading.Thread(target=lambda: (r.running[2].wait(30), r.release.set()), daemon=True).start()
    out = r.call()
    assert r.early, "no child ran until every child was built"
    _assert_results(out["results"])
    assert sorted(r.runs) == [0, 1, 2]


@pytest.mark.parametrize("mode, platform, source", [("fork", "telegram", ""), (None, "tui", "tui")])
def test_background_first_child_runs_before_the_last_is_built(rig, mode, platform, source):
    r = rig(mode, platform, source)
    out = r.call(background=True)
    assert r.early, "no child ran until every child was built"
    assert out["status"] == "dispatched", out
    # The run's durable record names the unit that reports it, as for a child started by the unit's runner.
    assert {c._delegation_unit_id for c in r.children} == {out["delegation_id"]}
    r.release.set()
    event = _drain_one(20)
    if event.get("task_failure_notice"):  # beta's failure, reported early when a sibling was still running
        assert [r["task_index"] for r in event["results"]] == [1]
        event = _drain_one(20)
    assert event["delegation_id"] == out["delegation_id"]
    _assert_results(event["results"])
    assert sorted(r.runs) == [0, 1, 2]
    assert process_registry.completion_queue.empty()


def test_a_batch_that_may_run_in_another_process_starts_nothing_early(rig):
    r = rig()
    r.early_wait = 0.5
    out = r.call(background=True)
    assert out["status"] == "dispatched", out
    assert r.early is False, "a kanban unit rebuilds its children: an early start would run them twice"


def test_a_failed_later_build_stops_the_started_children_and_says_so(rig):
    r = rig()
    r.fail_last = ValueError("owner refused this child")
    out = r.call()
    assert r.early
    assert out["error"] == "owner refused this child"
    assert "had started" in out["note"]
    assert set(r.stopped) == {0, 1}


def test_a_refused_dispatch_stops_the_started_children_and_says_so(rig, monkeypatch):
    r = rig("fork")
    monkeypatch.setattr(ad._store, "persist_dispatch", lambda **kw: (None, "registry_cap"))
    out = r.call(background=True)
    assert r.early
    assert (out["status"], out["reason"], out["started"]) == ("rejected", "registry_cap", True)
    assert ad.active_count() == 0
    assert "had started" in out["note"]
    assert set(r.stopped) == {0, 1, 2}


def test_a_resend_after_a_refused_dispatch_does_not_run_the_started_children_again(rig, monkeypatch):
    r = rig("fork")
    monkeypatch.setattr(ad, "dispatch_async_delegation_batch", lambda **kw: {
        "status": "rejected", "reason": "admission_failed", "error": "ledger unavailable"})
    parent = _fake_parent()
    parent.persistence = parent._session_db = None  # no lineage store: the session id is the receipt's owner
    first = r.call(parent, background=True, request_id="retry-1")
    assert (first["status"], first["reason"], first["started"]) == ("rejected", "admission_failed", True)
    assert r.running[0].is_set()
    built, ran = len(r.children), len(r.runs)
    again = r.call(parent, background=True, request_id="retry-1")
    assert again.get("replayed") is True, again
    assert (len(r.children), len(r.runs)) == (built, ran)


def test_an_interrupt_during_a_later_build_stops_the_started_children(rig):
    r = rig()
    r.fail_last = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        r.call()
    assert r.early
    assert set(r.stopped) == {0, 1}


EXIT = 86


# A batch whose process dies while its later children are still being built is reported (t_47022b50): the unit's
# ledger row must exist before the first child starts, because startup recovery reports only units that have a row.
def _die_mid_build():
    """Runs in its own process: exits hard while the last child is built and child 0 is running."""
    from gateway.session_context import set_session_vars

    patch = pytest.MonkeyPatch()
    patch.setattr("agent.subagents.config._load_config", lambda: {"background_runtime": "kanban"})
    set_session_vars(platform="telegram", chat_id="c", session_key="k", session_id="parent-test", async_delivery=True)
    r = _Rig(patch, "fork")
    build = r.dt._build_child_agent

    def build_or_die(*, task_index, **kw):
        if task_index == len(GOALS) - 1:
            os._exit(EXIT if r.running[0].wait(20) else 1)
        return build(task_index=task_index, **kw)

    patch.setattr(r.dt, "_build_child_agent", build_or_die)
    r.call(background=True)
    os._exit(2)


def test_a_batch_whose_process_dies_mid_build_is_reported_once():
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run(
        [sys.executable, "-c", "from tests.tools.test_delegate_start_when_built import _die_mid_build as d; d()"],
        cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == EXIT, done.stderr[-3000:]  # child 0 ran, the last child was never built

    assert ad.recover_abandoned_delegations() == 1, "no unit record: the started child's work is never reported"
    ad.restore_undelivered_completions(process_registry.completion_queue)
    event = process_registry.completion_queue.get_nowait()
    assert (event["session_key"], event["parent_session_id"]) == ("k", "sess")
    assert (event["status"], event["goals"], event["is_batch"]) == ("unknown", GOALS, True)
    assert process_registry.completion_queue.empty()
    assert ad.recover_abandoned_delegations() == 0


def test_a_failed_later_build_leaves_no_unit_to_report(rig):
    r = rig("fork")
    r.fail_last = ValueError("owner refused this child")
    out = r.call(background=True)
    assert r.early and "had started" in out["note"]
    assert ad.active_count() == 0, "the failed call still holds its pool slot"
    with ad._ledger_reader() as reader:
        assert not reader.coordination.list_inflight_delegations()


def test_a_session_stop_mid_build_reaches_the_started_children_and_starts_no_more(rig, monkeypatch):
    r = rig("fork")
    build = r.dt._build_child_agent

    def stop_then_build(*, task_index, **kw):
        if task_index == len(GOALS) - 1:
            assert r.running[0].wait(10) and r.running[1].wait(10)
            assert ad.interrupt_for_session(session_key="k") == 1
            assert set(r.stopped) == {0, 1}
        return build(task_index=task_index, **kw)

    monkeypatch.setattr(r.dt, "_build_child_agent", stop_then_build)
    out = r.call(background=True)
    assert (out["status"], out["reason"], out["started"]) == ("rejected", "stopped", True)
    assert sorted(r.runs) == [0, 1]
    assert ad.active_count() == 0


def test_a_stop_after_registration_starts_no_child(rig, monkeypatch):
    r = rig("fork")
    r.early_wait = 0.5
    acquire, leases = notify_lease.acquire, []

    def stop_then_acquire(key):  # the unit is registered, its first child not yet submitted
        assert ad.interrupt_for_session(session_key="k") == 1
        leases.append(acquire(key))
        return leases[-1]

    monkeypatch.setattr(notify_lease, "acquire", stop_then_acquire)
    out = r.call(background=True)
    assert (out["status"], out["reason"], out["started"]) == ("rejected", "stopped", False)
    assert r.runs == []
    assert [lease.active for lease in leases] == [False]
    assert ad.active_count() == 0


class _SubmitLock:
    """The starter's submit lock, which also tells when a stop came to it and whether the stop had to wait."""

    def __init__(self):
        self._lock = threading.Lock()
        self.stop_came = threading.Event()
        self.stop_waited = None

    def __enter__(self):
        free = self._lock.acquire(blocking=False)
        if threading.current_thread().name == "session-stop":
            self.stop_waited = not free
            self.stop_came.set()
        if not free:
            self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()


def test_a_stop_during_a_submission_waits_for_it_and_then_reaches_the_child(rig, monkeypatch):
    r = rig("fork")
    lock = _SubmitLock()
    stop = threading.Thread(target=ad.interrupt_for_session, kwargs={"session_key": "k"}, name="session-stop")
    init, submit, build = ChildStarter.__init__, ChildStarter.future, r.dt._build_child_agent
    stopped_before_submit = []

    def init_with_lock(self, *args, **kw):
        init(self, *args, **kw)
        self._submit_lock = lock

    def stop_while_submitting(self, i, task, child):
        if stop.ident is None:
            stop.start()
            lock.stop_came.wait(30)  # an ending session does ledger work first, which has no time limit here
            stopped_before_submit.extend(r.stopped)
        return submit(self, i, task, child)

    def build_last_after_the_stop(*, task_index, **kw):
        if task_index == len(GOALS) - 1:
            stop.join(30)
        return build(task_index=task_index, **kw)

    monkeypatch.setattr(ChildStarter, "__init__", init_with_lock)
    monkeypatch.setattr(ChildStarter, "future", stop_while_submitting)
    monkeypatch.setattr(r.dt, "_build_child_agent", build_last_after_the_stop)
    out = r.call(background=True)
    stop.join(30)  # a stop can also end the call before the last build, whose join then never runs
    assert not stop.is_alive(), "the stop did not finish"
    assert lock.stop_waited is True, "the stop did not wait for the submission"
    assert stopped_before_submit == []
    assert (out["status"], out["reason"], out["started"]) == ("rejected", "stopped", True)
    assert 0 in r.stopped
    assert ad.active_count() == 0


def test_a_session_closed_mid_build_still_refuses_the_unit(rig, monkeypatch):
    r = rig("fork")
    build = r.dt._build_child_agent

    def close_then_build(*, task_index, **kw):
        if task_index == len(GOALS) - 1:
            assert r.running[0].wait(10)
            ad.refuse_for_session("viewer", session_key="k")
        return build(task_index=task_index, **kw)

    monkeypatch.setattr(r.dt, "_build_child_agent", close_then_build)
    out = r.call(background=True)
    assert (out["status"], out["reason"], out["started"]) == ("rejected", "session_closed", True)
    assert set(r.stopped) == {0, 1, 2}
    assert ad.active_count() == 0


def test_a_full_pool_refuses_before_any_child_starts(rig, monkeypatch):
    r = rig("fork")
    r.early_wait = 0.5
    monkeypatch.setattr(ad, "preflight_admission", lambda **kw: None)
    monkeypatch.setattr(r.dt, "_get_max_async_children", lambda: 0)
    out = r.call(background=True)
    assert (out["status"], out["reason"], out["started"]) == ("rejected", "pool_capacity", False)
    assert r.runs == []
