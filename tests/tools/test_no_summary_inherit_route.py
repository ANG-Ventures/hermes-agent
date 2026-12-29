"""Lint (t_cbd87e59, owner ruling 2026-12-08): the summary/fold inheritance route is DELETED.

The route string ``"summary"`` must not exist anywhere in the runtime source as a route or an
inherit mode, nor the fold's names (``fold_live_parent``, ``_fold_conversation_history_to_context``,
the ``fork_enabled`` switch whose off position meant "fold"). ``"summary"`` as a result field, a
handback key or prose is not a route and is not flagged.

Replaces the source-contract test of t_8e5ac5a5 item b.
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROUTE = "summary"
#: Names of the deleted route that must not appear at all (constant, name, attribute or def).
FORBIDDEN_NAMES = frozenset({"fold_live_parent", "_fold_conversation_history_to_context", "fork_enabled"})
#: Every finding has the route as a whole string, or one of the names, in the file's text.
_NAMES_THE_ROUTE = re.compile("|".join((f"[\"']{ROUTE}[\"']", *sorted(FORBIDDEN_NAMES))))
#: A name/attribute/key text containing one of these marks a route or mode slot.
_SLOT_WORDS = ("mode", "inherit", "route")
#: Not runtime: tests, docs and evidence, live-probe harnesses, site, plans, evals, skills.
_EXCLUDED_PREFIXES = ("tests/", "docs/", "website/", "plans/", "evals/", "tools/dev_probes/",
                      "optional-skills/", "skills/", "scripts/", "contributors/", "receipts/")
#: Files whose own "summary" mode is a different concept, with the reason. Keep this short.
_ALLOWED_FILES = {
    "tools/tool_search_catalog.py": "deferred tool-catalog render mode (full|names|summary), not an inheritance route",
}


def _slot(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in _SLOT_WORDS)


def _is_route(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == ROUTE


def _text(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def route_findings(source: str, filename: str = "<src>") -> list[str]:
    """``file:line: why`` for every use of the deleted route in *source*."""
    if not _NAMES_THE_ROUTE.search(source):
        return []  # nothing below can match: skip the parse
    tree = ast.parse(source, filename)
    out: list[str] = []

    def hit(node: ast.AST, why: str) -> None:
        out.append(f"{filename}:{getattr(node, 'lineno', '?')}: {why}")

    func_stack: list[str] = []

    class V(ast.NodeVisitor):
        def visit_FunctionDef(self, node):  # noqa: N802
            if node.name in FORBIDDEN_NAMES:
                hit(node, f"def {node.name}")
            func_stack.append(node.name)
            self.generic_visit(node)
            func_stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Name(self, node):  # noqa: N802
            if node.id in FORBIDDEN_NAMES:
                hit(node, f"name {node.id}")

        def visit_Attribute(self, node):  # noqa: N802
            if node.attr in FORBIDDEN_NAMES:
                hit(node, f"attribute .{node.attr}")
            self.generic_visit(node)

        def visit_Constant(self, node):  # noqa: N802
            if isinstance(node.value, str) and node.value in FORBIDDEN_NAMES:
                hit(node, f"string {node.value!r}")

        def visit_keyword(self, node):  # noqa: N802
            if node.arg and _slot(node.arg) and _contains_route(node.value):
                hit(node.value, f"{node.arg}={ROUTE!r}")
            self.generic_visit(node)

        def visit_Dict(self, node):  # noqa: N802
            for k, v in zip(node.keys, node.values):
                if k is not None and _slot(_text(k)) and _contains_route(v):
                    hit(v, f"{_text(k)}: {ROUTE!r}")
            self.generic_visit(node)

        def visit_Compare(self, node):  # noqa: N802
            operands = [node.left, *node.comparators]
            if any(_contains_route(o) for o in operands) and any(
                    not _contains_route(o) and _slot(_text(o)) for o in operands):
                hit(node, f"compared with {ROUTE!r}: {_text(node)[:80]}")
            self.generic_visit(node)

        def visit_Assign(self, node):  # noqa: N802
            targets = " ".join(_text(t) for t in node.targets)
            if _slot(targets) and _contains_route(node.value):
                hit(node, f"{targets} = ...{ROUTE!r}...")
            self.generic_visit(node)

        def visit_AnnAssign(self, node):  # noqa: N802
            if node.value is not None and _slot(_text(node.target)) and _contains_route(node.value):
                hit(node, f"{_text(node.target)} = ...{ROUTE!r}...")
            self.generic_visit(node)

        def visit_Return(self, node):  # noqa: N802
            if node.value is not None and func_stack and _slot(func_stack[-1]) and _contains_route(node.value):
                hit(node, f"{func_stack[-1]} returns {ROUTE!r}")
            elif isinstance(node.value, ast.Tuple) and any(_is_route(e) for e in node.value.elts):
                hit(node, f"returns a ({ROUTE!r}, ...) pair: {_text(node.value)[:80]}")   # (parent, mode)
            self.generic_visit(node)

        def visit_BoolOp(self, node):  # noqa: N802
            # entry.get("inherit_mode") or "summary"
            if any(_is_route(v) for v in node.values) and any(
                    not _is_route(v) and _slot(_text(v)) for v in node.values):
                hit(node, f"fallback to {ROUTE!r}: {_text(node)[:80]}")
            self.generic_visit(node)

        def visit_Call(self, node):  # noqa: N802
            # mapping.get("mode", "summary") / getattr(x, "_inherit_mode", None) or "summary"
            if any(_slot(_text(a)) for a in node.args) and any(_is_route(a) for a in node.args):
                hit(node, f"call {_text(node)[:80]}")
            self.generic_visit(node)

        def _seq(self, node):
            # A mode enumeration: a literal list/tuple/set carrying "fork" and the route.
            vals = {e.value for e in node.elts if isinstance(e, ast.Constant)}
            if "fork" in vals and ROUTE in vals:
                hit(node, f"mode enumeration {_text(node)[:80]}")
            self.generic_visit(node)

        visit_List = visit_Tuple = visit_Set = _seq

    V().visit(tree)
    return out


def _contains_route(node: ast.AST) -> bool:
    """The route string is a value *node* can evaluate to (a constant, or a branch of ``or``/``if``)."""
    if _is_route(node):
        return True
    if isinstance(node, ast.BoolOp):
        return any(_contains_route(v) for v in node.values)
    if isinstance(node, ast.IfExp):
        return _contains_route(node.body) or _contains_route(node.orelse)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_contains_route(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return any(v is not None and _contains_route(v) for v in node.values)
    return False


def _runtime_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "*.py"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    return [p for p in out.splitlines()
            if p and not p.startswith(_EXCLUDED_PREFIXES) and p not in _ALLOWED_FILES]


@pytest.mark.parametrize("snippet", [
    'delegate_task(goal=g, inherit_mode="summary")',
    'kw = {"inherit_mode": "summary"}',
    'mode = "summary"',
    'if mode == "summary": pass',
    'x = entry.get("inherit_mode") or "summary"',
    'def resolve_inherit_mode(a, b):\n    return "summary" if a else None',
    'INHERIT_MODES = ("fork", "branch", "summary")',
    '_MODE_ALIASES = {"fork": "fork", "summary": "summary"}',
    'p(enum=["fork", "branch", "summary"])',
    'route = "fold_live_parent"',
    'cfg.get("fork_enabled")',
    'def _fold_conversation_history_to_context(h, n):\n    return None',
    'child._inherit_mode = "summary"',
])
def test_detector_flags_every_route_shape(snippet):
    assert route_findings(snippet), snippet


@pytest.mark.parametrize("snippet", [
    'entry["summary"] = text',
    'out = {"summary": summary, "action": action}',
    'summary = result.get("summary") or ""',
    'log("a summary returns here")',
    'mode = "fork"',
    'x = {"inherit_mode": "fork", "summary": "done"}',
])
def test_detector_ignores_result_fields(snippet):
    assert not route_findings(snippet), snippet


def test_runtime_source_has_no_summary_route():
    findings: list[str] = []
    for rel in _runtime_files():
        try:
            source = (REPO / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            findings += route_findings(source, rel)
        except SyntaxError:
            continue
    assert not findings, "the deleted summary/fold route is named in runtime source:\n" + "\n".join(findings)
