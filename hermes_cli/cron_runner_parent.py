"""Parent process of the cron script runner: ``hermes cron runner`` (t_3d891c85).

launchd runs one process per label. When that process was the runner itself, a code-skew drain kept the
next runner from starting until the last script ended (up to 2 h), and the gateway ran the script lane
late meanwhile (2026-12-30: 113 of 542 runs late by more than their interval). Here launchd's process
only starts runners (``cron/script_runner.py``): one whose drain begins says so on its pipe and the next
one starts at once, on the code now on disk, while the old one finishes its scripts.

Everything launchd acts on stays as it was: a runner that ends with no other one draining ends this
process with the same exit code. The parent imports nothing from ``cron/`` and runs no job. It keeps the
code it booted on until the service itself restarts.

Off switch: ``cron.script_runner.parent: false`` (``enabled``, t_0e479263).
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import List, Mapping, NamedTuple, Optional, Sequence

LINK_ENV = "_HERMES_CRON_RUNNER_LINK"  # "<parent pid>:<pipe fd>", set for a runner child only
# launchd's own throttle for a job that keeps exiting.
RESPAWN_S = 10.0
# Inside the plist's 30 s ExitTimeOut; a runner waits 20 s for its scripts to record.
STOP_WAIT_S = 28.0
_POLL_S = 0.5


def enabled() -> bool:
    """``cron.script_runner.parent`` from the PROCESS home's ``config.yaml``: False only for a YAML
    boolean ``false``. ``hermes cron runner`` reads it before it becomes the parent, and the parent before
    it starts a runner beside a draining one."""
    try:
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_constants import get_process_hermes_home

        cfg = load_user_config_effective(get_process_hermes_home() / "config.yaml")
        return cfg["cron"]["script_runner"]["parent"] is not False
    except Exception:  # health: allow BLE001 -- a config that cannot be read, or has no such key, is the default
        return True


class ParentLink(NamedTuple):
    pid: int
    fd: int

    def draining(self) -> None:
        """Ask the parent for the next runner."""
        try:
            os.write(self.fd, b"d")
        except OSError:
            pass  # the parent is gone: ``alive`` ends this runner

    def alive(self) -> bool:
        return os.getppid() == self.pid


def take_link() -> Optional[ParentLink]:
    """This runner's link to its parent, removed from the environment its scripts inherit. None for a
    runner started without a parent."""
    raw = os.environ.pop(LINK_ENV, None)
    if raw is None:
        return None
    pid, fd = raw.split(":")
    os.set_inheritable(int(fd), False)
    return ParentLink(int(pid), int(fd))


@dataclass
class _Runner:
    proc: subprocess.Popen
    fd: int


def _say(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} cron runner parent: {message}", file=sys.stderr, flush=True)


class RunnerParent:
    """``current`` owns the script lane; ``draining`` only finish what they started."""

    def __init__(self, command: Sequence[str], env: Mapping[str, str]):
        self._command = list(command)
        self._env = dict(env)
        self.current: Optional[_Runner] = None
        self.draining: List[_Runner] = []
        self._stopping = False

    def _start(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            proc = subprocess.Popen(self._command, stdin=subprocess.DEVNULL, pass_fds=(write_fd,),
                                    env={**self._env, LINK_ENV: f"{os.getpid()}:{write_fd}"})
        except OSError:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        self.current = _Runner(proc, read_fd)
        _say(f"started runner pid {proc.pid}; {len(self.draining)} draining")

    def request_stop(self, *_signal_args) -> None:
        self._stopping = True

    @staticmethod
    def _drain_announced(runner: _Runner) -> bool:
        ready, _, _ = select.select([runner.fd], [], [], _POLL_S)
        return bool(ready) and os.read(runner.fd, 1) == b"d"

    def _reap_draining(self) -> None:
        for runner in [r for r in self.draining if r.proc.poll() is not None]:
            self.draining.remove(runner)
            os.close(runner.fd)
            _say(f"drained runner pid {runner.proc.pid} ended: code {runner.proc.returncode}")

    def run(self) -> int:
        """Until a stop signal, or a runner's end with no other one left. Returns the exit code."""
        code, start_at = 0, 0.0
        while not self._stopping:
            if self.current is None and time.monotonic() >= start_at:
                if self.draining and not enabled():
                    start_at = time.monotonic() + RESPAWN_S
                else:
                    try:
                        self._start()
                    except OSError as exc:
                        _say(f"runner start failed: {exc}")
                        code, start_at = 1, time.monotonic() + RESPAWN_S
            if self.current is None:
                time.sleep(_POLL_S)
            elif self._drain_announced(self.current):
                if enabled():
                    self.draining.append(self.current)
                    self.current, start_at = None, 0.0
                else:  # it stays ``current``: its end ends this process, and launchd starts the direct runner
                    _say(f"runner pid {self.current.proc.pid} draining; cron.script_runner.parent is false: "
                         "no next runner")
            self._reap_draining()
            if self.current is not None and self.current.proc.poll() is not None:
                code = self.current.proc.returncode
                _say(f"runner pid {self.current.proc.pid} ended: code {code}")
                os.close(self.current.fd)
                self.current, start_at = None, time.monotonic() + RESPAWN_S
            if self.current is None and start_at and not self.draining:
                return code if code >= 0 else 128 - code
        return self._stop_all()

    def _stop_all(self) -> int:
        runners = [*self.draining, *([self.current] if self.current else [])]
        for runner in runners:
            runner.proc.terminate()  # no-op once reaped
        deadline = time.monotonic() + STOP_WAIT_S
        for runner in runners:
            try:
                runner.proc.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _say(f"runner pid {runner.proc.pid} still running {STOP_WAIT_S:.0f} s after SIGTERM")
        return 0


def main() -> int:
    from hermes_cli.env_loader import launch_environ

    # The launch environment, not ``os.environ``: a value this process read from ``.env`` at its own
    # start must not reach a runner started days later.
    parent = RunnerParent([sys.executable, "-m", "hermes_cli.main", "cron", "runner"], launch_environ())
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):  # windows-footgun: ok — POSIX-only runner (macOS LaunchAgent)
        signal.signal(signum, parent.request_stop)
    return parent.run()
