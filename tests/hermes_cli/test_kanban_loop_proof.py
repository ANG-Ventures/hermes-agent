"""What a pool host may call dead, and when it ends a run by itself (t_eba6037a): the supervisor as the run's reaper, a
host that slept past the run's limit, and the ring that brings a board call over without a wait."""

from __future__ import annotations

import os
import select
import signal
import statistics
import subprocess
import sys
import textwrap
import time

import pytest

from hermes_cli import kanban_loop_attach as loop_attach

from tests.hermes_cli.test_kanban_loop_reattach import (
    FENCE, _Conn, _alive, _attached, _bare_loop, _loop, _request, _send, _stop, _to_the_end, _working, _works)
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux"), pytest.mark.usefixtures("execution_from_env")]    # /proc, a subreaper

# Each process of the chain starts the next and exits. It is never in a list for longer than a moment.
_CHAIN = """
import os, sys, time
if os.fork():
    os._exit(0)
os.setsid()
for n in range(10 ** 9):
    if n % 50 == 0:
        with open(sys.argv[1], "w") as f:
            f.write(str(n))
    if os.fork():
        os._exit(0)
"""
_LEAVES = """
        chain = {chain!r}
        subprocess.Popen(["env", "-i", sys.executable, "-c", chain, {work!r} + ".chain"])
        with open({work!r} + ".left", "w") as f:        # and one that drops the run's name and its session
            f.write(str(subprocess.Popen(["env", "-i", "setsid", "sleep", "600"]).pid) + "\\n")
"""


def _runs_on(path):
    before = path.read_text(encoding="utf-8")
    time.sleep(1)               # health: allow HX013 -- whether it counts on is the question
    return path.read_text(encoding="utf-8") != before


def _leaving(tmp_path):
    return _working(tmp_path, more=textwrap.dedent(_LEAVES.format(chain=_CHAIN, work=str(tmp_path / "work"))).strip()
                    .replace("\n", "\n        "))


def test_without_a_cgroup_a_run_is_dead_only_once_its_supervisor_has_no_child_left(tmp_path):
    """A process that cleared its environment, and a chain of processes too quick for any list, both outlived the
    word "dead" on a host that gives a connection no cgroup (28 of 40 for the chain)."""
    script = _leaving(tmp_path)
    first, reader = _attached(tmp_path, script, start={"env": {}})
    try:
        _works(tmp_path, first, reader)
        chain, left = tmp_path / "work.chain", tmp_path / "work.left"
        wait_until(lambda: chain.exists() and left.exists() and left.read_text(encoding="utf-8").strip(), timeout=60)
        assert _runs_on(chain)
        first.kill()
        said, code = _stop(tmp_path)
        assert (said["dead"], said["proof"], code) == (True, "reaper", 0)
        assert not _alive(int(left.read_text(encoding="utf-8"))) and not _runs_on(chain)
    finally:
        first.kill()
        _stop(tmp_path)


@pytest.mark.parametrize(("name", "job", "kept"), [
    ("0a1b2c3d-7", "", False),
    ("0a1b2c3d-7", "env", True),        # what a command had systemd start is no process of the run
    ("0a1b2c3d-7", "cwd", True),
    ("0a1b2c3d-8", "", True),           # another run's
    ("0a1b", "", True),                 # a worker shell from before the folder was a run's own
    ("mine/0a1b2c3d-7", "", True),      # the right name, but not where the worker shell makes them
])
def test_a_run_that_ended_removes_its_own_temp_folder_and_no_other(tmp_path, monkeypatch, name, job, kept):
    temp = tmp_path / name
    (temp / "pytest-of-ace").mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(temp))
    script = _loop(tmp_path, """
        link.request("hello", home="/h", transcript="/h/state.db")
    """)
    # The job's cgroup is its own, as systemd would give it; every other process here is in the connection's.
    env = {"PATH": os.environ["PATH"], **({"X": f"/a:{temp}/deep"} if job == "env" else {})}
    other = subprocess.Popen(["sleep", "600"], env=env, cwd=temp if job == "cwd" else "/")
    apart = f"a.TEMP_ROOT = a.Path({str(tmp_path)!r}); a._cgroup = lambda pid: 'job' if pid == '{other.pid}' else 'connection'"
    try:
        first, reader = _attached(tmp_path, script, patch=apart, start={"env": {}})
        assert _request(reader)["op"] == "hello"
        _send(first, {"seq": 1, "answer": None})
        _to_the_end(first, reader)
        assert first.wait(60) == loop_attach.GONE
        if not kept:
            wait_until(lambda: not temp.exists(), timeout=30)
        assert (temp / "pytest-of-ace").exists() is kept
    finally:
        other.kill()
        other.wait()
        _stop(tmp_path)


