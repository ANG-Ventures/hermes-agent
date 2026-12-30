"""Hook servers run at normal priority under a deprioritised worker (t_132b3fdd).

``kanban.worker_cpu_priority: background`` starts a worker at nice 19 (plus a utility QoS clamp on
macOS). An unprivileged process cannot raise its own nice, so a hook server the worker forked stayed
at 19 and the pre-tool gate timed out on a busy host. These tests start a REAL worker through the
launcher argv ``_default_spawn`` uses and read the priorities the kernel reports.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_proc_bounds as kpb

pytestmark = pytest.mark.skipif(not hasattr(os, "setpriority"), reason="POSIX priority API")

REPO = Path(__file__).resolve().parents[2]
NICE = os.getpriority(os.PRIO_PROCESS, 0) if hasattr(os, "getpriority") else 0

# The worker and what it starts at nice 19 get what the rest of a 4-CPU slice leaves over: beside a file that keeps every
# core busy these ran past 60 s, on the retry too (run 52745571752). How fast the worker starts is not what they test.
WORKER_WAIT_S = 180
nice_19 = pytest.mark.slow_test(WORKER_WAIT_S + 30, reason="a nice-19 worker waits for the other files of the slice")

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
                          capture_output=True, text=True, timeout=WORKER_WAIT_S, env=env, cwd=tmp_path)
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


@nice_19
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


@nice_19
def test_dead_spawner_falls_back_to_a_direct_spawn(tmp_path):
    """Losing the spawner costs priority, never the hook's verdict."""
    got = _run_worker(tmp_path, "kill-spawner")
    assert len(got["spawners"]) == 1
    assert got["after_kill"]["rc"] == 0


@nice_19
def test_dead_server_is_replaced_at_normal_priority(tmp_path):
    got = _run_worker(tmp_path, "kill-server")
    assert got["server_rc"] == -9
    assert got["after_kill"] == {"rc": 0, "nice": NICE}


@nice_19
def test_spawner_and_server_exit_with_a_killed_agent(tmp_path):
    got = _run_worker(tmp_path, "die")
    assert len(got["spawners"]) == 1
    assert _gone(got["spawners"][0]) and _gone(got["server_pid"])


def test_no_spawner_when_the_worker_is_not_deprioritised(tmp_path):
    got = _run_worker(tmp_path, nice=0)
    assert got["spawners"] == [] and got["server_nice"] == NICE


# --- the completion judge and the pre-PR check (t_c8c14453) ---------------------------------------

CHECKS_WORKER = """import json, os, subprocess, sys, time
import psutil
from agent import shell_hook_spawner as spawner
from hermes_cli import goal_judge_chain, kanban_db, kanban_open_pr
out = {"agent_nice": os.getpriority(os.PRIO_PROCESS, 0), "judge": []}
def look():
    for p in psutil.Process().children(recursive=True):
        try:
            if "hermes_cli.goal_judge_chain" in p.cmdline():
                out["judge"].append(os.getpriority(os.PRIO_PROCESS, p.pid))
        except (psutil.Error, OSError):
            pass
    return False
route = {"provider": "custom", "model": "m", "base_url": "http://127.0.0.1:9/v1", "api_key": "x", "timeout": 60}
outcome = goal_judge_chain.run_attempt(route, [{"role": "user", "content": "x"}], 10, time.monotonic() + 120, look)
out["judge_outcome"] = outcome["category"]
os.environ["KANBAN_PRE_PR_SCRIPT"] = sys.argv[1]
refs = kanban_open_pr.extract_pr_refs("https://github.com/o/r/pull/7")
out["pre_pr"] = [json.loads(text) for _, text in kanban_db._pre_pr_refusals(refs, task_id="t_x", worker="")]
r = spawner.run([sys.executable, "-c", "import sys;print('\\u00e9');print('e', file=sys.stderr);sys.exit(3)"], 30)
out["run"] = [r.returncode, r.stdout, r.stderr]
sleeper = "import subprocess,sys;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(300)']);" \\
          "open(sys.argv[1],'w').write(str(p.pid));p.wait()"
start = time.monotonic()
try:
    spawner.run([sys.executable, "-c", sleeper, sys.argv[2]], 3)
except subprocess.TimeoutExpired:
    out["timed_out_after"] = time.monotonic() - start
print(json.dumps(out), flush=True)
"""

