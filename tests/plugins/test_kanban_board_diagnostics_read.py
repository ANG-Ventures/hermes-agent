"""The board reads only the part of a card's history the diagnostic rules use (t_1c3c0f20).

``kanban_board_read`` names those parts (``RULE_*``). A rule that starts to read something else must fail here:
otherwise its warning would silently vanish from the board.
"""
from __future__ import annotations

import json
import random
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_board_read as kbr
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_diagnostics as kd
from hermes_cli.config import load_config

STATUSES = ["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done"]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".hermes").mkdir()
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _seed(conn, now):
    rng = random.Random(7)
    kinds = sorted(set(kd.RULE_EVENT_KINDS) | {"heartbeat", "attached"})
    with kb.write_txn(conn):
        for n in range(600):
            tid, status = f"t_{n:08x}", STATUSES[n % len(STATUSES)]
            conn.execute(
                "INSERT INTO tasks(id, title, body, status, assignee, created_at, started_at, claim_lock, claim_expires, "
                "worker_pid, last_heartbeat_at, consecutive_failures, last_failure_error, next_eligible_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, f"card {n}", "x", status, rng.choice([None, "bob"]), now - rng.choice([60, 90_000, 900_000]),
                 rng.choice([None, now - 50_000]), rng.choice([None, kb._host_prefix() + "1"]), rng.choice([None, now - 9_000, now + 900]),
                 rng.choice([None, 4_000_000]), rng.choice([None, now - 20_000]), rng.choice([0, 0, 2, 6]),
                 rng.choice([None, "boom"]), now + 9_000 if status == "scheduled" else None))
            for _ in range(rng.choice([0, 3, 14])):
                payload = json.dumps({
                    "phantom_cards": [f"t_ffff{rng.randrange(9999):08d}"], "phantom_refs": ["t_ffff00001234"],
                    "reason": rng.choice(["review-required: look", "prior_worker_still_alive", "quota"]), "error": "boom", "pid": 7,
                    "failures": 5, "kind": rng.choice(["needs_input", "dependency"]), "summary_preview": "s"})
                conn.execute("INSERT INTO task_events(task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                             (tid, rng.choice([None, 1]), rng.choice(kinds), rng.choice([None, payload, payload]),
                              now - rng.randrange(200_000)))
            for k in range(rng.choice([0, 0, 8])):
                conn.execute("INSERT INTO task_events(task_id, kind, created_at) VALUES (?, ?, ?)",
                             (tid, ("unblocked", "blocked")[k % 2], now - 9_000 + k))
            runs = rng.choice([0, 1, 5])
            for i in range(runs):  # a card has at most one open run, its last
                conn.execute("INSERT INTO task_runs(task_id, status, outcome, started_at, ended_at, error, summary) "
                             "VALUES (?, 'x', ?, ?, ?, ?, ?)",
                             (tid, rng.choice(["crashed", "crashed", "completed", "timed_out", None]), now - rng.randrange(9),
                              rng.choice([None, now]) if i == runs - 1 else now, rng.choice([None, "trace"]), rng.choice([None, "", "é" * 300, "short"])))
        for n in range(1000, 1010):  # an old block, answered by a comment on half the cards; a ready card held by a guard
            blocked, tid = n % 4 < 2, f"t_{n:08x}"
            conn.execute("INSERT INTO tasks(id, title, status, assignee, created_at) VALUES (?, 'x', ?, 'bob', ?)",
                         (tid, "blocked" if blocked else "ready", now - 400_000))
            kinds_now = [("blocked", 300_000)] + [("commented", 200_000)] * (n % 2) if blocked else [("respawn_guarded", 50)]
            conn.executemany("INSERT INTO task_events(task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                             [(tid, kind, json.dumps({"reason": "quota"}), now - ago) for kind, ago in kinds_now])
        # A trigger records the handoff of a card that enters review; rows from before it have none.
        conn.execute("DELETE FROM task_events WHERE kind = 'review_requested' AND task_id < 't_00000100'")
        conn.executemany("INSERT INTO task_links(parent_id, child_id) VALUES (?, ?)",
                         {(f"t_{rng.randrange(300):08x}", f"t_{rng.randrange(300, 600):08x}") for _ in range(400)})


def test_the_short_read_finds_every_warning_the_whole_history_gives(conn, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: float(now))
    _seed(conn, now)
    ids = [r["id"] for r in conn.execute("SELECT id FROM tasks")]
    config, graph = kd.config_from_runtime_config(load_config()), kb.task_graph_contexts(conn, ids)
    whole = {}
    for card in conn.execute("SELECT * FROM tasks").fetchall():
        events = conn.execute("SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (card["id"],)).fetchall()
        runs = conn.execute("SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (card["id"],)).fetchall()
        found = kd.compute_task_diagnostics(card, events, runs, config=config, graph=graph.get(card["id"]))
        if found:
            whole[card["id"]] = [d.to_dict() for d in found]
    # The board above sets off every rule, so none is compared on silence alone.
    kinds = {d["kind"] for found in whole.values() for d in found}
    assert len(kinds) == len(kd._RULES), sorted(kinds)
    assert kbr._compute_task_diagnostics(conn, ids) == whole
    assert kbr._compute_task_diagnostics(conn, None) == whole
