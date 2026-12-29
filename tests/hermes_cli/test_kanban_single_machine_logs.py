"""A machine with no fleet files says so once per process; a box with door config keeps the per-tick warnings."""

import logging
import os

import pytest

from gateway import kanban_gate_tick as gt
from tests.hermes_cli.test_kanban_door_dispatch import fleet  # noqa: F401 -- fixture used by name
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_priority_faults as faults
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli.kanban_load_gate import LoadGate

ABSENT = ("priority registry missing", "episode_pager.py missing", "fleet-hosts.json")


@pytest.fixture
def ticks(request, monkeypatch, caplog):
    """Run ``n`` dispatcher ticks' fleet-file reads, past every time throttle; return how often each file was named.
    ``ticks.fleet`` is the throwaway fleet root's builder."""
    rig = request.getfixturevalue("fleet")
    monkeypatch.setattr(gt, "WARN_INTERVAL_SECONDS", 0)
    builder = gt.GateTickBuilder(
        LoadGate({}, ncpu=32), fleet_dir=lambda: rig.root / "fleet", kanban_cfg=dict,
        ledger=lambda boards: {}, connect=lambda board=None: kb.connect(board=board))

    def run(n):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            for _ in range(n):
                faults.check_registry()
                builder.publish_demand([{"slug": "default"}])
                gt.pool_health(rig.root, kwp.PoolConfig())
        return [sum(name in r.getMessage() for r in caplog.records) for name in ABSENT]

    run.fleet = rig
    return run


def test_absent_fleet_files_are_logged_once_on_a_single_machine(ticks):
    assert ticks(5) == [1, 1, 1]
    assert ticks(5) == [0, 0, 0]


@pytest.mark.platforms("posix")
def test_an_unreadable_config_folder_is_reported_and_does_not_stop_the_tick(ticks):
    config = ticks.fleet.root / "config"
    config.mkdir(exist_ok=True)
    config.chmod(0)
    try:
        if os.access(config, os.X_OK):
            pytest.skip("this user ignores folder permissions")
        assert ticks(3) == [3, 3, 3]
    finally:
        config.chmod(0o755)


def test_a_box_with_door_config_still_warns_every_tick(ticks):
    ticks.fleet.token()
    assert ticks(3) == [3, 3, 3]


def test_an_unreadable_registry_still_warns_every_tick(ticks, caplog):
    (ticks.fleet.root / "fleet" / "admission-priority.json").write_text("{", encoding="utf-8")
    ticks(3)
    assert caplog.text.count("priority registry unreadable") == 3
