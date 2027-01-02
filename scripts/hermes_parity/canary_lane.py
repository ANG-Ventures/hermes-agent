"""Fork canary lane: run every registered fork-feature test where it really runs (t_f34a6e21, t_786d87c4).

``python -m scripts.hermes_parity canary-lane --ptb-python <venv with python-telegram-bot>/bin/python``

The test ids are the union of ``docs/sync/fork-features.json`` and every lane manifest
(``docs/sync/review/canary-lanes-*/lane-*.json``, ids marked ``existing`` included). A test that
does not execute guards nothing, so the per-item outcome is read (``canary_plugin``):

* passed / xfailed (a strict xfail executed and failed as declared) -> covered
* non-strict xfail (``strict=True`` missing, or ``pytest.xfail()``)  -> RED (same colour with the feature gone)
* failed / errored                                                  -> RED (the canary fired)
* skipped                                                           -> RED unless the skip allow list names it
* never collected (renamed / deleted / module import broke)         -> RED

A failed or errored item of a group runs ONCE more (``_rerun_reds``: the red ids of one process and nothing else, in
one fresh process, after every first run). Red again, or anything but a pass, stays RED. A pass is no RED: the item is
printed as ``canary-lane: FLAKE <id>`` and kept with both outcomes under ``flakes`` in the JSON record. An id that reads
FLAKE run after run is no flake: it fails only beside its neighbours, or the rerun is hiding a bug. Skips, uncollected
ids, crashes and ``--only-platform`` runs are never rerun.

An input that names no test is RED too: an empty or unreadable registry or lane manifest, a row without ids (a lane
manifest row may say ``not_covered`` instead), and a lane manifest that ``docs/sync/fork-canary-manifests.txt``
lists but the tree lacks, or the other way round.

Two shapes, because they catch different faults. The files of ``tests/fork_canaries`` SHARE a pytest process:
a canary can pass alone yet stay green with its feature removed once another test's leftovers do the
feature's work, and only a shared process shows that. The other ids run one process PER FILE, the
isolation ``scripts/run_tests.sh`` gives them: in one shared process those files break each other.
``--group files --part 2/6`` runs one of six parts of about equal time (``docs/sync/fork-canary-slow-files.txt``).
``--group dir --part 1/3`` does the same for the directory: each part is one shared process over a third of it, so
a canary meets the neighbours of its own part only. Without ``--part`` the whole directory is one process.

Files that need real python-telegram-bot (``*_ptb.py``, or an ``importorskip("telegram")``) run under
``--ptb-python``, because the rest of the suite needs it ABSENT (``scripts/run_tests_parallel.py``
``_DEDICATED_LANE_SUFFIXES``). Without that interpreter those ids are RED ("not run"), never dropped.

Skip allow list (``docs/sync/fork-canary-skip-allow.txt``): ``<test id> | <platform it needs> | <why>``.
The id is one test function (or one parametrized case). An entry does not excuse a skip on the operating system
it names, and one that matches no registered test is RED. ``sqlite-wal`` means a Python whose SQLite is safe for
WAL; without it Hermes runs its databases in another journal mode. Such an entry has one more field, a text of the
known assertion error (``<id> | sqlite-wal | <error text> | <why>``), and there it also excuses that one failure.
``load-dependent`` is a test that skips itself on a busy runner: no canary, and leaving the registry.

``--only-platform macos --only-platform fleet-host --home-checkout <hermes-home repo>`` is the other half of that
list: it runs exactly the entries of those platforms, under a throwaway HOME, and a skip there is RED. The Studio's
deploy gate calls it (hermes-home ``fleet/continuity-regression.sh``), so an allowed id still executes on every
deploy. ``windows`` entries execute nowhere: no fleet gateway runs on Windows.

``--changed-file-list`` / ``--changed-from`` make the lane a no-op (rc 0, ``not affected``) when a
change touches nothing the registry guards. CI does not use them: it runs the whole lane every time.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from hermes_cli.sqlite_runtime import is_sqlite_wal_reset_vulnerable

from . import forkdelta, gitops

PTB_SUFFIX = "_ptb.py"
CANARY_DIR = "tests/fork_canaries"
LANE_MANIFESTS = "docs/sync/review/canary-lanes-*/lane-*.json"
MANIFEST_LIST = "docs/sync/fork-canary-manifests.txt"
SKIP_ALLOW = "docs/sync/fork-canary-skip-allow.txt"
SLOW_FILES = "docs/sync/fork-canary-slow-files.txt"
OTHER_FILE_S = 10.0   # weight of a file SLOW_FILES does not name (measured mean of the rest: 10.4 s)
OTHER_CANARY_S = 1.4   # the same for a file of CANARY_DIR: its processes are shared, so a file costs its tests only
TAIL_CHARS = 2000     # of pytest's output, shown for a process that left no report
LANE_INPUTS = ("docs/sync/fork-features.json", "docs/sync/review/canary-lanes-", MANIFEST_LIST, SKIP_ALLOW,
               CANARY_DIR + "/", "scripts/hermes_parity/")
REMEDY_MISSING = "repoint the nodeid at its successor, or drop it and record a coverage_gap"
REMEDY_SKIPPED = f"a skipped test guards nothing: make it run here, or give it a reasoned line in {SKIP_ALLOW}"
_IMPORTORSKIP_PTB = re.compile(r"""importorskip\(\s*["']telegram["']""")
# The clean environment scripts/run_tests.sh gives every test file. An inherited PYTEST_ADDOPTS would deselect
# canaries; setup-pm's HERMES_RUNTIME_DIR makes cron scripts look for a store install this checkout does not have.
# STUDIO_PYTEST_REASON is the caller's stated reason to the Studio's pytest guard, which refuses a run without one.
_KEEP_ENV = frozenset({"PATH", "HOME", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "UV_LINK_MODE", "CI", "GITHUB_ACTIONS",
                       "STUDIO_PYTEST_REASON"})
_FIXED_ENV = {"TZ": "UTC", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONHASHSEED": "0", "PYTHONUTF8": "1"}
_OS_NAMES = {"linux": "linux", "macos": "darwin", "windows": "win32"}
FLEET_HOST, SQLITE_WAL, LOAD_DEPENDENT = "fleet-host", "sqlite-wal", "load-dependent"
PLATFORMS = (*_OS_NAMES, FLEET_HOST, SQLITE_WAL, LOAD_DEPENDENT)
# How the fleet-host tests are told where hermes-home is: variable -> path in its HEAD, or in the commit
# VENDORED.json pins (a later hermes-home merge must not redden this repo).
HOME_VARS = {"OPERATOR_CI_WAIT_PY": "scripts/lib/operator_ci_wait.py", "PR_INTENT_LIB": "scripts/lib/pr_intent.py",
             "BOOMERANG_HOME_CHECKOUT": "", "FAILURE_HOME_REPO": ""}
VENDORED = "hermes_cli/fleet_placement/VENDORED.json"
PINNED_HOME_VARS = {"PLACEMENT_CANONICAL": "placement.py", "ADMISSION_CANONICAL": "admission.py",
                    "ADMISSION_DEMAND_CANONICAL": "admission_demand.py"}
_SLOWEST = re.compile(r"^=+ slowest \d+ durations =+\n(?:\d.*\n)*", re.MULTILINE)
_TEST_LINE = re.compile(r"^\S+\.py::.*", re.MULTILINE)
_EXACT_ID = re.compile(r"[^\s*?\[\]:]+\.py::(?:\w+::)*test\w*(?:\[.*\])?")
_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


@dataclass
class LaneResult:
    executed: dict[str, str] = field(default_factory=dict)          # item -> passed|xfailed
    failures: list[str] = field(default_factory=list)               # one printed line each
    failed_ids: set[str] = field(default_factory=set)               # every red id except not_collected
    not_collected: set[str] = field(default_factory=set)
    skipped_allowed: dict[str, str] = field(default_factory=dict)   # item -> why
    failed_allowed: dict[str, str] = field(default_factory=dict)    # item -> why (sqlite-wal entries only)
    reds: dict[str, str] = field(default_factory=dict)              # item that failed or errored -> its failure line
    flakes: dict[str, dict[str, str]] = field(default_factory=dict)   # item -> its two outcomes (first, rerun)
    seen: set[str] = field(default_factory=set)                     # every item judged, whatever its outcome
    allow: dict[str, tuple[str, str, str]] = field(default_factory=dict)   # id -> (platform, why, error text)
    affected: bool = True
    reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.failures

    def fail(self, line: str, *ids: str, missing: bool = False) -> None:
        if line not in self.failures:
            self.failures.append(line)
        (self.not_collected if missing else self.failed_ids).update(ids)

    def excuse(self, item: str, sqlite: Sequence[int], *, failure: str | None = None) -> str:
        """The allow list's reason when its entry covers this outcome on this host, else ''."""
        platform, why, error = self.allow.get(item) or self.allow.get(item.split("[", 1)[0]) or ("", "", "")
        if platform == SQLITE_WAL:
            known = failure is None or error in _error(failure, limit=None)
            return why if known and is_sqlite_wal_reset_vulnerable(tuple(sqlite[:3])) else ""
        return "" if failure is not None or _OS_NAMES.get(platform) == sys.platform else why

    def skip(self, item: str, reason: str, sqlite: Sequence[int]) -> None:
        self.seen.add(item)
        why = self.excuse(item, sqlite)
        if why:
            self.skipped_allowed[item] = why
        else:
            self.fail(f"SKIPPED {item}: {reason.strip()} ({REMEDY_SKIPPED})", item)


def _data_lines(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8-sig")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def registry_nodeids(manifest: Path, result: LaneResult) -> list[str]:
    """Ids of the registry. An unreadable or empty registry, or a row without a test, is a failure."""
    try:
        features = forkdelta.load_manifest(manifest)
    except _READ_ERRORS as exc:
        result.fail(f"BAD INPUT {manifest.name}: not a readable registry: {exc!r}", manifest.name)
        return []
    if not features:
        result.fail(f"BAD INPUT {manifest.name}: no registry row", manifest.name)
    for feature in features:
        if not feature.tests:
            result.fail(f"BAD INPUT {manifest.name}: row {feature.feature!r} names no test id",
                        f"{manifest.name} row {feature.feature}")
    return [node for feature in features for node in feature.tests]


def lane_manifest_nodeids(repo: Path, result: LaneResult) -> list[str]:
    """Ids of every lane manifest. The lanes write a row's ids as strings, {"id": ...} or {"nodeid": ...}."""
    listed = set(_data_lines(repo / MANIFEST_LIST)) if (repo / MANIFEST_LIST).is_file() else set()
    if not listed:
        result.fail(f"BAD INPUT {MANIFEST_LIST}: missing or empty", MANIFEST_LIST)
    present = {path.relative_to(repo).as_posix() for path in repo.glob(LANE_MANIFESTS)}
    for name in sorted(listed - present):
        result.fail(f"BAD INPUT {name}: listed in {MANIFEST_LIST} but not in the tree", name)
    for name in sorted(present - listed):
        result.fail(f"BAD INPUT {name}: add it to {MANIFEST_LIST}, or its deletion would go unseen", name)
    out = []
    for name in sorted(present):
        try:
            rows = json.loads((repo / name).read_text(encoding="utf-8-sig"))
            ids = [e if isinstance(e, str) else e.get("id") or e["nodeid"]
                   for row in rows for e in row.get("nodeids") or ()]
            bare = [str(row.get("id")) for row in rows if not row.get("nodeids") and not row.get("not_covered")]
        except _READ_ERRORS as exc:
            result.fail(f"BAD INPUT {name}: not a readable lane manifest: {exc!r}", name)
            continue
        if not ids:
            result.fail(f"BAD INPUT {name}: no test id", name)
        for row in bare:
            result.fail(f"BAD INPUT {name}: row {row} has no test id and no not_covered reason", f"{name} row {row}")
        out += ids
    return out


def load_skip_allow(path: Path, result: LaneResult) -> dict[str, tuple[str, str, str]]:
    """Usable entries; a refused one is a failure and excuses nothing."""
    allow = {}
    for line in _data_lines(path):
        parts = [part.strip() for part in line.split(" | ", 2)]
        if len(parts) != 3 or not all(parts):
            result.fail(f"BAD INPUT {path.name}: want '<test id> | <platform> | <why>', got: {line}", parts[0])
        elif not _EXACT_ID.fullmatch(parts[0]):
            result.fail(f"BAD INPUT {path.name}: not the exact id of one test: {parts[0]}", parts[0])
        elif parts[1].lower() not in PLATFORMS:
            result.fail(f"BAD INPUT {path.name}: unknown platform {parts[1]!r} (want {' / '.join(PLATFORMS)}) "
                        f"for {parts[0]}", parts[0])
        else:
            error, bar, why = parts[2].partition(" | ") if parts[1].lower() == SQLITE_WAL else ("", " | ", parts[2])
            if not bar or not why.strip():
                result.fail(f"BAD INPUT {path.name}: want '<test id> | {SQLITE_WAL} | <error text> | <why>', got: {line}", parts[0])
            else:
                allow[parts[0]] = (parts[1].lower(), why.strip(), error.strip())
    return allow


def select_part(repo: Path, files: dict[str, list[str]], part: tuple[int, int],
                other_s: float = OTHER_FILE_S) -> dict[str, list[str]]:
    """Part k of n of the files, longest first. Only the tree decides the split, so the n jobs of a commit agree."""
    slow = {}
    if (repo / SLOW_FILES).is_file():
        for line in _data_lines(repo / SLOW_FILES):
            seconds, file = line.split(None, 1)
            slow[file] = float(seconds)
    index, count = part
    totals: list[float] = [0.0] * count
    parts: list[dict[str, list[str]]] = [{} for _ in range(count)]
    for file in sorted(files, key=lambda f: (-slow.get(f, other_s), f)):
        k = totals.index(min(totals))
        totals[k] += slow.get(file, other_s)
        parts[k][file] = files[file]
    print(f"canary-lane: part {index}/{count} runs {len(parts[index - 1])} of {len(files)} files")
    return parts[index - 1]


def select_canary_part(repo: Path, nodes: Sequence[str], part: tuple[int, int]) -> tuple[list[str], list[str]]:
    """Part k of n of the canary directory -> (the files to run, the registered ids to judge).
    An id whose file is gone stays in exactly one part, which reports it as not collected."""
    present = {path.relative_to(repo).as_posix() for pattern in ("test_*.py", "*_test.py")   # pytest's python_files
               for path in (repo / CANARY_DIR).rglob(pattern)}
    files: dict[str, list[str]] = {file: [] for file in present}
    for node in nodes:
        if node != CANARY_DIR:
            files.setdefault(node.split("::", 1)[0], []).append(node)
    mine = select_part(repo, files, part, OTHER_CANARY_S)
    return sorted(present & set(mine)), [CANARY_DIR, *(node for ids in mine.values() for node in ids)]


def needs_ptb(repo: Path, file: str) -> bool:
    path = repo / file
    return file.endswith(PTB_SUFFIX) or (
        path.is_file() and bool(_IMPORTORSKIP_PTB.search(path.read_text(encoding="utf-8-sig"))))


def registered_test_files(nodeids: Iterable[str]) -> set[str]:
    return {node.split("::", 1)[0] for node in nodeids}


def is_affected(manifest: Path, changed: Iterable[str]) -> tuple[bool, str]:
    """Does this change touch anything the registry guards? -> (affected, first reason)."""
    inputs = LaneResult()
    nodeids = [*registry_nodeids(manifest, inputs), *lane_manifest_nodeids(manifest.parents[2], inputs)]
    if inputs.failures:
        return True, inputs.failures[0]
    test_files = registered_test_files(nodeids)
    features = forkdelta.load_manifest(manifest)
    for path in sorted(set(changed)):
        if any(path == p.rstrip("/") or path.startswith(p) for p in LANE_INPUTS):
            return True, f"{path} is a lane input"
        if path in test_files:
            return True, f"{path} is a registered test file"
        if forkdelta.covered_path(path, features):
            return True, f"{path} matches a registry paths glob"
    return False, "no changed file is the registry, a canary, a registered test file, or a registered path"


def _run_file(python: str, repo: Path, nodeids: Sequence[str], timeout_s: int,
              extra_env: dict[str, str] | None = None) -> dict:
    """One pytest process for one test file's nodeids (scripts/run_tests.sh isolation shape: a single
    process over every registered file cross-contaminates module state and hung on a pool host)."""
    with tempfile.TemporaryDirectory(prefix="canary-lane-") as td:
        report = Path(td) / "report.json"
        env = {k: v for k, v in os.environ.items() if k in _KEEP_ENV or k.startswith("HERMES_TEST_")} | _FIXED_ENV
        env |= extra_env or {}
        cmd = [python, "-m", "pytest", "-v", "--durations=25", "-rfEs", "-o", "addopts=", "-p", "no:cacheprovider",
               "-p", "no:randomly", "-p", "scripts.hermes_parity.canary_plugin",
               "--continue-on-collection-errors", "--canary-report", str(report), *nodeids]
        try:
            proc = subprocess.run(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                                  text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, check=False, timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            # bytes on POSIX even with text=True. -v writes a test's name before running it; the stack dump of
            # faulthandler_timeout can push that line out of the tail, so it is named apart
            output = exc.output.decode("utf-8", "replace") if isinstance(exc.output, bytes) else exc.output or ""
            last = (_TEST_LINE.findall(output) or ["no test"])[-1].strip()
            return {"crash": f"timed out after {timeout_s}s in {last}; its output ends:\n{output[-TAIL_CHARS:]}", "rc": -1}
        if not report.exists():
            return {"crash": proc.stdout[-TAIL_CHARS:], "rc": proc.returncode}
        data = json.loads(report.read_text(encoding="utf-8-sig"))
        data["rc"] = proc.returncode
        slowest = _SLOWEST.search(proc.stdout)
        data["slowest"] = slowest.group() if slowest else ""
        return data


def _run_pass(python: str, repo: Path, units: dict[str, list[str]], result: LaneResult, *, jobs: int,
              timeout_s: int, extra_env: dict[str, str] | None = None, rerun: bool = False,
              canary_paths: Sequence[str] = (CANARY_DIR,)) -> None:
    """Run each unit (a test file with its ids, or the canary directory) in its own pytest process.
    ``rerun``: give each unit's red items their one second run. ``canary_paths``: the files of a part of the directory."""
    def args(unit: str) -> Sequence[str]:
        return canary_paths if unit == CANARY_DIR else units[unit]   # every canary file runs, registered or not

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {unit: pool.submit(_run_file, python, repo, args(unit), timeout_s, extra_env) for unit in units}
    again: dict[str, list[str]] = {}
    for unit, fut in sorted(futures.items()):
        data = fut.result()
        nodes = units[unit]
        known = set(result.reds)
        if (unit != CANARY_DIR and len(nodes) > 1 and "crash" not in data
                and any(not _expand(n, data["collected"]) for n in nodes)):
            # pytest runs NOTHING when one nodeid of the batch fails to collect ("found no collectors"):
            # re-run one nodeid per process so only the rotten one is reported
            for n in nodes:
                one = _run_file(python, repo, [n], timeout_s, extra_env)
                if "crash" in one:
                    result.fail(f"NO REPORT {n} (rc {one['rc']}): {one['crash'].strip()}", n)
                else:
                    _classify_checked(n, [n], one, result)
                    # a session that ended any other way than "tests failed" is not a flake's
                    again.setdefault(unit, []).extend(i for i in result.reds if one["rc"] == 1 and i not in known)
                    known |= set(result.reds)
            continue
        if "crash" in data:
            result.fail(f"NO REPORT {unit} (rc {data['rc']}): {data['crash'].strip()}", *nodes)
            continue
        if unit == CANARY_DIR:   # CI keeps no other record of the times --part is balanced by
            print(data["slowest"], end="")
        _classify_checked(unit, nodes, data, result)
        again[unit] = [i for i in result.reds if data["rc"] == 1 and i not in known]
    if rerun:
        _rerun_reds(python, repo, {unit: items for unit, items in again.items() if items}, result, jobs=jobs,
                    timeout_s=timeout_s, extra_env=extra_env)


def _rerun_reds(python: str, repo: Path, units: dict[str, list[str]], result: LaneResult, *, jobs: int,
                timeout_s: int, extra_env: dict[str, str] | None) -> None:
    """The one rerun. An item that now passes moves from the failures to ``flakes``; every other one stays RED."""
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {unit: pool.submit(_run_file, python, repo, items, timeout_s, extra_env)
                   for unit, items in units.items()}
    for unit, items in sorted(units.items()):
        data, second = futures[unit].result(), LaneResult(allow=result.allow)
        if "crash" not in data:
            _classify_checked(unit, items, data, second)
        trusted = data["rc"] in (0, 1) and unit not in second.failed_ids   # the unit's own name: PYTEST EXIT
        for item in items:
            line = result.reds[item]
            if trusted and second.executed.get(item) == "passed":   # a strict xfail failed again: no pass
                result.failures.remove(line)
                result.failed_ids.discard(item)
                result.flakes[item] = {"first": line.removeprefix(f"RED {item}: "), "rerun": "passed"}
                result.executed[item] = "passed"
            else:
                print(f"canary-lane: rerun of {item}: still RED")


def _classify_checked(label: str, nodes: Sequence[str], data: dict, result: LaneResult) -> None:
    """classify, then hold the process to its exit status: a nonzero pytest exit that no item failure explains
    (interrupted teardown, a session hook setting exitstatus, pytest.exit()) is RED, never coverage."""
    before, allowed = len(result.failures), len(result.failed_allowed)
    classify(nodes, data, result)
    rc = data.get("rc", 0)
    # pytest exits 4 on an id whose module skipped itself at import, and classify has already judged that id
    # against the allow list. A hook that refuses the run exits 4 too, so every usage error must be such an id.
    usage = data.get("usage_errors") or []
    skipped_ids = tuple(f"{skip['nodeid']}::" for skip in data.get("collect_skips") or [])
    explained = (rc == 1 and len(result.failed_allowed) > allowed) or (rc == 4 and bool(usage) and all(
        text.startswith(("not found: ", "found no collectors for "))
        and any(file in text.splitlines()[0] for file in skipped_ids) for text in usage))
    if rc != 0 and len(result.failures) == before and not explained:
        result.fail(f"PYTEST EXIT {label}: rc {data['rc']} with no failing item (session failed or was "
                    "interrupted; its item outcomes are not trusted)", label)


def _expand(nodeid: str, collected: Sequence[str]) -> list[str]:
    """Collected items a registered nodeid stands for (a directory, file, class, or parametrized base expands)."""
    out = []
    for item in collected:
        if item == nodeid or item.startswith((nodeid + "::", nodeid + "[", nodeid + "/")):
            out.append(item)
    return out


_RANK = {"passed": 0, "xfailed": 1, "skipped": 2}   # anything else (failed / error in <phase>) ranks 3


def classify(nodeids: Sequence[str], data: dict, result: LaneResult) -> None:
    collected = data.get("collected") or []
    outcome: dict[str, tuple[str, str]] = {}
    called: set[str] = set()   # items whose test body actually ran (a call-phase report exists)
    strict: set[str] = set()   # items that a strict xfail marker turned into xfailed
    sqlite = data.get("sqlite") or (0,)   # unknown: no sqlite-wal excuse
    for r in data.get("reports") or []:
        node, when, oc = r["nodeid"], r["when"], r["outcome"]
        if when == "call":
            called.add(node)
        prev = outcome.get(node)
        if oc == "skipped":
            state = "xfailed" if r.get("xfail") else "skipped"
            if r.get("strict"):
                strict.add(node)
        elif oc == "failed":
            state = "failed" if when == "call" else f"error in {when}"
        else:
            state = "passed"   # includes a non-strict xpass: the body ran and held
        # worst phase wins (setup skip, call failure, teardown error all outrank a passing phase)
        if prev is None or _RANK.get(state, 3) > _RANK.get(prev[0], 3):
            outcome[node] = (state, r.get("reason", ""))
    for e in data.get("errors") or []:
        # an unregistered file of the canary directory that does not import is red too
        if e["nodeid"] and any(_expand(n, [e["nodeid"]]) for n in nodeids):
            result.fail(f"COLLECTION ERROR {e['nodeid']}: {_last_line(e['longrepr'])}", e["nodeid"], missing=True)
    skipped_files = {s["nodeid"]: s["reason"] for s in data.get("collect_skips") or []}
    for file, reason in skipped_files.items():
        if any(_expand(n, [file]) for n in nodeids):
            result.skip(file, reason, sqlite)
    for nodeid in nodeids:
        items = _expand(nodeid, collected)
        if not items and nodeid.split("::", 1)[0] in skipped_files:
            result.skip(nodeid, skipped_files[nodeid.split("::", 1)[0]], sqlite)
            continue
        if not items:
            hint = "; ".join(e["nodeid"] + ": " + _last_line(e["longrepr"])
                             for e in data.get("errors") or [] if e["nodeid"] and nodeid.startswith(e["nodeid"]))
            result.fail(f"NOT COLLECTED {nodeid} ({REMEDY_MISSING})" + (f" [{hint}]" if hint else ""), nodeid,
                        missing=True)
            continue
        for item in items:
            result.seen.add(item)
            state, reason = outcome.get(item, ("not run", ""))
            if state == "xfailed" and item not in called:
                # xfail(run=False) reports from setup as skipped+wasxfail: the body never ran -> a skip, not coverage
                state, reason = "skipped", reason or "the test body never ran (no call phase)"
            if state == "xfailed" and item not in strict:
                result.fail(f"RED {item}: non-strict xfail: it reads the same with the feature gone", item)
            elif state == "passed" and item not in called:
                # Prism 6c8f20320fee: setup PASSED and no call report (pytest.exit() before the call, a session
                # hook ending the run). Not a skip (a real skip reports `skipped` from setup): the guard simply
                # never executed, so it is RED even inside a file/class registration whose siblings ran.
                result.fail(f"NO CALL {item}: setup passed but the test body never ran (session "
                            "ended before the call; not coverage)", item)
            elif state in ("passed", "xfailed"):
                result.executed[item] = state
            elif state == "skipped":
                result.skip(item, reason, sqlite)
            elif state == "not run":
                result.fail(f"NOT RUN {item} (collected but no outcome; did the session crash?)", item)
            elif state == "failed" and result.excuse(item, sqlite, failure=reason):
                result.failed_allowed[item] = result.excuse(item, sqlite, failure=reason)
            else:
                result.reds[item] = f"RED {item}: {state}: {_error(reason)}"
                result.fail(result.reds[item], item)


def _error(longrepr: str, limit: int | None = 500) -> str:
    """The assertion lines of a pytest traceback (its tail when there are none)."""
    lines = [line[1:].strip() for line in longrepr.splitlines() if line.startswith("E ")]
    return " / ".join(lines)[:limit] or longrepr.strip()[-300:]


def _last_line(text: str) -> str:
    return (text.strip().splitlines() or [""])[-1]


def run_lane(repo: Path, *, python: str, ptb_python: str | None, manifest: Path | None = None,
             changed: Iterable[str] | None = None, jobs: int = 4, timeout_s: int = 600,
             group: str = "all", part: tuple[int, int] | None = None) -> LaneResult:
    manifest = repo / (manifest or forkdelta.DEFAULT_MANIFEST)
    result = LaneResult()
    if changed is not None:
        result.affected, result.reason = is_affected(manifest, changed)
        if not result.affected:
            return result
    result.allow = load_skip_allow(repo / SKIP_ALLOW, result)
    # dict.fromkeys: order-preserving de-duplication across the registry and the lane manifests
    nodeids = dict.fromkeys([*registry_nodeids(manifest, result), *lane_manifest_nodeids(repo, result)])
    directory: dict[str, list[str]] = {CANARY_DIR: [CANARY_DIR]}
    files: dict[str, list[str]] = {}
    ptb: dict[str, list[str]] = {}
    for node in nodeids:
        file = node.split("::", 1)[0]
        if file == CANARY_DIR or file.startswith(CANARY_DIR + "/"):
            directory[CANARY_DIR].append(node)
        else:
            (ptb if needs_ptb(repo, file) else files).setdefault(file, []).append(node)
    # an entry names a registered test, a member of a registered file, or the function of a registered case
    unmatched = {entry for entry in result.allow
                 if not any(_expand(node, [entry]) or _expand(entry, [node]) for node in nodeids)}
    canary_paths: Sequence[str] = (CANARY_DIR,)
    if part and group == "dir":
        canary_paths, directory[CANARY_DIR] = select_canary_part(repo, directory[CANARY_DIR], part)
    elif part:
        files = select_part(repo, files, part)
    if group in ("all", "dir", "files"):
        units = {**(directory if group != "files" else {}), **(files if group != "dir" else {})}
        _run_pass(python, repo, units, result, jobs=jobs, timeout_s=timeout_s, rerun=True, canary_paths=canary_paths)
    if group in ("all", "ptb"):
        if ptb_python is None:
            for node in (n for nodes in ptb.values() for n in nodes):
                result.fail(f"NOT RUN {node} (needs real python-telegram-bot: pass --ptb-python)", node)
        else:
            _run_pass(ptb_python, repo, ptb, result, jobs=jobs, timeout_s=timeout_s, rerun=True)
    # an entry inside a whole-file or directory registration: only the items of the run tell whether it exists
    ran = registered_test_files(result.seen)
    unmatched |= {entry for entry in result.allow
                  if entry.split("::", 1)[0] in ran and not _expand(entry, sorted(result.seen))}
    for entry in sorted(unmatched):
        result.fail(f"BAD INPUT {Path(SKIP_ALLOW).name}: matches no registered test: {entry}", entry)
    return result


def home_checkout_env(repo: Path, checkout: Path, into: Path) -> dict[str, str]:
    """Copy hermes-home's committed scripts/ out of *checkout* (read only: no test sees the live tree)."""
    archive = subprocess.run(["git", "-C", str(checkout), "archive", "HEAD", "scripts"], stdout=subprocess.PIPE, check=True)
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive.stdout, check=True)
    env = {var: str(into / path) for var, path in HOME_VARS.items()}
    pins = json.loads((repo / VENDORED).read_text(encoding="utf-8-sig"))["files"]
    for var, name in PINNED_HOME_VARS.items():
        blob = subprocess.run(["git", "-C", str(checkout), "show", f"{pins[name]['source_ref']}:{pins[name]['source_path']}"],
                              stdout=subprocess.PIPE, check=True).stdout
        target = into / "pinned" / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(blob)
        env[var] = str(target)
    return env


def run_platforms(repo: Path, platforms: Sequence[str], *, python: str, home_checkout: Path | None = None,
                  jobs: int = 4, timeout_s: int = 600) -> LaneResult:
    """Run the skip-allow entries of *platforms* and nothing else. Here no skip is excused."""
    result = LaneResult()
    allow = load_skip_allow(repo / SKIP_ALLOW, result)
    units: dict[str, list[str]] = {}
    for platform in dict.fromkeys(platforms):
        if _OS_NAMES.get(platform, sys.platform) != sys.platform:
            result.fail(f"BAD INPUT --only-platform {platform}: this host is {sys.platform}", platform)
            continue
        ids = [node for node, entry in allow.items() if entry[0] == platform]
        if not ids:
            result.fail(f"BAD INPUT --only-platform {platform}: {SKIP_ALLOW} names no such test", platform)
        for node in ids:
            units.setdefault(node.split("::", 1)[0], []).append(node)
    for file, nodes in units.items():   # pytest runs ids in the order given: keep the file's own, as the full run does
        source = (repo / file).read_text(encoding="utf-8-sig") if (repo / file).is_file() else ""
        nodes.sort(key=lambda node: source.find(f"def {node.split('[', 1)[0].rsplit('::', 1)[1]}("))
    with tempfile.TemporaryDirectory(prefix="canary-home-") as td:
        env = {"HOME": str(Path(td) / "user")}
        Path(env["HOME"]).mkdir()
        if home_checkout:
            (Path(td) / "hermes-home").mkdir()
            try:
                env |= home_checkout_env(repo, home_checkout, Path(td) / "hermes-home")
            except (subprocess.CalledProcessError, *_READ_ERRORS) as exc:
                result.fail(f"BAD INPUT --home-checkout {home_checkout}: {exc}", str(home_checkout))
        _run_pass(python, repo, units, result, jobs=jobs, timeout_s=timeout_s, extra_env=env)
    return result


def record(repo: Path, group: str, result: LaneResult, seconds: float) -> dict:
    return {
        "sha": gitops.run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(),
        "group": group,
        "passed": len(result.executed),
        "failed": len(result.failed_ids),
        "skipped_allowed": len(result.skipped_allowed),
        "failed_allowed": len(result.failed_allowed),
        "not_collected": len(result.not_collected),
        "failed_ids": sorted(result.failed_ids | result.not_collected),
        "flakes": [{"id": item, **outcomes} for item, outcomes in sorted(result.flakes.items())],
        "seconds": round(seconds, 1),
    }


def changed_from(repo: Path, base: str) -> list[str]:
    # --no-renames: a rename lists only its NEW path by default, so moving a registered test or a covered
    # source to an unregistered name would read as "not affected"; both sides must be checked
    base_sha = gitops.merge_base(repo, base, "HEAD")
    # -z: otherwise git C-quotes non-ASCII paths ("tests/test_caf\\303\\251.py") and no registry entry matches
    out = gitops.run_git(repo, ["diff", "-z", "--no-renames", "--name-only", f"{base_sha}..HEAD"]).stdout
    return [p for p in out.split("\0") if p]


def main(args) -> int:
    repo = Path(args.worktree).resolve() if args.worktree else gitops.repo_root(Path.cwd())
    if args.part and args.group not in ("dir", "files"):
        raise SystemExit("canary-lane: --part splits --group dir or --group files only")
    changed = None
    if args.changed_file_list:
        changed = [ln.strip() for ln in Path(args.changed_file_list).read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
    elif args.changed_from:
        changed = changed_from(repo, args.changed_from)
    absolute = lambda p: str(Path(p).absolute()) if p and os.sep in p else p   # noqa: E731 - pytest runs with cwd=repo
    ptb_python = absolute(args.ptb_python)
    if args.group == "ptb" and not ptb_python:
        ptb_python = absolute(args.python) or sys.executable   # the ptb job's own interpreter has real PTB
    started = time.monotonic()
    if args.only_platform:
        if changed is not None or args.group != "all":
            raise SystemExit("canary-lane: --only-platform takes no --group and no changed-file scope")
        result = run_platforms(repo, args.only_platform, python=absolute(args.python) or sys.executable,
                               home_checkout=args.home_checkout, jobs=args.jobs, timeout_s=args.timeout)
        return report(repo, "only " + "+".join(args.only_platform), result, started, args.json)
    result = run_lane(repo, python=absolute(args.python) or sys.executable, ptb_python=ptb_python,
                      changed=changed, jobs=args.jobs, timeout_s=args.timeout, group=args.group, part=args.part)
    if not result.affected:
        print(f"canary-lane: not affected ({result.reason})")
        return 0
    if result.reason:
        print(f"canary-lane: affected ({result.reason})")
    return report(repo, args.group + (" {}/{}".format(*args.part) if args.part else ""), result, started, args.json)


def report(repo: Path, label: str, result: LaneResult, started: float, json_file: str | None) -> int:
    for item, why in sorted(result.skipped_allowed.items()):
        print(f"skip allowed {item}: {why}")
    for item, why in sorted(result.failed_allowed.items()):
        print(f"FAILURE allowed {item}: {why}")
    for item in sorted(result.flakes):
        print(f"canary-lane: FLAKE {item}")
    for line in result.failures:
        print(line)
    summary = record(repo, label, result, time.monotonic() - started)
    if json_file:
        Path(json_file).write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(summary))
    print(f"canary-lane: {'GREEN' if result.ok else 'RED'}")
    return 0 if result.ok else 1
