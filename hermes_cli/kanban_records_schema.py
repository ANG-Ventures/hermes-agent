"""Schema of the typed card records (ontology D1, D2, D3; skeleton t_f9dcfae5).

One block, one order: D1 (PRs, reviews, holds, rulings), D2 (waits, attributes, actors, landing), D3 (run
workers, workspaces, owed wakes, board identity). ``kanban_db.SCHEMA_SQL`` ends with :data:`TABLES_SQL`;
:func:`migrate` adds the columns to boards that already exist. Leaf module: it imports nothing of the store.
The ``*card_origin`` functions at the end own the ``task_attrs`` rows of :mod:`hermes_cli.kanban_started_by`.

Older processes keep opening these boards after a deploy, so everything here is additive, every added column is
nullable, and two tables that older code reads or writes by position are NOT widened:

* ``task_links``: ``kanban_continuation`` runs ``INSERT INTO task_links VALUES (?,?,'derived-from')``. A release is
  a row in ``task_link_releases``.
* ``obligations``: ``Obligation.from_row`` is ``cls(**row)`` over ``SELECT *``. The wait names the obligation
  (``task_waits.obligation_id``), not the other way round.

One vocabulary for the three designs (the design notes differ; this is what is built):

* switch: ``records.<name>`` = ``off | shadow | on``. None exists yet: the slice that writes a record adds and reads
  its own
* a card's own PR: ``card_prs.role = 'implements'``; merged is ``end_reason = 'merged'`` at ``ended_at``
* ``tasks.card_kind`` (``card | delegation_unit``) is D3's; ``work_kind`` is D2's attribute (``code``, ...)
"""
from __future__ import annotations

import contextlib
import logging
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from hermes_cli import kanban_started_by as origin
from hermes_cli.sqlite_util import write_txn


# The text reader of both is ``kanban_db._event_cycle_scan``.
# Event kinds that take a card OUT of review (or end the review cycle). An ``assigned`` event while the latest
# review cycle is open (after its ``review_requested``, before an exit, or after a resume back INTO review) is a
# reviewer swap.
# ``descendant_invalidated``: a reopened parent demotes the card to todo (Prism f696ae12d330).
# ``gave_up``: the failure breaker blocks the card, untyped path without a ``blocked`` event (f696ae12d330).
# ``scheduled``: a deferred review waits outside review (8b9c9d5fc015).
REVIEW_EXIT_KINDS = ("dependency_wait", "changes_requested", "sendback", "blocked", "completed", "unblocked",
                     "reopened", "requeued", "archived", "triage_resolved", "descendant_invalidated", "gave_up", "scheduled",
                     "block_loop_detected")
# Of those, the kinds that can also put the card BACK in review, and the payload key naming the destination:
# ``unblocked`` / ``promoted`` with ``status: review`` (a parked or dependency-held review card resuming its review
# phase; Prism 2a08733c4d2a); ``reopened`` with ``to_status: review`` (``reopen_task(to_status="review")``, no new
# ``review_requested``; Prism 3ad3e981f866).
REVIEW_RESUME_KINDS = {"unblocked": "status", "promoted": "status", "reopened": "to_status"}
STEP_KINDS = ", ".join(f"'{k}'" for k in dict.fromkeys(("review_requested", "assigned", *REVIEW_EXIT_KINDS, *REVIEW_RESUME_KINDS)))


def _step_sql(e: str, resumed: str, source: str) -> str:
    """The SELECT that makes a ``review_steps`` row of the event ``e``. A payload that is no JSON says nothing."""
    said = f"CASE WHEN json_valid({e}.payload) THEN {e}.payload ELSE '{{}}' END"
    back = " OR ".join(f"({e}.kind = '{k}' AND json_extract({said}, '$.{key}') = 'review')"
                       for k, key in REVIEW_RESUME_KINDS.items())
    phase = (f"CASE WHEN {e}.kind = 'review_requested' OR {back} THEN 'in' "
             f"WHEN {e}.kind = 'assigned' THEN 'assigned' WHEN {e}.kind <> 'promoted' THEN 'out' END")
    name = f"json_extract({said}, '$.assignee')"
    who = (f"CASE WHEN {e}.kind IN ('assigned', 'reopened') AND json_type({said}, '$.assignee') = 'text' "
           f"AND TRIM({name}) <> '' THEN {name} END")
    return (f"SELECT {e}.id, {e}.task_id, {e}.kind, {phase}, {who}, "
            f"{e}.kind = 'review_requested' AND COALESCE(json_extract({said}, '$.source') = 'lifecycle_entry_repair', 0), "
            f"{resumed}, CASE WHEN {e}.kind = 'review_requested' THEN json_extract({said}, '$.review_exit_id') END, '{source}'")


_WOKE = "kind IN ('unblocked', 'promoted', 'reopened')"

# Triggers of ``task_events``: a migration that drops that table runs them again (``kanban_db_connect._REBUILD_SPECS``).
# ``source``: an undo of the rebuild must not take a step that a live event has changed.
# The second: ``_append_event`` turns the hand-off that a raw move made up into the verb's own.
STEP_TRIGGERS = (f"""
CREATE TRIGGER IF NOT EXISTS trg_events_review_step AFTER INSERT ON task_events WHEN NEW.kind IN ({STEP_KINDS})
BEGIN
    INSERT OR IGNORE INTO review_steps {_step_sql("NEW", "0", "event")};
    UPDATE review_steps SET resumed = 1, source = 'event' WHERE NEW.{_WOKE} AND kind = 'review_requested' AND event_id = (
        SELECT max(id) FROM task_events WHERE task_id = NEW.task_id AND id < NEW.id AND kind <> 'commented');
END;""", f"""
CREATE TRIGGER IF NOT EXISTS trg_events_review_step_edit AFTER UPDATE OF payload ON task_events WHEN NEW.kind IN ({STEP_KINDS})
BEGIN
    INSERT OR REPLACE INTO review_steps {_step_sql("NEW", "COALESCE((SELECT resumed FROM review_steps WHERE event_id = NEW.id), 0)", "event")};
END;""")

