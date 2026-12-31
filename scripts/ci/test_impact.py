#!/usr/bin/env python3
"""Test-impact selection for the ``pull_request`` CI run.

Maps a PR's changed paths to the test files that can observe them, so the PR
run is a fast pre-filter instead of a second copy of the full suite.

SAFETY MODEL. This is a PRE-FILTER, never a gate. push:main and merge_group always
run the full matrix: the CLI returns full for every event but ``pull_request``.
main has had no merge queue since 2026-12, so a test this file leaves out first
runs after the merge, and a red one is a red main, not a queue eviction.
Even so, every ambiguity widens:

* a changed path in ``_FULL_TRIGGERS`` (conftest, pytest/uv config, the test
  runner, workflows) -> ``None`` (caller runs the full matrix);
* a changed ``tests/**/conftest.py`` -> every test under that directory;
* a changed source module with no dependent test -> ``None``;
* a selection above ``--max-pct`` of the suite's duration (``_MAX_SHARE``) -> ``None``.

WHAT A NARROWED RUN LEAVES OUT, and the full run on main catches: a test that reaches the
changed module only through an import inside a function of another module, or only through a
subprocess, the CLI or a plugin loader without naming the file. The share does not change
these rules: a wide selection leaves out the same kinds of tests as a small one.

MAPPING. A test file depends on module M when M is in the transitive closure of
what it references:

* test files: EVERY import (module, function and class scope) plus every
  dotted string literal that names a known module (``mock.patch("a.b.c")``,
  ``importlib.import_module("a.b")``), plus the imports of each ancestor
  ``conftest.py``;
* non-test modules: module-scope imports only (``if``/``try``/``with`` at module
  level included, ``if TYPE_CHECKING:`` excluded). Function-level imports are
  deliberately NOT followed: this codebase imports its god-modules lazily
  almost everywhere, and following those edges makes every module depend on
  every other (measured 2026-07-01: fan-in 1502/1935), i.e. selection
  degenerates to "always full". The full push:main run covers those edges.
* importing ``a.b.c`` also depends on ``a`` and ``a.b`` (their ``__init__``
  runs), and ``from a.b import c`` may name submodule ``a.b.c``.
* any changed path whose repo-relative path or basename appears verbatim in a
  test file selects it (fixtures, ``scripts/*.py`` loaded by path, shell
  scripts, JSON/YAML data).

REPO-WIDE SCANNERS. A narrowed selection always carries every test file that
walks the checkout itself (``rglob``/``os.walk``/``**`` glob/``git ls-files``
anchored on ``__file__``): ratchets such as
``tests/ci/test_no_new_source_proxy_asserts.py`` read EVERY file, so any diff
can turn them red and no import edge points at them. Leaving them out let
hermes-agent#1652 pass PR CI (646 files) and fail its own ratchet in two
merge groups (runs 37094706789, 37096549914), ejecting #1655/#1656 behind it.
A test that drives a ``scripts/`` or ``.github/`` file holding the walk (imported,
or named by file name) counts too: ``tests/scripts/test_boundary_lint.py`` leaves the walk to
``scripts/boundary_lint.py``, so hermes-agent#1419 merged with it red.
So does a test that imports a helper under ``tests/`` that parses the checkout's source
(``ast.parse`` in a file that uses ``__file__``): ``tests/gateway/_loop_atomic_write_reachability.py``
follows the gateway's imports without a tree walk, so hermes-agent#1939 merged with
``test_no_atomic_write_reachable_from_loop.py`` red and never run. The helper may be reached
through other helpers and test files.

TESTS THAT IMPORT TESTS. A test that imports another test file also depends on what that file
imports at module scope, over any number of such links, and on the file itself. hermes-agent#1648
turned ``test_kanban_linear_checkpoint_as_of.py`` red that way and did not run it. These tests and
the scanners are added after every run-the-full-suite check, so they never turn a full run into a
narrowed one.

Stdlib only: runs in the ``generate`` job before any venv exists.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import sys
import warnings
from pathlib import Path
from typing import Iterable

# Paths whose change can affect every test file. Exact paths, or prefixes
# ending in "/".
_FULL_TRIGGERS: tuple[str, ...] = (
    "conftest.py",
    "tests/conftest.py",
    "pyproject.toml",
    "uv.lock",
    "setup.py",
    "setup.cfg",
    "pytest.ini",
    "tox.ini",
    "sitecustomize.py",
    "scripts/run_tests.sh",
    "scripts/run_tests_parallel.py",
    "scripts/ci/test_impact.py",
    "tests/sys_modules_leak_gate.py",
    ".github/",
)

# A selection costing more than this share of the whole suite is not worth a
# narrowed matrix: run the full one. 0.6 until 2026-12-26 (t_3f9dff15): 7 of 20 PR runs
# selected 65 to 84% of the suite and ran all of it. ci.yaml sets it from
# vars.CI_PR_TEST_IMPACT_MAX_PCT; 60 restores the old cut-off.
_MAX_SHARE = 0.9
_OLD_MAX_SHARE = 0.6

_DEFAULT_DURATION = 2.0
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".worktrees"}
_TEST_SKIP_PARTS = {"integration", "e2e", "docker"}
_DOTTED_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$")
# A test that walks the repo tree (see REPO-WIDE SCANNERS above). Heuristic and
# deliberately wide: a false hit only adds a file to the PR pre-filter.
_TREE_WALK_RE = re.compile(
    r"\.rglob\(|\bos\.walk\(|\.glob\(\s*[rf]?[\"'][^\"'\n]*\*\*|[\"']ls-files[\"']"
)
# A helper under tests/ that parses source code (see REPO-WIDE SCANNERS above). Same bias.
_SOURCE_PARSE_RE = re.compile(r"\bast\.parse\(")


def _max_share(pct: str) -> float:
    """``--max-pct`` as a share. Empty is the default; a value that is no percentage falls back to
    the old, lower cut-off, which runs the full suite more often."""
    if not pct.strip():
        return _MAX_SHARE
    try:
        share = float(pct) / 100
    except ValueError:
        return _OLD_MAX_SHARE
    return share if 0 <= share <= 1 else _OLD_MAX_SHARE


def _scans_repo(text: str) -> bool:
    return "__file__" in text and _TREE_WALK_RE.search(text) is not None


def _names_file(text: str, names: Iterable[str]) -> bool:
    """True when ``text`` mentions one of the file names as a whole name."""
    return any(
        name in text and re.search(rf"(?<![\w-]){re.escape(name)}(?!\w)", text)
        for name in names
    )


def _module_name(rel: str) -> str:
    """``a/b/c.py`` -> ``a.b.c``; ``a/b/__init__.py`` -> ``a.b``."""
    parts = rel[:-3].split("/") if rel.endswith(".py") else rel.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _prefixes(name: str) -> Iterable[str]:
    parts = name.split(".")
    for i in range(1, len(parts) + 1):
        yield ".".join(parts[:i])


def _is_test_file(rel: str) -> bool:
    return (
        rel.startswith("tests/")
        and rel.rsplit("/", 1)[-1].startswith("test_")
        and rel.endswith(".py")
    )


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _module_scope_nodes(body: list[ast.stmt]) -> Iterable[ast.stmt]:
    """Statements that execute at import time (module scope)."""
    for node in body:
        yield node
        if isinstance(node, ast.If):
            if not _is_type_checking(node.test):
                yield from _module_scope_nodes(node.body)
            yield from _module_scope_nodes(node.orelse)
        elif isinstance(node, ast.Try) or (
            sys.version_info >= (3, 11) and isinstance(node, ast.TryStar)
        ):
            yield from _module_scope_nodes(node.body)
            for handler in node.handlers:
                yield from _module_scope_nodes(handler.body)
            yield from _module_scope_nodes(node.orelse)
            yield from _module_scope_nodes(node.finalbody)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            yield from _module_scope_nodes(node.body)


def _refs_from_import(node: ast.stmt, package: str) -> set[str]:
    out: set[str] = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            out.update(_prefixes(alias.name))
    elif isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            pkg_parts = package.split(".") if package else []
            keep = len(pkg_parts) - (node.level - 1)
            if keep < 0:
                return out
            anchor = ".".join(pkg_parts[:keep])
            base = f"{anchor}.{base}" if anchor and base else (anchor or base)
        if not base:
            return out
        out.update(_prefixes(base))
        for alias in node.names:
            if alias.name != "*":
                out.add(f"{base}.{alias.name}")
    return out


class _Index:
    """Reverse dependency index over one checkout."""

    def __init__(self, repo_root: Path) -> None:
        self.root = repo_root
        self.test_files: list[str] = []
        self.modules: set[str] = set()
        # module-scope import edges of non-test modules: importer -> refs
        self.source_refs: dict[str, set[str]] = {}
        # every reference of a test file (imports anywhere + dotted strings)
        self.test_refs: dict[str, set[str]] = {}
        # module-scope import edges of test files: importer -> refs
        self.test_module_refs: dict[str, set[str]] = {}
        self.test_text: dict[str, str] = {}
        self.repo_scanners: list[str] = []
        self.parse_failures: list[str] = []
        self._build()

    def _walk(self) -> Iterable[str]:
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for fn in filenames:
                if fn.endswith(".py"):
                    full = Path(dirpath) / fn
                    yield full.relative_to(self.root).as_posix()

    def _build(self) -> None:
        files = sorted(self._walk())
        # tool scripts that walk the repo: module name -> file name
        walkers: dict[str, str] = {}
        # helpers under tests/ that parse the checkout's source
        source_parsers: set[str] = set()
        self.modules = {_module_name(rel) for rel in files}
        for rel in files:
            try:
                text = (self.root / rel).read_text(encoding="utf-8-sig", errors="replace")
                with warnings.catch_warnings():
                    # Test-file docstring escapes are not our signal; keep CI logs clean.
                    warnings.simplefilter("ignore", SyntaxWarning)
                    tree = ast.parse(text, filename=rel)
            except (OSError, SyntaxError, ValueError):
                self.parse_failures.append(rel)
                continue
            mod = _module_name(rel)
            package = mod if rel.endswith("__init__.py") else mod.rpartition(".")[0]
            module_refs: set[str] = set()
            for node in _module_scope_nodes(tree.body):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    module_refs |= _refs_from_import(node, package)
            if _is_test_file(rel):
                refs: set[str] = set()
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        refs |= _refs_from_import(node, package)
                    elif (
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and _DOTTED_RE.match(node.value)
                    ):
                        refs.update(
                            p for p in _prefixes(node.value) if p in self.modules
                        )
                self.test_refs[rel] = refs
                self.test_module_refs[mod] = module_refs
                self.test_text[rel] = text
                if not any(part in _TEST_SKIP_PARTS for part in rel.split("/")[:-1]):
                    self.test_files.append(rel)
            else:
                self.source_refs[mod] = module_refs
                # The test runner walks tests/ to discover them; it is no ratchet.
                # No ``__file__`` needed here: the test may pass the root in.
                if (
                    rel.startswith(("scripts/", ".github/"))
                    and rel != "scripts/run_tests_parallel.py"
                    and _TREE_WALK_RE.search(text)
                ):
                    walkers[mod] = rel.rsplit("/", 1)[-1]
                # tests/gateway/conftest.py parses the tests beside it, which select themselves.
                if (
                    rel.startswith("tests/")
                    and not rel.endswith("/conftest.py")
                    and "__file__" in text
                    and _SOURCE_PARSE_RE.search(text)
                ):
                    source_parsers.add(mod)
        source_parsers = self.affected_modules(source_parsers, through_tests=True)
        self.repo_scanners = [
            t
            for t in self.test_files
            if _scans_repo(self.test_text[t])
            or not walkers.keys().isdisjoint(self.test_refs[t])
            or _names_file(self.test_text[t], walkers.values())
            or not source_parsers.isdisjoint(self.test_refs[t])
        ]

    def affected_modules(self, changed_modules: set[str], through_tests: bool = False) -> set[str]:
        """Changed modules plus every module that imports one at module scope.
        ``through_tests`` also follows the imports of test files."""
        reverse: dict[str, set[str]] = {}
        edges = self.source_refs | self.test_module_refs if through_tests else self.source_refs
        for importer, refs in edges.items():
            for ref in refs:
                reverse.setdefault(ref, set()).add(importer)
        affected = set(changed_modules)
        stack = list(changed_modules)
        while stack:
            name = stack.pop()
            for importer in reverse.get(name, ()):
                if importer not in affected:
                    affected.add(importer)
                    stack.append(importer)
        return affected

    def dependents(self, affected: set[str]) -> set[str]:
        """Test files that reference one of ``affected``, themselves or in a conftest.py above."""
        return {
            t
            for t in self.test_files
            if not affected.isdisjoint(self.test_refs.get(t, ()))
            or any(not affected.isdisjoint(self.source_refs.get(c, ())) for c in _conftest_modules(t))
        }


def _conftest_modules(test_rel: str) -> list[str]:
    parts = test_rel.split("/")[:-1]
    return [
        _module_name("/".join(parts[:i] + ["conftest.py"]))
        for i in range(1, len(parts) + 1)
    ]


def _full_trigger(path: str) -> bool:
    return any(
        path.startswith(t) if t.endswith("/") else path == t for t in _FULL_TRIGGERS
    )


def select(
    changed_paths: Iterable[str],
    repo_root: Path,
    durations: dict[str, float] | None = None,
    index: _Index | None = None,
    max_share: float = _MAX_SHARE,
) -> tuple[list[str] | None, str]:
    """Return ``(selected_test_files, reason)``; ``None`` means run the full suite."""
    paths = sorted({p.strip() for p in changed_paths if p.strip()})
    if not paths:
        return None, "empty diff"
    for p in paths:
        if "\\" in p or any(part in {"", ".", ".."} for part in p.split("/")):
            return None, f"malformed path {p!r}"
        if _full_trigger(p):
            return None, f"{p} can affect every test"
    idx = index or _Index(repo_root)
    selected: set[str] = set()
    changed_modules: set[str] = set()
    for p in paths:
        name = p.rsplit("/", 1)[-1]
        if name == "conftest.py":
            prefix = p[: -len(name)]
            selected.update(t for t in idx.test_files if t.startswith(prefix))
            changed_modules.add(_module_name(p))
            continue
        if _is_test_file(p):
            if p in idx.test_files:
                selected.add(p)
            continue
        if p.endswith(".py"):
            changed_modules.add(_module_name(p))
        # Verbatim path / basename mention: data files, scripts loaded by path.
        for t in idx.test_files:
            text = idx.test_text[t]
            if p in text or name in text:
                selected.add(t)
    if changed_modules:
        selected |= idx.dependents(idx.affected_modules(changed_modules))
    # Belt and braces: a changed non-test module that no selected test reaches
    # is a linkage the static graph cannot see (plugin loader, subprocess, CLI).
    for p in paths:
        if (
            p.endswith(".py")
            and not _is_test_file(p)
            and p.rsplit("/", 1)[-1] != "conftest.py"
            and (idx.root / p).exists()
            and not _reached_by_selection(idx, _module_name(p), selected)
        ):
            return None, f"{p}: no test depends on it statically"
    if not selected:
        return None, "no test file selected"
    # Repo-wide scanners see every diff (module docstring, REPO-WIDE SCANNERS).
    selected.update(idx.repo_scanners)
    # Added last: nothing above may count these as proof that a change is covered.
    changed_tests = {_module_name(p) for p in paths if _is_test_file(p)}
    selected |= idx.dependents(idx.affected_modules(changed_modules | changed_tests, through_tests=True))
    durations = durations or {}
    total = sum(durations.get(t, _DEFAULT_DURATION) for t in idx.test_files) or 1.0
    chosen = sum(durations.get(t, _DEFAULT_DURATION) for t in selected)
    share = chosen / total
    if share > max_share:
        return None, f"selection is {share:.0%} of suite duration (> {max_share:.0%})"
    return sorted(selected), f"{len(selected)} files, {share:.1%} of suite duration"


def _reached_by_selection(idx: _Index, mod: str, selected: set[str]) -> bool:
    """True when some selected test depends on ``mod`` through the graph or
    mentions its file verbatim."""
    affected = idx.affected_modules({mod})
    rel_hint = mod.replace(".", "/")
    for t in selected:
        refs = set(idx.test_refs.get(t, ()))
        for conf in _conftest_modules(t):
            refs |= idx.source_refs.get(conf, set())
        if refs & affected or rel_hint in idx.test_text.get(t, ""):
            return True
    # Basename mention (e.g. a script loaded via spec_from_file_location).
    base = mod.rsplit(".", 1)[-1] + ".py"
    return any(base in idx.test_text.get(t, "") for t in selected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--durations", default=None, help="test_durations.json")
    parser.add_argument(
        "--event",
        required=True,
        help="github.event_name. Anything but pull_request selects the full suite.",
    )
    parser.add_argument(
        "--full-slices",
        type=int,
        default=16,
        help="Slice count of the full matrix; the narrowed matrix scales from it.",
    )
    parser.add_argument(
        "--max-pct",
        default="",
        help="Run the full suite when the selection is above this percentage of it (default: 90).",
    )
    parser.add_argument(
        "--files-out",
        default=None,
        help="Write the selected test files here, one per line (only when narrowed).",
    )
    parser.add_argument(
        "changed", nargs="*", help="changed paths (default: read stdin, one per line)"
    )
    args = parser.parse_args(argv)
    if args.event != "pull_request":
        # merge_group and push:main are never narrowed.
        files, reason, slices = None, f"event {args.event!r} always runs full", 0
    else:
        changed = args.changed or sys.stdin.read().splitlines()
        durations: dict[str, float] = {}
        if args.durations and Path(args.durations).is_file():
            durations = json.loads(Path(args.durations).read_text(encoding="utf-8-sig"))
        idx = _Index(Path(args.repo_root))
        files, reason = select(changed, idx.root, durations, idx, _max_share(args.max_pct))
        slices = 0
        if files is not None:
            total = sum(durations.get(t, _DEFAULT_DURATION) for t in idx.test_files)
            chosen = sum(durations.get(t, _DEFAULT_DURATION) for t in files)
            share = chosen / total if total else 1.0
            slices = max(1, min(args.full_slices, math.ceil(share * args.full_slices)))
            slices = min(slices, len(files))
            if args.files_out:
                Path(args.files_out).write_text("\n".join(files) + "\n", encoding="utf-8")
    print(f"Test impact: {reason}", file=sys.stderr)
    # slices == 0 means: run the full matrix.
    print(json.dumps({"slices": slices, "reason": reason, "count": len(files or [])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
