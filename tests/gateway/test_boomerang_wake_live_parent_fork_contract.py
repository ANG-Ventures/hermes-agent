"""Source contract (t_8e5ac5a5, owner 2026-12-08): a boomerang wake child of a LIVE parent is a fork.

AST over ``gateway/kanban_boomerang_wake.py::resolve_parent``: every return that hands back a live
agent (or a view cut from one) carries the literal ``"fork"``; the one other return is
``MODE_FRESH`` with the route-only parent built by ``_db_parent`` when NO live agent exists
(t_cbd87e59: that child runs fresh on its brief, never a fold). The deleted fold route itself is
linted repo-wide by ``tests/tools/test_no_summary_inherit_route.py`` (which replaced this file's
override-fold list, t_cbd87e59).
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from gateway import kanban_boomerang_wake as ah
from tests.gateway import test_kanban_boomerang_wake_dispatch as wd

ROOT = Path(__file__).resolve().parents[2]
WAKE = ROOT / "gateway" / "kanban_boomerang_wake.py"
env = wd.env   # the dispatch suite's fixture


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _func(tree: ast.Module, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def test_resolve_parent_forks_every_live_parent():
    fn = _func(_tree(WAKE), "resolve_parent")
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None]
    assert returns, "resolve_parent has no return"
    bad, fresh = [], []
    for ret in returns:
        assert isinstance(ret.value, ast.Tuple) and len(ret.value.elts) == 2, ast.unparse(ret)
        parent, mode = ret.value.elts
        if isinstance(mode, ast.Name) and mode.id == "MODE_FRESH":
            fresh.append(ret)
            continue
        if not (isinstance(mode, ast.Constant) and mode.value == "fork"):
            bad.append(f"line {ret.lineno}: {ast.unparse(ret)}")
    assert not bad, "resolve_parent returns a non-fork route for a live parent:\n" + "\n".join(bad)
    assert len(fresh) == 1 and isinstance(fresh[0].value.elts[0], ast.Name), [ast.unparse(r) for r in fresh]
    # The fresh parent is only ever the _db_parent route-only build (no live agent).
    name = fresh[0].value.elts[0].id
    sources = [a for a in ast.walk(fn) if isinstance(a, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == name for t in a.targets)]
    assert sources and all("_db_parent" in ast.unparse(a.value) for a in sources), [ast.unparse(a) for a in sources]


def test_a_wake_that_hits_the_parent_wait_bound_leaves_one_log_line(env, caplog):
    """t_cba09fbc: the bound posted a chat line and logged nothing. One WARNING names card, reason, delegation."""
    tid = wd._card(env)
    wd._worker_close(tid)
    entry = wd._claimed_entry(env, tid)

    async def bound(*_a, **_k):
        raise ah.ParentStillBusy(300.0)

    env["monkeypatch"].setattr(ah, "parent_resolver", bound)
    with caplog.at_level("WARNING", logger=ah.logger.name):
        asyncio.run(wd._REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    assert [r.getMessage() for r in caplog.records if "not forkable" in r.getMessage()] == [
        f"kanban boomerang-wake: {tid} dispatch failed: live parent not forkable after 300 s "
        "(mid-turn with no complete turn, or still starting); no fold of a live parent "
        f"delegation={entry['delegation_id']}"]


@pytest.mark.parametrize("turn", ["refused", "dead_lettered"])
def test_bound_line_says_failed_only_when_the_wake_was_given_up_on(env, turn):
    """t_71436b28: the plain line claims a delivery, so neither case gets it. t_afe3da49: a turn given up on before
    the line went out keeps the ``failed`` line; one still owed does not, because the wake is tried again."""
    tid = wd._card(env)
    wd._worker_close(tid)
    entry = wd._claimed_entry(env, tid)
    env["adapter"].fail_turns = 1

    async def bound(*_a, **_k):
        raise ah.ParentStillBusy(300.0)

    env["monkeypatch"].setattr(ah, "parent_resolver", bound)
    state = ah.BoomerangWakeState()
    if turn == "dead_lettered":
        async def no_line(*_a, **_k):
            return False

        real = ah.post_line
        env["monkeypatch"].setattr(ah, "post_line", no_line)
        asyncio.run(wd._REAL_RUN_ENTRY(env["runner"], entry, state))
        env["monkeypatch"].setattr(ah, "post_line", real)
        state.update_handback(entry["delegation_id"], parts=[ah.PART_LINE])   # what _dead_letter leaves
        asyncio.run(ah.deliver_handbacks(env["runner"], state))
        assert state.handbacks() == {}
    else:
        asyncio.run(wd._REAL_RUN_ENTRY(env["runner"], entry, state))
        assert ah.PART_TURN in state.handbacks()[entry["delegation_id"]]["parts"]
    assert env["adapter"].handled == []
    lines = [s for s in env["adapter"].sent if "boomerang-wake" in s]
    says = (f"⚠️ boomerang-wake failed {tid}: child failed: dispatch failed: live" if turn == "dead_lettered" else
            f"boomerang-wake {tid}: no helper ran (this session was busy for 300 s); the wake is not handed over yet")
    assert len(lines) == 1 and lines[0].startswith(says)
