"""Studio agent pause (t_e48a3549): the switch itself, and the kanban starts that ask it."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import studio_agent_pause as sap

from tests.hermes_cli.test_kanban_pause_hold import (  # noqa: F401  (fixtures + helpers of the base suite)
    _no_real_spawn, _plan, _runs, _set, _tick, home,
)

REPO = Path(__file__).resolve().parents[2]


def _pause(home, raw=None, **extra):
    p = home / "state" / sap.MARKER_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(raw if raw is not None else json.dumps(
        {"reason": "load 200 (hot)", "by": "ace", "at": time.time(), "until": None, "mode": "manual", **extra}))
    return p


def _waiting(home):
    return sorted(i for f in (home / "state" / sap.WAITING_DIR_NAME).glob("*.json")
                  for i in json.loads(f.read_text())["ids"])


# -- the switch -----------------------------------------------------------------

def test_the_file_is_the_switch_and_until_ends_it(home):
    assert sap.wait_reason() is None
    p = _pause(home)
    assert sap.wait_reason() == "studio_agent_pause (by ace: load 200 [hot])" and sap.is_wait(sap.wait_reason())
    _pause(home, until=time.time() - 1)
    assert sap.state() is None
    _pause(home, until="2999-01-01T00:00:00Z")
    assert sap.state() is not None
    p.unlink()
    assert sap.state() is None


@pytest.mark.parametrize("raw", ["", "{", "[]", '{"until": "soon"}', '{"until": NaN}', '{"until": true}'])
def test_an_unreadable_file_fails_open_with_one_loud_line(home, caplog, raw):
    _pause(home, raw=raw)
    with caplog.at_level(logging.WARNING, logger=sap.logger.name):
        assert [sap.state() for _ in range(3)] == [None] * 3
    lines = [r.getMessage() for r in caplog.records if "STUDIO AGENT PAUSE IGNORED" in r.getMessage()]
    assert len(lines) == 1 and sap.MARKER_NAME in lines[0]


@pytest.mark.parametrize("raw, want, warnings", [
    (None, (), 0),
    ("{exempt_cron_jobs: }", (), 0),
    ("{exempt_cron_jobs: [abc123, morning brief]}", ("abc123", "morning brief"), 0),
    ("{exempt_cron_jobs: abc123}", (), 1),
    ("{exempt_cron_jobs: [abc123, 970335]}", (), 1),
    ("{exempt_cron_jobs: ['']}", (), 1),
    ("[abc123]", (), 1),
])
def test_exempt_cron_jobs_reads_a_list_or_warns_once(tmp_path, monkeypatch, caplog, raw, want, warnings):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sap, "_warned_exempt", None)
    (tmp_path / "config.yaml").write_text(f"studio_agent_pause: {raw}\n" if raw else "{}\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=sap.logger.name):
        assert [sap.exempt_cron_jobs() for _ in range(3)] == [want] * 3
    assert len([r for r in caplog.records if "exempt_cron_jobs IGNORED" in r.getMessage()]) == warnings


# -- kanban worker runs -----------------------------------------------------------

def test_studio_card_queues_portable_card_goes_to_the_pool_and_removal_releases(home):
    with kb.connect_closing() as conn:
        studio = kb.create_task(conn, title="s", assignee="alpha", body="host: studio\ndo the thing")
        portable = kb.create_task(conn, title="p", assignee="alpha", body="do the thing")
        review = kb.create_task(conn, title="r", assignee="alpha", body="do the thing")
        _set(conn, review, status="review")
        p = _pause(home)
        spawned = []

        def spawn(task, workspace, *, board=None, placement=None):
            spawned.append((task.id, placement.name if placement else "studio"))
            return 4242

        # What the gateway tick passes: the paused gate's reason and a local allowance of 0.
        plan = _plan()
        plan.band, plan.spill_reason = "spilling", sap.CODE
        res = kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=64, spawn_limit=0, spawn_paused=sap.wait_reason(),
                                spillover=plan, reconcile_orphans=False)
        hosts = dict(spawned)
        assert hosts == {portable: hosts.get(portable)} and hosts[portable] in ("ci-box", "ace-ai"), (
            spawned, res.placement_waits)
        assert _runs(conn, studio) == 0 and _runs(conn, review) == 0
        assert res.placement_waits[studio] == "local_full" or sap.is_wait(res.placement_waits[studio])
        assert sap.is_wait(res.placement_waits[review])
        assert {studio, review} <= set(_waiting(home))
        p.unlink()
        _set(conn, portable, status="done")
        _res, spawned = _tick(conn, _plan())
        assert dict(spawned).get(studio) == "studio" and dict(spawned).get(review) == "studio"
        assert _waiting(home) == []


def test_paused_gate_spills_so_a_portable_card_never_waits_for_a_local_slot(home, monkeypatch):
    from hermes_cli.kanban_load_gate import LoadGate
    _pause(home)
    gate = LoadGate({"enabled": True}, 32)
    allowance, why = gate.admit(1.0, running=0, cpu_busy=0.01)
    assert allowance == 0 and sap.is_wait(why)
    assert gate.band == "spilling" and gate.remote_allowed


def test_a_pause_that_begins_after_the_tick_fence_still_stops_the_start(home, monkeypatch):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="s", assignee="alpha", body="host: studio\ndo the thing")
        real = kbd._book_local_start

        def late(conn_, claimed):
            _pause(home)
            return real(conn_, claimed)

        monkeypatch.setattr(kbd, "_book_local_start", late)
        _res, spawned = _tick(conn, _plan())
        assert spawned == [] and kb.get_task(conn, tid).status == "ready"


# -- the site lint ----------------------------------------------------------------

@pytest.mark.parametrize("args", [["--selftest"], []])
def test_every_agent_start_site_has_a_decision(args):
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "check_studio_agent_pause_sites.py"), *args],
                       capture_output=True, text=True, timeout=300)
    assert (r.returncode, r.stdout) == (0, ""), r.stdout + r.stderr
