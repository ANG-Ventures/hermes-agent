"""An update killed after it booted a launchd gateway out must end with the job loaded again.

Real processes: the updater, the guard's shell and the signals. Only ``launchctl`` is a stand-in, which keeps its jobs
in a folder and runs what a plist says.
"""
import json
import os
import plistlib
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.live_system_guard_bypass]
LABEL, DOMAIN = "ai.hermes.gateway", "gui/501"
ROOT = Path(__file__).resolve().parents[2]

LAUNCHCTL = """#!{python}
import os, pathlib, plistlib, signal, subprocess, sys
jobs = pathlib.Path({jobs!r})
verb, args = sys.argv[1], sys.argv[2:]
with open(jobs / "calls", "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
if verb == "bootstrap":
    job = plistlib.loads(pathlib.Path(args[1]).read_bytes())
    entry = jobs / (job["Label"] + ".job")
    if entry.exists():
        sys.exit(5)
    child = subprocess.Popen(job["ProgramArguments"], start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    entry.write_text(str(child.pid))
    sys.exit(0)
if verb == "list" and not args:
    sys.exit(0)
entry = jobs / (args[-1].rpartition("/")[2] + ".job")
if not entry.exists():
    sys.exit(113)
pid = int(entry.read_text())
if verb == "print":
    print("\\tstate = running\\n\\tpid = %d" % pid)
elif verb == "list":
    print('"PID" = %d;' % pid)
elif verb == "bootout":
    entry.unlink()
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
"""

