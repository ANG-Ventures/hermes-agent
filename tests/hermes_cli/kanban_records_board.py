"""Boards for the typed-record tests: an isolated home, and a board as it was before the records.

The pinned names are written out here, not read from the code under test: a rename must turn these tests red.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

D1_TABLES = {
    "card_prs": "id task_id repo number role source base_ref run_id created_at ended_at end_reason",
    "review_cycles": "id task_id implementer reviewer opened_at open_event closed_at close_event outcome",
    "review_assignments": "task_id cycle_id event_id in_review",
    "pr_verdicts": "id task_id cycle_id repo number head_sha base_sha verdict kind by_actor proof read_event "
                   "override_why record comment_id event_id grant_id run_id created_at",
    "decisions": "id task_id kind subject value target reason repo number head_sha by_actor proof source_msg "
                 "answers_wait_id comment_id grant_id run_id created_at",
    "close_conditions": "task_id kind detail state evidence set_by proof set_at settled_by settled_at comment_id seq",
    "pr_holds": "id repo number task_id blocks cause reason set_by set_proof set_at reads lifted_at lifted_by "
                "lifted_head lift_reason held_head operator_heads session until set_head",
    "pr_changes": "repo number head_sha base_ref merge_base change_id patch_id proof from_head computed_at",
    "pr_links": "id repo number kind to_repo to_number to_head set_by proof created_at ended_at",
}
D2_TABLES = {
    "task_waits": "id task_id scope kind target on_actor release_by due_at resume_status reason source "
                  "opened_event_id opened_run_id opened_by opened_at obligation_id state closed_at closed_by evidence",
    "task_attrs": "id task_id name value strength source reason set_by set_at removed_at",
    "task_link_releases": "parent_id child_id released_at released_why",
}
D3_TABLES = {
    "run_workers": "id run_id task_id process_host exec_host pid fingerprint start_token boot_id pgid sid recorded_by "
                   "claim_lost reservation_id reservation_via state exit_code exit_reason spawned_at ended_at",
    "workspaces": "id owner_task_id host path kind state holder_run_id source_id created_at updated_at",
    "owed_wakes": "id task_id cause_event_id recipient trigger state reason not_before attempts holder holder_boot_id "
                  "claim_expires delegation_id outcome detail gen created_at updated_at",
    "board_identity": "singleton board_id slug source_board_id created_at stamps_from",
}
D2_COLUMNS = {"tasks": "close_kind assignee_actor creator_actor",
              "task_comments": "actor_id actor_kind actor_proof via_child"}
D3_COLUMNS = {"tasks": "home_kind home_conversation_id home_actor_id creator_session_id creator_class card_kind",
              "task_runs": "role", "kanban_notify_subs": "conversation_id"}


def isolate(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    return home


def switch(home: Path, **modes: str) -> None:
    lines = "".join(f"  {name}: '{mode}'\n" for name, mode in modes.items())
    (home / "config.yaml").write_text(f"records:\n{lines}", encoding="utf-8")


@contextmanager
def older_build():
    """Comments written inside are left as a build before the stamps left them."""
    with patch("hermes_cli.kanban_actors.stamp_comment"):
        yield


@contextmanager
def older_writers():
    """Inside, this process writes a board as a build before the mandatory rows did: ``records.prs``, ``reviews`` and
    ``decisions`` also switch the writers. Boards keep such history, and such processes run on for a while."""
    from hermes_cli import record_switch

    now, record_switch.MANDATORY = record_switch.MANDATORY, frozenset()
    try:
        yield
    finally:
        record_switch.MANDATORY = now


def columns(conn: sqlite3.Connection, table: str) -> list:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def make_legacy(db: Path) -> None:
    """Take a board back to the schema before the records: no table, column or receipt of theirs."""
    conn = sqlite3.connect(db)
    for table in (*D1_TABLES, *D2_TABLES, *D3_TABLES):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute("DROP TRIGGER IF EXISTS trg_tasks_kind_fixed")
    conn.execute("DROP TRIGGER IF EXISTS trg_tasks_unit_insert")
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND sql LIKE '%task_waits%'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TRIGGER IF EXISTS tasks_review_handoff")   # reads task_runs.role; opening the board puts it back
    for group in (D2_COLUMNS, D3_COLUMNS):
        for table, names in group.items():
            for name in set(names.split()) & set(columns(conn, table)):
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
    conn.execute("DROP TABLE IF EXISTS kanban_initialization")
    conn.commit()
    conn.close()


def placed(conn: sqlite3.Connection, task_id: str) -> str:
    """The card's text with its placement as the rows have it: their lines first, then the text without its own."""
    from hermes_cli import kanban_db_attrs as attrs

    body = conn.execute("SELECT body FROM tasks WHERE id=?", (task_id,)).fetchone()[0] or ""
    rest = [ln for ln in body.splitlines() if not ln.startswith(("host:", "requires:", "reach:"))]
    return "\n".join([*attrs.placement_lines(attrs.requirements(conn, task_id)).splitlines(), *rest])


def missing(conn: sqlite3.Connection, tables: dict, added: dict) -> dict:
    """What a board lacks of the pinned tables (exact columns, in order) and added columns; ``{}`` = nothing."""
    out = {t: columns(conn, t) for t, cols in tables.items() if columns(conn, t) != cols.split()}
    for table, names in added.items():
        lost = set(names.split()) - set(columns(conn, table))
        if lost:
            out[f"{table}+"] = sorted(lost)
    return out
