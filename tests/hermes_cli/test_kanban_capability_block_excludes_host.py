"""A kind=capability block on pool host H keeps H out of that card's next placement (t_ab345afe).

t_fad10d6b, 2026-12-21: run on msa2-3 blocked kind=capability ("re-dispatch placed on ci-box"); the operator
ruled and unblocked; the next run went to msa2-3 again by ``points:continuity``. Here: a card whose last run
blocked kind=capability on ace-media, continuity favouring ace-media, must land on another host.
"""

from __future__ import annotations

import json

from hermes_cli import kanban_capability_exclude as kce
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_placement_reasons as pr
from tests.hermes_cli.test_kanban_headroom_placement import (  # noqa: F401  (fixture)
    FAKE_PID, Fleet, _plan, home,
)

REASON = ("the build needs the owner login on ace-media; from here only the worker login. "
          "re-dispatch placed on ci-box\nunblock_when: operator:placement-ruling")


def _blocked_on(conn, host: str, *, body: str = "do the thing", kind: str = "capability") -> str:
    tid = kb.create_task(conn, title="c", assignee="alpha", body=body)
    assert kb.claim_task(conn, tid) is not None
    run_id = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
    with kb.write_txn(conn):
        kb._append_event(conn, tid, pr.WORKER_PLACED_EVENT, {"host": host, "rule": "points"}, run_id=run_id)
    assert kb.block_task(conn, tid, reason=REASON, kind=kind)
    assert kb.unblock_task(conn, tid)
    return tid


def _dispatch(home, conn, fleet=None):
    plan = _plan(home, fleet or Fleet(), now=__import__("time").time())
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement.name if placement else None))
        return FAKE_PID

    res = kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=64, spawn_paused=None, spawn_limit=0,
                            spillover=plan, reconcile_orphans=False)
    return spawned, res


def _set_knob(home, value):
    (home / "config.yaml").write_text(f"kanban:\n  placement:\n    {kce.KNOB}: {value}\n", encoding="utf-8")


def test_capability_block_on_host_excludes_it_from_continuity(home):
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        spawned, _res = _dispatch(home, conn)
    assert spawned and spawned[0][0] == tid
    assert spawned[0][1] not in (None, "ace-media"), spawned


def test_kill_switch_off_keeps_continuity(home):
    _set_knob(home, "false")
    with kb.connect_closing() as conn:
        _blocked_on(conn, "ace-media")
        spawned, _res = _dispatch(home, conn)
    assert spawned[0][1] == "ace-media"


def test_non_capability_block_keeps_continuity(home):
    with kb.connect_closing() as conn:
        _blocked_on(conn, "ace-media", kind="needs_input")
        spawned, _res = _dispatch(home, conn)
    assert spawned[0][1] == "ace-media"


def test_pin_to_the_failed_host_still_wins(home):
    with kb.connect_closing() as conn:
        _blocked_on(conn, "ace-media", body="host: ace-media\ndo the thing")
        spawned, _res = _dispatch(home, conn)
    assert spawned[0][1] == "ace-media"


def test_no_other_host_waits_with_named_code(home):
    f = Fleet()
    f.age["ci-box"] = f.age["ace-ai"] = 600.0        # stale: closed, so only ace-media could take it
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        spawned, res = _dispatch(home, conn, f)
    assert spawned == []
    assert res.placement_waits[tid].startswith(kce.WAIT_CODE + " (ace-media: run "), res.placement_waits


def test_failed_host_reads_only_the_latest_run(home):
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        assert kce.failed_host(conn, tid)[0] == "ace-media"
        assert kb.claim_task(conn, tid) is not None          # a newer run that has not blocked
        assert kce.failed_host(conn, tid) is None


def test_hint_comment_once_when_reason_names_an_unpinned_host(home):
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        _dispatch(home, conn)
        # a second tick (card spawned and re-blocked would be a new run; same run never re-comments)
        assert kce.note_named_host(conn, tid, ["ci-box", "ace-ai", "ace-media"]) is None
        rows = conn.execute("SELECT body FROM task_comments WHERE task_id = ? AND body LIKE ?",
                            (tid, f"%{kce.HINT_MARK}%")).fetchall()
    assert len(rows) == 1
    assert "host: ci-box" in rows[0][0]


def test_no_hint_when_pinned_to_the_named_host(home):
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media", body="host: ci-box\ndo the thing")
        assert kce.note_named_host(conn, tid, ["ci-box", "ace-ai", "ace-media"]) is None
        n = conn.execute("SELECT count(*) FROM task_comments WHERE task_id = ?", (tid,)).fetchone()[0]
    assert n == 0


def test_named_hosts_skips_the_failed_host_and_word_parts():
    assert kce.named_hosts("placed on ci-box, not ace-media", ["ci-box", "ace-media", "ci"], exclude="ace-media") \
        == ["ci-box"]
    assert kce.named_hosts("nothing here", ["ci-box"]) == []
    assert json.dumps(kce.named_hosts("ace-ai-2 only", ["ace-ai"])) == "[]"
