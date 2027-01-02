"""Start one test file's pytest process for run_tests_parallel.py.

``start_pytest`` returns the process and the process group the runner kills
on a timeout. The process has the subprocess.Popen surface the runner uses:
``pid``, ``returncode``, ``communicate(timeout)`` and ``kill()``.

* By default it is a fresh ``python -m pytest <file>`` in a session of its own.
* With HERMES_TEST_FORKSERVER=1 on Linux it is a child of one multiprocessing
  fork server, which imports pytest and the common third-party modules once
  for the whole run (see run_tests_fork_child for what each child resets).

Every per-file run loads this module as a pytest plugin that records the session's outcomes.
``retry_alone`` runs a unit the runner stopped once more, and ``retry_failed`` one that failed.

``runner_scratch_root`` is the directory every such process's temp root is made in.

Stdlib only, like the runner: it runs before any test environment exists.
PYTEST_DONT_REWRITE: a forked child has it imported already, which pytest warns about otherwise.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, NamedTuple

# Third-party modules nearly every test file imports. The fork server imports
# them once; product code and tests/conftest.py stay out so each file imports
# them fresh. pytest plugin modules (anyio.pytest_plugin, pytest_asyncio) stay
# out too: pytest must import them itself to rewrite their asserts. The anyio
# package itself is in (most files import it through httpx/starlette); pytest
# then warns it cannot rewrite it, which each forked child ignores (_ANYIO_PRELOADED).
_FORK_PRELOAD = (
    "pytest", "_pytest.python", "_pytest.fixtures", "_pytest.assertion.rewrite",
    "asyncio", "email.message", "importlib.metadata", "psutil", "pygments",
    "pydantic", "httpx", "urllib3", "rich", "ruamel.yaml",
    # "pydantic" alone is a lazy facade: pydantic.main is what every model import loads.
    "pydantic.main", "annotated_types", "jiter", "dotenv", "anyio", "requests",
    "charset_normalizer", "prompt_toolkit", "wcwidth", "starlette.applications",
    "cryptography.x509", "httpcore", "h11",
)
_ANYIO_PRELOADED = "ignore:Module already imported so cannot be rewritten; anyio:pytest.PytestAssertRewriteWarning"
# Process.start() is not thread-safe, and it also polls every live child
# (multiprocessing.process._cleanup). A child's exit status is 8 bytes the fork
# server writes once: if that poll and the owning thread's join() read it at the
# same time, the loser reads EOF and multiprocessing reports exit status 255.
# Starting children and reading their statuses both hold this lock.
_fork_lock = threading.Lock()


class _ForkServer(NamedTuple):
    """The run's fork-server context plus what each child sets up (run_tests_fork_child)."""

    ctx: Any
    sys_path: list[str]
    argv0: str


_fork_server: _ForkServer | None = None  # started by _fork_server_for_run() on first use
_fork_server_checked = False


def _start_fork_server(repo_root: Path) -> _ForkServer:
    """Linux only: one fork server for the whole run."""
    import multiprocessing

    ctx = multiprocessing.get_context("forkserver")
    # "__main__" (the runner) too: otherwise every child re-runs it as __mp_main__.
    ctx.set_forkserver_preload(["__main__", *_FORK_PRELOAD])
    # What ``python -m pytest`` would put on sys.path: the cwd first, then the
    # interpreter's own entries (never the runner's directory).
    base = json.loads(subprocess.run(
        [sys.executable, "-c", "import json, sys; print(json.dumps(sys.path[1:]))"],
        cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=60,
    ).stdout)
    import pytest

    return _ForkServer(ctx, [str(repo_root), *base], str(Path(pytest.__file__).with_name("__main__.py")))


def _fork_server_for_run(repo_root: Path) -> _ForkServer | None:
    """The run's fork server when HERMES_TEST_FORKSERVER=1 on Linux, started by the first file."""
    global _fork_server, _fork_server_checked
    with _fork_lock:
        if not _fork_server_checked:
            _fork_server_checked = True
            if os.environ.pop("HERMES_TEST_FORKSERVER", "") == "1" and sys.platform == "linux":
                _fork_server = _start_fork_server(repo_root)
                print("  fork server: on (third-party imports shared; each file still a fresh process)", flush=True)
        return _fork_server


def start_forked(proc) -> None:
    with _fork_lock:
        proc.start()


def forked_exit_status(proc, timeout: float | None) -> int | None:
    """Wait for a fork-server child, then read its status under _fork_lock (None on timeout)."""
    from multiprocessing.connection import wait

    if not wait([proc.sentinel], timeout):
        return None
    with _fork_lock:
        proc.join()
        return proc.exitcode


