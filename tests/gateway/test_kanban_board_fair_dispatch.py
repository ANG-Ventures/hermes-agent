"""The gateway dispatcher splits ONE load-gate allowance across boards (t_f78d1938).

2026-09-28: the allowance was consumed board-by-board in a fixed order, default
first. With 17 ready cards on default and allowance 4, the subs-ace board got
ZERO spawns for 93 minutes with 7 ready P1 cards. This drives the real watcher
loop over two boards and asserts the second board gets a spawn every tick.
"""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import kanban_watchers as watchers
from hermes_cli import config, kanban_db as kb, kanban_db_boards
# Upstream split the dispatcher surface out of kanban_db: the gateway reads dispatch_once /
# has_spawnable_ready / reap_worker_zombies / resolve_max_in_progress from kanban_db_dispatch.
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_load_gate as klg

from tests.gateway.test_kanban_dispatcher_standby import Clock, cancel, runner


@pytest.fixture
def boards(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK",
                "HERMES_KANBAN_DISPATCH_IN_GATEWAY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg = {"kanban": {"dispatch_interval_seconds": 2, "auto_decompose": False}}
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    monkeypatch.setattr(kbd, "resolve_max_in_progress", lambda value: value)
    kb.init_db()

    # "default" first in board order, exactly like the incident.
    ready = {"default": 10, "subs-ace": 3}
    calls = []
    monkeypatch.setattr(
        kb, "list_boards",
        lambda **kw: [{"slug": "default"}, {"slug": "subs-ace"}],
    )
    monkeypatch.setattr(
        kb, "connect",
        lambda board=None, **kw: SimpleNamespace(slug=getattr(board, "slug", board), close=lambda: None),
    )
    monkeypatch.setattr(
        kb, "count_spawnable_demand",
        lambda conn, **kw: ready[conn.slug],
    )
    monkeypatch.setattr(kbd, "has_spawnable_ready", lambda conn: True)
    monkeypatch.setattr(kbd, "reap_worker_zombies", Mock(return_value=[]))

    def fake_dispatch(conn, *, board=None, spawn_paused=None, spawn_limit=None, **kw):
        res = kb.DispatchResult()
        n = 0 if spawn_paused else min(ready[board], spawn_limit if spawn_limit is not None else 99)
        res.spawned = [(f"{board}-{ready[board] - i}", "alpha", None) for i in range(n)]
        ready[board] -= n
        calls.append((board, spawn_limit, spawn_paused, n))
        return res

    monkeypatch.setattr(kbd, "dispatch_once", fake_dispatch)
    # Host has room for exactly 4 new workers every tick.
    monkeypatch.setattr(klg.LoadGate, "admit_now", lambda self, **kw: (4, None))
    clock = Clock()
    monkeypatch.setattr(watchers, "asyncio", SimpleNamespace(
        sleep=clock.sleep, to_thread=asyncio.to_thread, CancelledError=asyncio.CancelledError,
        create_task=asyncio.create_task, shield=asyncio.shield,
    ))
    return SimpleNamespace(ready=ready, calls=calls, clock=clock, home=home)


@pytest.mark.asyncio
async def test_second_board_gets_a_spawn_every_tick(boards, caplog):
    caplog.set_level(logging.INFO)
    b = runner()
    task = asyncio.create_task(b._kanban_dispatcher_watcher())
    per_tick = []
    try:
        # Initial 5 s wiring delay, then tick sleeps; resume until 3 ticks ran.
        for _ in range(40):
            _delay, resume = await boards.clock.paused(task)
            resume.set_result(None)
            ticks = len(boards.calls) // 2
            if ticks >= 3:
                break
        per_tick = [
            dict((c[0], c[3]) for c in boards.calls[i:i + 2])
            for i in range(0, 6, 2)
        ]
    finally:
        await cancel(task, b)
    assert len(per_tick) == 3, boards.calls
    # subs-ace had 3 ready and gets >= 1 on every tick while it has work.
    assert [t["subs-ace"] for t in per_tick] == [2, 1, 0], per_tick
    assert all(sum(t.values()) == 4 for t in per_tick), per_tick
    # One [board] line per board with ready cards, naming starvation.
    lines = [r.getMessage() for r in caplog.records
             if "ready=" in r.getMessage() and "starved=" in r.getMessage()]
    assert any(l.startswith("kanban dispatcher [subs-ace]: ready=3 quota=2 spawned=2 starved=0")
               for l in lines), lines


@pytest.mark.asyncio
async def test_quota_a_board_cannot_use_passes_to_the_next_board(boards, monkeypatch):
    """Allowance 1; default gets the quota but its concurrency cap lets it
    spawn nothing. The unused quota must reach subs-ace this same tick."""
    monkeypatch.setattr(klg.LoadGate, "admit_now", lambda self, **kw: (1, None))
    inner = kbd.dispatch_once

    def capped(conn, *, board=None, spawn_paused=None, spawn_limit=None, **kw):
        if board == "default":
            boards.calls.append((board, spawn_limit, spawn_paused, 0))
            return kb.DispatchResult()
        return inner(conn, board=board, spawn_paused=spawn_paused,
                     spawn_limit=spawn_limit, **kw)

    monkeypatch.setattr(kbd, "dispatch_once", capped)
    b = runner()
    task = asyncio.create_task(b._kanban_dispatcher_watcher())
    try:
        for _ in range(40):
            _delay, resume = await boards.clock.paused(task)
            resume.set_result(None)
            if len(boards.calls) >= 2:
                break
    finally:
        await cancel(task, b)
    first_tick = dict((c[0], c) for c in boards.calls[:2])
    # default was offered the quota first (tick 0 rotation) and spawned 0.
    assert first_tick["default"][1] == 1, boards.calls
    assert first_tick["default"][3] == 0, boards.calls
    # subs-ace is not paused and spawns the unused quota.
    assert first_tick["subs-ace"][2] is None, boards.calls
    assert first_tick["subs-ace"][1] == 1, boards.calls
    assert first_tick["subs-ace"][3] == 1, boards.calls


CARDS = ["t_1dd8b5d8", "t_0c3b4407", "t_cb1d6ae2", "t_138ed5f8"]
REFUSAL = "linear_native_unknown (AttributeError: module 'settings' has no attribute 'MORATORIUM_INTAKE_KEY')"


@pytest.fixture
def starvation(boards, monkeypatch, caplog):
    """The 17:48:51 tick (ready=4, quota=4, allowance=16), replayed at chosen times through the real watcher loop."""
    import time

    caplog.set_level(logging.INFO)
    boards.ready.update(default=0, **{"subs-ace": 4})
    st = SimpleNamespace(now=10_000, allowance=16, pause=None, stopped=False, spawn=False, held=0, load=False,
                         filed=[], resolved=[], resolve_ok=True)
    monkeypatch.setattr(klg.LoadGate, "admit_now", lambda self, **kw: (st.allowance, st.pause))
    monkeypatch.setattr(watchers, "_kanban_dispatch_allowed", lambda: not st.stopped)
    monkeypatch.setattr(watchers, "time", SimpleNamespace(**{**vars(time), "time": lambda: st.now}))
    monkeypatch.setattr(watchers, "_file_dispatch_starvation",
                        lambda slug, message: st.filed.append((slug, message)) or True)
    monkeypatch.setattr(watchers, "_resolve_dispatch_starvation",
                        lambda slug: st.resolved.append(slug) or st.resolve_ok)

    def dispatch(conn, *, board=None, **kw):
        res = kb.DispatchResult()
        if board == "subs-ace" and st.spawn:
            res.spawned = [(tid, "alpha", "") for tid in CARDS]
            res.placed = [(tid, "gpu-box") for tid in CARDS]
        elif board == "subs-ace":
            res.claim_refusals = dict.fromkeys(CARDS[st.held:], REFUSAL)
            res.placement_affinity = {tid: {"host": "none"} for tid in CARDS[:st.held]}
            res.placement_waits = dict.fromkeys(CARDS[:st.held], "requires_unsatisfied:gpu")
            if st.load:
                res.placement_waits[CARDS[-1]] = "studio_load (held since 01:10: load 190)"
        return res

    monkeypatch.setattr(kbd, "dispatch_once", dispatch)

    async def run(steps):
        """Each step: (seconds since start, state changes, items filed so far, items resolved so far)."""
        b = runner()
        task = asyncio.create_task(b._kanban_dispatcher_watcher())
        sleeps = 1  # one initial wiring delay, then the 2 s interval sleeps in two 1 s slices
        try:
            _, resume = await boards.clock.paused(task)
            for offset, changes, filed, resolved in steps:
                st.now = 10_000 + offset
                vars(st).update(changes)
                for _ in range(sleeps):
                    resume.set_result(None)
                    _, resume = await boards.clock.paused(task)  # the last one: the tick completed
                sleeps = 2
                assert (len(st.filed), len(st.resolved)) == (filed, resolved), offset
        finally:
            await cancel(task, b)

    st.run, st.ready = run, boards.ready
    return st


@pytest.mark.asyncio
async def test_board_starvation_opens_one_item_and_a_remote_spawn_resolves_it(starvation, caplog):
    await starvation.run([
        (0, {}, 0, 0), (2700, {}, 0, 0), (2701, {}, 1, 0), (2800, {}, 1, 0),
        (2900, {"spawn": True}, 1, 1), (2960, {}, 1, 1),
        (3000, {"spawn": False}, 1, 1), (5701, {}, 2, 1),
    ])
    slug, message = starvation.filed[0]
    assert slug == "subs-ace" and set(starvation.resolved) == {"subs-ace"}
    assert all(f"{tid}={REFUSAL}" in message for tid in CARDS)
    assert "ready=4 quota=4 spawned=4 starved=0" in caplog.text
    line = next(r.getMessage() for r in caplog.records if "ready=4 quota=4 spawned=0 starved=4" in r.getMessage())
    assert all(f"{tid}={REFUSAL}" in line for tid in CARDS)


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", [{"allowance": 0}, {"pause": "host load"}, {"stopped": True}])
async def test_a_tick_without_allowance_neither_ends_nor_advances_the_episode(starvation, gap):
    back = {"allowance": 16, "pause": None, "stopped": False}
    await starvation.run([
        (0, {}, 0, 0), (2100, {}, 0, 0),             # 35 starved minutes
        (2160, gap, 0, 0),
        (2220, back, 0, 0), (2800, {}, 0, 0),        # 46.7 min on the wall, 44.7 min starved
        (2880, {}, 1, 0),                            # 35 + 11 starved minutes
        (2940, gap, 1, 0), (3000, back, 1, 0),       # and a gap does not close the open item
    ])


@pytest.mark.asyncio
async def test_no_ready_card_resolves_the_item_and_an_unreadable_board_does_not(starvation, monkeypatch):
    count = kb.count_spawnable_demand

    def unreadable(conn, **kw):
        raise OSError("disk I/O error")

    await starvation.run([(0, {}, 0, 0), (2701, {}, 1, 0)])
    monkeypatch.setattr(kb, "count_spawnable_demand", unreadable)
    await starvation.run([(2760, {}, 1, 0)])
    monkeypatch.setattr(kb, "count_spawnable_demand", count)
    starvation.ready["subs-ace"] = 0
    await starvation.run([(2820, {"resolve_ok": False}, 1, 1),   # a failed resolve is tried again
                          (2880, {"resolve_ok": True}, 1, 2), (2940, {}, 1, 2)])


@pytest.mark.asyncio
async def test_a_restart_that_cures_the_starvation_resolves_the_old_item(starvation):
    await starvation.run([(0, {}, 0, 0), (2701, {}, 1, 0)])
    await starvation.run([(2800, {"spawn": True}, 1, 1)])  # a new watcher: nothing carried in memory


@pytest.mark.asyncio
async def test_only_requires_held_cards_hold_the_episode(starvation):
    await starvation.run([
        (0, {"held": 3}, 0, 0), (2100, {}, 0, 0),    # one card of four is not held: 35 starved minutes
        (2160, {"held": 4}, 0, 0), (9000, {}, 0, 0),
        (9060, {"held": 0}, 0, 0), (9640, {}, 0, 0), # 44.7 starved minutes
        (9720, {}, 1, 0), (9780, {"held": 4}, 1, 0), # and an all-held tick does not close the open item
    ])


@pytest.mark.asyncio
async def test_a_hold_of_the_agent_start_line_is_not_starvation(starvation):
    await starvation.run([
        (0, {"load": True}, 0, 0), (17000, {}, 0, 0),              # 4.7 h held
        (17060, {"load": False}, 0, 0), (19760, {}, 0, 0),         # 45 starved minutes, counted from the release
        (19770, {}, 1, 0), (19800, {"load": True}, 1, 0),          # and a hold does not close an open item
    ])


@pytest.mark.asyncio
async def test_a_failed_marker_write_still_resolves_the_item(starvation, monkeypatch):
    touch = watchers.Path.touch

    def fail(self, *a, **kw):
        if self.name.startswith("dispatch-starved-"):
            raise OSError("read-only file system")
        return touch(self, *a, **kw)

    monkeypatch.setattr(watchers.Path, "touch", fail)
    await starvation.run([(0, {}, 0, 0), (2701, {}, 1, 0), (2760, {}, 1, 0),
                          (2820, {"spawn": True}, 1, 1), (2880, {}, 1, 1)])


def test_dispatch_starvation_opens_and_closes_one_inbox_item(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="0123456789ab: open count=1\n"))
    monkeypatch.setattr(watchers.subprocess, "run", run)
    stamp = "\n-# fault=no-spawns\n-# family=kanban-dispatch:house-voice"
    assert watchers._file_dispatch_starvation("house-voice", "dispatch stalled")
    assert run.call_args.args[0][2:] == ["add", "--producer", "kanban-dispatch:house-voice", "--sev", "warn"]
    assert run.call_args.kwargs["input"] == "dispatch stalled" + stamp
    assert watchers._resolve_dispatch_starvation("house-voice")
    assert run.call_args.args[0][2:] == ["receipt", "--producer", "kanban-dispatch:house-voice"]
    assert run.call_args.kwargs["input"].startswith("✅ ") and run.call_args.kwargs["input"].endswith(stamp)
    run.return_value.stdout = "held: agent log /x\n"   # planned-down window: nothing is open yet
    assert not watchers._file_dispatch_starvation("house-voice", "dispatch stalled")
    run.return_value.returncode = 3                    # split disabled
    assert not watchers._file_dispatch_starvation("house-voice", "dispatch stalled")
    assert not watchers._resolve_dispatch_starvation("house-voice")


@pytest.mark.asyncio
async def test_a_bad_archived_flag_on_one_board_does_not_stop_dispatch_on_the_others(boards, monkeypatch):
    """The strict listing refused, the tick fell back to ``default`` alone and subs-ace got no spawn."""
    monkeypatch.setattr(kb, "list_boards", kanban_db_boards.list_boards)
    kb.write_board_metadata("subs-ace", name="subs")
    kb.write_board_metadata("odd", name="odd")
    kb.board_metadata_path("odd").write_text('{"archived": "false"}', encoding="utf-8")
    b = runner()
    task = asyncio.create_task(b._kanban_dispatcher_watcher())
    try:
        for _ in range(40):
            _delay, resume = await boards.clock.paused(task)
            resume.set_result(None)
            if len(boards.calls) >= 2:
                break
    finally:
        await cancel(task, b)
    assert {c[0]: c[3] for c in boards.calls[:2]} == {"default": 2, "subs-ace": 2}, boards.calls
    assert "odd" not in {c[0] for c in boards.calls}