UPDATER = """
import os, signal, sys, time
from pathlib import Path
where, plist, pid, checkout = sys.argv[1], sys.argv[2], int(sys.argv[3]), Path(sys.argv[4])
from hermes_cli import _early_recovery, gateway as gw, update_cmd_commit, update_cmd_posix_pause as pause, update_completion
from hermes_cli import update_launchd_guard as guard, update_pause_record as record
from hermes_cli.update_cmd_pause_gate import _checkout_move
record.install_root = lambda: checkout
guard.POLL_S, guard.CHILD_GRACE_S, guard.SETTLE_S = 1, 2, 3
job = {"kind": "launchd", "label": "ai.hermes.gateway", "domain": "gui/501", "plist": plist, "pid": pid, "home": None}

def die(*_a, **_k):
    os.kill(os.getpid(), signal.SIGKILL)

if where == "guard loaded, job not booted out":
    arm = guard.arm
    guard.arm = lambda *a: (arm(*a), die())
token = {**pause._empty_token(), "resume_needed": True, "posix_units": [job]}
if where in ("in the pull", "in the stash restore"):
    record.record_pause(token, None, [])
pause._stop_job(job)
if where == "job booted out":
    die()
pre, target = sys.argv[5:]
update_cmd_commit.arm_tree_move(["git"], checkout, pre=pre, target=target, stash=None)
if where == "in the pull":
    (checkout / "a.py").write_text("new = 1\\n")
    die()
_early_recovery.interrupted_pull_marker(checkout).unlink()  # as _pull_updates does once git returned
if where == "in the stash restore":
    with _checkout_move(token, target):
        die()
if where == "code moved":
    die()
if where == "completion child outlives the updater":
    import threading
    (checkout / "hermes_cli").mkdir()
    (checkout / "hermes_cli" / "update_completion.py").write_text("import time; time.sleep(600)")
    owners = guard._armed["ai.hermes.gateway"]
    def watch():
        while len(owners.read_text().splitlines()) < 2:
            time.sleep(0.05)
        (checkout / "child").write_text(owners.read_text().splitlines()[1])
        die()
    threading.Thread(target=watch).start()
    update_completion.run_completion({"source": str(checkout), "home": str(checkout), "receipt": {"update_id": "u"}})
gw._launchctl_bootstrap = die
gw.get_launchd_label = lambda: "another"
pause._start_job(job)
"""


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True, encoding="utf-8",
                          timeout=60).stdout.strip()


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A launchd that runs the gateway job, and ``update(where)``: an updater that is killed there."""
    jobs, bin_dir, home, checkout = (tmp_path / name for name in ("jobs", "bin", "home", "checkout"))
    for folder in (jobs, bin_dir, home, checkout):
        folder.mkdir()
    launchctl = bin_dir / "launchctl"
    launchctl.write_text(LAUNCHCTL.format(python=sys.executable, jobs=str(jobs)), encoding="utf-8")
    launchctl.chmod(0o755)
    commits = []
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
        _git(checkout, *args)
    for body in ("new = 1\n", "old = 1\n"):
        for name in ("a.py", "b.py"):
            (checkout / name).write_text(body, encoding="utf-8")
        _git(checkout, "add", "-A")
        _git(checkout, "commit", "-qm", body)
        commits.append(_git(checkout, "rev-parse", "HEAD"))
    plist = tmp_path / f"{LABEL}.plist"
    plist.write_bytes(plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/sleep", "600"]}))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    subprocess.run(["launchctl", "bootstrap", DOMAIN, str(plist)], check=True, timeout=30)

    class Host:
        def __init__(self):
            self.jobs, self.home, self.checkout, self.plist = jobs, home, checkout, plist
            self.log = home / "logs" / "launchd-reload.log"

        def loads(self):
            return (jobs / "calls").read_text(encoding="utf-8").count(f"bootstrap {DOMAIN} {plist}\n")

        def pid(self, label=LABEL):
            entry = jobs / f"{label}.job"
            return int(entry.read_text()) if entry.exists() and entry.read_text() else None

        def guards(self):
            return [entry.stem for entry in jobs.glob("com.nousresearch.hermes.update-guard.*.job")]

        def update(self, where):
            return subprocess.Popen(
                [sys.executable, "-c", textwrap.dedent(UPDATER), where, str(plist), str(self.pid()), str(checkout),
                 commits[1], commits[0]],
                cwd=ROOT, stdin=subprocess.DEVNULL, start_new_session=True,
                env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join([str(ROOT), *sys.path])})

    yield Host()
    pids = [int(entry.read_text()) for entry in jobs.glob("*.job")]
    if (checkout / "child").exists():
        pids.append(int((checkout / "child").read_text().split("|")[0]))
    for pid in pids:
        try:
            os.killpg(pid, signal.SIGKILL)  # windows-footgun: ok — POSIX-only test
        except OSError:
            pass


@pytest.mark.parametrize("where", [
    "guard loaded, job not booted out", "job booted out", "code moved", "completion child outlives the updater",
    "restart begins"])
def test_an_update_killed_at_any_point_ends_with_a_loaded_job(host, where):
    first = host.pid()
    updater = host.update(where)
    assert updater.wait(timeout=60) == -signal.SIGKILL, "premise: the update was killed"  # windows-footgun: ok — POSIX-only test
    wait_until(lambda: host.pid() is not None and not host.guards(), timeout=60)
    assert (host.pid() == first) == (where == "guard loaded, job not booted out")
    assert list((host.home / "update-guard").iterdir()) == [], "the guard removed itself"


#: What the next ``hermes`` command does first: the launch repair, then the paused gateways' recovery.
NEXT_COMMAND = """
import sys
from pathlib import Path
from hermes_cli import _early_recovery, gateway as gw, update_pause_record as record
checkout = Path(sys.argv[1])
record.install_root = lambda: checkout
gw.get_launchd_label = lambda: "another"
_early_recovery.restore_interrupted_pull(checkout)
record.recover(["status"])
"""


@pytest.mark.parametrize("where", ["in the pull", "in the stash restore"])
def test_an_update_killed_while_the_code_moves_leaves_the_gateway_down_until_the_next_command(host, tmp_path, where):
    """The dead updater's git may still be writing, so a gateway loaded now could import old and new modules."""
    assert host.update(where).wait(timeout=60) == -signal.SIGKILL, "premise: the update was killed"  # windows-footgun: ok — POSIX-only test
    wait_until(lambda: not host.guards(), timeout=60)
    assert host.pid() is None and host.loads() == 1, "only the test itself loaded the job"
    lines = host.log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "the gateway is left down; run `hermes update`" in lines[0]
    assert list((host.home / "update-guard").iterdir()) == []
    subprocess.run([sys.executable, "-c", NEXT_COMMAND, str(host.checkout)], cwd=ROOT, check=True, timeout=90,
                   env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join([str(ROOT), *sys.path])})
    assert host.pid() is not None and host.loads() == 2
    assert {(host.checkout / name).read_text(encoding="utf-8") for name in ("a.py", "b.py")} == {"old = 1\n"}


