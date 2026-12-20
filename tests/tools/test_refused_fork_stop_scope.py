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
    """Start ``width`` threads together, ``batches`` times, until one gets thread id ``target`` (the
    child's freed id, handed to a later thread). That thread waits while ``make_fn()`` builds the call
    (so building it cannot take the id), then runs it. Returns ``(found, call result)``."""
    deadline = time.monotonic() + 10   # the child's pool worker exits after the executor's shutdown
    while any(t.ident == target for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.05)
    gc.collect()
    time.sleep(0.5)                    # the exited thread's stack returns to the cache after it unwinds
    box: dict = {}
    ready, go = threading.Event(), threading.Event()
    for _ in range(batches):
        gate = threading.Event()

        def body():
            gate.wait()
            if threading.get_ident() == target and not ready.is_set():
                ready.set()
                go.wait(30)
                box["r"] = box["fn"]()

        ts = [threading.Thread(target=body) for _ in range(width)]
        for t in ts:
            t.start()
        gate.set()
        time.sleep(0.05)
        if ready.is_set():
            box["fn"] = make_fn()
            go.set()
            for t in ts:
                t.join()
            return True, box.get("r")
        for t in ts:
            t.join()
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