D1_SQL = """
-- What each event did to the card's review, written by the file itself (so by a process of any version). It outlives the
-- event, which is pruned.
CREATE TABLE IF NOT EXISTS review_steps (
    event_id    INTEGER PRIMARY KEY,
    task_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    phase       TEXT,               -- in | out | assigned; NULL: promoted to another status
    assignee    TEXT,               -- assigned, and a reopen that names the reviewer
    repaired    INTEGER NOT NULL,   -- 1: the hand-off that a raw move into review made up
    resumed     INTEGER NOT NULL,   -- 1: such a hand-off of a card that a verb brought back to its review
    exit_id     INTEGER,            -- of a hand-off: the last exit from review before it, in task_status_audit
    source      TEXT NOT NULL       -- event | rebuilt | imported
);
CREATE INDEX IF NOT EXISTS idx_review_steps_task ON review_steps(task_id, event_id);
""" + "".join(STEP_TRIGGERS) + """
-- Ontology D1. On the card's board.
CREATE TABLE IF NOT EXISTS card_prs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    repo        TEXT NOT NULL,      -- 'owner/name', lower case
    number      INTEGER NOT NULL,
    role        TEXT NOT NULL,      -- implements | works_on
    source      TEXT NOT NULL,      -- opened | handback | branch | verb | stamp | rebuilt | imported
    base_ref    TEXT,               -- base branch the CARD declares; NULL = the repo's landing branch
    run_id      INTEGER,
    created_at  INTEGER NOT NULL,
    ended_at    INTEGER,            -- NULL = the card still has this PR
    end_reason  TEXT                -- merged | superseded | abandoned | reassigned | mistake
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_card_prs_open ON card_prs(task_id, repo, number) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_card_prs_impl ON card_prs(repo, number)
    WHERE role = 'implements' AND ended_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_card_prs_pr ON card_prs(repo, number);
CREATE INDEX IF NOT EXISTS idx_card_prs_task ON card_prs(task_id);

-- Who worked on a PR: one row for each PR that a run's hand-back declared. card_prs says which card has the PR now.
CREATE TABLE IF NOT EXISTS pr_authors (
    run_id      INTEGER NOT NULL,
    repo        TEXT NOT NULL,      -- lower case, as in card_prs
    number      INTEGER NOT NULL,
    task_id     TEXT NOT NULL,
    profile     TEXT,               -- the run's
    own         INTEGER NOT NULL,   -- 1: named as the run's own work (pr_url, own_prs); 0: under pr or pr_urls only
    source      TEXT NOT NULL,      -- handback | rebuilt | imported
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (run_id, repo, number)
);
CREATE INDEX IF NOT EXISTS idx_pr_authors_task ON pr_authors(task_id);
CREATE INDEX IF NOT EXISTS idx_pr_authors_pr ON pr_authors(repo, number);

-- Whose PR the head branch says it is, worked out when the branch was read. Not a card's row: a PR nobody owns has one.
CREATE TABLE IF NOT EXISTS pr_branches (
    repo        TEXT NOT NULL,      -- lower case, as in card_prs
    number      INTEGER NOT NULL,
    head_ref    TEXT NOT NULL,
    cards       TEXT NOT NULL,      -- JSON list of the card ids in the branch name
    operator    INTEGER NOT NULL,   -- 1: an operator's branch that names no card
    source      TEXT NOT NULL,      -- completion | supersession | timeout
    found_for   TEXT,               -- the card that was looked at
    seen_at     INTEGER NOT NULL,
    PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS review_cycles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    implementer  TEXT,              -- who gets the card back; NULL = unknown, a send-back must name one
    reviewer     TEXT,
    opened_at    INTEGER NOT NULL,
    open_event   INTEGER,           -- task_events.id
    closed_at    INTEGER,
    close_event  INTEGER,
    outcome      TEXT               -- NULL while open | approved | changes_requested | withdrawn
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_review_cycles_open ON review_cycles(task_id) WHERE closed_at IS NULL;

-- Separate because older readers construct ReviewCycle from SELECT *.
-- No row for this cycle means the assignment source is unknown.
CREATE TABLE IF NOT EXISTS review_assignments (
    task_id      TEXT PRIMARY KEY,
    cycle_id     INTEGER,
    event_id     INTEGER,
    in_review    INTEGER
);

CREATE TABLE IF NOT EXISTS pr_verdicts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    cycle_id     INTEGER,
    repo         TEXT,              -- NULL with number NULL = every PR of the card
    number       INTEGER,
    head_sha     TEXT,              -- 40 hex; NULL = no head named (holds, never permits)
    base_sha     TEXT,
    verdict      TEXT NOT NULL,     -- approve | changes_requested | no_verdict
    kind         TEXT NOT NULL,     -- operator | derived | owner | auto_revert | verifier | review
    by_actor     TEXT NOT NULL,
    proof        TEXT NOT NULL,     -- operator | grant | worker_run | machine | unverified | rebuilt | imported
    read_event   INTEGER,           -- newest task_events.id the writer had read
    override_why TEXT,
    record       TEXT NOT NULL,     -- the review_coverage JSON as posted
    comment_id   INTEGER,
    event_id     INTEGER,
    grant_id     TEXT,
    run_id       INTEGER,
    created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pr_verdicts_pr ON pr_verdicts(repo, number, id);
CREATE INDEX IF NOT EXISTS idx_pr_verdicts_task ON pr_verdicts(task_id, id);

CREATE TABLE IF NOT EXISTS decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,      -- finding | finding_scope | round_cap | model_route | ruling | waiver | override
    subject     TEXT NOT NULL,
    value       TEXT NOT NULL,
    target      TEXT,               -- the sha for 'fixed', the card id for 'deferred'
    reason      TEXT,
    repo        TEXT,
    number      INTEGER,
    head_sha    TEXT,
    by_actor    TEXT NOT NULL,
    proof       TEXT NOT NULL,
    source_msg  TEXT,               -- Discord message id the ruling cites
    answers_wait_id INTEGER,        -- task_waits.id a ruling answers (D2)
    comment_id  INTEGER,
    grant_id    TEXT,
    run_id      INTEGER,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_task ON decisions(task_id, kind, subject, id);
CREATE INDEX IF NOT EXISTS idx_decisions_pr ON decisions(repo, number, kind, subject, id);

CREATE TABLE IF NOT EXISTS close_conditions (
    task_id     TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,      -- merge | manual | evidence
    detail      TEXT,
    state       TEXT NOT NULL,      -- open | met | waived
    evidence    TEXT,
    set_by      TEXT NOT NULL,
    proof       TEXT NOT NULL,
    set_at      INTEGER NOT NULL,
    settled_by  TEXT,
    settled_at  INTEGER,
    comment_id  INTEGER,
    seq         INTEGER             -- version of the row: grows with each write, journaled or not
);

-- D1, rows about a PR alone: written and read on the default board only. A pr_holds row that names a card is that
-- card's: it is on the card's board and goes where the card goes.
CREATE TABLE IF NOT EXISTS pr_holds (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo         TEXT,              -- a PR hold sets repo and number
    number       INTEGER,
    task_id      TEXT,              -- a card hold sets task_id: every PR of that card
    blocks       TEXT NOT NULL,     -- all | derived
    cause        TEXT NOT NULL,     -- operator | operator_read | worker_draft | label
    reason       TEXT NOT NULL,
    set_by       TEXT NOT NULL,
    set_proof    TEXT NOT NULL,
    set_at       INTEGER NOT NULL,
    reads        TEXT,              -- JSON list of read files whose LAND verdict lifts it
    lifted_at    INTEGER,
    lifted_by    TEXT,
    lifted_head  TEXT,              -- a lift is for this head only; NULL = every head
    lift_reason  TEXT,
    held_head    TEXT,              -- approval stamp; NULL = every head
    operator_heads TEXT,            -- heads an operator released, space separated: these outlive a grant's lift
    -- What the setter said beside the reason. NULL = this row does not know (older writers); '' = he gave none.
    session      TEXT,              -- fingerprint of the session that set it
    until        TEXT,              -- the event that ends it, as given
    set_head     TEXT,              -- the head he was reading; the hold is for every head all the same
    CHECK ((repo IS NOT NULL AND number IS NOT NULL) OR task_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_pr_holds_pr ON pr_holds(repo, number, id);
CREATE INDEX IF NOT EXISTS idx_pr_holds_task ON pr_holds(task_id, id);

CREATE TABLE IF NOT EXISTS pr_changes (
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    head_sha    TEXT NOT NULL,
    base_ref    TEXT NOT NULL,
    merge_base  TEXT NOT NULL,
    change_id   TEXT NOT NULL,      -- '<repo>#<number>:<head first seen with this change>'
    patch_id    TEXT,
    proof       TEXT NOT NULL,      -- first | merge_only | retarget | same_change | generated | prose_split | new
    from_head   TEXT,
    computed_at INTEGER NOT NULL,
    PRIMARY KEY (repo, number, head_sha)
);

CREATE TABLE IF NOT EXISTS pr_links (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL,      -- lands_after | superseded_by
    to_repo     TEXT NOT NULL,
    to_number   INTEGER NOT NULL,
    to_head     TEXT,
    set_by      TEXT NOT NULL,
    proof       TEXT NOT NULL,      -- operator | worker_run | rebuilt (from an operator's line) | rebuilt_worker
    created_at  INTEGER NOT NULL,
    ended_at    INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pr_links_open
    ON pr_links(repo, number, kind, to_repo, to_number) WHERE ended_at IS NULL;
"""

