"""Every producer of a flagged runtime row in the user role records who wrote it.

With ``records.message_origin`` on, readers trust a row's ``origin`` and no longer its scaffolding flag, so a
runtime row without one may be read as a person's words. No run can show that for a producer nobody has written a
test for, so this reads the source: code that sets a ``_SYNTHETIC_USER_FLAGS`` name on a user-role row must set
``origin`` too.

Shapes read: a dict literal, ``row[flag] = True``, and either one with the flag in a variable (a named constant, or a
parameter some caller passes a flag to). Not read: ``row.update(_flag=True)``, ``dict(_flag=True)``, ``setattr``.
A row whose role cannot be told counts as a user row.
"""

import ast
import re
from pathlib import Path
from typing import NamedTuple

import pytest

from agent.conversation_compression_scaffolding import _SYNTHETIC_USER_FLAGS
from agent.session_persistence import replace_context_note
from session_rules.origin import known_origin

REPO = Path(__file__).resolve().parents[2]
PACKAGES = ("agent", "gateway", "tui_gateway", "hermes_cli")


class Helper(NamedTuple):
    position: int  # the argument without which the helper does not stamp its first argument
    keyword: str
    reason: str


# Helpers that set ``origin`` on the row they get as first argument.
STAMPING_HELPERS = {
    "replace_context_note": Helper(3, "note", "records origin parts for the row it rewrites; the new note is context_note"),
}
# Calls whose result is an assistant row: a flag on it marks no user row.
ASSISTANT_ROW_BUILDERS = {"_build_assistant_message"}

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


class Producer(NamedTuple):
    shape: str  # "literal" | "subscript"
    by_variable: bool
    where: str
    stamped: bool


def _called(node):
    return getattr(node.func, "attr", None) or getattr(node.func, "id", None) if isinstance(node, ast.Call) else None


def _is_falsy(node):
    return isinstance(node, ast.Constant) and not node.value


def _is_origin_key(node):
    return isinstance(node, ast.Constant) and node.value == "origin" or isinstance(node, ast.Name) and node.id == "ORIGIN"


def _names_an_origin(value):
    """A constant must be an origin readers know: any other reads as unknown."""
    return not isinstance(value, ast.Constant) or known_origin(value.value) is not None


def _literal_role(node):
    for key, value in zip(node.keys, node.values):
        if isinstance(key, ast.Constant) and key.value == "role":
            return value.value if isinstance(value, ast.Constant) else None
    return None


def _literal_has_origin(node):
    return any(_is_origin_key(k) and _names_an_origin(v) for k, v in zip(node.keys, node.values))


def _assignments(node):
    """``(target, value)`` of every plain or annotated assignment in *node*."""
    for child in ast.walk(node):
        if isinstance(child, ast.Assign):
            yield from ((target, child.value) for target in child.targets)
        elif isinstance(child, ast.AnnAssign) and child.value is not None:
            yield child.target, child.value


