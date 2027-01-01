"""The gateway tick series ``var/gate-ticks.jsonl`` (Fleet Work Allocation
spec v0.3 §3.6, AC-12; card t_90887924).

ONE line per gateway tick, written from the tick loop in
``gateway.kanban_watchers`` after the board loop; ZERO lines from
``kanban dispatch --dry-run`` or a standalone-daemon tick, which share
``GateTickBuilder.build()``. Drives the real watcher loop (the fair-dispatch
harness), the real one-shot CLI and the real daemon.
"""

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import kanban_gate_series as series
from gateway import kanban_gate_tick as kgt
from gateway import kanban_watchers as watchers
from hermes_cli import config, kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_load_gate as klg

from tests.gateway.test_kanban_dispatcher_standby import Clock, cancel, runner


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK",
                "HERMES_KANBAN_DISPATCH_IN_GATEWAY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg = {"kanban": {"dispatch_interval_seconds": 2, "auto_decompose": False}}
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    monkeypatch.setattr(kbd, "resolve_max_in_progress", lambda value: value)
    kb.init_db()
    return home


def _lines(home: Path) -> list:
    p = series.series_path(home)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


@pytest.fixture
def two_boards(home, monkeypatch):
    """Two boards, allowance 4/tick, a fake dispatch that leaves 1 portable
    row waiting on 'subs-ace' and routes every ready row."""
    ready = {"default": 10, "subs-ace": 3}
    monkeypatch.setattr(kb, "list_boards", lambda **kw: [{"slug": "default"}, {"slug": "subs-ace"}])
    monkeypatch.setattr(kb, "count_spawnable_demand", lambda conn, **kw: ready[conn.slug])
    real_connect = kb.connect

    def connect(board=None, **kw):
        slug = getattr(board, "slug", board)    # a sweep opens a board through its handle
        if slug in ready:
            return SimpleNamespace(slug=slug, close=lambda: None)
        return real_connect(board=board, **kw)

    monkeypatch.setattr(kb, "connect", connect)
    monkeypatch.setattr(kbd, "has_spawnable_ready", lambda conn: True)
    monkeypatch.setattr(kbd, "reap_worker_zombies", Mock(return_value=[]))

    def fake_dispatch(conn, *, board=None, spawn_paused=None, spawn_limit=None, **kw):
        # A real DB statement inside the tick so `queries` is observable.
        with kb.connect_closing() as real:
            real.execute("SELECT count(*) FROM tasks").fetchone()
        res = kb.DispatchResult()
        n = 0 if spawn_paused else min(ready[board], spawn_limit if spawn_limit is not None else 99)
        res.spawned = [(f"{board}-{ready[board] - i}", "alpha", None) for i in range(n)]
        res.rows_routed = ready[board]
        if board == "subs-ace":
            res.portable_waiting = 1
        ready[board] -= n
        return res

    monkeypatch.setattr(kbd, "dispatch_once", fake_dispatch)
    monkeypatch.setattr(klg.LoadGate, "admit_now", lambda self, **kw: (4, None))
    clock = Clock()
    monkeypatch.setattr(watchers, "asyncio", SimpleNamespace(
        sleep=clock.sleep, to_thread=asyncio.to_thread, CancelledError=asyncio.CancelledError,
        create_task=asyncio.create_task, shield=asyncio.shield,
    ))
    return SimpleNamespace(clock=clock, home=home)


async def _run_ticks(clock, n_resumes: int):
    b = runner()
    task = asyncio.create_task(b._kanban_dispatcher_watcher())
    try:
        for _ in range(n_resumes):
            _delay, resume = await clock.paused(task)
            resume.set_result(None)
    finally:
        await cancel(task, b)


@pytest.mark.asyncio
async def test_one_line_per_gateway_tick_with_every_field(two_boards):
    """AC-12: each gateway tick appends exactly one complete line.
    Mutation: remove the append from the tick loop -> 0 lines (RED)."""
    await _run_ticks(two_boards.clock, 4)
    lines = _lines(two_boards.home)
    assert len(lines) >= 2, lines
    for rec in lines:
        assert set(series.FIELDS) <= set(rec), set(series.FIELDS) - set(rec)
        assert rec["path"] == "gateway"
        assert rec["boards"] == 2
        assert rec["allowance"] == 4
        # 4 granted, 4 spawned across both boards after the _spare pass.
        assert rec["allowance_unused"] == 0
        assert rec["portable_waiting"] == 1
        assert rec["tick_ms_cpu"] >= 0 and rec["tick_ms_wall"] >= 0
    # The first tick routed 13 ready rows across both boards: rows_routed is
    # read from the board loop, so a tick_ms measured around build() alone
    # (mutation) would leave it at 0.
    assert lines[0]["rows_routed"] == 13
    assert lines[0]["queries"] >= 2