def _guard(monkeypatch):
    from hermes_cli import update_launchd_guard as guard
    monkeypatch.setattr(guard, "POLL_S", 1)
    monkeypatch.setattr(guard, "SETTLE_S", 4)
    monkeypatch.setattr(guard, "_armed", {})
    return guard


def test_the_guard_waits_while_the_update_lives_and_loads_nothing_once_disarmed(host, monkeypatch):
    guard = _guard(monkeypatch)
    guard.arm(LABEL, DOMAIN, host.plist)
    subprocess.run(["launchctl", "bootout", f"{DOMAIN}/{LABEL}"], check=True, timeout=30)
    log = host.jobs / "calls"
    seen = len(log.read_text().splitlines())
    time.sleep(2.5)  # health: allow HX013 -- two polls of a guard that must do nothing
    assert len(log.read_text().splitlines()) == seen and host.pid() is None
    guard.disarm(LABEL)
    assert host.guards() == [] and host.pid() is None and list((host.home / "update-guard").iterdir()) == []


def test_a_new_update_replaces_the_guard_of_a_killed_one(host, monkeypatch):
    guard = _guard(monkeypatch)
    left = host.home / "update-guard" / f"{LABEL}.1.plist"
    left.parent.mkdir()
    own = f"{guard.LABEL_PREFIX}{left.stem}"
    left.write_bytes(plistlib.dumps({"Label": own, "ProgramArguments": ["/bin/sh", "-c", "sleep 600", "x", DOMAIN]}))
    subprocess.run(["launchctl", "bootstrap", DOMAIN, str(left)], check=True, timeout=30)
    guard.arm(LABEL, DOMAIN, host.plist)
    assert host.guards() == [f"{guard.LABEL_PREFIX}{LABEL}.{os.getpid()}"] and not left.exists()
    guard.disarm(LABEL)


def test_without_a_guard_the_job_is_not_booted_out(host, monkeypatch):
    from hermes_cli import update_cmd_posix_pause as pause
    guard = _guard(monkeypatch)

    def refuse(*_a):
        raise guard.GuardError("Bootstrap failed: 5")
    monkeypatch.setattr(guard, "arm", refuse)
    first = host.pid()
    with pytest.raises(pause.PauseRefused, match="stays loaded"):
        pause._stop_job({"kind": "launchd", "label": LABEL, "domain": DOMAIN, "plist": str(host.plist), "pid": first})
    assert host.pid() == first


def test_a_job_the_guard_loaded_is_kept_by_the_next_recovery(host, monkeypatch):
    """The pause record of the killed update is still owed: loading the job again would boot the new gateway out."""
    from hermes_cli import gateway as gw, update_cmd_posix_pause as pause
    monkeypatch.setattr(gw, "_locate_launchd_gateway_service", lambda label: (DOMAIN, host.pid()))
    monkeypatch.setattr(gw, "_launchctl_bootstrap", lambda *a, **k: pytest.fail("the job was loaded a second time"))
    monkeypatch.setattr(pause, "_RESTARTED", {"units": set(), "labels": set(), "pids": set()})
    token = {**pause._empty_token(), "resume_needed": True, "posix_units": [
        {"kind": "launchd", "label": LABEL, "domain": DOMAIN, "plist": str(host.plist), "pid": 1}]}
    pause.resume_paused_set(token)
    assert token["posix_units"] == [] and token["resume_needed"] is False
    assert pause.already_restarted()["labels"] == set(), "it may run the old code: the fleet restart must still drain it"


