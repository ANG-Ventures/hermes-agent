"""Tests for agent/deadline.py — the unified deadline layer (#85125).

Covers:
* clamp_timeout normalization (None / non-positive / oversized / NaN / junk)
* resolve_timeout precedence: config.yaml ``timeouts:`` > legacy env var > default
* run_bounded_sync: completion, exception propagation, timeout + on_timeout
* run_bounded_async: completion, exception propagation, timeout + abandonment
  of cancellation-shielded tasks, on_abandon cleanup
* kill_process_tree: descendants of a session-leader child die with it (POSIX)
* backward-compat contract of tool_executor._resolve_concurrent_tool_timeout
  after its migration onto resolve_timeout
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from agent import deadline
from agent.deadline import (
    MAX_SAFE_TIMEOUT_S,
    clamp_timeout,
    kill_process_tree,
    poll_until,
    resolve_timeout,
    run_bounded_async,
    run_bounded_sync,
)


# ---------------------------------------------------------------------------
# clamp_timeout
# ---------------------------------------------------------------------------


class TestClampTimeout:
    def test_none_stays_none(self):
        assert clamp_timeout(None) is None

    def test_zero_and_negative_mean_unbounded(self):
        assert clamp_timeout(0) is None
        assert clamp_timeout(-5) is None


    def test_oversized_value_clamped_to_platform_safe_max(self):
        # The #83220 class: >time_t deadlines crash Lock.acquire on macOS.
        assert clamp_timeout(10**18) == MAX_SAFE_TIMEOUT_S

    def test_clamped_value_safe_for_threading_primitives(self):
        # Regression proof for #83220: the clamped value itself must be
        # accepted by the exact primitive that used to overflow. Acquiring an
        # uncontended lock returns immediately regardless of timeout, so
        # passing the full clamped value is safe and actually exercises the
        # time_t conversion.
        big = clamp_timeout(float(10**15))
        assert big is not None
        lock = threading.Lock()
        assert lock.acquire(timeout=big)
        lock.release()

    def test_nan_and_junk_treated_as_unbounded(self):
        assert clamp_timeout(float("nan")) is None
        assert clamp_timeout("not-a-number") is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# poll_until
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_clock(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr("agent.deadline.time.monotonic", clock.monotonic)
    monkeypatch.setattr("agent.deadline.time.sleep", clock.sleep)
    return clock


class TestPollUntil:
    def test_returns_the_truthy_result_without_sleeping(self, fake_clock):
        assert poll_until(lambda: 4242, 10.0, 0.5) == 4242
        assert fake_clock.slept == []

    def test_gives_up_at_the_deadline_with_the_last_falsy_result(self, fake_clock):
        assert poll_until(lambda: False, 2.0, 0.5) is False
        assert sum(fake_clock.slept) == 2.0

    def test_condition_that_holds_when_the_deadline_arrives_counts(self, fake_clock):
        # Interval 3 against a 5 s budget: the second sleep is cut to 2 s, and the check made at
        # the deadline itself still sees the condition.
        assert poll_until(lambda: fake_clock.now >= 5.0, 5.0, 3.0) is True
        assert fake_clock.slept == [3.0, 2.0]

    def test_zero_timeout_is_one_check(self, fake_clock):
        calls = []
        assert poll_until(lambda: calls.append(1), 0.0, 1.0) is None
        assert calls == [1]
        assert fake_clock.slept == []


# ---------------------------------------------------------------------------
# resolve_timeout
# ---------------------------------------------------------------------------


class TestResolveTimeout:
    def test_default_wins_when_nothing_configured(self, monkeypatch):
        monkeypatch.setattr("agent.deadline._timeouts_section", dict)
        monkeypatch.delenv("HERMES_TEST_DEADLINE_X", raising=False)
        assert (
            resolve_timeout("a.b", default=42.0, env_var="HERMES_TEST_DEADLINE_X")
            == 42.0
        )

    def test_env_var_beats_default(self, monkeypatch):
        monkeypatch.setattr("agent.deadline._timeouts_section", dict)
        monkeypatch.setenv("HERMES_TEST_DEADLINE_X", "17.5")
        assert (
            resolve_timeout("a.b", default=42.0, env_var="HERMES_TEST_DEADLINE_X")
            == 17.5
        )

    def test_config_beats_env_var(self, monkeypatch):
        monkeypatch.setattr(
            "agent.deadline._timeouts_section", lambda: {"a": {"b": 99}}
        )
        monkeypatch.setenv("HERMES_TEST_DEADLINE_X", "17.5")
        assert (
            resolve_timeout("a.b", default=42.0, env_var="HERMES_TEST_DEADLINE_X")
            == 99.0
        )


    def test_zero_config_value_means_unbounded(self, monkeypatch):
        monkeypatch.setattr("agent.deadline._timeouts_section", lambda: {"a": {"b": 0}})
        assert resolve_timeout("a.b", default=42.0) is None

    def test_invalid_config_value_falls_through_to_env(self, monkeypatch):
        monkeypatch.setattr(
            "agent.deadline._timeouts_section", lambda: {"a": {"b": "soon"}}
        )
        monkeypatch.setenv("HERMES_TEST_DEADLINE_X", "17.5")
        assert (
            resolve_timeout("a.b", default=42.0, env_var="HERMES_TEST_DEADLINE_X")
            == 17.5
        )

    def test_invalid_env_value_falls_through_to_default(self, monkeypatch):
        monkeypatch.setattr("agent.deadline._timeouts_section", dict)
        monkeypatch.setenv("HERMES_TEST_DEADLINE_X", "banana")
        assert (
            resolve_timeout("a.b", default=42.0, env_var="HERMES_TEST_DEADLINE_X")
            == 42.0
        )

    def test_bool_config_value_rejected(self, monkeypatch):
        # YAML `true` must not silently become a 1-second deadline.
        monkeypatch.setattr(
            "agent.deadline._timeouts_section", lambda: {"a": {"b": True}}
        )
        assert resolve_timeout("a.b", default=42.0) == 42.0

    def test_nan_config_value_falls_through(self, monkeypatch):
        # NaN must fall through to the next source, not resolve as unbounded.
        monkeypatch.setattr(
            "agent.deadline._timeouts_section", lambda: {"a": {"b": float("nan")}}
        )
        assert resolve_timeout("a.b", default=42.0) == 42.0

    def test_broken_config_read_never_breaks_the_protected_path(self, monkeypatch):
        # _timeouts_section swallows config-load failures internally; prove
        # the public contract by making the underlying loader raise.
        import agent.deadline as dl

        def _boom():
            raise RuntimeError("config unreadable")

        monkeypatch.setattr("hermes_cli.config.load_config_readonly", _boom)
        assert dl._timeouts_section() == {}
        assert resolve_timeout("a.b", default=5.0) == 5.0


# ---------------------------------------------------------------------------
# run_bounded_sync
# ---------------------------------------------------------------------------


class TestRunBoundedSync:

    def test_unbounded_when_timeout_none(self):
        result = run_bounded_sync(lambda: 7, None, label="t")
        assert result.timed_out is False and result.value == 7

    def test_exception_propagates_unchanged(self):
        class Boom(RuntimeError):
            pass

        with pytest.raises(Boom):
            run_bounded_sync(lambda: (_ for _ in ()).throw(Boom("x")), 5.0, label="t")

    def test_timeout_abandons_worker_and_reports(self):
        """DETERMINISTIC ORDERING WITNESS — replaces ``assert elapsed < 5.0``.

        Measured idle: 0.329 / 0.336 / 0.294s against a 5.0 bound and a 0.2s
        deadline, i.e. the ceiling was ~15x above the window and mostly
        measuring thread spawn + scheduling.

        The fact the stopwatch stood in for is ordering: ``run_bounded_sync``
        must return while the wedged worker is STILL running. ``worker_returned``
        is set on every exit path of the worker and asserted UNSET at the
        instant the BoundedResult comes back — if the helper ever joined the
        worker instead of abandoning it, the worker could only have been
        reached after it finished and this fails by name.
        """
        release = threading.Event()
        worker_returned = threading.Event()

        def _wedged():
            try:
                # Finite: a regression must fail fast, never hang the suite.
                release.wait(30)
                return "late"
            finally:
                worker_returned.set()

        result = run_bounded_sync(_wedged, 0.2, label="wedged")
        assert result.timed_out is True
        assert result.value is None
        assert not worker_returned.is_set(), (
            "run_bounded_sync returned only AFTER the wedged worker finished — "
            "it joined the abandoned thread instead of bounding the wait"
        )
        assert result.label == "wedged"
        release.set()
        assert worker_returned.wait(10), "abandoned worker never drained"


    def test_on_timeout_callback_failure_is_swallowed(self):
        release = threading.Event()
        result = run_bounded_sync(
            lambda: release.wait(30),
            0.1,
            label="t",
            on_timeout=lambda: (_ for _ in ()).throw(RuntimeError("cleanup boom")),
        )
        assert result.timed_out is True
        release.set()

    def test_keyboard_interrupt_lands_before_full_deadline(self):
        """Sliced Event.wait must observe SetAsyncExc within one poll slice."""
        release = threading.Event()
        holder: dict = {}

        def _run():
            try:
                holder["result"] = run_bounded_sync(
                    lambda: release.wait(30),
                    10.0,
                    label="ki",
                )
            except KeyboardInterrupt:
                holder["exc"] = "KeyboardInterrupt"

        t = threading.Thread(target=_run)
        t.start()
        time.sleep(0.15)
        import ctypes

        assert t.ident is not None
        ret = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(t.ident), ctypes.py_object(KeyboardInterrupt),
        )
        assert ret == 1
        t.join(timeout=2.0)
        release.set()
        assert not t.is_alive()
        assert holder.get("exc") == "KeyboardInterrupt"


    def test_worker_inherits_caller_contextvars(self):
        """Profile secret scope / session id must survive the thread hop."""
        import contextvars

        var = contextvars.ContextVar("deadline_sync_ctx")
        token = var.set("from-caller")
        try:
            result = run_bounded_sync(lambda: var.get(None), 5.0, label="ctx")
        finally:
            var.reset(token)
        assert result.timed_out is False
        assert result.value == "from-caller"


# ---------------------------------------------------------------------------
# run_bounded_async
# ---------------------------------------------------------------------------


def _listed() -> set:
    """Every thread ``threading`` calls alive: running (``_active``) or starting (``_limbo``)."""
    return set(threading.enumerate())


class TestBoundedWorkerThread:
    """The worker is a real ``Thread`` that leaves no record behind, whatever ends it (t_8750f504)."""

    def test_worker_is_a_named_joinable_thread(self):
        worker = run_bounded_sync(threading.current_thread, 5.0, label="t").value
        assert worker.name == "deadline-t" and worker.daemon
        worker.join(5)
        assert not worker.is_alive()
        assert worker not in _listed()

    @pytest.mark.parametrize("callers", [1, 16])
    def test_finished_workers_are_not_listed(self, callers):
        """On 3.11 a thread not started by ``Thread`` stays listed as alive after its end."""
        before = _listed()
        stop = threading.Event()

        def others():  # their idents are reused, as in a busy gateway
            while not stop.wait(0.001):
                threading.Thread(target=threading.current_thread).start()

        def calls():
            for n in range(1600 // callers):
                assert run_bounded_sync(lambda: n, 30.0, label="t").value == n

        noise = threading.Thread(target=others)
        noise.start()
        try:
            with concurrent.futures.ThreadPoolExecutor(callers) as pool:
                for call in [pool.submit(calls) for _ in range(callers)]:
                    call.result()
        finally:
            stop.set()
            noise.join()
        assert poll_until(lambda: _listed() <= before, 5, 0.01), _listed() - before

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    @pytest.mark.parametrize("dies", ["before it says it runs", "after it says it runs"])
    def test_a_worker_that_dies_in_its_start_is_a_memory_error_and_not_listed(self, dies, monkeypatch):
        def bootstrap(self):
            if dies == "after it says it runs":
                getattr(self, "_set_tstate_lock", lambda: None)()  # 3.11 and 3.12 do this first
                self._started._flag = True  # the caller is never notified
                started.wait(10)
            raise MemoryError

        def only_the_caller_has_room(self):
            if threading.get_ident() != caller:
                raise MemoryError
            unlist(self)

        def start(self):
            whole(self)
            started.set()

        started, whole = threading.Event(), deadline._BoundedWorker.start
        before, caller, unlist = _listed(), threading.get_ident(), deadline._BoundedWorker.unlist
        monkeypatch.setattr(deadline._BoundedWorker, "start", start)
        monkeypatch.setattr(deadline._BoundedWorker, "unlist", only_the_caller_has_room)
        monkeypatch.setattr(threading.Thread, "_bootstrap", bootstrap)
        with pytest.raises(MemoryError, match="ended without a result"):
            run_bounded_sync(lambda: 7, 30.0, label="t")
        assert _listed() == before

    @pytest.mark.parametrize(("stop", "seen"), [
        (RuntimeError("can't start new thread"), MemoryError), (KeyboardInterrupt(), KeyboardInterrupt)])
    def test_a_worker_that_was_never_launched_is_not_listed(self, stop, seen, monkeypatch):
        """``Thread.start()`` takes the thread off the list itself only for an ``Exception`` from the launch."""
        def refuse(*args, **kwargs):
            del args, kwargs  # as in C: the traceback does not keep the new thread's first call
            raise stop

        before = _listed()
        new_thread = "_start_joinable_thread" if hasattr(threading, "_start_joinable_thread") else "_start_new_thread"
        monkeypatch.setattr(threading, new_thread, refuse)
        with pytest.raises(seen, match=str(stop) or None):
            run_bounded_sync(lambda: 7, 30.0, label="t")
        assert _listed() == before

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_a_worker_that_cannot_take_itself_off_the_list_is_taken_off(self, monkeypatch):
        def no_room(self):
            raise MemoryError

        before = _listed()
        monkeypatch.setattr(threading.Thread, "_delete", no_room)
        assert run_bounded_sync(lambda: 7, 30.0, label="t").value == 7
        assert poll_until(lambda: _listed() == before, 5, 0.01), _listed() - before

    def test_a_start_slower_than_the_deadline_times_out(self, monkeypatch):
        """The late worker is abandoned like any other, and still cleans up after itself."""
        release, whole = threading.Event(), threading.Thread._bootstrap

        def slow(self):
            release.wait(30)
            whole(self)

        before = _listed()
        monkeypatch.setattr(threading.Thread, "_bootstrap", slow)
        try:
            assert run_bounded_sync(lambda: 7, 0.2, label="t").timed_out
        finally:
            release.set()
        assert poll_until(lambda: _listed() == before, 5, 0.01), _listed() - before

    def test_unlist_leaves_the_thread_that_reused_the_ident(self):
        worker = run_bounded_sync(threading.current_thread, 5.0, label="t").value
        worker.join(5)
        stop = threading.Event()
        other = threading.Thread(target=stop.wait)
        other.start()
        try:
            worker._ident = other.ident  # the OS gave the finished worker's ident to a live thread
            worker.unlist()
            assert other in threading.enumerate()
        finally:
            threading._active[other.ident] = other
            stop.set()
            other.join()

    @pytest.mark.parametrize("name", ["_limbo", "_active", "_active_limbo_lock"])
    def test_unlist_never_raises(self, name, monkeypatch):
        worker = run_bounded_sync(threading.current_thread, 5.0, label="t").value
        worker.join(5)
        with monkeypatch.context() as patched:
            patched.setattr(threading, name, None)
            worker.unlist()

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    @pytest.mark.parametrize("fails", [False, True])
    def test_a_stored_outcome_survives_a_lost_done_signal(self, fails, monkeypatch):
        """The work is done: an error here made the terminal run its command again."""
        def fn():
            if fails:
                raise ValueError("mine")
            return 7

        lose_done_signal(monkeypatch)
        if fails:
            with pytest.raises(ValueError, match="mine"):
                run_bounded_sync(fn, 30.0, label="t")
        else:
            result = run_bounded_sync(fn, 30.0, label="t")
            assert result.value == 7 and not result.timed_out

    def test_a_refused_thread_is_told_apart_from_a_lost_result(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise RuntimeError("can't start new thread")

        new_thread = "_start_joinable_thread" if hasattr(threading, "_start_joinable_thread") else "_start_new_thread"
        monkeypatch.setattr(threading, new_thread, refuse)
        with pytest.raises(deadline.WorkerNotStarted):
            run_bounded_sync(lambda: 7, 30.0, label="t")


def lose_done_signal(monkeypatch, when=lambda: True):
    """One ``MemoryError`` where a bounded worker says it is done, once ``when()`` holds."""
    whole, lost = threading.Event.set, []

    def set_(self):
        if not lost and sys._getframe(1).f_code.co_name == "_worker" and when():
            lost.append(1)
            raise MemoryError
        whole(self)

    monkeypatch.setattr(threading.Event, "set", set_)
    return lost


# ``threading`` as a later Python might ship it: one private name is another one.
_RENAMED = r"""
import json, logging, re, sys, threading, types
name = sys.argv[1]
source = open(threading.__file__).read()
renamed = types.ModuleType("threading")
renamed.__file__ = threading.__file__
exec(compile(re.sub(rf"\b{name}\b", name + "_later", source), threading.__file__, "exec"), renamed.__dict__)
sys.modules["threading"] = renamed
warnings = []
handler = logging.Handler()
handler.emit = lambda record: warnings.append(record.getMessage())
logging.getLogger("agent.deadline").addHandler(handler)
from agent.deadline import run_bounded_sync
values = [run_bounded_sync(lambda: n, 30.0, label="t").value for n in range(200)]
try:
    run_bounded_sync(lambda: 1 / 0, 30.0, label="t")
