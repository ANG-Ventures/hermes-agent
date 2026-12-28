"""A plist refresh cut off between unload and load is finished by the next install; a job stopped on purpose is not."""
import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from hermes_cli import gateway as gw
from hermes_cli import gateway_launchd, gateway_service_owner

LABEL = "ai.hermes.gateway"


class Cut(BaseException):
    """The process dies here."""


@pytest.fixture
def launchd(tmp_path, monkeypatch):
    """launchd with one job: ``pid`` is None while it is unloaded. ``cut`` kills the caller right after the unload."""
    plist = tmp_path / f"{LABEL}.plist"
    plist.write_text("<old/>", encoding="utf-8")
    job = SimpleNamespace(plist=plist, pid=os.getpid(), loads=0, cut=False, helpers={})

    def run(cmd, *_a, **_k):
        if cmd[1] == "bootout":
            job.pid = None
            if job.cut:
                raise Cut
        elif cmd[1] == "list" and cmd[2] != LABEL:
            if cmd[2] not in job.helpers:
                return SimpleNamespace(returncode=113, stdout="", stderr="")
            pid = job.helpers[cmd[2]]                # None: exited, still registered
            return SimpleNamespace(returncode=0, stdout=f'{{\n\t"PID" = {pid};\n}};' if pid else "{\n};", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def bootstrap(*_a, **_k):
        job.pid, job.loads = os.getpid(), job.loads + 1
        return True

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<new/>")
    monkeypatch.setattr(gw, "launchd_plist_is_current", lambda: plist.read_text(encoding="utf-8") == "<new/>")
    monkeypatch.setattr(gw, "get_launchd_label", lambda: LABEL)
    monkeypatch.setattr(gw, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gateway_launchd, "_launchd_domain", lambda: "gui/501")
    real_pid = gw._launchctl_supervised_pid
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: job.pid if label == LABEL else real_pid(label))
    monkeypatch.setattr(gw, "_launchctl_bootstrap", bootstrap)
    monkeypatch.setattr(gw, "_retry_launchctl_bootstrap_until_registered", bootstrap)
    monkeypatch.setattr(gw, "_refuse_foreign_service_overwrite", lambda *a, **k: False)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **k: None)
    monkeypatch.setattr(gateway_service_owner, "assert_may_mutate", lambda *a, **k: None)
    monkeypatch.setattr(gateway_service_owner, "refuse_service_write", lambda *a: False)
    monkeypatch.setattr(gateway_service_owner, "refuse_foreign_launchd_plist", lambda *a: None)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    return job


def _cut_a_refresh(job):
    job.cut = True
    with pytest.raises(Cut):
        gw.refresh_launchd_plist_if_needed()
    job.cut = False
    assert job.pid is None and gw.launchd_plist_is_current()


def test_the_next_install_finishes_a_reload_that_was_cut_off(launchd):
    _cut_a_refresh(launchd)
    gw.launchd_install()
    assert launchd.pid is not None and launchd.loads == 1
    gw.launchd_install()
    assert launchd.loads == 1                       # finished once


def test_install_leaves_a_job_alone_that_was_stopped_on_purpose(launchd):
    _cut_a_refresh(launchd)
    gw.launchd_stop()                               # also after a cut refresh: the operator's word is the last one
    gw.launchd_install()
    assert launchd.pid is None and launchd.loads == 0


def test_a_no_start_install_after_a_cut_refresh_keeps_the_job_unloaded(launchd):
    _cut_a_refresh(launchd)
    gw.launchd_install(start_now=False)
    gw.launchd_install()
    assert launchd.pid is None and launchd.loads == 0


def test_install_finishes_the_reload_of_a_helper_that_exited(launchd):
    _cut_a_refresh(launchd)
    gateway_launchd._mark_launchd_reload_pending("helper.1")
    launchd.helpers["helper.1"] = None
    gw.launchd_install()
    assert launchd.pid is not None and launchd.loads == 1


def test_install_does_not_race_the_reload_helper_or_repeat_a_later_load(launchd):
    _cut_a_refresh(launchd)
    gateway_launchd._mark_launchd_reload_pending("helper.1")
    launchd.helpers["helper.1"] = 4321
    gw.launchd_install()
    assert launchd.loads == 0                       # the helper is still at it

    launchd.helpers.clear()
    record = gateway_launchd._launchd_reload_pending_path()
    record.write_text(json.dumps(json.loads(record.read_text(encoding="utf-8")) | {"written_at": time.time() - 60}),
                      encoding="utf-8")
    with subprocess.Popen(["sleep", "30"]) as started_since:     # a login loaded the job after the cut
        launchd.pid = started_since.pid
        gw.launchd_install()
        started_since.kill()
    assert launchd.loads == 0
    assert not gateway_launchd._launchd_reload_pending_path().exists()