class Scan:
    """The producers in *sources* (path -> text), read together: a flag may cross modules."""

    def __init__(self, sources):
        self.nodes, self.parent, self.constants, self.flag_arguments = {}, {}, {}, set()
        # Parsing the four packages takes a minute, so only files a flag's name can reach are parsed: those that spell
        # it, then those that import a constant holding it or define a function that is given it.
        wanted = "|".join(map(re.escape, _SYNTHETIC_USER_FLAGS))
        while wanted:
            reached = {path for path, text in sources.items() if path not in self.nodes and re.search(wanted, text)}
            for path in reached:
                self._parse(path, sources[path])
            exported = set().union(*self.constants.values())
            for path, nodes in self.nodes.items():
                self.constants[path] |= {alias.asname or alias.name for node in nodes if isinstance(node, ast.ImportFrom)
                                         for alias in node.names if alias.name in exported}
                self.flag_arguments |= set(self._flag_arguments(path, nodes))
            names = [rf"def {name}\(" for name, _ in self.flag_arguments] + [rf"\b{name}\b" for name in exported]
            wanted = reached and "|".join(sorted(set(names)))
        self.producers = self.read()

    def _parse(self, path, text):
        nodes = self.nodes[path] = list(ast.walk(ast.parse(text)))
        self.parent.update((child, node) for node in nodes for child in ast.iter_child_nodes(node))
        self.constants[path] = {target.id for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign))
                                for target, value in _assignments(node)
                                if isinstance(target, ast.Name) and self._is_flag_text(value)}

    def _flag_arguments(self, path, nodes):
        """``(function name, position or keyword)`` of every argument that is a flag."""
        for node in nodes:
            if (name := _called(node)) and not hasattr(dict, name):
                for slot, value in [*enumerate(node.args), *((k.arg, k.value) for k in node.keywords)]:
                    if self._is_flag_text(value) or isinstance(value, ast.Name) and value.id in self.constants[path]:
                        yield name, slot

    def read(self):
        return [p for path, nodes in sorted(self.nodes.items()) for node in nodes for p in self._read(path, node)]

    @staticmethod
    def _is_flag_text(node):
        return isinstance(node, ast.Constant) and node.value in _SYNTHETIC_USER_FLAGS

    def _is_flag(self, path, node):
        if not isinstance(node, ast.Name):
            return self._is_flag_text(node)
        return node.id in self.constants[path] or self._is_flag_parameter(node)

    def _is_flag_parameter(self, name):
        scope = name
        while (scope := self.parent.get(scope)) is not None:
            if isinstance(scope, FUNCTIONS):
                positional = [a.arg for a in [*scope.args.posonlyargs, *scope.args.args]]
                if name.id in [*positional, *(a.arg for a in scope.args.kwonlyargs)]:
                    bound = positional[1:] if positional[:1] in (["self"], ["cls"]) else positional
                    slots = {name.id, bound.index(name.id) if name.id in bound else name.id}
                    return any((getattr(scope, "name", None), slot) in self.flag_arguments for slot in slots)
        return False

    def _read(self, path, node):
        where = f"{path}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Dict):
            role = _literal_role(node)
            # A computed key on a user row counts whoever calls: nothing here can show it is not a flag.
            keys = [k for k, v in zip(node.keys, node.values) if k is not None and not _is_falsy(v) and (
                self._is_flag(path, k) or role == "user" and not isinstance(k, ast.Constant) and not _is_origin_key(k))]
            if keys and role in (None, "user"):
                by_variable = not any(self._is_flag_text(k) for k in keys)
                yield Producer("literal", by_variable, where, _literal_has_origin(node))
        elif isinstance(node, ast.Assign) and not _is_falsy(node.value):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and self._is_flag(path, target.slice):
                    stamped = self._row_settled(node, ast.unparse(target.value))
                    if stamped is not None:
                        yield Producer("subscript", not self._is_flag_text(target.slice), where, stamped)

    def _row_settled(self, statement, row):
        """Whether *row* has an origin where *statement* flags it; ``None`` when it is an assistant row.

        Reads only statements that run whenever *statement* does: those before it in its own block and in the blocks
        around it, nearest first, then those after it in its own block."""
        before, member = [], statement
        while not isinstance(member, (*FUNCTIONS, ast.Module)):
            block = self._block_of(member)
            before += reversed(block[:block.index(member)]) if member in block else []
            member = self.parent[member]
        block = self._block_of(statement)
        verdict = self._first_evidence(before, row)
        return self._first_evidence(block[block.index(statement) + 1:], row) is True if verdict is False else verdict

    def _block_of(self, member):
        """The statement list *member* is in, ``[]`` for a node that is no statement (an ``except`` clause)."""
        lists = [value for _, value in ast.iter_fields(self.parent[member]) if isinstance(value, list)]
        return next((value for value in lists if member in value and isinstance(member, ast.stmt)), [])

    def _first_evidence(self, statements, row):
        return next((verdict for statement in statements for verdict in self._evidence(statement, row)), False)

    @staticmethod
    def _evidence(statement, row):
        """What *statement* says about *row*: ``True`` sets its origin, ``None`` makes it an assistant row, ``False``
        gives it a value without an origin. Nothing for a statement that does neither."""
        call = statement.value if isinstance(statement, ast.Expr) else None
        helper = STAMPING_HELPERS.get(_called(call))
        if helper and call.args and ast.unparse(call.args[0]) == row:
            if len(call.args) > helper.position or any(k.arg == helper.keyword for k in call.keywords):
                yield True
        simple = isinstance(statement, (ast.Assign, ast.AnnAssign))  # else the assignment is in a branch of it
        for target, value in _assignments(statement):
            if isinstance(target, ast.Subscript) and ast.unparse(target.value) == row and _is_origin_key(target.slice):
                if simple and _names_an_origin(value):
                    yield True
            elif ast.unparse(target) == row:
                literal = simple and isinstance(value, ast.Dict)
                if simple and _called(value) in ASSISTANT_ROW_BUILDERS or literal and _literal_role(value) not in (None, "user"):
                    yield None
                else:
                    yield literal and _literal_has_origin(value)


@pytest.fixture(scope="module")
def runtime():
    files = sorted(path for package in PACKAGES for path in (REPO / package).rglob("*.py"))
    return Scan({path.relative_to(REPO).as_posix(): path.read_text(encoding="utf-8") for path in files})