except ZeroDivisionError:
    values.append("raised")
values.append(run_bounded_sync(lambda: threading.Event().wait(2), 0.1, label="t").timed_out)
warned = list(warnings)
from tools.terminal_tool import terminal_tool
result = json.loads(terminal_tool(command="echo ran", force=True))
print(json.dumps([values, warned, result["output"].strip(), result["exit_code"]]))
"""


@pytest.mark.parametrize("name", ["_bootstrap", "_started", "_limbo", "_active", "_active_limbo_lock", "no_such_name"])
def test_a_python_without_a_private_name_gets_the_plain_thread(name, tmp_path):
    """A rename in ``threading`` must not refuse every command: calls work as on a plain ``Thread``."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    done = subprocess.run(
        [sys.executable, "-c", _RENAMED, name], cwd=root, capture_output=True, text=True, timeout=120, check=False,
        env={**os.environ, "PYTHONPATH": root, "HERMES_HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    values, warned, output, code = json.loads(done.stdout.splitlines()[-1])
    assert values == [*range(200), "raised", True]
    assert (output, code) == ("ran", 0)
    if name == "no_such_name":
        assert not any("plain thread" in line for line in warned)
    else:
        assert [name in line for line in warned if "plain thread" in line] == [True]


class TestRunBoundedAsync:

    def test_unbounded_when_timeout_none(self):
        async def scenario():
            async def op():
                return 7

            return await run_bounded_async(op(), None, label="t")

        result = asyncio.run(scenario())
        assert result.timed_out is False and result.value == 7

    def test_exception_propagates_unchanged(self):
        class Boom(RuntimeError):
            pass

        async def scenario():
            async def op():
                raise Boom("x")

            await run_bounded_async(op(), 5.0, label="t")

        with pytest.raises(Boom):
            asyncio.run(scenario())

    def test_timeout_returns_promptly(self):
        """DETERMINISTIC ORDERING WITNESS — replaces ``assert elapsed < 5.0``.

        Measured idle: 0.299 / 0.243 / 0.350s against a 5.0 bound on a 0.2s
        deadline. The contract is that the helper returns while the 30s
        operation is still pending, not that a clock reading came in low.
        """

        async def scenario():
            op_returned = asyncio.Event()

            async def op():
                try:
                    await asyncio.sleep(30)
                finally:
                    op_returned.set()

            result = await run_bounded_async(op(), 0.2, label="slow")
            return result, op_returned.is_set()

        result, op_had_returned = asyncio.run(scenario())
        assert result.timed_out is True
        assert not op_had_returned, (
            "run_bounded_async returned only AFTER the 30s operation finished — "
            "it awaited the cancelled task instead of abandoning it"
        )

    def test_timeout_abandons_cancellation_shielded_task(self):
        """The family-A killer case: asyncio.wait_for cannot expire a shielded
        scope; the thread-timer deadline must return anyway.

        DETERMINISTIC ORDERING WITNESS — replaces ``assert elapsed < 5.0``.
        Measured idle: 0.310 / 0.319 / 0.320s against a 5.0 bound on a 0.2s
        deadline. ``shielded_returned`` is set on every exit path of the
        cancellation-swallowing coroutine and asserted UNSET when the helper
        returns, which is exactly the abandonment fact the clock stood in for.
        """

        async def scenario():
            hung = asyncio.Event()
            shielded_returned = asyncio.Event()

            async def inner():
                await hung.wait()

            async def shielded():
                try:
                    # Shield swallows the cancellation run_bounded_async issues.
                    await asyncio.shield(asyncio.ensure_future(inner()))
                finally:
                    shielded_returned.set()

            result = await run_bounded_async(shielded(), 0.2, label="shielded")
            returned_before = shielded_returned.is_set()
            hung.set()  # release the orphan so the loop can drain
            await asyncio.sleep(0)
            return result, returned_before

        result, shielded_had_returned = asyncio.run(scenario())
        assert result.timed_out is True
        assert not shielded_had_returned, (
            "run_bounded_async returned only AFTER the shielded scope finished — "
            "it awaited cancellation completion instead of abandoning the task"
        )


    def test_completed_op_never_reports_timeout(self):
        # Race guard: completion just under the deadline must report success.
        async def scenario():
            async def op():
                await asyncio.sleep(0.01)
                return "made it"

            return await run_bounded_async(op(), 5.0, label="t")

        result = asyncio.run(scenario())
        assert result.timed_out is False and result.value == "made it"

    def test_external_cancellation_cancels_inner_task(self):
        # If the CALLER cancels run_bounded_async, the inner task must not be
        # leaked running unobserved.
        async def scenario():
            started = asyncio.Event()
            inner_cancelled = asyncio.Event()

            async def op():
                started.set()
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    inner_cancelled.set()
                    raise

            outer = asyncio.ensure_future(run_bounded_async(op(), 25.0, label="t"))
            await started.wait()
            outer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await outer
            await asyncio.wait_for(inner_cancelled.wait(), timeout=5.0)
            return True

        assert asyncio.run(scenario()) is True


# ---------------------------------------------------------------------------
# kill_process_tree
# ---------------------------------------------------------------------------


def _wait_pid_dead(pid: int, timeout: float = 5.0) -> bool:
    """True once *pid* is gone or a zombie (killed, not yet reaped)."""
    import psutil

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.02)
    return False


