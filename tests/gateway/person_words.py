"""Where the gateway writes or sends what a person said, found in the source (t_b2d9e239).

``unmasked()`` names every such place whose value did not pass through the one card mask. The writers are not listed here:

* **Where words leave the process**: a call of a storage verb that takes text or a message (read off the repositories of
  ``PersistenceStore``, so a new verb is one at once), of a function that writes a file, or of an HTTP client.
* **What is written there**: the value is followed back through the function's assignments, into the gateway functions
  that made it, and through the function's parameters to every place that calls it.
* **What a person said**: every ``MessageEvent`` field that is not declared to hold none (``NO_WORDS``: a new field counts
  as words until somebody says so), a client's request, and the names a turn's text has once it left its event.

A value is masked when a function of ``MASKS`` returned it. This is a "may" reading: that no part of a masked value went
round the mask is what ``test_person_words.py`` checks by giving the mask a number in every field.
"""

from __future__ import annotations

import ast
import dataclasses
import functools
import inspect
import re
import typing
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Optional

ROOT = Path(__file__).resolve().parents[2]

#: The one masking path (``security.mask_card_numbers_user_messages``). The replies' and the tool results' masks are other
#: settings, so a value they returned is not masked here.
MASKS = frozenset({
    "mask_user_message_content", "row_content", "event_words", "spooled", "admitted",
    "submitted", "client_words", "client_request", "sent_history", "titled", "typed_title", "mask_title", "log_preview", "row_display", "steer_display_metadata", "_stored",
})
#: The mask's own questions: is the setting on, can the words hold a number.
_MASK_ASKED = frozenset({"masking_on", "may_hold_card"})
#: ``MessageEvent`` fields that hold no words of a message: ids, kinds, times, flags, and what the operator configured.
NO_WORDS = frozenset({
    "message_type", "user_id", "user_name", "source", "message_id", "delivery_id", "ledger_message_id",
    "reply_anchor_override", "platform_update_id", "media_types", "reply_to_message_id", "reply_to_author_id",
    "reply_to_author_name", "auto_skill", "channel_prompt", "timestamp", "_goal_round", "edit_revision", "wake_kind",
    "deferred_reply_text", "_senders", "_reply_route", "_turn_origin", "_turn_client", "_webhook_delivery_platforms",
    "_webhook_pre_upgrade_key", "_loop_session_id", "_claimed_owner", "_stop_revoked_confirm_keys", "invoke_timing",
    "_goal_reply", "metadata", "prompt_response", "_contributions",
})
#: What a turn's text, its title and its quote are called once they left their event or their request.
TURN_WORDS = frozenset({
    "message_text", "user_message", "persist_user_message", "title_user_message", "original_user_message", "title_preview",
    "excerpt", "user_text", "conversation_history", "ephemeral_system_prompt",
})
#: The same, for a parameter that no caller in the gateway gives.
GIVEN_WORDS = TURN_WORDS | {"prompt", "updates"}
#: How many calls deep a value is followed into what the called functions return; one further down counts by its arguments.
DEPTH = 3
#: ... each with the place of what it writes; a call may name it too.
_FILE_WORDS = ("data", "content", "text", "lines", "payload", "obj")
_FILE_WRITERS = {"atomic_json_write": 1, "_atomic_write_json": 1, "atomic_write_text": 1, "write_text": 0, "write_bytes": 0,
                 "writelines": 0}
_HTTP = frozenset({"post", "put", "patch", "request", "send_json", "send_str"})
_HTTP_BODY = ("json", "data", "content", "body")
#: Calls whose result tells nothing of the words given to them.
_NO_CONTENT = frozenset({
    "len", "bool", "int", "float", "hash", "isinstance", "any", "all", "sum", "id", "type", "sha256", "hexdigest",
    "hash_for_log", "callable", "hasattr", "startswith", "endswith", "print", "client_origin", "_submitted_origin",
    "stamp_message_uid", "debug", "info", "warning", "error", "exception",
})
#: Names of what is no text: an id, a place, a time, a live object. An event's words count where they are read off it.
_NO_TEXT = re.compile(r"(^|_)(ids?|keys?|sid|at|ts|now|ref|path|dir|home|host|epoch|source|event|ev|runner|adapter|store|self|cls|authority|config|cfg|entry|live"
                      r"|history|context_prompt)$")   # ... and rows a store holds already, and the system prompt