class _ForkedPytest:
    """The subprocess.Popen surface the runner uses, for a fork-server child."""

    def __init__(self, server: _ForkServer, argv: list[str], repo_root: Path, env: dict[str, str], scratch_dir: str):
        from scripts import run_tests_fork_child

        fd, self._out = tempfile.mkstemp(prefix="o-", dir=scratch_dir)
        os.close(fd)
        self._proc = server.ctx.Process(
            target=run_tests_fork_child.run,
            kwargs=dict(argv=argv, cwd=str(repo_root), env=env, sys_path=server.sys_path, out_path=self._out),
        )
        try:
            start_forked(self._proc)
        except BaseException:
            os.unlink(self._out)
            raise
        self.pid = self._proc.pid
        self.returncode: int | None = None

    def communicate(self, timeout: float | None = None) -> tuple[str, None]:
        rc = forked_exit_status(self._proc, timeout)
        if rc is None:
            raise subprocess.TimeoutExpired(str(self._out), timeout or 0)
        self.returncode = rc
        try:
            with open(self._out, encoding="utf-8-sig", errors="replace") as fh:
                return fh.read(), None
        finally:
            os.unlink(self._out)

    def kill(self) -> None:
        import signal as _signal

        if self.returncode is not None:
            return  # reaped: the pid may already belong to another process
        try:
            os.kill(self.pid, _signal.SIGKILL)  # windows-footgun: ok (Linux only)
        except (ProcessLookupError, OSError):
            pass


# A fleet worker's own temp area: TMPDIR=/wtmp/<card>-<run id>, a size-capped tmpfs whose sweep removes
# the folder once the worker's runs have ended.
_WORKER_RAM_MOUNT = "/wtmp"
# The same for a run the fleet's test-gate ships to a pool host: in its sandbox /tmp is the run's own
# folder on a tmpfs, removed with the run, and TMPDIR is this folder in it (PRIVATE_TMPDIR there).
_GATE_RAM_DIR = "/tmp/t"  # no-tmp: ok — used only when /tmp is the sandbox's own tmpfs
# Room the RAM area must have, both of them; with less, temp roots go to disk.
_RAM_MIN_FREE_BYTES = 8 * 1024**3
_RAM_MIN_FREE_SHARE = 0.25


def _is_tmpfs_mount(mount: str) -> bool:
    """Whether *mount* is itself a tmpfs mount point (Linux; False where there is no mountinfo)."""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            rows = [line.split() for line in fh]
    except OSError:
        return False
    # Field 5 is the mount point; the type follows the "-" separator. The last row is the top mount.
    types = [row[row.index("-") + 1] for row in rows if row[4] == mount]
    return bool(types) and types[-1] == "tmpfs"


def _worker_ram_root() -> str | None:
    """``/wtmp/<card>-<run id>/hermes-pytest`` (test-gate: ``/tmp/t/hermes-pytest``) when TMPDIR is in
    a worker's RAM area with room, else None.

    Always directly under the worker's folder: a runner nested in a test inherits that test's
    TMPDIR, and roots stacked inside roots would push AF_UNIX test sockets past sun_path. The
    subfolder is the runner's alone, because the sweep of idle roots deletes what it finds there.
    """
    tmpdir = os.path.realpath(os.environ.get("TMPDIR") or os.sep)
    in_gate = (tmpdir + os.sep).startswith(_GATE_RAM_DIR + os.sep)
    mount = os.path.dirname(_GATE_RAM_DIR) if in_gate else _WORKER_RAM_MOUNT
    if not tmpdir.startswith(mount + os.sep) or not _is_tmpfs_mount(mount):
        return None
    worker_dir = os.path.join(mount, tmpdir[len(mount) + 1:].split(os.sep, 1)[0])
    try:
        usage = shutil.disk_usage(worker_dir)
        if usage.free < max(_RAM_MIN_FREE_BYTES, usage.total * _RAM_MIN_FREE_SHARE):
            return None
        root = os.path.join(worker_dir, "hermes-pytest")
        os.makedirs(root, exist_ok=True)
    except OSError:  # the worker's folder is gone or not ours
        return None
    return root