STUB_CHECK = """import json, os, sys
idle = getattr(os, "SCHED_IDLE", None)
print(json.dumps({"landable": False, "text": json.dumps({
    "nice": os.getpriority(os.PRIO_PROCESS, 0), "stdin": sys.stdin.read(),
    "sched_idle": idle is not None and os.sched_getscheduler(0) == idle,
    "darwin_bg": os.getpriority(4, 0) if sys.platform == "darwin" else 0})}))
sys.exit(1)
"""


@pytest.mark.parametrize("nice", [pytest.param(19, marks=nice_19), 0])
def test_judge_and_pre_pr_check_run_at_normal_priority(tmp_path, nice):
    """nice 0 is a worker with no spawner: the same calls take the plain-child path."""
    from hermes_cli import kanban_db as kb

    stub, worker, grandchild = tmp_path / "landable.py", tmp_path / "worker.py", tmp_path / "pid"
    stub.write_text(STUB_CHECK, encoding="utf-8")
    worker.write_text(CHECKS_WORKER, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_HOME": str(tmp_path / "home")}
    clamp = kb.worker_darwin_qos_prefix("idle") if nice and sys.platform == "darwin" else []
    proc = subprocess.run([*kpb.worker_limits_launcher_argv(None, nice), *clamp,
                           sys.executable, str(worker), str(stub), str(grandchild)],
                          capture_output=True, text=True, timeout=WORKER_WAIT_S, env=env, cwd=tmp_path)
    assert proc.stdout.strip(), proc.stderr
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got["agent_nice"] == max(nice, NICE)
    assert got["judge"] and set(got["judge"]) == {NICE}, got
    assert got["judge_outcome"] in {"unavailable", "request_error"}  # nothing listens there: it ran and answered
    assert got["pre_pr"] == [{"nice": NICE, "stdin": "", "sched_idle": False, "darwin_bg": 0}]
    assert got["run"] == [3, "\u00e9\n", "e\n"]
    # A timeout ends what the check started, too.
    assert 3 <= got["timed_out_after"] < 20
    assert _gone(int(grandchild.read_text()))


# --- a stuck or dying spawner never outlasts the caller's limit (operator send-back on #1271) -------

def _attach(monkeypatch, *argv):
    """A real spawner attached to THIS process, as the launcher leaves one for a worker."""
    from agent import shell_hook_spawner as spawner

    ours, theirs = socket.socketpair()
    proc = subprocess.Popen([sys.executable, *(argv or ("-I", "-S", spawner.__file__)), str(theirs.fileno())],
                            pass_fds=[theirs.fileno()])
    theirs.close()
    monkeypatch.setattr(spawner, "_sock", ours)
    return spawner, proc, ours


@pytest.fixture
def attached(monkeypatch):
    spawner, proc, ours = _attach(monkeypatch)
    yield spawner, proc
    proc.kill()
    proc.wait()
    ours.close()


SLEEPER = "import os,sys,time;open(sys.argv[1],'a').write('%d\\n' % os.getpid());time.sleep(300)"


def _pids(path: Path) -> list:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (path.exists() and path.read_text().endswith("\n")):
        time.sleep(0.02)
    return [int(line) for line in path.read_text().split()]


def test_run_keeps_its_limit_when_the_spawner_never_answers(attached, tmp_path):
    spawner, proc = attached
    os.kill(proc.pid, signal.SIGSTOP)
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        spawner.run([sys.executable, "-c", SLEEPER, str(tmp_path / "pids")], 1)
    # The limit went on the spawner, so nothing was started and there is no kill to wait for.
    assert 1 <= time.monotonic() - start < 1 + spawner.KILL_GRACE_S
    assert not (tmp_path / "pids").exists()


def test_run_keeps_its_limit_when_the_spawner_stops_after_the_launch(attached, tmp_path, monkeypatch):
    spawner, proc = attached
    monkeypatch.setattr(spawner, "KILL_GRACE_S", 1.0)
    pids, raised = tmp_path / "pids", []

    def call():
        try:
            spawner.run([sys.executable, "-c", SLEEPER, str(pids)], 5)
        except subprocess.TimeoutExpired:
            raised.append(time.monotonic() - start)

    start = time.monotonic()
    caller = threading.Thread(target=call, daemon=True)  # a thread: before the fix this never came back
    caller.start()
    [child] = _pids(pids)
    os.kill(proc.pid, signal.SIGSTOP)
    caller.join(30)
    assert raised and raised[0] >= 5
    proc.kill()  # its zombie child can be reaped now
    assert _gone(child)


def test_a_launch_the_worker_gave_up_on_is_ended(attached, tmp_path):
    """Prism 3d14d25bbaf5: the spawner launched the check but answered too late, so two copies ran."""
    spawner, proc = attached
    pids = tmp_path / "pids"
    os.kill(proc.pid, signal.SIGSTOP)
    with tempfile.TemporaryFile() as err:
        assert spawner.spawn([sys.executable, "-c", SLEEPER, str(pids)], dict(os.environ), err, timeout=0.2) is None
    os.kill(proc.pid, signal.SIGCONT)
    proc.wait(30)
    # Killed at birth, or after it wrote its pid.
    assert not pids.exists() or all(_gone(int(pid)) for pid in pids.read_text().split())


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGSTOP])
def test_a_judge_is_reported_stopped_only_when_it_is_gone(attached, tmp_path, sig):
    """Prism 68b6d0a282e6: with the spawner killed the judge read as exited and its fence was dropped while it still
    ran; with the spawner stopped the fence was never dropped and every later judge got cleanup_pending."""
    from hermes_cli import goal_judge_chain as judge

    spawner, proc = attached
    pids, home = tmp_path / "pids", str(tmp_path)
    with tempfile.TemporaryFile() as err:
        child = spawner.popen([sys.executable, "-c", SLEEPER, str(pids)], err)
        [pid] = _pids(pids)
        os.kill(proc.pid, sig)
        if sig == signal.SIGKILL:
            proc.wait()
        with pytest.raises(subprocess.TimeoutExpired):
            child.communicate(b"", 0.5)
        assert child.returncode is None and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        assert judge._stop(child, home, time.monotonic() + judge._REAP_GRACE, threading.Event()) is True
        assert child.returncode == -9 and home not in judge._CLEANUPS
        assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE


