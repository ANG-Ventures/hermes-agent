"""What the session hand-over's code can do, read from its syntax tree.

The hand-over of a chat between the gateway and the pool computers is checked by a TLA+ model (skill
``verify-session-placement``). A fault hides where the code can do a thing the model has no action for, so
``derive`` lists those things from the code itself, and ``test_handoff_action_set`` holds each against a
checked-in map to the model's actions.

There is no one registry to read: the session process dispatches on ``message["op"]`` in an ``if`` chain, the
gateway on ``op ==`` in another, the lease client calls its ``post`` with a path, and the placed file is written
from a dozen functions. ``/host`` has a registry (``_VERBS``) with one verb in it. So the read is of the syntax
tree, by rules that name no verb, op, frame or writer:

``slash``
    ``gateway/slash_host.py``: the keys of ``_VERBS``, every ``--flag`` constant, and every ``return`` of
    ``_reply`` and ``_handle_host_command`` (the answers a ``/host`` command can end in).
``to-session``
    What the gateway sends a session process: every dict display with an ``"op"`` key in
    ``fabric/session/stub.py``; and what the process takes: every branch of ``SessionHost.on_message``.
``from-session``
    What a session process asks the gateway: the first argument of every ``.request(...)`` call in
    ``fabric/session/host.py``; and what the gateway answers: every branch of ``SessionHosts._answer``.
``lease``
    The coordinator's calls: the first argument of every call of a name ``post`` or ``_post`` in
    ``fabric/lease/client.py``, ``fabric/session/stub.py`` and ``fabric/session/host.py``; every public method
    of ``LeaseClient``; every value a renewal's ``result`` is compared with.
``holder``
    The holder's check: every branch of ``ChatOwnership._outbound``, the members of the module's ``*_OPS``
    sets, the frame types it registers (``handlers.update``) and sends (dict displays with ``"type"``), its
    HTTP paths (``add_post``), the keys of the hold a session process sends and every ``"op"`` it puts in an
    action (``gateway/relay/holder_link.py``, ``fabric/session/host.py``).
``placed``
    Writes of the hand-over's files (``HANDOVER_FILES``). A *primitive* is a function of the two modules that
    own them (``OWNERS``) whose body writes a file. A *writer* is a primitive, or a function of those modules
    that names a writer. Every place that names a writer is an entry, as a call or as a value (``to_thread(_owe,
    ...)``), in those modules and in every module of the tree that imports from them. ``was_placed`` is apart
    (``placed-read``): it moves a file it cannot read aside, and a function is not a writer for reading through
    it. Beside those, every function outside the owners that names one of the files (``names-file``).

**Why a rule cannot miss one.** Each dispatcher is read whole, branch by branch: a new op is a new branch or a
changed test, and either is a new entry. What cannot be read as a constant is an entry of its own
(``<not a constant: ...>``), so a verb that is computed fails the test as an unmapped one does. A write of the
placed file has to name the file or call something that does; both are listed by name, not by a list kept here.
What the read does not see, and the test cannot catch: a file name put together at run time, a writer reached
through ``getattr`` or a table of functions, and a module outside ``fabric/`` and ``gateway/`` that speaks the
session process's protocol under another name. The sync loop and the receiver (``fabric/sync``,
``fabric/receiver``) are not read.
"""
from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[2]

SLASH = "gateway/slash_host.py"
STUB = "fabric/session/stub.py"
HOST = "fabric/session/host.py"
LEASE = "fabric/lease/client.py"
OWNERSHIP = "fabric/connector/ownership.py"
HOLDER_LINK = "gateway/relay/holder_link.py"
HOST_PIN = "gateway/host_pin.py"

#: The modules that own the hand-over's files: a function of theirs that writes a file is a primitive.
OWNERS = (STUB, HOST_PIN)
#: The constants that name the hand-over's files, in ``OWNERS``. Their values are read from the code.
HANDOVER_FILES = ("PLACED_FILE", "PLACED_DAMAGED", "SILENT_FILE", "UNSEEN_DIR", "MIRRORED_DIR", "MIRROR_LOCK")
#: Reads the placed file and moves one it cannot read aside. Its callers are listed, and are not writers for it.
MOVES_ASIDE = "was_placed"
#: Where a module that touches the hand-over's files can be: the roots the tree is searched under.
SEARCHED = ("fabric", "gateway", "hermes_cli", "cron", "tools", "agent", "plugins", "tui_gateway", "acp_adapter")

