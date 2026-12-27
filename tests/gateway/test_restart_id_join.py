"""Exercise shutdown -> disk -> next boot, not just the notice formatter."""
import json
import os
import threading
import time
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


@pytest.mark.parametrize("mode,detail,expected", [
    ("wrapper", "gateway-kickstart label=ai.hermes.gateway caller=test", True),
    ("wrapper", "gateway-kickstart --no-k label=ai.hermes.gateway caller=test", False),
    ("external", "fleet-gateway-restart idle direct kickstart", True),
    ("self", "kickstart -k", True),
    ("external", "full-reload", True),
    ("external", "", False),
])
def test_legacy_kick_requires_stop_evidence(home, mode, detail, expected):
    boot = sentinel(home)["started_at"]
    end = datetime.fromisoformat(boot).timestamp()
    claim = dict(prior_pid=123, started_at=boot, prior_unclean_exit=True)
    kick = dict(event="kickstart", origin_mode=mode, detail=detail, pid_before=None)
    append(home, dict(kick, epoch=end - 181), dict(kick, epoch=end - 1, pid_before=456))
    assert notice.read_planned_restart_for_sentinel(claim, home) is None
    append(home, dict(kick, epoch=end - 1))
    assert bool(notice.read_planned_restart_for_sentinel(claim, home)) is expected
    assert notice.read_planned_restart_for_sentinel(dict(claim, prior_restart_id="other"), home) is None


@pytest.mark.parametrize("events", [
    [("stop", "bootout"), ("reconnected", "")],
    [("kickstart", "kickstart -k"), ("kickstart_failed", "TimeoutExpired: Command '['launchctl', 'kickstart', '-k']' timed out")],
])
def test_completed_stop_or_timed_out_command_still_explains_exit(home, events):
    row = dict(event="intent", token="deploy", pid_before=os.getpid(),
               epoch=datetime.now(timezone.utc).timestamp())
    append(home, row, *(dict(row, event=e, detail=d) for e, d in events))
    assert notice.in_band_restart_id("signal", home) != "deploy"
    life.mark_exited(1, home=home)
    life.record_startup(home)
    assert notice.read_planned_restart_for_sentinel(sentinel(home), home)["token"] == "deploy"


def test_no_target_never_explains_crash(home):
    boot = sentinel(home)["started_at"]
    append(home, dict(event="intent", token="other", epoch=datetime.fromisoformat(boot).timestamp() - 1))
    claim = dict(prior_pid=123, started_at=boot, prior_unclean_exit=True)
    assert notice.read_planned_restart_for_sentinel(claim, home) is None


@pytest.mark.parametrize("event", ["aborted_quiesce_timeout", "reconnected", "handoff_gateway_committed"])
def test_closed_intent_is_not_open(home, event):
    row = dict(event="intent", pid_before=os.getpid(), token="aborted",
               epoch=datetime.now(timezone.utc).timestamp())
    append(home, row, dict(row, event=event))
    life.mark_exited(1, home=home)
    assert not sentinel(home).get("restart_id")
    life.record_startup(home)
    assert notice.read_planned_restart_for_sentinel(sentinel(home), home) is None


@pytest.mark.parametrize("pending", [False, True])
def test_watchdog_site_survives_without_log(home, monkeypatch, pending):
    monkeypatch.setattr(watchdog, "describe_blocked_loop_thread", lambda ident: ("example.py:12 wait", "stack"))
    monkeypatch.setattr(watchdog, "_write_watchdog_dump", lambda *a, **k: None)
    monkeypatch.setattr(watchdog, "_drain_log_queue_quietly", lambda *a: None)
    monkeypatch.setattr(watchdog, "_sample_fire_memory", lambda: {})
    intent = dict(event="intent", pid_before=os.getpid(), token="pending",
                  epoch=datetime.now(timezone.utc).timestamp())
    if pending:
        append(home, intent)
    watchdog._run_liveness_forensics(threading.Event(), strikes=3, exit_code=75,
                                     probe_interval=1, probe_timeout=1)
    recovery = json.loads(notice._restart_ledger_path(home).read_text().splitlines()[-1])
    if pending:
        append(home, dict(intent, event="aborted_quiesce_timeout"))
    life.record_startup(home)
    claim = sentinel(home)
    assert recovery["token"] and recovery["token"] == claim["prior_restart_id"] != "pending"
    assert notice.read_planned_restart_for_sentinel(claim, home) is None
    assert notice.read_planned_restart_for_sentinel(dict(claim, prior_restart_id=None), home) is None
    assert notice.read_last_event_loop_blocked_site(home) == "example.py:12 wait"


@pytest.mark.parametrize("age,expected", [(1, True), (-1, False)])
def test_old_exit_uses_numeric_start_time(home, age, expected):
    life._write_sentinel(dict(phase="exited", pid=321, start_time=1000,
                              exited_at="1970-01-01T00:30:00+00:00"), home)
    append(home, dict(event="intent", pid_before=321, epoch=1000 + age, token="legacy"))
    life.record_startup(home)
    assert bool(notice.read_planned_restart_for_sentinel(sentinel(home), home)) is expected