@pytest.mark.asyncio
async def test_a_gateway_tick_runs_with_the_short_switch_interval(two_boards, monkeypatch):
    """t_28214568: every board of a gateway tick is dispatched with the short switch interval, and the interval the
    gateway had is back between ticks. Mutation: a plain step scope in the tick -> the boards see 5 ms (RED)."""
    from utils.gil import SHORT_SWITCH_INTERVAL_S
    before = sys.getswitchinterval()
    sys.setswitchinterval(0.005)
    seen = []
    inner = kbd.dispatch_once

    def recording(conn, **kw):
        seen.append(sys.getswitchinterval())
        return inner(conn, **kw)

    monkeypatch.setattr(kbd, "dispatch_once", recording)
    try:
        await _run_ticks(two_boards.clock, 2)
        assert len(seen) >= 2 and seen == pytest.approx([SHORT_SWITCH_INTERVAL_S] * len(seen)), seen
        assert sys.getswitchinterval() == pytest.approx(0.005)
    finally:
        sys.setswitchinterval(before)


@pytest.mark.asyncio
async def test_allowance_unused_is_read_after_spare_redistribution(two_boards, monkeypatch):
    """Board 'default' spawns nothing; its quota passes to 'subs-ace' through
    _spare. Allowance 1, one local spawn -> allowance_unused 0, never 1."""
    monkeypatch.setattr(klg.LoadGate, "admit_now", lambda self, **kw: (1, None))
    inner = kbd.dispatch_once

    def capped(conn, *, board=None, **kw):
        if board == "default":
            return kb.DispatchResult()
        return inner(conn, board=board, **kw)

    monkeypatch.setattr(kbd, "dispatch_once", capped)
    await _run_ticks(two_boards.clock, 2)
    first = _lines(two_boards.home)[0]
    assert first["allowance"] == 1
    assert first["allowance_unused"] == 0, first


def test_dry_run_and_standalone_daemon_add_no_line(home, monkeypatch):
    """AC-12 negative: neither 5 one-shot dry-runs nor one standalone-daemon
    tick may append. The daemon tick goes through GateTickBuilder.build()
    (asserted), so moving the append into build() turns this RED. The one-shot
    CLI calls plan_pool() directly, not build(), on the current tree."""
    from hermes_cli import kanban_ops as kops
    from gateway import kanban_gate_tick as kgt

    built = []
    real_build = kgt.GateTickBuilder.build

    def spy_build(self, boards):
        built.append(1)
        return real_build(self, boards)

    monkeypatch.setattr(kgt.GateTickBuilder, "build", spy_build)
    monkeypatch.setattr(klg, "sample_loadavg", lambda: (1.0, 1.0))
    monkeypatch.setattr(klg, "sample_cpu_busy", lambda prev=None, block=0.0: (0.1, None))
    monkeypatch.setattr(config, "load_config", lambda: {"kanban": {"dispatch_load_gate": {}}})
    for _ in range(5):
        assert kops._cmd_dispatch(argparse.Namespace(dry_run=True, json=False, max=None,
                                                     max_running=None, failure_limit=2)) == 0
    stop = threading.Event()
    ticks = []

    def on_tick(_res):
        ticks.append(1)
        stop.set()

    kbd.run_daemon(interval=0.01, stop_event=stop, on_tick=on_tick,
                   load_gate=klg.LoadGate({}, os.cpu_count() or 1))
    assert ticks == [1]
    assert built, "the daemon tick must go through GateTickBuilder.build()"
    assert _lines(home) == []


def test_rotation_renames_once_per_utc_day_and_keeps_14(tmp_path):
    p = tmp_path / "var" / series.SERIES_FILE
    day = 86400
    t0 = 1_791_000_000.0
    for i in range(17):
        now = t0 + i * day
        series.append_record(p, {"ts": now}, now=now)
        os.utime(p, (now, now))
    rotated = sorted(p.parent.glob("gate-ticks.????-??-??.jsonl"))
    assert len(rotated) == 14
    # The live file holds only today's line; no line was lost or duplicated
    # across the kept window.
    assert len(p.read_text().splitlines()) == 1
    assert all(len(r.read_text().splitlines()) == 1 for r in rotated)
    # Same UTC day: no rename.
    assert series.rotate(p, t0 + 16 * day + 60) is None


