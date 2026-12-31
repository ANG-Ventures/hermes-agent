#!/usr/bin/env python3
"""Fail when code starts a tool call without a decision about the hold of a worker loop on a pool host (t_eba6037a).

INVARIANT: a loop whose stub is silent starts no tool call. ``hermes_cli.kanban_loop_remote.hold_tool_calls`` waits in
three places: around ``execute`` in ``agent.tool_executor._run_agent_tool_execution_middleware``, around
``tools.calls._execute_tool``, and around ``registry.dispatch``. Every function that calls what serves a tool is a row
of ``SITES``: under one of those three, or free of the hold with the reason.

A SITE is, outside tests, a call of one of ``SERVES``, of ``entry.handler(...)`` or of ``registry.dispatch(...)``.
Red: a site with no row, and a row whose site is gone. What this cannot see is a tool served under a new name.

Exit 0 clean (silent), 1 findings (one line each). ``--selftest`` proves red and green on fixtures.
Usage: python3 scripts/check_loop_hold_sites.py [--root DIR] [--selftest]
"""
from __future__ import annotations

import argparse
import ast
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent.parent
SCAN = ("agent", "gateway", "cron", "tools", "hermes_cli", "acp_adapter", "tui_gateway", "terminal_backends", "plugins")
SERVES = frozenset({"handle_tool_call", "dispatch_connector_call", "run_remote", "_dispatch_delegate_task"})
OWNED = frozenset({("entry", "handler"), ("registry", "dispatch")})

Key = tuple[str, str]       # (repo-relative file, enclosing function)

_AGENT = "held: inside ``execute`` of _run_agent_tool_execution_middleware"
_NESTED = "held: inside tools.calls._execute_tool"
_DISPATCH = "held: registry.dispatch"
_STUDIO = "free: runs on the board's host for a loop elsewhere, which held the call before it asked"
_ENGINE = "free: the context engine's own recall, inside a call that was held or a turn"
SITES: dict[Key, str] = {
    ("agent/inline_tool_executors.py", "<module>"): _AGENT,             # the table of agent-level tools
    ("agent/inline_tool_executors.py", "resolve_invoke_tool_executor"): _AGENT,
    ("agent/memory_manager.py", "handle_tool_call"): _AGENT,
    ("agent/tool_executor.py", "_resolve_sequential_dispatch"): _AGENT,
    ("tools/calls.py", "_execute_tool"): _NESTED,
    ("tools/calls.py", "dispatch_registry"): _NESTED,
    ("tools/connectors/dispatch.py", "dispatch_connector_call"): _NESTED,
    ("tools/registry.py", "dispatch"): _DISPATCH,
    ("hermes_cli/plugins_context.py", "dispatch_tool"): _DISPATCH,
    ("terminal_backends/conformance.py", "call_tool"): _DISPATCH,
    ("plugins/context_engine/lcm/__init__.py", "_make_wrapped_handler"): _DISPATCH,     # registered as a tool
    ("plugins/context_engine/lcm/__init__.py", "_answer_ready_baseline"): _ENGINE,
    ("plugins/context_engine/lcm/__init__.py", "_pre_llm_context"): _ENGINE,
    ("plugins/context_engine/lcm/tools.py", "lcm_retrieve"): _ENGINE,
    ("plugins/memory/mem0/hindsight_hold.py", "_apply"): "free: an operator's command, no loop runs it",
    ("plugins/memory/mem0/aegis_probe.py", "_change"): "free: an operator's drill, no loop runs it",
    ("plugins/memory/mem0/aegis_probe.py", "_found"): "free: an operator's drill, no loop runs it",
    ("plugins/memory/mem0/aegis_probe.py", "_run"): "free: an operator's drill, no loop runs it",
    ("plugins/memory/mem0/aegis_probe.py", "_run_edit"): "free: an operator's drill, no loop runs it",
    ("plugins/memory/mem0/aegis_probe.py", "delete"): "free: an operator's drill, no loop runs it",
    ("hermes_cli/kanban_loop_stub.py", "on_tool"): _STUDIO,
    ("hermes_cli/kanban_coordinator.py", "_serve_tool"): _STUDIO,
}


def _parse(path: Path) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


def _serves(call: ast.Call) -> bool:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id in SERVES
    return isinstance(f, ast.Attribute) and (
        f.attr in SERVES or (isinstance(f.value, ast.Name) and (f.value.id, f.attr) in OWNED))


def _in(node: ast.AST, func: str) -> Iterator[str]:
    """The top-level function or method around every site below ``node``: a nested one runs as part of it."""
    for child in ast.iter_child_nodes(node):
        inner = child.name if func == "<module>" and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
        if isinstance(child, ast.Call) and _serves(child):
            yield inner
        yield from _in(child, inner)


def find_sites(root: Path) -> set[Key]:
    paths = [p for top in SCAN for p in (root / top).rglob("*.py")] + list(root.glob("*.py"))
    return {(p.relative_to(root).as_posix(), func) for p in paths
            if "tests" not in p.relative_to(root).parts and not p.name.startswith("test_")
            for func in _in(_parse(p), "<module>")}


def check(root: Path, sites: dict[Key, str]) -> list[str]:
    found = find_sites(root)
    return [f"{file}:{func}: starts a tool call and has no row in SITES. Reach it through one of the three places that "
            "hold a silent loop (see kanban_loop_remote.hold_tool_calls) and add a row that names it, or one with why it is free."
            for file, func in sorted(found - set(sites))] + [
            f"{file}:{func}: SITES row matches no site. Remove it." for file, func in sorted(set(sites) - found)]


def selftest() -> list[str]:
    src = "def start(entry):\n    def run():\n        return entry.handler({})\n    return run()\n"
    row = {("tools/x.py", "start"): _DISPATCH}
    cases = [
        ("a known site is green", src, row, 0),
        ("a new handler call is red", src + "def new(entry):\n    entry.handler({})\n", row, 1),
        ("a new dispatch is red", src + "def new():\n    registry.dispatch('x', {})\n", row, 1),
        ("a new connector call is red", src + "class A:\n    def new(self):\n        dispatch_connector_call('x', {})\n", row, 1),
        ("a new provider call is red", src + "def new(m):\n    m.handle_tool_call('x', {})\n", row, 1),
        ("another object's handler is green", src + "def other(self):\n    self.handler({})\n", row, 0),
        ("a stale row is red", src, {**row, ("tools/x.py", "gone"): _DISPATCH}, 1),
    ]
    bad = []
    for name, text, sites, want in cases:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tools").mkdir()
            (Path(tmp) / "tools" / "x.py").write_text(text, encoding="utf-8")
            got = check(Path(tmp), sites)
        if len(got) != want:
            bad.append(f"selftest: {name}: want {want} finding(s), got {got}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="Tool calls that skip the hold of a worker loop.")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    findings = selftest() if a.selftest else check(a.root, SITES)
    for line in findings:
        print(line)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