D2_SQL = """
-- Ontology D2.
CREATE TABLE IF NOT EXISTS task_waits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    scope           TEXT NOT NULL,   -- park | review | spawn
    kind            TEXT NOT NULL,   -- pr_merged | ruling | ... | unknown; the list is slice W1's
    target          TEXT,
    on_actor        TEXT,            -- actor id that must act; NULL = clears without a person
    release_by      TEXT NOT NULL,   -- auto | operator | opener
    due_at          INTEGER,         -- satisfied at this time at the latest
    resume_status   TEXT,            -- ready | review | todo
    reason          TEXT,            -- display only; no code may parse it
    source          TEXT NOT NULL,   -- declared | event | trigger | backfill
    opened_event_id INTEGER,
    opened_run_id   INTEGER,
    opened_by       TEXT,
    opened_at       INTEGER NOT NULL,
    obligation_id   TEXT,            -- obligations.id chasing this wait (D3)
    state           TEXT NOT NULL DEFAULT 'open',  -- open | satisfied | released | withdrawn
    closed_at       INTEGER,
    closed_by       TEXT,
    evidence        TEXT
);
CREATE INDEX IF NOT EXISTS idx_waits_open ON task_waits(task_id) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS idx_waits_kind ON task_waits(kind, target) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS task_attrs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    name       TEXT NOT NULL,        -- requires | host | ...; the list is slice P1's
    value      TEXT NOT NULL,
    strength   TEXT NOT NULL DEFAULT 'hard',  -- hard | soft
    source     TEXT NOT NULL,        -- flag | body | inherited | skill | reroute | operator | backfill
    reason     TEXT,
    set_by     TEXT,
    set_at     INTEGER NOT NULL,
    removed_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attrs_live ON task_attrs(task_id, name, value) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_attrs_name ON task_attrs(name, value) WHERE removed_at IS NULL;

-- A released after-merge edge keeps its row and kind in task_links (module docstring: why not two columns there).
CREATE TABLE IF NOT EXISTS task_link_releases (
    parent_id    TEXT NOT NULL,
    child_id     TEXT NOT NULL,
    released_at  INTEGER NOT NULL,
    released_why TEXT NOT NULL,
    PRIMARY KEY (parent_id, child_id)
);
"""

