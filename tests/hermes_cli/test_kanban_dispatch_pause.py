"""Dispatcher-only pause (t_86945556): ``hermes kanban dispatch-pause`` / ``dispatch-resume``.

The marker ``<kanban_home()>/state/kanban-dispatch-pause.json`` holds new placement only: the gateway's per-tick gate
``_kanban_dispatch_allowed`` reads it, the cron tick and the ESTOP do not.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_dispatch_pause as kdp


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.setattr(kdp, "_logged_key", None)
    return root


@pytest.fixture
def pages(monkeypatch):
    sent = []
    monkeypatch.setattr(kdp, "_page", lambda body: sent.append(body) or True)
    return sent


def test_marker_round_trip_and_gate(home):
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed

    assert kdp.is_paused() is False and _kanban_dispatch_allowed() is True
    path = kdp.engage("decoy trip", "apollo", now=1000.0)
    assert path == home / "state" / "kanban-dispatch-pause.json"
    assert json.loads(path.read_text()) == {"by": "apollo", "reason": "decoy trip", "engaged_at": 1000.0}
    assert _kanban_dispatch_allowed() is False
    assert kdp.disengage() is True
    assert _kanban_dispatch_allowed() is True, "removing the marker resumes on the next gate read"
    assert kdp.disengage() is False


def test_corrupt_marker_still_pauses(home):
    (home / "state").mkdir()
    (home / "state" / "kanban-dispatch-pause.json").write_text("")
    assert kdp.check(logging.getLogger("t")) is True
    st = kdp.get_state()
    assert st["by"] is None and isinstance(st["engaged_at"], float)


def test_dispatch_pause_does_not_engage_the_estop(home):
    from agent import estop

    kdp.engage("x", "apollo")
    assert estop.is_engaged() is False


def test_cron_tick_runs_while_dispatch_paused(home, monkeypatch):
    from cron import scheduler

    calls = []
    monkeypatch.setattr(scheduler, "get_due_jobs", lambda: calls.append(1) or [])
    kdp.engage("x", "apollo")
    scheduler.tick(verbose=False)
    assert calls == [1], "a dispatch-only pause must not stop cron ticks"


def test_stale_marker_pages_once_per_engagement(home, pages):
    log = logging.getLogger("t")
    kdp.engage("forgot", "apollo", now=1000.0)
    assert kdp.check(log, now=1000.0 + kdp.STALE_AFTER_S - 1) is True
    assert pages == []
    assert kdp.check(log, now=1000.0 + kdp.STALE_AFTER_S + 1) is True
    assert kdp.check(log, now=1000.0 + kdp.STALE_AFTER_S + 600) is True
    assert len(pages) == 1 and "forgot" in pages[0] and "dispatch-resume" in pages[0]
    kdp.engage("again", "apollo", now=5000.0)   # a new engagement re-arms the page
    assert kdp.check(log, now=5000.0 + kdp.STALE_AFTER_S + 1) is True
    assert len(pages) == 2


def test_failed_page_is_retried(home, monkeypatch):
    sent = []
    monkeypatch.setattr(kdp, "_page", lambda body: sent.append(body) and False)
    kdp.engage("forgot", "apollo", now=0.0)
    kdp.check(logging.getLogger("t"), now=kdp.STALE_AFTER_S + 1)
    kdp.check(logging.getLogger("t"), now=kdp.STALE_AFTER_S + 2)
    assert len(sent) == 2, "the latch is written only after a send went out"


ROOT = Path(__file__).resolve().parents[2]


def _cli(home, *argv):
    env = dict(os.environ, HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home), HOME=str(home.parent))
    for name in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE",
                 "HERMES_KANBAN_WORKSPACES_ROOT"):
        env.pop(name, None)
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", *argv],
                          cwd=ROOT, capture_output=True, text=True, env=env, timeout=120)


def test_cli_pause_stats_resume(home):
    r = _cli(home, "--board", "default", "init")
    assert r.returncode == 0, r.stderr
    r = _cli(home, "dispatch-pause", "--reason", "containment c1: decoy:trip", "--by", "containment")
    assert r.returncode == 0, r.stderr
    assert "KANBAN DISPATCH PAUSED by containment" in r.stdout
    assert json.loads((home / "state" / "kanban-dispatch-pause.json").read_text())["by"] == "containment"
    r = _cli(home, "--board", "default", "stats")
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("⏸️  KANBAN DISPATCH PAUSED by containment"), r.stdout
    r = _cli(home, "--board", "default", "stats", "--json")
    assert json.loads(r.stdout)["dispatch_pause"]["reason"] == "containment c1: decoy:trip"
    r = _cli(home, "dispatch-resume")
    assert r.returncode == 0 and "resumed" in r.stdout
    assert not (home / "state" / "kanban-dispatch-pause.json").exists()
    r = _cli(home, "--board", "default", "stats")
    assert "PAUSED" not in r.stdout
    assert json.loads(_cli(home, "--board", "default", "stats", "--json").stdout)["dispatch_pause"] is None


def test_cli_pause_requires_a_reason(home):
    r = _cli(home, "dispatch-pause")
    assert r.returncode != 0
    assert not (home / "state" / "kanban-dispatch-pause.json").exists()


def test_stat_error_holds(home, monkeypatch):
    def _denied(*_a, **_k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(kdp.os, "stat", _denied)
    assert kdp.is_paused() is True, "an unreadable marker must hold, not read as absent (3.14 Path.exists)"
    assert kdp.check(logging.getLogger("t")) is True


def test_cli_pause_and_resume_work_with_a_broken_board_db(home):
    assert _cli(home, "--board", "default", "init").returncode == 0
    dbs = [p for p in home.rglob("kanban.db")]
    assert dbs, "init made no kanban.db"
    for db in dbs:
        db.write_bytes(b"not a sqlite database" * 64)
    r = _cli(home, "dispatch-pause", "--reason", "containment", "--by", "containment")
    assert r.returncode == 0, r.stderr
    assert (home / "state" / "kanban-dispatch-pause.json").exists()
    r = _cli(home, "dispatch-resume")
    assert r.returncode == 0, r.stderr
    assert not (home / "state" / "kanban-dispatch-pause.json").exists()


@pytest.mark.parametrize("verb", ["dispatch-pause", "dispatch-resume"])
def test_delegated_child_cannot_pause_or_resume(home, monkeypatch, verb):
    import argparse

    from agent import delegation_context
    from hermes_cli import kanban as kcli

    assert _cli(home, "--board", "default", "init").returncode == 0   # a real board, so only the fence can refuse
    monkeypatch.setattr(delegation_context, "kanban_path_is_fenced", lambda _p: True)
    if verb == "dispatch-resume":
        kdp.engage("x", "apollo")
    rc = kcli.kanban_command(argparse.Namespace(kanban_action=verb, reason="x", by=None))
    assert rc != 0
    assert (home / "state" / "kanban-dispatch-pause.json").exists() is (verb == "dispatch-resume")
