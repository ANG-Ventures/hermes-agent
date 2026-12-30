"""Close is a board fact. Landing is computed from implementing PRs, never prose."""
from __future__ import annotations

import sqlite3

from hermes_cli import kanban_db_attrs as attrs, kanban_pr_gate as gate, kanban_records as records
from hermes_cli import record_switch

CLOSE_KINDS = ("completed", "superseded", "duplicate", "external", "abandoned", "not_needed")
LANDINGS = ("not_expected", "pending", "merged", "live", "abandoned", "unknown")


# What a completion's metadata may claim. ``superseded`` and ``external`` need the evidence complete_task checks.
_CLAIMED_KINDS = ("completed", "duplicate", "abandoned", "not_needed")


def completion_kind(run_outcome, metadata):
    """The close kind of a completion: its validated outcome, refined by metadata only for a plain ``completed``."""
    claimed = metadata.get("close_kind") if isinstance(metadata, dict) else None
    return claimed if run_outcome == "completed" and claimed in _CLAIMED_KINDS else run_outcome


def record_close(conn, task_id, kind, *, keep=False):
    """Store why the card closed; None when it reopens. ``keep``: a stored kind stays (archiving a done card)."""
    if kind is not None and kind not in CLOSE_KINDS:
        raise ValueError(f"unknown close kind {kind!r}")
    records.write(conn, "landing", lambda: conn.execute(
        "UPDATE tasks SET close_kind=? WHERE id=? AND (NOT ? OR close_kind IS NULL)", (kind, task_id, keep)))


def implementing(conn, task_id):
    with records._reading("card_prs"):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_prs'").fetchone():
            raise records.RecordsAbsent("no table card_prs")
        return [(gate.PrRef(repo, number), reason) for repo, number, reason in conn.execute(
            "SELECT repo,number,end_reason FROM card_prs WHERE task_id=? AND role='implements' "
            "AND (ended_at IS NULL OR end_reason IN ('merged','abandoned')) ORDER BY id", (task_id,))]


def _no_pr(conn, task_id):
    from hermes_cli import kanban_db as kb
    task = kb.get_task(conn, task_id)
    body = task.body if task else None
    if record_switch.mode("attrs") == "on" and attrs.says_no_pr(attrs.read_attrs(conn, task_id, "no_pr"), body):
        return True
    if attrs.declared_no_pr(body):
        return True
    run = kb.latest_run(conn, task_id)
    meta = run.metadata if run else None
    return isinstance(meta, dict) and meta.get("no_pr") is True


def card_landing(conn: sqlite3.Connection, task_id: str) -> str:
    try:
        rows = implementing(conn, task_id)
        if not rows:
            return "not_expected" if _no_pr(conn, task_id) else "unknown"
    except (records.RecordsUnreadable, sqlite3.Error, ValueError):
        return "unknown"
    # A failed prerequisite prevents landing even if another is still open.
    pending = unknown = False
    live = True
    for ref, reason in rows:
        if reason == "abandoned":
            return "abandoned"
        data = gate.query_pr(ref.repo, ref.number) or {}
        state = data.get("state")
        if reason != "merged" and state != "MERGED":
            if state == "CLOSED":
                return "abandoned"
            pending |= state == "OPEN"
            unknown |= state != "OPEN"
            continue
        tree, sha = gate.deploy_tree_for(ref.repo), gate._merge_sha(data)
        if not tree or not sha or not gate.is_deployed(tree, sha):
            live = False
    if unknown or pending:
        return "unknown" if unknown else "pending"
    return "live" if live else "merged"
