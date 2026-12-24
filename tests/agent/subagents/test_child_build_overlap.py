"""Two sessions build children at once; each parent's resolved tool names must be intact after. Real builds."""
import threading
from unittest.mock import patch

import pytest

from agent.subagents import results, spawn
from tools import schemas


def _parent(toolsets):
    from run_agent import AIAgent
    return AIAgent(api_key="sk-dummy", base_url="http://127.0.0.1:9/v1", provider="custom", model="dummy",
                   api_mode="chat_completions", quiet_mode=True, skip_memory=True, skip_context_files=True,
                   enabled_toolsets=toolsets, platform="cli")


def _build(parent):
    return results._build_child_preserving_parent_tools(
        task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=5, task_count=1,
        parent_agent=parent, role="leaf")


@pytest.fixture(autouse=True)
def _keep_global(monkeypatch):
    monkeypatch.setattr(schemas, "_last_resolved_tool_names", list(schemas._last_resolved_tool_names))


def test_two_sessions_overlap_and_names_survive():
    a, b = _parent(["terminal", "file", "delegation"]), _parent(["web", "file", "delegation"])
    names = {id(p): set(p.valid_tool_names) for p in (a, b)}
    schemas._last_resolved_tool_names = sentinel = ["parent_only_tool"]
    both_in, real = threading.Barrier(2, timeout=20), spawn._build_child_agent
    # A leaves the build before B does, the order that breaks save/restore without a process-wide lock.
    a_done, kids, errors = threading.Event(), {}, []

    def slow_build(**kw):
        both_in.wait()  # passes only when both sessions are inside a build
        child = real(**kw)
        if kw["parent_agent"] is b:
            a_done.wait(20)
        return child

    def run(p):
        try:
            kids[id(p)] = _build(p)
        except BaseException as exc:
            errors.append(repr(exc))
        finally:
            if p is a:
                a_done.set()

    with patch.object(spawn, "_build_child_agent", slow_build):
        ts = [threading.Thread(target=run, args=(p,), daemon=True) for p in (a, b)]
        [t.start() for t in ts]
        [t.join(60) for t in ts]
    assert not errors
    assert schemas._last_resolved_tool_names == sentinel
    for p in (a, b):
        assert set(p.valid_tool_names) == names[id(p)]
        assert kids[id(p)]._delegate_saved_tool_names == sentinel
        assert set(kids[id(p)].valid_tool_names) <= names[id(p)]


def test_one_sessions_builds_stay_one_at_a_time():
    p, inside, peak, guard = _parent(["file", "delegation"]), [0], [0], threading.Lock()
    real = spawn._build_child_agent

    def counted(**kw):
        with guard:
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
        try:
            return real(**kw)
        finally:
            with guard:
                inside[0] -= 1
    with patch.object(spawn, "_build_child_agent", counted):
        ts = [threading.Thread(target=_build, args=(p,), daemon=True) for _ in range(3)]
        [t.start() for t in ts]
        [t.join(60) for t in ts]
    assert not any(t.is_alive() for t in ts)
    assert peak[0] == 1


def test_a_build_that_raises_clears_the_marker_and_releases_the_lock():
    p = _parent(["file", "delegation"])
    schemas._last_resolved_tool_names = sentinel = ["parent_only_tool"]

    def failing(**kw):
        assert schemas._building_child.get()
        schemas.get_tool_definitions(["file"], quiet_mode=True)
        raise RuntimeError("build failed")

    with patch.object(spawn, "_build_child_agent", failing), pytest.raises(RuntimeError, match="build failed"):
        _build(p)
    assert schemas._building_child.get() is False
    assert schemas._last_resolved_tool_names == sentinel
    # Another thread must get in: the lock is re-entrant, so this one would pass even while still holding it.
    kids = []
    t = threading.Thread(target=lambda: kids.append(_build(p)), daemon=True)
    t.start()
    t.join(60)
    assert len(kids) == 1
    # A resolution outside a build records its names again.
    schemas.get_tool_definitions(["file"], quiet_mode=True)
    assert "read_file" in schemas._last_resolved_tool_names
