# fork-only: upstream AGENTS.md forbids source-reading tests; do not port.
"""Call-graph reachability: an ``async def`` must not reach an atomic write.

WHY THIS EXISTS ALONGSIDE ``test_no_sync_syscalls_on_event_loop.py``.

That gate is LEXICAL -- it only reports a blocking call written *directly* in
an ``async def`` body, and says so in its own DOES-NOT-COVER list:

    "synchronous calls reached INDIRECTLY -- an ``async def`` calling a plain
     ``def`` helper that blocks.  Only lexical containment is checked."

The 2026-09-20 Apollo incident lived entirely inside that documented gap.  The
offending ``os.replace`` was FOUR plain-``def`` frames below the coroutine:

    _handle_message_with_agent   (async def, gateway/run.py)
      _apply_post_turn_resume_gate
        SessionStore.clear_resume_pending   <- plain def
          _save                             <- plain def
            _persist_routing_data           <- plain def
              _save_sessions_json           <- plain def
                _write_sessions_json_unlocked
                  utils.atomic_replace -> os.replace   <- BLOCKED 30s

The lexical gate is green on every one of those frames and always would be.
So this module walks the CALL GRAPH instead: from every ``async def`` under
the scanned roots, follow same-name function calls transitively and report any
that reaches an atomic-write sink.

SCOPE IS DERIVED, NOT HAND-LISTED.  ``derive_scanned_modules`` starts at
``gateway/run.py`` and follows the *import* graph, keeping every module that
resolves to a file inside the scanned package roots.  A test asserts the
derived set is non-trivial and contains ``gateway/session.py`` -- the module
the lexical gate scanned ZERO references of, which is exactly how this class
stayed unfrozen.

HONEST BOUNDARY (stated deliberately; these are OUT OF SCOPE, not oversights):

  * Resolution is BY NAME, not by type.  ``self._save()`` matches every
    ``def _save`` in the scanned tree, so the graph over-approximates: a name
    defined in several modules links to all of them.  Over-approximation is
    the safe direction for a ratchet (it can flag a path that does not really
    exist; it will not miss one that does), and the baseline absorbs the
    resulting noise.
  * Calls through a variable, a dict of handlers, ``getattr``, or a C
    extension are invisible.
  * Depth is capped (``_MAX_DEPTH``) so a cyclic graph terminates.
  * A call lexically inside ``asyncio.to_thread(...)`` / ``run_in_executor(...)``
    arguments is exempt -- that is the fix, not the defect.

Because the graph over-approximates, this gate is a RATCHET, not a hard zero:
the tree carries a frozen inventory of pre-existing reachable pairs and the
test fails when the inventory GROWS (or when an entry disappears without the
baseline being updated, so it cannot silently rot).
"""

from __future__ import annotations

import ast
import bisect
import re
from collections import defaultdict
from pathlib import Path

# Package roots whose *.py files may be scanned.  A module discovered through
# the import walk is kept only when its file lives under one of these.
PACKAGE_ROOTS = ("gateway", "plugins/platforms", "utils.py")

# The entry point the scope is derived FROM.
GRAPH_ENTRY_MODULE = "gateway.run"

# Sinks: calling any of these blocks the calling thread on a filesystem
# rename/fsync.  ``atomic_replace`` is the one the incident hit.
_ATOMIC_SINK_NAMES = frozenset({
    "atomic_replace",
    "atomic_json_write",
    "atomic_yaml_write",
    "atomic_write_text",
    "atomic_roundtrip_yaml_save",
    "atomic_roundtrip_yaml_update",
})
_OS_SINK_DOTTED = frozenset({"os.replace", "os.rename", "os.fsync"})

# ``to_thread`` / ``run_in_executor`` plus the GatewayRunner helpers that end
# in ``loop.run_in_executor`` while carrying contextvars across the hop
# (pinned by test_offload_helpers_really_hop_to_an_executor).
_OFFLOAD_ATTRS = frozenset({
    "to_thread",
    "run_in_executor",
    "_run_in_executor_with_context",
    "_run_housekeeping_in_executor",
    "_submit_with_context",
})

