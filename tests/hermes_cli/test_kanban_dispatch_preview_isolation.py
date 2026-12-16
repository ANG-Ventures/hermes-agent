"""A ``dispatch --dry-run`` preview must never exclude a real dispatch tick (t_31b96b29).

Measured 2026-12-15 17:30:06: the gateway's default-board tick was skipped
(``skipped_locked``) while a CLI ``kanban dispatch --dry-run`` held the board's
``.dispatch.lock`` for 14.69 s, 14.4 s of it in the decide phase. A preview
writes nothing, so it has no claim on the single-writer lock: it now reads the
board through an isolated read-only connection and never takes that lock.
Live/live contention is unchanged.

Synthetic boards only (tmp HERMES_HOME); the live tick runs in a child process
so the flock contention is the real cross-process kind.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from tests.hermes_cli.test_kanban_dispatch_lock import kanban_home, conn  # noqa: F401

_LIVE_TICK = """
import json, os
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
kbd._profile_exists_fn = lambda: (lambda name: True)   # "w" is a real profile on this synthetic board
spawned = []
def spawn(task, workspace_path, board=None):
    spawned.append(getattr(task, "id", task))
    return os.getpid()
with kbc.connect() as conn:
    res = kbd.dispatch_once(conn, spawn_fn=spawn)
print(json.dumps({"skipped": res.skipped_locked, "spawned": [s[0] for s in res.spawned],
                  "spawn_calls": spawned}))
