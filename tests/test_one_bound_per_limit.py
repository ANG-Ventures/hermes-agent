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
    monkeypatch.setattr(GatewayRunner, "_BUSY_QUEUE_MAX_PENDING", 5)  # not 32: a hard-coded 32 fails here
    monkeypatch.setattr(qm, "user_depth", lambda *_a: 5)
    assert qm.cap_reply(runner, "k", None) is not None
    monkeypatch.setattr(qm, "user_depth", lambda *_a: 4)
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
    ("tools/delegate_tool.py", "_build_child_system_prompt", "max_iterations"),
    ("tools/delegate_tool.py", "dispatch_async_delegation_batch", "max_async_children"),
    ("tools/delegate_tool_dispatch.py", "dispatch_async_delegation_batch", "max_async_children"),
    ("tools/cronjob_tools.py", "dispatch_async_delegation", "max_async_children"),
    ("gateway/run.py", "recover_async_delegations", "max_async_children"),
])
def test_production_callers_pass_the_bound(rel, callee, kw):
    """The real path never reaches the parameter default, so its value is unchanged by this card."""
    calls = _calls(rel, callee)
    assert calls and all(_kw_value(rel, c, kw) is not None for c in calls), (rel, callee)


def _calls(rel: str, callee: str) -> list:
    tree = ast.parse((ROOT / rel).read_text())
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and (getattr(n.func, "id", None) or getattr(n.func, "attr", None)) == callee]


def _kw_value(rel: str, call: ast.Call, kw: str):
    """The value *call* passes for *kw*: a direct keyword, or that key in the ``dict(...)`` a ``**name``
    splat unpacks (``name = dict(...)`` in the same file, delegate_tool_dispatch.py's ``routing``)."""
    for k in call.keywords:
        if k.arg == kw:
            return k.value
    splats = {k.value.id for k in call.keywords if k.arg is None and isinstance(k.value, ast.Name)}
    for n in ast.walk(ast.parse((ROOT / rel).read_text())):
        if (isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and getattr(n.value.func, "id", None) == "dict"
                and any(isinstance(t, ast.Name) and t.id in splats for t in n.targets)):
            for k in n.value.keywords:
                if k.arg == kw:
                    return k.value
    return None


def _is_call_to(node, name: str) -> bool:
    return isinstance(node, ast.Call) and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) == name


# ── 5. recovery and cron manual-run read the async bound itself: no ``or 3`` / ``= 3`` fallback ─
@pytest.mark.parametrize("rel,callee", [
    ("gateway/run.py", "recover_async_delegations"),
    ("tools/cronjob_tools.py", "dispatch_async_delegation"),
])
def test_async_bound_is_read_at_the_call(rel, callee):
    calls = _calls(rel, callee)
    assert calls and all(_is_call_to(_resolve_name(rel, _kw_value(rel, c, "max_async_children")),
                                     "_get_max_async_children") for c in calls), (rel, callee)


def _resolve_name(rel: str, node):
    """A bare name passed as the kw resolves to its single assignment in *rel* (cron reads it in the try)."""
    if not isinstance(node, ast.Name):
        return node
    values = [n.value for n in ast.walk(ast.parse((ROOT / rel).read_text())) if isinstance(n, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == node.id for t in n.targets)]
    return values[0] if len(values) == 1 else None


def test_cron_cap_lookup_failure_runs_the_claimed_job_inline(monkeypatch):
    """Prism 07c0619a4362: a failing cap lookup runs the claimed job inline; the claim is never stranded."""
    from unittest.mock import patch
    from tools import cronjob_tools as ct
    from tools import delegate_tool as dt
    from tools.approval_context import _approval_session_key

    def _boom():
        raise OverflowError("cannot convert float infinity to integer")

    monkeypatch.setattr(dt, "_get_max_async_children", _boom)
    job = {"id": "job-cap-fail", "name": "cap fail", "prompt": "hi", "schedule": {"kind": "cron", "expr": "0 9 * * *"}}
    token = _approval_session_key.set("agent:main:telegram:dm:123")
    try:
        with patch.object(ct, "claim_job_for_fire", side_effect=lambda jid, **kw: {**job, "fire_claim": {"by": "o"}}), \
             patch("tools.async_delegation.dispatch_async_delegation") as m_disp, \
             patch("cron.scheduler.run_one_job", return_value=True) as m_run, \
             patch.object(ct, "get_job", return_value={"last_status": "ok", "last_error": None}):
            res = ct._try_dispatch_background_run(job)
    finally:
        _approval_session_key.reset(token)
    assert res["claimed"] is True and res["dispatched"] is False and res["success"] is True
    m_run.assert_called_once()
    m_disp.assert_not_called()


@pytest.mark.parametrize("raw,expected", [("0", 1), ("null", 10)])
def test_recovery_limit_equals_dispatch_limit_for_falsy_config(tmp_path, monkeypatch, raw, expected):
    """Operator ruling on #847: for 0 and null, recovery runs at dispatch's number (main ran recovery at 3)."""
    from unittest.mock import MagicMock, patch
    from gateway.run import GatewayRunner
    from tools.delegate_tool import _get_max_async_children

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("DELEGATION_MAX_CONCURRENT_CHILDREN", raising=False)
    (tmp_path / "config.yaml").write_text(f"delegation:\n  max_concurrent_children: {raw}\n")
    runner = object.__new__(GatewayRunner)
    runner.__dict__["config"] = types.SimpleNamespace(multiplex_profiles=False)
    runner._current_boot_id = MagicMock(return_value="200:2.0")
    seen = {}
    with patch("hermes_cli.profiles.profiles_to_serve", return_value=[("default", tmp_path)]), \
         patch("tools.async_delegation.recover_async_delegations",
               side_effect=lambda **kw: seen.update(kw) or {"claimed": 0}), \
         patch("tools.async_delegation.enqueue_pending_outbox", return_value=0), \
         patch("tools.async_delegation_kanban.observe_running"):
        runner._recover_async_delegations_once()
        dispatch_limit = _get_max_async_children()
    assert seen["max_async_children"] == dispatch_limit == expected


def test_gateway_reads_no_second_copy_of_max_concurrent_children():
    tree = ast.parse((ROOT / "gateway/run.py").read_text())
    reads = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "get"
             and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == "max_concurrent_children"]
    assert reads == []


# ── 6. fork warm bound: one function, read by fork_eligible and the blackbox telemetry ─────────
def test_fork_warm_bound_has_one_source(monkeypatch):
    from plugins.blackbox import fork_floor as ff
    from tools import delegate_tool_fork as dtf
    assert dtf.fork_warm_bound_s() == 55 * 60  # unchanged value on the real path
    assert not hasattr(ff, "COLD_PARENT_S")
    monkeypatch.setattr(ff, "fork_warm_bound_for", lambda provider=None, model=None: 100)
    assert ff.cold_cause({"ts": 0.0}, 101.0, None, None) == "cold_parent_expected"
    assert ff.cold_cause({"ts": 0.0}, 100.0, None, None) == "unexplained"
    assert ff.parent_facts(types.SimpleNamespace(), cut=False, now=0.0)["warm_bound_s"] == 100
    body = list(ast.walk(ast.parse(inspect.getsource(dtf.fork_eligible))))
    assert any(_is_call_to(n, "fork_warm_bound_for") for n in body)
    assert not any(isinstance(n, ast.Name) and n.id == "_WARM_MARGIN_S" for n in body)