_READS = ("get_", "find", "resolve_", "search_", "title_holder", "retired_", "publication_target")
_TEXT_PARAMETERS = frozenset({"text", "content", "payload", "title", "task", "event", "display_metadata"})


@functools.cache
def words() -> frozenset:
    from gateway.platforms.event import MessageEvent
    return frozenset(f.name for f in dataclasses.fields(MessageEvent)
                     if "str" in str(f.type) or "Any" in str(f.type) or "tuple" in str(f.type)) - NO_WORDS


def is_word(name: str) -> bool:
    return name in words() or name in TURN_WORDS


@functools.cache
def store_verbs() -> dict[str, dict[str, tuple]]:
    """``{repository: {verb: ((parameter, position), ...)}}``: the verbs of a store that take text, a payload or a message."""
    from persistence.core.backend import PersistenceStore
    out: dict[str, dict[str, tuple]] = {}
    for attribute, repository in typing.get_type_hints(PersistenceStore).items():
        for name, verb in inspect.getmembers(repository, inspect.isfunction):
            order = [p for p in inspect.signature(verb).parameters.values() if p.name != "self"]
            held = tuple((p.name, at) for at, p in enumerate(order)
                         if p.name in _TEXT_PARAMETERS or "NewMessage" in str(p.annotation))
            if held and not name.startswith(_READS):
                out.setdefault(attribute, {})[name] = held
    return out


class Param(NamedTuple):
    """A value that is one of its function's parameters."""

    name: str


class Word(NamedTuple):
    """Something a person said, and the function that read it off its message."""

    name: str
    read_in: str

    def __str__(self) -> str:
        return f"{self.name} (read in {self.read_in})"


