"""t_0bc4cc90: a wait for the cron jobs lock that runs out names its holder, and no garbage collection runs in a section.

2026-12-31 on the Studio: 09:51, 10:44 and 10:51 each logged "another process is holding it" after 30 s. Each was one
full collection of the gateway (28-44 s, every thread stopped) that had started while a thread held the lock.
"""

import contextlib
import gc
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cron import jobs, jobs_lock_holder

fcntl = pytest.importorskip("fcntl")

_REPO_ROOT = str(Path(jobs.__file__).resolve().parent.parent)
_CHILD = """
import pathlib, sys, time
sys.path.insert(0, sys.argv.pop(1))
from cron import jobs
ready, release = map(pathlib.Path, sys.argv[1:3])
sys.argv[1:] = ["cron", "edit", "myjob", "--monitor-url", "https://example.test/hooks/demo-secret", "tellnobody"]

def pause_everything():
    with jobs._jobs_lock():
        ready.write_text("1")
        end = time.monotonic() + 60
        while not release.exists() and time.monotonic() < end:
            time.sleep(0.01)

pause_everything()
"""


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(jobs, "_JOBS_LOCK_TIMEOUT_SECONDS", 1.0)
    jobs.ensure_dirs()
    return tmp_path


def _wait_out(caplog) -> str:
    """The timeout line of one section entered while somebody else has the lock."""
    caplog.clear()
    with jobs._jobs_lock():
        assert jobs._jobs_lock_degraded()
    return next(r.getMessage() for r in caplog.records if "Timed out after" in r.getMessage())


@contextlib.contextmanager
def _taken_by_a_script():
    """The lock file taken directly, as the fleet's scripts do: no record."""
    with open(jobs._jobs_lock_file(), "a+", encoding="utf-8") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd


def test_a_timeout_names_the_process_and_call_site_that_hold_the_lock(store, tmp_path, caplog):
    ready, release, script = tmp_path / "ready", tmp_path / "release", tmp_path / "holder.py"
    script.write_text(_CHILD, encoding="utf-8")
    child = subprocess.Popen([sys.executable, str(script), _REPO_ROOT, str(ready), str(release)],
                             env={**os.environ, "HERMES_HOME": str(store)})
    try:
        end = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < end:
            time.sleep(0.01)
        assert ready.exists()
        record = jobs._jobs_lock_file().read_text(encoding="utf-8")
        line = _wait_out(caplog)
    finally:
        release.write_text("1")
        child.wait(60)
    assert f"pid {child.pid} " in line
    assert "holder.py cron edit)" in line
    assert not [private for private in ("myjob", "demo-secret", "tellnobody") if private in record + line]
    assert "MainThread" in line and " pause_everything" in line


def test_a_script_that_takes_the_file_itself_is_not_given_the_last_holders_name(store, caplog):
    with jobs._jobs_lock():
        assert str(os.getpid()) in jobs._jobs_lock_file().read_text(encoding="utf-8")
    with _taken_by_a_script():
        line = _wait_out(caplog)
    assert "Holder: unnamed" in line and str(os.getpid()) not in line


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_a_file_linked_from_the_lock_path_keeps_its_content(store, link):
    backup = store / "jobs-backup.json"
    backup.write_text("precious", encoding="utf-8")
    jobs._jobs_lock_file().unlink(missing_ok=True)
    link(backup, jobs._jobs_lock_file())
    with jobs._jobs_lock():
        assert not jobs._jobs_lock_degraded()
        assert backup.read_text(encoding="utf-8") == "precious"
    assert backup.read_text(encoding="utf-8") == "precious"


def test_the_record_of_a_killed_holder_does_not_name_the_next_one(store, caplog):
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait(60)
    with _taken_by_a_script() as fd:
        fd.write(json.dumps({"pid": gone.pid, "command": "x", "thread": "t", "site": "s", "at": 0.0}))
        fd.flush()
        line = _wait_out(caplog)
    assert "Holder: unnamed" in line and f"pid {gone.pid}, which has exited" in line


def test_the_long_holder_is_named_when_a_short_one_has_the_lock_at_the_deadline(store, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(jobs_lock_holder.time, "monotonic", lambda: clock[0])
    with _taken_by_a_script() as fd:
        def hold(thread, polls):
            named = threading.Thread(target=jobs_lock_holder.write_record, args=(fd.fileno(), jobs._jobs_lock_file(), None),
                                     name=thread)
            named.start()
            named.join()
            for clock[0] in polls:
                jobs_lock_holder.note_busy(fd.fileno())

        jobs_lock_holder.begin_wait()
        jobs_lock_holder.note_busy(fd.fileno())  # no record yet, as at the end of the wait
        hold("long", (0.5, 27.0))
        hold("short", (27.5, 29.5))
        jobs_lock_holder.clear_record(fd.fileno())
        clock[0] = 30.0
        jobs_lock_holder.note_busy(fd.fileno())
    line = jobs_lock_holder.describe_wait()
    assert "thread long" in line and "seen for 26.5s" in line and "2 other holder" in line


def test_a_collection_due_in_a_section_runs_after_the_release(store):
    """It stops every thread, so one that starts under the lock holds it for the whole pause."""
    held, before, was_on = [], gc.get_threshold(), gc.isenabled()
    lock_file = str(jobs._jobs_lock_file())
    Path(lock_file).touch()

    def note(phase, info):
        if phase != "start":
            return
        fd = os.open(lock_file, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(False)
        except OSError:
            held.append(True)
        finally:
            os.close(fd)

    gc.enable()
    gc.set_threshold(50, 2, 2)
    try:
        with jobs._jobs_lock():
            gc.callbacks.append(note)
            kept = [[i] for i in range(5000)]
            other = threading.Thread(target=lambda: [[i] for i in range(5000)])  # whoever sets it off
            other.start()
            other.join()
        kept += [[i] for i in range(5000)]
    finally:
        gc.callbacks.remove(note)
        gc.set_threshold(*before)
        if not was_on:
            gc.disable()
    assert held and not any(held)
