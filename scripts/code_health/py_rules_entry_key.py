"""HX020: a fallback entry's own key used without its endpoint (``py_rules.CHECKERS``).

``agent.auxiliary_chain_entry.pair_entry_key`` chooses an entry's key and the endpoint that key belongs to in one
step. A path that reads the key by itself leaves the URL to a router, which pairs it with the stored key's endpoint,
a pool row's proxy or the main model's relay. Two shapes are flagged:

* a call of ``resolve_entry_api_key`` (or ``_fallback_entry_api_key``) outside ``pair_entry_key`` and ``ALLOWED``;
* ``explicit_api_key`` (keyword, dict key or subscript) given such a call, in any function, or ``x.get("api_key")`` /
  ``x["api_key"]`` where the function never binds ``x`` from ``pair_entry_key`` or ``own_route_entry``.

``ALLOWED`` holds the functions that read an entry's key without choosing where it goes: key refresh after a
rotation, redaction, the context-length probe, and a route already resolved by a paired reader.

Known limit: the rule matches these names inside one function. A caller that copies the key to a variable first, or
hands the entry to a helper that reads ``api_key`` under another name, gets past it. ``_resolve_task_provider_model``
does: it pairs an ``auxiliary.<task>`` block's own key with ``pair_task_key``, except for ``vision`` and Z.AI, still unpaired.
The path-by-provider matrix in ``tests/agent/test_keyed_fallback_entry_endpoint.py`` covers behaviour, for the paths
listed there.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator

from scripts.code_health.py_ast import _FUNCS, Ctx, _call_name

KEY_READERS = frozenset({"resolve_entry_api_key", "_fallback_entry_api_key"})
PAIRERS = frozenset({"pair_entry_key", "own_route_entry"})
ALLOWED = {
    "_fallback_entry_api_key": "the reader pair_entry_key calls: it adds the main runtime's callable key",
    "_context_too_small": "context-length probe of a client that is already built",
    "resolve_compression_fallback_route": "names the key of a client _resolve_fallback_entry built, with that client's URL",
    "bind_route_entry": "remembers the key of the bound route, so a credential refresh keeps it",
    "try_activate_fallback": "remembers the key of the bound route, so a credential refresh keeps it",
    "_refresh_explicit_route_key": "re-reads a rotated key_env for the endpoint already in use",
    "answered_402_this_turn": "compares the key with the refused route's; nothing is sent",
    "check_entry_live": "redacts the key from the printed verdict",
}


def _last(call: ast.Call) -> str:
    return _call_name(call).rsplit(".", 1)[-1]


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """Every node of ``function`` outside the functions defined in it, which are judged on their own."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _FUNCS):
            stack.extend(ast.iter_child_nodes(node))


def _paired_names(nodes: list[ast.AST]) -> set[str]:
    names = set()
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and isinstance(node.value, ast.Call) \
                and _last(node.value) in PAIRERS:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names |= {target.id for target in targets if isinstance(target, ast.Name)}
    return names


def _is_text(node: ast.AST, text: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == text


def _explicit_keys(node: ast.AST) -> Iterator[ast.expr]:
    """The values ``node`` gives to ``explicit_api_key``."""
    if isinstance(node, ast.keyword) and node.arg == "explicit_api_key":
        yield node.value
    elif isinstance(node, ast.Dict):
        yield from (value for key, value in zip(node.keys, node.values)
                    if key is not None and _is_text(key, "explicit_api_key"))
    elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Subscript) and _is_text(target.slice, "explicit_api_key") for target in node.targets):
        yield node.value


def _entry_key_read(node: ast.AST) -> ast.AST | None:
    """The ``x`` of ``x.get("api_key")`` or ``x["api_key"]``."""
    if isinstance(node, ast.Subscript) and _is_text(node.slice, "api_key"):
        return node.value
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and _is_text(node.args[0], "api_key")):
        return node.func.value
    return None


def _reads_unpaired_key(value: ast.AST, paired: set[str]) -> bool:
    for node in ast.walk(value):
        if isinstance(node, ast.Call) and _last(node) in KEY_READERS:
            return True
        owner = _entry_key_read(node)
        if owner is not None and not (isinstance(owner, ast.Name) and owner.id in paired):
            return True
    return False


def unpaired_entry_key(tree: ast.Module, ctx: Ctx) -> Iterable[int]:
    lines = set()
    for scope in [tree, *(node for node in ast.walk(tree) if isinstance(node, _FUNCS))]:
        nodes = list(_own_nodes(scope))
        name = getattr(scope, "name", "")
        paired = _paired_names(nodes)
        for node in nodes:
            if isinstance(node, ast.Call) and _last(node) in KEY_READERS and name not in ALLOWED and name not in PAIRERS:
                lines.add(node.lineno)
            lines.update(value.lineno for value in _explicit_keys(node) if _reads_unpaired_key(value, paired))
    return sorted(lines)