D3_SQL = """
-- Ontology D3. The one-open-run index and the claim mirror triggers: enforce_one_open_run.
CREATE TABLE IF NOT EXISTS run_workers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL,
    task_id         TEXT NOT NULL,
    process_host    TEXT NOT NULL,   -- machine that runs the worker process
    exec_host       TEXT,            -- where its tools run; equals task_runs.host
    pid             INTEGER NOT NULL,
    fingerprint     TEXT NOT NULL,   -- 'unverified' when capture failed
    start_token     REAL,
    boot_id         TEXT,
    pgid            INTEGER,
    sid             INTEGER,
    recorded_by     TEXT NOT NULL CHECK (recorded_by IN ('launcher','worker')),
    claim_lost      INTEGER NOT NULL DEFAULT 0,
    reservation_id  TEXT,
    reservation_via TEXT,
    state           TEXT NOT NULL CHECK (state IN ('live','ended')),
    exit_code       INTEGER,
    exit_reason     TEXT CHECK (exit_reason IN
        ('clean','nonzero','signalled','reaped','quota','protocol_violation','lost')),
    spawned_at      INTEGER NOT NULL,
    ended_at        INTEGER,
    UNIQUE (run_id, pid, fingerprint)
);

CREATE TABLE IF NOT EXISTS workspaces (
    id            TEXT PRIMARY KEY,  -- 'ws_' + 12 hex
    owner_task_id TEXT NOT NULL,
    host          TEXT NOT NULL,     -- 'studio' or a pool host id
    path          TEXT NOT NULL,
    kind          TEXT NOT NULL,     -- tasks.workspace_kind values
    state         TEXT NOT NULL CHECK (state IN ('placeholder','live','held','carrying','moved','gone')),
    holder_run_id INTEGER,
    source_id     TEXT,              -- the workspace this one was carried from
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_workspaces_place ON workspaces(host, path)
    WHERE state NOT IN ('moved','gone');
CREATE INDEX IF NOT EXISTS idx_workspaces_owner ON workspaces(owner_task_id);

CREATE TABLE IF NOT EXISTS owed_wakes (
    id             TEXT PRIMARY KEY, -- 'ow_' + 12 hex
    task_id        TEXT NOT NULL,
    cause_event_id INTEGER NOT NULL, -- task_events.id
    recipient      TEXT NOT NULL,    -- conversation_id
    trigger        TEXT NOT NULL,
    state          TEXT NOT NULL CHECK (state IN
        ('owed','deferred','claimed','delivered','handled','dropped','dead')),
    reason         TEXT,
    not_before     INTEGER,
    attempts       INTEGER NOT NULL DEFAULT 0,
    holder         TEXT CHECK (holder IN ('notifier','owner_wake','boomerang')),
    holder_boot_id TEXT,
    claim_expires  INTEGER,
    delegation_id  TEXT,
    outcome        TEXT,
    detail         TEXT,             -- JSON owned by the holder
    gen            INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    UNIQUE (task_id, cause_event_id, recipient)
);

CREATE TABLE IF NOT EXISTS board_identity (
    singleton       INTEGER PRIMARY KEY CHECK (singleton = 1),
    board_id        TEXT NOT NULL,   -- 'brd_' + 16 hex
    slug            TEXT NOT NULL,
    source_board_id TEXT,            -- the board an import was exported from
    created_at      INTEGER NOT NULL,
    stamps_from     INTEGER          -- task_comments.id: the first one the kernel stamped
);
"""

TABLES_SQL = D1_SQL + D2_SQL + D3_SQL

# (table, column, ddl), in migration order D1 then D2 then D3. ``tasks`` columns are also in
# SCHEMA_SQL's CREATE TABLE, as are the others in theirs; the DDL must match.
COLUMNS = (
    ("pr_holds", "held_head", "held_head TEXT"),
    ("pr_holds", "operator_heads", "operator_heads TEXT"),
    ("pr_holds", "session", "session TEXT"),
    ("pr_holds", "until", "until TEXT"),
    ("pr_holds", "set_head", "set_head TEXT"),
    ("close_conditions", "seq", "seq INTEGER"),
    ("task_events", "line_id", "line_id TEXT"),   # its journal line; NULL: from an older build, or not by _append_event
    ("tasks", "close_kind", "close_kind TEXT"),
    ("tasks", "assignee_actor", "assignee_actor TEXT"),
    ("tasks", "creator_actor", "creator_actor TEXT"),
    ("task_comments", "actor_id", "actor_id TEXT"),
    ("task_comments", "actor_kind", "actor_kind TEXT"),
    ("task_comments", "actor_proof", "actor_proof TEXT"),
    ("task_comments", "via_child", "via_child INTEGER"),
    ("tasks", "home_kind", "home_kind TEXT"),
    ("tasks", "home_conversation_id", "home_conversation_id TEXT"),
    ("tasks", "home_actor_id", "home_actor_id TEXT"),
    ("tasks", "creator_session_id", "creator_session_id TEXT"),
    ("tasks", "creator_class", "creator_class TEXT"),
    ("tasks", "card_kind", "card_kind TEXT"),
    ("task_runs", "role", "role TEXT"),
    ("kanban_notify_subs", "conversation_id", "conversation_id TEXT"),
    ("board_identity", "stamps_from", "stamps_from INTEGER"),
)