def test_a_supervisor_that_cannot_end_what_is_left_gives_no_proof(tmp_path, monkeypatch):
    """No fall back to the weaker proof while the stronger one says no."""
    at = tmp_path / FENCE
    at.mkdir()
    (at / "adopts").touch()
    holds = subprocess.Popen([sys.executable, "-c", textwrap.dedent("""
        import fcntl, os, signal, sys, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, str(os.getpid()).encode())
        print("held", flush=True)
        time.sleep(600)
        """), str(at / "lock")], stdout=subprocess.PIPE)
    monkeypatch.setattr(loop_attach, "KILL_SECONDS", 0.5)
    try:
        assert holds.stdout.readline() == b"held\n"
        assert loop_attach.end_run(tmp_path, FENCE) is None and holds.poll() is None
    finally:
        holds.kill()
        holds.wait()


def test_a_host_that_wakes_past_the_limit_ends_the_run_before_its_supervisors_next_look(tmp_path):
    """A host suspended for longer than the limit woke with the run beside the card's next one until the supervisor
    looked round. It waits on a timer of the clock that goes on in a suspend: here its next look is ten minutes away."""
    slow = ('a._SUPERVISE = a._SUPERVISE.replace("supervise()", '
            '"import hermes_cli.kanban_loop_attach as m; m.WATCH_SECONDS = 6; m.IDLE_SECONDS = 600; supervise()")')
    script = _bare_loop(tmp_path, f"""
        import signal, time
        with open({str(tmp_path / "pid")!r}, "w") as f:
            f.write(str(os.getpid()) + "\\n")
        signal.pause()                                  # a loop that enforces nothing, as one that is frozen
    """)
    first, _reader = _attached(tmp_path, script, patch=slow, start={"env": {}})
    try:
        wait_until(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text(encoding="utf-8").strip(), timeout=60)
        loop = int((tmp_path / "pid").read_text(encoding="utf-8"))
        wait_until(lambda: not _alive(loop), timeout=60)
    finally:
        first.kill()
        _stop(tmp_path)


@pytest.mark.skipif(not hasattr(os, "timerfd_create"), reason="timer descriptors came with Python 3.13")
def test_the_timer_is_off_once_the_runs_directory_is_gone(tmp_path, monkeypatch):
    """It went off and nothing could take that back: every wait of the supervisor returned at once until its loop ended."""
    monkeypatch.setattr(loop_attach, "WATCH_SECONDS", 0)
    (tmp_path / "heard").touch()
    os.utime(tmp_path / "heard", (0, 0))            # its times are of the boot clock
    alarm = loop_attach._Alarm()
    try:
        alarm.at(tmp_path, 0)
        assert select.select([alarm.fd], [], [], 30)[0]
        (tmp_path / "heard").unlink()
        alarm.at(tmp_path, 0)
        assert not select.select([alarm.fd], [], [], 0.2)[0]
    finally:
        os.close(alarm.fd)


def test_a_board_call_does_not_wait_for_either_sides_next_look(tmp_path):
    """The median call took 52 ms on a healthy link, 44 of them two sleeps of the pollers. With the pollers at five
    seconds a call still comes back at once: each side rings for the other."""
    lazy = "a.POLL_SECONDS = 5"
    script = _bare_loop(tmp_path, """
        import time
        from hermes_cli import kanban_loop_attach as a
        a.POLL_SECONDS = 5
        link.watch()
        link.request("hello", home="/h", transcript="/h/state.db")
        for _ in range(20):
            began = time.monotonic()
            link.request("tick")
            print("took", time.monotonic() - began, flush=True)
    """)
    first, reader = _attached(tmp_path, script, patch=lazy, start={"env": {}})
    try:
        for seq in range(1, 22):
            assert _request(reader)["op"] in ("hello", "tick")
            _send(first, {"seq": seq, "answer": None})
        log = tmp_path / "host-home" / ".hermes-worker" / "loops" / FENCE / "log"
        wait_until(lambda: log.read_text(encoding="utf-8").count("took") == 20, timeout=60)
        took = [float(line.split()[1]) for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("took")]
        assert statistics.median(took) < 2.5
    finally:
        first.kill()
        _stop(tmp_path)


def test_a_process_that_is_not_a_runs_is_left_as_it_is(monkeypatch):
    from hermes_cli import kanban_loop_remote
    monkeypatch.delenv(loop_attach.FENCE_ENV, raising=False)
    before = subprocess.Popen.__init__, os.execve, os.posix_spawn
    kanban_loop_remote.carry_fence()
    assert (subprocess.Popen.__init__, os.execve, os.posix_spawn) == before
