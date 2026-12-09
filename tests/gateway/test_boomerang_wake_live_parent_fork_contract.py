"""Source contract (t_8e5ac5a5, owner 2026-12-08): a boomerang wake child of a LIVE parent is a fork.

AST over the wake route pickers:

1. ``gateway/kanban_boomerang_wake.py::resolve_parent`` returns the ``"summary"`` route only together
   with ``_db_parent(...)``, the session-DB rehydration used when NO live agent exists; every other
   return (a live agent, or a view cut from one) carries the literal ``"fork"``. Today's main fails
   both halves: ``return parent, "summary"`` for a busy parent, and ``entry.get("mode") or "fork"``
   for an idle one.
2. Every other place in the wake modules that sets or returns the ``"summary"`` literal as a route is
   listed in ``_OVERRIDE_FOLDS`` with its reason. They are the operator's wake-model / wake-effort
   overrides: another model or effort cannot read the parent's cache. They are not silent: at run
   time each one is a ``boomerang.live_parent_fold`` warning and counter tick
   (tools/delegate_tool_fork.py ``note_child_route``). Deleting the fold (t_cbd87e59) empties the list.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WAKE = ROOT / "gateway" / "kanban_boomerang_wake.py"
CHILD_ROUTE = ROOT / "gateway" / "kanban_wake_child_route.py"

# (file, enclosing function) -> count of "summary" route literals allowed there, and why.
# These folds stay as they are on main; card t_cbd87e59 deletes them with the fold route (ruling t_8e5ac5a5-r2 #5).
_OVERRIDE_FOLDS_CARD = "t_cbd87e59"
_OVERRIDE_FOLDS = {
    ("kanban_boomerang_wake.py", "_run_entry_scoped"): (
        2, "wake-effort / wake-model override: another effort or model cannot read the parent cache"),
    ("kanban_wake_child_route.py", "delegate_kwargs"): (
        1, "wake-model override runs on its own model as a fold"),
}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _func(tree: ast.Module, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def _is_summary(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "summary"


def _calls(node: ast.AST, name: str) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if (isinstance(fn, ast.Name) and fn.id == name) or (isinstance(fn, ast.Attribute) and fn.attr == name):
                return True
            if any(isinstance(a, ast.Name) and a.id == name for a in sub.args):   # asyncio.to_thread(_db_parent, ...)
                return True
    return False


def test_resolve_parent_folds_only_without_a_live_parent():
    fn = _func(_tree(WAKE), "resolve_parent")
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None]
    assert returns, "resolve_parent has no return"
    bad = []
    for ret in returns:
        assert isinstance(ret.value, ast.Tuple) and len(ret.value.elts) == 2, ast.unparse(ret)
        parent, mode = ret.value.elts
        if _calls(parent, "_db_parent"):
            continue   # no live agent: the session-DB rehydration (t_cbd87e59 owns this fold)
        if not (isinstance(mode, ast.Constant) and mode.value == "fork"):
            bad.append(f"line {ret.lineno}: {ast.unparse(ret)}")
    assert not bad, "resolve_parent returns a non-fork route for a live parent:\n" + "\n".join(bad)


def _summary_sites(path: Path) -> dict:
    """Per enclosing function: count of "summary" literals used as a route (assigned, returned, or
    passed as an ``inherit_mode`` value). Docstrings, log text and dict keys do not count."""
    tree = _tree(path)
    out: dict = {}

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else owner
            hit = 0
            if isinstance(child, ast.Assign) and _is_summary(child.value):
                hit = 1
            elif isinstance(child, ast.Return) and child.value is not None and (
                    _is_summary(child.value)
                    or (isinstance(child.value, ast.Tuple) and any(_is_summary(e) for e in child.value.elts))):
                hit = 1
            elif isinstance(child, ast.Dict):
                hit = sum(1 for k, v in zip(child.keys, child.values)
                          if isinstance(k, ast.Constant) and k.value in ("inherit_mode", "mode") and _is_summary(v))
            elif isinstance(child, ast.keyword) and child.arg in ("inherit_mode", "mode") and _is_summary(child.value):
                hit = 1
            if hit:
                out[(path.name, name)] = out.get((path.name, name), 0) + hit
            visit(child, name)

    visit(tree, "<module>")
    return out


def test_every_other_summary_route_is_a_declared_override():
    found = {**_summary_sites(WAKE), **_summary_sites(CHILD_ROUTE)}
    found.pop(("kanban_boomerang_wake.py", "resolve_parent"), None)   # checked above: the _db_parent fold
    allowed = {k: n for k, (n, _why) in _OVERRIDE_FOLDS.items()}
    assert found == allowed, (
        "a wake route picker sets the summary route outside the declared overrides; a live parent "
        f"must fork (t_8e5ac5a5). found={found} allowed={allowed}")


def test_each_declared_override_fold_names_the_card_that_deletes_it():
    """Ruling t_8e5ac5a5-r2 #5: an exempt fold is not silent. Its function in the source carries a line
    naming the card that deletes it, so the exemption reads where it lives, not only here."""
    missing = []
    for (fname, func), _ in _OVERRIDE_FOLDS.items():
        path = WAKE if fname == WAKE.name else CHILD_ROUTE
        src = ast.get_source_segment(path.read_text(encoding="utf-8"), _func(_tree(path), func)) or ""
        if _OVERRIDE_FOLDS_CARD not in src:
            missing.append(f"{fname}::{func}")
    assert not missing, f"override fold without a line naming {_OVERRIDE_FOLDS_CARD}: {missing}"