# Rows keyed by a card's ``task_id``: they go with the card when it is hard-deleted.
CARD_TABLES = ("card_prs", "pr_authors", "review_cycles", "review_steps", "review_assignments", "pr_verdicts", "decisions", "close_conditions",
               "pr_holds", "task_waits", "task_attrs", "run_workers", "owed_wakes")


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _add_columns(conn: sqlite3.Connection, columns) -> None:
    from hermes_cli.sqlite_util import add_column_if_missing

    for table, name, ddl in columns:
        have = _columns(conn, table)
        if have and name not in have:
            add_column_if_missing(conn, table, name, ddl)


def migrate_for_rebuild(conn: sqlite3.Connection) -> None:
    """The columns the record rebuild needs, on a board or an old snapshot it opened without :func:`migrate`. A run that
    gets ``role`` here has none: then its claim event tells whose it was."""
    _add_columns(conn, [c for c in COLUMNS if c[0] in ("pr_holds", "task_runs")])


def migrate(conn: sqlite3.Connection) -> None:
    """Add :data:`COLUMNS` to a board that predates them (caller's transaction). A partial board that lacks a
    whole table is left alone, like the rest of the additive migration."""
    board = _columns(conn, "board_identity")
    _add_columns(conn, COLUMNS)
    if board and "stamps_from" not in board and "actor_proof" in _columns(conn, "task_comments"):
        # Comments were already stamped by a build that did not note where that began. After a backfill the oldest stamp
        # can be too early; then an older ruling needs writing again, and none without proof gets through.
        conn.execute("UPDATE board_identity SET stamps_from = "
                     "(SELECT MIN(id) FROM task_comments WHERE actor_proof IS NOT NULL)")
    if "card_kind" in _columns(conn, "tasks"):
        _install_card_kind(conn)


