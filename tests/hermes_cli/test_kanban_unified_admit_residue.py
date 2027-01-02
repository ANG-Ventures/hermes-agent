"""Residue of hermes-agent#2397 (t_509ff5f6), both in the REPORTING path of the ONE admission rule.

  b22e585970ce  placement.band() (utilization basis) named admission.admit()'s verdict while the admitter under
                KANBAN_UNIFIED_ADMIT is may_start() -> admit_class() (fleet line + queued higher-class demand), so a
                host held back for Prism published ``ok``. band == may_start's verdict for one job (hot) and two (warm).
  8397e82995e1  GateTickBuilder.publish_demand() swallowed a failed demand write at DEBUG and returned the count as if
                it had been published. A failed write is now logged (warning) and the next tick writes it again.
                Since hermes-home #9223 the write is alloc_client.publish_queue (allocd's pair door), faked here.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import kanban_gate_tick as kgt
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_board_ref import swept
from hermes_cli.fleet_placement import admission as ad
from hermes_cli.fleet_placement import alloc_client
from hermes_cli.fleet_placement import placement
from tests.hermes_cli.demand_fixture import write_demand

NOW = 1792989332.0
PRISM_UNIT = ad.Estimate(cpus=4.0, ram_gb=4.0)
PRIORITY = {"schema": 1, "order": ["main", "prism", "interactive", "kanban", "ci", "test-gate", "batch"],
            "line": 0.90, "holdback_units": 2, "demand_max_age_s": 120}


# ------------------------------------------------------------------- b22e585970ce: band == may_start's verdict

@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    (r / "fleet").mkdir(parents=True)
    (r / "fleet" / "admission-priority.json").write_text(json.dumps(PRIORITY), encoding="utf-8")
    monkeypatch.setenv("KANBAN_UNIFIED_ADMIT", "1")
    monkeypatch.delenv(placement.BAND_BASIS_ENV, raising=False)
    return r


def _table():
    return placement.HostTable(
        hosts={"mac-studio": placement.HostSpec(name="mac-studio", cores=24, threads=32, mem_total_gb=512.0,
                                                mem_reserve_gb=128.0, cores_reserve=10, ceilings={},
                                                aliases=("studio",), scorer="v2")},
        footprints={"kanban": placement.Footprint(ram_gb=3.0, threads=2.0, scratch_gb=0.0)},
        closed_when={}, path=None)


def _sample(busy):
    return placement.Sample(load1=10.0, load5=10.0, mem_available_gb=329.0, mem_total_gb=512.0, cpu_busy=busy,
                            ncpu=32, procs_running=11, os="darwin", at=NOW - 5)


def _may(table, s, root, n):
    fp = table.footprint("kanban")
    return placement.may_start("mac-studio", "kanban", {"ram_gb": fp.ram_gb * n, "threads": fp.threads * n},
                               samples={"mac-studio": s}, table=table, now=NOW, root=root, leases=[], history=[],
                               admitted=0, exclusions_path=root / "none.json", stale_after_s=60)


def _band(table, s, root):
    spec, fp = table.hosts["mac-studio"], table.footprint("kanban")
    ctx = placement.admit_context("kanban", fp, now=NOW, history=[], leases=[], table=table)
    return placement.band(spec, s, fp, consumer="kanban", closed_when=table.closed_when, mode="utilization",
                          now=NOW, ctx=ctx, root=root)


@pytest.mark.parametrize("busy,queued,one,two", [
    (0.40, 0, True, True), (0.40, 64, True, True), (0.60, 64, False, False),
    (0.53, 64, True, False), (0.80, 0, True, False), (0.95, 0, False, False)])
def test_band_is_may_starts_verdict_for_one_and_two_jobs(root, busy, queued, one, two):
    table = _table()
    if queued:
        write_demand("prism", queued, PRISM_UNIT, hosts=["studio"], root=root, now=NOW)
    s = _sample(busy)
    m1, m2 = _may(table, s, root, 1), _may(table, s, root, 2)
    assert (m1[0], m2[0]) == (one, two), (m1, m2)
    b, why = _band(table, s, root)
    assert b == ("hot" if not one else "warm" if not two else "ok"), (b, why, m1, m2)


def test_band_kill_switch_is_admit(root, monkeypatch):
    """The band follows the kanban ADMITTER's rule as it published it (Prism 59574d3a240b), never the reader's env;
    a missing or stale mode is the switch's live default (unset = on since #2462, Prism 8a9579c42a36)."""
    monkeypatch.setenv("KANBAN_UNIFIED_ADMIT", "0")                         # the reader's env is not the switch
    write_demand("prism", 64, PRISM_UNIT, root=root, now=NOW)
    assert _band(_table(), _sample(0.60), root)[0] == "hot"                 # no kanban.json: default on
    write_demand("kanban", 0, PRISM_UNIT, root=root, now=NOW, env={"KANBAN_UNIFIED_ADMIT": "0"})
    assert _band(_table(), _sample(0.60), root)[0] == "ok"                  # admitter's published kill switch
    write_demand("kanban", 0, PRISM_UNIT, root=root, now=NOW - 3600, env={"KANBAN_UNIFIED_ADMIT": "0"})
    assert _band(_table(), _sample(0.60), root)[0] == "hot"                 # aged out: back to the default


