"""t_3846fcfa: no worker on a crash retry of a step the operator recorded DONE; such a run never blocks assign.

Replays t_0100952f (board default, 2026-12-21): run 122427 blocked for the operator (mint the bench gate user);
the operator did it by hand and wrote "Item 7 DONE" (apollo, comment 691029) and "UNBLOCK: bench minted, ..."
(default, 691031), then unblocked. Run 122824 crashed (unknown provider) and the card went back to ready; base
then spawned 122830, 122833, 122842 on the finished step, and `kanban assign` refused while one ran.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_stale_crash_retry as scr

DONE = ("apollo", "Operator, 04:45 PT 12-21 (from the clock). Item 7 DONE (owner go Discord 1584541712708272160).\n"
        "- bench key minted on the Studio at var/oneshot/glm-gate-key/bench.key (0600)")
UNBLOCK = ("default", "UNBLOCK: bench minted, gate.json updated, gate restarted at inflight 0, 1Password item created")
CLOSED = ("apollo", "CLOSED: operator completed item 7 by hand at 04:45 PT 12-21 (bench minted, live gate.json "
                    "updated, gate restarted at inflight 0, 1Password item created). The worker crash wake after "
                    "that is stale; nothing to retry.")


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(kbd, "_default_spawn", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("real spawn")))
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    # Every board write one second after the last, so "after the handback" is strict, as on the live board.
    import time as _time

    class _Clock:
        now = 1_797_855_000.0

        def __getattr__(self, name):
            return getattr(_time, name)

        def time(self):
            self.now += 1
            return self.now

    monkeypatch.setattr(kb, "time", _Clock())
    return home


def _crash(conn, tid):
    """What the crash sweep leaves: the run ended crashed, the card back in ready with no claim."""
    with kb.write_txn(conn):
        kb._end_run(conn, tid, outcome="crashed")
        conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL, "
                     "worker_pid = NULL WHERE id = ?", (tid,))


def _t0100952f(conn):
    """Up to run 122824's crash: ready, newest run crashed, the operator's DONE on the card."""
    tid = kb.create_task(conn, title="lab relay gate user ids", assignee="daedalus-kimi", body="item 7: mint bench")
    kb.claim_task(conn, tid)
    run = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
    assert kb.block_task(conn, tid, reason="Need: the operator to mint the gate user bench", kind="needs_input",
                         expected_run_id=run)
    for author, body in (DONE, UNBLOCK):
        kb.add_comment(conn, tid, author, body)
    assert kb.unblock_task(conn, tid)
    kb.claim_task(conn, tid)        # run 122824, spawned by the operator's unblock
    _crash(conn, tid)
    return tid


def _status(conn, tid):
    return conn.execute("SELECT status, block_kind FROM tasks WHERE id = ?", (tid,)).fetchone()


def test_replayed_t_0100952f_crash_retry_spawns_no_worker(kanban_home):
    """RED ON BASE: the tick claims and spawns a worker on the finished step."""
    spawned = []
    with kb.connect_closing() as conn:
        tid = _t0100952f(conn)
        hit = scr.stale_step(conn, tid)
        assert hit and hit["marker"] == "DONE" and hit["author"] == "apollo"
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a) or 4242, max_spawn=8)
        assert spawned == []
        assert tuple(_status(conn, tid)) == ("blocked", "needs_input")
        (blocked,) = [r[0] for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked' ORDER BY id DESC LIMIT 1",
            (tid,))]
        assert "stale crash retry" in blocked and "DONE" in blocked
        # Latched: the operator's unblock after the park re-queues normally (one park per marker).
        assert kb.unblock_task(conn, tid)
        assert scr.stale_step(conn, tid) is None


def test_a_crash_retry_with_no_done_marker_still_retries(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="alpha", body="x")
        kb.add_comment(conn, tid, "apollo", "UNBLOCK: bench minted, gate.json updated")
        kb.claim_task(conn, tid)
        _crash(conn, tid)
        assert scr.stale_step(conn, tid) is None
        # A DONE from a worker or a bot is not the operator's record.
        kb.add_comment(conn, tid, "boomerang-wake", "Stale crash wake: Item 7 DONE, no retry")
        kb.add_comment(conn, tid, "alpha", "item 1 DONE")
        assert scr.stale_step(conn, tid) is None
        # A DONE before the last real handback belongs to an earlier step.
        tid2 = kb.create_task(conn, title="y", assignee="alpha", body="y")
        kb.add_comment(conn, tid2, "apollo", "Item 6 DONE")
        kb.claim_task(conn, tid2)
        run = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid2,)).fetchone()[0]
        assert kb.block_task(conn, tid2, reason="Need: item 7", kind="needs_input", expected_run_id=run)
        assert kb.unblock_task(conn, tid2)
        kb.claim_task(conn, tid2)
        _crash(conn, tid2)
        assert scr.stale_step(conn, tid2) is None


def test_assign_reclaims_a_running_stale_retry_instead_of_refusing(kanban_home, monkeypatch):
    """RED ON BASE: RuntimeError `cannot reassign ...: currently running (claimed)` (run 122842, 04:57 PT)."""
    reclaims = []

    def reclaim(conn, task_id, **kw):
        reclaims.append(kw.get("reason"))
        # The real worker was on ci-box and dead; prove the release without signalling a test pid.
        with kb.write_txn(conn):
            kb._end_run(conn, task_id, outcome="reclaimed")
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL, "
                         "worker_pid = NULL WHERE id = ?", (task_id,))
        return True

    monkeypatch.setattr(kb, "reclaim_task", reclaim)
    with kb.connect_closing() as conn:
        tid = _t0100952f(conn)
        kb.claim_task(conn, tid)                    # run 122842 spawned anyway
        kb.add_comment(conn, tid, *CLOSED)
        assert _status(conn, tid)[0] == "running"
        assert kb.assign_task(conn, tid, "human:apollo", operator="apollo") is True
        assert conn.execute("SELECT assignee FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "human:apollo"
        assert len(reclaims) == 1 and "stale crash retry" in reclaims[0]


def test_assign_does_not_reclaim_a_stale_retry_claimed_on_another_host(kanban_home, monkeypatch):
    """Prism 81f1ebc1bb88: reclaim_task does not signal a foreign host's worker, so assign keeps refusing there."""
    reclaims = []
    monkeypatch.setattr(kb, "reclaim_task", lambda conn, task_id, **kw: reclaims.append(kw) or True)
    with kb.connect_closing() as conn:
        tid = _t0100952f(conn)
        kb.claim_task(conn, tid)
        kb.add_comment(conn, tid, *CLOSED)
        conn.execute("UPDATE tasks SET claim_lock = 'some-other-host:4242' WHERE id = ?", (tid,))
        with pytest.raises(RuntimeError, match="currently running"):
            kb.assign_task(conn, tid, "human:apollo", operator="apollo")
        assert reclaims == []


def test_a_done_written_from_a_worker_run_never_parks_the_retry(kanban_home):
    """Prism f85b2a1e1045: a worker assigned to `default` writes "Item 1 DONE; starting item 2" on its own card,
    then crashes. Its comment carries its run id, so it is not the operator's record: the card retries."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="default", body="items 1-2")
        kb.claim_task(conn, tid)
        run = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
        kb.add_comment(conn, tid, "default", "Item 1 DONE; starting item 2")
        conn.execute("UPDATE task_comments SET run_id = ? WHERE task_id = ?", (run, tid))
        _crash(conn, tid)
        assert scr.stale_step(conn, tid) is None
        # The same words from the operator's session (no run id) are the operator's record.
        kb.add_comment(conn, tid, "default", "Item 2 DONE by hand")
        assert scr.stale_step(conn, tid)["marker"] == "DONE"


def test_assign_still_refuses_an_ordinary_running_card(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="alpha", body="x")
        kb.claim_task(conn, tid)
        kb.add_comment(conn, tid, *CLOSED)          # no crash before it: not a stale retry
        with pytest.raises(RuntimeError, match="currently running"):
            kb.assign_task(conn, tid, "human:apollo", operator="apollo")
