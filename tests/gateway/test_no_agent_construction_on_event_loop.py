"""Source contract: heavy synchronous work never runs directly on the gateway
event loop.

Incident 2026-09-24 (Apollo): after the LCM freeze-#3 fix (#966) cut the
context-engine load from 13 min to 1-9 s, the Discord websocket STILL dropped
7x in 50 min.  ``PHASE=event_loop_blocked`` named
``plugins/context_engine/__init__.py _load_engine_from_dir`` (20-60 s) and
``gateway/run.py _check_unavailable_skill`` — both reached from ``async def``
bodies: session hygiene built its ``AIAgent`` inline (the engine load waits on
the process-global ``_LOAD_LOCK`` held by concurrent worker turns), ``/compress``
did the same, and an unknown ``/command`` walked 900+ SKILL.md files with
``rglob`` + ``read_text``.  Discord's heartbeat ACK window is ~41 s; any of
these crossing it closes the socket, and every reconnect re-registers 900
skills and re-injects backfill while Ace's turns land as stubs.

The fix hands each of those calls to ``asyncio.to_thread``.  This test locks
the class, not the three sites: no ``async def`` in the gateway package may
call ``AIAgent(...)`` or ``_check_unavailable_skill(...)`` directly.  A call
inside a nested ``def``/``lambda`` (the ``to_thread`` payload) is fine — the
walk stops at nested function scopes.
"""
from __future__ import annotations

import ast
import collections
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# Every gateway module: the 2026-10-01 parity split moved the async bodies out of run.py / slash_commands.py
# and a two-file list here stayed green while #976's fix was reverted. The platforms tree is in too:
# /v1/runs built its agent on the loop from gateway/platforms/api_server_runs.py (t_f8274214).
GATEWAY = REPO / "gateway"
FILES = sorted(GATEWAY.rglob("*.py"))
# Constructors / helpers measured blocking the loop.  Extend when a new
# ``PHASE=event_loop_blocked`` site is root-caused to a direct call.
BLOCKING_CALLEES = {
    "AIAgent",
    "_check_unavailable_skill",
    # The context-engine load waits on the process-global _LOAD_LOCK (held for
    # the whole LCM engine build by whichever worker turn got there first).
    "load_context_engine",
    "_load_engine_from_dir",
    # Persisted route lookup takes SessionStore._lock (a threading.Lock held by
    # worker threads across routing load/save): ~100 s loop stall, t_ac9e21cf.
    "_persisted_session_route_identity",
    "lookup_persisted_route_identity",
}


def _callee_name(node: ast.Call) -> str | None:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _agent_builders(trees) -> set[str]:
    """Names of sync functions whose own body calls ``AIAgent(...)``: calling one IS the construction.

    Any number of hops, matched by name across the scanned files, because a method and its caller can sit in
    different modules (``APIServerAdapter._create_agent`` called from ``api_server_runs``)."""
    def calls(fn):
        names = set()
        todo = list(fn.body)
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Call):
                names.add(aliases.get(_callee_name(node), _callee_name(node)))
            todo.extend(ast.iter_child_nodes(node))
        return names

    bodies = []
    for tree in trees:
        aliases = _aliases(tree)
        bodies += [(fn.name, calls(fn)) for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)]
    # Past the first hop only a name with one definition is followed: ``get`` or ``run`` would match everything.
    defined = collections.Counter(node.name for tree in trees for node in ast.walk(tree)
                                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    builders = {name for name, called in bodies if "AIAgent" in called}
    found = builders
    while found:
        followed = {name for name in builders if defined[name] == 1}
        found = {name for name, called in bodies if called & followed} - builders
        builders = builders | found
    return builders


def _builders_by_file(trees) -> dict:
    """Per file, the builders a call there can mean: one defined once anywhere, or here and not a coroutine here."""
    found = _agent_builders(trees.values())
    sync = {path: collections.Counter(n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))
            for path, tree in trees.items()}
    coros = {path: {n.name for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)}
             for path, tree in trees.items()}
    total = sum(sync.values(), collections.Counter())
    unique = {name for name in found if total[name] == 1} - set().union(*coros.values())
    return {path: unique | ((found & set(sync[path])) - coros[path]) for path in trees}


