"""Hook servers run at normal priority under a deprioritised worker (t_132b3fdd).

``kanban.worker_cpu_priority: background`` starts a worker at nice 19 (plus a utility QoS clamp on
macOS). An unprivileged process cannot raise its own nice, so a hook server the worker forked stayed
at 19 and the pre-tool gate timed out on a busy host. These tests start a REAL worker through the
launcher argv ``_default_spawn`` uses and read the priorities the kernel reports.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_proc_bounds as kpb

pytestmark = pytest.mark.skipif(not hasattr(os, "setpriority"), reason="POSIX priority API")

REPO = Path(__file__).resolve().parents[2]
NICE = os.getpriority(os.PRIO_PROCESS, 0) if hasattr(os, "getpriority") else 0

HOOK = """import json, os, sys
sys.stdin.read()
idle = getattr(os, "SCHED_IDLE", None)
print(json.dumps({"nice": os.getpriority(os.PRIO_PROCESS, 0), "ppid": os.getppid(), "cwd": os.getcwd(),
                  "sched_idle": idle is not None and os.sched_getscheduler(0) == idle,
                  "darwin_bg": os.getpriority(4, 0) if sys.platform == "darwin" else 0,
                  "marker": os.environ.get("HOOK_ENV_MARKER"),
                  "leaked": [k for k in os.environ if k == "HERMES_HOOK_SPAWNER"]}))
"""

WORKER = """import json, os, signal, subprocess, sys, time
import psutil
from types import SimpleNamespace
from agent import shell_hooks_batch as shb
spec = SimpleNamespace(command=sys.executable + " " + sys.argv[1], timeout=30)
def fire():
    slots = shb._start_batch([spec], "{}")
    slot = slots[id(spec)]
    assert slot.done.wait(60)
    deadline = time.monotonic() + 30  # the server goes back to the pool after the end marker
    while not shb._idle_dispatchers() and time.monotonic() < deadline:
        time.sleep(0.01)
    return slot.result
spec.batch = True
out = {"pid": os.getpid(), "agent_nice": os.getpriority(os.PRIO_PROCESS, 0)}
r = fire()
out["hook"], out["rc"] = json.loads(r["stdout"]), r["returncode"]
server = shb._idle_dispatchers()[0].proc
out["server_pid"], out["server_nice"] = server.pid, os.getpriority(os.PRIO_PROCESS, server.pid)
out["command_nice"] = int(subprocess.run([sys.executable, "-c", "import os;print(os.getpriority(0,0))"],
                                         capture_output=True, text=True).stdout)
fire()
out["reused"] = shb._idle_dispatchers()[0].proc.pid == server.pid
out["spawners"] = [p.pid for p in psutil.Process().children() if "shell_hook_spawner.py" in " ".join(p.cmdline())]
mode = sys.argv[2]
if mode == "kill-spawner":
    for pid in out["spawners"]:
        os.kill(pid, signal.SIGKILL)
    time.sleep(0.3)
    r = fire()
    out["after_kill"] = {"rc": r["returncode"], "nice": json.loads(r["stdout"])["nice"]}
elif mode == "kill-server":
    os.kill(server.pid, signal.SIGKILL)
    out["server_rc"] = server.wait(timeout=10)
    r = fire()
    out["after_kill"] = {"rc": r["returncode"], "nice": json.loads(r["stdout"])["nice"]}
print(json.dumps(out), flush=True)
if mode == "die":
    os.kill(os.getpid(), signal.SIGKILL)
"""


def _run_worker(tmp_path: Path, mode: str = "plain", nice: int = 19, prefix: tuple = ()) -> dict:
    hook, worker = tmp_path / "prio_hook.py", tmp_path / "worker.py"
    hook.write_text(HOOK, encoding="utf-8")
    worker.write_text(WORKER, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_HOME": str(tmp_path / "home"), "HOOK_ENV_MARKER": "m1"}
    proc = subprocess.run([*kpb.worker_limits_launcher_argv(None, nice), *prefix,
                           sys.executable, str(worker), str(hook), mode],
                          capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    assert proc.stdout.strip(), proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_hook_server_and_forked_hook_keep_normal_priority_under_a_nice_19_agent(tmp_path):
    got = _run_worker(tmp_path)
    assert (got["server_nice"], got["hook"]["nice"]) == (NICE, NICE)
    assert got["hook"]["sched_idle"] is False
    # The agent and the commands it runs keep the worker priority.
    assert (got["agent_nice"], got["command_nice"]) == (19, 19)
    # What a hook sees is unchanged: env, cwd, the agent as its parent; and the server is kept warm.
    assert got["rc"] == 0 and got["hook"]["marker"] == "m1" and got["hook"]["leaked"] == []
    assert os.path.realpath(got["hook"]["cwd"]) == os.path.realpath(tmp_path)
    assert got["hook"]["ppid"] == got["pid"] and got["reused"] is True


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS darwin-background flag")
def test_hook_server_escapes_the_darwin_clamp(tmp_path):
    from hermes_cli import kanban_db as kb

    prefix = tuple(kb.worker_darwin_qos_prefix("idle"))
    if not prefix:
        pytest.skip("taskpolicy missing")
    got = _run_worker(tmp_path, prefix=prefix)
    assert (got["server_nice"], got["hook"]["nice"], got["hook"]["darwin_bg"]) == (NICE, NICE, 0)


def test_dead_spawner_falls_back_to_a_direct_spawn(tmp_path):
    """Losing the spawner costs priority, never the hook's verdict."""
    got = _run_worker(tmp_path, "kill-spawner")
    assert len(got["spawners"]) == 1
    assert got["after_kill"]["rc"] == 0


def test_dead_server_is_replaced_at_normal_priority(tmp_path):
    got = _run_worker(tmp_path, "kill-server")
    assert got["server_rc"] == -9
    assert got["after_kill"] == {"rc": 0, "nice": NICE}


def test_spawner_and_server_exit_with_a_killed_agent(tmp_path):
    got = _run_worker(tmp_path, "die")
    assert len(got["spawners"]) == 1
    assert _gone(got["spawners"][0]) and _gone(got["server_pid"])


def test_no_spawner_when_the_worker_is_not_deprioritised(tmp_path):
    got = _run_worker(tmp_path, nice=0)
    assert got["spawners"] == [] and got["server_nice"] == NICE
