"""The next script runner starts when a drain begins, not when it ends (t_3d891c85)."""

from __future__ import annotations

import signal
import subprocess
import sys

import pytest

from cron import lanes
from tests.cron.test_cron_script_runner import (  # noqa: F401 - fixtures
    HARNESS, REPO_ROOT, _child_env, _clear_scheduler_shutdown, _cli_rc, _hb, _job, _rows, _script, _wait_for,
    procs, root)
from hermes_cli import cron_runner_parent
from hermes_cli.cron_runner_parent import RunnerParent

pytestmark = pytest.mark.platforms("posix")

_PARENT = """
import signal, sys, os
from hermes_cli.cron_runner_parent import RunnerParent
parent = RunnerParent([sys.executable, sys.argv[1]], os.environ)
signal.signal(signal.SIGTERM, parent.request_stop)
sys.exit(parent.run())
"""


@pytest.mark.slow_test(180, reason="real runner subprocesses")
@pytest.mark.parametrize("end", [signal.SIGTERM, signal.SIGKILL])
def test_the_next_runner_owns_the_lane_while_the_old_one_finishes_its_script(
        root, tmp_path, procs, end):  # health: allow F811 -- pytest fixtures
    release, skew, log = tmp_path / "release", tmp_path / "skew", tmp_path / "runner.log"
    _script(root, "long.sh", f"while [ ! -e {release} ]; do sleep 0.1; done")
    _script(root, "quick.sh", "true")
    long_job = _job(root, "long", "long.sh")
    with open(log, "a", encoding="utf-8") as fh:
        parent = subprocess.Popen(
            [sys.executable, "-c", _PARENT, str(HARNESS)], cwd=REPO_ROOT, stdin=subprocess.DEVNULL,
            stdout=fh, stderr=fh, start_new_session=True,
            env=_child_env(root, RUNNER_HARNESS_CYCLE_S=1, RUNNER_HARNESS_SKEW=skew))
    procs.append(parent)

    def running():
        return [r for r in _rows(root) if r["job_id"] == long_job["id"] and r["status"] == "running"]

    old = _wait_for(running, 90, what="the long script")[0]["pid"]
    skew.touch()
    _wait_for(lambda: lanes.read_runner_heartbeat(root, old), 30, what="the old runner's drain")
    skew.unlink()  # the next runner boots on the code on disk
    quick = _job(root, "quick", "quick.sh")
    ran = _wait_for(lambda: [r for r in _rows(root) if r["job_id"] == quick["id"]
                             and r["status"] == "completed"], 60, what="a start during the drain")
    new = ran[0]["pid"]
    assert new != old and running()
    # Over several drain cycles of the old runner the gateway keeps off the lane.
    beat = lanes.read_runner_heartbeat(root, old)["at"]
    for _ in range(3):
        _wait_for(lambda: lanes.read_runner_heartbeat(root, old)["at"] > beat, 20, what="a drain cycle")
        beat = lanes.read_runner_heartbeat(root, old)["at"]
        assert _hb(root)["pid"] == new and lanes.runner_progressing(root)
    # The old runner's long run keeps its exemption from the wedged-claim reap.
    assert lanes.lane_peer(old, lanes.read_runner_heartbeat(root, old)["pid_start"], root)

    release.touch()
    _wait_for(lambda: lanes.read_runner_heartbeat(root, old) is None, 60, what="the old runner's exit")
    assert [r["status"] for r in _rows(root) if r["job_id"] == long_job["id"] and r["pid"] == old] == ["completed"]
    assert parent.poll() is None and lanes.runner_progressing(root)

    pid_start = _hb(root)["pid_start"]
    parent.send_signal(end)
    assert parent.wait(40) == (0 if end == signal.SIGTERM else -signal.SIGKILL)
    _wait_for(lambda: not lanes.runner_pid_alive(new, pid_start), 40, what="the runner's exit")
    assert "reason=unrecorded" not in log.read_text(encoding="utf-8")