def _aliases(tree) -> dict[str, str]:
    """Local name -> the name it stands for: ``import x as y`` and ``build = self._create_agent``."""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            out.update({a.asname: a.name for a in node.names if a.asname})
        elif isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
            name = node.value.id if isinstance(node.value, ast.Name) else node.value.attr
            out.update({t.id: name for t in node.targets if isinstance(t, ast.Name) and t.id != name})
    return out


def _direct_calls_in_async_bodies(tree: ast.AST, callees=frozenset(BLOCKING_CALLEES)):
    """Yield (async_fn_name, lineno, callee) for direct calls in async bodies.

    Nested ``def``/``async def``/``lambda`` scopes are not descended: a call
    inside them is executed by whoever invokes that closure (to_thread), not by
    the coroutine itself.
    """
    aliases = _aliases(tree)

    class Walker(ast.NodeVisitor):
        def __init__(self):
            self.hits = []
            self._async_stack = []

        def visit_AsyncFunctionDef(self, node):
            self._async_stack.append(node.name)
            for stmt in node.body:
                self._scan(stmt)
            self._async_stack.pop()

        def _scan(self, node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                if isinstance(node, ast.AsyncFunctionDef):
                    self.visit_AsyncFunctionDef(node)
                return
            if isinstance(node, ast.Call):
                name = _callee_name(node)
                name = name if name in callees else aliases.get(name)
                if name in callees:
                    self.hits.append((self._async_stack[-1], node.lineno, name))
            for child in ast.iter_child_nodes(node):
                self._scan(child)

    w = Walker()
    w.visit(tree)
    return w.hits


@pytest.fixture(scope="module")
def trees():
    return {p: ast.parse(p.read_text(encoding="utf-8"), filename=str(p)) for p in FILES}


@pytest.fixture(scope="module")
def builders(trees):
    return _builders_by_file(trees)


@pytest.mark.parametrize("path", FILES, ids=[p.relative_to(GATEWAY).as_posix() for p in FILES])
def test_no_blocking_construction_directly_in_async_def(path: Path, trees, builders):
    hits = _direct_calls_in_async_bodies(trees[path], BLOCKING_CALLEES | builders[path])
    assert not hits, (
        f"{path.name}: heavy sync call(s) directly on the event loop — wrap in "
        f"asyncio.to_thread (see module docstring): "
        + ", ".join(f"{fn}:{ln} {callee}(...)" for fn, ln, callee in hits)
    )


def test_walker_catches_a_direct_call_and_ignores_to_thread_payload():
    """Negative control: the contract must actually fire."""
    bad = ast.parse(
        "async def h():\n"
        "    a = AIAgent(model='x')\n"
        "    b = await asyncio.to_thread(lambda: AIAgent(model='y'))\n"
        "    def inner():\n"
        "        return _check_unavailable_skill('z')\n"
        "    return a, b, inner\n"
    )
    hits = _direct_calls_in_async_bodies(bad)
    assert hits == [("h", 2, "AIAgent")]


def test_walker_sees_an_indirect_constructor_call(builders):
    """Negative control: a builder method or local closure called on the loop is a construction."""
    bad = ast.parse(
        "class A:\n"
        "    def _create(self):\n"
        "        return AIAgent()\n"
        "    async def h(self):\n"
        "        def _build():\n"
        "            return AIAgent()\n"
        "        a = self._create()\n"
        "        b = await asyncio.to_thread(_build)\n"
        "        return a, b, _build()\n"
    )
    assert _agent_builders([bad]) == {"_create", "_build"}
    assert [(ln, name) for _, ln, name in _direct_calls_in_async_bodies(bad, _agent_builders([bad]))] == [
        (7, "_create"), (9, "_build")]
    # The real builders are found, so the scan above is not blind.
    assert {"_create_agent", "_build_hyg_agent", "_build_tmp_agent"} <= set().union(*builders.values())


def test_walker_sees_two_hops_and_an_alias():
    bad = ast.parse(
        "from run_agent import AIAgent as Agent\n"
        "class A:\n"
        "    def _create(self):\n"
        "        return Agent()\n"
        "    def _outer(self):\n"
        "        return self._create()\n"
        "    async def h(self):\n"
        "        build = self._create\n"
        "        return self._outer(), build(), Agent(), await asyncio.to_thread(build)\n"
    )
    builders = _agent_builders([bad])
    assert builders == {"_create", "_outer"}
    assert [name for *_, name in _direct_calls_in_async_bodies(bad, BLOCKING_CALLEES | builders)] == [
        "_outer", "_create", "AIAgent"]


# ---------------------------------------------------------------------------
# One-hop ratchet: sync GatewayRunner helpers that reach a BLOCKING store method
# ---------------------------------------------------------------------------
#
# ``test_async_session_store`` forbids ``self.session_store.X(...)`` directly in
# an ``async def``.  The t_ac9e21cf stall slipped past it one hop away: an async
# body called a SYNC runner method, and THAT method called the store (which
# takes ``SessionStore._lock``).  This ratchet flags every direct call, from an
# ``async def``, to a sync ``GatewayRunner`` method that reaches a BLOCKING
# ``SessionStore`` member: one that takes ``_lock`` or touches ``_db`` (SQLite),
# directly or through other store methods (computed from gateway/session.py, so
# it tracks the store as it changes).  Pure helpers such as
# ``_generate_session_key`` are not blocking and are not flagged (t_cc8533d1:
# that narrowing retired 14 ``_session_key_for_source`` pins at once).
#
# Remaining pins must carry a reason; the list may only shrink.  A new site must
# be offloaded (``asyncio.to_thread`` or ``self.async_session_store``) instead.
KNOWN_ONE_HOP_STORE_CALLS: set[tuple[str, str]] = {
    # /stop must read the durable targets before its first await; ``snapshot_stop_targets`` reads
    # ``_entries`` under the in-memory lock and does no storage I/O.
    ("_interrupt_and_clear_session", "_snapshot_stop_durable_targets"),
    # Only after a clear of the turn marker failed: one in-memory lookup of an already loaded entry.
    ("_private_turn_may_start", "_turn_marker_stored"),
}
# ^ The historical entries — start / _restore_resume_pending_sessions_at_startup /
# _platform_reconnect_watcher -> _schedule_resume_pending_sessions — are now TWO hops:
# upstream (parity 2026-10-01) extracted the lock-held snapshot into the sync helper
# _resume_pending_candidates, which this one-hop walker cannot see. The accepted site is
# pinned by test_resume_snapshot_is_the_known_two_hop_site below instead. (It schedules
# resume tasks through StartupResumePool.submit -> asyncio.create_task, so it must run on
# the loop; it runs only at boot and on platform reconnect; since t_cc8533d1 SessionStore._lock
# never spans SQLite/fsync, so its locked snapshot waits only on in-memory critical sections.)

# The store lock and every door to SQLite: the pinned ``_db`` and the storage interface handles.
_BLOCKING_STORE_SEEDS = {
    "_lock", "_db", "persistence", "_scoped_persistence", "_routing_persistence",
    "_persistence_for_session_id", "_open_persistence_for_active_scope",
}


def _blocking_store_members(session_tree: ast.AST) -> set[str]:
    """SessionStore members that take ``_lock`` or reach ``_db``, transitively."""
    cls = next(
        n for n in ast.walk(session_tree)
        if isinstance(n, ast.ClassDef) and n.name == "SessionStore"
    )
    methods = {
        f.name: f for f in cls.body
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    calls: dict[str, set[str]] = {}
    blocking = set(_BLOCKING_STORE_SEEDS)
    for name, fn in methods.items():
        refs = set()
        for n in ast.walk(fn):
            if (
                isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id == "self"
            ):
                refs.add(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                refs.add(n.value)
        if refs & _BLOCKING_STORE_SEEDS:
            blocking.add(name)
        calls[name] = refs & set(methods)
    changed = True
    while changed:
        changed = False
        for name, refs in calls.items():
            if name not in blocking and refs & blocking:
                blocking.add(name)
                changed = True
    return blocking


def _is_store_expr(node, aliases: set[str]) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "session_store"
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    ) or (isinstance(node, ast.Name) and node.id in aliases)


def _reaches_blocking_store_member(fn: ast.AST, blocking: set[str]) -> bool:
    # Local names bound to the store (``store = self.session_store``,
    # ``_store = getattr(self, "session_store", None)``).
    aliases: set[str] = set()
    for n in ast.walk(fn):
        # ``store: SessionStore = self.session_store`` binds an alias too.
        targets = (n.targets if isinstance(n, ast.Assign)
                   else [n.target] if isinstance(n, ast.AnnAssign) and n.value is not None
                   else None)
        if targets and any(
            (isinstance(v, ast.Attribute) and v.attr == "session_store")
            or (isinstance(v, ast.Constant) and v.value == "session_store")
            for v in ast.walk(n.value)
        ):
            aliases.update(t.id for t in targets if isinstance(t, ast.Name))
    for n in ast.walk(fn):
        if isinstance(n, ast.Attribute) and n.attr in blocking and _is_store_expr(n.value, aliases):
            return True
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id in {"getattr", "hasattr"}
            and len(n.args) >= 2
            and _is_store_expr(n.args[0], aliases)
            and isinstance(n.args[1], ast.Constant)
            and n.args[1].value in blocking
        ):
            return True
    return False


def _sync_runner_methods_touching_store(tree: ast.AST, blocking: set[str]) -> set[str]:
    cls = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == "GatewayRunner"
    )
    return {
        fn.name for fn in cls.body
        if isinstance(fn, ast.FunctionDef) and _reaches_blocking_store_member(fn, blocking)
    }