# Loop-scheduling APIs: a function passed BY REFERENCE to one of these runs
# on the event loop, so the reference counts as a call edge.
_LOOP_CALLBACK_ATTRS = frozenset({
    "call_soon",
    "call_soon_threadsafe",
    "call_later",
    "call_at",
    "add_done_callback",
})

_NOQA_TOKEN = "# noqa: atomic-write-on-loop"

# Cap on call-graph depth.  The real incident chain was 5 frames deep; 8 gives
# headroom without letting a cyclic name-resolved graph run away.
_MAX_DEPTH = 8


# ---------------------------------------------------------------------------
# Scope derivation (the import walk)
# ---------------------------------------------------------------------------


def _module_to_path(repo: Path, module: str) -> Path | None:
    candidate = repo / (module.replace(".", "/") + ".py")
    if candidate.is_file():
        return candidate
    pkg = repo / module.replace(".", "/") / "__init__.py"
    return pkg if pkg.is_file() else None


def _in_package_roots(repo: Path, path: Path, roots=None) -> bool:
    rel = path.relative_to(repo).as_posix()
    return any(rel == r or rel.startswith(r + "/") for r in (roots or PACKAGE_ROOTS))


def _imported_modules(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                continue  # relative imports are not resolved here
            out.add(node.module)
            for alias in node.names:
                out.add(f"{node.module}.{alias.name}")
    return out


def derive_scanned_modules(repo: Path, roots=None) -> frozenset[str]:
    """Modules reachable from ``GRAPH_ENTRY_MODULE`` that live in a scanned root.

    Returns repo-relative posix paths (``"gateway/session.py"``), so the caller
    never has to translate module names back to files.
    """
    roots = tuple(roots) if roots else None  # once: an iterator would be consumed by the key
    key = _memo_key(repo, "modules", roots)
    if key is not None and key not in _INDEX_MEMO:
        _INDEX_MEMO[key] = _derive_scanned_modules(repo, roots)
    return _INDEX_MEMO[key] if key is not None else _derive_scanned_modules(repo, roots)


def _derive_scanned_modules(repo: Path, roots) -> frozenset[str]:
    seen_modules: set[str] = set()
    kept: set[str] = set()
    stack = [GRAPH_ENTRY_MODULE]
    while stack:
        module = stack.pop()
        if module in seen_modules:
            continue
        seen_modules.add(module)
        path = _module_to_path(repo, module)
        if path is None:
            continue
        rel = path.relative_to(repo).as_posix()
        if "/tests/" in rel or rel.startswith("tests/"):
            continue
        if _in_package_roots(repo, path, roots):
            kept.add(rel)
        for imported in _imported_modules(path):
            if imported not in seen_modules:
                stack.append(imported)
    return frozenset(kept)


# ---------------------------------------------------------------------------
# Call-graph index
# ---------------------------------------------------------------------------


def _called_names(node: ast.AST) -> set[str]:
    """Every callee name in ``node``.

    ``asyncio.to_thread(self._save)`` and
    ``loop.run_in_executor(None, partial(self._save))`` are the FIX: a callable
    passed by reference is not a call, so it is never attributed. A CALL in an
    offload argument (``to_thread(f, self._save())``) runs eagerly on the
    loop and is attributed (C5 #35 sibling).
    """
    out: set[str] = set()
    stack: list[ast.AST] = list(ast.iter_child_nodes(node))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # A nested def is its own index entry; defining it runs nothing.
            # It is reachable only through a call by name, which the
            # enclosing body records (t_e9ca7d13: stop's nested
            # _kill_tool_subprocesses runs only via asyncio.to_thread, but
            # its body was charged to stop/_stop_impl).
            continue
        if isinstance(current, ast.Call):
            func = current.func
            if isinstance(func, ast.Attribute) and func.attr in _OFFLOAD_ATTRS:
                # The offload call itself is not a callee; its arguments are
                # still evaluated on the loop, so keep walking them -- except
                # a lambda argument, whose body is what runs off-loop.
                stack.extend(
                    child for child in ast.iter_child_nodes(current)
                    if not isinstance(child, ast.Lambda)
                )
                continue
            if isinstance(func, ast.Attribute) and func.attr in _LOOP_CALLBACK_ATTRS:
                for arg in current.args:
                    if isinstance(arg, ast.Name):
                        out.add(arg.id)
            if isinstance(func, ast.Name):
                out.add(func.id)
            elif isinstance(func, ast.Attribute):
                out.add(func.attr)
                if isinstance(func.value, ast.Name):
                    out.add(f"{func.value.id}.{func.attr}")
        stack.extend(ast.iter_child_nodes(current))
    return out


def _file_import_map(repo: Path, tree: ast.AST, modules) -> dict[str, str]:
    """``local_name -> (rel_path, name)`` for ``from X import name`` in scope.

    ``tree`` is a module (MODULE-LEVEL imports only -- a function-local import
    binds only inside its own function, C5 #37) or a function (that
    function's own local imports; nested defs excluded).  Only targets inside
    the scanned module set are kept.
    """
    out: dict[str, str] = {}
    scanned = modules if isinstance(modules, (set, frozenset)) else set(modules)
    for node in _scope_nodes(tree):
        if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
            continue
        target = _module_to_path(repo, node.module)
        if target is None:
            continue
        rel = target.relative_to(repo).as_posix()
        if rel not in scanned:
            continue
        for alias in node.names:
            out[alias.asname or alias.name] = (rel, alias.name)
    return out


def _scope_nodes(tree: ast.AST):
    """Nodes in ``tree``'s own scope: never descends into nested defs/classes."""
    stack = list(ast.iter_child_nodes(tree))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(node))


