#!/usr/bin/env python3
"""Ratchet raw kanban board access in the runtime: no new or wider access without a reviewed exception.

The kanban verbs (``hermes kanban ...``, the ``kanban_*`` tools and the public functions of the
SQLite store modules) are the one supported way to read and write a board. This lint finds code
in the shipped runtime that goes around them, records today's uses as reviewed exceptions keyed by
CALL SITE (file + enclosing function + operation), and fails when a site gains an access it did
not have. It is a ratchet over source text, not a sandbox: see "Residuals" below.

What counts as raw board access (one finding per occurrence, counted per call site):

* ``connect:<name>``   a call that opens a board: a store opener (``connect``, ``connect_closing``,
  ``_connect_readonly`` ... reached through a store-module alias, a ``from ... import`` name, or
  any receiver for ``connect_closing``), ``sqlite3.connect`` in a module or function that names a
  board table or board path, or a call to a scanned function that hands a board handle out
  (a wrapper around an allowlisted opener is itself an opener, to a fixpoint). Wrappers are
  matched by function name, also through ``from ... import name as alias``; a same-named
  function elsewhere is over-reported, never missed. Relative imports are resolved.
* ``read:<table>`` / ``write:<table>``  SQL text naming a board table, in any non-docstring string
  constant or f-string, wherever it is (inline in ``execute``, a module constant, an argument to
  a helper that runs it). Comments and docstrings are not code and are not counted.
* ``exec``             ``execute``/``executemany``/``executescript`` on a board handle this
  function opened (through aliases and ``cursor()``), whatever the SQL.
* ``dynamic``          ``execute*`` whose SQL is not a constant (interpolated f-string, ``+``,
  ``%``, ``.format``, an unresolved name) on a board handle, or in a function that otherwise
  touches a board.
* ``unparseable``      a scanned file with a board signal in its text that does not parse (it
  would otherwise pass unread). A file with no signal is not parsed at all (speed); it can only
  reach a board through a wrapper, and is parsed once a wrapper's name appears in it.
* ``escape:<callee>``  a board handle this function opened, passed to anything other than a
  public store function (``kb.create_task(conn, ...)`` is the supported verb path and passes),
  or returned / yielded (``escape:return`` / ``escape:yield``).

The store implementation itself (``core`` in the exceptions file: the modules that ARE the SQLite
store) is not scanned; every other module under ``roots`` is. ``tests/`` and ``scripts/`` are not
runtime and are not scanned.

Exceptions file (``scripts/kanban_board_access_exceptions.json``): ``sites`` maps
``<path>::<qualname>`` to ``{"findings": {kind: count}, "approved": "<ref>"}``. A finding above its
site's count fails. With ``--base-ref`` (CI on a pull request) the file itself is graded against the
base copy: a new site, a new kind or a higher count must carry an ``approved`` reference that is
new in this change and is not ``legacy-baseline``; a new ``core`` module likewise; a dropped root
fails. So the list only shrinks unless a reviewer stamps a widening by name.

Residuals (not caught, by design of a source lint): code outside ``roots`` and out-of-tree code
(plugins installed elsewhere, ``scripts/``, interactive ``sqlite3`` shells); opens through
``getattr``/``importlib`` with a computed name; a board path handed to a generic SQLite opener in a
module that never names a board table or path; dynamic SQL on a handle received as a parameter
in a function with no other board evidence; aliasing through containers, attributes or globals;
SQL whose only board signal is spelled with an escape sequence in a file with no other signal; a
module SQL constant passed to a helper that runs it (only a direct ``execute`` charges the caller).

Usage:
  python3 scripts/check_kanban_board_access.py [--base-ref REF]      rc 0 green, 1 red, 2 bad config
  python3 scripts/check_kanban_board_access.py --ratchet             lower counts / drop sites that shrank
  python3 scripts/check_kanban_board_access.py --approve REF SITE..  record SITE's current findings under REF
  python3 scripts/check_kanban_board_access.py --print-findings      current findings, one site per line
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import warnings
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCEPTIONS_REL = "scripts/kanban_board_access_exceptions.json"
LEGACY = "legacy-baseline"

BOARD_TABLES = (
    "tasks", "task_links", "task_comments", "task_events", "task_runs", "task_attachments",
    "task_status_audit", "task_workspace_survivors", "kanban_notify_subs", "lane_model_overrides",
    "workspace_mount_roots", "sign_grants", "obligations", "kanban_initialization",
    # the failure-ownership schema, installed on every board by board init
    "failure_authority", "failure_bindings", "failure_episodes", "failure_keys", "failure_memberships",
    "failure_observations", "failure_producers", "failure_receipts", "failure_transitions",
    "failure_unresolved", "failure_write_context",
)
# SQLite accepts "tasks", `tasks` and [tasks] as well as the bare name; ``tasks.py`` is a file name.
_T = r"[\"`\[]?(" + "|".join(BOARD_TABLES) + r")[\"`\]]?(?![\w.])"
_WRITE_RES = [re.compile(p, re.I) for p in (
    r"\binsert\s+(?:or\s+\w+\s+)?into\s+(?:main\.)?" + _T,
    r"\breplace\s+into\s+(?:main\.)?" + _T,
    r"\bupdate\s+(?:or\s+\w+\s+)?(?:main\.)?" + _T + r"(?:\s+(?:as\s+)?(?!set\b)\w+)?\s+set\b",
    r"\bdelete\s+from\s+(?:main\.)?" + _T,
    r"\b(?:alter|drop)\s+table\s+(?:if\s+exists\s+)?(?:main\.)?" + _T,
    r"\bcreate\s+(?:temp\w*\s+)?table\s+(?:if\s+not\s+exists\s+)?(?:main\.)?" + _T,
    r"\bcreate\s+(?:unique\s+)?(?:index|trigger)\b[^;]*?\bon\s+(?:main\.)?" + _T,
)]
_SELECT = re.compile(r"\bselect\b", re.I)
_READ_RE = re.compile(r"(?<!delete\s)\b(?:from|join)\s+(?:main\.)?" + _T, re.I)
_DELETE_FROM = re.compile(r"\bdelete\s+from\s+(?:main\.)?" + _T, re.I)
_BOARD_PATH_TEXT = re.compile(r"kanban\.db\b")
BOARD_PATH_CALLS = frozenset({"kanban_db_path", "_kanban_db_path"})

# Store adapter classes defined in a core module: ``kb.SqliteRecordStore(conn).get_task(tid)``
# forwards to the public store functions on the handle the caller already holds, so building one
# is the supported verb path, not an escape. Only these names: any other class given a handle is
# graded like any other call.
STORE_ADAPTERS = frozenset({"SqliteRecordStore"})

# Openers in the store modules (reached through an alias of a core module or a from-import).
CORE_OPENERS = frozenset({
    "connect", "connect_closing", "_connect_readonly", "_open_configured", "_open_initialized_with_retry",
    "_sqlite_connect", "_connect_delegated_child", "_post_commit_open", "init_db", "connect_readonly",
})
ANY_RECEIVER_OPENERS = frozenset({"connect_closing"})  # distinctive enough to match on any receiver
# Generic SQLite openers outside the store: an open only where the module or function names a board.
GENERIC_OPENERS = frozenset({"connect_tracked"})
EXEC_METHODS = frozenset({"execute", "executemany", "executescript"})
# Calls a handle may be passed to without escaping: wrappers that only manage its lifetime.
BENIGN_CALLEES = frozenset({"closing", "nullcontext", "isinstance", "id", "type", "repr", "bool"})


_ANY_TABLE = re.compile(r"(?:(?<![\w.])|(?<=\bmain\.))" + _T, re.I)
# Every finding needs one of these in the module text, or a call to a wrapper found later.
_SIGNAL = re.compile(r"kanban|connect_closing|\b(?:from|join|into|update|table|on)\s+(?:main\.)?" + _T
                     + r"|[rRbBuUfF]{0,2}['\"]{1,3}\s*" + _T, re.I)


def _sql_kinds(text: str) -> list:
    if not _ANY_TABLE.search(text):
        return []
    kinds = []
    for rx in _WRITE_RES:
        kinds += ["write:" + m.group(1).lower() for m in rx.finditer(text)]
    if _SELECT.search(text):
        deletes = {m.start(1) for m in _DELETE_FROM.finditer(text)}
        kinds += ["read:" + m.group(1).lower() for m in _READ_RE.finditer(text) if m.start(1) not in deletes]
    return kinds


def _joined_text(node: ast.JoinedStr) -> str:
    return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else " {} "
                   for v in node.values)


def _terminal(func: ast.AST):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _docstring_nodes(tree: ast.AST) -> set:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                out.add(id(body[0].value))
        # A bare string statement anywhere is a comment, not code.
        if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Constant, ast.JoinedStr)):
            out.add(id(node.value))
    return out


def _absolute_module(rel: str, node: ast.ImportFrom) -> str:
    """``from .kanban_db import x`` in ``hermes_cli/foo.py`` -> ``hermes_cli.kanban_db``."""
    if not node.level:
        return node.module or ""
    pkg = rel[:-3].split("/")[:-1]  # the package holding the file (also right for __init__.py)
    if node.level > 1:
        pkg = pkg[:-(node.level - 1)] if node.level - 1 <= len(pkg) else []
    return ".".join(pkg + ([node.module] if node.module else []))


class _Module:
    """One scanned file: imports, module-level evidence and the scopes (functions + module body)."""

    def __init__(self, rel: str, tree: ast.Module, core_mods: set):
        self.rel, self.tree = rel, tree
        self.core_aliases, self.core_names, self.core_imported = set(), set(), set()
        self.sqlite_aliases, self.sqlite_connect_names, self.from_alias = set(), set(), {}
        self.const_sql: dict = {}  # module-level SQL constant name -> its board kinds
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name in core_mods:
                        self.core_aliases.add(a.asname or a.name)  # dotted name: matched via unparse
                    if a.name == "sqlite3":
                        self.sqlite_aliases.add(a.asname or "sqlite3")
            elif isinstance(node, ast.ImportFrom):
                module = _absolute_module(rel, node)
                for a in node.names:
                    if a.asname:
                        self.from_alias[a.asname] = a.name  # a wrapper imported under another name
                    full = (module + "." if module else "") + a.name
                    if module in core_mods:
                        self.core_imported.add(a.asname or a.name)
                    if full in core_mods:
                        self.core_aliases.add(a.asname or a.name)
                    elif module in core_mods and a.name in CORE_OPENERS:
                        self.core_names.add(a.asname or a.name)
                    if module == "sqlite3" and a.name == "connect":
                        self.sqlite_connect_names.add(a.asname or a.name)
        self.docstrings = _docstring_nodes(tree)
        self.board_evidence = False  # set after the text pass


def _scopes(tree: ast.Module) -> list:
    """[(qualname, node, own_nodes)]: the module body, each class body and each function, every
    node owned by its innermost scope (one walk of the tree)."""
    scopes = [("<module>", tree, [])]
    stack = [(child, 0, "") for child in ast.iter_child_nodes(tree)]
    while stack:
        n, owner, prefix = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # decorators, defaults and bases run in the enclosing scope
            for sub in n.decorator_list + ([] if isinstance(n, ast.ClassDef) else
                                           n.args.defaults + [d for d in n.args.kw_defaults if d]):
                stack.append((sub, owner, prefix))
            scopes.append((prefix + n.name, n, []))
            idx = len(scopes) - 1
            for child in n.body:
                stack.append((child, idx, prefix + n.name + "."))
            continue
        scopes[owner][2].append(n)
        for child in ast.iter_child_nodes(n):
            stack.append((child, owner, prefix))
    return scopes


def _module_constant_qual(tree: ast.Module) -> dict:
    """id(string node) -> constant name, for module-level ``NAME = "..."`` SQL constants."""
    out = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if names and node.value is not None:
                for sub in ast.walk(node.value):
                    out[id(sub)] = names[0]
    return out


def _str_constant_names(nodes) -> tuple:
    """(names assigned only plain string constants, names bound to anything else) in ``nodes``."""
    good, bad = set(), set()
    for node in nodes:
        if isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr, ast.For, ast.comprehension)):
            for t in ast.walk(node.target):
                if isinstance(t, ast.Name):
                    bad.add(t.id)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                for t in ast.walk(item.optional_vars) if item.optional_vars is not None else ():
                    if isinstance(t, ast.Name):
                        bad.add(t.id)
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    v = node.value
                    if isinstance(v, ast.Constant) and isinstance(v.value, str):
                        good.add(t.id)
                    else:
                        bad.add(t.id)
                else:
                    for sub in ast.walk(t):
                        if isinstance(sub, ast.Name):
                            bad.add(sub.id)
    return good - bad, bad


class Scanner:
    def __init__(self, root: Path, roots: list, core: list):
        self.root, self.roots, self.core = root, roots, set(core)
        self.core_mods = {c[:-3].replace("/", ".") for c in core if c.endswith(".py")}
        self.core_public = set()
        for c in core:
            p = root / c
            if p.is_file():
                t = ast.parse(p.read_text(encoding="utf-8-sig"))
                self.core_public |= {n.name for n in t.body  # public verbs only, never _helpers
                                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                                     and not n.name.startswith("_")}
                # the record adapter built on the caller's handle is the same verb path (S1-B/S1-C)
                self.core_public |= {n.name for n in t.body
                                     if isinstance(n, ast.ClassDef) and n.name in STORE_ADAPTERS}

    def files(self) -> list:
        out = []
        for r in self.roots:
            p = self.root / r
            if "*" in r:
                out += [f for f in self.root.glob(r) if f.is_file() and f.suffix == ".py"]
            elif p.is_file() and p.suffix == ".py":
                out.append(p)
            elif p.is_dir():
                out += [f for f in p.rglob("*.py") if "__pycache__" not in f.parts]
        rels = sorted({f.relative_to(self.root).as_posix() for f in out})
        return [r for r in rels if r not in self.core]

    def scan(self, sources: dict | None = None) -> dict:
        """-> {site: Counter(kind -> n)}. ``sources`` (rel -> text) overrides the tree (tests)."""
        rels = sorted(sources) if sources is not None else self.files()
        texts = {rel: sources[rel] if sources is not None else (self.root / rel).read_text(encoding="utf-8-sig")
                 for rel in rels}
        # A module with no board signal in its text can only reach a board through a wrapper
        # found later; it is parsed when a wrapper's name appears in it (parsing is the cost).
        pending = {rel for rel, t in texts.items() if not _SIGNAL.search(t)}
        # rel -> (sites fixed by its text, [(qual, kinds, opens a board, call names)]). No syntax tree is kept (all of
        # them were 1 GiB): a file is parsed again in the rare round that finds a wrapper it calls.
        found: dict = {}
        derived: set = set()
        todo = [rel for rel in rels if rel not in pending]
        while True:
            for rel in todo:
                found[rel] = self._file(rel, texts[rel], derived)
            new = {qual.rsplit(".", 1)[-1] for _, units in found.values() for qual, _, opens, _ in units if opens} - derived
            if not new:
                break
            derived |= new
            word = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(new))) + r")\b")
            todo = [rel for rel in rels if (word.search(texts[rel]) if rel in pending
                                            else any(calls & new for *_, calls in found[rel][1]))]
            pending.difference_update(todo)
        result: dict = {}
        for site, kinds in [f for fixed, _ in found.values() for f in fixed] + \
                [(f"{rel}::{qual}", k) for rel, (_, units) in found.items() for qual, k, *_ in units]:
            if kinds:  # same-named scopes in one file (conditional defs) share one site
                result.setdefault(site, Counter()).update(kinds)
        return result

    # -- per module --------------------------------------------------------------------------
    def _file(self, rel: str, text: str, derived: set) -> tuple:
        units: list = []
        fixed = self._load(rel, text, units)
        out = []
        for m, qual, node, nodes, kinds, calls in units:
            opens = self._scan_scope(m, qual, node, nodes, kinds, derived)
            out.append((qual, kinds, opens, calls))
        return fixed, out

    def _load(self, rel: str, text: str, units: list) -> list:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # invalid escapes in scanned files are not ours
                tree = ast.parse(text)
        except SyntaxError:
            # A file the lint cannot read must not pass by being skipped.
            return [(f"{rel}::<module>", Counter({"unparseable": 1}))]
        return self._prepare(_Module(rel, tree, self.core_mods), units)

    def _prepare(self, m: _Module, units: list) -> list:
        const_qual = _module_constant_qual(m.tree)
        # SQL text, attributed to the scope that holds it (module constants: their name).
        scope_list = _scopes(m.tree)
        m.str_names = _str_constant_names(scope_list[0][2])[0]  # module-level string constants
        # The literal parts of an f-string are read once, as the whole f-string.
        fstring_parts = {id(v) for _q, _n, nodes in scope_list for n in nodes
                         if isinstance(n, ast.JoinedStr) for v in n.values}
        texts: dict = {}
        for qual, _node, nodes in scope_list:
            for n in nodes:
                if id(n) in m.docstrings or id(n) in fstring_parts:
                    continue
                if isinstance(n, ast.JoinedStr):
                    kinds = _sql_kinds(_joined_text(n))
                elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                    kinds = _sql_kinds(n.value)
                else:
                    continue
                if not kinds:
                    continue
                key = const_qual.get(id(n), qual) if qual == "<module>" else qual
                texts.setdefault(key, Counter()).update(kinds)
        m.board_evidence = bool(texts) or any(
            (isinstance(n, ast.Constant) and isinstance(n.value, str) and _BOARD_PATH_TEXT.search(n.value)
             and id(n) not in m.docstrings)
            or (isinstance(n, ast.Call) and _terminal(n.func) in BOARD_PATH_CALLS)
            for n in ast.walk(m.tree))
        fixed = []
        quals = {q for q, _, _ in scope_list}
        for key, c in texts.items():
            if key not in quals:  # a module-level SQL constant: its own site, keyed by its name
                fixed.append((f"{m.rel}::{key}", c))
                m.const_sql[key] = c  # and each execution of it is charged again where it runs
        for qual, node, nodes in scope_list:
            calls = {_terminal(n.func) for n in nodes if isinstance(n, ast.Call)}
            calls |= {m.from_alias[c] for c in calls if c in m.from_alias}  # wrappers imported as aliases
            units.append((m, qual, node, nodes, Counter(texts.get(qual, ())), calls))
        return fixed

    def _is_opener(self, m: _Module, call: ast.Call, derived: set, fn_evidence: bool):
        f = call.func
        name = _terminal(f)
        if name is None:
            return None
        if isinstance(f, ast.Attribute):
            recv = ast.unparse(f.value)
            if name in CORE_OPENERS and recv in m.core_aliases:
                return name
            if name == "connect" and recv in m.sqlite_aliases:
                return "sqlite3" if (m.board_evidence or fn_evidence) else None
        elif name in m.core_names:
            return name
        elif name in m.sqlite_connect_names:
            return "sqlite3" if (m.board_evidence or fn_evidence) else None
        if name in ANY_RECEIVER_OPENERS or name in derived:
            return name
        if m.from_alias.get(name, name) in GENERIC_OPENERS and (m.board_evidence or fn_evidence):
            return m.from_alias.get(name, name)
        if isinstance(f, ast.Name) and m.from_alias.get(name) in derived:
            return m.from_alias[name]  # a wrapper imported under another name
        return None

    def _scan_scope(self, m, qual, node, nodes, kinds: Counter, derived) -> bool:
        # A name is a constant here only if this scope binds it to a string, or does not bind it
        # at all and the module does (a parameter or other local binding shadows the module).
        local_good, local_bad = _str_constant_names(nodes)
        params = set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            params = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs + [a.vararg, a.kwarg] if x}
        shadowed = local_bad | params | local_good
        if qual == "<module>":
            str_names, module_sql = m.str_names, dict(m.const_sql)
        else:
            str_names = (local_good - local_bad - params) | (m.str_names - shadowed)
            module_sql = {k: v for k, v in m.const_sql.items() if k not in shadowed}
        fn_evidence = bool(kinds) or any(
            isinstance(n, ast.Call) and _terminal(n.func) in BOARD_PATH_CALLS for n in nodes)
        bound: set = set()
        opener_calls = {}
        for n in nodes:
            if isinstance(n, ast.Call):
                o = self._is_opener(m, n, derived, fn_evidence)
                if o:
                    opener_calls[id(n)] = o
        kinds.update("connect:" + o for o in opener_calls.values())

        def holds_handle(expr) -> bool:
            if expr is None:
                return False
            if isinstance(expr, ast.Name):
                return expr.id in bound
            if isinstance(expr, ast.Call):
                if id(expr) in opener_calls:
                    return True
                f = expr.func
                if isinstance(f, ast.Attribute) and f.attr == "cursor" and holds_handle(f.value):
                    return True
                if _terminal(f) in BENIGN_CALLEES:
                    return any(holds_handle(a) for a in expr.args)
            if isinstance(expr, ast.IfExp):
                return holds_handle(expr.body) or holds_handle(expr.orelse)
            if isinstance(expr, ast.Await):
                return holds_handle(expr.value)
            return False

        tuple_bound: set = set()

        def bind(target):
            if isinstance(target, ast.Name):
                bound.add(target.id)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for e in target.elts:
                    bind(e)
                    if isinstance(e, ast.Name):
                        tuple_bound.add(e.id)
            elif isinstance(target, ast.Starred):
                bind(target.value)

        # Handle flow: iterate to a fixpoint over assignments / with-items in source order.
        ordered = sorted((n for n in nodes if hasattr(n, "lineno")), key=lambda n: (n.lineno, n.col_offset))
        for _ in range(3):
            before = len(bound)
            for n in ordered:
                if isinstance(n, ast.Assign) and holds_handle(n.value):
                    for t in n.targets:
                        bind(t)
                elif isinstance(n, (ast.AnnAssign, ast.NamedExpr)) and holds_handle(n.value):
                    bind(n.target)
                elif isinstance(n, (ast.With, ast.AsyncWith)):
                    for item in n.items:
                        if item.optional_vars is not None and holds_handle(item.context_expr):
                            bind(item.optional_vars)
            if len(bound) == before:
                break

        touches = bool(kinds) or bool(bound) or any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in EXEC_METHODS
            and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in module_sql for n in nodes)
        hands_out = False
        for n in nodes:
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr in EXEC_METHODS:
                    on_handle = holds_handle(f.value)
                    if on_handle:
                        kinds["exec"] += 1
                    sql = n.args[0] if n.args else None
                    if isinstance(sql, ast.Name) and sql.id in module_sql:
                        kinds.update(module_sql[sql.id])  # a board SQL constant run here
                    constant = (isinstance(sql, ast.Constant) and isinstance(sql.value, str)) or \
                        (isinstance(sql, ast.Name) and sql.id in str_names) or \
                        (isinstance(sql, ast.JoinedStr) and all(isinstance(v, ast.Constant) for v in sql.values))
                    if not constant and (on_handle or touches):
                        kinds["dynamic"] += 1
                    continue
                name = _terminal(f)
                if isinstance(f, ast.Attribute) and holds_handle(f.value):
                    recv = f.value.id if isinstance(f.value, ast.Name) else None
                    if recv not in tuple_bound or name in self.core_public:
                        continue  # a method on the handle itself, or a public verb on the opener's module
                    # else: ``kb._private(conn)`` on a tuple item: graded below like any call
                if name in BENIGN_CALLEES or id(n) in opener_calls:
                    continue
                if isinstance(f, ast.Attribute) and name in self.core_public \
                        and ast.unparse(f.value) in m.core_aliases:
                    continue  # supported verb: a public store function given the handle
                if isinstance(f, ast.Name) and name in m.core_imported \
                        and m.from_alias.get(name, name) in self.core_public:
                    continue  # the same, imported by name
                args = list(n.args) + [k.value for k in n.keywords]
                for a in args:
                    if isinstance(a, ast.Starred):
                        a = a.value
                    if holds_handle(a):  # a bound name, or an opener / cursor passed inline
                        kinds["escape:" + (name or "<call>")] += 1
            elif isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and holds_handle(n.value):
                kinds["escape:" + ("return" if isinstance(n, ast.Return) else "yield")] += 1
                hands_out = True
            elif isinstance(n, (ast.Return, ast.Yield)) and isinstance(n.value, ast.Tuple) \
                    and any(holds_handle(e) for e in n.value.elts):
                kinds["escape:" + ("return" if isinstance(n, ast.Return) else "yield")] += 1
                hands_out = True
        return hands_out and qual != "<module>"


# -- exceptions file ---------------------------------------------------------------------------
def load_exceptions(doc: dict):
    roots, core, sites = doc.get("roots"), doc.get("core"), doc.get("sites")
    if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
        raise ValueError("roots must be a list of repo-relative paths")
    if not isinstance(core, dict) or not all(
            isinstance(v, dict) and all(isinstance(v.get(k), str) and v[k].strip() for k in ("reason", "approved"))
            for v in core.values()):
        raise ValueError("core must map path -> {reason, approved} (both non-empty)")
    if not isinstance(sites, dict):
        raise ValueError("sites must map <path>::<qualname> -> {findings, approved}")
    for site, row in sites.items():
        f = row.get("findings") if isinstance(row, dict) else None
        if "::" not in site or not isinstance(f, dict) or not f or \
                not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in f.values()):
            raise ValueError(f"{site}: findings must map kind -> int > 0 (drop a site that reaches 0)")
        if not isinstance(row.get("approved"), str) or not row["approved"].strip():
            raise ValueError(f"{site}: approved must name the review that allowed it")
    return roots, core, sites


def grade(got: dict, sites: dict) -> list:
    errs = []
    for site, kinds in sorted(got.items()):
        allowed = sites.get(site, {}).get("findings", {})
        for kind, n in sorted(kinds.items()):
            cap = allowed.get(kind, 0)
            if n > cap:
                why = "new call site" if site not in sites else ("new access kind" if cap == 0 else "count grew")
                errs.append(f"{site}: {kind} x{n} > allowed {cap} ({why})")
    return errs


def grade_against_base(doc: dict, base: dict | None) -> list:
    """The exceptions file only widens with a NEW approval reference (not legacy-baseline)."""
    if base is None:
        return []
    errs = []
    _, core, sites = load_exceptions(doc)
    b_roots, b_core, b_sites = load_exceptions(base)
    for r in b_roots:
        if r not in doc["roots"]:
            errs.append(f"roots: {r} dropped; narrowing the scan is a blanket exemption")
    used = {r["approved"].strip() for r in list(b_sites.values()) + list(b_core.values())} | {LEGACY}
    for site, row in sites.items():
        was = b_sites.get(site)
        grew = [k for k, n in row["findings"].items() if n > (was or {}).get("findings", {}).get(k, 0)]
        if not grew:
            continue
        ref = row["approved"].strip()
        if ref in used:  # several entries in one change may share one new reference
            errs.append(f"{site}: widened ({', '.join(sorted(grew))}) without a new approval reference")
    for c, row in core.items():
        if c not in b_core and row["approved"].strip() in used:
            errs.append(f"core: {c} added without an approval reference (the whole file stops being scanned)")
    return errs


def _git_show(root: Path, ref: str, rel: str):
    ok = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{ref}^{{commit}}"], capture_output=True)
    if ok.returncode:
        raise ValueError(f"--base-ref {ref!r} does not resolve to a commit")
    show = ["git", "-C", str(root), "show", f"{ref}:{rel}"]
    r = subprocess.run(show, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return json.loads(r.stdout) if r.returncode == 0 else None  # None: the base predates the file


def _write(path: Path, doc: dict) -> None:
    """One site per line, sorted, so a review diff shows exactly the sites that moved."""
    head = {k: v for k, v in doc.items() if k != "sites"}
    body = json.dumps(head, indent=1)[:-2]  # drop the closing "\n}"
    rows = [f" {json.dumps(s)}: {json.dumps(r, sort_keys=True)}" for s, r in sorted(doc["sites"].items())]
    sites = ' "sites": {\n' + ",\n".join(" " + r for r in rows) + "\n }" if rows else ' "sites": {}'
    path.write_text(body + ",\n" + sites + "\n}\n", encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--exceptions", default=EXCEPTIONS_REL)
    ap.add_argument("--base-ref", default=None, help="grade the exceptions file against this ref's copy")
    ap.add_argument("--ratchet", action="store_true", help="lower counts that shrank; never raises one")
    ap.add_argument("--approve", nargs="+", metavar=("REF", "SITE"), help="record SITEs' current findings")
    ap.add_argument("--print-findings", action="store_true")
    ap.add_argument("--bootstrap", action="store_true", help=argparse.SUPPRESS)  # seeded the file once
    a = ap.parse_args(argv)
    root = Path(a.root)
    path = root / a.exceptions
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        roots, core, sites = load_exceptions(doc)
    except (OSError, ValueError) as e:
        print(f"kanban-board-access: bad exceptions file {a.exceptions}: {e}", file=sys.stderr)
        return 2
    got = Scanner(root, roots, list(core)).scan()
    if a.print_findings:
        for site, kinds in sorted(got.items()):
            print(site, json.dumps(dict(sorted(kinds.items()))))
        return 0
    if a.bootstrap:
        if sites:
            print("kanban-board-access: --bootstrap only seeds an empty sites map", file=sys.stderr)
            return 2
        doc["sites"] = {s: {"findings": dict(sorted(k.items())), "approved": LEGACY} for s, k in got.items()}
        _write(path, doc)
        print(f"kanban-board-access: seeded {len(got)} site(s) as {LEGACY}")
        return 0
    if a.approve:
        ref, wanted = a.approve[0], a.approve[1:]
        if ref.strip() in ("", LEGACY) or not wanted:
            print("kanban-board-access: --approve needs a review reference and at least one site", file=sys.stderr)
            return 2
        for site in wanted:
            if site not in got:
                print(f"kanban-board-access: {site}: no current findings", file=sys.stderr)
                return 2
            sites[site] = {"findings": dict(sorted(got[site].items())), "approved": ref}
        _write(path, doc)
        print(f"kanban-board-access: recorded {len(wanted)} site(s) under {ref}")
        return 0
    if a.ratchet:
        lowered = 0
        for site in list(sites):
            have = got.get(site, Counter())
            new = {k: min(n, have.get(k, 0)) for k, n in sites[site]["findings"].items()}
            new = {k: n for k, n in new.items() if n > 0}
            if new != sites[site]["findings"]:
                lowered += 1
                if new:
                    sites[site]["findings"] = new
                else:
                    del sites[site]
        _write(path, doc)
        print(f"kanban-board-access: lowered {lowered} site(s); nothing raised")
        return 0
    errs = grade(got, sites)
    try:
        errs += grade_against_base(doc, _git_show(root, a.base_ref, a.exceptions) if a.base_ref else None)
    except ValueError as e:
        print(f"kanban-board-access: {e}", file=sys.stderr)
        return 2
    stale = sum(1 for s, row in sites.items()
                if any(got.get(s, Counter()).get(k, 0) < n for k, n in row["findings"].items()))
    if errs:
        for e in errs:
            print("kanban-board-access: " + e)
        print(f"kanban-board-access: {len(errs)} finding(s). Use a kanban verb (hermes kanban ..., a kanban_* "
              f"tool, or a public store function on the handle you already hold), or get the widening reviewed "
              f"and record it with --approve <ref> <site>. Rules: {EXCEPTIONS_REL}.")
        return 1
    print(f"kanban-board-access: ok ({len(got)} site(s) with raw access, all within {len(sites)} reviewed "
          f"exception(s){f'; {stale} can be lowered with --ratchet' if stale else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