def test_cron_runner_starts_the_parent(monkeypatch):
    import hermes_cli.main as cli_main

    called = []
    monkeypatch.setattr(cron_runner_parent, "main", lambda: called.append(True) or 0)
    monkeypatch.delenv(cron_runner_parent.LINK_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", ["hermes", "cron", "runner"])
    assert _cli_rc(cli_main) in (0, None) and called == [True]


def _fake(tmp_path, *bodies):
    """A runner command whose nth start runs ``bodies[n]`` with ``link`` bound."""
    starts = tmp_path / "starts"
    code = ("import sys, time; from pathlib import Path\n"
            "from hermes_cli.cron_runner_parent import take_link\n"
            f"link = take_link(); starts = Path({str(starts)!r})\n"
            "n = len(starts.read_text()) if starts.exists() else 0\n"
            "starts.write_text('x' * (n + 1))\n"
            f"exec({list(bodies)!r}[n])\n")
    return [sys.executable, "-c", code], starts


def test_a_runner_that_ends_alone_ends_the_parent_with_its_code(tmp_path):
    """launchd and its crash-loop watch keep seeing the runner's own exit code."""
    command, starts = _fake(tmp_path, "sys.exit(70)")
    assert RunnerParent(command, _child_env(tmp_path)).run() == 70
    assert starts.read_text() == "x"


def test_a_next_runner_that_crashes_is_started_again_and_the_drain_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(cron_runner_parent, "RESPAWN_S", 0.1)
    done = tmp_path / "third"
    drain = (f"link.draining()\nwhile not Path({str(done)!r}).exists(): time.sleep(0.05)\n"
             f"Path({str(tmp_path / 'drained')!r}).touch()")
    command, starts = _fake(tmp_path, drain, "sys.exit(1)",
                            f"Path({str(done)!r}).touch()\ntime.sleep(1)\nsys.exit(78)")
    assert RunnerParent(command, _child_env(tmp_path)).run() == 78
    assert starts.read_text() == "xxx" and (tmp_path / "drained").exists()


def _parent_knob(home, value):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(f"cron:\n  script_runner:\n    parent: {value}\n", encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home" / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.mark.parametrize("value,parent", [
    ("false", False), ("true", True), ("'false'", True), ("0", True), ("null", True), ("[", True)])
def test_only_a_boolean_false_runs_the_runner_without_the_parent(home, monkeypatch, capfd, value, parent):
    import hermes_cli.main as cli_main
    from cron import script_runner

    _parent_knob(home, value)
    called = []
    monkeypatch.setattr(cron_runner_parent.RunnerParent, "run", lambda self: called.append("parent") or 0)
    monkeypatch.setattr(cron_runner_parent.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(script_runner, "main", lambda argv: called.append("runner") or 0)
    monkeypatch.delenv(cron_runner_parent.LINK_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", ["hermes", "cron", "runner"])
    assert _cli_rc(cli_main) in (0, None) and called == ["parent" if parent else "runner"]
    assert "cron runner parent:" not in capfd.readouterr().err


def test_a_drain_after_the_switch_is_off_starts_no_runner_and_ends_with_its_code(home, tmp_path, capfd):
    """The knob is read at the drain, not at the parent's start."""
    config = home / "config.yaml"
    _parent_knob(home, "true")
    off = (f"Path({str(config)!r}).write_text('cron: {{script_runner: {{parent: false}}}}')\n"
           "link.draining()\ntime.sleep(1.5)\nsys.exit(7)")
    command, starts = _fake(tmp_path, off, "sys.exit(1)")
    assert RunnerParent(command, _child_env(home)).run() == 7
    assert starts.read_text() == "x"
    assert "no next runner" in capfd.readouterr().err


def test_with_the_switch_off_an_older_drain_does_not_bring_a_runner_back(home, tmp_path, monkeypatch):
    """The current runner ends while one from before the switch still finishes its scripts."""
    monkeypatch.setattr(cron_runner_parent, "RESPAWN_S", 0.1)
    config, second_ended = home / "config.yaml", tmp_path / "second"
    _parent_knob(home, "true")
    older = (f"link.draining()\nwhile not Path({str(second_ended)!r}).exists(): time.sleep(0.05)\n"
             "time.sleep(2)")
    second = (f"Path({str(config)!r}).write_text('cron: {{script_runner: {{parent: false}}}}')\n"
              f"link.draining()\ntime.sleep(1)\nPath({str(second_ended)!r}).touch()\nsys.exit(7)")
    command, starts = _fake(tmp_path, older, second, "sys.exit(1)")
    assert RunnerParent(command, _child_env(home)).run() == 7
    assert starts.read_text() == "xx"