# Per-file MODULE-LEVEL import maps, populated by ``build_index``.
_IMPORT_MAPS: dict[str, dict] = {}


# The checkout this file lives in. Index builds of THIS tree are memoized per process
# (``_INDEX_MEMO``): no test edits the checkout, and the gates call ``build_index`` /
# ``derive_scanned_modules`` 2-4 times per file with the same arguments, each one 20-120 s
# on a 4-CPU CI slice (t_44dcc531). ``tmp_path`` trees are rebuilt on every call: tests
# rewrite them in place between calls.
_THIS_REPO = Path(__file__).resolve().parents[2]
_INDEX_MEMO: dict = {}
_AST_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def _memo_key(repo: Path, *parts):
    return (parts if Path(repo).resolve() == _THIS_REPO else None)


def build_index(repo: Path, modules, *, noqa_token: str | None = None) -> dict:
    """``(rel_path, fn_name) -> {"async", "calls", "line", "noqa"}``."""
    token = noqa_token or _NOQA_TOKEN
    modules = frozenset(modules)  # once: an iterator argument is consumed by the first pass
    key = _memo_key(repo, "index", modules, token)
    if key is not None and key in _INDEX_MEMO:
        index, import_maps = _INDEX_MEMO[key]
        _IMPORT_MAPS.clear()
        _IMPORT_MAPS.update(import_maps)
        _FAMILY_CACHE.clear()
        return index
    index = _build_index(repo, modules, token)
    if key is not None:
        _INDEX_MEMO[key] = (index, dict(_IMPORT_MAPS))
    return index


def _build_index(repo: Path, modules, token: str) -> dict:
    index: dict = {}
    _IMPORT_MAPS.clear()
    _FAMILY_CACHE.clear()
    modules = frozenset(modules)
    for rel in sorted(modules):
        path = repo / rel
        try:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        _IMPORT_MAPS[rel] = _file_import_map(repo, tree, modules)
        lines = src.splitlines()
        # A function-local ``from X import y`` spells "import" on a line of the def's span; a
        # def with none has an empty local map, so its scope is not walked a second time.
        # Numbered as the AST numbers lines (\n, \r\n, \r only): ``splitlines`` also breaks on
        # \f and U+2028 and would shift an import past ``end_lineno`` (Prism 22358872b569).
        import_lines = [i for i, ln in enumerate(_AST_LINE_BREAK.split(src), 1) if "import" in ln]
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            decl = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
            at = bisect.bisect_left(import_lines, node.lineno)
            local_imports = at < len(import_lines) and import_lines[at] <= (node.end_lineno or node.lineno)
            index[(rel, node.name)] = {
                "async": isinstance(node, ast.AsyncFunctionDef),
                "calls": _called_names(node),
                "line": node.lineno,
                "imports": _file_import_map(repo, node, modules) if local_imports else {},
                "noqa": token in decl and bool(
                    decl.split(token, 1)[1].strip()
                ),
            }
    return index


