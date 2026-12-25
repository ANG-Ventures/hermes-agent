#!/usr/bin/env python3
"""Per-file parallel test runner.

The minimum-viable replacement for pytest-xdist + a subprocess-isolation
plugin. Discovers test files under ``tests/`` (excluding integration/e2e
unless explicitly requested), then runs one ``python -m pytest <file>``
subprocess per file, with bounded parallelism (default: ``_default_workers()``).

Why per-file rather than per-test?
    Per-test spawn overhead (~250ms × 17k tests = 70min CPU minimum)
    swamped the actual work. Per-file spawn (~250ms × ~850 files = ~3.5min)
    fits in the budget while still giving every file a fresh Python
    interpreter — the only isolation boundary that actually matters
    (cross-file module-level state leakage was the original flake source;
    intra-file state is the test author's responsibility).

Why drop xdist entirely?
    xdist's persistent workers accumulate state across files, which is
    exactly the leakage we wanted to fix. xdist also adds complexity
    (loadfile vs loadscope, --max-worker-restart, internal control plane)
    that we don't need when the unit of work is "run pytest on one file".
    A subprocess.Popen pool gated by a semaphore is ~60 lines and does
    the job.

Usage:
    python scripts/run_tests_parallel.py [pytest_args...]

    Common pytest args pass through to each per-file pytest invocation
    (e.g. ``-q``, ``-v``, ``-x``, ``--tb=long``, ``-k 'pattern'``, ``--lf``)
    with no special separator — a bare ``-q`` "just works". Anything after
    a literal ``--`` is also passed through, and stacks with bare flags.
    ``-h``/``--help`` prints this usage; a bare flag pytest does not know
    (a typo like ``--jbs``) is a usage error here rather than a per-file
    pytest failure. Tokens after ``--`` are never validated.

Environment:
    HERMES_TEST_WORKERS  Worker-count CEILING (default: effective_cpus under CI,
                         at most 8 elsewhere).
                         Clamped to max(2, effective_cpus), where
                         effective_cpus is read from the cgroup CPU quota
                         rather than the host core count — `docker run
                         --cpus 2` on a 24-core box still reports 24 from
                         os.cpu_count(). Locally every worker also
                         takes a slot from the machine-wide pool that all
                         runs, vitest too, share (scripts/run_tests/slots.py), so an
                         explicit count is still bounded by the pool.
    HERMES_TEST_WORKERS_FORCE
                         Set to 1 to take HERMES_TEST_WORKERS/-j literally
                         and skip the quota clamp.
    HERMES_TEST_PATHS    Override discovery roots (colon-sep; on Windows
                         ';' also works and drive letters are handled;
                         default: 'tests')

Exit code: 0 if every file's pytest exited 0; 1 otherwise.
"""

from __future__ import annotations

import argparse
import base64
import codecs
import io
import fnmatch
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, Future
from pathlib import Path, PurePath
from typing import Callable, Dict, List, Optional, Tuple

# The CI lane selector owns the platforms() spec resolver; share it so the
# "skipped on this host" note and the lanes can never disagree.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.ci.list_os_marked_tests import gated_specs, spec_hosts
from scripts.run_tests import slots
from scripts.run_tests.split import plan_chunks
from scripts.run_tests_launch import start_pytest


def _sweep_killed_run_roots(root: str) -> None:
    """Remove per-file temp roots older runs left behind. Each attempt deletes its own root
    in ``finally``, but a runner that is SIGKILLed (a tool timeout, a stray pkill) never gets
    there and leaks one root per in-flight worker; nothing else looks at this directory, so
    983 of them (3.4 GB) accumulated on one host in three days. Idle for a day = dead."""
    try:
        from hermes_constants_scratch import prune_idle_entries
    except ImportError:  # runner invoked from outside the repo root
        return
    prune_idle_entries(Path(root), 24, frozenset())


def _rmtree_force(path: str) -> None:
    def _chmod_retry(fn, p, _exc):
        try:
            os.chmod(os.path.dirname(p) if fn is os.rmdir or fn is os.listdir else p, 0o700)
            os.chmod(p, 0o700)
            fn(p)
        except OSError:
            pass
    shutil.rmtree(path, onerror=_chmod_retry)

def _runner_scratch_root() -> str:
    """Per-run temp roots live on DISK, never the system temp dir: a full-suite run writes
    gigabytes of tmp_path fixtures and /tmp is RAM-backed tmpfs on many Linux hosts. /var/tmp is
    the FHS disk-backed temp root and is used because the alternatives fail tests that assume
    the root's shape: under the Hermes home conftest relocates the basetemp; under a dot-dir
    (~/.cache) the hidden-dir search tests see every fixture as hidden; anything longer than
    the old /tmp root pushes AF_UNIX test sockets past sun_path.

    The name is per-USER because a fixed literal in a world-writable sticky dir belongs to
    whoever created it first: a root-owned root (a container or system-service run) makes every
    later makedirs/mkdtemp here fail with EPERM for every other user on the host, with no way
    back that does not need root. Keying by uid means no run is blocked by another's leftovers.
    """
    name = "hermes-pytest" + (f"-{os.getuid()}" if hasattr(os, "getuid") else "")
    if os.name == "nt" or not os.path.isdir("/var/tmp"):  # no-tmp: ok — probing the disk-backed FHS root
        root = os.path.join(tempfile.gettempdir(), name)
    else:
        root = f"/var/tmp/{name}"  # no-tmp: ok — /var/tmp is disk-backed by FHS, never tmpfs
    os.makedirs(root, exist_ok=True)
    return root



def _default_workers() -> int:
    """Every CPU on a CI runner; at most 8 locally, where several checkouts share one machine
    (and each worker also waits for a slot in the shared pool: scripts/run_tests/slots.py)."""
    cpus = os.cpu_count() or 4
    return cpus if os.environ.get("CI") else min(cpus, 8)


# Default test discovery roots.
_DEFAULT_ROOTS = ["tests"]

# Where the kernel exposes this process's CPU quota. Overridable so the unit
# tests can point at a fixture tree instead of the real (unwritable) cgroupfs.
_CGROUP_ROOT = Path("/sys/fs/cgroup")