@pytest.mark.parametrize("requester", ["slash", "idle", "watchdog"])
def test_independent_restart_keeps_its_commit(home, requester):
    intent = dict(event="intent", pid_before=os.getpid(), token="pending", reason="deploy",
                  epoch=datetime.now(timezone.utc).timestamp())
    append(home, intent)
    assert notice.record_in_band_restart(requester, home=home)
    committed = json.loads(notice._restart_ledger_path(home).read_text().splitlines()[-1])
    append(home, dict(intent, event="aborted_quiesce_timeout"))
    if requester == "idle":
        append(home, dict(intent, token="later", epoch=datetime.now(timezone.utc).timestamp()))
    life.mark_exited(1, home=home)
    life.record_startup(home)
    claim = sentinel(home)
    assert notice.read_planned_restart_for_sentinel(claim, home) == committed
    assert committed["token"] and committed["token"] != "pending"
    assert claim["prior_restart_id"] == committed["token"]


@pytest.mark.parametrize("cancel", ["never", "before", "during", "after", "finished"])
@pytest.mark.asyncio
async def test_external_signal_commit_survives_drain(home, cancel):
    from unittest.mock import AsyncMock
    from gateway.run import _start_gateway_make_restart_signal_handler
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()
    runner.stop = AsyncMock()
    runner._restart_after_turn_timeout = 0.0
    intent = dict(event="intent", pid_before=os.getpid(), token="external", reason="deploy",
                  epoch=datetime.now(timezone.utc).timestamp())
    append(home, intent)
    aborted = dict(intent, event="aborted_quiesce_timeout")
    if cancel == "before":
        append(home, aborted)
    elif cancel == "finished":
        append(home, dict(intent, event="reconnected"))
    _start_gateway_make_restart_signal_handler(runner)()
    if cancel == "during":
        append(home, aborted)  # same epoch as intent, but appended after admission
    append(home, dict(intent, token="later", epoch=datetime.now(timezone.utc).timestamp()))
    await runner._restart_task
    committed = json.loads(notice._restart_ledger_path(home).read_text().splitlines()[-1])
    assert committed["event"] == "in_band"
    if cancel == "after":
        append(home, aborted)
    life.mark_exited(1, home=home)
    assert sentinel(home)["restart_id"] == committed["token"]
    life.record_startup(home)
    planned = notice.read_planned_restart_for_sentinel(sentinel(home), home)
    if cancel in ("before", "finished"):
        assert committed["token"] and committed["token"] not in ("external", "later")
        assert planned == committed
    else:
        assert committed["token"] == "external"
        # This intent names nobody; the signal handler must not fill the gap.
        assert planned == ({k: v for k, v in dict(committed, reason="deploy").items()
                            if k not in ("initiator_profile", "origin_mode", "detail")}
                           if cancel == "never" else None)


def test_external_signal_does_not_create_a_second_identity(home):
    append(home, dict(event="intent", pid_before=os.getpid(), token="signal", reason="deploy",
                      epoch=datetime.now(timezone.utc).timestamp()))
    assert notice.record_in_band_restart("signal", home=home)
    life.mark_exited(1, home=home)
    assert sentinel(home)["restart_id"] == "signal"
    life.record_startup(home)
    assert notice.read_planned_restart_for_sentinel(sentinel(home), home)["reason"] == "deploy"


@pytest.mark.parametrize("kicked,banner", [
    (True, " by aegis (full-reload: deploy) "),
    (False, " by aegis (deploy) "),
])
@pytest.mark.asyncio
async def test_signal_commit_names_the_requester(home, kicked, banner):
    from unittest.mock import AsyncMock
    from gateway.run import _start_gateway_make_restart_signal_handler
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()
    runner.stop = AsyncMock()
    runner._restart_after_turn_timeout = 0.0
    row = dict(token="X", pid_before=os.getpid(), initiator_profile="aegis", epoch=time.time())
    append(home, dict(row, event="intent", reason="deploy", detail="origin_source=flags"))
    if kicked:
        append(home, dict(row, event="kickstart", detail="full-reload"))
    _start_gateway_make_restart_signal_handler(runner)()
    await runner._restart_task
    committed = json.loads(notice._restart_ledger_path(home).read_text().splitlines()[-1])
    assert (committed["event"], committed["token"]) == ("in_band", "X")
    life.mark_exited(1, reason="shutdown_watchdog", home=home)
    life.record_startup(home)
    claim = sentinel(home)
    planned = notice.read_planned_restart_for_sentinel(claim, home)
    assert (planned["event"], planned["epoch"]) == ("in_band", committed["epoch"])
    assert banner in notice.format_restart_notice(notice.classify_prior_life(claim, planned=planned))
