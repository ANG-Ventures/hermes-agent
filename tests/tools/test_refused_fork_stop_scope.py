"""t_f3b5dd4e: a fork refused for a pin ends with a stop aimed at the refused child
(``_run_single_child`` teardown, ``request_hard_interrupt(child)``). On main that stop set the interrupt
bit on the child's execution thread id AFTER the child's thread had exited; the bit was never cleared,
the id was reused by a later thread, and every terminal call on that id (any session's) returned
``[Command interrupted]`` / exit 130 (gateway 12-20 07:27, 12 calls in 4 sessions).

Driven through the real ``_build_child_agent`` + ``_run_single_child`` against a fake bridge that
refuses the fork's seed (the 07:22/07:23/07:34 rows), then real terminal commands on fresh threads.
"""
from __future__ import annotations

import gc
import threading
import time

from tests.tools.test_fork_bridge_seed_refused import _bridge_refuses, _run
from tools import interrupt as ti


def _on_reused_id(target, make_fn, *, batches=50, width=16):
    """Start ``width`` threads behind a gate, ``batches`` times, until one gets thread id ``target`` (the
    child's freed id, handed to a later thread). The id is read while every thread still waits at the gate,
    so the call is built (and cannot take the id) before the gate opens. Returns ``(found, call result)``."""
    deadline = time.monotonic() + 10   # the child's pool worker exits after the executor's shutdown
    while any(t.ident == target for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.05)
    gc.collect()
    time.sleep(0.5)                    # the exited thread's stack returns to the cache after it unwinds
    box: dict = {}
    for _ in range(batches):
        gate = threading.Event()

        def body():
            gate.wait()
            if threading.get_ident() == target:
                box["r"] = box["fn"]()

        ts = [threading.Thread(target=body) for _ in range(width)]
        for t in ts:
            t.start()                  # start() returns once the thread runs, so ident is set
        found = any(t.ident == target for t in ts)
        if found:
            box["fn"] = make_fn()
        gate.set()
        for t in ts:
            t.join()
        if found:
            return True, box.get("r")
    return False, None


def test_refused_fork_leaves_no_interrupt_on_any_thread(tmp_path, monkeypatch):
    import agent.turn_context as tc

    bound: list = []
    real_bind = tc._bind_interrupt_scope
    monkeypatch.setattr(tc, "_bind_interrupt_scope",
                        lambda agent, ra: (bound.append(threading.get_ident()), real_bind(agent, ra))[1])
    before = set(ti._interrupted_threads)
    _, result, child = _run(_bridge_refuses("fork_seed_refused"))
    assert result["error"].startswith("fork refused")          # the refused fork, as in the 07:2x rows
    assert child._interrupt_requested                          # the stop still lands on the child object
    assert len(bound) == 1                                     # the child's one turn, on its own thread
    leaked = set(ti._interrupted_threads) - before

    # What the sessions saw: a later thread handed the child's freed id runs a terminal command.
    def make_call():
        from tools.environments.local import LocalEnvironment

        env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
        return lambda: env.execute("sleep 1.5; echo ok")

    found, r = _on_reused_id(bound[0], make_call)
    assert not leaked, f"stop bits left on finished threads: {leaked}; terminal call on the reused id: {r}"
    if found:   # glibc/libpthread hand a freed id out again; where they do not, the leak check carries it
        assert r["returncode"] == 0 and "ok" in r["output"] and "Command interrupted" not in r["output"], r


def test_stop_of_a_finished_child_is_deferred_to_its_next_turn():
    """The release keeps a later stop meaningful: it marks the child, and the next bind applies it."""
    _, _, child = _run(_bridge_refuses("fork_seed_refused"))
    assert child._execution_thread_id is None
    child.clear_interrupt()
    child.hard_interrupt()
    assert child._interrupt_requested and child._interrupt_thread_signal_pending
    assert threading.get_ident() not in ti._interrupted_threads   # not the caller's thread either


def _forget(*tids):
    for tid in tids:
        ti.set_interrupt(False, tid)


def test_stop_racing_the_release_does_not_mark_the_callers_thread():
    """Send-back 1: the id reads bound at the check and unbound at the delivery (the child's turn ended in
    between). A second read of None aimed ``set_interrupt(True, None)`` at the stop caller's own thread."""
    from agent.interrupt_control import InterruptControlMixin

    dead = 0x7FFF0001                  # never a live thread id here

    class Racing(InterruptControlMixin):
        _active_children_lock = threading.Lock()
        _active_children: list = []
        quiet_mode = True
        _reads = 0

        @property
        def _execution_thread_id(self):
            self._reads += 1
            return dead if self._reads == 1 else None

    agent, caller = Racing(), {}

    def stop():
        caller["tid"] = threading.get_ident()
        agent.hard_interrupt()
        caller["marked"] = ti.is_thread_interrupted(caller["tid"])

    t = threading.Thread(target=stop)
    t.start()
    t.join()
    _forget(caller["tid"], dead)
    assert not caller["marked"], "the stop marked its caller's thread"


def test_stop_that_read_the_id_cannot_write_it_back_after_the_release(monkeypatch):
    """Send-back 1, other half: the stop read the bound id, the child's turn released the thread and cleared
    its bit, then the stop wrote the bit back on the finished thread's id. The release now waits for it."""
    import agent.interrupt_control as icm
    from tools.delegate_tool import _release_child_thread

    _, _, child = _run(_bridge_refuses("fork_seed_refused"))
    child.clear_interrupt()
    released, go, hold = threading.Event(), threading.Event(), threading.Event()
    box: dict = {}

    def child_thread():                # stands in for the child's turn thread; kept alive so its id is not reused
        box["tid"] = threading.get_ident()
        go.wait(10)
        _release_child_thread(child)
        released.set()
        hold.wait(10)

    ct = threading.Thread(target=child_thread)
    ct.start()
    while "tid" not in box:
        time.sleep(0.01)
    child._execution_thread_id = box["tid"]

    real = icm._set_interrupt

    def racing_set(active, tid=None, **kw):
        if active and tid == box["tid"]:
            go.set()                   # the turn ends now, after the stop read the id
            released.wait(0.5)         # on the old head the release finishes here, before the write
        return real(active, tid, **kw)

    monkeypatch.setattr(icm, "_set_interrupt", racing_set)
    child.hard_interrupt()
    released.wait(10)
    left = ti.is_thread_interrupted(box["tid"])
    hold.set()
    ct.join()
    _forget(box["tid"])
    assert released.is_set()
    assert child._execution_thread_id is None
    assert not left, "the stop wrote its bit back on the released thread's id"