def _one_hop_store_calls(tree: ast.AST, callees: set[str]) -> set[tuple[str, str]]:
    hits: set[tuple[str, str]] = set()

    def scan(node, owner):
        if isinstance(node, (ast.FunctionDef, ast.Lambda)):
            return
        if isinstance(node, ast.AsyncFunctionDef) and node is not owner:
            for stmt in node.body:
                scan(stmt, node)
            return
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
            and node.func.attr in callees
        ):
            hits.add((owner.name, node.func.attr))
        for child in ast.iter_child_nodes(node):
            scan(child, owner)

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for stmt in node.body:
                scan(stmt, node)
    return hits


def _parse(rel: str) -> ast.AST:
    path = REPO / rel
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _parse_with_mixins(rel: str, class_name: str, sibling_glob: str) -> ast.AST:
    """``_parse(rel)`` with the class's upstream-split mixin bodies folded back in.

    Parity 2026-10-01: upstream moved most of ``GatewayRunner`` into ``gateway/run_*.py`` and most
    of ``SessionStore`` into ``gateway/session_*.py`` as ``*Mixin`` classes. The walkers below key
    on ONE ``ClassDef`` named *class_name*, so every ``*Mixin`` class body from the sibling modules
    is appended to that class's body (module-level code stays where it was)."""
    tree = _parse(rel)
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == class_name)
    for path in sorted((REPO / "gateway").glob(sibling_glob)):
        sibling = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in sibling.body:
            if isinstance(node, ast.ClassDef) and node.name.endswith("Mixin"):
                cls.body.extend(node.body)
            else:
                tree.body.append(node)
    return tree