@dataclasses.dataclass(eq=False)
class Function:
    module: "Module"
    node: Any
    parent: Optional["Function"]
    owner: Optional[str]
    inner: dict[str, "Function"] = dataclasses.field(default_factory=dict)

    @functools.cached_property
    def parameters(self) -> list[str]:
        args = self.node.args
        named = [a.arg for a in (*args.posonlyargs, *args.args)]
        return named[1:] if self.owner and named[:1] in (["self"], ["cls"]) else named

    @functools.cached_property
    def takes(self) -> set[str]:
        args = self.node.args
        return {*self.parameters, *(a.arg for a in args.kwonlyargs)} | {a.arg for a in (args.vararg, args.kwarg) if a}

    @functools.cached_property
    def body(self) -> list[Any]:
        """Its nodes, those of the functions in it aside (a lambda's are its own)."""
        out, todo = [], list(ast.iter_child_nodes(self.node))
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            out.append(node)
            todo.extend(ast.iter_child_nodes(node))
        return out

    @functools.cached_property
    def bound(self) -> dict[str, list[Any]]:
        """What each local name, or ``name.attribute``, is given."""
        out: dict[str, list[Any]] = defaultdict(list)

        def give(target: Any, value: Any) -> None:
            if isinstance(target, (ast.Tuple, ast.List)):
                pairs = (zip(target.elts, value.elts) if isinstance(value, (ast.Tuple, ast.List))
                         and len(value.elts) == len(target.elts) else ((one, value) for one in target.elts))
                for one, its in pairs:
                    give(one, its)
            elif isinstance(target, ast.Starred):
                give(target.value, value)
            elif isinstance(target, ast.Name):
                out[target.id].append(value)
            elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                out[f"{target.value.id}.{target.attr}"].append(value)
            elif isinstance(target, ast.Subscript):
                while isinstance(target, ast.Subscript):
                    target = target.value
                give(target, value)

        for node in self.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    give(target, node.value)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
                give(node.target, node.value)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                give(node.target, node.iter)
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                give(node.optional_vars, node.context_expr)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in ("append", "extend", "update", "insert", "setdefault", "add")):
                for one in (*node.args, *(k.value for k in node.keywords)):
                    give(node.func.value, one)
        return out

    @functools.cached_property
    def places(self) -> dict[tuple, tuple]:
        """``(line, column)`` of a node -> the blocks it stands in, outermost first: ``(block, which statement, is a loop's)``."""
        out: dict[tuple, tuple] = {}

        def walk(node: Any, path: tuple) -> None:
            if hasattr(node, "lineno"):
                out.setdefault((node.lineno, node.col_offset), path)
            for name, held in ast.iter_fields(node):
                loop = name == "body" and isinstance(node, (ast.For, ast.AsyncFor, ast.While))
                # A body that runs whenever its statement does, or whenever there is something to mask.
                always = name == "body" and (isinstance(node, (ast.With, ast.AsyncWith)) or (
                    isinstance(node, ast.If) and isinstance(node.test, ast.Call)
                    and getattr(node.test.func, "attr", getattr(node.test.func, "id", None)) in _MASK_ASKED))
                for at, one in enumerate(held if isinstance(held, list) else [held]):
                    if isinstance(one, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                        walk(one, path if always else (*path, ((id(node), name), at, loop)))
                    elif isinstance(one, ast.AST):
                        walk(one, path)

        walk(self.node, ())
        return out

    def before(self, one: Any, use: Any) -> bool:
        """Whether *one* always ran when *use* does: it stands above *use*, in a block *use* is in too."""
        first, then = (self.places.get((n.lineno, n.col_offset), ()) for n in (one, use))
        if one.lineno >= use.lineno or len(first) > len(then):
            return False
        return [p[0] for p in first] == [p[0] for p in then[:len(first)]] and [p[1] for p in first[:-1]] == [
            p[1] for p in then[:len(first) - 1]]

    def between(self, mask: Any, given: Any, use: Any) -> bool:
        """Whether *given* can run after *mask* and before *use*: it stands between them, or below in a loop round *use*."""
        loops = [{p[0] for p in self.places.get((n.lineno, n.col_offset), ()) if p[2]} for n in (mask, given, use)]
        return given is not mask and (mask.lineno < given.lineno < use.lineno or (
            given.lineno >= use.lineno and bool((loops[1] & loops[2]) - loops[0])))

    @property
    def where(self) -> str:
        names, at = [], self
        while at is not None:
            names.append(at.node.name)
            at = at.parent
        return f"{self.module.path}::{'.'.join(reversed(names))}"


@dataclasses.dataclass(eq=False)
class Module:
    path: str
    name: str
    tree: Any
    functions: dict[str, list[Function]] = dataclasses.field(default_factory=lambda: defaultdict(list))

    @functools.cached_property
    def imported(self) -> dict[str, tuple[str, Optional[str]]]:
        """Local name -> (module, name in it), imports inside functions included."""
        out: dict[str, tuple[str, Optional[str]]] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                out.update({a.asname: (a.name, None) for a in node.names if a.asname})
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                out.update({a.asname or a.name: (node.module, a.name) for a in node.names})
        return out


def _mask_call(node: Any) -> bool:
    """``mask(x)``, also behind ``await`` and as ``to_thread(mask, x)``."""
    while isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom)):
        node = node.value
    return isinstance(node, ast.Call) and any(
        getattr(one, "attr", getattr(one, "id", None)) in MASKS for one in (node.func, *node.args))


