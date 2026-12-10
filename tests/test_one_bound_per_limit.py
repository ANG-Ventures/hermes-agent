"""One bound per thing (t_f09d22ec): the duplicate literal copies of four limits are gone.

Each limit has ONE number; the other sites read it. Per item: the value the real path uses is
the same number as before, and a reintroduced literal copy fails here.
"""

import ast
import inspect
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _getattr_fallbacks(rel: str, name: str) -> list:
    """Every ``getattr(<obj>, "<name>", <default>)`` in *rel*: a literal second copy of the bound."""
    tree = ast.parse((ROOT / rel).read_text())
    return [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "getattr" and len(n.args) == 3
            and isinstance(n.args[1], ast.Constant) and n.args[1].value == name]


# ── 1. async delegation pool: delegation.max_concurrent_children, no literal 3 ─────────────────
def test_async_pool_has_no_literal_default():
    from tools import async_delegation as ad
    assert not hasattr(ad, "_DEFAULT_MAX_ASYNC_CHILDREN")
    for fn in (ad.dispatch_async_delegation, ad.dispatch_async_delegation_batch, ad.recover_async_delegations):
        assert inspect.signature(fn).parameters["max_async_children"].default is None, fn.__name__


def test_async_pool_default_is_the_config_bound(monkeypatch):
    """A caller that omits the argument gets the same number the production callers pass."""
    from tools import async_delegation as ad
    from tools import delegate_tool as dt
    assert ad._max_async(None) == dt._get_max_async_children()
    monkeypatch.setattr(dt, "_get_max_async_children", lambda: 1)
    ad._reset_for_tests()
    gate = threading.Event()
    try:
        first = ad.dispatch_async_delegation(
            goal="a", context=None, toolsets=None, role="leaf", model="m", session_key="",
            runner=lambda: (gate.wait(10), {"status": "completed", "summary": "x"})[1])
        second = ad.dispatch_async_delegation(
            goal="b", context=None, toolsets=None, role="leaf", model="m", session_key="",
            runner=lambda: {"status": "completed", "summary": "y"})
    finally:
        gate.set()
    assert first["status"] == "dispatched"
    assert second["status"] == "rejected" and "(1 running)" in second["error"]
    ad._reset_for_tests()


# ── 2. busy queue cap: GatewayRunner._BUSY_QUEUE_MAX_PENDING, no getattr(..., 32) ──────────────
def test_busy_queue_cap_has_one_copy():
    assert _getattr_fallbacks("gateway/queue_mgmt.py", "_BUSY_QUEUE_MAX_PENDING") == []
    from gateway.run import GatewayRunner
    assert GatewayRunner._BUSY_QUEUE_MAX_PENDING == 32  # unchanged value on the real path


def test_busy_queue_cap_reads_the_runner_constant(monkeypatch):
    from gateway import queue_mgmt as qm
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    monkeypatch.setattr(qm, "user_depth", lambda *_a: GatewayRunner._BUSY_QUEUE_MAX_PENDING)
    assert qm.cap_reply(runner, "k", None) is not None
    monkeypatch.setattr(qm, "user_depth", lambda *_a: GatewayRunner._BUSY_QUEUE_MAX_PENDING - 1)
    assert qm.cap_reply(runner, "k", None) is None


# ── 3. LCM warm-cache gate: LCMConfig.maintenance_max_cache_hit_ratio, no getattr copy ────────
def test_warm_cache_ratio_has_one_copy():
    assert _getattr_fallbacks("plugins/context_engine/lcm/compaction.py", "maintenance_max_cache_hit_ratio") == []
    from plugins.context_engine.lcm.config import LCMConfig
    assert LCMConfig().maintenance_max_cache_hit_ratio == 0.0  # the default the old fallback copied


# ── 4. spawn depth in the child prompt: delegation.max_spawn_depth, no literal 2 ───────────────
def test_child_prompt_spawn_depth_has_no_literal_default(monkeypatch):
    from tools import delegate_tool_config as cfg
    from tools.delegate_tool_progress import _build_child_system_prompt
    assert inspect.signature(_build_child_system_prompt).parameters["max_spawn_depth"].default is None
    monkeypatch.setattr(cfg, "_get_max_spawn_depth", lambda: 7)
    assert "max_spawn_depth=7" in _build_child_system_prompt("g", role="orchestrator")
    assert "max_spawn_depth=3" in _build_child_system_prompt("g", role="orchestrator", max_spawn_depth=3)


@pytest.mark.parametrize("rel,callee,kw", [
    ("tools/delegate_tool.py", "_build_child_system_prompt", "max_spawn_depth"),
    ("tools/delegate_tool.py", "dispatch_async_delegation_batch", "max_async_children"),
    ("tools/delegate_tool_dispatch.py", "dispatch_async_delegation_batch", "max_async_children"),
    ("tools/cronjob_tools.py", "dispatch_async_delegation", "max_async_children"),
    ("gateway/run.py", "recover_async_delegations", "max_async_children"),
])
def test_production_callers_pass_the_bound(rel, callee, kw):
    """The real path never reaches the parameter default, so its value is unchanged by this card."""
    src = (ROOT / rel).read_text()
    calls = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
             and (getattr(n.func, "id", None) or getattr(n.func, "attr", None)) == callee]
    # a ``**routing`` splat counts when the file builds that dict with the keyword (delegate_tool_dispatch.py)
    passed = lambda c: kw in {k.arg for k in c.keywords} or (None in {k.arg for k in c.keywords} and f"{kw}=" in src)
    assert calls and all(passed(c) for c in calls), (rel, callee)