def _runner_tree() -> ast.AST:
    return _parse_with_mixins("gateway/run.py", "GatewayRunner", "run_*.py")


def _store_tree() -> ast.AST:
    return _parse_with_mixins("gateway/session.py", "SessionStore", "session_*.py")


def test_one_hop_session_store_calls_on_loop_only_shrink():
    tree = _runner_tree()
    blocking = _blocking_store_members(_store_tree())
    hits = _one_hop_store_calls(tree, _sync_runner_methods_touching_store(tree, blocking))
    new = sorted(hits - KNOWN_ONE_HOP_STORE_CALLS)
    stale = sorted(KNOWN_ONE_HOP_STORE_CALLS - hits)
    assert not new, (
        "async def calls a sync GatewayRunner method that reaches a blocking "
        "SessionStore member (_lock / state.db) on the event loop — wrap it in "
        "asyncio.to_thread: " + ", ".join(f"{a} -> {c}" for a, c in new)
    )
    assert not stale, (
        "fixed site(s) still pinned in KNOWN_ONE_HOP_STORE_CALLS — remove them "
        "so the ratchet tightens: " + ", ".join(f"{a} -> {c}" for a, c in stale)
    )


def test_resume_snapshot_is_the_known_two_hop_site():
    """The boot/reconnect resume scheduler still takes the store lock on the loop — via the
    extracted ``_resume_pending_candidates`` helper, whose body is the function of the same name in
    ``run_restored_delivery.py``. Pin that shape so its absence from ``KNOWN_ONE_HOP_STORE_CALLS``
    above is a measured fact, not the walker going blind."""
    tree = _runner_tree()
    snapshot = next(n for n in _parse("gateway/run_restored_delivery.py").body
                    if isinstance(n, ast.FunctionDef) and n.name == "resume_pending_candidates")
    assert "runner.session_store._lock" in ast.unparse(snapshot)
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "GatewayRunner")
    scheduler = next(
        fn for fn in cls.body
        if isinstance(fn, ast.FunctionDef) and fn.name == "_schedule_resume_pending_sessions"
    )
    assert any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "_resume_pending_candidates"
        for n in ast.walk(scheduler)
    )
    helper = next(fn for fn in cls.body
                  if isinstance(fn, ast.FunctionDef) and fn.name == "_resume_pending_candidates")
    assert "resume_pending_candidates(self, platform)" in ast.unparse(helper)