_WRITES = {"replace", "write_text", "write_bytes", "touch", "unlink", "mkdir", "rename", "rmdir"}
_NOT_CONSTANT = "<not a constant: {}>"


class Source:
    """The tree that is read: *root*, with the text of the files in *changed* (path -> text) in place of theirs.
    The test plants its unlisted verbs through *changed*."""

    def __init__(self, root: Path = REPO, changed: Optional[Mapping[str, str]] = None) -> None:
        self.root, self.changed = root, dict(changed or {})

    def text(self, path: str) -> str:
        return self.changed[path] if path in self.changed else (self.root / path).read_text(encoding="utf-8")


def _tree(root: Source, path: str) -> ast.Module:
    return ast.parse(root.text(path), filename=path)


def _constants(tree: ast.Module) -> dict[str, object]:
    """The module's own names for strings and sets of strings, tuple assignments too."""
    found: dict[str, object] = {}

    def value(node: ast.expr) -> object:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and isinstance(found.get(node.id), str):
            return found[node.id]
        if isinstance(node, ast.Attribute) and isinstance(found.get(node.attr), str):
            return found[node.attr]     # ``host_pin.PLACED_FILE``, when the other module was read first
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = value(node.left), value(node.right)
            return left + right if isinstance(left, str) and isinstance(right, str) else None
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset"
                and node.args and isinstance(node.args[0], (ast.Set, ast.List, ast.Tuple))):
            members = [value(element) for element in node.args[0].elts]
            return frozenset(members) if all(isinstance(member, str) for member in members) else None
        return None

    for statement in tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)) or statement.value is None:
            continue
        for target in (statement.targets if isinstance(statement, ast.Assign) else [statement.target]):
            if isinstance(target, ast.Name):
                pairs = [(target, statement.value)]
            elif isinstance(target, ast.Tuple) and isinstance(statement.value, ast.Tuple):
                pairs = list(zip(target.elts, statement.value.elts))
            else:
                pairs = []
            for name, node in pairs:
                if isinstance(name, ast.Name) and value(node) is not None:
                    found[name.id] = value(node)
    return found


def _functions(tree: ast.AST, prefix: str = "") -> Iterator[tuple[str, ast.AST]]:
    """(qualified name, node) of every function and method, nested ones too."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = f"{prefix}{node.name}"
            if not isinstance(node, ast.ClassDef):
                yield name, node
            yield from _functions(node, name + ".")
        else:
            yield from _functions(node, prefix)


def _own(function: ast.AST) -> Iterator[ast.AST]:
    """The nodes of *function*'s body that are not in a function nested in it."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))
        elif isinstance(node, ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))    # a lambda is part of the function that holds it


def _function(tree: ast.Module, name: str) -> ast.AST:
    return next(node for found, node in _functions(tree) if found == name)