def test_a_gateway_another_repairer_loaded_ends_the_guard(host, monkeypatch):
    """A host can have its own watchdog that loads an unloaded gateway job while the guard waits."""
    guard = _guard(monkeypatch)
    updater = subprocess.Popen(["/bin/sleep", "600"], stdin=subprocess.DEVNULL)
    try:
        monkeypatch.setattr(guard.os, "getpid", lambda: updater.pid)
        guard.arm(LABEL, DOMAIN, host.plist)
        subprocess.run(["launchctl", "bootout", f"{DOMAIN}/{LABEL}"], check=True, timeout=30)
        subprocess.run(["launchctl", "bootstrap", DOMAIN, str(host.plist)], check=True, timeout=30)
        theirs = host.pid()
    finally:
        updater.kill()
        updater.wait()
    wait_until(lambda: not host.guards(), timeout=60)
    assert host.pid() == theirs and host.loads() == 2, "the test's two loads, none by the guard"
    assert not host.log.exists() and list((host.home / "update-guard").iterdir()) == []


def test_a_job_that_is_still_being_booted_out_is_not_taken_for_loaded(host, monkeypatch):
    """launchd lists a job until its process has exited; the bootout a killed update sent completes after it."""
    guard = _guard(monkeypatch)
    first = host.pid()
    monkeypatch.setattr(guard, "_born", lambda _pid: "an updater that is gone")
    guard.arm(LABEL, DOMAIN, host.plist)
    time.sleep(2.5)  # health: allow HX013 -- the guard sees the dying job as listed
    subprocess.run(["launchctl", "bootout", f"{DOMAIN}/{LABEL}"], check=True, timeout=30)
    wait_until(lambda: not host.guards(), timeout=60)
    assert host.pid() not in (None, first)


@pytest.mark.parametrize("lost_race", [False, True], ids=["bootout refused", "another repairer was faster"])
def test_the_guard_ends_with_exit_0_and_no_error_line(host, monkeypatch, lost_race):
    """KeepAlive starts a guard that exits non-zero again, every 5 seconds."""
    guard = _guard(monkeypatch)
    monkeypatch.setattr(guard, "_launchctl", lambda *_a: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(guard, "_born", lambda _pid: "an updater that is gone")
    guard.arm(LABEL, DOMAIN, host.plist)
    own = next((host.home / "update-guard").glob("*.plist"))
    command = plistlib.loads(own.read_bytes())["ProgramArguments"]
    subprocess.run(["launchctl", "bootout", f"{DOMAIN}/{LABEL}"], check=True, timeout=30)
    real = host.jobs.parent / "bin" / "launchctl"
    refusing = real.with_name("real-launchctl")
    real.rename(refusing)
    # The bootstrap that lost the race: the job is there by the time launchd answers, with an error.
    lost = f'"{refusing}" "$@"; echo "Bootstrap failed: 5: Input/output error" >&2; exit 5' if lost_race else f'exec "{refusing}" "$@"'
    real.write_text(f'#!/bin/sh\ncase "$1" in\n  bootout) exit 1 ;;\n  bootstrap) {lost} ;;\nesac\nexec "{refusing}" "$@"\n',
                    encoding="utf-8")
    real.chmod(0o755)
    assert subprocess.run(command, stdin=subprocess.DEVNULL, check=False, timeout=60).returncode == 0
    assert host.pid() is not None and list((host.home / "update-guard").iterdir()) == []
    assert [line for line in host.log.read_text(encoding="utf-8").splitlines() if "loading it" not in line] == []


def test_gateways_left_stopped_on_a_torn_checkout_lose_their_guard(host, monkeypatch):
    """The updater itself found the tree not whole: once it exits, the guard must not start a gateway on it."""
    from hermes_cli import update_cmd_windows, update_pause_record
    guard = _guard(monkeypatch)
    guard.arm(LABEL, DOMAIN, host.plist)
    monkeypatch.setattr(update_pause_record, "tree_is_whole", lambda _token: (False, "torn"))
    monkeypatch.setattr(update_pause_record, "sync", lambda _token: None)
    update_cmd_windows._resume_unless_torn({"pause_id": "p", "posix_units": [{"kind": "launchd", "label": LABEL}]})
    assert host.guards() == []