@pytest.mark.platforms("posix")  # POSIX process-group semantics
class TestKillProcessTree:
    def test_kills_descendants_of_session_leader(self, tmp_path):
        """A child spawned with start_new_session must die with its own child.

        This is the orphan-tree class (#71148): killing only the direct child
        leaves grandchildren running.
        """
        started = tmp_path / "grandchild_started"
        grandchild_py = tmp_path / "grandchild.py"
        grandchild_py.write_text(
            "import os, pathlib, time\n"
            f"pathlib.Path({str(started)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(10)\n"
        )
        parent_py = tmp_path / "parent.py"
        parent_py.write_text(
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, {str(grandchild_py)!r}])\n"
            "time.sleep(10)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, str(parent_py)], start_new_session=True
        )
        deadline = time.monotonic() + 10
        while not (started.exists() and started.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists(), "grandchild never spawned — test harness broken"
        assert kill_process_tree(proc.pid) is True
        proc.wait(timeout=5)
        # Grandchild must be dead too (gone, or a zombie awaiting reaping).
        assert _wait_pid_dead(int(started.read_text())), "grandchild survived"

    def test_kills_descendant_in_its_own_session(self, tmp_path):
        """A descendant that setsid'd out of the parent's group must die too.

        killpg on the parent's group cannot reach it; the psutil descendant
        sweep must (terminal_backends/environment.py documents user commands doing
        exactly this).
        """
        started = tmp_path / "setsid_grandchild_started"
        grandchild_py = tmp_path / "grandchild.py"
        grandchild_py.write_text(
            "import os, pathlib, time\n"
            f"pathlib.Path({str(started)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(10)\n"
        )
        parent_py = tmp_path / "parent.py"
        parent_py.write_text(
            "import subprocess, sys, time\n"
            # grandchild leaves the parent's session/group entirely
            f"subprocess.Popen([sys.executable, {str(grandchild_py)!r}], start_new_session=True)\n"
            "time.sleep(10)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, str(parent_py)], start_new_session=True
        )
        deadline = time.monotonic() + 10
        while not (started.exists() and started.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists(), "grandchild never spawned — test harness broken"
        assert kill_process_tree(proc.pid) is True
        proc.wait(timeout=5)
        # Grandchild must be dead too (gone, or a zombie awaiting reaping).
        assert _wait_pid_dead(int(started.read_text())), "grandchild survived"

    def test_already_dead_pid_returns_false(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        proc.wait(timeout=10)  # reaped: PID is gone from the process table
        assert kill_process_tree(proc.pid) is False

    def test_non_group_leader_falls_back_to_single_kill(self):
        # Child in OUR process group: killpg would signal the test runner.
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            assert os.getpgid(proc.pid) != proc.pid  # not a leader
            assert kill_process_tree(proc.pid, sig=signal.SIGTERM) is True
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()


# ---------------------------------------------------------------------------
# tool_executor migration contract
# ---------------------------------------------------------------------------


class TestConcurrentToolTimeoutMigration:
    """_resolve_concurrent_tool_timeout keeps its exact legacy contract."""

    def _resolver(self):
        from agent import tool_executor

        return tool_executor._resolve_concurrent_tool_timeout


    def test_env_var_still_works(self, monkeypatch):
        monkeypatch.setattr("agent.deadline._timeouts_section", dict)
        monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "60")
        assert self._resolver()() == 60.0

    def test_env_zero_still_disables(self, monkeypatch):
        monkeypatch.setattr("agent.deadline._timeouts_section", dict)
        monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "0")
        assert self._resolver()() is None


    def test_new_config_key_wins(self, monkeypatch):
        monkeypatch.setattr(
            "agent.deadline._timeouts_section",
            lambda: {"tools": {"concurrent_batch": 300}},
        )
        monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "60")
        assert self._resolver()() == 300.0


