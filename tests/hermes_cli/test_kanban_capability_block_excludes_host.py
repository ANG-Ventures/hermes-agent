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


def test_wait_reason_names_the_way_out(home):
    """Operator round 2, item 3: the excluded host may be the only one able to run the card once its gap is
    fixed, so the wait text ends with the admit command and the pin line for that host."""
    f = Fleet()
    f.age["ci-box"] = f.age["ace-ai"] = 600.0
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        _spawned, res = _dispatch(home, conn, f)
    why = res.placement_waits[tid]
    assert f"hermes kanban admit {tid} --host ace-media --reason" in why, why
    # Prism 486308f6fed0: the way out lives inside the one trailing group, so the code still parses as the code.
    code, detail = pr.split_reason(why)
    assert code == kce.WAIT_CODE, why
    assert detail.rstrip().endswith("host: ace-media"), why


def test_wait_reason_code_parses_with_a_parenthesised_refusal():
    why = kce.wait_reason("t_x", ("ace-media", 7, ""), "pool_unavailable (ci-box: stale 12s)")
    assert pr.split_reason(why)[0] == kce.WAIT_CODE, why


def test_hint_without_a_pool_plan(home):
    """Prism d3c5dc177204: a local-first tick runs with no pool plan; the hint must still read the pool registry,
    or the local start claims a new run and the blocked run is no longer the latest."""
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        spawned = []

        def spawn(task, workspace, *, board=None, placement=None):
            spawned.append(task.id)
            return FAKE_PID

        kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=4, spawn_paused=None, spawn_limit=4,
                          spillover=None, reconcile_orphans=False)
        rows = conn.execute("SELECT body FROM task_comments WHERE task_id = ? AND body LIKE ?",
                            (tid, f"%{kce.HINT_MARK}%")).fetchall()
    assert spawned == [tid]
    assert len(rows) == 1 and rows[0][0].rstrip().endswith("host: ci-box"), rows


def test_failed_host_outside_the_candidates_is_not_an_exclusion(home):
    """Prism 6cc7c1735f44 (operator-ruled defect): a block on a host that is not among this tick's candidates
    and not the continuity host removes nothing, so ``hit`` is None and the inputs come back unchanged (a
    refused take keeps main's last-resort / worktree-pin wait)."""
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "msa2-9")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        only, job, hit = kce.exclude(conn, row, None, None, ["ci-box", "ace-ai", "ace-media"])
        assert (only, job, hit) == (None, None, None)
        only, job, hit = kce.exclude(conn, row, ["ci-box"], None, ["ci-box", "ace-ai", "ace-media"])
        assert (only, hit) == (["ci-box"], None)


def test_prose_preferred_keeps_its_unrestricted_fallback(home):
    """Prism 79ed06fca8c9: a prose preference with fallback None (= any pool host) must stay a preference whose
    hard set is every pool host but the failed one, not collapse to the preferred hosts only."""
    pool = ["ci-box", "ace-ai", "ace-media"]
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        only, _job, hit = kce.exclude(conn, row, kbd._ProsePreferred(["ace-media", "ace-ai"], None), None, pool)
    assert hit is not None
    assert isinstance(only, kbd._ProsePreferred), only
    assert tuple(only) == ("ace-ai",)
    assert only.fallback == ("ci-box", "ace-ai")


def test_hint_when_pinned_to_another_host(home):
    """Prism 6119059fe2e8: the hint ran only on the portable remote branch, so a card pinned elsewhere never got
    the "it is pinned to X" comment D-2 is written to give."""
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "ace-media", body="host: ace-ai\ndo the thing")
        _dispatch(home, conn)
        rows = conn.execute("SELECT body FROM task_comments WHERE task_id = ? AND body LIKE ?",
                            (tid, f"%{kce.HINT_MARK}%")).fetchall()
    assert len(rows) == 1, rows
    assert "pinned to ace-ai" in rows[0][0] and rows[0][0].rstrip().endswith("host: ci-box")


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
