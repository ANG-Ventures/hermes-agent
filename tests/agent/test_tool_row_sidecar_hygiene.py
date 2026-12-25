"""Source contract: whoever rewrites a tool message's ``content`` also deals with its ``api_content``.

A tool row can carry an ``api_content`` sidecar, the bytes sent live, and replay sends the sidecar INSTEAD of
``content`` (``agent.turn_context.substitute_api_content``). A rewrite that keeps the old sidecar is therefore
invisible to the model, and a redaction that keeps it still sends the secret (t_f8274214).

Every statement that gives an existing message dict new content must, in its own or an enclosing block, call
``drop_stale_api_content(<that dict>)`` or write the dict's ``api_content``; or say why it need not::

    msg["content"] = ...  # sidecar-exempt: <reason>            (this statement)
    # sidecar-exempt-module: <reason>                           (own line: every rewrite in the file)

The scan skips what cannot be a tool row: files that name neither ``"role"`` nor ``"tool_call_id"``, dicts the function built from a
literal, and code under an ``if role == "assistant"`` / after an ``if role != "assistant": continue``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROOTS = ("agent", "gateway", "tools", "plugins/context_engine", "tui_gateway")
OTHER_ROLES = {"user", "assistant", "system"}
MESSAGE_KEYS = {"role", "content", "reasoning", "reasoning_content", "tool_calls", "tool_call_id", "name", "timestamp"}
SQL_CONTENT = re.compile(r"UPDATE messages SET [^\"]*?\bcontent ?= ?", re.I)
EXEMPT = re.compile(r"# sidecar-exempt: \S.{9,}")
EXEMPT_MODULE = re.compile(r"^# sidecar-exempt-module: \S.{9,}", re.M)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _is_key(node, name: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == name


def _rewrites(node, content_names=frozenset()):
    """Source text of each dict ``node`` gives new content; ``None`` for a rebuilt copy."""
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            for sub in ast.walk(target):
                if isinstance(sub, ast.Subscript) and isinstance(sub.ctx, ast.Store) and (
                        _is_key(sub.slice, "content") or id(sub.slice) in content_names):
                    yield ast.unparse(sub.value)
    elif isinstance(node, ast.Dict):  # {**msg, "content": new}
        keys = node.keys
        at = next((i for i, k in enumerate(keys) if k is not None and _is_key(k, "content")), None)
        if at is not None and None in keys[:at] and not any(k is not None and _is_key(k, "api_content") for k in keys):
            yield None
    elif isinstance(node, ast.Call):
        named = {k.arg for k in node.keywords}
        if isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:  # dict(msg, content=new)
            if "content" in named and "api_content" not in named:
                yield None
        elif isinstance(node.func, ast.Attribute) and node.func.attr == "update":  # msg.update(content=new)
            for arg in node.args:
                if isinstance(arg, ast.Dict):
                    named |= {k.value for k in arg.keys if isinstance(k, ast.Constant)}
            if "content" in named and "api_content" not in named:
                yield ast.unparse(node.func.value)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr) and _new_content(node.right):  # msg | {...}
        yield None
    if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.BitOr) and _new_content(node.value):  # msg |= {...}
        yield ast.unparse(node.target)


def _new_content(node) -> bool:
    keys = {k.value for k in node.keys if isinstance(k, ast.Constant)} if isinstance(node, ast.Dict) else set()
    return "content" in keys and "api_content" not in keys


def _named_content(tree) -> set[int]:
    """ids of the names that hold the key ``"content"``: ``key = "content"`` or ``for key in ("content", ...)``.
    A loop over ``api_content`` as well rewrites the sidecar; one over ``text`` or ``query`` walks a content part or
    a tool call's arguments, not a message."""
    found = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, FUNCTIONS):
            continue
        names = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and _is_key(node.value, "content"):
                names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, ast.For) and isinstance(node.target, ast.Name) and isinstance(
                    node.iter, (ast.Tuple, ast.List)):
                keys = [k.value for k in node.iter.elts if isinstance(k, ast.Constant)]
                if "content" in keys and MESSAGE_KEYS.issuperset(keys):
                    names.add(node.target.id)
        found |= {id(n) for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id in names}
    return found