def runner_scratch_root() -> str:
    """The directory per-run temp roots are made in, chosen anew for each one.

    A worker's RAM area when it has room (``_worker_ram_root``): a file's temp root is small and
    gone in seconds, and on disk those writes only wear the drive.

    Else DISK, never the system temp dir: a full-suite run writes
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
    ram_root = _worker_ram_root()
    if ram_root is not None:
        return ram_root
    name = "hermes-pytest" + (f"-{os.getuid()}" if hasattr(os, "getuid") else "")
    if os.name == "nt" or not os.path.isdir("/var/tmp"):  # no-tmp: ok — probing the disk-backed FHS root
        root = os.path.join(tempfile.gettempdir(), name)
    else:
        root = f"/var/tmp/{name}"  # no-tmp: ok — /var/tmp is disk-backed by FHS, never tmpfs
    os.makedirs(root, exist_ok=True)
    return root


def start_pytest(
    file: Path, pytest_args: list[str], repo_root: Path, env: dict[str, str], scratch_dir: str,
) -> tuple[Any, int | None]:
    """Start ``python -m pytest <file> <pytest_args>``; return it and its process group.

    The group is None on Windows, where the runner kills the tree another way.
    *scratch_dir* holds a forked child's output file until the runner reads it.
    """
    server = _fork_server_for_run(repo_root)
    # The first files copied os.environ before the knob was popped; no test sees it.
    env.pop("HERMES_TEST_FORKSERVER", None)
    if server is not None:
        # After the caller's own -W, so it outranks -W error (only a forked child has
        # anyio preloaded), and before a "--" they passed through, which ends pytest's options.
        end = pytest_args.index("--") if "--" in pytest_args else len(pytest_args)
        argv = [server.argv0, str(file), *pytest_args[:end], "-W", _ANYIO_PRELOADED, *pytest_args[end:]]
        proc = _ForkedPytest(server, argv, repo_root, env, scratch_dir)
        # The child's first act is setsid(), so its pid is its group. Never ask
        # getpgid here: until setsid runs it reports the fork server's group,
        # which is the runner's own.
        return proc, proc.pid
    proc = subprocess.Popen(
        [sys.executable, "-m", "pytest", str(file), *pytest_args],
        cwd=repo_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        env=env,
        # POSIX: place the child at the head of its own process group so
        # _kill_tree can SIGKILL the group atomically.
        # Windows: this maps to CREATE_NEW_PROCESS_GROUP in CPython 3.12+;
        # _kill_tree handles the Windows path via taskkill /F /T.
        start_new_session=True,
    )
    # Capture the pgid NOW, before the leader can exit and be reaped. Once
    # the leader is reaped, os.getpgid(proc.pid) raises ProcessLookupError
    # even though grandchildren in that group are still alive — defeating
    # the whole cleanup. None on Windows where the pgid concept doesn't apply.
    if sys.platform == "win32":
        return proc, None
    try:
        return proc, os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError):
        return proc, None


# the runner's name for each outcome, and pytest's
_OUTCOMES = {"passed": "passed", "failed": "failed", "skipped": "skipped", "errors": "error",
             "xfailed": "xfailed", "xpassed": "xpassed"}


def pytest_addoption(parser: Any) -> None:
    parser.addoption("--record-outcomes", help="write this session's outcomes here (scripts/run_tests_parallel.py)")


def pytest_sessionfinish(session: Any) -> None:
    """Write pytest's own outcome counts, and the ids of the tests behind them.

    The runner used to read the counts from the last output line that has any, and a test can
    print one at exit ("cleanup: 1 failed").
    """
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is None:
        return

    def ids(*outcomes: str) -> set[str]:
        # a collection error is no test: its id never comes back as a passed one
        return {r.nodeid for o in outcomes for r in reporter.stats.get(o, ()) if r.when != "collect"}

    counts = {ours: len(reporter.stats.get(theirs, ())) for ours, theirs in _OUTCOMES.items()}
    # a call can pass and its teardown fail or skip: only a test with no other outcome has passed
    failed = ids("failed", "error")
    passed = ids("passed", "xpassed") - failed - ids("skipped", "xfailed")
    record = {**{k: n for k, n in counts.items() if n}, "passed_ids": sorted(passed),
              "failed_ids": sorted(failed),
              "uncollected_ids": sorted(r.nodeid for r in reporter.stats.get("error", ()) if r.when == "collect")}
    path = Path(session.config.getoption("--record-outcomes"))
    part = path.with_suffix(".part")  # the runner may kill this process at any point
    part.write_text(json.dumps(record), encoding="utf-8")
    os.replace(part, path)


def read_outcomes(path: Path) -> dict:
    """What ``pytest_sessionfinish`` wrote to *path*; empty when the session never got there."""
    return json.loads(path.read_bytes()) if path.is_file() else {}


def parse_pytest_summary(output: str) -> dict[str, int]:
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


def outcomes_of(rc: int, recorded: dict, output: str) -> dict:
    """The summary of a run: what pytest *recorded*, or what *output* shows of a run that died before it could.

    ``unrecorded`` marks one that claims to have ended well: its output is no proof (``refuse_unproven_exit_0``).
    """
    return recorded or {**parse_pytest_summary(output), **({"unrecorded": 1} if rc in (0, 5) else {})}


def _owed(earlier: dict, retry: dict) -> list[str]:
    """The tests that failed in *earlier* or in *retry* and have not passed since, by exact id.

    A case whose id holds a pid or a time gets another id in the retry, so it stays owed: nothing
    tells it from a case that is gone.
    """
    return sorted({*earlier.get("failed_ids", ())} - {*retry.get("passed_ids", ())} | {*retry.get("failed_ids", ())})


def refuse_recorded_failure(rc: int, output: str, summary: dict) -> tuple[int, str, dict]:
    """*rc*, *output* and *summary* of any run, turned into a failure when a hook hid one behind an exit 0."""
    if rc == 0 and not summary.get("unrecorded") and (summary.get("failed") or summary.get("errors")):
        return 1, f"(exit 0, but pytest recorded failures: this is no pass)\n{output}", summary
    return rc, output, summary


def refuse_unproven_exit_0(rc: int, output: str, summary: dict) -> tuple[int, str, dict]:
    """*rc*, *output* and *summary* of a first run, turned into a failure when its exit 0 is no pass.

    A test or hook can end the process itself: os._exit(0) before pytest recorded anything, whatever
    counts it printed, or after pytest recorded a failure.
    """
    if rc == 0 and summary.get("unrecorded"):
        return 1, f"(exited as passed, but pytest died before it recorded any outcome: this is no pass)\n{output}", {"crashed": 1}
    return refuse_recorded_failure(rc, output, summary)


def why_unproven(earlier: dict, retry: dict) -> str:
    """Why an exit 0 with the summary *retry* does not clear the run that ended in *earlier*; "" when it does.

    Some test must have passed, and every test known to have failed must be among those. A run that
    was killed or died has no record of its tests, so after one the first half is all there is: any
    passing test clears it, also when the test that hung or died is skipped or gone.
    """
    if not retry.get("passed_ids"):
        return "no test passed"
    owed = _owed(earlier, retry)
    return f"{owed[0]}{f' and {len(owed) - 1} more' if owed[1:] else ''} did not pass" if owed else ""


def keep_owed(earlier: dict, output: str, summary: dict, junit: Path | None) -> tuple[str, dict]:
    """*output* and *summary* of a retry that failed too, with the tests of *earlier* it did not pass.

    Its junit does not name them as failed. Without a junit, no quarantine entry for the tests it
    does name can excuse the file.
    """
    owed = _owed(earlier, summary)
    if unnamed := sorted({*owed} - {*summary.get("failed_ids", ())}):
        output = f"{output.rstrip()}\n(failed before this retry and did not pass in it: {', '.join(unnamed)})\n"
        if junit is not None:
            junit.unlink(missing_ok=True)
    return output, {**summary, "failed_ids": owed} if owed else summary


def retry_failed(
    run: Callable[[], tuple[Path, int, str, dict, float]],
    failed: tuple[int, str, dict],
    junit: Path | None,
) -> tuple[int, str, dict, float]:
    """(rc, output, summary, wall) of a second run of the unit whose first run ended in *failed*.

    When an exit 0 does not clear it (``why_unproven``), *failed* stands, and *junit* (which the
    second run overwrites) is put back as the first run left it: the slice verdict reads the
    failure there. The summary's ``failed_ids`` are the tests a later retry must still pass.
    """
    evidence = junit.read_bytes() if junit is not None and junit.is_file() else None
    _file, exit_code, output, summary, wall = run()
    rc, output, summary = refuse_recorded_failure(exit_code, output, summary)
    if rc != exit_code:
        output = f"{failed[1].rstrip()}\n--- retry output ---\n{output}"
    if rc != 0:
        return rc, *keep_owed(failed[2], output, summary, junit), wall
    why = why_unproven(failed[2], summary)
    if not why:
        return rc, output, summary, wall
    if junit is not None:
        junit.unlink(missing_ok=True)
        if evidence is not None:
            junit.write_bytes(evidence)
    owed = _owed(failed[2], summary)
    rc, output, summary = failed
    output = f"{output.rstrip()}\n(retried: exit 0 but {why}, so this failure stands)\n"
    return rc, output, {**summary, "failed_ids": owed} if owed else summary, wall


def retry_alone(
    run_once: Callable[..., tuple[Path, int, str, dict, float]],
    file: Path,
    stop: dict,
    repo_root: Path,
    file_timeout: float,
    idle_timeout: float | None,
    junit: Path | None,
) -> tuple[int, str, dict, float]:
    """(rc, output, summary, wall) of a second run of the unit whose first run ended in the summary *stop*.

    An exit 0 that does not clear the stop (``why_unproven``) comes back as the stop it was: rc 124
    and *stop* itself.
    """
    _file, rc, output, summary, wall = run_once(file, stop["pytest_args"], repo_root, file_timeout, idle_timeout)
    rc, output, summary = refuse_recorded_failure(rc, output, summary)
    if rc != 0:
        return rc, *keep_owed(stop, output, summary, junit), wall
    why = why_unproven(stop, summary)
    if why:
        return 124, f"({why}, so the stop stands)\n{output}", stop, wall
    return rc, output, summary, wall