def test_an_exit_status_counts_before_the_spawner_closes_the_pipe(tmp_path):
    """Prism 6e91430b638c: the wait read to EOF, so a spawner that stalled after the status held it forever."""
    from agent import shell_hook_spawner as spawner

    r, w = os.pipe()
    os.write(w, b"3")
    with os.fdopen(r, "rb") as status:
        assert spawner.SpawnedProcess(os.getpid(), psutil.Process(), None, None, status).wait(5) == 3
    os.close(w)


def test_a_launch_queued_past_its_limit_is_not_sent(attached, tmp_path):
    """Prism 2bb88fb21ed3: the wait behind another thread's launch did not count."""
    spawner, _ = attached
    start = time.monotonic()
    with spawner._lock, pytest.raises(subprocess.TimeoutExpired):
        spawner.run([sys.executable, "-c", SLEEPER, str(tmp_path / "pids")], 1)
    assert 1 <= time.monotonic() - start < 4
    assert not (tmp_path / "pids").exists()


def test_a_spawner_that_cannot_report_exits_does_not_keep_the_process(monkeypatch, tmp_path):
    """Prism 4e97df34a555: the reporter thread failed to start and the caller waited for a status forever."""
    from agent import shell_hook_spawner as real

    code = ("import runpy,sys,threading\n"
            "def no_thread(self): raise RuntimeError(\"can't start new thread\")\n"
            "threading.Thread.start = no_thread\n"
            f"runpy.run_path({real.__file__!r}, run_name='__main__')\n")
    spawner, proc, ours = _attach(monkeypatch, "-c", code)
    try:
        got = spawner.run([sys.executable, "-c", "import os,sys;print(os.getppid());sys.exit(3)"], 30)
    finally:
        proc.kill()
        proc.wait()
        ours.close()
    assert (got.returncode, got.stdout) == (3, f"{os.getpid()}\n")  # a plain child of this process