def effective_cpu_count(cgroup_root: Path = _CGROUP_ROOT) -> tuple[int, str]:
    """How many CPUs this process may actually use, and where we learned it.

    ``os.cpu_count()`` reports the HOST's cores, which is a lie inside a
    CFS-capped container: ``docker run --cpus 2`` on a 24-core box still
    reports 24 because ``--cpus`` sets a *quota*, not a cpuset. Sizing the
    worker pool off that number oversubscribes the quota by the ratio of the
    two (6x on the ACE-AI CI runners), and the resulting CFS throttling blows
    every wall-clock window and sqlite busy-timeout in the suite.

    Resolution order, first hit wins:
      1. cgroup v2 ``cpu.max``        ("<quota> <period>", or "max <period>")
      2. cgroup v1 ``cpu.cfs_quota_us`` / ``cpu.cfs_period_us`` (-1 = no quota)
      3. ``os.sched_getaffinity(0)``  (respects taskset/cpuset pinning)
      4. ``os.cpu_count()``           (macOS/Windows have no affinity call)

    Quotas are rounded UP: ``--cpus 1.5`` is closer to 2 usable CPUs than 1,
    and flooring a sub-1.0 quota to zero would be nonsense. Any unreadable or
    malformed file degrades to the next source rather than raising — a broken
    cgroupfs must not take down the whole test run.
    """
    # 1. cgroup v2
    try:
        raw = (cgroup_root / "cpu.max").read_text(encoding="utf-8-sig").split()
        if len(raw) == 2 and raw[0] != "max":
            quota, period = int(raw[0]), int(raw[1])
            if quota > 0 and period > 0:
                return max(1, -(-quota // period)), "cgroup-v2"
    except Exception:
        pass

    # 2. cgroup v1
    try:
        quota = int(
            (cgroup_root / "cpu" / "cpu.cfs_quota_us").read_text(encoding="utf-8-sig")
        )
        period = int(
            (cgroup_root / "cpu" / "cpu.cfs_period_us").read_text(encoding="utf-8-sig")
        )
        if quota > 0 and period > 0:
            return max(1, -(-quota // period)), "cgroup-v1"
    except Exception:
        pass

    # 3. scheduler affinity (POSIX only)
    getaffinity = getattr(os, "sched_getaffinity", None)
    if getaffinity is not None:
        try:
            n = len(getaffinity(0))
            if n > 0:
                return n, "affinity"
        except Exception:
            pass

    # 4. host core count
    return max(1, os.cpu_count() or 4), "cpu_count"


def resolve_worker_count(
    requested: int | None, effective_cpus: int, force: bool = False
) -> int:
    """Clamp a requested worker count to what the CPU quota can actually run.

    ``HERMES_TEST_WORKERS`` (and ``-j``) is a CEILING, not an absolute: it can
    lower the worker count below the quota-derived default but never raise it
    above, because the value that is right for a 4-vCPU hosted runner is 6x
    oversubscribed on a 2-CPU self-hosted container. ``HERMES_TEST_WORKERS_FORCE=1``
    bypasses the clamp for deliberate oversubscription experiments.

    One worker per CPU, not two (t_58979a5e): at 2x, the 4-CPU hermes-agent-ci
    runner containers (cpu.max ``400000 100000``) ran 8 workers, and 26 tests
    that take 9-20 s on a quiet box blew their 60/90/105 s per-test walls.
    """
    default = max(2, effective_cpus)
    if requested is None:
        return default
    if force:
        return requested
    return min(requested, default)


def format_worker_sizing_log(
    workers: int, effective_cpus: int, requested: int | None, source: str
) -> str:
    """One line naming every input to the sizing decision.

    Printed at startup so a CI log answers "why N workers?" without a repro —
    the clamp is invisible otherwise (the workflow still says 12).
    """
    req = "none" if requested is None else str(requested)
    return (
        f"workers={workers} (effective_cpus={effective_cpus}, "
        f"requested={req}, source={source})"
    )


# Directories to skip during discovery — these suites require real
# external services (a model gateway, a docker daemon with a prebuilt
# image, etc.) and are run in their own dedicated CI jobs:
#
#   tests/e2e/         — .github/workflows/tests.yml :: e2e job
#   tests/integration/ — historical; legacy --ignore flags
#   tests/docker/      — .github/workflows/docker.yml ::
#                        build-amd64 job (runs against the freshly-loaded
#                        nousresearch/hermes-agent:test image, via
#                        ``HERMES_TEST_IMAGE`` so the fixture skips
#                        rebuild). The full pytest-shard runner can't
#                        host these because the session-scoped
#                        ``built_image`` fixture would do a 3-7min
#                        ``docker build``,
#                        so the build is guaranteed to die in fixture
#                        setup. The dedicated job sidesteps both costs.
_SKIP_PARTS = {"integration", "e2e", "docker"}

# Files that need an optional dep the slice env deliberately lacks. The slice
# matrix leaves them out and the `ptb-tests` job in tests.yml runs them with
# the dep installed. `*_ptb.py` needs real python-telegram-bot; ~29 gateway
# test files install a MagicMock `telegram` module and are proven only without
# the real one, so PTB stays out of the slice extras.
_DEDICATED_LANE_SUFFIXES = ("_ptb.py",)

# Registry whose `call_site_tests` must EXECUTE somewhere: a skip-only run of
# one of those files is RED, not a ⚠ (D2b, t_34bb9bef).
_CALL_SITE_MANIFEST = Path("docs/sync/fork-features.json")


def _is_dedicated_lane_file(path: Path) -> bool:
    return path.name.endswith(_DEDICATED_LANE_SUFFIXES)


def _call_site_nodeids(repo_root: Path) -> dict[Path, set[str]]:
    """Registry ``call_site_tests`` nodeids, keyed by their resolved file."""
    try:
        raw = json.loads((repo_root / _CALL_SITE_MANIFEST).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    out: dict[Path, set[str]] = {}
    for entry in raw:
        for node in entry.get("call_site_tests") or []:
            node = str(node)
            out.setdefault((repo_root / node.split("::", 1)[0]).resolve(), set()).add(node)
    return out


def _unexecuted_call_site_nodeids(
    all_summaries: list[tuple[Path, dict[str, int]]], repo_root: Path,
) -> list[tuple[Path, list[str]]]:
    """Registered call-site nodeids in this run that did not execute.

    With a junit dir, every registered nodeid of a file in the run must appear
    passed or failed in that file's junit: a skipped or uncollected nodeid
    counts, even when a sibling test in the same file passed. A missing or
    unreadable junit proves nothing and counts too. Without a junit dir (a
    local run) the proxy is the file: a file that skipped every test.
    """
    registered = _call_site_nodeids(repo_root)
    if not registered:
        return []
    # Lazy: stripped runner copies (tests/scripts runner-root, the placement
    # artifact) ship only list_os_marked_tests.py, and have no manifest either.
    from scripts.ci.flake_quarantine import JunitError, junit_outcomes
    out: list[tuple[Path, list[str]]] = []
    seen: set[Path] = set()
    for f, s in all_summaries:
        rp = f.resolve()
        if rp not in registered or rp in seen:
            continue
        seen.add(rp)
        nodes = registered[rp]
        junit = _junit_path(f, repo_root)
        if junit is None:
            storm = (s.get("skipped", 0) > 0 and s.get("passed", 0) == 0
                     and s.get("failed", 0) == 0) or s.get("noop_skip")
            if storm:
                out.append((f, sorted(nodes)))
            continue
        try:
            failed, passed = junit_outcomes(junit.read_bytes(), _format_file(f, repo_root))
        except (OSError, JunitError):
            out.append((f, sorted(nodes)))
            continue
        ran = failed | passed
        # A registered id covers its parametrized cases (`n[...]`) and, for a
        # class id, its members (`n::...`): any one of them executing counts.
        missing = sorted(
            n for n in nodes
            if not any(r == n or r.startswith((n + "[", n + "::")) for r in ran)
        )
        if missing:
            out.append((f, missing))
    return out

# Per-file wall-clock cap. Override
# via --file-timeout or HERMES_TEST_FILE_TIMEOUT.
#
# Set to 300s (5 min) deliberately generous: the per-test subprocess
# isolation plugin spawns a fresh Python process per test, so a
# large-collection file pays N × (interpreter startup + import) of
# overhead before any test logic runs — and that overhead dilates under
# load on shared CI runners, producing false "no tests ran" timeouts on
# files that finish in ~100s on a quiet box. The Docker build matrix jobs
# take 7-10 min anyway, so this headroom costs nothing on total CI wall
# time while keeping a genuinely hung file bounded.
_DEFAULT_FILE_TIMEOUT_SECONDS = 1800.0

# The hang detector proper (2026-09-25, t_949655a6). A hung file is one that
# stops EMITTING test lines, not one that is slow. The 300 s wall ceiling
# above was a slowness budget wearing a hang detector's name: on a
# self-hosted runner with a 3-CPU quota and 6 workers (2x oversubscribed by
# design), CPU-heavy files (test_hermes_state_core.py, 157 tests;
# test_kanban_home_cards.py at 292 s) legitimately need > 300 s of wall time
# while streaming a PASSED line every few seconds -- and the ceiling killed
# them at 93 % with 0 failures, ejecting whole merge groups. So: kill when no
# output has arrived for ``--idle-timeout`` seconds (a real hang is silent),
# and keep ``--file-timeout`` only as a large absolute backstop
# for a file that streams forever. The child runs with PYTHONUNBUFFERED=1 so
# progress lines reach the pipe as they happen, not at block-buffer flushes.
# Progress is ANY output byte, not a ``path::test`` line (t_d49393e7): without
# ``-v`` pytest prints one dot per test with no newline until the file ends,
# so a line-regex detector saw nothing and killed passing files as HUNG.
_DEFAULT_IDLE_TIMEOUT_SECONDS = 240.0


def scaled_file_timeout(base: float, workers: int, effective_cpus: int) -> float:
    """Scale the DEFAULT per-file ceiling by worker oversubscription.

    Workers default to the CPU quota; an oversubscribed run (``-j`` below a
    larger quota, or HERMES_TEST_WORKERS_FORCE=1) gives each file less than a
    CPU and stretches its wall time by the same ratio. A fixed 300s wall turned a
    file that takes ~80s on a quiet box into a "hang" on a 4-vCPU runner with
    8 workers (merge groups 36213157250/36213163045/36213168317). Never below
    ``base``. An explicit --file-timeout / env value is used verbatim.
    """
    return base * max(1.0, workers / max(1, effective_cpus))

# One-shot retry of failing test FILES. A file that exits non-zero is re-run
# once in a fresh subprocess; if the re-run passes, the file counts as passed
# but is loudly reported as FLAKY so it gets fixed rather than hidden.
# Deterministic failures fail both attempts — a real regression can never be
# laundered into green by this (it would have to flake in our favor twice in
# a row on the same runner, which is exactly the definition of a flake).
# Set to 0 to disable (env: HERMES_TEST_FILE_RETRIES).
_DEFAULT_FILE_RETRIES = 1

# Duration cache: maps relative file paths to last-observed subprocess
# wall-clock seconds. Used by ``--slice`` to distribute files across
# CI jobs by estimated total time, so no one job gets all the slow files.
_DURATIONS_FILE = "test_durations.json"

# Slice weights: the committed per-file estimates --slice partitions by (see
# _slice_files). Coarse on purpose: only files whose CI wall reaches the floor,
# rounded to a power of two, so the file changes only when a slow file's time
# halves or doubles. Every other file weighs _DEFAULT_FILE_DURATION.
_SLICE_WEIGHTS_FILE = "scripts/run_tests_slice_weights.json"
_SLICE_WEIGHT_FLOOR_SECONDS = 8.0
# One per-file progress line (_print_progress), as it reads in a CI job log.
_PROGRESS_LINE = re.compile(r"[✓✗] (tests[/\\].+?\.py) \((?:[^()]*, )?(\d+(?:\.\d+)?)s\)\s*$")

# Every plugin-scoped CI run keeps one fixed core smoke slice. These files pin
# the gateway, session, and config seams that every plugin is loaded through.
_CORE_SMOKE_TESTS = (
    "tests/gateway/test_gateway_process_exit.py",
    "tests/gateway/test_session.py",
    "tests/gateway/test_config.py",
    "tests/hermes_cli/test_gateway.py",
    "tests/hermes_cli/test_config.py",
    "tests/persistence_sqlite/conversation/test_resolve_resume_session_id.py",
)


# A plugin-scoped run also executes every test OUTSIDE tests/plugins/<name>/
# that references the plugin by module path (``plugins.<name>``) or file path
# (``plugins/<name>/``). #905 changed plugins/blackbox/store.py, the merge
# group ran plugin:blackbox (158 tests, green), and main went red on
# tests/test_request_composition.py — a cross-tree blackbox consumer the
# scoped matrix never selected. A plugin with more consumers than this is
# effectively core, so its scope fails open to the full matrix instead of
# packing hundreds of files into one slice.
_MAX_PLUGIN_DEPENDENT_TESTS = 60


def _plugin_dependent_tests(plugin_name: str, repo_root: Path) -> list[Path]:
    """Return test files outside ``tests/plugins/<name>/`` that reference the plugin.

    Plain text match, deliberately over-inclusive: a mention in a comment or
    string selects the file too, which costs one extra file and can never
    under-test.
    """
    name = re.escape(plugin_name)
    pattern = re.compile(
        rf"(?<![\w.-])plugins[./]{name}(?![\w-])"
        rf"|\bfrom\s+plugins\s+import\s+[^\n]*\b{name}\b"
    )
    own_root = (repo_root / "tests" / "plugins" / plugin_name).resolve()
    out: list[Path] = []
    for path in _discover_files([repo_root / root for root in _DEFAULT_ROOTS]):
        if path.resolve().is_relative_to(own_root):
            continue
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if pattern.search(text):
            out.append(path)
    return out


# Marks a packed list. No real path list starts with it: test paths are relative ``tests/...``.
_PACKED_PATHSPEC = "zlib+b64,"

# Test files whose slice needs the kanban slice-1 commits fetched first (tests.yml reads the row's
# ``kanban_history`` key: an ``if:`` expression cannot look inside a packed list).
_KANBAN_HISTORY_TEST = "tests/hermes_cli/test_kanban_integrated_unset_backend_gate.py"


def _pack_pathspec(files: list[str]) -> str:
    """The colon-joined list, deflated: what a CI matrix row carries and ``_split_pathspec`` reads back.

    GitHub caps one job's outputs at 1 MiB counted as UTF-16. The plain full-suite matrix is ~560 KB of
    text, 1.07 MiB so counted, and the generate job then fails after every step passed, with no test
    slice started (run 51468268982, t_d337d4bc). Packed, it is about a third of that.
    """
    return _PACKED_PATHSPEC + base64.b64encode(zlib.compress(":".join(files).encode("utf-8"), 9)).decode("ascii")


def _slice_row(index: int, name: str, files: list[str], runs_on: str) -> dict[str, object]:
    """One CI matrix row."""
    row: dict[str, object] = {"index": index, "name": name, "files": _pack_pathspec(files), "runs_on": runs_on}
    if _KANBAN_HISTORY_TEST in files:
        row["kanban_history"] = True
    return row


def _split_pathspec(value: str) -> list[str]:
    """Split a separator-joined path list (``--paths``/``--files``/
    ``HERMES_TEST_PATHS``) into individual paths.

    POSIX: ``:``-separated, as documented.

    Windows: ``;`` (``os.pathsep``) and ``:`` are both accepted as
    separators, but a ``:`` that forms a drive letter (``C:\\...`` or
    ``C:/...``) stays glued to its path — a naive ``split(":")`` turns
    ``C:\\repo\\tests`` into ``['C', '\\repo\\tests']``, where the bogus
    ``C`` becomes a phantom discovery root and the rooted remainder only
    resolves by accident of ``Path.__truediv__`` re-anchoring it onto
    ``repo_root``'s drive.

    A packed list (``_pack_pathspec``) is unpacked first.
    """
    if value.startswith(_PACKED_PATHSPEC):
        value = zlib.decompress(base64.b64decode(value.removeprefix(_PACKED_PATHSPEC))).decode("utf-8")
    if sys.platform != "win32":
        return [p for p in value.split(":") if p.strip()]
    parts: list[str] = []
    for chunk in value.split(";"):
        raw = chunk.split(":")
        i = 0
        while i < len(raw):
            part = raw[i]
            if (
                len(part) == 1
                and part.isalpha()
                and i + 1 < len(raw)
                and raw[i + 1][:1] in ("\\", "/")
            ):
                part = f"{part}:{raw[i + 1]}"
                i += 1
            parts.append(part)
            i += 1
    return [p for p in parts if p.strip()]

# Host-OS gating (see the ``_OS_MARKS`` block in tests/conftest.py): tests
# marked for another host are collected and SKIPPED by the conftest hook —
# this runner never executes them, by construction. The summary calls that
# out explicitly so a local run isn't misread as covering macOS/Windows
# behaviour, and names the CI lane where those tests actually execute.


def _apply_pytest_ignores(
    files: list[Path], pytest_args: list[str], repo_root: Path
) -> list[Path]:
    """Drop the files a passthrough ``--ignore``/``--ignore-glob`` names.

    Each file is handed to its own pytest as an explicit argument, and pytest
    applies ``--ignore``/``--ignore-glob`` only while recursing directories,
    never to an explicit file argument. Forwarded as-is, the flags are no-ops:
    the CI lane's ``--ignore-glob='*test_desktop_update_windows_*.py'`` gate
    ran every one of those files on PRs it was meant to spare. Apply them here
    with pytest's own matching (``fnmatch`` on the absolute path, relative
    patterns anchored at the invocation directory, the repo root here).
    """
    paths: list[Path] = []
    globs: list[str] = []
    i = 0
    while i < len(pytest_args):
        tok = pytest_args[i]
        flag, eq, value = tok.partition("=")
        if flag in ("--ignore", "--ignore-glob"):
            if not eq:
                i += 1
                value = pytest_args[i] if i < len(pytest_args) else ""
            if value:
                anchored = Path(value) if Path(value).is_absolute() else repo_root / value
                if flag == "--ignore":
                    paths.append(anchored.resolve())
                else:
                    globs.append(str(anchored))
        i += 1
    if not paths and not globs:
        return files

    def _ignored(file: Path) -> bool:
        real = file.resolve()
        if any(real == p or p in real.parents for p in paths):
            return True
        return any(fnmatch.fnmatch(str(file), g) or fnmatch.fnmatch(str(real), g) for g in globs)

    kept = [f for f in files if not _ignored(f)]
    ignored = len(files) - len(kept)
    if ignored:
        print(f"note: --ignore/--ignore-glob excluded {ignored} test "
              f"file{'s' if ignored != 1 else ''} from this run.", flush=True)
    return kept


def _select_files(
    args: argparse.Namespace, pytest_passthrough: list[str], repo_root: Path
) -> tuple[list[Path], list[Path], set[Path]]:
    """Return ``(files, discovery roots, explicitly requested files)``, passthrough ignores applied.

    Explicitly requested = named by --files / --files-from or by a positional .py path, not
    found by directory recursion. Such a file that collects 0 tests is a no-op the caller did
    not intend (they asked for those specific tests) → hard RED under --strict-noop. A
    default-discovery marker-filtered 0-collect file is legitimate and only ⚠-surfaced.
    """
    # --files / --files-from: explicit file list (argv or file-backed) from
    # the CI generate job — skip discovery.
    if args.files and args.files_from:
        print(
            "error: --files and --files-from are mutually exclusive", file=sys.stderr
        )
        sys.exit(2)
    named = args.paths_positional or args.files or args.files_from or args.paths != ":".join(_DEFAULT_ROOTS)
    if args.require_paths and not named:
        print("error: name a test path (scripts/run_tests.sh with no path runs the full suite)",
              file=sys.stderr)
        sys.exit(2)
    roots: list[Path] = []
    explicit_files: set[Path] = set()
    if args.files:
        files = [repo_root / f for f in _split_pathspec(args.files)]
        explicit_files = {f.resolve() for f in files}
    elif args.files_from:
        files = [repo_root / f for f in _read_files_from(args.files_from)]
        explicit_files = {f.resolve() for f in files}
    else:
        # Resolve discovery roots: positional path args override --paths if any
        # were supplied, otherwise --paths (which itself defaults to 'tests').
        if args.paths_positional:
            roots = [repo_root / p for p in args.paths_positional]
            # Discovery skips a root that does not exist, which is right for
            # the --paths defaults but turns a mistyped or deleted file the
            # caller NAMED into a green run that never tested it.
            missing = [p for p, root in zip(args.paths_positional, roots) if not root.exists()]
            if missing:
                print(f"error: no such test path: {' '.join(missing)}", file=sys.stderr)
                sys.exit(2)
            # A positional that names a .py file directly is an explicit
            # request for that file's tests.
            explicit_files = {
                (repo_root / p).resolve()
                for p in args.paths_positional
                if str(p).endswith(".py")
            }
        else:
            roots = [repo_root / p for p in _split_pathspec(args.paths)]

        if args.include_integration:
            # Caller takes responsibility — typically used via explicit -k filter.
            global _SKIP_PARTS
            _SKIP_PARTS = set()

        files = _discover_files(roots)
    return _apply_pytest_ignores(files, pytest_passthrough, repo_root), roots, explicit_files


def _read_files_from(spec: str) -> list[str]:
    """Read an explicit test-file list from *spec* - a path, or ``-`` for stdin.

    One path per line, blank lines ignored. This is the file-backed
    counterpart of ``--files`` for lists that exceed the kernel's
    per-argument cap (``MAX_ARG_STRLEN``, 128 KiB on Linux): the
    whole-suite list is already ~210 KB, so passing it as one ``--files``
    argv element dies with ``E2BIG`` in ``execve`` before the runner's
    first line can even run.
    """
    if spec == "-":
        text = sys.stdin.read()
    else:
        try:
            text = Path(spec).read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(f"error: --files-from: cannot read {spec!r}: {exc}", file=sys.stderr)
            sys.exit(2)
    return [line.strip() for line in text.splitlines() if line.strip()]


# Lane names keyed the way platforms() specs resolve (scripts/ci/list_os_marked_tests.py
# shares the resolver with the CI selector so the note and the lanes never disagree).
_HOST_LANE = {"linux": "linux", "darwin": "macos", "win32": "windows"}
_LANES = {
    "linux": "the main Linux CI lane",
    "macos": "the macOS Python-tests lane",
    "windows": "the Windows Python-tests lane",
}


def _off_host_marker_files(files: list[Path]) -> dict[str, int]:
    """Count discovered files carrying a platforms() spec that excludes this host.

    Text-level scan, same resolver as scripts/ci/list_os_marked_tests.py:
    over-counting a prose mention is harmless here (the note is informational);
    what matters is never reporting 0 while gated tests exist.
    """
    host = _HOST_LANE.get(sys.platform, sys.platform)
    counts: dict[str, int] = {}
    for path in files:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for spec in gated_specs(text):
            hosts = spec_hosts(spec)
            if hosts and host not in hosts:
                counts[spec] = counts.get(spec, 0) + 1
    return counts


def _approximately_count_tests(
    files: list[Path], repo_root: Path
) -> dict[Path, int]:
    """
    Make a decent estimate at individual tests per file.
    Running ``pytest --co -q`` is WAY too slow because it actually imports everything.

    Returns a mapping ``{file_path: test_count}``. Files with zero
    collected tests are omitted from the dict (not an error — e.g. the
    file only defines fixtures / conftest helpers).

    """

    results = {}

    for path in files:
        with open(path, "r", encoding="utf-8-sig") as f:
            contents = f.read()
        results[path] = contents.count("def test_")

    return results


def _discover_files(roots: list[Path]) -> list[Path]:
    """Return every ``test_*.py`` under the given roots (sorted).

    Roots may be directories (recursed for ``test_*.py``) or explicit
    ``.py`` files (included as-is, even if they don't match the
    ``test_*`` prefix — caller knows what they want).

    Exclude any file whose path contains a component in ``_SKIP_PARTS``,
    UNLESS the user explicitly named it as a root (in which case the
    user's intent overrides the skip filter). This makes
    ``scripts/run_tests.sh tests/docker/`` work locally the same way
    ``pytest tests/docker/`` does — the CI-level skip exists to keep
    the sharded matrix from blowing up, not to block targeted runs.
    """
    seen: set[Path] = set()
    out: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        if root.is_file():
            # Explicit file: include it as-is, skip the _SKIP_PARTS filter
            # since the user named it directly.
            real = root.resolve()
            if real not in seen:
                seen.add(real)
                out.append(root)
            continue
        # If the explicit root itself sits inside a skipped dir (e.g.
        # the user said ``tests/docker``), the user has overridden the
        # skip for that subtree. Compute the set of skip-parts the user
        # opted into, and only filter files whose path crosses a
        # skip-part *outside* that opt-in.
        root_skip_overrides = {
            part for part in root.parts if part in _SKIP_PARTS
        }
        effective_skips = _SKIP_PARTS - root_skip_overrides
        for path in root.rglob("test_*.py"):
            if any(part in effective_skips for part in path.parts):
                continue
            real = path.resolve()
            if real in seen:
                continue
            seen.add(real)
            out.append(path)
    return sorted(out)


def _plugin_scope_from_changes(changed_paths: list[str]) -> str:
    """Return ``plugin:<name>`` only for one isolated plugin tree.

    Any empty, malformed, cross-plugin, shared-fixture, or out-of-plugin path
    fails open to ``full``. ``tests/plugins/<name>/`` is the only allowed
    companion tree for ``plugins/<name>/``.
    """
    plugin_name: str | None = None
    paths = [path.strip() for path in changed_paths if path.strip()]
    if not paths or any("\\" in path for path in paths):
        return "full"

    for path in paths:
        parts = path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            return "full"
        if path.endswith("/conftest.py") or path == "conftest.py":
            return "full"
        if len(parts) >= 3 and parts[0] == "plugins":
            candidate = parts[1]
        elif len(parts) >= 4 and parts[:2] == ["tests", "plugins"]:
            candidate = parts[2]
        else:
            return "full"
        if (
            not candidate.isascii()
            or not candidate.replace("_", "").replace("-", "").isalnum()
        ):
            return "full"
        if plugin_name is None:
            plugin_name = candidate
        elif candidate != plugin_name:
            return "full"

    return f"plugin:{plugin_name}" if plugin_name else "full"


# Default runner labels when no self-hosted pool is configured. Mirrors the
# ``vars.CI_RUNNER_LABELS || '["ubuntu-latest"]'`` fallback in the workflows.
_HOSTED_RUNNER_LABELS = '["ubuntu-latest"]'


def _runs_on_for(
    index: int,
    self_hosted_slots: int | None,
    self_hosted_labels: str,
) -> str:
    """Return the ``runs-on`` label JSON for 1-based slice *index*.

    Slices ``1..self_hosted_slots`` get the self-hosted pool's labels; the
    overflow tail spills onto GitHub-hosted runners, which are unmetered on a
    public repo and let one wave of jobs start at once instead of queueing
    behind a fixed pool. ``self_hosted_slots is None`` means "no cap" — every
    slice stays self-hosted, so an unset ``CI_SELF_HOSTED_SLOTS`` repo variable
    is a no-op and the prior behaviour is exactly preserved.

    Rollback is unchanged: pointing ``CI_RUNNER_LABELS`` at ``ubuntu-latest``
    makes *self_hosted_labels* equal the hosted labels, so every slice is
    hosted regardless of the slot count.
    """
    if self_hosted_slots is None or index <= self_hosted_slots:
        return self_hosted_labels
    return _HOSTED_RUNNER_LABELS


def _resolve_self_hosted_labels(raw: str | None) -> str:
    """Normalize ``--self-hosted-labels`` into schedulable ``runs-on`` JSON.

    Empty/unset mirrors the workflows' ``vars.CI_RUNNER_LABELS || '[...]'``
    fallback. Anything that is not a JSON array of non-empty strings falls
    back to the hosted default and says so on stderr: a malformed value
    emitted into ``runs-on`` makes every matrix job unschedulable, whereas
    the hosted default always runs.
    """
    if raw is None or not raw.strip():
        return _HOSTED_RUNNER_LABELS
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if (
        not isinstance(parsed, list)
        or not parsed
        or not all(isinstance(x, str) and x.strip() for x in parsed)
    ):
        print(
            f"warning: --self-hosted-labels {raw!r} is not a JSON array of "
            f"labels; using {_HOSTED_RUNNER_LABELS}",
            file=sys.stderr,
        )
        return _HOSTED_RUNNER_LABELS
    return json.dumps(parsed, separators=(",", ":"))


def _resolve_self_hosted_slots(raw: str | None) -> int | None:
    """Normalize ``--self-hosted-slots`` into a cap, or ``None`` for no cap.

    Empty/unset/non-numeric/negative all mean "no cap", i.e. every slice stays
    self-hosted exactly as before this flag existed — a missing or fat-fingered
    ``CI_SELF_HOSTED_SLOTS`` repo variable can never move jobs off the pool.
    ``0`` is meaningful and honoured: it spills the entire matrix to hosted
    runners, which is how you drain the pool without touching the workflows.
    """
    if raw is None or not str(raw).strip():
        return None
    try:
        value = int(str(raw).strip())
    except ValueError:
        print(
            f"warning: --self-hosted-slots {raw!r} is not an integer; "
            "leaving every slice self-hosted",
            file=sys.stderr,
        )
        return None
    if value < 0:
        print(
            f"warning: --self-hosted-slots {value} is negative; "
            "leaving every slice self-hosted",
            file=sys.stderr,
        )
        return None
    return value


def _resolve_x64_hosted_min(raw: str | None) -> int | None:
    """Normalize ``--x64-hosted-min``; ``None`` keeps the legacy ARM trial.

    Empty/unset, non-integer and negative all mean "no floor" and fall back to
    the legacy lightest-N selection, so ``CI_X64_HOSTED_MIN=off`` is the
    rollback for arm-first routing.
    """
    if raw is None or not str(raw).strip():
        return None
    try:
        value = int(str(raw).strip())
    except ValueError:
        value = -1
    if value < 0:
        print(
            f"warning: --x64-hosted-min {raw!r} is not a non-negative integer; "
            "using the legacy --arm-hosted-slices selection",
            file=sys.stderr,
        )
        return None
    return value


def _route_arm_slices(
    matrix: dict,
    raw_count: str | None,
    repo_root: Path,
    raw_x64_min: str | None = None,
) -> None:
    """Route eligible slices to ``ubuntu-24.04-arm``.

    ``raw_count`` unset/0/invalid disables ARM entirely (the kill switch).
    Without an x64 floor, the N lightest non-core slices move to ARM from
    either venue (the original trial). With ``raw_x64_min`` = M, routing is
    arm-first: every GitHub-hosted non-core slice moves to ARM except that at
    least M hosted slices stay x64 as arch canaries — the count is taken after
    the self-hosted cap, so no ``CI_SELF_HOSTED_SLOTS`` value the placement
    controller writes can remove them. Self-hosted slices are never moved.
    The heaviest hosted slices go to ARM (faster there); the lightest stay x64.
    """
    try:
        count = int(raw_count or 0)
    except ValueError:
        count = -1
    if count < 0:
        print("warning: --arm-hosted-slices must be non-negative; ARM disabled", file=sys.stderr)
        return
    if not count:
        return
    durations = _load_durations(repo_root)
    core = set(_CORE_SMOKE_TESTS)
    candidates = []
    for slice_ in matrix["slice"]:
        files = _split_pathspec(slice_["files"])
        if not files or slice_["name"] == "core smoke" or core.intersection(files):
            continue
        weight = sum(durations.get(f, 2.0) for f in files)
        candidates.append((weight, slice_["index"], slice_))
    x64_min = _resolve_x64_hosted_min(raw_x64_min)
    if x64_min is None:
        chosen = sorted(candidates, key=lambda item: item[:2])[:count]
    else:
        hosted = [s for s in matrix["slice"] if s["runs_on"] == _HOSTED_RUNNER_LABELS]
        budget = max(0, len(hosted) - x64_min)
        eligible = [c for c in candidates if c[2]["runs_on"] == _HOSTED_RUNNER_LABELS]
        chosen = sorted(eligible, key=lambda item: (-item[0], item[1]))[:budget]
    for _, _, slice_ in chosen:
        slice_["runs_on"] = '["ubuntu-24.04-arm"]'


# Paid third rung of the venue ladder: free self-hosted -> free GitHub-hosted
# -> Blacksmith. Blacksmith is x64-ONLY (t_56b21c1e): its ARM runners are
# Ampere Neoverse-N1 (~1,340 single-thread vs GitHub ARM N2 ~1,874; our
# pytest slices ran 299 s vs 204 s), while Blacksmith x64 (~4,259) beats
# GitHub x64 (2,268-3,500). So only GitHub-hosted x64 slices ever move; ARM,
# self-hosted, Windows and macOS labels are never touched, and no emitted
# label may be a Blacksmith ARM label (ci_speed_lint R13 enforces it).
_BLACKSMITH_RUNNER_LABELS = '["blacksmith-4vcpu-ubuntu-2404"]'
assert "-arm" not in _BLACKSMITH_RUNNER_LABELS, "Blacksmith is x64-only"
# Events whose code is trusted to run on a paid third-party runner. A
# pull_request additionally needs its head in this repository (no forks).
_BLACKSMITH_TRUSTED_EVENTS = {"push", "merge_group"}


def _blacksmith_trusted(event: str | None, same_repo: str | None) -> bool:
    """Trust guard for the Blacksmith rung; fails closed on anything unknown."""
    event = (event or "").strip()
    if event in _BLACKSMITH_TRUSTED_EVENTS:
        return True
    return event == "pull_request" and (same_repo or "").strip().lower() == "true"


def _route_blacksmith_slices(
    matrix: dict,
    raw_count: str | None,
    event: str | None,
    same_repo: str | None,
) -> None:
    """Move the LAST N GitHub-hosted x64 slices (by index) to Blacksmith x64.

    Runs after self-hosted and ARM routing, so it only ever takes slices that
    would otherwise have queued on GitHub-hosted x64 runners; ARM slices stay
    on GitHub ARM (Blacksmith ARM is slower). ``raw_count``
    unset/0/invalid, or an untrusted event (fork PR, schedule, dispatch, an
    unknown event), leaves the matrix untouched.
    """
    raw = "" if raw_count is None else str(raw_count).strip()
    if not raw:
        return
    try:
        count = int(raw)
    except ValueError:
        count = -1
    if count < 0:
        print(
            f"warning: --blacksmith-slices {raw_count!r} is not a non-negative "
            "integer; Blacksmith disabled",
            file=sys.stderr,
        )
        return
    if not count:
        return
    if not _blacksmith_trusted(event, same_repo):
        print(
            f"Blacksmith: {count} slice(s) requested but event {event!r} "
            f"(same_repo={same_repo!r}) is not trusted; staying on GitHub-hosted",
            file=sys.stderr,
        )
        return
    hosted = [s for s in matrix["slice"] if s["runs_on"] == _HOSTED_RUNNER_LABELS]
    chosen = sorted(hosted, key=lambda s: s["index"])[-count:]
    for slice_ in chosen:
        slice_["runs_on"] = _BLACKSMITH_RUNNER_LABELS
    print(f"Blacksmith: {len(chosen)} slice(s) routed", file=sys.stderr)


# The only ref whose jobs the org runner group `universal-ci-public` serves
# (restricted to tests.yml@refs/heads/main). A trusted merge_group or same-repo
# PR run routed to universal-ci would queue on labels no group can place.
_LAST_N_REF = "refs/heads/main"


def _last_n_placeable(event: str | None, ref: str | None) -> bool:
    return (event or "").strip() == "push" and (ref or "").strip() == _LAST_N_REF


def _route_self_hosted_last_n(matrix: dict, raw: str | None, event: str | None, same_repo: str | None,
                              ref: str | None = None) -> None:
    """Final routing boundary: untrusted code never leaves standard hosted.

    An unset/empty last-N preserves the explicit legacy routing knobs. Explicit
    zero, negative or malformed counts override them with all-hosted routing.
    A nonempty last-N on a trusted run that the public runner group cannot serve
    (anything but push:main) also routes all-hosted: the knob never strands jobs.
    """
    if not _blacksmith_trusted(event, same_repo):
        for slice_ in matrix["slice"]:
            slice_["runs_on"] = _HOSTED_RUNNER_LABELS
        return
    if raw is None or not raw.strip():
        return
    try:
        count = max(0, min(int(raw), len(matrix["slice"])))
    except ValueError:
        count = 0
    if not _last_n_placeable(event, ref):
        count = 0
    ordered = sorted(matrix["slice"], key=lambda slice_: slice_["index"])
    for i, slice_ in enumerate(ordered):
        slice_["runs_on"] = (
            '["self-hosted","universal-ci"]'
            if i >= len(ordered) - count else _HOSTED_RUNNER_LABELS
        )


_OWN_POOL_LABELS = '["self-hosted","universal-ci"]'
_FREE_SLOTS_MAX_AGE_S = 600  # the publisher rewrites its figure at least every 5 minutes


def _own_pool_free_slots(raw: str) -> int:
    """Free runners in the published CI_FREE_SLOTS figure; 0 when it is stale or unreadable."""
    try:
        figure = json.loads(raw)
        age = time.time() - figure["at"]
        return max(0, int(figure["free"])) if -60 <= age <= _FREE_SLOTS_MAX_AGE_S else 0
    except (ValueError, TypeError, KeyError):
        return 0


def _own_hosts(raw: str | None) -> list[str]:
    """Runner labels in the comma-separated ``--pr-own-hosts``; none at all when one is malformed."""
    hosts = [h.strip() for h in (raw or "").split(",") if h.strip()]
    return hosts if all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", h) for h in hosts) else []


def _route_pr_own_slices(matrix: dict, raw: str | None, hosts: str | None, free_slots: str | None,
                         event: str | None, same_repo: str | None) -> None:
    """Give the last N slices of a same-repo pull request to our runners (t_799f973b).

    Those slices run through pr-slices-own-runners.yml@main, the one definition runner group
    `universal-ci-public` admits for a pull request. Unset, 0 or malformed N, a fork, and every other
    event leave the matrix alone. A published free-slot figure lowers N, to 0 when it is stale: a slice
    queued on a pool nobody has heard from would wait. The first slice always stays on GitHub's machines.

    Each slice also asks for one label from ``hosts``, in turn, and no hosts means no slices. ``universal-ci``
    alone lands on any of our machines, and some are too slow for the per-test time limits: on 2026-12-25 one
    host took 3 times GitHub's time and failed 18 of 36 slices (t_459e5e20).
    """
    if (event or "").strip() != "pull_request" or (same_repo or "").strip().lower() != "true":
        return
    try:
        count = int(raw or 0)
    except ValueError:
        count = 0
    if (free_slots or "").strip():
        count = min(count, _own_pool_free_slots(free_slots))
    count = min(count, len(matrix["slice"]) - 1)
    labels = _own_hosts(hosts)
    if count <= 0 or not labels:
        return
    for i, slice_ in enumerate(sorted(matrix["slice"], key=lambda s: s["index"])[-count:]):
        slice_["runs_on"] = _OWN_POOL_LABELS
        slice_["own_host"] = labels[i % len(labels)]
    print(f"Our runners: last {count} slice(s) of this pull request, on {', '.join(labels[:count])}", file=sys.stderr)


def _scoped_plugin_matrix(
    scope: str,
    repo_root: Path,
    self_hosted_slots: int | None = None,
    self_hosted_labels: str = _HOSTED_RUNNER_LABELS,
) -> dict[str, list[dict[str, object]]] | None:
    """Build one plugin slice, one pinned core-smoke slice, and — when any
    test outside the plugin's own tree references it — one dependents slice.

    Invalid scope names, missing plugin tests, a missing pinned smoke file, or
    more than ``_MAX_PLUGIN_DEPENDENT_TESTS`` cross-tree consumers return
    ``None`` so the caller can fail open to the full matrix.
    """
    if not scope.startswith("plugin:"):
        return None
    plugin_name = scope.removeprefix("plugin:")
    if (
        not plugin_name
        or not plugin_name.isascii()
        or not plugin_name.replace("_", "").replace("-", "").isalnum()
    ):
        return None

    plugin_root = repo_root / "tests" / "plugins" / plugin_name
    # Dedicated-lane files (*_ptb.py) run in their own job on every scope; a
    # PTB-less plugin slice would only skip them (t_34bb9bef).
    plugin_files = [f for f in _discover_files([plugin_root]) if not _is_dedicated_lane_file(f)]
    smoke_files = [repo_root / path for path in _CORE_SMOKE_TESTS]
    if not plugin_files or any(not path.is_file() for path in smoke_files):
        return None
    dependent_files = [
        f for f in _plugin_dependent_tests(plugin_name, repo_root) if not _is_dedicated_lane_file(f)
    ]
    if len(dependent_files) > _MAX_PLUGIN_DEPENDENT_TESTS:
        return None

    matrix: dict[str, list[dict[str, object]]] = {
        "slice": [
            _slice_row(
                1,
                f"plugin {plugin_name}",
                [_format_file(path, repo_root) for path in plugin_files],
                _runs_on_for(1, self_hosted_slots, self_hosted_labels),
            ),
            # The pinned smoke slice never spills: it is the one slice that
            # gates every plugin-scoped run, so it keeps the fastest
            # runner class unconditionally.
            _slice_row(
                2,
                "core smoke",
                [_format_file(path, repo_root) for path in smoke_files],
                self_hosted_labels,
            ),
        ]
    }
    if dependent_files:
        matrix["slice"].append(
            _slice_row(
                3,
                f"plugin {plugin_name} dependents",
                [_format_file(path, repo_root) for path in dependent_files],
                _runs_on_for(3, self_hosted_slots, self_hosted_labels),
            )
        )
    return matrix


def _kill_tree(proc: subprocess.Popen, pgid: int | None = None) -> None:
    """Kill the pytest subprocess and every descendant it spawned.

    A test run can spin up uvicorn servers, async runtimes, or other
    long-running grandchildren that survive the pytest subprocess exit
    if we don't kill the whole tree. ``subprocess.Popen.kill()`` only
    targets the immediate child; grandchildren reparent to PID 1
    (Linux) / get adopted by services.exe (Windows) and leak.

    POSIX: the caller must pass ``pgid`` — the process group id captured
    immediately after Popen (via ``os.getpgid(proc.pid)``). We can't
    look it up here in the happy path because by the time we get
    called the leader process has already been reaped and its pid is
    gone from the kernel's process table, even though descendants in
    the group are still alive. SIGKILL'ing the captured pgid takes out
    everything in that group atomically.

    Windows: ``taskkill /F /T /PID`` walks the recorded ppid chain and
    terminates the whole tree, even when the root has already exited.

    Why not psutil: psutil walks the parent-child tree, but in the
    happy path the root has already been reaped so ``psutil.Process(pid)``
    can't find it; grandchildren reparented to PID 1 are also
    unreachable by tree walk at that point. The platform-native
    primitives (process groups / taskkill) handle both cases correctly
    without an extra abstraction layer.
    """
    if proc.pid is None:
        return

    if sys.platform == "win32":
        try:
            
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )  # windows-footgun: ok
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            pass
    else:
        # POSIX: kill the captured pgid. Local-import signal so the
        # SIGKILL attribute is never referenced on Windows.
        if pgid is not None:
            try:
                import signal as _signal
                os.killpg(pgid, _signal.SIGKILL)  # windows-footgun: ok
            except (ProcessLookupError, PermissionError, OSError):
                pass

    # Belt-and-suspenders: ensure subprocess.communicate() sees the exit.
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def _kill_detached_leftovers(temproot: str) -> None:
    """SIGKILL every process whose environment still points into this attempt's temp root.

    ``_kill_tree`` reaches the attempt's process group only. A detached child
    (``start_new_session=True``: an auto-started ``gateway run``, a ``setsid``
    server) leaves that group, is reparented to init when its parent exits, and
    used to run forever: 215 orphan gateways (~52 GB RSS) piled up on one host.
    Every descendant carries the attempt's unique temproot in its environment
    (``PYTEST_DEBUG_TEMPROOT``/``TMPDIR``, or a ``HOME``/``HERMES_HOME`` a fixture
    made under it), so it names exactly this attempt's processes and nothing else.
    Linux-only (``/proc``); elsewhere the process-group kill is all there is.
    """
    if not os.path.isdir("/proc"):
        return
    import signal as _signal

    root = os.fsencode(temproot)
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            with open(f"/proc/{entry}/environ", "rb") as fh:
                values = [item.partition(b"=")[2] for item in fh.read().split(b"\0")]
            if not any(v == root or v.startswith(root + b"/") for v in values):
                continue
            os.kill(int(entry), _signal.SIGKILL)  # windows-footgun: ok — /proc exists only on Linux
        except OSError:
            continue


def _effective_file_timeout(
    file: Path,
    repo_root: Path,
    file_timeout: float,
    durations: dict[str, float] | None,
) -> float:
    """Scale the per-file timeout for files whose last observed runtime
    approaches the flat cap.

    The flat ``file_timeout`` (default 300s) is sized for the typical file,
    but a handful of large-collection files legitimately run 200s+ on a
    quiet runner. Under CI load that dilates past the cap, the file is
    SIGKILL'd mid-run, and the automatic retry then passes — a manufactured
    FLAKY report for a file that was never broken (seen 2026-08-18 on main:
    first attempt killed at 300s, retry passed in 205s).

    Rule: a file gets ``max(flat_cap, 3 × last_observed_duration)``. Files
    without a cache entry keep the flat cap. This only ever *raises* the
    bound — a genuinely hung file is still killed, just with headroom
    proportional to its known-good runtime.
    """
    if not durations:
        return file_timeout
    cached = durations.get(_format_file(file, repo_root))
    if not cached:
        return file_timeout
    return max(file_timeout, float(cached) * 3.0)


def _clean_pass_durations(
    file_times: list[tuple[Path, float]],
    failures: list[tuple[Path, str, dict[str, int]]],
    flaky: list[tuple[Path, str]],
) -> list[tuple[Path, float]]:
    """Keep only durations from files that passed on their first attempt.

    ``file_times`` records every file's total subprocess wall, including a
    timed-out attempt (~the cap) and retry-summed walls for FLAKY files.
    Feeding those into the cache would let the timeout scaler compound: a
    file that hung once is cached at ~300s, gets a 900s bound next run,
    hangs again and is cached at ~900s, and so on until the job timeout
    is the only bound left. A duration is a measurement of a healthy run
    or it is not a measurement; failed and retried files keep their last
    known-good entry instead.
    """
    excluded = {f for f, _o, _s in failures} | {f for f, _o in flaky}
    # A file split into -k chunks (--split-over) records one wall per chunk;
    # its duration is their sum, the cost of running it whole.
    summed: dict[Path, float] = {}
    for f, t in file_times:
        if f not in excluded:
            summed[f] = summed.get(f, 0.0) + t
    return list(summed.items())


def _run_one_file(
    file: Path,
    pytest_args: list[str],
    repo_root: Path,
    file_timeout: float,
    retries: int = 0,
    idle_timeout: float | None = None,
) -> tuple[Path, int, str, dict[str, int], float]:
    """Run ``python -m pytest <file> <pytest_args>`` in a fresh subprocess.

    Returns (file, returncode, captured_combined_output, summary_counts, subprocess_wall_seconds).

    ``retries`` > 0 enables the one-shot flake retry: a non-zero exit is
    re-run in a fresh subprocess; if the re-run passes, the file counts as
    passed but the output is prefixed with a FLAKY banner and the file/output
    are recorded in ``_FLAKY_RESULTS`` so the summary can call it out. A
    deterministic failure fails every attempt, so real regressions cannot
    be laundered green.

    ``summary_counts`` is the result of ``_parse_pytest_summary(output)`` —

    pytest exit codes (https://docs.pytest.org/en/stable/reference/exit-codes.html):
        0 = all tests passed
        1 = some tests failed
        2 = test execution interrupted
        3 = internal error
        4 = pytest CLI usage error
        5 = no tests collected

    We treat exit 5 as a pass: it just means every test in the file was
    skipped or filtered by a marker (e.g. ``-m 'not integration'`` skips
    files where every test is marked integration). That's intentional and
    not a failure mode.

    On per-file timeout (``file_timeout`` seconds) or any other exception
    during ``communicate()``, we kill the whole process group / process
    tree so grandchildren (uvicorn servers, async runtimes, etc.) do not
    orphan onto PID 1. This outer timeout exists only to
    bound a pathologically slow or hung file as a whole.
    """
    # idle_timeout is threaded only when set: _run_one_file_once derives the
    # default itself, and callers/tests that stub it with the historical
    # 4-positional shape keep working.
    _extra = () if idle_timeout is None else (idle_timeout,)
    with slots.worker_slot(os.getcwd()):
        file, rc, output, summary, subproc_wall = _run_one_file_once(
            file, pytest_args, repo_root, file_timeout, *_extra
        )
    attempt = 0
    # A worker killed by signal (OOM, SIGKILL) is a runaway, not a flake:
    # relaunching it doubles the damage while the first tree is still being reaped.
    if rc < 0:
        retries = 0
    # A timed-out attempt is NOT retried here: re-running it at once under the
    # same load and the same ceiling times out again. main() retries it once
    # in isolation after the parallel pool drains.
    while rc != 0 and attempt < retries and not summary.get("timed_out"):
        attempt += 1
        first_output = output
        with slots.worker_slot(os.getcwd()):
            file, rc, output, summary, subproc_wall2 = _run_one_file_once(
                file, pytest_args, repo_root, file_timeout, *_extra
            )
        subproc_wall += subproc_wall2
        if rc == 0:
            output = (
                f"⚠ FLAKY: failed on attempt 1, passed on retry "
                f"(attempt {attempt + 1}). Fix the flake — do not ignore this.\n"
                f"--- first-attempt output ---\n{first_output}\n"
                f"--- retry output ---\n{output}"
            )
            with _flaky_lock:
                _FLAKY_RESULTS.append((file, output))
            if os.environ.get("GITHUB_ACTIONS") == "true":
                # The run stays green; the annotation keeps the flake on the run page.
                print(f"::warning title=FLAKY test file::{_format_file(file, repo_root)} failed once and "
                      "passed on its in-job retry; the first attempt's output is in the job log", flush=True)
    return file, rc, output, summary, subproc_wall


# Per-file junit (CI efficiency spec I4): when set, every file's FINAL attempt
# writes <dir>/<junit_name(file)>. The flake-quarantine verdict reads these to
# decide per TEST whether a red slice is fully explained by quarantined tests;
# a file with no junit (hang, SIGKILL, crash) is gating by construction.
_JUNIT_DIR: Path | None = None


def junit_name(rel_path: str) -> str:
    """Junit filename for a repo-relative test path (stable, flat, unique)."""
    return rel_path.replace("\\", "/").replace("/", "__") + ".xml"


def _junit_path(file: Path, repo_root: Path) -> Path | None:
    if _JUNIT_DIR is None:
        return None
    return _JUNIT_DIR / junit_name(_format_file(file, repo_root))


# Files that failed once and passed on retry, with both attempts' output.
# Keeping the traceback is load-bearing: a self-healed flake without its
# failing assertion is only a filename, which forces another expensive full
# run to rediscover the race.
_FLAKY_RESULTS: list[tuple[Path, str]] = []
_flaky_lock = threading.Lock()


def _wait_with_progress(
    proc: subprocess.Popen[str],
    started: float,
    file_timeout: float,
    idle_timeout: float,
) -> tuple[str, str | None]:
    """Drain ``proc.stdout`` live; return ``(output, kill_reason, finalize)``.

    ``kill_reason`` is ``None`` when pytest exited on its own, ``"idle"`` when
    no output byte arrived for ``idle_timeout`` seconds (the hang
    signature), or ``"wall"`` when ``file_timeout`` elapsed while the
    file was still progressing (the absolute backstop). The caller kills the
    tree; this function never does.
    """
    if not hasattr(proc, "stdout"):
        return _wait_forked_with_progress(proc, started, file_timeout, idle_timeout)
    chunks: list[str] = []
    last_progress = [started]

    def _pump() -> None:
        # Read the raw fd, not lines: non-verbose pytest dots arrive without a
        # newline, and line iteration would block until the file finished.
        # Nothing else reads proc.stdout, so bypassing its TextIOWrapper is
        # safe; the decoder reproduces text=True semantics (utf-8, replace,
        # universal newlines).
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")(errors="replace"),
            translate=True,
        )
        while True:
            data = os.read(fd, 65536)
            if not data:
                break
            last_progress[0] = time.monotonic()
            chunks.append(decoder.decode(data))
        chunks.append(decoder.decode(b"", final=True))

    pump = threading.Thread(target=_pump, daemon=True)
    pump.start()
    reason: str | None = None
    while True:
        try:
            proc.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if now - last_progress[0] > idle_timeout:
            reason = "idle"
            break
        if now - started > file_timeout:
            reason = "wall"
            break
    if reason is None:
        pump.join(timeout=10)

    def _finalize() -> str:
        # After the caller kills the tree the pipe hits EOF and the pump
        # yields the in-flight partial line (the nodeid of the hung test).
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        pump.join(timeout=10)
        return "".join(chunks)

    return "".join(chunks), reason, _finalize


def _wait_forked_with_progress(
    proc, started: float, file_timeout: float, idle_timeout: float,
) -> tuple[str, str | None, Callable[[], str]]:
    """:func:`_wait_with_progress` for a fork-server child (``run_tests_launch._ForkedPytest``).

    Its output goes to a file, not a pipe: growth of that file is the progress
    signal, and ``communicate()`` returns the text once the child has exited.
    """
    last_size, last_progress = 0, started
    while True:
        try:
            return proc.communicate(timeout=0.5)[0], None, lambda: ""
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        size = os.path.getsize(proc._out)
        if size != last_size:
            last_size, last_progress = size, now
        if now - last_progress > idle_timeout:
            reason = "idle"
            break
        if now - started > file_timeout:
            reason = "wall"
            break

    def _finalize() -> str:
        try:
            return proc.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            return ""

    return "", reason, _finalize


def _run_one_file_once(
    file: Path,
    pytest_args: list[str],
    repo_root: Path,
    file_timeout: float,
    idle_timeout: float | None = None,
) -> tuple[Path, int, str, dict[str, int], float]:
    """Single attempt of a per-file pytest subprocess (see _run_one_file)."""
    if idle_timeout is None:
        idle_timeout = _DEFAULT_IDLE_TIMEOUT_SECONDS
    own_args: list[str] = []
    junit = _junit_path(file, repo_root)
    if junit is not None:
        # One attempt, one junit: a stale file from a failed first attempt
        # must never describe a retry that hung or passed.
        junit.unlink(missing_ok=True)
        # xunit1 carries file= on every testcase, which the verdict uses to
        # rebuild the exact node ID.
        own_args += [f"--junitxml={junit}", "-o", "junit_family=xunit1"]

    # Give this subprocess its own pytest temp root.
    #
    # pytest builds its tmp_path root as <temproot>/pytest-of-<user>/. At the
    # end of a session it walks that directory with cleanup_dead_symlinks().
    # The walk lists the directory. Then it asks whether the `pytest-current`
    # symlink resolves. Then it unlinks the symlink.
    #
    # Every file shared one root. A second process replaced that symlink
    # between the question and the unlink. The first process then died with
    # FileNotFoundError after all of its tests passed.
    #
    # The risk grows with the number of processes that finish together. At 8
    # workers it never occurred. At 144 workers it occurs.
    #
    # One root for each subprocess removes the shared directory that the race
    # needs. The parent deletes the root after the attempt. The same private
    # dir is also passed as an explicit --basetemp (fork behavior): that pins
    # request.config.option.basetemp per file so independent processes never
    # share pytest-of-<user> stale-directory cleanup at all. An explicit
    # caller --basetemp still wins (and then gets no runner cleanup).
    env = os.environ.copy()
    # skipping writing bytecode because we're running a bunch of parallel
    # python processes on the same code (fork parity)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Progress lines must reach our pipe as pytest prints them (the idle
    # detector below reads them live); a block-buffered stdout would look
    # like a hang for the whole buffer's worth of tests.
    env["PYTHONUNBUFFERED"] = "1"
    # Per-run scratch root (upstream): every tempfile.* call inside the test
    # process lands under it, so the parent's cleanup removes them too instead
    # of leaving them in /tmp.
    temproot = tempfile.mkdtemp(prefix="r-", dir=_runner_scratch_root())
    env["TMPDIR"] = temproot
    private_basetemp: Path | None = None
    if not any(
        arg == "--basetemp" or arg.startswith("--basetemp=")
        for arg in pytest_args
    ):
        private_basetemp = Path(
            tempfile.mkdtemp(prefix="hermes-pytest-tmproot-", dir=temproot)
        )
        # A pytest a test spawns itself gets no --basetemp: keep it inside this file's root too.
        env["PYTEST_DEBUG_TEMPROOT"] = temproot
        own_args.append(f"--basetemp={private_basetemp}")
    env[slots.WORKER_SLOT_ENV] = "1"
    # Options go before a literal "--": pytest reads everything after it as a path.
    cut = pytest_args.index("--") if "--" in pytest_args else len(pytest_args)
    args = [*pytest_args[:cut], *own_args, *pytest_args[cut:]]

    subproc_start = time.monotonic()
    timed_out = False
    try:
        proc, pgid = start_pytest(file, args, repo_root, env, _runner_scratch_root())
    except BaseException:
        # A spawn failure must not leak the runner-owned temp root.
        _rmtree_force(temproot)
        raise

    idle_killed = False
    try:
        output, kill_reason, finalize_output = _wait_with_progress(
            proc, subproc_start, file_timeout, idle_timeout
        )
        if kill_reason is None:
            rc = proc.returncode
        else:
            raise subprocess.TimeoutExpired(str(file), file_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        idle_killed = kill_reason == "idle"
        _kill_tree(proc, pgid=pgid)
        output = finalize_output()
        rc = 124  # de facto convention for "killed by timeout".
        if junit is not None:
            # A junit written before a teardown hang is partial evidence;
            # a timed-out file must read as "no results" (fail closed).
            junit.unlink(missing_ok=True)
        if idle_killed:
            output = (
                f"(no test progress for {idle_timeout:.0f}s -- hang; "
                f"process tree SIGKILL'd)\n{output}"
            )
        else:
            output = (
                f"({file_timeout:.0f}s exceeded; process tree SIGKILL'd at the absolute "
                f"ceiling, while still progressing)\n{output}"
            )
    except BaseException:
        # KeyboardInterrupt / runner crash — make sure no zombie
        # grandchildren outlive us.
        _kill_tree(proc, pgid=pgid)
        raise
    else:
        # Happy path: pytest exited on its own. Kill the group anyway in
        # case it left grandchildren behind; already-dead is a no-op.
        _kill_tree(proc, pgid=pgid)

        output +=  "\n"
    finally:
        _kill_detached_leftovers(temproot)
        # Delete the temp root for this attempt. Nothing reads it after the
        # subprocess exits. More than 3000 of them fill the disk of the
        # runner over one suite. Permission fixtures leave read-only dirs
        # behind; make them writable and retry instead of skipping them.
        _rmtree_force(temproot)

    if rc not in (0, 5) and not output.strip():
        output = f"pytest child exited {rc} (0x{rc & 0xffffffff:08x}) with no output: {file}\n"
    elif rc > 1 and rc not in (5, 124):
        # A file can pass every test and still exit non-zero; without the
        # status the failure dump shows only a green pytest summary.
        output += f"(pytest child exit status {rc})\n"

    summary = _parse_pytest_summary(output)
    if timed_out:
        # The per-file wall ceiling fired and we SIGKILL'd pytest. A killed
        # pytest never prints its `=== N passed ... ===` summary, so the
        # parsed counts are empty — which used to be indistinguishable from
        # "collected nothing" and got reported as a no-op. Record the real
        # event instead: how far the run got before it was killed.
        summary.update(_parse_timeout_progress(output))
        summary["timed_out"] = 1
        summary["timeout_secs"] = int(file_timeout)
        if idle_killed:
            summary["idle_killed"] = 1
            summary["idle_secs"] = int(idle_timeout)
    if rc == 5:
        # No tests collected — every test in the file was filtered out.
        # Treat as a pass (a correctly marker-filtered file SHOULD be a
        # no-op in the unit lane) BUT record the no-op instead of erasing
        # it: tag the summary so the aggregate verdict site can see that
        # this file collected zero tests. Without this tag, an exit-5 file
        # is coerced to rc=0, never enters `failures`, and a whole-suite
        # zero-collect run reports green ("green because it didn't run").
        # (upstream parity note: platform-gated / fully-marker-filtered files
        # collect nothing legitimately; the RUN-level guard in main() still
        # fails when NOTHING was collected across every file.)
        rc = 0
        summary["noop_exit5"] = 1
        # Distinguish a LEGITIMATE optional-dep skip (a module-level
        # ``pytest.importorskip("numpy")`` or ``pytest.skip(..., allow_module_level=True)``
        # aborts collection with exit-5 AND prints a skip line, but reports 0
        # collected — so `skipped` stays 0 and it would otherwise trip the
        # explicit-no-op RED gate) from a genuine no-op (bad selector / broken
        # import). A skip reason in the output means the file opted out on
        # purpose; tag it so Gate 2 excludes it (skip ≠ caller-intent no-op).
        _low = output.lower()
        if ("importorskip" in _low or "skipped" in _low
                or "allow_module_level" in _low or "collected 0 items / 1 skipped" in _low):
            summary["noop_skip"] = 1
        else:
            # No skip reason. Distinguish an INTENTIONALLY testless file (an empty
            # tombstone left after a feature was removed, or a __main__-driven
            # standalone script with no pytest test functions at all) from a file
            # that SHOULD have tests but collected zero (a real no-op / broken
            # selector). A file whose source defines no ``def test``/``class Test``
            # is not a pytest target — flag it ⚠, don't RED the whole suite on it.
            try:
                _src = file.read_text(encoding="utf-8-sig", errors="replace")
                import re as _re
                _has_tests = bool(_re.search(r"^\s*(async\s+)?def\s+test|^\s*class\s+Test",
                                             _src, _re.MULTILINE))
                if not _has_tests:
                    summary["noop_testless"] = 1
            except Exception:
                pass
    if rc != 0 and not timed_out and _COLLECTION_ERROR_RE.search(output):
        summary["collect_error"] = 1
    crash = _describe_interpreter_crash(rc, output) if rc != 0 else None
    if crash:
        # Same convention as the timeout path: the diagnosis leads the
        # captured output, so the failure dump reads correctly on its own.
        summary["crashed"] = 1
        output = f"(interpreter crashed: {crash})\n{output}"
    subproc_wall = time.monotonic() - subproc_start
    return file, rc, output, summary, subproc_wall


def _looks_like_no_collection(output: str, summary: dict) -> bool:
    """True only with POSITIVE evidence that the file collected no tests.

    An absent counts line is NOT such evidence (a pytest killed mid-run also
    has none — that was the misdiagnosis this predicate exists to stop).
    Accepts: pytest's own zero-collect phrasing, the exit-5 no-op tags this
    runner sets, or a collection/import error.
    """
    if summary.get("noop_exit5") or summary.get("noop_skip") or summary.get("noop_testless"):
        return True
    low = output.lower()
    return (
        "no tests ran" in low
        or "collected 0 items" in low
        or "error collecting" in low
        or "errors during collection" in low
        or "importerror" in low
        or "modulenotfounderror" in low
        or "no tests collected" in low
    )


def _format_timeout_verdict(output: str, summary: dict) -> str:
    """Human verdict for a file killed at the per-file wall ceiling.

    e.g. ``TIMED OUT after 402s at ~39% (81 collected), last test reached:
    tests/x.py::test_foo``. Each clause is emitted only when the evidence for
    it is actually present in the captured output — no invented numbers.
    """
    if summary.get("idle_killed"):
        parts = [f"HUNG: no test progress for {summary.get('idle_secs', 0)}s"]
    else:
        parts = [f"TIMED OUT after {summary.get('timeout_secs', 0)}s (still progressing)"]
    pct = summary.get("progress_pct")
    if pct is not None:
        parts.append(f"at ~{pct}%")
    collected = summary.get("collected")
    if collected is not None:
        parts.append(f"({collected} collected)")
    verdict = " ".join(parts)
    last = _last_test_reached(output)
    if last:
        verdict += f", last test reached: {last}"
    return verdict


def _parse_timeout_progress(output: str) -> dict[str, int]:
    """Extract how far a KILLED pytest got, from its partial output.

    A pytest killed at the per-file wall ceiling never prints its counts
    line, so ``_parse_pytest_summary`` returns ``{}`` — indistinguishable
    from "collected nothing" unless we read the progress it DID print.

    Returns (only keys that were found):
      ``collected``  — N from ``collected N items`` / ``collected N item``
                       (also ``N items / M deselected`` and ``collecting N``)
      ``progress_pct`` — the last ``[ NN%]`` progress marker pytest printed.

    Both are evidence that collection SUCCEEDED and tests were running, which
    is what routes the file to the "timed out mid-run" verdict instead of the
    no-op gate.
    """
    result: dict[str, int] = {}
    m_collected = None
    for m in re.finditer(r"collected\s+(\d+)\s+items?", output):
        m_collected = m
    if m_collected is not None:
        result["collected"] = int(m_collected.group(1))
    # Last progress marker pytest emitted, e.g. "........ [ 39%]".
    last_pct = None
    for m in re.finditer(r"\[\s*(\d{1,3})%\]", output):
        last_pct = m
    if last_pct is not None:
        result["progress_pct"] = int(last_pct.group(1))
    return result


def _last_test_reached(output: str) -> str | None:
    """Best-effort name of the last test pytest STARTED before being killed.

    Only available when the run was verbose (``-v``): pytest then prints the
    ``path::test_name`` line when it STARTS a test, before its status. So the
    final such line names the test that was in flight when the kill landed —
    i.e. the hang itself. (Verified live: a deliberate 300 s sleep in
    ``test_c_hangs`` produced exactly that name.) Returns None on non-verbose
    output rather than guessing.
    """
    last: str | None = None
    for m in re.finditer(r"^(\S+::\S+)\s", output, re.MULTILINE):
        last = m.group(1)
    return last


def _parse_pytest_summary(output: str) -> dict[str, int]:
    """Extract per-file test pass/fail/skip counts from pytest output.

    pytest prints a summary line like ``12 passed, 3 skipped, 1 failed in 2.1s``
    as the last non-empty line before the short test summary.  We scrape that
    line for the individual counts so the progress display can show test-level
    granularity instead of just file-level pass/fail.

    Returns a dict with keys ``passed``, ``failed``, ``skipped``, ``errors``,
    ``xfailed``, ``xpassed`` (only keys found in the output are present).
    """
    result: dict[str, int] = {}
    # Walk backwards from the end — the summary line is always near the tail.
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line:
            continue
        # Match "N passed", "N failed", "N skipped", "N errors", "N xfailed", "N xpassed"
        for m in re.finditer(r"(\d+)\s+(passed|failed|skipped|errors|xfailed|xpassed)", line):
            result[m.group(2)] = int(m.group(1))
        # Also match "N error" (singular — pytest uses this sometimes).
        for m in re.finditer(r"(\d+)\s+error\b", line):
            result.setdefault("errors", result.get("errors", 0) + int(m.group(1)))
        if result:
            # Found the counts line — done.
            break
        # Stop at the short test summary header (if any) — everything above
        # that is individual failure details, not the counts line.
        if line.startswith("FAILED") or line.startswith("SHORT TEST SUMMARY"):
            break
    return result


def _describe_interpreter_crash(rc: int, output: str) -> Optional[str]:
    """Return a one-line description when the pytest subprocess died instead of exiting.

    A native fault (sqlite stepping a connection another thread closed,
    #113186) kills the interpreter mid-file: faulthandler prints ``Fatal
    Python error: Segmentation fault`` and the process dies by signal, so
    there is no summary line and every count parses to 0. Without this the
    file is reported as "no tests ran (collection/import error)" under a
    summary that says ``0 failed`` — the wrong diagnosis in both places.
    """
    fatal = next(
        (line.strip() for line in output.splitlines() if "Fatal Python error:" in line),
        None,
    )
    if fatal:
        # The faulthandler banner is appended to the progress dots of the
        # last test; keep only the banner.
        fatal = fatal[fatal.index("Fatal Python error:"):]
    if rc < 0:
        import signal as _signal

        try:
            name = _signal.Signals(-rc).name
        except ValueError:
            name = f"signal {-rc}"
        return f"{fatal} ({name})" if fatal else f"killed by {name}"
    return fatal


def _format_file(file: Path, repo_root: Path) -> str:
    """Render a test-file path for display: strip the repo-root prefix
    when possible so output reads ``tests/acp_adapter/test_auth.py`` instead of
    ``/home/runner/work/hermes-agent/hermes-agent/tests/acp_adapter/test_auth.py``.

    Falls back to the absolute path for anything outside the repo root.
    """
    try:
        return str(file.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        return str(file)


def _print_progress(
    tests_done: int,
    approx_total_tests: int,
    file: Path,
    rc: int,
    dur: float,
    repo_root: Path,
    tests_passed: int,
    tests_failed: int,
    test_counts: dict[Path, int],
    file_summary: dict[str, int] | None = None,
    subproc_wall: float | None = None,
) -> None:
    """Single-line live progress.

    When ``file_summary`` is provided (parsed from pytest output), the
    per-file parenthetical shows individual test pass/fail counts instead
    of just the total test count.

    ``subproc_wall`` is the actual subprocess wall-clock time (excluding
    queue-wait). When available, the display shows both the subprocess
    time and the queue-inclusive elapsed time.
    """
    status = "✓" if rc == 0 else "✗"
    pct = min((tests_done / approx_total_tests * 100), 100) if approx_total_tests else 0
    # Digit width for left-side counter padding (derived from total file count).
    fw = len(str(tests_passed + tests_failed))
    # Build per-file test count string.
    if file_summary:
        parts = []
        p = file_summary.get("passed", 0)
        f = file_summary.get("failed", 0)
        s = file_summary.get("skipped", 0)
        e = file_summary.get("errors", 0)
        if p:
            parts.append(f"{p}✓")
        if f:
            parts.append(f"{f}✗")
        if s:
            parts.append(f"{s}s")
        if e:
            parts.append(f"{e}e")
        # xfailed/xpassed are rare; include if present.
        xf = file_summary.get("xfailed", 0)
        xp = file_summary.get("xpassed", 0)
        if xf:
            parts.append(f"{xf}xf")
        if xp:
            parts.append(f"{xp}xp")
        if file_summary.get("crashed"):
            parts.append("CRASHED")
        test_str = " ".join(parts) + ", " if parts else ""
    else:
        n_tests = test_counts.get(file, 0)
        test_str = f"{n_tests} tests, " if n_tests else ""
    if file_summary and file_summary.get("timed_out"):
        # A killed pytest parses to no counts, so the line would otherwise
        # read like an ordinary slow file. Name the kill.
        _c = file_summary.get("collected")
        _p = file_summary.get("progress_pct")
        test_str = "TIMED OUT"
        if _p is not None:
            test_str += f" at ~{_p}%"
        if _c is not None:
            test_str += f", {_c} collected"
        test_str += ", "
    # Show subprocess time when available; fall back to queue-inclusive dur.
    if subproc_wall is not None:
        time_str = f"{subproc_wall:.1f}s"
    else:
        time_str = f"{dur:.1f}s"
    msg = (
        f"[{pct:5.1f}% | {tests_done:>5}/~{approx_total_tests}"
        f" | ✓{tests_passed:>{fw}} | ✗{tests_failed:>{fw}}] "
        f"{status} {_format_file(file, repo_root)} ({test_str}{time_str})"
    )
    # Truncate to terminal width if available (no clobbering ANSI lines).
    try:
        cols = os.get_terminal_size().columns
        if len(msg) > cols:
            msg = msg[: cols - 1] + "…"
    except OSError:
        pass
    print(msg, flush=True)


def _print_inline_failure(
    file: Path, output: str, repo_root: Path, pytest_passthrough: list[str]
) -> None:
    """Print a compact failure summary immediately when a file fails.

    Shows the tail of the pytest output (the failure section with stack
    traces) and a ready-to-run repro command, so the developer doesn't
    have to wait for the full run to finish before seeing what broke.
    """
    rel = _format_file(file, repo_root)
    # Build a repro command the developer can copy-paste.
    passthrough_str = " ".join(pytest_passthrough) if pytest_passthrough else ""
    repro = f"python -m pytest {rel}"
    if passthrough_str:
        repro += f" {passthrough_str}"

    # Grab just the failure lines (last ~30 lines of pytest output —
    # typically the FAILED summary + short test info).
    lines = output.rstrip().splitlines()
    tail = "\n".join(lines[-30:])

    print(flush=True)
    print(f"  ╔╍ Failed: {rel} ╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍", flush=True)
    for line in tail.splitlines():
        print(f"  ║ {line}", flush=True)
    print("  ║", flush=True)
    print(f"  ║  Repro: {repro}", flush=True)
    print("  ╚╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍╍", flush=True)
    print(flush=True)


def _load_durations(repo_root: Path) -> dict[str, float]:
    """Read the duration cache from the repo root.

    Returns a dict mapping relative file paths (e.g.
    ``tests/tools/test_code_execution.py``) to wall-clock seconds from
    the last run. Missing or corrupt file → empty dict (safe fallback).
    """
    path = repo_root / _DURATIONS_FILE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError):
        print("[ERROR] Failed to load json durations file! {e}")
        return {}


def _save_durations(
    file_times: list[tuple[Path, float]],
    repo_root: Path,
) -> None:
    """Write the duration cache so future ``--slice`` runs can use it.

    Merges with any existing cache so entries from files not in the
    current run (e.g. from a different slice) are preserved. Keys are
    repo-relative paths so the cache is portable across checkouts
    and CI runners.
    """
    data: dict[str, float] = _load_durations(repo_root)
    for f, t in file_times:
        key = _format_file(f, repo_root)
        data[key] = round(t, 3)
    path = repo_root / _DURATIONS_FILE
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


#: Estimate for a file with no cached duration (roughly the P50 from profiling).
_DEFAULT_FILE_DURATION = 2.0


def _estimated_duration(file: Path, durations: dict[str, float], repo_root: Path) -> float:
    return float(durations.get(_format_file(file, repo_root), _DEFAULT_FILE_DURATION))


def _compute_lpt_slices(
    files: list[Path],
    slice_count: int,
    durations: dict[str, float],
    repo_root: Path,
) -> list[list[Path]]:
    """Distribute files across N slices using LPT (Longest Processing Time first).

    Sorts files by estimated duration descending, then greedily assigns each
    file to the slice with the smallest accumulated time so far. This
    minimizes the makespan (max slice duration) and keeps CI jobs balanced.

    Files with no cached duration get _DEFAULT_FILE_DURATION. This means first-time runs (no cache) still
    get reasonable distribution, and new files don't all land in one slice.

    Returns a list of N file-lists, one per slice (0-indexed).
    """
    if slice_count < 2:
        return [files]

    file_durs: list[tuple[Path, float]] = []
    for f in files:
        dur = _estimated_duration(f, durations, repo_root)
        file_durs.append((f, dur))

    # Sort longest first (LPT).
    file_durs.sort(key=lambda x: x[1], reverse=True)

    # Greedy assignment: for each file, add it to the slice with the
    # smallest current total.
    bucket_files: list[list[Path]] = [[] for _ in range(slice_count)]
    bucket_totals: list[float] = [0.0] * slice_count

    for f, dur in file_durs:
        min_idx = min(range(slice_count), key=lambda i: bucket_totals[i])
        bucket_files[min_idx].append(f)
        bucket_totals[min_idx] += dur

    return bucket_files


def _load_slice_weights(repo_root: Path) -> dict[str, float]:
    """The committed slice weights; a missing file weighs every file the same (round-robin)."""
    path = repo_root / _SLICE_WEIGHTS_FILE
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _slice_weights_from_logs(logs: list[str]) -> dict[str, float]:
    """Slice weights from runner output: the median wall of each file across *logs*,
    kept when it reaches the floor and rounded to the nearest power of two."""
    walls: dict[str, list[float]] = {}
    for text in logs:
        per_log: dict[str, list[float]] = {}
        for match in map(_PROGRESS_LINE.search, text.splitlines()):
            if match:
                path = match[1]
                if path.startswith("tests\\"):
                    path = path.replace("\\", "/")
                per_log.setdefault(path, []).append(float(match[2]))
        # A file split into -k chunks (--split-over) prints one line per chunk:
        # its weight is the whole file's, so sum the chunks within one log.
        for path, times in per_log.items():
            walls.setdefault(path, []).append(sum(times))
    medians = {path: statistics.median(times) for path, times in sorted(walls.items())}
    return {path: 2 ** round(math.log2(wall)) for path, wall in medians.items()
            if wall >= _SLICE_WEIGHT_FLOOR_SECONDS}


def _slice_durations(
    files: list[PurePath], weights: dict[str, float], repo_root: PurePath
) -> dict[str, float]:
    """The committed *weights* as the duration map _compute_lpt_slices reads, keyed by
    the native relative path it looks each file up by. The weights file stores POSIX
    paths (it is made from Linux logs), so a file matches on its POSIX form and the
    weights apply on Windows too. *files* and *repo_root* must be resolved."""
    rels = (f.relative_to(repo_root) for f in files if f.is_relative_to(repo_root))
    return {str(rel): weights[rel.as_posix()] for rel in rels if rel.as_posix() in weights}


def _is_windows_log(text: str) -> bool:
    """A Windows runner's log: its progress lines name files with backslashes."""
    match = next(filter(None, map(_PROGRESS_LINE.search, text.splitlines())), None)
    return match is not None and "\\" in match[1]


def _write_slice_weights(log_paths: list[str], repo_root: Path) -> int:
    """--write-slice-weights: regenerate the committed weights from runner logs.

    Only POSIX runners' logs count: --slice partitions the Linux lanes, and a Windows-only
    file (an install journey: 900 s on its runner, skipped in ~1.5 s on Linux) would weigh
    its Windows wall in a Linux slice. Windows logs are skipped and counted.
    """
    logs = [Path(p).read_text(encoding="utf-8-sig", errors="replace") for p in log_paths]
    windows = sum(map(_is_windows_log, logs))
    if windows:
        print(f"skipped {windows} Windows runner log(s): their walls are not Linux slice weights")
    weights = _slice_weights_from_logs([text for text in logs if not _is_windows_log(text)])
    if not weights:
        print("error: no per-file progress lines found in the given logs", file=sys.stderr)
        return 1
    path = repo_root / _SLICE_WEIGHTS_FILE
    path.write_text(json.dumps(weights, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {len(weights)} slice weights to {_SLICE_WEIGHTS_FILE}")
    return 0


def _longest_first(
    files: list[Path], durations: dict[str, float], repo_root: Path
) -> list[Path]:
    """Order files for submission: slowest cached duration first.

    The pool starts files in submission order, so a slow file submitted late
    runs alone at the end while the other workers sit idle. Starting the slow
    ones first leaves only short files for the tail. Files without a cached
    duration get _DEFAULT_FILE_DURATION. Ties keep their original order, so an
    empty cache leaves the order unchanged.
    """
    if not durations:
        return files  # skip a path resolve per file when there is nothing to sort by
    return sorted(files, key=lambda f: -_estimated_duration(f, durations, repo_root))


def _slice_files(
    files: list[Path],
    slice_index: int,
    slice_count: int,
    durations: dict[str, float],
    repo_root: Path,
) -> list[Path]:
    """Return the subset of *files* belonging to slice *slice_index*.

    Every slice job computes the partition on its own, so it must come only from
    the checkout: a duration cache restored separately per job can differ (a main
    push saves a newer one in between) and silently drop or double-run files.
    So LPT runs on the committed slice weights (_SLICE_WEIGHTS_FILE), never on
    the restored cache: sorted input and a stable sort make every job compute
    the same partition. Equal weights would make it round-robin over paths,
    which left the slowest of 6 CI slices 20-30 s behind the mean. Stale
    weights only unbalance the slices (regenerate with --write-slice-weights);
    every file still runs exactly once.

    ``slice_index`` is 1-indexed (1..slice_count) for ergonomics —
    ``--slice 1/4`` reads more naturally than ``--slice 0/4``.
    """
    if slice_count < 2:
        return files
    if not (1 <= slice_index <= slice_count):
        print(
            f"error: --slice index must be 1..{slice_count}, got {slice_index}",
            file=sys.stderr,
        )
        sys.exit(2)

    weights = _load_slice_weights(repo_root)
    root = repo_root.resolve()
    by_file = _slice_durations([f.resolve() for f in files], weights, root)
    bucket_files = _compute_lpt_slices(sorted(files), slice_count, by_file, repo_root)
    if stale := sum(not (repo_root / name).is_file() for name in weights):
        print(f"note: {stale} slice weights name files that no longer exist; "
              "regenerate them (--write-slice-weights)", flush=True)

    target = bucket_files[slice_index - 1]
    target_dur = sum(_estimated_duration(f, durations, repo_root) for f in target)
    total_dur = sum(
        _estimated_duration(f, durations, repo_root) for bucket in bucket_files for f in bucket
    )
    print(
        f"Slice {slice_index}/{slice_count}: {len(target)} files "
        f"(~{target_dur:.0f}s estimated of {total_dur:.0f}s total)",
        flush=True,
    )

    return target


def _parse_slice(slice_raw: str | None) -> tuple[int | None, int]:
    """``--slice I/N`` → (I, N); no slice → (None, 1). Bad input exits with usage status 2."""
    if not slice_raw:
        return None, 1
    try:
        idx_s, count_s = slice_raw.split("/", 1)
        return int(idx_s), int(count_s)
    except ValueError:
        print(f"error: --slice must be I/N (e.g. 1/4), got: {slice_raw!r}", file=sys.stderr)
        sys.exit(2)


def _print_slice_matrix(
    files: list[Path],
    args: argparse.Namespace,
    repo_root: Path,
    self_hosted_slots: int | None = None,
    self_hosted_labels: str = _HOSTED_RUNNER_LABELS,
) -> None:
    """--generate-slices: the LPT partition on cached durations as a CI matrix, on stdout for $()."""
    slice_count = args.generate_slices
    lane_owned = [f for f in files if _is_dedicated_lane_file(f)]
    if lane_owned:
        files = [f for f in files if not _is_dedicated_lane_file(f)]
        print(
            f"{len(lane_owned)} dedicated-lane file(s) left out of the slices "
            f"(run by the ptb-tests job): "
            + ", ".join(_format_file(f, repo_root) for f in lane_owned),
            file=sys.stderr,
        )
        if not files:
            # An impact set made only of lane files: slice the full suite
            # rather than emit an empty matrix, at the FULL slice count —
            # args.generate_slices was sized for the tiny impact set.
            files = [f for f in _discover_files([repo_root / "tests"])
                     if not _is_dedicated_lane_file(f)]
            slice_count = max(slice_count, args.full_slices or 0)
    slices = _compute_lpt_slices(files, slice_count, _load_durations(repo_root), repo_root)
    matrix = {
        "slice": [
            # Head of the matrix stays on the self-hosted pool, the
            # tail spills to GitHub-hosted. LPT seeds buckets with the
            # longest files first, so the low indices carry the
            # heaviest individual files — the ones that benefit most
            # from the faster pool and from LAN git-mirror alternates.
            _slice_row(
                i + 1,
                f"slice {i + 1}/{slice_count}",
                [_format_file(f, repo_root) for f in bucket],
                _runs_on_for(i + 1, self_hosted_slots, self_hosted_labels),
            )
            for i, bucket in enumerate(slices)
        ]
    }
    print(f"Test scope: full ({slice_count} slices)", file=sys.stderr)
    _route_arm_slices(matrix, args.arm_hosted_slices, repo_root, args.x64_hosted_min)
    _route_blacksmith_slices(matrix, args.blacksmith_slices, args.event, args.same_repo)
    _route_self_hosted_last_n(
        matrix, args.self_hosted_last_n, args.event, args.same_repo, args.ref
    )
    _route_pr_own_slices(
        matrix, args.pr_own_slices, args.pr_own_hosts, args.free_slots, args.event, args.same_repo
    )
    print(json.dumps(matrix))


def _make_stdio_glyph_safe() -> None:
    """Keep status glyphs from killing the runner on narrow console encodings.

    On native Windows, piped or legacy-console stdio defaults to a locale
    codec (usually cp1252) that cannot encode the ✓/✗ progress glyphs — the
    first per-file status line then dies with UnicodeEncodeError before a
    single test result is reported. Declare the runner's own output UTF-8
    (what CI and every modern terminal already are), with errors="replace"
    as the can't-crash backstop; where the encoding can't be changed, fall
    back to errors="replace" alone so glyphs degrade to "?" instead of
    killing the run. On already-UTF-8 stdio this is a no-op.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            try:
                reconfigure(errors="replace")
            except Exception:
                pass


def _pytest_flag_error(tokens: list[str]) -> Optional[str]:
    """Return pytest's own complaint about the bare passthrough tokens, if any.

    A mistyped flag (``--jbs``) that is not one of OUR options used to be
    forwarded to every per-file pytest, so the run discovered the whole suite
    and each file died with ``unrecognized arguments`` — an hours-long way to
    learn about a typo. Ask pytest's own argparse parser (with the installed
    plugins loaded, so ``-n``/``--timeout`` count) which tokens it does not
    know; argparse handles the attached-value (``-rA``), combined-flag
    (``-xvs``) and ``-k expr`` forms for us. A known flag with a bad or
    missing value (``--tb`` alone) makes that parser raise ``UsageError``;
    it is reported the same way instead of once per discovered file. Only
    if the parser cannot be built is the check skipped and tokens forwarded
    as before.
    """
    try:
        from _pytest.config import UsageError, get_config

        config = get_config()
        config.pluginmanager.load_setuptools_entrypoints("pytest11")
        parser = config._parser.optparser
    except Exception:
        return None
    try:
        _, unknown = parser.parse_known_args(tokens)
    except UsageError as exc:
        # "usage: ...\n<prog>: error: argument --tb: expected one argument"
        return str(exc).rsplit("error: ", 1)[-1].strip()
    unknown = [tok for tok in unknown if tok.startswith("-")]
    return f"unrecognized arguments: {' '.join(unknown)}" if unknown else None


def _report_skips(
    skipped_files: list[tuple[Path, int]], repo_root: Path,
) -> bool:
    """--fail-on-skip: a skip is a failure of the lane, not of a test.

    Decided from pytest's parsed per-file counts, never from the progress
    line's display format. Returns True when the run must fail.
    """
    total = sum(n for _, n in skipped_files)
    if not total:
        return False
    print()
    print(f"=== ✗ {total} test{'s' if total != 1 else ''} SKIPPED under --fail-on-skip. This is NOT a pass. ===")
    for file, n in sorted(skipped_files, key=lambda item: str(item[0])):
        print(f"  {_format_file(file, repo_root)}  ({n} skipped)")
    return True


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


# A file that dies while importing/collecting is interrupted by pytest with
# exit 2 and ``collected 0 items / 1 error``: it has no failed-test count, so
# it must be named as its own cause or a run reads "N passed, 0 failed".
_COLLECTION_ERROR_RE = re.compile(
    r"\d+ errors? during collection|^_+ ERROR collecting ", re.MULTILINE,
)


def _collection_error_reason(output: str) -> str:
    """The one-line cause pytest gave for a file that failed to import/collect."""
    # The traceback's last ``E`` line is whole; the short-summary ``ERROR``
    # line is cut to the terminal width and only stands in under --tb=no.
    lines = output.splitlines()
    for prefix in ("E   ", "ERROR "):
        for line in reversed(lines):
            if line.startswith(prefix):
                return line[len(prefix):].strip()
    return "(see the failure output above)"


def _failure_cause(output: str, summary: dict[str, int]) -> str:
    """Bucket key for one failing file, most specific diagnosis first."""
    # A file KILLED at its ceiling prints no counts line; name the hang before
    # anything reads the empty summary as "collected nothing".
    if summary.get("timed_out"):
        return "timed_out"
    if summary.get("crashed"):
        return "crashed"
    if summary.get("collect_error"):
        return "collect"
    if summary.get("failed", 0):
        return "failed"
    if summary.get("errors", 0):
        return "errors"
    if summary.get("passed", 0):
        return "nonzero"
    # An ABSENT summary is not evidence of no collection: require a positive
    # signal, and report the rest as unknown rather than assert a cause.
    return "none_ran" if _looks_like_no_collection(output, summary) else "unknown"


# cause -> (header after "=== N file(s) ", per-file detail(output, summary)),
# printed in this order.
_FAILURE_BUCKETS: dict[str, tuple[str, Callable[[str, dict[str, int]], str]]] = {
    "timed_out": (
        "TIMED OUT (killed at the per-file wall ceiling — a hang, NOT a no-op)",
        lambda out, s: _format_timeout_verdict(out, s),
    ),
    "crashed": (
        "where the interpreter CRASHED mid-run (native fault — a real bug, not a "
        "collection error; the tests that did run are not counted)",
        lambda out, _s: out.splitlines()[0],
    ),
    "collect": (
        "that FAILED AT IMPORT/COLLECTION (0 tests ran)",
        lambda out, _s: _collection_error_reason(out),
    ),
    "failed": (
        "with test failures",
        lambda _o, s: f"({_plural(s.get('failed', 0), 'test')} failed)",
    ),
    # Setup/teardown ERRORs with no test failures: under "all tests passed but
    # pytest exited non-zero" they read like a warnings-as-errors quirk.
    "errors": (
        "with pytest ERRORs (fixture setup/teardown; grep '^ERROR ' in the failure output)",
        lambda _o, s: f"({s.get('passed', 0)} passed, {_plural(s.get('errors', 0), 'error')})",
    ),
    "nonzero": (
        "where all tests passed but pytest exited non-zero (warnings-as-errors, hook failures, etc.)",
        lambda _o, s: f"({s.get('passed', 0)} passed)",
    ),
    "none_ran": (
        "where no tests ran (timeout before collection, pytest usage error, etc.)",
        lambda _o, _s: "",
    ),
    "unknown": (
        "exited non-zero with no pytest summary (cause not determinable from output — "
        "read the captured output above)",
        lambda _o, _s: "",
    ),
}


def _print_failure_report(
    failures: list[tuple[Path, str, dict[str, int]]], repo_root: Path,
) -> None:
    """Every failing file's output, then the failures grouped by cause."""
    print()
    print("=== Failure output ===")
    for file, output, _summary in failures:
        print()
        print(f"--- {_format_file(file, repo_root)} ---")
        print(output.rstrip())
    print()
    by_cause: dict[str, list[tuple[Path, str, dict[str, int]]]] = {}
    for failure in failures:
        by_cause.setdefault(_failure_cause(failure[1], failure[2]), []).append(failure)
    for cause, (header, detail) in _FAILURE_BUCKETS.items():
        group = by_cause.get(cause, [])
        if not group:
            continue
        print(f"=== {_plural(len(group), 'file')} {header} ===")
        for file, output, summary in group:
            print(f"  {_format_file(file, repo_root)}  {detail(output, summary)}".rstrip())


def _summary_notes(
    failures: list[tuple[Path, str, dict[str, int]]],
    total_files: int,
    tests_errored: int,
    files_crashed: int,
    tests_skipped: int,
    n_timed_out: int = 0,
) -> str:
    """Everything the Summary line must say beyond passed/failed counts.

    ERRORs, crashes and import/collection failures have no failed-test count;
    without these notes a red run reads "N passed, 0 failed" on the one line
    everyone reads, while the exit code says 1.
    """
    notes = ""
    if tests_errored:
        notes += f", {_plural(tests_errored, 'error')}"
    if files_crashed:
        notes += f", {_plural(files_crashed, 'file')} CRASHED"
    if tests_skipped:
        notes += f", {tests_skipped} skipped"
    if n_timed_out:
        notes += f", {_plural(n_timed_out, 'timed-out file')}"
    if failures:
        collect = sum(1 for _f, _o, s in failures if s.get("collect_error"))
        notes += f"; FAILED: {len(failures)} of {_plural(total_files, 'file')}"
        if collect:
            notes += f" ({collect} at import/collection)"
    return notes


def _add_pooled_arguments(parser: argparse.ArgumentParser) -> None:
    """Register pooled-worker CLI options (env defaults read and popped once)."""
    env_pooled = os.environ.pop("HERMES_TEST_POOLED", "").strip().lower() in ("1", "true", "yes")
    env_batch = int(os.environ.pop("HERMES_TEST_BATCH_SIZE", "30") or "30")
    env_shuffle = os.environ.pop("HERMES_TEST_SHUFFLE", "").strip() or None
    env_strict = os.environ.pop("HERMES_TEST_POOLED_STRICT", "").strip().lower() in ("1", "true", "yes")
    parser.add_argument("--pooled", dest="pooled", action="store_true", default=env_pooled, help="Batch unit files into pooled persistent pytest workers.")
    parser.add_argument("--no-pooled", dest="pooled", action="store_false", help="Force per-file subprocess isolation even when HERMES_TEST_POOLED=1.")
    parser.add_argument("--batch-size", type=int, default=env_batch, help="Max files per pooled worker batch (default: 30).")
    parser.add_argument("--shuffle", nargs="?", const="1", default=env_shuffle, help="Shuffle file order inside pooled workers via pytest_collection_modifyitems (optional seed).")
    parser.add_argument("--strict-pooled", action="store_true", default=env_strict, help="Fail immediately on pooled batch failures without isolated per-file retry.")


def _add_run_shape_arguments(parser: argparse.ArgumentParser) -> None:
    """--fail-on-skip and --split-over: what counts as a pass, and how a slow file runs."""
    parser.add_argument("--fail-on-skip", action="store_true", help="Fail the run if any test is skipped.")
    parser.add_argument(
        "--split-over",
        metavar="SECONDS",
        type=float,
        default=0.0,
        help=(
            "Run a file whose committed slice weight exceeds SECONDS as parallel -k chunks "
            "(scripts/run_tests/split.py) instead of one process. 0 (default) runs every file whole."
        ),
    )


def _dispatch_suite_work(
    files: list[Path],
    args: argparse.Namespace,
    pytest_passthrough: list[str],
    repo_root: Path,
    record_result,
    on_done,
) -> None:
    """Execute *files* via pooled batches when ``--pooled`` is on, else per-file."""
    if getattr(args, "pooled", False) and len(files) > 1:
        if str(repo_root / "scripts") not in sys.path:
            sys.path.insert(0, str(repo_root / "scripts"))
        import run_tests_pooled  # type: ignore[import-not-found]
        run_tests_pooled.execute_pooled_work(
            sys.modules[__name__], files, args, pytest_passthrough, repo_root, record_result,
        )
        return
    with slots.executor(args.jobs) as pool:
        timeout_durations = _load_durations(repo_root)
        futures: list[Future] = []
        for file in _longest_first(files, timeout_durations, repo_root):
            timeout = _effective_file_timeout(file, repo_root, args.file_timeout, timeout_durations)
            for unit_args in _file_units(file, args.split_over, pytest_passthrough, repo_root):
                t0 = time.monotonic()
                fut = pool.submit(_run_one_file, file, unit_args, repo_root, timeout, args.file_retries,
                                  args.idle_timeout)
                fut.add_done_callback(slots.unless_stopped(lambda f, file=file, t0=t0: on_done(file, t0, f)))
                futures.append(fut)
        for fut in futures:
            fut.result() if fut.exception() is None else None


def _file_units(file: Path, split_over: float, pytest_passthrough: list[str], repo_root: Path) -> list[list[str]]:
    """The pytest args of each process *file* runs in: one, or one per ``-k`` chunk.

    --split-over splits a file whose committed slice weight exceeds it
    (scripts/run_tests/split.py). A caller's own ``-k`` wins: the file runs whole.
    """
    if split_over <= 0 or any(t == "-k" or t.startswith("-k") for t in pytest_passthrough):
        return [pytest_passthrough]
    weight = _load_slice_weights(repo_root).get(PurePath(_format_file(file, repo_root)).as_posix(), 0.0)
    chunks = plan_chunks(file.read_text(encoding="utf-8-sig"), weight, split_over)
    if chunks:
        print(f"note: {_format_file(file, repo_root)} (weight {weight:.0f}s) runs as "
              f"{len(chunks)} parallel chunks: " + "; ".join(c.label for c in chunks), flush=True)
    return [pytest_passthrough + ["-k", c.keyword] for c in chunks] or [pytest_passthrough]


def _apply_slice_if_requested(files: list[Path], slice_index: int | None, slice_count: int, repo_root: Path, test_counts: dict[Path, int]) -> tuple[list[Path], dict[Path, int], int]:
    if slice_index is not None:
        durations = _load_durations(repo_root)
        files = _slice_files(files, slice_index, slice_count, durations, repo_root)
        test_counts = {f: test_counts[f] for f in files if f in test_counts}
    return files, test_counts, sum(test_counts.values())


_TEST_ENV_LEASE = None


def _prepare_process() -> None:
    """Make stdio glyph-safe and lease this run's shared test environment.

    Test environments are shared across checkouts and reclaimed when unused, so the
    run holds a lease on its own for its whole lifetime. A runner copied outside a
    checkout (its own tests) has no pm to lease with.
    """
    global _TEST_ENV_LEASE
    _make_stdio_glyph_safe()
    slots.open_for_run()
    try:
        from pm.operations import hold_generation
        _TEST_ENV_LEASE = hold_generation(Path(sys.prefix))
    except ImportError:
        pass
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def main() -> int:
    _prepare_process()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        help=(
            "Parallel worker count CEILING (default: $HERMES_TEST_WORKERS, "
            "else effective_cpus on CI, <=8 locally). Clamped to max(2, effective_cpus) — "
            "where effective_cpus comes from the cgroup CPU quota, not the "
            "host core count — unless HERMES_TEST_WORKERS_FORCE=1. Locally also "
            "bounded by the shared worker-slot pool."
        ),
    )
    parser.add_argument(
        "--paths",
        default=os.environ.get("HERMES_TEST_PATHS", ":".join(_DEFAULT_ROOTS)),
        help=(
            "Colon-separated discovery roots (default: 'tests'). On "
            "Windows, ';' also separates and drive letters (C:\\...) are "
            "kept intact."
        ),
    )
    parser.add_argument(
        "--include-integration",
        action="store_true",
        help="Don't skip integration/ e2e/ during discovery",
    )
    parser.add_argument(
        "--file-timeout",
        type=float,
        default=None,
        help=(
            "Absolute per-file wall-clock backstop in seconds (a file that keeps "
            "progressing past this is still killed). Hangs are caught much earlier "
            "by --idle-timeout. On timeout the pytest subprocess and its full "
            "process tree are SIGKILL'd, then the file is retried once in "
            "isolation after the pool drains. "
            f"Default: {_DEFAULT_FILE_TIMEOUT_SECONDS}s ({round(_DEFAULT_FILE_TIMEOUT_SECONDS/60)} min) "
            "scaled by workers/effective_cpus (never below it); an explicit "
            "value or env HERMES_TEST_FILE_TIMEOUT is used verbatim."
        ),
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=float(
            os.environ.get("CI_TEST_IDLE_TIMEOUT", _DEFAULT_IDLE_TIMEOUT_SECONDS)
        ),
        help=(
            "Hang detector: SIGKILL a file's pytest tree when no test progress "
            "line has been printed for this many seconds. A slow file that keeps "
            f"passing tests is never killed by this. Default: {_DEFAULT_IDLE_TIMEOUT_SECONDS:.0f}s, "
            "env: CI_TEST_IDLE_TIMEOUT."
        ),
    )
    parser.add_argument(
        "--file-retries",
        type=int,
        default=int(
            os.environ.get("HERMES_TEST_FILE_RETRIES", _DEFAULT_FILE_RETRIES)
        ),
        help=(
            "Re-run a failing test FILE this many times in a fresh subprocess "
            "before declaring it failed. A pass-on-retry counts as passed but "
            "is reported as FLAKY in the summary. 0 disables. "
            f"Default: {_DEFAULT_FILE_RETRIES}, env: HERMES_TEST_FILE_RETRIES."
        ),
    )
    parser.add_argument(
        "--slice",
        metavar="I/N",
        help=(
            "Run only slice I of N (e.g. --slice 1/4). "
            f"Files are distributed across slices by the committed {_SLICE_WEIGHTS_FILE} "
            "so each slice takes roughly equal wall time; every slice job "
            "computes the same partition from the checkout alone. "
            "Env: HERMES_TEST_SLICE (format: I/N)."
        ),
    )
    parser.add_argument(
        "--full-slices",
        metavar="N",
        type=int,
        default=None,
        help=(
            "Slice count for the full suite. Used by --generate-slices when an "
            "impact set holds only dedicated-lane files (*_ptb.py) and the "
            "full suite is sliced instead; defaults to --generate-slices."
        ),
    )
    parser.add_argument(
        "--generate-slices",
        metavar="N",
        type=int,
        help=(
            "Discover test files, distribute them across N slices using "
            "LPT on cached durations, and print a JSON matrix to stdout "
            "then exit (no tests run). The JSON has the shape "
            "'{\"slices\": [{\"index\": 1, \"files\": [\"tests/foo.py\", ...]}, ...]}' "
            "so the CI generate job can feed it directly into a matrix."
        ),
    )
    parser.add_argument(
        "--write-slice-weights",
        metavar="LOG",
        nargs="+",
        help=(
            f"Regenerate {_SLICE_WEIGHTS_FILE} (what --slice partitions by) "
            "from the per-file progress lines of full runs: the log of each Linux "
            "slice job of three green main pushes, saved one job at a time "
            "(gh run view <run-id> --job <job-id> --log), then exit (no tests run)."
        ),
    )
    parser.add_argument(
        "--files",
        metavar="LIST",
        help=(
            "Explicit colon-separated list of test files to run (on "
            "Windows, ';' also separates and drive letters are kept "
            "intact). Bypasses discovery entirely — used by CI matrix "
            "jobs that receive their file list from the generate job. "
            "A whole-suite list (~210 KB) exceeds the kernel's "
            "per-argument cap (MAX_ARG_STRLEN, 128 KiB) and dies with "
            "E2BIG before this script starts — pass it via --files-from."
        ),
    )
    parser.add_argument(
        "--files-from",
        metavar="PATH",
        help=(
            "Read the explicit list of test files from PATH (one per "
            "line, blank lines ignored), or from stdin when PATH is '-'. "
            "File-backed counterpart of --files for lists that exceed "
            "the per-argv-element cap; mutually exclusive with --files."
        ),
    )
    parser.add_argument(
        "--self-hosted-slots",
        metavar="K",
        default=None,
        help=(
            "Number of matrix slices to stamp with --self-hosted-labels; "
            "slices past K spill onto GitHub-hosted runners. Empty or "
            "unset means no cap (every slice self-hosted). "
            "Env/CI source: vars.CI_SELF_HOSTED_SLOTS."
        ),
    )
    parser.add_argument(
        "--self-hosted-last-n", default=None, metavar="N",
        help="Hosted first; last N trusted slices use universal-ci. Empty keeps legacy; 0 disables.",
    )
    parser.add_argument(
        "--pr-own-slices", default=None, metavar="N",
        help="Same-repo pull_request: last N slices use universal-ci. Empty or 0 disables.",
    )
    parser.add_argument(
        "--pr-own-hosts", default=None, metavar="LABELS",
        help="Comma-separated runner labels the --pr-own-slices slices ask for, in turn. Empty disables.",
    )
    parser.add_argument(
        "--free-slots", default=None, metavar="JSON",
        help='Published {"at": epoch, "free": n}; caps --pr-own-slices. Empty = no cap, stale = 0.',
    )
    parser.add_argument(
        "--arm-hosted-slices",
        metavar="N",
        default=None,
        help="Route the N lightest non-core slices to ubuntu-24.04-arm (default 0).",
    )
    parser.add_argument(
        "--x64-hosted-min",
        metavar="M",
        default=None,
        help=(
            "Arm-first routing: with --arm-hosted-slices > 0, move every "
            "GitHub-hosted non-core slice to ubuntu-24.04-arm except M, which "
            "stay x64 as canaries. Unset/invalid keeps the lightest-N trial. "
            "Env/CI source: vars.CI_X64_HOSTED_MIN (workflow default 2)."
        ),
    )
    parser.add_argument(
        "--blacksmith-slices",
        metavar="N",
        default=None,
        help=(
            "Paid overflow rung: move the last N GitHub-hosted slices to "
            "Blacksmith (same arch). Only for --event push/merge_group, or "
            "pull_request with --same-repo true. Env/CI source: "
            "vars.CI_BLACKSMITH_SLICES (written by ci-placement.py)."
        ),
    )
    parser.add_argument(
        "--event",
        default=None,
        help="github.event_name, for the Blacksmith trust guard.",
    )
    parser.add_argument(
        "--same-repo",
        default=None,
        help="'true' when a pull_request head is in this repository (not a fork).",
    )
    parser.add_argument(
        "--ref",
        default=None,
        help="github.ref; --self-hosted-last-n routes only on push to refs/heads/main.",
    )
    parser.add_argument(
        "--self-hosted-labels",
        metavar="JSON",
        default=_HOSTED_RUNNER_LABELS,
        help=(
            "JSON array of runner labels for the self-hosted slices, e.g. "
            '\'["self-hosted","universal-ci"]\'. Empty or unset falls back to '
            f"{_HOSTED_RUNNER_LABELS} so every slice is GitHub-hosted. "
            "Env/CI source: vars.CI_RUNNER_LABELS."
        ),
    )
    parser.add_argument(
        "--changed-files-scope",
        action="store_true",
        help=(
            "Read newline-separated changed paths from stdin, print either "
            "'plugin:<name>' or fail-open 'full', then exit."
        ),
    )
    parser.add_argument(
        "--test-scope",
        default="full",
        help=(
            "CI slice scope from --changed-files-scope. A valid isolated "
            "'plugin:<name>' scope emits one plugin slice plus one core-smoke "
            "slice; anything else fails open to the full matrix."
        ),
    )
    parser.add_argument(
        "--junit-dir",
        default=None,
        help=(
            "Write one junit XML per test file (its FINAL attempt) into this "
            "directory. Used by the CI flake-quarantine verdict."
        ),
    )
    parser.add_argument(
        "--result-file",
        default=None,
        help=(
            "Write a JSON manifest (runner exit code, no-op verdicts, every "
            "file's exit code / timeout / junit name) to this path."
        ),
    )
    parser.add_argument(
        "--min-tests",
        metavar="N",
        type=int,
        default=None,
        help=(
            "No-op floor: fail the whole run RED if fewer than N tests were "
            "actually executed (passed+failed). OFF by default. Opt-in per "
            "invocation for a suite whose expected count the operator knows — "
            "catches a whole directory silently vanishing from discovery."
        ),
    )
    parser.add_argument(
        "--strict-noop",
        dest="strict_noop",
        action="store_true",
        default=False,
        help=(
            "OPT-IN: hard RED on an EXPLICITLY-requested test file that executed "
            "0 tests (--files entries / positional .py files). OFF by default "
            "because a full suite run legitimately lists many files that filter to "
            "zero in a given lane (marker-filtered integration tests, platform "
            "importorskips, module skipif). Whole-suite-zero is ALWAYS a hard RED "
            "regardless of this flag (the load-bearing 'green because it didn't "
            "run' guard); skip-storm/testless ⚠ surfacing is also unconditional. "
            "Turn this on for a targeted run where every named file MUST have run."
        ),
    )
    parser.add_argument(
        "--no-strict-noop",
        dest="strict_noop",
        action="store_false",
        help="Explicit off (already the default); kept for back-compat.",
    )
    parser.add_argument("--require-paths", action="store_true", help="Refuse to run with no test path (`just test`).")
    _add_pooled_arguments(parser)
    _add_run_shape_arguments(parser)
    parser.add_argument("paths_positional", nargs="*", metavar="PATH", help="Restrict discovery to these paths (directories or .py files); '--' forwards trailing flags to pytest.")
    # Split argv into "our flags + positional paths" vs "pytest passthrough".
    #
    # Two ways to pass args through to the per-file pytest invocation:
    #   1. Explicit ``--`` separator: everything after it goes to pytest.
    #   2. Bare pytest flags anywhere before ``--``: any token starting with
    #      ``-`` that isn't one of OUR options is routed to pytest, so a bare
    #      ``-q`` / ``-v`` / ``-x`` / ``--tb=long`` / ``-k expr`` "just works"
    #      without the developer remembering the ``--``. This matches the
    #      docstring's promise and pytest muscle-memory.
    #
    # The subtlety bare-flag routing must handle: value-taking pytest flags
    # given in space-separated form (``-k expr``, ``-m mark``, ``-p plugin``,
    # ``-o name=val``). Naively, ``expr`` would look like a positional path and
    # clobber discovery. We peel the following token along with such flags so
    # it never reaches our positional ``paths``. ``=``-joined forms
    # (``-k=expr``, ``--tb=long``) are self-contained and need no lookahead.
    OUR_FLAGS = {
        "-h", "--help", "-j", "--jobs", "--paths", "--include-integration",
        "--file-timeout", "--idle-timeout", "--file-retries", "--slice", "--generate-slices", "--full-slices",
        "--write-slice-weights", "--files", "--files-from", "--fail-on-skip", "--require-paths", "--pooled",
        "--no-pooled", "--split-over", "--batch-size", "--shuffle", "--strict-pooled",
        "--changed-files-scope", "--test-scope",
        "--self-hosted-slots", "--self-hosted-labels", "--self-hosted-last-n", "--pr-own-slices",
        "--pr-own-hosts", "--free-slots", "--arm-hosted-slices",
        "--x64-hosted-min", "--blacksmith-slices", "--event", "--same-repo", "--ref",
        "--min-tests", "--strict-noop", "--no-strict-noop",
        "--junit-dir", "--result-file",
    }
    # pytest short flags that consume the NEXT token as their value.
    PYTEST_VALUE_FLAGS = {"-k", "-m", "-p", "-o", "-c", "-r", "-W"}

    def _is_our_flag(tok: str) -> bool:
        # Match exact (``-j``, ``--paths``), ``=``-joined (``--paths=x``),
        # and attached short-value (``-j4``) forms of our own options.
        if tok in OUR_FLAGS:
            return True
        head = tok.split("=", 1)[0]
        if head in OUR_FLAGS:
            return True
        # Attached short value, e.g. ``-j4`` → ``-j``.
        if len(tok) > 2 and tok[:2] in OUR_FLAGS and not tok[1] == "-":
            return True
        return False

    argv = sys.argv[1:]
    # argparse treats a bare "-" as a positional, so "--files-from -"
    # would die with "expected one argument" before our code ever runs.
    # Normalize to the "="-joined form, which argparse accepts.
    if "--files-from" in argv:
        i = argv.index("--files-from")
        if i + 1 < len(argv) and argv[i + 1] == "-":
            argv[i : i + 2] = ["--files-from=-"]
    if "--" in argv:
        sep = argv.index("--")
        before, explicit_passthrough = argv[:sep], argv[sep + 1 :]
    else:
        before, explicit_passthrough = argv, []

    our_args: list[str] = []
    bare_passthrough: list[str] = []
    i = 0
    while i < len(before):
        tok = before[i]
        if tok.startswith("-") and not _is_our_flag(tok):
            bare_passthrough.append(tok)
            # Pull the value token for space-separated value flags.
            if tok in PYTEST_VALUE_FLAGS and i + 1 < len(before):
                bare_passthrough.append(before[i + 1])
                i += 2
                continue
        else:
            our_args.append(tok)
        i += 1

    args = parser.parse_args(our_args)
    if args.write_slice_weights:
        return _write_slice_weights(args.write_slice_weights, Path(__file__).resolve().parent.parent)
    global _JUNIT_DIR
    if args.junit_dir:
        _JUNIT_DIR = Path(args.junit_dir).resolve()
        _JUNIT_DIR.mkdir(parents=True, exist_ok=True)
        if args.pooled or args.split_over > 0:
            # One junit per file is what the flake-quarantine verdict reads. A pooled
            # batch writes none, and the -k chunks of a split file overwrite each other's.
            print("note: --junit-dir runs every file whole in its own process "
                  "(--pooled and --split-over ignored)", file=sys.stderr, flush=True)
            args.pooled, args.split_over = False, 0.0

    # ── Worker sizing: the CPU QUOTA is the ceiling, not the host core count ─
    # An explicit -j (or $HERMES_TEST_WORKERS) is a REQUEST that can only lower
    # the count. CI pins 12, which is right on a 4-vCPU hosted runner and 6x
    # oversubscribed inside a --cpus=2 self-hosted container; the resulting CFS
    # throttling was ejecting merge-queue entries on wall-clock and sqlite
    # busy-timeout flakes. HERMES_TEST_WORKERS_FORCE=1 restores the old
    # take-the-number-literally behaviour for deliberate experiments.
    _requested = args.jobs
    if _requested is None:
        _env_workers = os.environ.get("HERMES_TEST_WORKERS")
        if _env_workers:
            try:
                _requested = int(_env_workers)
            except ValueError:
                print(
                    f"warning: ignoring non-integer HERMES_TEST_WORKERS={_env_workers!r}",
                    file=sys.stderr,
                    flush=True,
                )
    _effective_cpus, _cpu_source = effective_cpu_count()
    args.jobs = resolve_worker_count(
        _requested,
        _effective_cpus,
        force=os.environ.get("HERMES_TEST_WORKERS_FORCE") == "1",
    )
    if _requested is None:
        args.jobs = min(args.jobs, _default_workers())  # at most 8 on a shared local machine
    if args.file_timeout is None:
        _env_timeout = os.environ.get("HERMES_TEST_FILE_TIMEOUT")
        args.file_timeout = (
            float(_env_timeout) if _env_timeout
            else scaled_file_timeout(
                _DEFAULT_FILE_TIMEOUT_SECONDS, args.jobs, _effective_cpus
            )
        )
    print(
        format_worker_sizing_log(
            workers=args.jobs,
            effective_cpus=_effective_cpus,
            requested=_requested,
            source=_cpu_source,
        ) + f" file_timeout={args.file_timeout:.0f}s",
        # stderr, not stdout: `--generate-slices` stdout is captured verbatim
        # by CI (`MATRIX=$(...)` → `fromJSON`), so any extra stdout line kills
        # the generate job. stderr still shows in the job log.
        file=sys.stderr,
        flush=True,
    )

    # Bare tokens are validated against pytest's option set so a typo fails
    # here with usage instead of once per discovered file. Anything after a
    # literal ``--`` is the caller's explicit choice and is forwarded as-is.
    if bare_passthrough:
        flag_error = _pytest_flag_error(bare_passthrough)
        if flag_error:
            parser.error(flag_error)

    # ── Node-id selectors → file + ``-k`` filter ────────────────────────────
    # This runner is FILE-granular: it spawns one ``pytest <file>`` per test
    # file. A pytest node id (``tests/foo.py::TestBar::test_baz``) is not an
    # existing path, so discovery silently dropped it and the run exited with
    # "No test files to run" — the selector looked accepted but nothing ran.
    # Translate instead: run the FILE and narrow with ``-k`` on the last
    # segment, which is what the caller meant.
    node_id_selectors: list[tuple[str, str]] = []
    if args.paths_positional:
        translated: list[str] = []
        for raw in args.paths_positional:
            if "::" not in raw:
                translated.append(raw)
                continue
            file_part, _, selector = raw.partition("::")
            leaf = selector.rsplit("::", 1)[-1]
            # Strip a parametrized id (``test_x[case]``) down to the function
            # name; ``-k`` matches substrings, and brackets are -k syntax.
            leaf = leaf.split("[", 1)[0]
            node_id_selectors.append((raw, leaf))
            translated.append(file_part)
        if node_id_selectors:
            args.paths_positional = translated
            keys = [leaf for _, leaf in node_id_selectors]
            expr = " or ".join(dict.fromkeys(keys))
            for raw, leaf in node_id_selectors:
                print(
                    f"note: '{raw}' is a pytest node id; this runner is "
                    f"file-granular. Running the file with -k {leaf!r}.",
                    file=sys.stderr,
                )
            # Only inject -k when the caller didn't pass one themselves; their
            # explicit filter wins over our inferred one.
            if not any(
                t == "-k" or t.startswith("-k=") or (t.startswith("-k") and len(t) > 2)
                for t in bare_passthrough + explicit_passthrough
            ):
                bare_passthrough = bare_passthrough + ["-k", expr]

    # Bare flags run before any explicit ``--`` passthrough so ordering is
    # intuitive (``run_tests.sh tests/foo.py -q -- --tb=long`` → ``-q --tb=long``).
    pytest_passthrough = bare_passthrough + explicit_passthrough

    # Parse --slice (or HERMES_TEST_SLICE) early so we can exit on bad input
    # before doing any expensive discovery.
    slice_index, slice_count = _parse_slice(args.slice or os.environ.get("HERMES_TEST_SLICE"))
    # Read once, here: test processes inherit this env, and a runner they start (the
    # runner's own probe tests) must run its whole file set, not "its" slice of it.
    os.environ.pop("HERMES_TEST_SLICE", None)

    repo_root = Path(__file__).resolve().parent.parent

    if args.changed_files_scope:
        print(_plugin_scope_from_changes(sys.stdin.read().splitlines()))
        return 0

    self_hosted_labels = _resolve_self_hosted_labels(args.self_hosted_labels)
    self_hosted_slots = _resolve_self_hosted_slots(args.self_hosted_slots)

    if args.generate_slices is not None and args.test_scope != "full":
        scoped_matrix = _scoped_plugin_matrix(
            args.test_scope, repo_root, self_hosted_slots, self_hosted_labels
        )
        if scoped_matrix is not None:
            _route_arm_slices(
                scoped_matrix, args.arm_hosted_slices, repo_root, args.x64_hosted_min
            )
            _route_blacksmith_slices(
                scoped_matrix, args.blacksmith_slices, args.event, args.same_repo
            )
            _route_self_hosted_last_n(
                scoped_matrix, args.self_hosted_last_n, args.event, args.same_repo, args.ref
            )
            _route_pr_own_slices(
                scoped_matrix, args.pr_own_slices, args.pr_own_hosts, args.free_slots, args.event, args.same_repo
            )
            print(
                f"Test scope: {args.test_scope} + core smoke"
                f" ({len(scoped_matrix['slice'])} slices)",
                file=sys.stderr,
            )
            print(json.dumps(scoped_matrix))
            return 0
        print(
            f"Test scope {args.test_scope!r} is invalid or incomplete; failing open to full",
            file=sys.stderr,
        )

    files, roots, explicit_files = _select_files(args, pytest_passthrough, repo_root)

    if not files:
        print("No test files to run", file=sys.stderr)
        return 1

    # --generate-slices: compute LPT distribution and emit JSON, then exit.
    if args.generate_slices is not None:
        _print_slice_matrix(files, args, repo_root, self_hosted_slots, self_hosted_labels)
        return 0

    # Count individual tests per file and apply slicing if requested.
    test_counts = _approximately_count_tests(files, repo_root)
    files, test_counts, approx_total_tests = _apply_slice_if_requested(
        files, slice_index, slice_count, repo_root, test_counts,
    )

    if roots:
        roots_str = [str(r.relative_to(repo_root)) if r.is_relative_to(repo_root) else str(r) for r in roots]
        print(
            f"Discovered {len(files)} test files (~{approx_total_tests} tests) under "
            f"{roots_str}; running with -j {args.jobs}",
            flush=True,
        )
    else:
        print(
            f"Running {len(files)} test files (~{approx_total_tests} tests) "
            f"with -j {args.jobs}",
            flush=True,
        )

    # Capture and print on completion (out-of-order is fine — keeps the
    # terminal clean rather than interleaving N parallel pytest outputs).
    failures: list[tuple[Path, str, dict[str, int]]] = []
    file_times: list[tuple[Path, float]] = []  # (file, subprocess_wall) for distribution
    # Per-file summary for EVERY completed file (not just failures), so the
    # aggregate no-op gate can see exit-5→0-coerced zero-collect files that
    # never enter `failures`. Without this the silent no-op is invisible.
    all_summaries: list[tuple[Path, dict[str, int]]] = []
    # Final exit code per file for the --result-file manifest (-1 = the
    # runner itself crashed on this file: no junit, gating).
    file_rcs: dict[Path, int] = {}
    started = time.monotonic()
    files_done = 0
    tests_done = 0
    pass_count = 0
    fail_count = 0
    tests_passed = 0
    tests_failed = 0
    tests_skipped = 0
    skipped_files: list[tuple[Path, int]] = []
    # pytest setup/teardown ERRORs ("41 passed, 7 errors"). Not failures, but
    # they make pytest exit non-zero, so the Summary line must name them or it
    # reads "0 failed" under an exit code of 1.
    tests_errored = 0
    # Every collected outcome, not just pass/fail: a legitimately all-skipped
    # (platform-gated) file reports "2 skipped" and must NOT trip the
    # nothing-ran guard, whereas a file that died before collection reports
    # nothing at all and must.
    tests_collected = 0
    files_crashed = 0
    lock = threading.Lock()

    def _record_result(
        fpath: Path,
        rc: int,
        output: str,
        summary: dict[str, int],
        subproc_wall: float,
        dur: float | None = None,
    ) -> None:
        nonlocal files_done, tests_done, pass_count, fail_count, tests_passed, tests_failed, tests_skipped
        nonlocal tests_collected, files_crashed, tests_errored
        with lock:
            files_done += 1
            tests_done += test_counts.get(fpath, 0)
            tests_passed += summary.get("passed", 0)
            tests_failed += summary.get("failed", 0)
            tests_skipped += summary.get("skipped", 0)
            if summary.get("skipped", 0):
                skipped_files.append((fpath, summary["skipped"]))
            tests_errored += summary.get("errors", 0)
            files_crashed += summary.get("crashed", 0)
            tests_collected += sum(
                summary.get(k, 0)
                for k in ("passed", "failed", "skipped", "errors", "xfailed", "xpassed")
            )
            file_times.append((fpath, subproc_wall))
            all_summaries.append((fpath, summary))
            file_rcs[fpath] = file_rcs.get(fpath, 0) or rc
            if rc == 0:
                pass_count += 1
            else:
                fail_count += 1
                failures.append((fpath, output, summary))
            _print_progress(
                tests_done, approx_total_tests, fpath, rc,
                subproc_wall if dur is None else dur,
                repo_root, tests_passed, tests_failed,
                test_counts,
                file_summary=summary,
                subproc_wall=subproc_wall,
            )
            if rc != 0:
                _print_inline_failure(fpath, output, repo_root, pytest_passthrough)

    def _on_done(file: Path, started_at: float, fut: Future[tuple[Path, int, str, dict[str, int], float]]) -> None:
        try:
            fpath, rc, output, summary, subproc_wall = fut.result()
        except Exception as exc:  # health: allow BLE001 -- worker boundary records the exception as a test failure
            _record_result(file, -1, f"runner crashed: {exc!r}", {"crashed": 1}, 0.0, time.monotonic() - started_at)
            return
        _record_result(fpath, rc, output, summary, subproc_wall, time.monotonic() - started_at)

    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    _sweep_killed_run_roots(_runner_scratch_root())
    _dispatch_suite_work(files, args, pytest_passthrough, repo_root, _record_result, _on_done)

    # ── Isolated retry of timed-out files ───────────────────────────────
    # A file killed at the per-file wall while N workers shared the box may be
    # slow, not hung. Re-run each one ONCE, alone, now that the pool has
    # drained. Pass => counted as passed and reported as SLOW (fix it); a file
    # that times out alone too stays failed. --file-retries 0 disables this.
    slow_rescued: list[tuple[Path, float, float]] = []
    if args.file_retries > 0:
        for entry in [e for e in failures if e[2].get("timed_out")]:
            fpath, old_output, old_summary = entry
            print(
                f"↻ {_format_file(fpath, repo_root)} timed out under load; "
                "retried in isolation",
                flush=True,
            )
            with slots.worker_slot(os.getcwd()):
                _f, rc2, out2, summ2, wall2 = _run_one_file_once(
                    fpath, pytest_passthrough, repo_root, args.file_timeout,
                    args.idle_timeout,
                )
            idx = next(i for i, (f, s) in enumerate(all_summaries)
                       if f == fpath and s is old_summary)
            all_summaries[idx] = (fpath, summ2)
            tests_passed += summ2.get("passed", 0) - old_summary.get("passed", 0)
            tests_failed += summ2.get("failed", 0) - old_summary.get("failed", 0)
            tests_skipped += summ2.get("skipped", 0) - old_summary.get("skipped", 0)
            if summ2.get("skipped", 0):
                skipped_files.append((fpath, summ2["skipped"]))
            tests_errored += summ2.get("errors", 0) - old_summary.get("errors", 0)
            files_crashed += summ2.get("crashed", 0) - old_summary.get("crashed", 0)
            tests_collected += sum(
                summ2.get(k, 0) - old_summary.get(k, 0)
                for k in ("passed", "failed", "skipped", "errors", "xfailed", "xpassed")
            )
            failures.remove(entry)
            if rc2 == 0:
                fail_count -= 1
                pass_count += 1
                slow_rescued.append((fpath, float(old_summary.get("timeout_secs", 0)), wall2))
            else:
                failures.append((fpath, f"{old_output}\n--- isolated retry ---\n{out2}", summ2))

    elapsed = time.monotonic() - started
    print()
    pct = min(100, (tests_done / approx_total_tests * 100)) if approx_total_tests else 0
    # A file killed at the per-file wall ceiling contributes 0 passed / 0
    # failed (a SIGKILL'd pytest prints no counts line), so a run whose ONLY
    # problem is a hang used to read "0 failed" on a red job. Name it here.
    n_timed_out = sum(1 for _f, s in all_summaries if s.get("timed_out"))
    notes = _summary_notes(failures, len(files), tests_errored, files_crashed, tests_skipped, n_timed_out)
    print(f"=== Summary: {len(files)} files, {tests_passed} tests passed, {tests_failed} failed{notes} ({pct:.0f}% complete) in {elapsed:.1f}s ({args.jobs} workers) ===")

    # Host-OS gating note: tests marked for another OS were skipped by the
    # conftest hook, not run. Say so explicitly — a green local run on Linux
    # proves nothing about the platforms("windows") tests, and the reader
    # should know where they DO run rather than misreading skips as coverage.
    off_host = _off_host_marker_files(files)
    if off_host:
        print()
        for spec, n in sorted(off_host.items()):
            lanes = ", ".join(_LANES[lane] for lane in sorted(spec_hosts(spec)))
            print(
                f"  note: platforms({spec!r}) tests (in {n} file{'s' if n != 1 else ''}) were "
                f"SKIPPED on this host ({sys.platform}); they run on {lanes}."
            )

    # Zero tests collected across the WHOLE run is NOT a pass. Per-file rc=5
    # is deliberately tolerated above (platform-gated files), but if NOTHING
    # ran anywhere the invocation itself was broken — a venv without pytest, a
    # -k/-m filter that matched nothing, or collection erroring everywhere.
    # The summary line above reads green at a glance ("0 failed ... 100%
    # complete"), which has been misread as a successful verification, so say
    # it plainly AND fail the exit code.
    no_tests_ran_at_all = bool(files) and tests_collected == 0 and not files_crashed
    if no_tests_ran_at_all and n_timed_out:
        # A file killed at the per-file ceiling contributes no counts, so
        # "0 collected" is an artifact of the kill, not a measurement. Say
        # that instead of claiming the invocation collected nothing.
        print()
        print(
            f"=== ✗ NO TEST COUNTS — {n_timed_out} file(s) were KILLED at the "
            "per-file timeout before printing a summary. Collection counts are "
            "UNKNOWN, not zero. See the TIMED OUT verdict below. ==="
        )
    elif no_tests_ran_at_all:
        print()
        print(
            "=== ✗ NO TESTS RAN — 0 collected across "
            f"{len(files)} file{'s' if len(files) != 1 else ''}. "
            "This is NOT a pass. ==="
        )
        print(
            "  Common causes: the selected venv has no pytest; a -k/-m filter "
            "matched nothing; or collection errored in every file."
        )
        print("  Check the per-file output above for the real error.")

    # Flaky files: failed once, passed on the automatic retry. Green, but
    # loudly reported so they get fixed instead of silently re-flaking.
    if _FLAKY_RESULTS:
        print()
        print(f"=== ⚠ {len(_FLAKY_RESULTS)} FLAKY file{'s' if len(_FLAKY_RESULTS) != 1 else ''} (failed once, passed on retry — fix these) ===")
        for f, output in _FLAKY_RESULTS:
            print(f"  {_format_file(f, repo_root)}")
            print(output.rstrip())

    if slow_rescued:
        print()
        print(f"=== ⚠ {len(slow_rescued)} SLOW file{'s' if len(slow_rescued) != 1 else ''} "
              "(timed out under load, passed when retried in isolation — make them faster) ===")
        for f, ceiling, wall in slow_rescued:
            print(f"  {_format_file(f, repo_root)}  killed at {ceiling:.0f}s in the pool, "
                  f"{wall:.1f}s alone")

    # Save durations for future runs (LPT slicing and the per-file timeout
    # scaler, see _effective_file_timeout). _save_durations merges with any
    # existing cache so entries from previous runs aren't lost.
    clean_times = _clean_pass_durations(
        file_times, failures, _FLAKY_RESULTS,
    )
    if clean_times:
        _save_durations(clean_times, repo_root)
        print(f"  Durations cached to {_DURATIONS_FILE} ({len(clean_times)} files)")

    # Per-file time distribution (throwaway diagnostic — shows how
    # subprocess time is distributed so we can see if startup dominates).
    if file_times:
        times = sorted([t for _, t in file_times])
        total_subproc = sum(times)
        median_t = times[len(times) // 2]
        p50 = median_t
        p90 = times[int(len(times) * 0.90)]
        p95 = times[int(len(times) * 0.95)]
        p99 = times[min(int(len(times) * 0.99), len(times) - 1)]
        max_t = times[-1]
        # How many files finish in <1s? That's roughly "just startup".
        fast = sum(1 for t in times if t < 1.0)
        fast_2s = sum(1 for t in times if t < 2.0)
        print()
        print("=== Per-file subprocess time distribution ===")
        print(f"  Files:   {len(times)}")
        print(f"  Total subprocess CPU-wall: {total_subproc:.1f}s  (runner wall: {elapsed:.1f}s, parallelism: {args.jobs}x)")
        print(f"  P50: {p50:.2f}s  P90: {p90:.2f}s  P95: {p95:.2f}s  P99: {p99:.2f}s  Max: {max_t:.2f}s")
        print(f"  <1s: {fast} files ({fast/len(times)*100:.0f}%)  <2s: {fast_2s} files ({fast_2s/len(times)*100:.0f}%)")
        # Top 10 slowest files — likely the ones dragging the run.
        slowest = sorted(file_times, key=lambda x: x[1], reverse=True)[:10]
        print("  Top 10 slowest:")
        for f, t in slowest:
            print(f"    {t:>6.2f}s  {_format_file(f, repo_root)}")

    skips_fail_the_run = bool(args.fail_on_skip) and _report_skips(skipped_files, repo_root)
    had_failures = bool(failures)
    if failures:
        _print_failure_report(failures, repo_root)

    # ── No-op guard: count EXECUTED tests, don't trust exit codes ────────────
    # This is the single aggregate-verdict site (test-gate-honesty §5). It
    # catches the silent no-op: a suite that collected 0 tests reads "green"
    # only because nothing ran. Every no-op cause (missing dep → importorskip
    # storm, marker-emptied file, fixture-nuked collection, exit-5→0 coercion)
    # funnels through "0 executed" here.
    total_executed = tests_passed + tests_failed
    noop_red = _noop_guard(
        all_summaries=all_summaries,
        total_executed=total_executed,
        explicit_files=explicit_files,
        strict_noop=args.strict_noop,
        min_tests=args.min_tests,
        repo_root=repo_root,
    )

    final_rc = 1 if (had_failures or noop_red or no_tests_ran_at_all or skips_fail_the_run) else 0
    if args.result_file:
        _write_result_file(
            Path(args.result_file), final_rc, bool(noop_red),
            bool(no_tests_ran_at_all), file_rcs, all_summaries, repo_root,
        )
    return final_rc


def _write_result_file(
    path: Path,
    runner_rc: int,
    noop_red: bool,
    no_tests_ran_at_all: bool,
    file_rcs: dict[Path, int],
    all_summaries: list[tuple[Path, dict[str, int]]],
    repo_root: Path,
) -> None:
    """Manifest the flake-quarantine verdict reads (schema 1)."""
    timed_out = {f for f, s in all_summaries if s.get("timed_out")}
    files = []
    for f, rc in sorted(file_rcs.items(), key=lambda kv: str(kv[0])):
        junit = _junit_path(f, repo_root)
        files.append({
            "path": _format_file(f, repo_root),
            "rc": rc,
            "timed_out": f in timed_out,
            "junit": junit.name if junit is not None and junit.is_file() else None,
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": 1,
        "runner_rc": runner_rc,
        "noop_red": noop_red,
        "no_tests_ran_at_all": no_tests_ran_at_all,
        "files": files,
    }, indent=1, sort_keys=True), encoding="utf-8")


def _noop_guard(
    *,
    all_summaries: list[tuple[Path, dict[str, int]]],
    total_executed: int,
    explicit_files: set[Path],
    strict_noop: bool,
    min_tests: int | None,
    repo_root: Path,
) -> bool:
    """Fail LOUD when a suite collected/executed zero tests.

    Returns True if the run should be RED for a no-op reason. Prints loud
    banners for each trip. The gates, in order of severity:

      1. Whole-suite-zero (hard RED, always): total executed == 0 across the
         entire invoked set is never legitimate — the Ace-named "green because
         it didn't run" failure.
      2. Explicitly-requested 0-collect (RED under --strict-noop): a file the
         caller named specifically (--files / positional .py) that executed 0
         tests is a no-op the caller did not intend. Scoped to explicit
         requests so a default-discovery marker-filtered file stays GREEN.
      3. --min-tests N floor (opt-in): fewer than N executed → RED.

    Skip-storms (skipped>0, passed==0, failed==0) are a loud ⚠ *surfacing*,
    not a gate — a dep-missing skip-storm stays visible even where the dep is
    genuinely optional, without false-reding an optional-dep environment.
    The exception is a nodeid named in the registry's ``call_site_tests``:
    if it skipped or was not collected, the run is RED, because the D2b lint
    counts it as coverage.
    """
    def _executed(s: dict[str, int]) -> int:
        return s.get("passed", 0) + s.get("failed", 0)

    red = False

    # ── ⚠ skip-storm surfacing (unconditional, never a gate) ──────────────
    skip_storms = [
        (f, s) for f, s in all_summaries
        if (s.get("skipped", 0) > 0 and s.get("passed", 0) == 0 and s.get("failed", 0) == 0)
        or s.get("noop_skip")  # exit-5 from a module-level importorskip/skip
    ]
    if skip_storms:
        print()
        print(f"⚠  {len(skip_storms)} file{'s' if len(skip_storms) != 1 else ''} skipped every test and executed none "
              f"(importorskip fired? missing optional dep?) — surfaced, not failed:")
        for f, s in skip_storms:
            _n = s.get("skipped", 0)
            print(f"  ⚠  {_format_file(f, repo_root)}  ({_n} skipped, 0 run)")

    # ── RED: a registry call_site_tests nodeid that did not execute ───────
    # The ⚠ above is right for an optional dep, wrong for a registered
    # call-site test: the D2b lint is satisfied by its nodeid, so a skipped
    # nodeid leaves the call site with no executing test in any lane.
    unexecuted = _unexecuted_call_site_nodeids(all_summaries, repo_root)
    if unexecuted:
        print()
        n = sum(len(nodes) for _f, nodes in unexecuted)
        print(f"=== {n} nodeid(s) named in {_CALL_SITE_MANIFEST} call_site_tests did not "
              f"execute (skipped or not collected) — RED: a registered call-site test must run ===")
        for _f, nodes in unexecuted:
            for node in nodes:
                print(f"    {node}")
        red = True

    # ── ⚠ intentionally-testless files (tombstones / __main__ scripts) ────
    testless = [(f, s) for f, s in all_summaries if s.get("noop_testless")]
    if testless:
        print()
        print(f"⚠  {len(testless)} file{'s' if len(testless) != 1 else ''} in the set define no pytest tests "
              f"(empty tombstone or __main__ script) — surfaced, not failed:")
        for f, s in testless:
            print(f"  ⚠  {_format_file(f, repo_root)}  (no def test / class Test)")

    # ── Gate 1: whole-suite-zero (hard RED, always) ───────────────────────
    if total_executed == 0:
        print()
        any_timed_out = any(s.get("timed_out") for _f, s in all_summaries)
        if any_timed_out:
            # Still RED (the caller already reds on the non-zero exit), but do
            # not assert "no-op": a killed pytest executed an unknown number of
            # tests and simply never printed its counts line.
            print("=== 0 tests counted, but at least one file was KILLED at the per-file "
                  "timeout — counts are unknown, NOT zero. See the TIMED OUT verdict above. ===")
        else:
            print("=== NO TESTS EXECUTED — suite is a no-op (missing dep? bad selector? all filtered?) ===")
            print("    A run that executed 0 tests is RED, not green (test-gate-honesty §5).")
        red = True

    # ── Gate 2: explicitly-requested paths that collected 0 tests ─────────
    if explicit_files:
        # Aggregate per resolved path first: a file can appear in all_summaries
        # more than once (e.g. a skip-reported entry AND a separate exit-5→0 entry
        # under parallel/retry). It is a legit skip if ANY entry indicates a skip
        # — so fold the skip signals across all of a file's entries before gating,
        # else a duplicate no-skip entry false-REDs a file already surfaced as ⚠.
        by_path: dict = {}
        for f, s in all_summaries:
            rp = f.resolve()
            agg = by_path.setdefault(rp, {"f": f, "executed": 0, "skipped": 0,
                                          "noop_skip": False, "noop_testless": False,
                                          "noop_exit5": False, "timed_out": False})
            agg["executed"] += _executed(s)
            agg["skipped"] += s.get("skipped", 0)
            agg["noop_skip"] = agg["noop_skip"] or bool(s.get("noop_skip"))
            agg["noop_testless"] = agg["noop_testless"] or bool(s.get("noop_testless"))
            agg["noop_exit5"] = agg["noop_exit5"] or bool(s.get("noop_exit5"))
            agg["timed_out"] = agg["timed_out"] or bool(s.get("timed_out"))
        noop_explicit = [
            (agg["f"], agg) for rp, agg in by_path.items()
            # An explicit file that executed 0 tests is a caller-intent no-op —
            # EXCEPT it legitimately SKIPPED rather than silently no-op'd:
            #   (a) noop_skip: a module-level importorskip opted out (missing dep);
            #   (b) noop_testless: an empty tombstone / __main__ script with no tests;
            #   (c) skipped>0: every test skipped (module skipif / empty-parametrize /
            #       per-test pytest.skip()) — pytest ran the file, the tests opted out.
            #   (d) timed_out: killed at the per-file wall ceiling. It executed an
            #       unknown number of tests and printed no counts line; that is a
            #       HANG, reported by its own verdict above, never a no-op.
            # None is a broken request; all surface as ⚠ above, never a RED gate. A
            # file that DOES define tests, skipped none, and collected zero still REDs
            # (the real silent no-op the guard exists to catch).
            if rp in explicit_files and agg["executed"] == 0
            and not agg["noop_skip"] and not agg["noop_testless"]
            and not agg["timed_out"]
            and agg["skipped"] == 0
        ]
        if noop_explicit:
            print()
            verb = "RED" if strict_noop else "⚠ (--no-strict-noop: surfaced only)"
            print(f"=== {len(noop_explicit)} explicitly-requested file(s) collected 0 tests (no-op) — {verb} ===")
            for f, s in noop_explicit:
                tag = " [exit-5 no-op]" if s.get("noop_exit5") else ""
                print(f"    {_format_file(f, repo_root)}{tag}")
            if strict_noop:
                red = True

    # ── Gate 3: --min-tests floor (opt-in) ────────────────────────────────
    if min_tests is not None and total_executed < min_tests:
        print()
        print(f"=== EXECUTED {total_executed} tests, below --min-tests floor of {min_tests} — RED ===")
        red = True

    return red


if __name__ == "__main__":
    sys.exit(main())