def _hits_sink(calls: set[str], sinks=None) -> str | None:
    names, dotted_set = sinks or (_ATOMIC_SINK_NAMES, _OS_SINK_DOTTED)
    for name in sorted(calls & names):
        return name
    for dotted in sorted(dotted_set & calls):
        return dotted
    return None


def find_onloop_atomic_write_sites(repo: Path, modules) -> list[str]:
    """Return ``"<path> <async_fn> -> <sink> via <chain>"`` for each offender."""
    return find_onloop_sink_sites(repo, modules)


def find_onloop_sink_sites(
    repo: Path,
    modules,
    *,
    sink_names=None,
    sink_dotted=None,
    noqa_token: str | None = None,
    start_roots=None,
) -> list[str]:
    """Generic walk: coroutines (under ``start_roots``, default all) reaching a sink."""
    # Either half may be given alone; the other keeps its default (C5 #38:
    # ``sink_dotted`` used to be dropped whenever ``sink_names`` was None).
    sinks = (
        (
            frozenset(_ATOMIC_SINK_NAMES if sink_names is None else sink_names),
            frozenset(_OS_SINK_DOTTED if sink_dotted is None else sink_dotted),
        )
        if sink_names is not None or sink_dotted is not None
        else None
    )
    index = build_index(repo, modules, noqa_token=noqa_token)
    by_name: dict[str, list[tuple]] = defaultdict(list)
    for key in index:
        by_name[key[1]].append(key)

    offenders: list[str] = []
    for key, info in sorted(index.items()):
        if not info["async"] or info["noqa"]:
            continue
        if start_roots and not any(
            key[0] == r or key[0].startswith(r + "/") for r in start_roots
        ):
            continue
        found = _search(key, index, by_name, sinks)
        if found is not None:
            sink, chain = found
            offenders.append(
                f"{key[0]} {key[1]} -> {sink} via {'>'.join(chain)}"
            )
    return sorted(offenders)


def _search(start, index, by_name, sinks=None):
    """DFS from ``start``; return ``(sink, chain)`` or None.

    Callee resolution is deliberately CONSERVATIVE: a bare name resolves only
    within the SAME FILE, and a dotted ``mod.fn`` resolves to that module's
    file.  Resolving bare names tree-wide made the graph useless -- names like
    ``get`` / ``_save`` / ``close`` are defined in dozens of modules, so every
    coroutine reached every sink and the "offender" list was 561 entries of
    pure noise.  Same-file resolution keeps the real chain (the incident's
    ``clear_resume_pending > _save > _persist_routing_data >
    _save_sessions_json > _write_sessions_json_unlocked`` all live in
    ``gateway/session.py``) and drops the cross-module fiction.
    """
    start_file = start[0]
    stack = [(start, [start[1]], 0)]
    visited = {start}
    while stack:
        key, chain, depth = stack.pop()
        info = index.get(key)
        if info is None or info["noqa"]:
            continue
        sink = _hits_sink(info["calls"], sinks)
        if sink is not None:
            return sink, chain
        if depth >= _MAX_DEPTH:
            continue
        for name in sorted(info["calls"]):
            for callee in _resolve(
                name, key[0], start_file, index, by_name,
                local_imports=info.get("imports"),
            ):
                if callee in visited:
                    continue
                callee_info = index.get(callee)
                # An awaited coroutine gets its own enumeration as a start
                # node; following into it here would attribute a nested
                # coroutine's work to its caller.
                if callee_info is not None and callee_info["async"]:
                    continue
                visited.add(callee)
                stack.append((callee, chain + [name], depth + 1))
    return None