def _handles_sidecar(stmt, name: str) -> bool:
    """Is ``stmt`` itself (not something nested in a block of it) dealing with ``name``'s sidecar?"""
    if isinstance(stmt, ast.Assign):
        return any(isinstance(t, ast.Subscript) and _is_key(t.slice, "api_content") and ast.unparse(t.value) == name
                   for t in stmt.targets)
    call = stmt.value if isinstance(stmt, ast.Expr) else None
    if not isinstance(call, ast.Call) or not call.args:
        return False
    if isinstance(call.func, ast.Attribute) and call.func.attr == "pop":
        return _is_key(call.args[0], "api_content") and ast.unparse(call.func.value) == name
    return ast.unparse(call.func).endswith("drop_stale_api_content") and ast.unparse(call.args[0]) == name


def _role_test(test, op, join) -> bool:
    """``<role> <op> "assistant"`` as the whole test or an operand of its ``join``."""
    parts = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, join) else [test]
    return any(isinstance(p, ast.Compare) and isinstance(p.ops[0], op) and "role" in ast.unparse(p.left)
               and isinstance(p.comparators[0], ast.Constant) and p.comparators[0].value in OTHER_ROLES
               for p in parts)


def _is_literal(node) -> bool:
    return isinstance(node, ast.Dict) and None not in node.keys


def stale_sidecar_rewrites(source: str) -> list[tuple[int, str]]:
    if not re.search(r"""["'](role|tool_call_id)["']""", source) or EXEMPT_MODULE.search(source):
        return []
    tree, lines = ast.parse(source), source.splitlines()
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    hits, content_names = [], _named_content(tree)
    for node in ast.walk(tree):
        for name in _rewrites(node, content_names):
            stmt = node
            while not isinstance(stmt, ast.stmt):
                stmt = parent[stmt]
            if name is None and isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                name = ast.unparse(stmt.targets[0])  # new = {**msg, "content": ...}: the copy must be cleaned
            handled, child = False, stmt
            while not handled and not isinstance(child, (*FUNCTIONS, ast.Module)):
                above = parent[child]
                block = next((b for f in ("body", "orelse", "finalbody")
                              if isinstance(b := getattr(above, f, None), list) and child in b), [])
                handled = (
                    any(_handles_sidecar(s, name) for s in block)
                    or isinstance(above, ast.If) and block is above.body and _role_test(above.test, ast.Eq, ast.And)
                    or any(isinstance(s, ast.If) and isinstance(s.body[-1], (ast.Continue, ast.Return, ast.Raise))
                           and _role_test(s.test, ast.NotEq, ast.Or) for s in (block[:block.index(child)] if block else [])))
                child = above
            bound = [n for n in ast.walk(child) if isinstance(n, (ast.Assign, ast.AnnAssign))
                     and name in [ast.unparse(t) for t in (n.targets if isinstance(n, ast.Assign) else [n.target])]]
            if handled or not isinstance(node, (ast.Dict, ast.Call)) and bound and all(
                    _is_literal(n.value) for n in bound):
                continue
            if not any(EXEMPT.search(line) for line in lines[stmt.lineno - 1:stmt.end_lineno]):
                hits.append((node.lineno, name or ast.unparse(node)[:80]))
    return sorted(hits)


def test_every_rewrite_of_a_message_handles_its_sidecar():
    found = [f"{path.relative_to(REPO)}:{line} {name}"
             for root in ROOTS for path in sorted((REPO / root).rglob("*.py"))
             for line, name in stale_sidecar_rewrites(path.read_text(encoding="utf-8"))]
    assert not found, (
        "content rewritten but the api_content sidecar kept: replay would send the OLD text. Call "
        "agent.turn_context.drop_stale_api_content(msg) next to it, or add `# sidecar-exempt: <reason>`:\n"
        + "\n".join(found))