def _text(node: ast.AST, limit: int = 110) -> str:
    text = " ".join(ast.unparse(node).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _said(node: ast.expr, constants: dict[str, object]) -> str:
    """The string *node* is, by itself or by a module constant; else the entry that says it is computed."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and isinstance(constants.get(node.id), str):
        return str(constants[node.id])
    return _NOT_CONSTANT.format(_text(node, 60))


def _branches(function: ast.AST) -> Iterator[str]:
    """Every ``if`` test of *function*, as written: a dispatcher is read whole."""
    for node in sorted((n for n in _own(function) if isinstance(n, ast.If)), key=lambda n: n.lineno):
        yield _text(node.test)


def _numbered(entries: list[str]) -> list[str]:
    """*entries*, a repeat marked ``#2``, ``#3``: two writes of one function are two entries."""
    seen: Counter[str] = Counter()
    out = []
    for entry in entries:
        seen[entry] += 1
        out.append(entry if seen[entry] == 1 else f"{entry} #{seen[entry]}")
    return out


# ---- the four rules of the wire ------------------------------------------------------------------------------------

def _slash(root: Source) -> list[str]:
    tree = _tree(root, SLASH)
    entries = []
    for statement in tree.body:
        target = statement.target if isinstance(statement, ast.AnnAssign) else (
            statement.targets[0] if isinstance(statement, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == "_VERBS" and isinstance(statement.value, ast.Dict):
            entries += [f"slash verb: {_said(key, {})}" for key in statement.value.keys if key is not None]
    flags = {node.value for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"--[a-z-]+", node.value)}
    entries += [f"slash flag: {flag}" for flag in sorted(flags)]
    for name in ("_reply", "GatewayHostCommandMixin._handle_host_command"):
        returns = sorted((n for n in _own(_function(tree, name)) if isinstance(n, ast.Return)), key=lambda n: n.lineno)
        entries += [f"slash {name.rpartition('.')[2]} returns: {_text(node.value, 70) if node.value else 'None'}"
                    for node in returns]
    return entries


def _ops_sent(tree: ast.Module, key: str = "op") -> Iterator[tuple[ast.Dict, ast.expr]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for name, value in zip(node.keys, node.values):
                if isinstance(name, ast.Constant) and name.value == key:
                    yield node, value


def _to_session(root: Source) -> list[str]:
    stub, host = _tree(root, STUB), _tree(root, HOST)
    sent = sorted({_said(value, _constants(stub)) for _node, value in _ops_sent(stub)})
    return ([f"to-session sends: {op}" for op in sent]
            + [f"to-session takes: {test}" for test in _branches(_function(host, "SessionHost.on_message"))])


def _from_session(root: Source) -> list[str]:
    stub, host = _tree(root, STUB), _tree(root, HOST)
    asked = sorted({_said(node.args[0], _constants(host)) if node.args else _NOT_CONSTANT.format("no argument")
                    for node in ast.walk(host) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute) and node.func.attr == "request"})
    return ([f"from-session asks: {op}" for op in asked]
            + [f"from-session answered: {test}" for test in _branches(_function(stub, "SessionHosts._answer"))])


def _lease(root: Source) -> list[str]:
    entries = []
    for path in (LEASE, STUB, HOST):
        tree = _tree(root, path)
        constants = _constants(tree)
        for node in ast.walk(tree):
            name = node.func if isinstance(node, ast.Call) else None
            called = name.id if isinstance(name, ast.Name) else name.attr if isinstance(name, ast.Attribute) else ""
            if called in ("post", "_post"):
                entries.append(f"lease call: {_said(node.args[0], constants) if node.args else '<no path>'}")
    client = _tree(root, LEASE)
    lease = next(node for node in client.body if isinstance(node, ast.ClassDef) and node.name == "LeaseClient")
    entries += [f"lease method: {node.name}" for node in lease.body
                if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")]
    for node in ast.walk(client):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Subscript) and isinstance(
                node.left.slice, ast.Constant) and node.left.slice.value == "result":
            entries += [f"lease renewal answered: {_said(other, {})}" for other in node.comparators]
    return sorted(set(entries))


def _holder(root: Source) -> list[str]:
    tree = _tree(root, OWNERSHIP)
    constants = _constants(tree)
    entries = [f"holder branch: {test}" for test in _branches(_function(tree, "ChatOwnership._outbound"))]
    for name, value in sorted(constants.items()):
        if name.endswith("_OPS") and isinstance(value, frozenset):
            entries += [f"holder {name}: {op}" for op in sorted(value)]
        if name.endswith("_OP") and isinstance(value, str):
            entries.append(f"holder {name}: {value}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "update" and _text(node.func.value).endswith("handlers"):
                entries += [f"holder takes frame type: {word.arg}" for word in node.keywords]
            if node.func.attr == "add_post":
                entries.append(f"holder http: {_said(node.args[0], constants)}")
        if isinstance(node, ast.Assign) and _text(node.targets[0]).startswith("server."):
            entries.append(f"holder plugs in: {_text(node.targets[0])}")
    entries += sorted({f"holder sends frame type: {_said(value, constants)}" for _node, value in _ops_sent(tree, "type")})
    link = _tree(root, HOLDER_LINK)
    for path, module in ((HOLDER_LINK, link), (HOST, _tree(root, HOST))):
        for node, value in _ops_sent(module):
            op = _said(value, _constants(module))
            entries.append(f"session process sends the holder: {op}")
            if path == HOLDER_LINK:
                entries += [f"hold carries: {_said(key, {})}" for key in node.keys
                            if key is not None and _said(key, {}) != "op"]
    return entries


# ---- the hand-over's files -----------------------------------------------------------------------------------------

def _writes_a_file(function: ast.AST) -> bool:
    for node in _own(function):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr in _WRITES:
            return True
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            mode = node.args[1] if len(node.args) > 1 else next(
                (word.value for word in node.keywords if word.arg == "mode"), None)
            if not isinstance(mode, ast.Constant) or set(str(mode.value)) & set("wax+"):
                return True
    return False


def _bound(function: ast.AST) -> set[str]:
    """The names *function* binds itself (parameters, assignments, loop and ``with`` targets): a local ``place``
    is not the module's ``place``."""
    bound = set()
    arguments = getattr(function, "args", None)
    if isinstance(arguments, ast.arguments):
        bound |= {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
        bound |= {arg.arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None}
    for node in _own(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
    return bound


class _Owner:
    """One owning module: its functions by qualified name, and who can be named how."""

    def __init__(self, root: Source, path: str) -> None:
        self.path, self.tree = path, _tree(root, path)
        self.functions = dict(_functions(self.tree))
        self.alias = path.rpartition("/")[2][:-3]       # ``host_pin``, ``stub``

    def resolve(self, qualified: str, node: ast.AST, bound: set[str], others: dict[str, "_Owner"]) -> Optional[tuple[str, str]]:
        """(module, qualified name) of the function of an owner that *node*, in function *qualified*, names."""
        if isinstance(node, ast.Name):
            scope = qualified
            while scope:        # a function nested in this one, or in one this one is nested in
                if scope in self.functions and f"{scope}.{node.id}" in self.functions:
                    return self.path, f"{scope}.{node.id}"
                scope = scope.rpartition(".")[0]
            if node.id in bound:
                return None
            if node.id in self.functions:
                return self.path, node.id
            for other in others.values():       # a name imported from the other owner
                if other is not self and node.id in other.functions and node.id in _imports(self.tree)[1]:
                    return other.path, node.id
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.value.id == "self":
                owner = qualified.split(".")[0]
                if f"{owner}.{node.attr}" in self.functions:
                    return self.path, f"{owner}.{node.attr}"
            for other in others.values():
                if node.value.id == other.alias and node.attr in other.functions:
                    return other.path, node.attr
        return None


def _owners(root: Source) -> dict[str, _Owner]:
    return {path: _Owner(root, path) for path in OWNERS}


def writers(root: Source) -> set[tuple[str, str]]:
    """(module, qualified name) of the functions that write the hand-over's files: the primitives, and every
    function of an owner that names a writer (until no more are found). ``MOVES_ASIDE`` is not one."""
    owners = _owners(root)
    found = {(path, name) for path, owner in owners.items() for name, node in owner.functions.items()
             if _writes_a_file(node) and name != MOVES_ASIDE}
    while True:
        grown = set(found)
        for path, owner in owners.items():
            for name, function in owner.functions.items():
                if name == MOVES_ASIDE or (path, name) in found:
                    continue
                bound = _bound(function)
                if any(owner.resolve(name, node, bound, owners) in found for node in _own(function)):
                    grown.add((path, name))
        if grown == found:
            return found
        found = grown


def _site(parents: dict[ast.AST, ast.AST], node: ast.AST) -> ast.AST:
    """The call *node* is part of (as what is called, or as a value passed), else *node* itself."""
    above = parents.get(node)
    while above is not None and not isinstance(above, (ast.Call, ast.stmt)):
        above = parents.get(above)
    return above if isinstance(above, ast.Call) else node


def _imports(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names *tree* has for the owning modules, and for what it imports from them."""
    modules, names = set(), set()
    owners = {path[:-3].replace("/", ".") for path in OWNERS}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = node.module or ""
            for alias in node.names:
                if f"{source}.{alias.name}" in owners:
                    modules.add(alias.asname or alias.name)
                elif source in owners:
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name.rpartition(".")[2] for alias in node.names if alias.name in owners}
    return modules, names


def _searched(root: Source) -> Iterator[str]:
    for top in SEARCHED:
        for path in sorted((root.root / top).rglob("*.py")) if (root.root / top).is_dir() else ():
            yield path.relative_to(root.root).as_posix()


def _outside(tree: ast.Module, text: str, owners: dict[str, _Owner], found: set[tuple[str, str]]):
    """A resolver for a module that owns none of the files: ``alias.name`` of an owner it imports, a name it
    imports from one, and, in a file that has a ``SessionHosts`` (``session_hosts(...)``), ``anything.method``
    for that class's public methods."""
    modules, names = _imports(tree)
    stub = owners[STUB]
    methods = {name.rpartition(".")[2] for name in stub.functions
               if name.startswith("SessionHosts.") and not name.rpartition(".")[2].startswith("_")
               } if "session_hosts" in text or "SessionHosts" in text else set()

    def resolve(node: ast.AST, bound: set[str]) -> Optional[tuple[str, str]]:
        if isinstance(node, ast.Name) and node.id in names and node.id not in bound:
            return next(((o.path, node.id) for o in owners.values() if node.id in o.functions), None)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.value.id in modules:
                return next(((o.path, node.attr) for o in owners.values()
                             if o.alias == node.value.id and node.attr in o.functions), None)
            if node.attr in methods and node.value.id != "self":
                return STUB, f"SessionHosts.{node.attr}"
        return None
    return resolve


def _placed(root: Source) -> list[str]:
    owners, found = _owners(root), writers(root)
    files = {name: value for owner in owners.values() for name, value in _constants(owner.tree).items()
             if name in HANDOVER_FILES and isinstance(value, str)}
    marks = ("host_pin", "session.stub", "session import stub", "session_hosts", "SessionHosts", *files.values())
    entries = []
    for path in _searched(root):
        text = root.text(path)
        if path not in owners and not any(mark in text for mark in marks):
            continue
        tree = owners[path].tree if path in owners else ast.parse(text, filename=path)
        outside = None if path in owners else _outside(tree, text, owners, found)
        top = ast.Module([node for node in tree.body
                          if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], [])
        for qualified, function in [*_functions(tree), ("<module>", top)]:
            parents = {child: parent for parent in ast.walk(function) for child in ast.iter_child_nodes(parent)}
            bound = _bound(function)
            sites: list[tuple[int, int, str]] = []
            for node in _own(function):
                named = outside(node, bound) if outside else owners[path].resolve(qualified, node, bound, owners)
                if named is None or named == (path, qualified):
                    continue
                kind = "placed read" if named[1] == MOVES_ASIDE else "placed write" if named in found else ""
                if kind:
                    site = _site(parents, node)
                    sites.append((getattr(site, "lineno", 0), getattr(site, "col_offset", 0),
                                  f"{kind}: {path}:{qualified} -> {_text(site)}"))
            entries += [entry for _line, _column, entry in sorted(set(sites))]
            if (path, qualified) in found and _writes_a_file(function):
                entries.append(f"placed primitive: {path}:{qualified}")
            if path not in owners:
                used = sorted({node.id if isinstance(node, ast.Name) else node.attr for node in _own(function)
                               if isinstance(node, (ast.Name, ast.Attribute))
                               and (node.id if isinstance(node, ast.Name) else node.attr) in files} | {
                    value for node in _own(function) if isinstance(node, ast.Constant) and isinstance(node.value, str)
                    for value in files.values() if value in node.value})
                entries += [f"names-file: {path}:{qualified} names {name}" for name in used]
    return entries


def derive(root: Optional[Source] = None) -> list[str]:
    """Every thing the hand-over's code can do, one line each, by the rules in this module's docstring."""
    root = root or Source()
    return _numbered([*_slash(root), *_to_session(root), *_from_session(root), *_lease(root), *_holder(root),
                      *_placed(root)])


#: The files ``derive`` reads by name; the ``placed`` rule reads more, under ``SEARCHED``.
READ = (SLASH, STUB, HOST, LEASE, OWNERSHIP, HOLDER_LINK, HOST_PIN)


if __name__ == "__main__":
    for line in derive():
        print(line)