def test_rotation_never_overwrites_an_existing_archive(tmp_path):
    """Prism 9376e97343ca: a clock step back after a rotation must not let the
    next rotation replace the day's archive."""
    p = tmp_path / "var" / series.SERIES_FILE
    t0 = 1_791_000_000.0
    series.append_record(p, {"n": 1}, now=t0)
    os.utime(p, (t0, t0))
    series.append_record(p, {"n": 2}, now=t0 + 86400)       # rotates day0 -> archive
    os.utime(p, (t0, t0))                             # clock stepped back: live file dated day0 again
    series.rotate(p, t0 + 86400)
    (arch,) = p.parent.glob("gate-ticks.????-??-??.jsonl")
    assert [json.loads(l)["n"] for l in arch.read_text().splitlines()] == [1, 2]


def test_failed_append_rolls_back_the_partial_line(tmp_path, monkeypatch):
    """Prism 12af5c33fcb9: a short write is completed, a failed one truncated."""
    p = tmp_path / "var" / series.SERIES_FILE
    series.append_record(p, {"n": 1})
    real = os.write
    calls = {"n": 0}

    def short_then_fail(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(fd, data[:5])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(series.os, "write", short_then_fail)
    with pytest.raises(OSError):
        series.append_record(p, {"n": 2})
    monkeypatch.setattr(series.os, "write", real)
    series.append_record(p, {"n": 3})
    assert [json.loads(l)["n"] for l in p.read_text().splitlines()] == [1, 3]


def test_failed_rotation_merge_leaves_the_archive_untouched(tmp_path, monkeypatch):
    """Prism 2468447f9fca: a disk-full merge into an existing archive is rolled
    back, so a retried rotation neither truncates nor duplicates lines."""
    p = tmp_path / "var" / series.SERIES_FILE
    t0 = 1_791_000_000.0
    series.append_record(p, {"n": 1}, now=t0)
    os.utime(p, (t0, t0))
    series.append_record(p, {"n": 2}, now=t0 + 86400)
    os.utime(p, (t0, t0))
    (arch,) = p.parent.glob("gate-ticks.????-??-??.jsonl")
    before = arch.read_bytes()
    real = os.write
    monkeypatch.setattr(series.os, "write", lambda fd, data: real(fd, data[:3]) if len(data) > 3 else (_ for _ in ()).throw(OSError(28, "full")))
    with pytest.raises(OSError):
        series.rotate(p, t0 + 86400)
    monkeypatch.setattr(series.os, "write", real)
    assert arch.read_bytes() == before and p.exists()
    series.rotate(p, t0 + 86400)
    assert [json.loads(l)["n"] for l in arch.read_text().splitlines()] == [1, 2]


def test_crash_between_merge_and_unlink_never_duplicates_records(tmp_path, monkeypatch):
    """Apollo review r1 (t_90887924), Prism 2468447f9fca: a crash after the
    archive merge but before the live file is unlinked must not re-append the
    same ticks on the next rotation (the I-0 query sums this series)."""
    p = tmp_path / "var" / series.SERIES_FILE
    t0 = 1_791_000_000.0
    series.append_record(p, {"n": 1}, now=t0)
    os.utime(p, (t0, t0))
    series.append_record(p, {"n": 2}, now=t0 + 86400)       # day0 archive holds n=1
    os.utime(p, (t0, t0))                             # clock step back: live dated day0
    (arch,) = p.parent.glob("gate-ticks.????-??-??.jsonl")
    real_unlink = Path.unlink

    def crash_on_live(self, *a, **kw):
        if self == p:
            raise OSError("simulated crash before unlink")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", crash_on_live)
    with pytest.raises(OSError):
        series.rotate(p, t0 + 86400)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert p.exists()
    series.rotate(p, t0 + 86400)                      # the retry after the crash
    assert not p.exists()
    assert [json.loads(l)["n"] for l in arch.read_text().splitlines()] == [1, 2]
    assert not list(p.parent.glob(".*.tmp"))


def test_pool_budget_is_the_plan_budget_before_any_take():
    """Prism 24de3acc1c0b: an unpinned take with the signal off decrements
    slots without counting `taken`; the series must still record the grant."""
    from hermes_cli import kanban_worker_pool as kwp
    host = kwp.PoolHost(name="ace-ai", ssh_host="ace-ai", ssh_user=kwp.SSH_USER, slots=4,
                        capacity_pct=0.8, absence="required", profiles=("alpha",),
                        state="active", enabled=True, priority=0)
    plan = kwp.SpilloverPlan(hosts={"ace-ai": host}, slots={"ace-ai": 4})
    budget = plan.budget
    for _ in range(4):
        assert plan.take("alpha") is not None
    rec = series.tick_record(ts=0.0, gate=SimpleNamespace(), tick=SimpleNamespace(remote_plan=plan, band="spilling", spill_reason="load"),
                             builder=SimpleNamespace(), allowance=0, pool_budget=budget, spawn_paused=None,
                             local_spawned=0, results=[], tick_ms_cpu=1.0, tick_ms_wall=1.0, boards=1, queries=0)
    assert rec["pool_budget"] == 4 and rec["pool_free_by_host"] == {"ace-ai": 0}


@pytest.mark.asyncio
async def test_leases_are_renewed_before_the_pool_is_probed_and_the_boards_dispatched(two_boards, monkeypatch):
    """2026-12-29: leases last renewed 05:21 lapsed 05:51:27 while the restarted gateway's first tick (05:48-05:59)
    was still dispatching; the renewal waited for the tick's end. Pool planning (ssh probes) comes after the renewal."""
    order: list = []
    real_dispatch, real_plan = kbd.dispatch_once, kgt.GateTickBuilder.plan_pool
    monkeypatch.setattr(kgt.GateTickBuilder, "renew_reservations",
                        lambda self, **kw: order.append("renew" if self._boards else "renew without boards"))
    monkeypatch.setattr(kgt.GateTickBuilder, "plan_pool",
                        lambda self, *a, **kw: (order.append("plan"), real_plan(self, *a, **kw))[1])
    monkeypatch.setattr(kbd, "dispatch_once", lambda conn, **kw: (order.append("dispatch"), real_dispatch(conn, **kw))[1])
    await _run_ticks(two_boards.clock, 2)
    assert order[:3] == ["renew", "plan", "dispatch"], order


def _tick_line(ts: float, wall_s: float) -> dict:
    return {"ts": ts, "tick_ms_wall": wall_s * 1000.0, "slowest_step": "spawn.unlocked", "slowest_ms": wall_s * 600.0}


def test_status_file_carries_the_last_tick_and_the_15_minute_median(tmp_path):
    """t_d8da4bc1: the tick's total and slowest step, where a monitor reads them without the rotating agent.log."""
    p, window, t0 = tmp_path / "var" / "gate-ticks.jsonl", series.TickWindow(), 1_800_000_000.0
    for i, wall in enumerate((10.0, 30.0, 50.0)):
        status = series.publish(p, _tick_line(t0 + 60 * i, wall), window=window)
    assert json.loads((p.parent / series.STATUS_FILE).read_text()) == status
    assert (status["ticks"], status["median_s"], status["max_s"], status["tick_s"]) == (3, 30.0, 50.0, 50.0)
    assert (status["slowest_step"], status["slowest_s"]) == ("spawn.unlocked", 30.0)
    assert status["target_s"] == series.TICK_TARGET_S and status["over_target"] is True
    assert len(p.read_text().splitlines()) == 3                       # the series still gets its one line a tick
    # A tick the window no longer covers is not in the median.
    status = series.publish(p, _tick_line(t0 + 120 + series.TICK_WINDOW_S + 1, 5.0), window=window)
    assert (status["ticks"], status["median_s"], status["over_target"]) == (1, 5.0, False)


def test_a_restarted_gateway_refills_the_window_from_the_series(tmp_path):
    p, t0 = tmp_path / "var" / "gate-ticks.jsonl", 1_800_000_000.0
    before = series.TickWindow()
    for i, wall in enumerate((40.0, 60.0, 80.0)):
        series.publish(p, _tick_line(t0 + 60 * i, wall), window=before)
    status = series.publish(p, _tick_line(t0 + 240, 20.0), window=series.TickWindow())
    assert (status["ticks"], status["median_s"]) == (4, 50.0)


def test_the_slowest_step_is_a_top_level_step_never_a_sub_step():
    rec = series.tick_record(ts=0.0, gate=SimpleNamespace(), tick=SimpleNamespace(remote_plan=None, band="admitting", spill_reason=None),
                             builder=SimpleNamespace(), allowance=0, pool_budget=None, spawn_paused=None,
                             local_spawned=0, results=[], tick_ms_cpu=1.0, tick_ms_wall=20000.0, boards=1, queries=0,
                             steps={"gate_build": 9000.0, "gate_build/pool_probe": 8000.0, "spawn.unlocked": 4000.0,
                                    "spawn/identity_probe": 99999.0})
    assert (rec["slowest_step"], rec["slowest_ms"]) == ("gate_build", 9000.0)
    assert rec["steps_ms"]["unattributed"] == 7000.0