def test_blocking_store_members_track_the_real_store():
    """The callee set is derived from SessionStore, not hand-listed."""
    blocking = _blocking_store_members(_store_tree())
    # Lock-takers and SQLite paths, including transitive ones.
    for name in ("_ensure_loaded", "mark_resume_pending", "clear_resume_pending",
                 "has_platform_message_id_answerable", "_save"):
        assert name in blocking, name
    # Pure key derivation never blocks (t_cc8533d1 narrowing).
    assert "_generate_session_key" not in blocking


def test_one_hop_walker_fires_on_the_t_ac9e21cf_shape():
    """Negative control: the exact regressed shape must be caught."""
    bad = ast.parse(
        "class GatewayRunner:\n"
        "    def _lookup(self, k):\n"
        "        return self.session_store.lookup_persisted_route_identity(k)\n"
        "    def _alias(self, k):\n"
        "        store = getattr(self, 'session_store', None)\n"
        "        return store._ensure_loaded()\n"
        "    def _pure(self, s):\n"
        "        return self.session_store._generate_session_key(s)\n"
        "    async def handle(self, k):\n"
        "        a = self._lookup(k)\n"
        "        b = await asyncio.to_thread(self._lookup, k)\n"
        "        return a, b, self._alias(k), self._pure(k)\n"
    )
    blocking = {"lookup_persisted_route_identity", "_ensure_loaded"}
    callees = _sync_runner_methods_touching_store(bad, blocking)
    assert callees == {"_lookup", "_alias"}
    assert _one_hop_store_calls(bad, callees) == {
        ("handle", "_lookup"), ("handle", "_alias"),
    }


def test_annotated_alias_is_tracked():
    """``store: X = self.session_store`` is an alias like a plain assignment (#87)."""
    fn = ast.parse(
        "def _ann(self):\n"
        "    store: object = self.session_store\n"
        "    return store._ensure_loaded()\n"
    ).body[0]
    assert _reaches_blocking_store_member(fn, {"_ensure_loaded"})
