"""Exercise shutdown -> disk -> next boot, not just the notice formatter."""
import json
import os
import threading
from datetime import datetime, timezone

import pytest

from gateway import lifecycle_ledger as life, shutdown_watchdog as watchdog
from gateway.fork_ext import unclean_restart_notice as notice


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_PROFILE", "default")
    life.record_startup(tmp_path)
    return tmp_path


def sentinel(home):
    return json.loads(life.get_lifecycle_sentinel_path(home).read_text())


def append(home, *rows):
    path = notice._restart_ledger_path(home)
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def test_self_restart_round_trip(home):
    assert notice.record_in_band_restart("slash", home=home)
    row = json.loads(notice._restart_ledger_path(home).read_text())
    life.mark_exited(1, home=home)
    assert row["token"] and sentinel(home)["restart_id"] == row["token"]
    life.record_startup(home)
    assert notice.read_planned_restart_for_sentinel(sentinel(home), home) == row
    life.mark_exited(1, home=home)
    assert not sentinel(home).get("restart_id")


def test_external_intent_survives_shutdown_and_selects_its_mechanism(home):
    intent = dict(event="intent", token="external", pid_before=os.getpid(),
                  epoch=datetime.now(timezone.utc).timestamp())
    append(home, dict(intent, reason="deploy"))
    life.mark_exited(1, home=home)
    assert sentinel(home)["restart_id"] == "external"
    append(home, dict(intent, event="kickstart"), dict(intent, token="other", event="reboot"))
    life.record_startup(home)
    claim = sentinel(home)
    assert claim["prior_restart_id"] == "external"
    assert notice.read_planned_restart_for_sentinel(claim, home) == dict(
        intent, event="kickstart", reason="deploy")
    assert notice.read_planned_restart_for_sentinel(dict(claim, prior_restart_id="missing"), home) is None


def test_hard_kill_uses_newest_target_in_this_life_only(home, monkeypatch):
    life._write_sentinel(dict(phase="running", pid=123, started_at="2026-01-01T00:00:00+00:00"), home)
    monkeypatch.setattr(life, "_pid_is_sentinel_owner", lambda *a, **k: False)
    monkeypatch.setattr(life, "_probe_attribution", lambda evidence: {"killer": "unattributed"})
    life.record_startup(home)
    claim = sentinel(home)
    start = datetime.fromisoformat(claim["prior_started_at"]).timestamp()
    boot = datetime.fromisoformat(claim["started_at"]).timestamp()
    intent = dict(event="intent", pid_before=123, token="new", epoch=start + 1)
    append(home, dict(event="kickstart", epoch=boot - 1),
           dict(intent, epoch=start - 1), dict(intent, epoch=boot + 1))
    assert notice.read_planned_restart_for_sentinel(claim, home) is None
    append(home, dict(intent, event="kickstart", token="old", epoch=start), intent)
    assert notice.read_planned_restart_for_sentinel(claim, home) == intent


def test_no_target_never_explains_crash(home):
    boot = sentinel(home)["started_at"]
    append(home, dict(event="intent", token="other", epoch=datetime.fromisoformat(boot).timestamp() - 1))
    claim = dict(prior_pid=123, started_at=boot, prior_unclean_exit=True)
    assert notice.read_planned_restart_for_sentinel(claim, home) is None


def test_aborted_intent_is_not_open(home):
    row = dict(event="intent", pid_before=os.getpid(), token="aborted",
               epoch=datetime.now(timezone.utc).timestamp())
    append(home, row, dict(row, event="aborted_quiesce_timeout"))
    life.mark_exited(1, home=home)
    assert not sentinel(home).get("restart_id")
    life.record_startup(home)
    assert notice.read_planned_restart_for_sentinel(sentinel(home), home) is None


def test_watchdog_site_survives_without_log(home, monkeypatch):
    monkeypatch.setattr(watchdog, "describe_blocked_loop_thread", lambda ident: ("example.py:12 wait", "stack"))
    monkeypatch.setattr(watchdog, "_write_watchdog_dump", lambda *a, **k: None)
    monkeypatch.setattr(watchdog, "_drain_log_queue_quietly", lambda *a: None)
    monkeypatch.setattr(watchdog, "_sample_fire_memory", lambda: {})
    watchdog._run_liveness_forensics(threading.Event(), strikes=3, exit_code=75,
                                     probe_interval=1, probe_timeout=1)
    life.record_startup(home)
    assert notice.read_last_event_loop_blocked_site(home) == "example.py:12 wait"


@pytest.mark.parametrize("age,expected", [(1, True), (-1, False)])
def test_old_exit_uses_numeric_start_time(home, age, expected):
    life._write_sentinel(dict(phase="exited", pid=321, start_time=1000,
                              exited_at="1970-01-01T00:30:00+00:00"), home)
    append(home, dict(event="intent", pid_before=321, epoch=1000 + age, token="legacy"))
    life.record_startup(home)
    assert bool(notice.read_planned_restart_for_sentinel(sentinel(home), home)) is expected


def test_external_signal_does_not_create_a_second_identity(home):
    append(home, dict(event="intent", pid_before=os.getpid(), token="signal", reason="deploy",
                      epoch=datetime.now(timezone.utc).timestamp()))
    assert notice.record_in_band_restart("signal", home=home)
    life.mark_exited(1, home=home)
    assert sentinel(home)["restart_id"] == "signal"
    life.record_startup(home)
    assert notice.read_planned_restart_for_sentinel(sentinel(home), home)["reason"] == "deploy"
