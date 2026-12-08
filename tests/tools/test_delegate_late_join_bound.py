"""The /background foreground wait on a late child is bounded (Prism 3620a12a4d78, t_51f9a00f).

``_join_late_result`` waited on ``handle.done`` with no timeout. A late thread that exited without
publishing (a child turn raising ``SystemExit`` past the late thread's ``except Exception``) left
the gateway /background reply waiting forever. Now the late thread catches ``BaseException`` and
always publishes, and the join waits at most the child's wall ceiling plus a margin, then returns an
honest "result not published" entry.
"""
from __future__ import annotations

import threading
import time

from tests.tools.test_delegate_late_completion import (  # noqa: F401 (fixtures)
    _Agent,
    _clean_registry,
    fleet_home,
)


def _join_in_thread(entry, timeout):
    from tools import delegate_tool

    out = {}
    t = threading.Thread(target=lambda: out.setdefault("late", delegate_tool._join_late_result(entry)),
                         daemon=True)
    started = time.monotonic()
    t.start()
    t.join(timeout)
    return out.get("late"), time.monotonic() - started


def test_child_raising_systemexit_after_its_budget_is_published(fleet_home, monkeypatch):
    from tools import delegate_tool

    monkeypatch.setattr(delegate_tool, "_get_child_timeout", lambda: 0.3)
    monkeypatch.setattr(delegate_tool, "_get_child_max_wall_seconds", lambda _t: 2.0)
    monkeypatch.setattr(delegate_tool, "_LATE_JOIN_MARGIN_SECONDS", 1.0)

    def _exit_late(self):
        time.sleep(0.6)  # past the 0.3 s budget: the wait reports timed_out_running
        raise SystemExit(3)

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-sysexit", parent=parent, api_calls=2, behavior=_exit_late)
    child._delegate_join_late = True  # the /background (join_late) shape
    entry = delegate_tool._run_single_child(0, "exit goal", child, parent)
    assert entry["status"] == delegate_tool.TIMED_OUT_RUNNING

    late, took = _join_in_thread(entry, timeout=10.0)
    assert late is not None, "join never returned"
    assert took < 3.0 + 1.0  # wall 2.0 + margin 1.0, plus slack
    assert late["status"] == "error"
    assert "SystemExit" in late["error"]
    assert late["subagent_id"] == "sa-0-sysexit"


def test_join_returns_an_unpublished_note_at_the_bound(fleet_home):
    from tools import delegate_tool

    handle = delegate_tool._LateCompletion("late-sa-never-0001", absorbed=True)
    handle.join_deadline = time.monotonic() + 0.5  # never set done: a thread that died silently
    with delegate_tool._late_results_lock:
        delegate_tool._late_handles[handle.late_result_id] = handle
    entry = {
        "task_index": 4,
        "status": delegate_tool.TIMED_OUT_RUNNING,
        "subagent_id": "sa-never",
        "late_result_id": handle.late_result_id,
    }

    late, took = _join_in_thread(entry, timeout=5.0)
    assert late is not None, "join never returned"
    assert 0.4 <= took < 2.0
    assert late["status"] == "error"
    assert late["exit_reason"] == "late_result_unpublished"
    assert "not published" in late["error"]
    assert late["task_index"] == 4 and late["late_result_id"] == handle.late_result_id
    with delegate_tool._late_results_lock:
        assert handle.late_result_id not in delegate_tool._late_handles