# ------------------------------------------------------------- 8397e82995e1: a failed publish is seen, then retried

@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("PLACEMENT_HOME", raising=False)
    monkeypatch.setenv("KANBAN_UNIFIED_ADMIT", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    (home / "fleet").mkdir()
    (home / "config").mkdir()
    (home / "config" / "fleet-hosts.json").write_text(json.dumps({
        "schema": 1, "default_first": "mac-studio", "saturate_to": 1.0,
        "footprints": {"kanban": {"ram_gb": 3, "threads": 2}},
        "hosts": {"mac-studio": {"cores": 24, "threads": 32, "mem_total_gb": 512, "mem_reserve_gb": 128,
                                 "cores_reserve": 4, "consumers": {}, "aliases": ["studio", "local"]}}}),
        encoding="utf-8")
    with kb.connect_closing() as conn:
        for i in range(2):
            kb.create_task(conn, title=f"c{i}", assignee="alpha")
    return home


def _builder(home):
    gate = SimpleNamespace(band="admitting", spill_reason=None, remote_allowed=True, pool=None, cost=2.0)
    return kgt.GateTickBuilder(gate, fleet_dir=lambda: home / "fleet", kanban_cfg=lambda: {},
                               ledger=lambda boards: {}, connect=lambda board=None: kb.connect())


@pytest.fixture
def door(monkeypatch):
    """allocd's pair door, faked at the client: records every publish_queue call (workload, host, queued)."""
    sent = []

    def publish_queue(workload, host, queued, unit, *, unified, timeout=None):
        sent.append((workload, host, queued))
        return {"ok": True}

    monkeypatch.setattr(alloc_client, "publish_queue", publish_queue)
    return sent


def test_failed_demand_publish_is_logged_and_retried_next_tick(board, door, monkeypatch, caplog):
    real = alloc_client.publish_queue
    calls = []

    def flaky(*a, **kw):
        calls.append(a)
        if len(calls) == 1:
            raise alloc_client.Unreachable("allocd down")
        return real(*a, **kw)

    monkeypatch.setattr(alloc_client, "publish_queue", flaky)
    b = _builder(board)
    with caplog.at_level(logging.WARNING, logger="gateway.kanban_watchers"):
        assert b.publish_demand([{"slug": "default"}]) is None        # not reported as published
    assert door == []
    msgs = [r.getMessage() for r in caplog.records]
    assert any("demand" in m and "failed" in m and "allocd down" in m for m in msgs), msgs
    assert b.publish_demand([{"slug": "default"}]) == 2              # next tick: published
    assert door == [("kanban", "mac-studio", 2)]                      # as the canonical pair, never an alias
    assert len(calls) == 2


def test_unreadable_board_is_logged_not_silently_dropped(board, door, caplog):
    def connect(board=None):
        if board.slug == "broken":
            raise RuntimeError("database disk image is malformed")
        return kb.connect()

    gate = SimpleNamespace(band="admitting", spill_reason=None, remote_allowed=True, pool=None, cost=2.0)
    b = kgt.GateTickBuilder(gate, fleet_dir=lambda: board / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=connect)
    with caplog.at_level(logging.WARNING, logger="gateway.kanban_watchers"):
        assert b.publish_demand([{"slug": "default"}, {"slug": "broken"}]) == 2
    assert any("broken" in r.getMessage() for r in caplog.records)


def test_quarantined_or_unopenable_board_is_zero_demand_and_not_reopened(board, door):
    """Corrupt-board guard (operator send-back 17:5x): the demand read never re-opens a board the dispatcher has
    quarantined, or one whose open already raised this tick; with no board readable nothing is published."""
    opened = []

    def connect(board=None):
        opened.append(board.slug)
        if board.slug == "broken":
            raise RuntimeError("file is not a database")
        return kb.connect()

    gate = SimpleNamespace(band="admitting", spill_reason=None, remote_allowed=True, pool=None, cost=2.0)
    b = kgt.GateTickBuilder(gate, fleet_dir=lambda: board / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=connect,
                            skip_board=lambda slug: slug == "quarantined")
    assert b.publish_demand([{"slug": "default"}, {"slug": "quarantined"}]) == 2
    assert "quarantined" not in opened
    opened.clear()
    with pytest.raises(RuntimeError):
        b._tick_connect(board=next(swept([{"slug": "broken"}])))       # an earlier probe this tick hit it
    assert b.publish_demand([{"slug": "default"}, {"slug": "broken"}]) == 2
    assert opened == ["broken", "default"]                             # not re-opened by the demand read
    door.clear()
    assert b.publish_demand([{"slug": "quarantined"}]) is None         # nothing readable: nothing published
    assert door == []