def stale_sidecar_sql(source: str) -> list[int]:
    """Lines of an ``UPDATE messages SET content = ...`` statement that does not set ``api_content`` too."""
    if "UPDATE messages" not in source:
        return []
    tree, lines = ast.parse(source), source.splitlines()
    parts = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr) or isinstance(node, ast.Constant) and isinstance(node.value, str) and (
                id(node) not in parts):
            text = ast.unparse(node)
            if SQL_CONTENT.search(text.replace("api_content", "")) and not re.search("api_content|clear_sidecar", text):
                if not any(EXEMPT.search(line) for line in lines[node.lineno - 1:node.end_lineno]):
                    hits.append(node.lineno)
    return hits


def test_every_sql_rewrite_of_message_content_handles_the_sidecar_column():
    found = [f"{path.relative_to(REPO)}:{line}" for path in sorted((REPO / "persistence").rglob("*.py"))
             for line in stale_sidecar_sql(path.read_text(encoding="utf-8"))]
    assert not found, "UPDATE of messages.content that keeps the api_content column:\n" + "\n".join(found)


@pytest.mark.parametrize("sql, red", [
    ('"UPDATE messages SET content = ? WHERE id = ?"', True),
    ('"UPDATE messages SET content=?, display_metadata=? WHERE id=?"', True),
    ('f"UPDATE messages SET active = 1, content = {marks}"', True),
    ('"UPDATE messages SET content = ?, api_content = NULL WHERE id = ?"', False),
    ('"UPDATE messages SET api_content = ? WHERE id = ?"', False),
    ('"UPDATE messages SET active = 0 WHERE id = ?"', False),
])
def test_the_sql_scan_goes_red_on_a_planted_update(sql, red):
    assert bool(stale_sidecar_sql(f"conn.execute({sql})")) is red


PLANTED = '''
def cap(messages):
    for msg in messages:
        if msg.get("role") == "tool":
            {body}
'''


@pytest.mark.parametrize("body, red", [
    ('msg["content"] = "short"', True),
    ('msg = {**msg, "content": "short"}', True),
    ('msg = dict(msg, content="short")', True),
    ('msg.update(content="short")', True),
    ('msg |= {"content": "short"}', True),
    ('msg = msg | {"content": "short"}', True),
    ('key = "content"; msg[key] = "short"', True),
    ('for key in ("content", "reasoning"): msg[key] = "short"', True),
    ('for key in ("content", "api_content"): msg[key] = "short"', False),
    ('msg = msg | {"content": "short"}; drop_stale_api_content(msg)', False),
    ('msg["content"] = "short"; drop_stale_api_content(other)', True),
    ('msg["content"] = "short"  # sidecar-exempt:', True),
    ('msg["content"] = "short"; drop_stale_api_content(msg)', False),
    ('msg = {**msg, "content": "short"}; msg.pop("api_content", None)', False),
    ('msg["content"] = "short"  # sidecar-exempt: fresh rows, no sidecar yet', False),
])
def test_the_scan_goes_red_on_a_planted_rewrite(body, red):
    assert bool(stale_sidecar_rewrites(PLANTED.format(body=body))) is red


def test_a_rewrite_in_an_except_or_match_arm_is_reported():
    assert stale_sidecar_rewrites('''
def f(msg, role):
    msg["role"]
    try:
        g()
    except ValueError:
        msg["content"] = "x"
    match role:
        case "tool":
            msg["content"] = "y"
''') == [(7, "msg"), (10, "msg")]


def test_a_drop_in_another_branch_does_not_count():
    assert stale_sidecar_rewrites('''
def f(msg, a):
    if msg["role"] == "tool" and a:
        msg["content"] = "x"
        drop_stale_api_content(msg)
    else:
        msg["content"] = "y"
''') == [(7, "msg")]