"""


def _live_tick_in_child() -> dict:
    child = subprocess.run([sys.executable, "-c", _LIVE_TICK], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr[-2000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def _board_dump() -> list:
    with kbc.connect(readonly=True) as ro:
        return list(ro.iterdump())


@pytest.fixture(autouse=True)
def _w_is_a_profile(monkeypatch):
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: True))


def _no_spawn(task, workspace_path, board=None):  # a preview must never reach the spawner
    raise AssertionError("dry run called spawn_fn")


def test_live_tick_runs_while_preview_is_held_in_decide(conn, monkeypatch):
    tid = kb.create_task(conn, title="t", assignee="w")
    entered, release = threading.Event(), threading.Event()
    real_locked = kbd._dispatch_once_locked

    def held_in_decide(c, **kw):
        if kw.get("dry_run"):
            entered.set()
            assert release.wait(60), "test never released the preview"
        return real_locked(c, **kw)

    monkeypatch.setattr(kbd, "_dispatch_once_locked", held_in_decide)
    out: dict = {}

    def preview():
        try:
            with kbc.connect() as pc:
                out["res"] = kbd.dispatch_once(pc, dry_run=True, spawn_fn=_no_spawn, entry="cli")
        except BaseException as exc:  # surfaced below
            out["err"] = exc

    t = threading.Thread(target=preview, daemon=True)
    t.start()
    try:
        assert entered.wait(30), "preview never reached decide"
        live = _live_tick_in_child()   # the preview is still parked in decide here
    finally:
        release.set()
        t.join(60)
    assert "err" not in out, out.get("err")
    assert live["skipped"] is False, "a dry-run preview excluded a real dispatch tick"
    assert live["spawned"] == [tid] and live["spawn_calls"] == [tid]
    res = out["res"]
    assert res.skipped_locked is False
    assert res.indicative is True
    assert res.lock_held_s is None, "the preview must never hold the board lock"


def test_live_live_contention_still_excluded(conn):
    kb.create_task(conn, title="t", assignee="w")
    with kbc._dispatch_tick_lock(kb.kanban_db_path()) as held:
        assert held is True
        live = _live_tick_in_child()
    assert live["skipped"] is True
    assert live["spawned"] == [] and live["spawn_calls"] == []


def test_preview_writes_nothing_and_spawns_nothing(conn, monkeypatch):
    tid = kb.create_task(conn, title="t", assignee="w")
    fired: list = []
    monkeypatch.setattr(kb, "_fire_dispatch_tick_hook",
                        lambda result, board=None, dry_run=False: fired.append(dry_run))
    before = _board_dump()
    res = kbd.dispatch_once(conn, dry_run=True, spawn_fn=_no_spawn, entry="cli")
    assert _board_dump() == before, "a dry-run preview wrote to the board"
    assert res.indicative is True and res.skipped_locked is False
    assert [s[0] for s in res.spawned] == [tid], "the preview still reports what a tick would spawn"
    assert fired == [True], "the tick hook must only ever see the preview as dry_run"
    # The board lock was never taken: a live holder can take it straight after.
    with kbc._dispatch_tick_lock(kb.kanban_db_path()) as held:
        assert held is True


def test_preview_under_a_live_holder_names_it_and_still_previews(conn):
    tid = kb.create_task(conn, title="t", assignee="w")
    with kbc._dispatch_tick_lock(kb.kanban_db_path()) as held:
        assert held is True
        res = kbd.dispatch_once(conn, dry_run=True, spawn_fn=_no_spawn, entry="cli")
        assert res.skipped_locked is False and res.indicative is True
        assert [s[0] for s in res.spawned] == [tid]
        assert res.lock_holder.get("pid") is not None, "the preview names the live tick it ran beside"


def test_preview_refuses_writes_at_the_connection(conn, monkeypatch):
    """Belt and braces: the preview's reads go through a query_only connection, so a dry-run code path
    that ever tries to write fails loudly instead of writing without the single-writer lock."""
    kb.create_task(conn, title="t", assignee="w")
    seen: dict = {}
    real_locked = kbd._dispatch_once_locked

    def probe(c, **kw):
        if kw.get("dry_run"):
            seen["query_only"] = c.execute("PRAGMA query_only").fetchone()[0]
            with pytest.raises(Exception):
                c.execute("UPDATE tasks SET title = 'x'")
        return real_locked(c, **kw)

    monkeypatch.setattr(kbd, "_dispatch_once_locked", probe)
    kbd.dispatch_once(conn, dry_run=True, spawn_fn=_no_spawn, entry="cli")
    assert seen == {"query_only": 1}


def test_cli_dry_run_previews_beside_a_live_holder(conn, capsys):
    """The real CLI verb: ``kanban dispatch --dry-run --json`` while a live tick holds the lock."""
    from hermes_cli.kanban import _cmd_dispatch

    tid = kb.create_task(conn, title="t", assignee="w")
    before = _board_dump()
    with kbc._dispatch_tick_lock(kb.kanban_db_path()) as held:
        assert held is True
        assert _cmd_dispatch(argparse.Namespace(dry_run=True, json=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["skipped_locked"] is False
    assert data["lock_holder"]["pid"] == os.getpid()
    assert tid in json.dumps(data["spawned"])
    assert _board_dump() == before


def test_preview_runs_no_reaper_or_reclaim_sweep(conn, monkeypatch):
    """The locked dry tick still reaps, reclaims and promotes for real; the preview must do none of it."""
    called: list = []
    for name in ("reap_worker_zombies", "reap_terminal_workers", "detect_crashed_workers",
                 "reconcile_orphaned_running", "detect_stale_running", "enforce_max_runtime"):
        monkeypatch.setattr(kbd, name, lambda *a, _n=name, **k: called.append(_n) or [])
    kbd.dispatch_once(conn, dry_run=True, spawn_fn=_no_spawn, entry="cli")
    assert called == []
    kbd.dispatch_once(conn, dry_run=True, spawn_fn=_no_spawn)   # non-CLI dry run: unchanged, sweeps run
    assert "detect_crashed_workers" in called and "reap_terminal_workers" in called


def test_preview_keeps_pr_owner_verdict_without_the_audit_write(conn, monkeypatch):
    """Prism P1 on #1038: the PR-owner guard ledgers ``pr_owner_stale_skipped`` (a write) for a heartbeating
    owner whose run is 2 h+ old. On the preview's query_only connection that write aborted the whole preview.
    The preview keeps the guard's verdict (the helper is held) and skips the audit write."""
    import socket
    import time

    from hermes_cli import kanban_pr_owner as kpo
    from tests.hermes_cli.test_kanban_pr_owner import PR, _dead_pid

    monkeypatch.setattr(kpo, "pr_head_committed_at", lambda repo, n, **kw: int(time.time()) - 3 * 3600)
    monkeypatch.setattr(kpo, "_gh_json", lambda path: None)
    monkeypatch.setattr(kpo, "_STATE_CACHE", {}, raising=False)
    owner = kb.create_task(conn, title=f"parity sync {PR}", assignee="w")
    assert kb.claim_task(conn, owner, claimer=f"{socket.gethostname()}:{_dead_pid()}")
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET started_at = ?, last_heartbeat_at = ? WHERE task_id = ?",
                     (now - 3 * 3600, now - 60, owner))
        conn.execute("UPDATE tasks SET started_at = ?, last_heartbeat_at = ? WHERE id = ?",
                     (now - 3 * 3600, now - 60, owner))
    helper = kb.create_task(conn, title=f"fix {PR}", assignee="w")
    before = _board_dump()
    res = kbd.dispatch_once(conn, dry_run=True, spawn_fn=_no_spawn, entry="cli")
    assert res.indicative is True
    assert helper not in json.dumps([s[0] for s in res.spawned]), "the guard verdict must still hold the helper"
    assert _board_dump() == before, "a dry-run preview wrote to the board"
    # A real guard call (writable connection) still ledgers the event once.
    assert kb.check_respawn_guard(conn, helper, detail={}) == kpo.GUARD_REASON
    assert sum(e.kind == kpo.STALE_SKIP_EVENT for e in kb.list_events(conn, owner)) == 1