class Source:
    """The gateway's source: ``{path: text}``, or the tree's own."""

    def __init__(self, extra: Optional[dict[str, str]] = None, folders: tuple[str, ...] = ("gateway", "tui_gateway", "plugins/platforms")) -> None:
        texts = {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for folder in folders
                 for p in sorted((ROOT / folder).rglob("*.py"))}
        self.modules: dict[str, Module] = {}
        self.functions: list[Function] = []
        self.by_name: dict[str, list[Function]] = defaultdict(list)
        for path, text in {**texts, **(extra or {})}.items():
            name = path[:-3].replace("/", ".").removesuffix(".__init__")
            module = self.modules[name] = Module(path, name, ast.parse(text))
            self._collect(module, module.tree, None, None)
        # What a name in a function holds, or what is under a key of it; no name: what the function returns.
        self._held: dict[tuple[Optional[str], Function, Optional[str], int], tuple[set, bool]] = {}
        self._follow = DEPTH   # how many more calls are followed into the function that answers
        self._callers: dict[Function, list[tuple[Function, list, list]]] = defaultdict(list)
        for function in self.functions:
            for call in function.body:
                if isinstance(call, ast.Call):
                    self._note_call(function, call)

    def _collect(self, module: Module, node: Any, parent: Optional[Function], owner: Optional[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = Function(module, child, parent, owner)
                self.functions.append(function)
                self.by_name[child.name].append(function)
                (parent.inner.__setitem__(child.name, function) if parent else module.functions[child.name].append(function))
                self._collect(module, child, function, None)
            else:
                self._collect(module, child, parent, child.name if isinstance(child, ast.ClassDef) else owner)

    def _note_call(self, function: Function, call: Any) -> None:
        for target in self.resolve(call.func, function):
            self._callers[target].append((function, call.args, call.keywords))
        # ``partial(f, a)``, ``to_thread(f, a)``, ``pool.submit(f, a)``: a function that is handed over with its arguments.
        for at, given in enumerate(call.args):
            if isinstance(given, (ast.Name, ast.Attribute)):
                for target in self.resolve(given, function):
                    self._callers[target].append((function, call.args[at + 1:], call.keywords))

    # -- which function a name is --

    def resolve(self, node: Any, function: Function) -> list[Function]:
        if isinstance(node, ast.Name):
            at: Optional[Function] = function
            while at is not None:
                if node.id in at.inner:
                    return [at.inner[node.id]]
                if node.id in at.takes or node.id in at.bound:
                    return []
                at = at.parent
            if found := [f for f in function.module.functions.get(node.id, ()) if f.owner is None]:
                return found
            return self._imported(function.module, node.id)
        if not isinstance(node, ast.Attribute):
            return []
        if isinstance(node.value, ast.Name) and node.value.id in function.module.imported:
            module, name = function.module.imported[node.value.id]
            home = self.modules.get(f"{module}.{name}" if name else module)
            if home is not None:
                return [f for f in home.functions.get(node.attr, ()) if f.owner is None]
        if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
            if found := [f for f in function.module.functions.get(node.attr, ()) if f.owner]:
                return found
        found = [f for f in self.by_name.get(node.attr, ()) if f.owner]
        return found if len(found) == 1 else []

    def _imported(self, module: Module, name: str) -> list[Function]:
        home, its = module.imported.get(name, (None, None))
        found = self.modules.get(home) if home else None
        return [f for f in found.functions.get(its, ()) if f.owner is None] if found is not None else []

    # -- what a value holds --

    def value(self, node: Any, function: Function) -> tuple[set, bool]:
        """``(words and parameters in it, whether its making is known)``."""
        if node is None or isinstance(node, (ast.Constant, ast.Compare)):
            return set(), True
        if isinstance(node, ast.Name):
            return self._named(node, function)
        if isinstance(node, ast.Attribute):
            if node.attr in NO_WORDS:
                return set(), True
            given = f"{node.value.id}.{node.attr}" if isinstance(node.value, ast.Name) else None
            if given and self._masked_before(given, node, function):
                return set(), True
            if given and given in function.bound:
                return self._asked(given, function)
            return self._part(node.value, node.attr, function) if is_word(node.attr) else (set(), False)
        if isinstance(node, ast.Subscript):
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            if not isinstance(key, str):
                return self.value(node.value, function)
            return self._part(node.value, key, function) if is_word(key) else (set(), False)
        if isinstance(node, ast.Call):
            return self._called(node, function)
        if isinstance(node, ast.IfExp):
            return self._all([node.body, node.orelse], function)
        if isinstance(node, ast.Dict) and any(
                isinstance(k, ast.Constant) and k.value == "role" and isinstance(v, ast.Constant) and v.value != "user"
                for k, v in zip(node.keys, node.values)):
            return set(), True   # a row somebody else wrote
        if isinstance(node, ast.Lambda):
            return self.value(node.body, function)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self.value(node.elt, function)
        if isinstance(node, ast.DictComp):
            return self._all([node.value], function)
        return self._all(list(ast.iter_child_nodes(node)), function)

    @staticmethod
    def _answers_masked(function: Function) -> bool:
        """Whether *function* returns what the mask gave it: how far a call that is not followed is read."""
        made = [n.value for n in function.body if isinstance(n, ast.Return) and n.value]
        named = [given for value in made for n in ast.walk(value) if isinstance(n, ast.Name) for given in function.bound.get(n.id, ())]
        return any(_mask_call(n) for value in (*made, *named) for n in ast.walk(value))

    def _followed(self, called: Any, function: Function) -> list[Function]:
        """The functions whose returned value is read here (``DEPTH``)."""
        return self.resolve(called, function) if self._follow else []

    def _asked(self, name: Optional[str], function: Function, key: Optional[str] = None) -> tuple[set, bool]:
        return self._held.setdefault((name, function, key, self._follow - (name is None)), (set(), True))

    def _part(self, base: Any, key: str, function: Function) -> tuple[set, bool]:
        """``base.key`` or ``base[key]``: a word, unless *base* went through the mask or was made with a masked *key*."""
        if isinstance(base, ast.Name):
            at: Optional[Function] = function
            while at is not None:
                if base.id in at.bound or base.id in at.takes:
                    if at is function and self._masked_before(base.id, base, at):
                        return set(), True
                    return self._asked(base.id, at, key)
                at = at.parent
        if isinstance(base, ast.Await):
            return self._part(base.value, key, function)
        if isinstance(base, (ast.IfExp, ast.BoolOp)):
            parts = [self._part(one, key, function) for one in (base.values if isinstance(base, ast.BoolOp)
                                                               else (base.body, base.orelse))]
            return set().union(*(held for held, _known in parts)), all(known for _held, known in parts)
        if isinstance(base, ast.Dict):
            given = [v for k, v in zip(base.keys, base.values) if isinstance(k, ast.Constant) and k.value == key]
            spread = [self._part(v, key, function) for k, v in zip(base.keys, base.values) if k is None]
            held, known = self._all(given, function)
            return held.union(*(more for more, _known in spread)), known
        if isinstance(base, ast.Call):
            if _mask_call(base):
                return set(), True
            name = getattr(base.func, "attr", getattr(base.func, "id", ""))
            if ast.unparse(base.func) in ("replace", "dataclasses.replace") or name[:1].isupper():   # an event, or a copy of one, made here
                if given := [k.value for k in base.keywords if k.arg == key]:
                    return self._all(given, function)
                copied = [k.value for k in base.keywords if k.arg is None] + (base.args[:1] if name == "replace" else [])
                parts = [self._part(one, key, function) for one in copied]
                return set().union(*(held for held, _known in parts)), True
            if targets := self._followed(base.func, function):
                out: set = set()
                for target in targets:
                    for one in self._asked(None, target, key)[0]:
                        out |= self._given(one, target, base, function) if one[0] is target else {one}
                return out, True
            held, _known = self.value(base, function)
            return (held, True) if held else ({Word(key, function.where)}, True)
        if isinstance(base, ast.Constant):
            return set(), True
        return {Word(key, function.where)}, True

    def _given(self, one: tuple, target: Function, call: Any, function: Function) -> set:
        """What *call* gives the parameter *one* of *target*."""
        out: set = set()
        for given in self._arguments(target, one[1].name, call.args, call.keywords):
            out |= self.value(given, function)[0]
        return out

    def _all(self, nodes: list, function: Function) -> tuple[set, bool]:
        held, known = set(), True
        for node in nodes:
            if isinstance(node, (ast.expr, ast.keyword)):
                its, sure = self.value(node.value if isinstance(node, ast.keyword) else node, function)
                held |= its
                known = known and sure
        return held, known

    def _masked_before(self, name: str, use: Any, function: Function) -> bool:
        """Whether *function* gave *name* its own masked value (``event = admitted(event)``) on every way to *use*, and
        nothing a person said since."""
        given = function.bound.get(name, ())
        return any(isinstance(one, (ast.Call, ast.Await, ast.Yield)) and _mask_call(one) and function.before(one, use)
                   and any(ast.unparse(n) == name for n in ast.walk(one) if isinstance(n, (ast.Name, ast.Attribute)))
                   and not any(self.value(other, function)[0] for other in given if function.between(one, other, use))
                   for one in given)

    def _named(self, node: Any, function: Function) -> tuple[set, bool]:
        if _NO_TEXT.search(node.id) and not is_word(node.id):
            return set(), True
        at: Optional[Function] = function
        while at is not None:
            given = at.bound.get(node.id)
            if given or node.id in at.takes:
                if at is function and self._masked_before(node.id, node, at):
                    return set(), True
                return self._asked(node.id, at)
            if node.id in at.inner:
                return self._asked(None, at.inner[node.id])
            at = at.parent
        return set(), False

    def _settle(self) -> bool:
        """Work out again what every name and return value asked for so far holds; whether any holds more now. They are
        made of one another, in circles too, so this runs until none does."""
        grew = False
        for key, before in list(self._held.items()):
            name, function, part, self._follow = key
            if name is None:
                made = [n.value for n in function.body if isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and n.value]
            else:
                made = function.bound.get(name, [])
            if part is None:
                held, known = self._all(made, function)
            else:
                parts = [self._part(one, part, function) for one in made]
                held, known = set().union(*(its for its, _known in parts)), all(sure for _its, sure in parts)
            if name in function.takes:
                if part is None:
                    held = held | {(function, Param(name))}
                elif not self._given_masked(function, name):
                    held = held | {Word(part, function.where)}
            if (held, known) != before:
                self._held[key], grew = (held | before[0], known), grew or not held <= before[0] or known != before[1]
        self._follow = DEPTH
        return grew

    def _given_masked(self, function: Function, name: str) -> bool:
        """Whether every caller gives *function* a masked *name* (``_snapshot_native(runner, admitted(runner, event))``)."""
        given = [(caller, value) for caller, args, keywords in self._callers.get(function, ())
                 for value in self._arguments(function, name, args, keywords)]
        return bool(given) and all(
            _mask_call(value) or (isinstance(value, ast.Name) and self._masked_before(value.id, value, caller))
            for caller, value in given)

    def _called(self, call: Any, function: Function) -> tuple[set, bool]:
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", None)
        if name in _NO_CONTENT or _mask_call(call) or str(name).endswith("Event") or ast.unparse(call.func) == "dataclasses.replace":
            return set(), True
        if name == "off_loop_if_long" and len(call.args) > 3:   # ``inbound_record``'s: runs its fourth argument
            work = call.args[3]
            return self.value(work if isinstance(work, ast.Lambda) else ast.copy_location(
                ast.Call(work, call.args[4:], call.keywords), call), function)
        if (name == "get" and isinstance(call.func.value, ast.Name) and function.node.args.kwarg
                and call.func.value.id == function.node.args.kwarg.arg and not isinstance(call.args[0], ast.Constant)):
            return set(), True   # ``kwargs.get(key)`` over a list of settings: words are read by their name
        if name == "off_loop_for" and len(call.args) == 4:   # ... and this one its last, on its first two
            return self.value(ast.copy_location(ast.Call(call.args[3], call.args[:2], []), call), function)
        if name in ("getattr", "get", "pop") and call.args:
            key = call.args[1 if name == "getattr" else 0] if len(call.args) > (name == "getattr") else None
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                base = call.args[0] if name == "getattr" else call.func.value if isinstance(call.func, ast.Attribute) else None
                as_read = (ast.Attribute(base, key.value) if name == "getattr" else ast.Subscript(base, key))
                return self.value(ast.copy_location(as_read, call), function)
        targets = self._followed(call.func, function)
        if targets:
            held: set = set()
            for target in targets:
                for one in self._asked(None, target)[0]:
                    held |= self._given(one, target, call, function) if one[0] is target else {one}
            return held, True
        if any(self._answers_masked(target) for target in self.resolve(call.func, function)):
            return set(), True
        parts = [*call.args, *(k.value for k in call.keywords)]
        if isinstance(call.func, ast.Attribute):
            parts.append(call.func.value)
        held, _known = self._all(parts, function)
        return held, bool(held)

    @staticmethod
    def _arguments(target: Function, name: str, args: list, keywords: list) -> list:
        """What a call gives *target*'s parameter *name*; for one that is spread (``*args``, ``**call``), all it spreads."""
        if by_name := [k.value for k in keywords if k.arg == name]:
            return by_name
        spec = target.node.args
        spread = [k.value for k in keywords if k.arg is None]
        if spec.kwarg is not None and name == spec.kwarg.arg:
            return [k.value for k in keywords if k.arg not in target.takes]
        if spec.vararg is not None and name == spec.vararg.arg:
            return list(args[len(target.parameters):]) or spread
        at = target.parameters.index(name) if name in target.parameters else None
        starred = next((n for n, a in enumerate(args) if isinstance(a, ast.Starred)), None)
        if at is not None and at < len(args) and (starred is None or at < starred):
            return [args[at]]
        return ([args[starred].value] if at is not None and starred is not None else []) + spread

    # -- up to who gave it --

    def said(self, held: set) -> set[Word]:
        """The words in *held*, a parameter's being those every caller gives it."""
        out, todo, done = set(), list(held), set()
        while todo:
            if (one := todo.pop()) in done:
                continue
            done.add(one)
            if isinstance(one, Word):
                out.add(one)
                continue
            taker, param = one
            given = [(caller, value) for caller, args, keywords in self._callers.get(taker, ())
                     for value in self._arguments(taker, param.name, args, keywords)]
            for caller, value in given:
                todo.extend(self.value(value, caller)[0])
            if not given and (param.name in words() or param.name in GIVEN_WORDS):
                out.add(Word(param.name, taker.where))
        return out

    # -- where words leave the process --

    def sinks(self) -> Iterator[tuple[Function, str, Any]]:
        """``(function, how, value)`` of every write and send."""
        for function in self.functions:
            for call in function.body:
                if isinstance(call, ast.Call):
                    for how, value in self._written(function, call):
                        yield function, how, value

    def _written(self, function: Function, call: Any) -> Iterator[tuple[str, Any]]:
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", None)
        keywords = {k.arg: k.value for k in call.keywords}
        base = call.func.value if isinstance(call.func, ast.Attribute) else None
        owner = getattr(base, "attr", None)
        for param, at in store_verbs().get(owner, {}).get(name, ()):
            value = keywords.get(param, call.args[at] if at < len(call.args) else None)
            if value is not None:
                yield f"{owner}.{name}({param})", value
        if name in ("execute", "executemany") and len(call.args) > 1:
            yield f"sql {name}", call.args[1]
        if name in _FILE_WRITERS and len(call.args) > _FILE_WRITERS[name]:
            yield name, call.args[_FILE_WRITERS[name]]
        elif name in _FILE_WRITERS and (given := [keywords[one] for one in _FILE_WORDS if one in keywords]):
            yield name, given[0]
        elif isinstance(base, ast.Name) and base.id in ("json", "os", "pickle") and name in ("dump", "write") and call.args:
            yield f"{base.id}.{name}", call.args[base.id == "os"]
        elif name == "write" and base is not None and call.args and getattr(base, "id", "") not in ("response", "resp"):
            yield "file.write", call.args[0]
        elif name in _HTTP and base is not None:
            for body in _HTTP_BODY:
                if body in keywords:
                    yield f"http {name}({body})", keywords[body]
            if name in ("send_json", "send_str") and call.args:
                yield f"http {name}", call.args[0]

    def unmasked(self) -> dict[str, set[str]]:
        """``{function that reads a word: {"word -> function that writes it: how"}}``, with no mask between the two."""
        asked = -1
        while self._settle() or asked != len(self._held):
            asked, found = len(self._held), defaultdict(set)
            for function, how, value in self.sinks():
                for word in self.said(self.value(value, function)[0]):
                    found[word.read_in].add(f"{word.name} -> {function.where}: {how}")
        return dict(found)