def test_run_works_when_the_worker_cannot_start_a_thread(attached, monkeypatch):
    spawner, proc = attached

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    got = spawner.run([sys.executable, "-c", "import os,sys;print(os.getppid());sys.exit(3)"], 30)
    assert (got.returncode, got.stdout) == (3, f"{proc.pid}\n")


@pytest.mark.parametrize("with_spawner", [True, False])
def test_an_interrupt_ends_the_check(attached, monkeypatch, tmp_path, with_spawner):
    """Prism 6b5132cb86fa: the check has its own process group, so Ctrl-C did not reach it."""
    spawner, _ = attached
    if not with_spawner:
        monkeypatch.setattr(spawner, "_sock", None)
    pids = tmp_path / "pids"
    threading.Thread(target=lambda: (_pids(pids), os.kill(os.getpid(), signal.SIGINT)), daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        spawner.run([sys.executable, "-c", SLEEPER, str(pids)], 60)
    [pid] = _pids(pids)
    assert _gone(pid)


def test_an_interrupt_right_after_the_launch_ends_the_check(attached, monkeypatch, tmp_path):
    """Prism 30c8ad01941a: the launch was acknowledged, but the caller had no handle yet to end the check with."""
    spawner, _ = attached
    pids = tmp_path / "pids"

    def interrupted(*args):
        _pids(pids)  # it is running
        raise KeyboardInterrupt

    monkeypatch.setattr(spawner, "SpawnedProcess", interrupted)
    with pytest.raises(KeyboardInterrupt):
        spawner.run([sys.executable, "-c", SLEEPER, str(pids)], 60)
    [pid] = _pids(pids)
    assert _gone(pid)


# --- a check that did not start or whose exit was lost is not a pass ------------------------------

def _refusals(monkeypatch, tmp_path, stub):
    from hermes_cli import kanban_db, kanban_open_pr

    script = tmp_path / "landable.py"
    script.write_text(stub, encoding="utf-8")
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    return kanban_db._pre_pr_refusals(kanban_open_pr.extract_pr_refs("https://github.com/o/r/pull/7"),
                                      task_id="t_x", worker="")


REFUSE = "import json,sys\nprint(json.dumps({'landable': False, 'text': 'refused: no proof'}), flush=True)\n"


def test_pre_pr_check_runs_from_a_deleted_cwd(attached, monkeypatch, tmp_path):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert _refusals(monkeypatch, tmp_path, REFUSE + "sys.exit(1)\n") == [("o/r#7", "refused: no proof")]


@pytest.mark.parametrize("verdict, want", [
    pytest.param(REFUSE, "refused: no proof", id="refusal_printed"),
    pytest.param("import sys\n", "not checked: the check was killed", id="no_verdict")])
def test_pre_pr_check_whose_spawner_was_killed_is_refused(attached, monkeypatch, tmp_path, verdict, want):
    """The exit status is lost with the spawner: a printed refusal still counts, and no verdict is not a pass."""
    _, proc = attached
    kill = f"import os,time\nos.kill({proc.pid}, 9)\ntime.sleep(0.5)\nsys.exit(1)\n"
    [(pr, text)] = _refusals(monkeypatch, tmp_path, verdict + kill)
    assert pr == "o/r#7" and want in text


@pytest.mark.parametrize("error", [OSError("no pipes"), RuntimeError("can't start new thread")])
def test_pre_pr_check_that_could_not_start_is_refused(monkeypatch, tmp_path, error):
    from agent import shell_hook_spawner as spawner

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(spawner, "run", fail)
    [(pr, text)] = _refusals(monkeypatch, tmp_path, REFUSE)
    assert pr == "o/r#7" and f"not checked: the check could not start ({error})" in text