class TestSequentialToolTimeoutResolver:
    """_resolve_sequential_tool_timeout: own key, inherits concurrent default."""

    def _resolver(self):
        from agent import tool_executor

        return tool_executor._resolve_sequential_tool_timeout


    def test_inherits_concurrent_env_bridge(self, monkeypatch):
        # No sequential-specific setting -> concurrent env var flows through.
        monkeypatch.setattr("agent.deadline._timeouts_section", dict)
        monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "60")
        assert self._resolver()() == 60.0

    def test_own_config_key_wins_over_concurrent(self, monkeypatch):
        monkeypatch.setattr(
            "agent.deadline._timeouts_section",
            lambda: {"tools": {"concurrent_batch": 300, "sequential_call": 90}},
        )
        assert self._resolver()() == 90.0

    def test_zero_disables_independently(self, monkeypatch):
        # Sequential bound can be disabled while the concurrent one stays on.
        monkeypatch.setattr(
            "agent.deadline._timeouts_section",
            lambda: {"tools": {"concurrent_batch": 300, "sequential_call": 0}},
        )
        assert self._resolver()() is None

    def test_concurrent_disabled_flows_through(self, monkeypatch):
        # concurrent disabled (None default) + no sequential key -> unbounded.
        monkeypatch.setattr(
            "agent.deadline._timeouts_section",
            lambda: {"tools": {"concurrent_batch": 0}},
        )
        assert self._resolver()() is None