def test_every_producer_of_a_flagged_user_row_sets_an_origin(runtime):
    unstamped = [p.where for p in runtime.producers if not p.stamped]
    assert not unstamped, (
        "these put a _SYNTHETIC_USER_FLAGS flag on a user row (or on a row of unknown role) without an origin, so it may "
        "be read as a person's message. Set \"origin\" (session_rules.origin.ORIGINS) in the same literal or block, or "
        "name the helper that does in STAMPING_HELPERS:\n  " + "\n  ".join(unstamped))


def test_the_scan_sees_each_shape_in_the_runtime(runtime):
    """A scan that matches nothing would pass the test above."""
    seen = {(p.shape, p.by_variable) for p in runtime.producers}
    assert {("literal", False), ("literal", True), ("subscript", False)} <= seen


def test_every_helper_on_the_allow_list_is_still_used_to_stamp_a_flagged_row(runtime, monkeypatch):
    for name in list(STAMPING_HELPERS):
        with monkeypatch.context() as patch:
            patch.delitem(STAMPING_HELPERS, name)
            producers = runtime.read()
        assert any(not p.stamped for p in producers), f"{name} stamps no flagged row: remove it from STAMPING_HELPERS"


def test_replace_context_note_stamps_a_row_that_had_no_origin():
    row = {"role": "user", "content": "old list"}
    replace_context_note(row, "", "new list", "new list")
    assert row["origin"] == "context_note"


FLAG = _SYNTHETIC_USER_FLAGS[0]


@pytest.mark.parametrize("source, stamped", [
    # a dict literal
    ("rows.append({'role': 'user', FLAG: True, 'origin': 'wake'})", [True]),
    ("rows.append({'role': 'user', FLAG: True})", [False]),
    ("rows.append({'role': 'user', FLAG: True, 'origin': None})", [False]),
    ("rows.append({'role': 'user', FLAG: True, 'origin': 'no such origin'})", [False]),
    ("rows.append({**row, FLAG: True})", [False]),
    ("rows.append({'role': 'assistant', FLAG: True})", []),
    ("rows.append({'role': 'user', FLAG: False})", []),
    # row[flag] = True
    ("row[FLAG] = True", [False]),
    ("row['origin'] = 'wake'\nrow[FLAG] = True", [True]),
    ("row[FLAG] = True\nrow['origin'] = 'wake'", [True]),
    ("other['origin'] = 'wake'\nrow[FLAG] = True", [False]),
    ("if x:\n    row['origin'] = 'wake'\nrow[FLAG] = True", [False]),
    ("row['origin'] = 'wake'\nif x:\n    row[FLAG] = True", [True]),
    ("row['origin'] = 'wake'\nrow = {'role': 'user'}\nrow[FLAG] = True", [False]),
    ("row = {'role': 'user', 'origin': 'wake'}\nrow[FLAG] = True", [True]),
    ("replace_context_note(row, '', text, text)\nrow[FLAG] = True", [True]),
    ("replace_context_note(row, '', text)\nrow[FLAG] = True", [False]),
    ("row = agent._build_assistant_message(m, 'stop')\nrow[FLAG] = True", []),
    ("try:\n    pass\nexcept E:\n    row[FLAG] = True", [False]),
    # the flag in a variable
    ("def f(flag):\n    rows.append({'role': 'user', flag: True})\nf(FLAG)", [False]),
    ("def f(flag):\n    rows.append({'role': 'user', flag: True})\npartial(f, FLAG)", [False]),
    ("def f(flag):\n    rows.append({'role': 'user', flag: True, 'origin': 'wake'})\nf(FLAG)", [True]),
    ("def f(row, flag):\n    row[flag] = True\nf(row, FLAG)", [False]),
    ("def f(row, flag):\n    row[flag] = True\nf(row, flag=FLAG)", [False]),
    ("def f(row, flag):\n    row['origin'] = 'wake'\n    row[flag] = True\nf(row, FLAG)", [True]),
    ("class C:\n    def f(self, row, flag):\n        row[flag] = True\nc.f(row, FLAG)", [False]),
    ("def f(row, key):\n    row[key] = True\nf(row, 'name')", []),
    ("MARK = FLAG\nrow[MARK] = True", [False]),
])
def test_what_the_scan_accepts(source, stamped):
    producers = Scan({"sample.py": source.replace("FLAG", repr(FLAG))}).producers
    assert [p.stamped for p in producers] == stamped


def test_a_flag_constant_is_followed_into_the_module_that_imports_it():
    scan = Scan({"a.py": f"MARK = {FLAG!r}", "b.py": "from a import (\n    MARK as M,\n)\nrow[M] = True"})
    assert [p.where for p in scan.producers if not p.stamped] == ["b.py:4"]