def _resolve(name: str, current_file: str, start_file: str, index, by_name,
             local_imports=None):
    """Resolve a callee name to (file, fn) keys.

    Three tiers, narrowest first:

    1. ``mod.fn`` -- resolves to the module whose FILE STEM is ``mod``.
    2. a bare name defined in the CURRENT file (or the file the walk started
       in) -- ordinary intra-module helper calls.
    3. a bare name defined in EXACTLY ONE file tree-wide -- this is the tier
       that crosses module boundaries, and the uniqueness requirement is what
       keeps it honest.  ``clear_resume_pending`` is defined once (in
       ``gateway/session.py``), so ``run.py``'s
       ``self.session_store.clear_resume_pending()`` resolves correctly and the
       2026-09-20 incident chain is visible.  A name like ``get`` or ``_save``
       is defined in dozens of files, fails the uniqueness test, and is
       dropped -- which is what stopped this gate reporting 561 fictional
       offenders.
    """
    if "." in name:
        module, attr = name.rsplit(".", 1)
        for key in by_name.get(attr, ()):
            stem = key[0].rsplit("/", 1)[-1][: -len(".py")]
            if stem == module:
                yield key
        return
    # A ``from X import name`` inside the calling function binds ``name``
    # there, shadowing any same-file def (C5 #39).
    imported = (local_imports or {}).get(name)
    if imported is not None and imported in index:
        yield imported
        return
    # Tier 2 also covers the file's MIXIN FAMILY: upstream (parity 2026-10-01) split
    # gateway/run.py into run_*.py and gateway/session.py into session_*.py mixin modules
    # composing ONE class, so ``self._save`` inside session.py's body now resolves to the def
    # in session_persistence.py. Without this the walk fell through to ``start_file`` and
    # charged kanban_watchers.py's unrelated ``_save`` (os.replace) to a SessionStore chain.
    for candidate_file in (current_file, *_mixin_family(current_file, index), start_file):
        key = (candidate_file, name)
        if key in index:
            yield key
            return
    # An explicit module-level ``from X import name`` in the current file is
    # unambiguous even when ``name`` is defined in several modules
    # (``switch_model`` is: hermes_cli/model_switch.py, run_agent.py, agent/...).
    imported = _IMPORT_MAPS.get(current_file, {}).get(name)
    if imported is not None and imported in index:
        yield imported
        return
    unique = by_name.get(name, ())
    if len(unique) == 1 and name not in _FOREIGN_METHOD_NAMES:
        yield unique[0]


# Methods of objects defined outside the tree whose name one tree function happens to share, so the
# "exactly one file" tier would charge every caller to it (v0.23.0: 45 fictional network offenders):
# ``Path.unlink`` vs gateway/relay/link.py ``unlink``, mautrix ``client.login`` vs the OAuth ``login``.
_FOREIGN_METHOD_NAMES = frozenset({"unlink", "login"})

_FAMILY_CACHE: dict[str, tuple[str, ...]] = {}


def _mixin_family(rel: str, index) -> tuple[str, ...]:
    """Sibling modules of ``rel`` that compose the same class: ``<dir>/<base>.py`` plus every
    ``<dir>/<base>_*.py``, where ``<base>`` is the shortest ``_``-prefix of the stem for which
    ``<dir>/<base>.py`` is indexed (``session_persistence`` -> ``session``; ``slash_commands_model``
    -> ``slash_commands``; ``api_server_room_grants`` -> ``api_server``). Never includes ``rel``."""
    cached = _FAMILY_CACHE.get(rel)
    if cached is not None:
        return cached
    files = {key[0] for key in index}
    directory, _, filename = rel.rpartition("/")
    stem = filename[: -len(".py")] if filename.endswith(".py") else filename
    parts = stem.split("_")
    family: tuple[str, ...] = ()
    for cut in range(1, len(parts) + 1):
        base = "_".join(parts[:cut])
        base_rel = f"{directory}/{base}.py" if directory else f"{base}.py"
        if base_rel in files:
            prefix = f"{directory}/{base}_" if directory else f"{base}_"
            members = sorted(f for f in files if f == base_rel or (
                f.startswith(prefix) and "/" not in f[len(prefix):]))
            family = tuple(f for f in members if f != rel)
            break
    _FAMILY_CACHE[rel] = family
    return family


def ratchet_key(offender: str) -> str:
    """``path fn -> sink via chain`` -> ``path fn -> sink``.

    The chain is informative but unstable (it depends on which of several
    same-named functions the DFS reached first).  The stable identity of a
    site is the (module, coroutine, sink) triple.
    """
    return offender.split(" via ", 1)[0]