# ---------------------------------------------------------------------------
# Phase 3a (#85125): SuspectableBackend — poisoned-state contract.
# ---------------------------------------------------------------------------


class _RecordingBackend:
    """Minimal SuspectableBackend: records mark_suspect calls."""

    def __init__(self) -> None:
        self.reasons: list[str] = []

    def mark_suspect(self, reason: str) -> None:
        self.reasons.append(reason)


def test_async_timeout_marks_backend_once():
    from agent.deadline import run_bounded_async

    async def never():
        await asyncio.Event().wait()

    async def drive():
        backend = _RecordingBackend()
        result = await run_bounded_async(
            never(), 0.05, label="phase3a", backend=backend
        )
        assert result.timed_out
        return backend

    backend = asyncio.run(drive())
    assert len(backend.reasons) == 1
    assert "phase3a" in backend.reasons[0]


def test_async_completion_never_marks_backend():
    from agent.deadline import run_bounded_async

    async def quick():
        return "done"

    async def drive():
        backend = _RecordingBackend()
        result = await run_bounded_async(
            quick(), 5.0, label="phase3a-ok", backend=backend
        )
        assert not result.timed_out and result.value == "done"
        return backend

    backend = asyncio.run(drive())
    assert backend.reasons == []


def test_sync_timeout_marks_backend_once():
    from agent.deadline import run_bounded_sync

    def block():
        time.sleep(10)

    backend = _RecordingBackend()
    result = run_bounded_sync(block, 0.05, label="phase3a-sync", backend=backend)
    assert result.timed_out
    assert len(backend.reasons) == 1
    assert "phase3a-sync" in backend.reasons[0]


