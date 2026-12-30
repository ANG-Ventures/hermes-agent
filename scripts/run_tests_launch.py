"""Start one test file's pytest process for run_tests_parallel.py.

``start_pytest`` returns the process and the process group the runner kills
on a timeout. The process has the subprocess.Popen surface the runner uses:
``pid``, ``returncode``, ``communicate(timeout)`` and ``kill()``.

* By default it is a fresh ``python -m pytest <file>`` in a session of its own.
* With HERMES_TEST_FORKSERVER=1 on Linux it is a child of one multiprocessing
  fork server, which imports pytest and the common third-party modules once
  for the whole run (see run_tests_fork_child for what each child resets).

``retry_alone`` runs a unit the runner stopped once more, and ``retry_failed`` one that failed.
Those runs load this module as a pytest plugin that records the outcome counts.

``runner_scratch_root`` is the directory every such process's temp root is made in.

Stdlib only, like the runner: it runs before any test environment exists.
PYTEST_DONT_REWRITE: a forked child has it imported already, which pytest warns about otherwise.
"""

from __future__ import annotations

import json
import os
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


# A fleet worker's own temp area: TMPDIR=/wtmp/<4 hex>, a size-capped tmpfs whose sweep removes
# the folder once the worker's runs have ended.
_WORKER_RAM_MOUNT = "/wtmp"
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
    """``/wtmp/<hex>/hermes-pytest`` when TMPDIR is in a worker's RAM area with room, else None.

    Always directly under the worker's folder: a runner nested in a test inherits that test's
    TMPDIR, and roots stacked inside roots would push AF_UNIX test sockets past sun_path. The
    subfolder is the runner's alone, because the sweep of idle roots deletes what it finds there.
    """
    mount = _WORKER_RAM_MOUNT
    tmpdir = os.path.realpath(os.environ.get("TMPDIR") or os.sep)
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


# the outcomes an exit 0 can have, as both pytest and the runner name them
_COUNTS = ("passed", "skipped", "xfailed", "xpassed")


class _CountsRecorder:
    """The plugin side of ``_retry``: at session end, write pytest's own outcome counts to *path*."""

    def __init__(self, path: str, config: Any) -> None:
        self.path, self.config = Path(path), config

    def pytest_sessionfinish(self) -> None:
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            counts = {k: len(reporter.stats.get(k, ())) for k in _COUNTS}
            self.path.write_text(json.dumps({k: n for k, n in counts.items() if n}), encoding="utf-8")


def pytest_addoption(parser: Any) -> None:
    parser.addoption("--record-counts", help="write the outcome counts here (run_tests_launch._retry)")


def pytest_configure(config: Any) -> None:
    if config.getoption("--record-counts"):
        config.pluginmanager.register(_CountsRecorder(config.getoption("--record-counts"), config))


def _retry(
    run: Callable[[list[str]], tuple[Path, int, str, dict, float]], pytest_args: list[str],
) -> tuple[int, str, dict, float, bool]:
    """(rc, output, summary, wall, hollow) of *run* with *pytest_args*.

    *hollow*: it exited 0 but no test passed, which does not show that the unit can pass. In an
    exit 0 the counts in *summary* are the ones pytest recorded (``_CountsRecorder``). The runner
    reads its own from the last output line that has any, and a test can print one at exit
    ("cleanup: 1 skipped").
    """
    with tempfile.TemporaryDirectory(prefix="retry-", dir=runner_scratch_root()) as scratch:
        record = Path(scratch, "counts.json")
        cut = pytest_args.index("--") if "--" in pytest_args else len(pytest_args)
        _file, rc, output, summary, wall = run(
            [*pytest_args[:cut], "-p", __name__, f"--record-counts={record}", *pytest_args[cut:]])
        if rc == 0:
            counts = json.loads(record.read_bytes()) if record.exists() else {}
            summary = {**{k: v for k, v in summary.items() if k not in _COUNTS}, **counts}
    if "pytest_args" in summary:  # a stopped retry is run again, with a file of its own
        summary["pytest_args"] = pytest_args
    return rc, output, summary, wall, rc == 0 and not (summary.get("passed") or summary.get("xpassed"))


def retry_failed(
    run: Callable[[list[str]], tuple[Path, int, str, dict, float]],
    pytest_args: list[str],
    failed: tuple[int, str, dict],
    junit: Path | None,
) -> tuple[int, str, dict, float]:
    """(rc, output, summary, wall) of a second run of the unit whose first run ended in *failed*.

    When no test passed in an exit 0, *failed* stands, and *junit* (which the second run
    overwrites) is put back as the first run left it: the slice verdict reads the failure there.
    """
    evidence = junit.read_bytes() if junit is not None and junit.is_file() else None
    rc, output, summary, wall, hollow = _retry(run, pytest_args)
    if not hollow:
        return rc, output, summary, wall
    if junit is not None:
        junit.unlink(missing_ok=True)
        if evidence is not None:
            junit.write_bytes(evidence)
    rc, output, summary = failed
    return rc, f"{output.rstrip()}\n(retried: exit 0 but no test passed, so this failure stands)\n", summary, wall


def retry_alone(
    run_once: Callable[..., tuple[Path, int, str, dict, float]],
    file: Path,
    stop: dict,
    repo_root: Path,
    file_timeout: float,
    idle_timeout: float | None,
) -> tuple[int, str, dict, float]:
    """(rc, output, summary, wall) of a second run of the unit whose first run ended in the summary *stop*.

    An exit 0 in which no test passed does not show that the unit can pass, so it comes back as
    the stop it was: rc 124 and *stop* itself.
    """
    rc, output, summary, wall, hollow = _retry(
        lambda args: run_once(file, args, repo_root, file_timeout, idle_timeout), stop["pytest_args"])
    if hollow:
        return 124, f"(no test passed, so the stop stands)\n{output}", stop, wall
    return rc, output, summary, wall