def _install_card_kind(conn: sqlite3.Connection) -> None:
    from hermes_cli.kanban_delegations_board import DELEGATIONS_BOARD, conn_is_delegations, unit_evidence

    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_tasks_kind_fixed BEFORE UPDATE OF card_kind ON tasks
                    WHEN OLD.card_kind IS NOT NULL AND NEW.card_kind IS NOT OLD.card_kind
                    BEGIN SELECT RAISE(ABORT, 'immutable card_kind'); END""")
    # The trigger travels with the file on rename. It also marks the backfill complete;
    # both changes commit together in the additive migration's BEGIN IMMEDIATE.
    # A pre-upgrade rename retains the original database identity, but older code
    # may have added ordinary cards under the new name: there each row, old or
    # still to come from older code, must show that it is a unit. The rest stay NULL.
    original = _columns(conn, "board_identity") and conn.execute(
        "SELECT 1 FROM board_identity WHERE singleton=1 AND slug=?", (DELEGATIONS_BOARD,)).fetchone()
    here = conn_is_delegations(conn)
    if (original or here) and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_tasks_unit_insert'").fetchone():
        old, new = ("", "") if here else (f" AND {unit_evidence()}", f" AND {unit_evidence('NEW.')}")
        conn.execute(f"UPDATE tasks SET card_kind='delegation_unit' WHERE card_kind IS NULL{old}")
        conn.execute(f"""CREATE TRIGGER trg_tasks_unit_insert AFTER INSERT ON tasks WHEN NEW.card_kind IS NULL{new}
                        BEGIN UPDATE tasks SET card_kind='delegation_unit' WHERE id=NEW.id; END""")


# The claim, on the open run and mirrored on its card (ontology D3-04).
CLAIM_COLUMNS = ("claim_lock", "claim_expires", "worker_pid", "worker_started_at", "last_heartbeat_at")
_CLAIM = ", ".join(CLAIM_COLUMNS)
_COPY_CLAIM = "UPDATE tasks SET " + ", ".join(f"{c} = NEW.{c}" for c in CLAIM_COLUMNS) + " WHERE id = NEW.task_id"
_CLEAR_CLAIM = "UPDATE tasks SET " + ", ".join(f"{c} = NULL" for c in CLAIM_COLUMNS)
_CLOSED = "('done', 'archived', 'cancelled')"

ONE_OPEN_RUN_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_open ON task_runs(task_id) WHERE ended_at IS NULL"
# They live in the board file, so a process of any version that writes a run also writes the card's copy.
CLAIM_MIRROR_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS trg_runs_claim_open AFTER INSERT ON task_runs WHEN NEW.ended_at IS NULL "
    f"BEGIN {_COPY_CLAIM}; END",
    # Not on a run that had already ended: its pid stays for the reaper, which edits it later.
    f"CREATE TRIGGER IF NOT EXISTS trg_runs_claim_change AFTER UPDATE OF {_CLAIM}, ended_at ON task_runs "
    "WHEN OLD.ended_at IS NULL OR NEW.ended_at IS NULL "
    f"BEGIN {_COPY_CLAIM} AND NEW.ended_at IS NULL; "
    f"{_CLEAR_CLAIM} WHERE id = NEW.task_id AND NEW.ended_at IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM task_runs WHERE task_id = NEW.task_id AND ended_at IS NULL); END",
)


def _has_claim_mirror(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_runs_claim_change'").fetchone() is not None


def lost_run_ids(conn: sqlite3.Connection) -> dict[str, int]:
    """Running cards that name a run the board no longer has (a restored backup), with that run's id. The worker goes on
    under the id it was started with, so the run gets it back, unless a run, an event or a pointer of another card has it.
    Read this before :func:`end_finished_runs`, which clears such pointers."""
    return {r[0]: r[1] for r in conn.execute("""
        SELECT id, current_run_id FROM tasks WHERE status = 'running' AND typeof(current_run_id) = 'integer'
        AND NOT EXISTS (SELECT 1 FROM task_runs WHERE id = tasks.current_run_id)
        AND NOT EXISTS (SELECT 1 FROM tasks o WHERE o.current_run_id = tasks.current_run_id AND o.id <> tasks.id)
        AND NOT EXISTS (SELECT 1 FROM task_events WHERE run_id = tasks.current_run_id AND task_id <> tasks.id)""")}


def end_finished_runs(conn: sqlite3.Connection) -> None:
    """A run whose status says it finished, with no end time (a table from before ``ended_at``), gets the last time it was
    known to run: it is history, not an open run. Its end must not clear the claim of a card that still runs, so the
    trigger goes first; ``enforce_one_open_run`` puts it back. On a board without the trigger (not migrated yet, or its
    run table was just renumbered) a card also loses a pointer that is not to an open run of its own."""
    if conn.execute("SELECT 1 FROM task_runs WHERE ended_at IS NULL AND status <> 'running' LIMIT 1").fetchone():
        conn.execute("DROP TRIGGER IF EXISTS trg_runs_claim_change")
        # What the trigger would have done for the other cards: a claim left on a ready card stops every later claim.
        conn.execute(f"{_CLEAR_CLAIM} WHERE status <> 'running' AND id IN (SELECT task_id FROM task_runs WHERE ended_at IS NULL) "
                     "AND id NOT IN (SELECT task_id FROM task_runs WHERE ended_at IS NULL AND status = 'running')")
        conn.execute("UPDATE task_runs SET ended_at = COALESCE(last_heartbeat_at, started_at) "
                     "WHERE ended_at IS NULL AND status <> 'running'")
    if not _has_claim_mirror(conn):
        conn.execute("UPDATE tasks SET current_run_id = NULL WHERE current_run_id IS NOT NULL AND NOT EXISTS (SELECT 1 "
                     "FROM task_runs r WHERE r.id = tasks.current_run_id AND r.task_id = tasks.id AND r.ended_at IS NULL)")


def enforce_one_open_run(conn: sqlite3.Connection, closed_run: Callable[[sqlite3.Connection, int], None]) -> None:
    """One open run per card, and the card's claim columns are a copy of that run's (caller's transaction; after the
    table rebuild, which drops a table's indexes and triggers). A run left open on a closed card is ended and handed to
    ``closed_run``. A board that still has two open runs for a card gets no index and an error in the log, and works on."""
    mirrored = _has_claim_mirror(conn)
    ended = [r[0] for r in conn.execute("SELECT r.id FROM task_runs r CROSS JOIN tasks t ON t.id = r.task_id "
                                        f"WHERE r.ended_at IS NULL AND t.status IN {_CLOSED}").fetchall()]
    for run_id in ended:
        conn.execute("UPDATE task_runs SET status = 'reclaimed', outcome = 'reclaimed', claim_expires = NULL, ended_at = ?, "
                     "error = COALESCE(error, 'left open on a closed card; ended by the board migration') WHERE id = ?",
                     (int(time.time()), run_id))
        conn.execute("UPDATE tasks SET current_run_id = NULL WHERE current_run_id = ?", (run_id,))
        closed_run(conn, run_id)
    if not mirrored:
        # Walks every closed card, so once per board: from then on the end of a card's run clears its claim, also when
        # a hand-written UPDATE closed the card (the loop above, or ``end_orphaned_terminal_runs``, ends that run).
        conn.execute(f"{_CLEAR_CLAIM} WHERE status IN {_CLOSED} "
                     "AND (claim_lock IS NOT NULL OR claim_expires IS NOT NULL OR worker_pid IS NOT NULL)")
    double = [r[0] for r in conn.execute("SELECT task_id FROM task_runs WHERE ended_at IS NULL "
                                         "GROUP BY task_id HAVING COUNT(*) > 1 ORDER BY task_id")]
    if double:
        logging.getLogger(__name__).error(
            "kanban: %s has two open runs for %s, so the database does not refuse a second one there; end the stale run",
            conn.execute("PRAGMA database_list").fetchone()[2], ", ".join(double))
    else:
        conn.execute(ONE_OPEN_RUN_INDEX)
    if not mirrored:
        # Until now the readers acted on the card's copy: where the two differ it wins, once.
        conn.execute(f"UPDATE task_runs SET ({_CLAIM}) = (SELECT {_CLAIM} FROM tasks WHERE id = task_runs.task_id) "
                     "WHERE ended_at IS NULL AND id IN (SELECT current_run_id FROM tasks WHERE status = 'running')")
    for sql in CLAIM_MIRROR_TRIGGERS:
        conn.execute(sql)


def fill_review_steps(conn: sqlite3.Connection, task_id: str) -> None:
    """The steps of a card from its events, for those from before the trigger."""
    resumed = ("e.kind = 'review_requested' AND COALESCE((SELECT n." + _WOKE + " FROM task_events n WHERE n.task_id = e.task_id "
               "AND n.id > e.id AND n.kind <> 'commented' ORDER BY n.id LIMIT 1), 0)")
    conn.execute(f"INSERT OR IGNORE INTO review_steps {_step_sql('e', resumed, 'rebuilt')} FROM task_events e "
                 f"WHERE e.task_id = ? AND +e.kind IN ({STEP_KINDS})", (task_id,))


def step_now(conn: sqlite3.Connection, event_id: int) -> None:
    """The step of an event whose insert still runs: a TEMP trigger runs before ``trg_events_review_step``, which then
    finds the step there."""
    conn.execute(f"INSERT OR IGNORE INTO review_steps {_step_sql('e', '0', 'event')} FROM task_events e WHERE e.id = ?", (event_id,))


def ensure_identity(conn: sqlite3.Connection, slug: Optional[str]) -> None:
    """Write the board's id once. ``slug`` None = no board owns this file (a snapshot, a copy): no id."""
    if slug:
        conn.execute("INSERT OR IGNORE INTO board_identity (singleton, board_id, slug, created_at) "
                     "VALUES (1, ?, ?, ?)", ("brd_" + secrets.token_hex(8), slug, int(time.time())))


def delete_card_rows(conn: sqlite3.Connection, task_id: str) -> None:
    # The operator still owns an undelivered report after the card stops existing.
    # Keep only its payload, never a dispatchable claim or lease.
    reports = conn.execute("SELECT id, detail FROM owed_wakes WHERE task_id=? AND holder='boomerang' "
                           "AND (EXISTS (SELECT 1 FROM json_each(detail, '$.handbacks')) OR "
                           "EXISTS (SELECT 1 FROM json_each(detail, '$.dead_letters')))", (task_id,)).fetchall()
    if reports:
        conn.execute("CREATE TABLE IF NOT EXISTS retired_reports (id TEXT PRIMARY KEY, detail TEXT)")
        conn.executemany("INSERT INTO retired_reports VALUES (?, json_set(json_remove(?, '$.claim'), "
                         "'$.removed_at', CAST(strftime('%s','now') AS INTEGER)))", reports)
    for table in CARD_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE task_id = ?", (task_id,))
    conn.execute("DELETE FROM task_link_releases WHERE parent_id = ? OR child_id = ?", (task_id, task_id))
    conn.execute("DELETE FROM workspaces WHERE owner_task_id = ?", (task_id,))


def scrub_local(conn: sqlite3.Connection) -> None:
    """Board export and import: drop what names this machine, its chats or its sessions. An exported board may
    predate the tables."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.execute("PRAGMA secure_delete=ON")  # remove payload bytes from freed pages of the archive too
    for table in ("run_workers", "workspaces", "owed_wakes", "pr_changes", "pr_links", "boomerang_shadow",
                  "boomerang_imports", "wake_checkpoints", "retired_reports", "pr_branches"):
        if table in tables:   # pr_changes, pr_links: a default board's; no import lands as one. A branch is read again
            conn.execute(f"DELETE FROM {table}")
    if "pr_holds" in tables:   # a card's hold stays with its card
        conn.execute("DELETE FROM pr_holds WHERE task_id IS NULL")
    if "home_conversation_id" in _columns(conn, "tasks"):
        conn.execute("UPDATE tasks SET home_kind = NULL, home_conversation_id = NULL, home_actor_id = NULL, "
                     "creator_session_id = NULL")


def archived_board_id(db_path: Path) -> Optional[str]:
    """The id an archive's database carries; None when it predates the records. Read it before ``init_db``, which
    gives a database without an id a new one."""
    from hermes_cli.sqlite_safe_read import connect_tracked

    with contextlib.closing(connect_tracked(db_path)) as conn:
        if not _columns(conn, "board_identity"):
            return None
        row = conn.execute("SELECT board_id FROM board_identity").fetchone()
    return row[0] if row else None


def mark_imported(conn: sqlite3.Connection, slug: str, source_board_id: Optional[str]) -> None:
    """An archive is untrusted: no imported row may still claim a proof, and the copy is a new board. The tables
    exist: ``import_board`` runs ``init_db`` on the copy first.

    A row without a kind is a unit only by its own evidence. No name says it: not the one the archive is restored
    under, and not the archive's own, since an export through the retired alias of a renamed board, which can hold
    ordinary cards, is also called ``delegations``."""
    from hermes_cli.kanban_delegations_board import unit_evidence

    conn.execute(f"UPDATE tasks SET card_kind = CASE WHEN {unit_evidence()} THEN 'delegation_unit' ELSE 'card' END "
                 "WHERE card_kind IS NULL")
    for table in ("pr_verdicts", "decisions", "close_conditions"):
        conn.execute(f"UPDATE {table} SET proof = 'imported'")
    # Keep the hold, but only a fresh, locally authorized release can lift it. The earlier release stays readable:
    # a card's hold is lifted by a comment only, and the card's comments come with it.
    conn.execute("UPDATE pr_holds SET set_proof = 'imported', lifted_at = NULL, lifted_by = NULL, "
                 "lifted_head = NULL, lift_reason = NULL, operator_heads = NULL")
    conn.execute("UPDATE card_prs SET source = 'imported'")
    conn.execute("UPDATE pr_authors SET source = 'imported'")
    # The copy ran with the triggers off, and an archive from before the steps, or of a board never rebuilt, ships none.
    for (task_id,) in conn.execute("SELECT DISTINCT task_id FROM task_events").fetchall():
        fill_review_steps(conn, task_id)
    conn.execute("UPDATE review_steps SET source = 'imported'")
    # A step outlives its event, and a new event under its id would get no step of its own. AUTOINCREMENT gives no id
    # again that a row once had, so one row with the last step's id keeps them all.
    last = conn.execute("SELECT max(event_id) FROM review_steps").fetchone()[0]
    if last and last > conn.execute("SELECT COALESCE(max(id), 0) FROM task_events").fetchone()[0]:
        conn.execute("INSERT INTO task_events (id, task_id, kind, created_at) VALUES (?, '', 'id_kept', 0)", (last,))
        conn.execute("DELETE FROM task_events WHERE id = ?", (last,))
    conn.execute("UPDATE task_comments SET actor_proof = 'none' WHERE actor_proof IS NOT NULL")
    conn.execute("DELETE FROM board_identity")
    ensure_identity(conn, slug)
    conn.execute("UPDATE board_identity SET source_board_id = ?", (source_board_id,))


def note_stamping(conn: sqlite3.Connection, comment_id: Optional[int] = None) -> None:
    """Record, once per board, the first comment that was stamped (None: the next one). It never moves, so a later row
    without a stamp (a failed stamp, a writer on an older build) is not taken for an old one. A snapshot that replay restores into may predate the column."""
    if "stamps_from" in _columns(conn, "board_identity"):
        conn.execute("UPDATE board_identity SET stamps_from = COALESCE(?, (SELECT COALESCE(MAX(id), 0) + 1 "
                     "FROM task_comments)) WHERE stamps_from IS NULL", (comment_id,))


def label_was_the_rule(conn: sqlite3.Connection, comment_id: int) -> bool:
    """Whether a comment without a stamp is from before comments were stamped, when the label alone made a ruling.
    Nothing proves the author of a later one.

    Only on the default board, the one no archive was ever imported as (``kanban_transfer._reserve_slug``). Of any other
    board nothing lasting says it was not: ``gc_events`` prunes the 'imported' events, and an old archive named no
    source board."""
    row = conn.execute("SELECT slug, stamps_from FROM board_identity").fetchone()
    return row is not None and row[0] == "default" and (row[1] is None or comment_id < row[1])


def _set_origin(conn: sqlite3.Connection, task_id: str, name: str, value: str, *, source: str,
                message: Optional[str] = None, by: Optional[str] = None) -> None:
    now = int(time.time())
    conn.execute("UPDATE task_attrs SET removed_at = ? WHERE task_id = ? AND name = ? AND removed_at IS NULL",
                 (now, task_id, name))
    conn.execute("INSERT INTO task_attrs (task_id, name, value, strength, source, reason, set_by, set_at) "
                 "VALUES (?, ?, ?, 'soft', ?, ?, ?, ?)", (task_id, name, value, source, message, by, now))


_ORIGIN_KEYS = (origin.STARTED_BY, "message_id", "started_by_source", origin.OWNER_NOTICES)


def record_card_origin(conn: sqlite3.Connection, card: Mapping[str, Any], facts: origin.Facts) -> None:
    """Store :func:`kanban_started_by.facts` of a new card (t_959718ee; caller's transaction)."""
    (known, line), by = facts, card.get("created_by")
    if known:
        _set_origin(conn, card["id"], origin.STARTED_BY, known[0], source=known[2], message=known[1], by=by)
    if line:
        _set_origin(conn, card["id"], origin.OWNER_NOTICES, line, source="flag", by=by)


def inherit_card_origin(conn: sqlite3.Connection, root_id: str, child_id: str) -> None:
    """A decomposition child was started by what started its root. What a minter said about the root wins over what
    the child's own text suggests; a root whose class was itself derived does not."""
    root = card_origin(conn, root_id)
    started = root[origin.STARTED_BY]
    if started and (root["started_by_source"] == "flag" or not card_origin(conn, child_id)[origin.STARTED_BY]):
        _set_origin(conn, child_id, origin.STARTED_BY, started, source="inherited", message=root["message_id"])


def card_origins(conn: sqlite3.Connection, task_id: Optional[str] = None) -> dict[str, dict[str, Optional[str]]]:
    """``{card: {started_by, message_id, started_by_source, owner_notices}}`` of every card (or of ``task_id``) with
    either fact recorded; None for the fact that is not."""
    if not _columns(conn, "task_attrs"):  # an older board file
        return {}
    one, args = (" AND task_id = ?", (task_id,)) if task_id else ("", ())
    cards: dict[str, dict[str, Optional[str]]] = {}
    for card, name, value, source, message in conn.execute(
            "SELECT task_id, name, value, source, reason FROM task_attrs WHERE name IN (?, ?) "
            f"AND removed_at IS NULL{one} ORDER BY id", (origin.STARTED_BY, origin.OWNER_NOTICES, *args)):
        facts = cards.setdefault(card, dict.fromkeys(_ORIGIN_KEYS))
        facts.update({name: value, "message_id": message, "started_by_source": source}
                     if name == origin.STARTED_BY else {name: value})
    return cards


def card_origin(conn: sqlite3.Connection, task_id: str) -> dict[str, Optional[str]]:
    """:func:`card_origins` of one card, every value None when nothing is recorded."""
    return card_origins(conn, task_id).get(task_id) or dict.fromkeys(_ORIGIN_KEYS)


def edit_card_origin(conn: sqlite3.Connection, task_id: str, started_by: Optional[str], owner_notices: Optional[str],
                     by: Optional[str]) -> bool:
    """Set the given facts (:func:`kanban_started_by.check_edit` passed them) on a card. False: unknown id."""
    said, line = origin.parse(started_by), origin.notice(owner_notices)
    with write_txn(conn):
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
            return False
        if said:
            had = card_origin(conn, task_id)
            message = said[1] or (had["message_id"] if had[origin.STARTED_BY] == said[0] else None)
            _set_origin(conn, task_id, origin.STARTED_BY, said[0], source="flag", message=message, by=by)
        if line:
            _set_origin(conn, task_id, origin.OWNER_NOTICES, line, source="flag", by=by)
    return True