def test_non_adopting_backend_cannot_weaken_the_bound():
    """A backend without mark_suspect still gets a real timeout result."""

    class PlainBackend:
        pass

    async def never():
        await asyncio.Event().wait()

    async def drive():
        from agent.deadline import run_bounded_async

        return await run_bounded_async(
            never(), 0.05, label="phase3a-plain", backend=PlainBackend()
        )

    result = asyncio.run(drive())
    assert result.timed_out
    assert result.label == "phase3a-plain"


def test_mark_suspect_raising_never_corrupts_the_result():
    """A broken mark_suspect must not eat the timeout or the reason."""

    class ExplodingBackend:
        def mark_suspect(self, reason: str) -> None:
            raise RuntimeError("backend is broken")

    async def never():
        await asyncio.Event().wait()

    async def drive():
        from agent.deadline import run_bounded_async

        return await run_bounded_async(
            never(), 0.05, label="phase3a-boom", backend=ExplodingBackend()
        )

    result = asyncio.run(drive())
    assert result.timed_out
    assert result.label == "phase3a-boom"


def test_sync_completion_never_marks_backend():
    from agent.deadline import run_bounded_sync

    backend = _RecordingBackend()
    result = run_bounded_sync(
        lambda: "ok", 5.0, label="phase3a-sync-ok", backend=backend
    )
    assert not result.timed_out and result.value == "ok"
    assert backend.reasons == []


