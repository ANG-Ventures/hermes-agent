"""Close is a board fact. Landing is computed from implementing PRs, never prose."""
from __future__ import annotations

import json
import sqlite3

from hermes_cli import kanban_db_attrs as attrs, kanban_pr_gate as gate, kanban_records as records
from hermes_cli import record_switch

CLOSE_KINDS = ("completed", "superseded", "duplicate", "external", "abandoned", "not_needed")
LANDINGS = ("not_expected", "pending", "merged", "live", "abandoned", "unknown")


def record_close(conn, task_id, kind, *, archive=False):
    if kind is not None and kind not in CLOSE_KINDS:
        kind = "completed"
    # Archiving an already completed card must not replace its close reason.
    sql = "UPDATE tasks SET close_kind=? WHERE id=?" + (" AND close_kind IS NULL" if archive else "")
    records.write(conn, "landing", lambda: conn.execute(sql, (kind, task_id)))


def implementing(conn, task_id):
    with records._reading("card_prs"):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_prs'").fetchone():
            raise records.RecordsAbsent("no table card_prs")
        return [(gate.PrRef(repo, number), reason) for repo, number, reason in conn.execute(
            "SELECT repo,number,end_reason FROM card_prs WHERE task_id=? AND role='implements' "
            "AND (ended_at IS NULL OR end_reason IN ('merged','abandoned')) ORDER BY id", (task_id,))]


def _no_pr(conn, task_id):
    if record_switch.mode("attrs") == "on" and attrs.read_attrs(conn, task_id, "no_pr"):
        return True
    row = conn.execute("SELECT body FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row and attrs._NO_PR.search(row[0] or ""):
        return True
    run = conn.execute("SELECT metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    meta = json.loads(run[0]) if run and run[0] else None
    return isinstance(meta, dict) and meta.get("no_pr") is True


def card_landing(conn: sqlite3.Connection, task_id: str) -> str:
    try:
        rows = implementing(conn, task_id)
        if not rows:
            return "not_expected" if _no_pr(conn, task_id) else "unknown"
    except (records.RecordsUnreadable, sqlite3.Error, ValueError):
        return "unknown"
    live = True
    for ref, reason in rows:
        if reason == "abandoned":
            return "abandoned"
        data = gate.query_pr(ref.repo, ref.number) or {}
        state = data.get("state")
        if reason != "merged" and state != "MERGED":
            return {"OPEN": "pending", "CLOSED": "abandoned"}.get(state, "unknown")
        tree, sha = gate.deploy_tree_for(ref.repo), gate._merge_sha(data)
        if not tree or not sha or not gate.is_deployed(tree, sha):
            live = False
    return "live" if live else "merged"
