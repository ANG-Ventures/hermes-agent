"""D3-06 (t_bb536ac4): the nine placement readers take a run's host from ``task_runs.host``, not from the
``worker_allocated`` event.

Every board here holds NO placement event. A run is one of:

* pool:     host = a pool host, a worker started
* local:    host = ``studio``, a worker started
* starting: open, host not stamped yet
* refused:  closed, no worker ever started. The host is stamped just before launch, so a refusal at the start
            door leaves a host behind; a refusal before that leaves NULL. Both are "ran nowhere".
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from gateway import kanban_gate_tick as gate_tick
from hermes_cli import kanban_admit as ka
from hermes_cli import kanban_capability_exclude as kce
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_ops as kops
from hermes_cli import kanban_placement_block as kpb
from hermes_cli import kanban_placement_gates as gates
from hermes_cli import kanban_placement_view as kpv
from hermes_cli import kanban_studio_allowlist as ksa
from hermes_cli import kanban_worker_pool as kwp

REFUSED_HOSTS = (None, "studio", "zeta-box")


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


def _run(conn, host, *, closed=False, refused=False, spawned=True, status=None):
    """``(task_id, run_id)`` of a card whose current run is as described; no placement event is written."""
    now = int(time.time())
    tid = kb.create_task(conn, title="t", assignee="alpha")
    rid = conn.execute(
        "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, host, no_worker_class, "
        "claim_lock, error) VALUES (?, 'alpha', ?, ?, ?, ?, ?, ?, 'other:1', ?)",
        (tid, "blocked" if closed else "running", now - 20, now - 5 if closed else None,
         "blocked" if closed else None, host, "refused" if refused else None,
         "docker: command not found" if closed else None)).lastrowid
    status = status or ("blocked" if closed else "running")
    conn.execute("UPDATE tasks SET status = ?, current_run_id = ?, claim_lock = 'mac:1', block_kind = ? WHERE id = ?",
                 (status, rid, "capability" if closed else None, tid))
    events = [("spawned", {"pid": 1})] if spawned and not refused else []
    if closed:
        events.append(("blocked", {"kind": "capability", "reason": "docker: command not found"}))
    for kind, payload in events:
        conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                     (tid, rid, kind, json.dumps(payload), now - 10))
    conn.commit()
    return tid, rid


def _local_starts():
    since = time.time() - 120
    booked = kops._recent_local_starts(since)
    tick = gate_tick.out_of_tick_local_starts([{"slug": "default"}], kb.connect, since, "me:1")
    return len(booked), len(tick)


def _r10(conn):
    return [(h["run_id"], h["host"]) for h in gates.missing_capability_runs(conn, time.time() - 60, time.time() + 60)]


# -- a pool run, with no placement event ----------------------------------------------------------


def test_running_pool_run_is_counted_without_its_event(conn):
    tid, _rid = _run(conn, "zeta-box")
    assert kwp.running_by_host(conn) == {"zeta-box": 1}
    assert [r["host"] for r in kpv._running(conn)] == ["zeta-box"]
    assert ka._running_host(conn, kb.get_task(conn, tid)) == "zeta-box"
    assert _local_starts() == (0, 0)
    assert ksa._spent_on_studio(conn, tid, 0) is False


def test_ended_pool_run_is_read_without_its_event(conn):
    tid, rid = _run(conn, "zeta-box", closed=True)
    assert kce.failed_host(conn, tid) == ("zeta-box", rid, "docker: command not found")
    assert [r["placed"] for r in kpb._latest_blocks(conn)] == ["zeta-box"]
    assert _r10(conn) == [(rid, "zeta-box")]


# -- a local run keeps the answer it had ----------------------------------------------------------


def test_local_run_keeps_the_local_answer(conn):
    tid, _rid = _run(conn, "studio")
    assert kwp.running_by_host(conn) == {}
    assert [r["host"] for r in kpv._running(conn)] == [None]
    assert ka._running_host(conn, kb.get_task(conn, tid)) == "mac"
    assert _local_starts() == (1, 1)
    assert ksa._spent_on_studio(conn, tid, 0) is True


def test_ended_local_run_keeps_the_local_answer(conn):
    tid, _rid = _run(conn, "studio", closed=True)
    assert kce.failed_host(conn, tid) is None
    assert [r["placed"] for r in kpb._latest_blocks(conn)] == [None]
    assert _r10(conn) == []


def test_open_run_not_stamped_yet_is_a_local_start(conn):
    tid, _rid = _run(conn, None, spawned=False)
    assert _local_starts() == (1, 1)
    assert kwp.running_by_host(conn) == {}
    assert [r["host"] for r in kpv._running(conn)] == [None]
    assert ka._running_host(conn, kb.get_task(conn, tid)) == "mac"


def test_spawn_with_no_run_id_is_a_studio_start(conn):
    tid = kb.create_task(conn, title="t", assignee="alpha")
    conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'spawned', "
                 "'{}', 1)", (tid,))
    assert ksa._spent_on_studio(conn, tid, 0) is True


# -- a refused run ran nowhere, whatever host was stamped -------------------------------------------


@pytest.mark.parametrize("host", REFUSED_HOSTS)
def test_refused_run_is_on_no_host_in_any_reader(conn, host):
    tid, _rid = _run(conn, host, closed=True, refused=True)
    assert _local_starts() == (0, 0)
    assert kce.failed_host(conn, tid) is None
    assert [r["placed"] for r in kpb._latest_blocks(conn)] == [None]
    assert _r10(conn) == []
    assert ksa._spent_on_studio(conn, tid, 0) is False
    # a card still marked running on its refused run
    conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (tid,))
    conn.commit()
    assert kwp.running_by_host(conn) == {}
    assert kpv._running(conn) == []
    assert ka._running_host(conn, kb.get_task(conn, tid)) == "?"


def test_r10_counts_a_block_whose_event_was_pruned_as_unknown(conn):
    """Prism 67bf7bd684df: gc prunes the block kind, the run keeps the text. An operator question naming
    turns.db is then no capability hit; a kept capability event or an ``*_ABSENT`` line still is one."""
    question = "Which turns.db retention do you want?"

    def block(kind, reason):
        tid = kb.create_task(conn, title="t", assignee="alpha")
        rid = kb.claim_task(conn, tid).current_run_id
        conn.execute("UPDATE task_runs SET host = 'ace-ai' WHERE id = ?", (rid,))
        kb._append_event(conn, tid, "spawned", {"pid": 1}, run_id=rid)
        conn.commit()
        assert kb.block_task(conn, tid, kind=kind, reason=reason)
        return tid, rid

    asked = [block("needs_input", question) for _ in range(gates.ROLLBACK_TRIGGER_PER_DAY + 1)]
    rail = block("needs_input", "BROWSER_RAIL_ABSENT: no browser session on ace-ai")
    pruned = [tid for tid, _ in (*asked, rail)]
    marks = ",".join("?" * len(pruned))
    conn.execute(f"UPDATE tasks SET status = 'done' WHERE id IN ({marks})", pruned)
    conn.execute(f"UPDATE task_events SET created_at = 1 WHERE task_id IN ({marks})", pruned)
    conn.commit()
    assert kb.gc_events(conn)
    kept = block("capability", "turns.db not on this host")
    gap = block("needs_input", question)
    kb._append_event(conn, gap[0], "worker_capability_gap", {}, run_id=gap[1])
    conn.commit()

    assert sorted(r for r, _ in _r10(conn)) == sorted([rail[1], kept[1], gap[1]])
    rep = gates.r10_report(conn, days=1, now=time.time() + 1, baseline_daily=0)
    assert rep["green"] and rep["days"][0]["n"] == 3, rep
    assert (rep["unknown"], sorted(rep["unknown_runs"])) == (len(asked), sorted(r for _, r in asked))


def test_view_still_shows_rule_and_reason_from_the_events(conn):
    tid, rid = _run(conn, "zeta-box")
    kb._append_event(conn, tid, "worker_allocated", {"host": "ignored", "reason": "pin"}, run_id=rid)
    assert [(r["host"], r["rule"]) for r in kpv._running(conn)] == [("zeta-box", "pin")]
    kb._append_event(conn, tid, "allocation", {"rule": "policy"}, run_id=rid)
    assert [(r["host"], r["rule"]) for r in kpv._running(conn)] == [("zeta-box", "policy")]