def test_sync_mark_happens_before_on_timeout():
    """The review-round ordering contract: mark BEFORE owner cleanup, so a
    recycle in on_timeout never sees an unmarked backend (and a healed
    replacement never inherits a stale flag)."""
    from agent.deadline import run_bounded_sync

    backend = _RecordingBackend()
    seen_at_cleanup: list[int] = []

    def on_timeout():
        seen_at_cleanup.append(len(backend.reasons))

    result = run_bounded_sync(
        lambda: time.sleep(10),
        0.05,
        label="phase3a-order-sync",
        on_timeout=on_timeout,
        backend=backend,
    )
    assert result.timed_out
    assert seen_at_cleanup == [1]  # mark already applied when cleanup ran


def test_async_mark_happens_before_on_abandon_cleanup():
    """Pins the scheduling invariant the inline mark relies on: on_abandon
    is ensure_future'd (can't start until the next loop tick), so the
    synchronous mark always lands first. An offloaded (to_thread) mark
    would break this — this test is the guard against that 'fix'."""
    from agent.deadline import run_bounded_async

    backend = _RecordingBackend()
    seen_at_cleanup: list[int] = []
    cleaned = asyncio.Event()

    async def _cleanup():
        seen_at_cleanup.append(len(backend.reasons))
        cleaned.set()

    async def never():
        await asyncio.Event().wait()

    async def drive():
        result = await run_bounded_async(
            never(), 0.05, label="phase3a-order-async",
            on_abandon=_cleanup, backend=backend,
        )
        await asyncio.wait_for(cleaned.wait(), timeout=5.0)
        return result

    result = asyncio.run(drive())
    assert result.timed_out
    assert seen_at_cleanup == [1]  # mark already applied when cleanup started
