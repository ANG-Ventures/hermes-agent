"""Real-process Kanban board harness: a scratch HOME/HERMES_HOME, the recording fake provider, and
the real ``hermes kanban`` CLI (dispatcher ticks spawn real ``hermes chat -q`` workers).

Nothing below imports the dispatcher: every board mutation goes through a child process and every
verdict is read back from ``kanban.db`` (tasks / task_runs / task_events rows) or the files on disk.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from tests.e2e.environ_snapshot import environ_snapshot
from tests.fixtures.child_env import SUITE_OPT_OUTS

REPO = Path(__file__).resolve().parents[4]
PY = sys.executable

# Clocks shrunk through the documented env knobs, never by patching code.
KANBAN_FAST_CONFIG = (
    "kanban:\n"
    "  dispatch_in_gateway: false\n"
    "  rate_limit_cooldown_seconds: 0\n"
    "  receipt_gate: false\n"
    "  dispatch_load_gate:\n"
    "    enabled: false\n"
)
FAST_ENV = {
    "HERMES_KANBAN_CRASH_GRACE_SECONDS": "0",
    "HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS": "0",
}

# pc-c682bf78: a scratch HOME does not scope gh auth. An inherited GH_CONFIG_DIR points gh at the
# operator's hosts.yml (and on macOS the login-keychain token it names), and a fleet gh wrapper on PATH
# mints a live token without reading HOME. Children get a scratch GH_CONFIG_DIR, no token vars, and a
# stub ``gh`` first on PATH that exits GH_STUB_RC, unless the Board opts in with ``allow_real_gh``.
GH_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
GH_STUB_RC = 97


def wait_until(pred: Callable[[], Any], timeout: float, what: str, interval: float = 0.1) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = pred()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")


def pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)  # windows-footgun: ok — Linux-gated (module skips off Linux)
    except (ProcessLookupError, PermissionError):
        return False
    # A zombie child of ours still answers kill(0); /proc tells the truth.
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@dataclass
class Board:
    """One isolated Kanban install driven only through real child processes."""

    root: Path
    base_url: str
    extra_config: str = ""
    env_extra: dict[str, str] = field(default_factory=dict)
    spawned_pids: set[int] = field(default_factory=set)
    allow_real_gh: bool = False

    def __post_init__(self) -> None:
        self.home = self.root / "home"
        self.hermes_home = self.home / ".hermes"
        self.hermes_home.mkdir(parents=True, exist_ok=True)
        (self.hermes_home / "config.yaml").write_text(
            "model:\n"
            "  provider: custom\n"
            f"  base_url: {self.base_url}\n"
            "  default: fake-model\n"
            "  context_length: 128000\n"
            "agent:\n"
            "  api_max_retries: 1\n"
            "updates:\n"
            "  check: false\n"
            # Fork pins (a caller whose extra_config carries its own ``kanban:`` block sets them there):
            # - ``kanban.rate_limit_cooldown_seconds`` (config) is authoritative over the legacy
            #   ``HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS`` bridge in FAST_ENV, and load_config()
            #   fills the documented default (300s) when unset — pin the next-tick retry.
            # - ``kanban.receipt_gate`` (#1621, default on) refuses a worker's prose-only
            #   ``kanban_complete``; these rigs script exactly that, so opt out.
            # - ``kanban.dispatch_load_gate`` (default on, pause_above = ncpu, 2.0 load per
            #   worker ramping over 600 s) sizes a tick's spawns from the HOST's load1. On a
            #   4-core runner one spawn books 2.0 of pending ramp for 10 min, so every later
            #   one-shot ``kanban dispatch`` is ``saturated`` (allowance 0) and the respawn /
            #   reviewer these rigs expect on the NEXT tick never comes. The gate guards a
            #   shared production host; a scratch board whose ticks are the test is not one.
            # - ``kanban.dispatch_in_gateway: false``: an embedded gateway dispatcher would race
            #   the explicit ticks these tests count. A test that wants it brings its own block.
            + ("" if "kanban:" in self.extra_config else KANBAN_FAST_CONFIG)
            + self.extra_config,
            encoding="utf-8",
        )
        (self.hermes_home / ".env").write_text("OPENAI_API_KEY=sk-fake-e2e\n", encoding="utf-8")
        # Workers run with cwd=<task workspace>; the wrapper pins THIS checkout on the path.
        self.hermes_bin = self.root / "hermes-bin"
        self.hermes_bin.write_text(
            "#!/bin/sh\n"
            f"PYTHONPATH={REPO} exec {PY} -m hermes_cli.main \"$@\"\n", encoding="utf-8")
        self.hermes_bin.chmod(0o755)
        self.gh_config_dir = self.root / "gh-config"
        self.gh_config_dir.mkdir(parents=True, exist_ok=True)
        self.gh_stub_dir = self.root / "gh-stub-bin"
        self.gh_stub_dir.mkdir(parents=True, exist_ok=True)
        stub = self.gh_stub_dir / "gh"
        stub.write_text(
            "#!/bin/sh\n"
            "echo \"e2e Board blocks real gh (pc-c682bf78): gh $*; opt in with Board(allow_real_gh=True)\" >&2\n"
            f"exit {GH_STUB_RC}\n", encoding="utf-8")
        stub.chmod(0o755)

    # env / processes -------------------------------------------------------
    def env(self) -> dict[str, str]:
        # ``hermes_child_env``'s contract (scrub, then the suite opt-outs) over a snapshot
        # that is safe off the main thread.
        host = environ_snapshot()
        env = {k: v for k, v in host.items()
               if not k.startswith("HERMES_") and not k.endswith(("_API_KEY", "_TOKEN"))}
        env.update({name: host.get(name) or default for name, default in SUITE_OPT_OUTS.items()})
        env.pop("PYTEST_CURRENT_TEST", None)
        for var in GH_TOKEN_VARS:
            env.pop(var, None)
        if not self.allow_real_gh:
            env["PATH"] = os.pathsep.join(p for p in (str(self.gh_stub_dir), env.get("PATH", "")) if p)
        env.update({
            "GH_CONFIG_DIR": str(self.gh_config_dir), "GH_PROMPT_DISABLED": "1",
            "HOME": str(self.home), "HERMES_HOME": str(self.hermes_home),
            "HERMES_BIN": str(self.hermes_bin), "PYTHONPATH": str(REPO),
            "NO_COLOR": "1", "TERM": "dumb",
            # Children keep pytest's PYTEST_VERSION, which arms the live-DB guard against the scratch
            # HOME's own state.db; the whole tree is under ``root`` (asserted below), so let workers
            # open their real session store.
            "HERMES_STATE_DB_GUARD_BYPASS": "1",
            # Fork: `kanban create` refuses an unhomed card (t_09fea045). This harness has no
            # session, and strips every HERMES_* var above (so the suite conftest's opt-in never
            # reaches the child): opt in explicitly, as the upgrade e2e scenario does.
            "HERMES_KANBAN_ALLOW_UNHOMED_CREATE": "1",
            # Fork (t_4853212d): the gateway boot guard refuses a checkout under /Volumes/fleet-scratch;
            # this rig IS a hermetic test rig (same opt-in the suite conftest sets in-process).
            "HERMES_ALLOW_SHADOW_CWD": "1",
            **FAST_ENV, **self.env_extra,
        })
        assert env["HERMES_HOME"].startswith(str(self.root))
        return env

    def cli(self, *args: str, timeout: float = 90.0, check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            # S7: a non-derivable verb names its board; every card in this harness is on default.
            [PY, "-m", "hermes_cli.main", "kanban", "--board", "default", *args], cwd=str(self.root), env=self.env(),
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
            check=False,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"kanban {' '.join(args)} rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}")
        return proc

    def cli_json(self, *args: str, **kw: Any) -> Any:
        out = self.cli(*args, "--json", **kw).stdout
        return json.loads(out[out.index("{"):] if "{" in out else out)

    def create(self, title: str, *extra: str) -> str:
        return self.cli_json("create", title, "--assignee", "default", *extra)["id"]

    def dispatch(self, *extra: str) -> dict:
        res = self.cli_json("dispatch", *extra)
        for tid in [s["task_id"] for s in res.get("spawned", [])]:
            pid = self.run_pid(tid)
            if pid:
                self.spawned_pids.add(int(pid))
        return res

    def kill_workers(self) -> None:
        for pid in list(self.spawned_pids):
            try:
                os.kill(pid, signal.SIGKILL)  # windows-footgun: ok — Linux-gated (module skips off Linux)
            except (ProcessLookupError, PermissionError):
                pass

    # state readback --------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.hermes_home / "kanban.db"

    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def task(self, tid: str) -> dict:
        rows = self._q("SELECT * FROM tasks WHERE id = ?", (tid,))
        assert rows, f"task {tid} row is gone"
        return rows[0]

    def tasks(self) -> list[dict]:
        return self._q("SELECT * FROM tasks ORDER BY created_at, id")

    def runs(self, tid: str) -> list[dict]:
        return self._q("SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (tid,))

    def run_pid(self, tid: str) -> Optional[int]:
        """The latest run's worker pid. ``tasks.worker_pid`` is cleared when the card completes, and a
        fake-LLM worker can complete before the caller reads it; the closed run row keeps the pid."""
        runs = self.runs(tid)
        return int(runs[-1]["worker_pid"]) if runs and runs[-1]["worker_pid"] else None

    def events(self, tid: str, kind: Optional[str] = None) -> list[dict]:
        rows = self._q("SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (tid,))
        for r in rows:
            try:
                r["payload"] = json.loads(r.get("payload") or "null")
            except (TypeError, ValueError):
                pass
        return [r for r in rows if kind is None or r["kind"] == kind]

    def worker_log(self, tid: str) -> str:
        hits = list(self.hermes_home.rglob(f"{tid}.log"))
        return hits[0].read_text(encoding="utf-8", errors="replace") if hits else ""

    def wait_worker_exit(self, tid: str, pid: int, timeout: float = 90.0) -> None:
        wait_until(lambda: not pid_alive(pid), timeout,
                   f"worker {pid} of {tid} to exit; log tail:\n{self.worker_log(tid)[-2000:]}")

    def diag(self, tid: str) -> str:
        return (f"task={json.dumps(self.task(tid), default=str)[:1500]}\n"
                f"runs={json.dumps(self.runs(tid), default=str)[:2500]}\n"
                f"events={[(e['kind'], e['payload']) for e in self.events(tid)][-15:]}\n"
                f"log tail:\n{self.worker_log(tid)[-2500:]}")
