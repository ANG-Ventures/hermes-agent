"""Linear cold recovery: stage one batch of mixed cards and typed relations into an isolated SQLite file (t_0e547663).

:func:`stage_batch` writes ONE validated batch into an EMPTY recovery staging database,
in dedicated ``linear_stage_*`` tables only. It never touches the operational ``tasks``/``task_links`` tables or any
kernel table, never promotes, and never grants execution: every staged card is ``blocked``, unassigned and carries
``execution_permitted = 0``, each enforced by a CHECK constraint.

Inputs (all already verified, complete and bounded by the caller; nothing here validates remote provenance):

* ``issues`` / ``bindings``: as for :func:`~hermes_cli.kanban_linear_identity.plan_identities`. The plan keeps
  native candidate ids and the exact legacy ids of migrated issues.
* ``records``: as for :func:`~hermes_cli.kanban_linear_edges.project_edges`. Every triple's latest revision is
  staged, removals included (``present = 0``).
* ``texts``: ``dict`` canonical issue UUID -> ``(title, description)``; ``title`` a ``str``, ``description`` a
  ``str`` or ``None``. The key set must equal the planned issue set exactly. Text is stored byte-exact (CRLF,
  whitespace, list markup, Unicode); a lone surrogate cannot be stored exactly and is refused.

Every input check (both helpers plus the text checks) runs BEFORE any SQL. Then one explicit
``BEGIN IMMEDIATE`` ... ``COMMIT`` covers schema setup and every row, using single ``execute`` calls (never
``executescript``, which commits implicitly); every DDL and INSERT names ``main.`` explicitly. Any failure
rolls the whole transaction back, schema included.

Refused (:class:`StageStateError`, nothing written): an object that is not a ``sqlite3.Connection``, a connection
already inside a transaction (including ``autocommit=False``), an attached database, a ``main`` that is not a
named file (``:memory:`` or ``""``), ``journal_mode=OFF`` (no reliable ROLLBACK), a nonempty ``temp`` schema
(a temp table would shadow the staging writes), an operational board DB
(``tasks`` present), a populated stage, or any other existing schema object. The emptiness check runs under the
write lock, so of two racing stagers exactly one wins; the other is refused (populated, or busy).

Limits: plain ``INSERT`` only, no replacement, update or delete, so a stage is write-once; discarding one is the
operator deleting the file. A batch size bound is the caller's; this module only refuses an empty batch.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from hermes_cli import kanban_linear_edges as le
from hermes_cli import kanban_linear_identity as lid
from hermes_cli import kanban_linear_intake as li
from hermes_cli import sqlite_safe_read as ssr

SCHEMA_VERSION = 1
STAGED_STATUS = "blocked"
_PREFIX = "linear_stage_"
_OPERATIONAL_MARKERS = ("tasks", "task_links", "task_runs", "task_events")

_DDL = (
    "CREATE TABLE main.linear_stage_batch ("
    " id INTEGER PRIMARY KEY CHECK (id = 1),"
    " schema_version INTEGER NOT NULL,"
    " enrollment_id TEXT NOT NULL,"
    " workspace_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL,"
    " card_count INTEGER NOT NULL,"
    " edge_count INTEGER NOT NULL)",
    "CREATE TABLE main.linear_stage_cards ("
    " task_id TEXT PRIMARY KEY,"
    " issue_id TEXT NOT NULL UNIQUE,"
    " origin TEXT NOT NULL CHECK (origin IN ('native', 'migrated')),"
    " title TEXT NOT NULL,"
    " description TEXT,"
    " status TEXT NOT NULL CHECK (status = 'blocked'),"
    " assignee TEXT CHECK (assignee IS NULL),"
    " execution_permitted INTEGER NOT NULL CHECK (execution_permitted = 0))",
    "CREATE TABLE main.linear_stage_edges ("
    " parent_task_id TEXT NOT NULL REFERENCES linear_stage_cards(task_id),"
    " child_task_id TEXT NOT NULL REFERENCES linear_stage_cards(task_id),"
    " kind TEXT NOT NULL,"
    " revision INTEGER NOT NULL CHECK (revision >= 1),"
    " present INTEGER NOT NULL CHECK (present IN (0, 1)),"
    " PRIMARY KEY (parent_task_id, child_task_id, kind))",
)


_RECOVERY_DDL = (
    "CREATE TABLE main.linear_stage_recovery ("
    " task_id TEXT PRIMARY KEY REFERENCES linear_stage_cards(task_id),"
    " details TEXT NOT NULL)",
)


class StageInputError(ValueError):
    """The texts do not match the planned issues exactly, or the batch is empty. Nothing is written."""


class StageStateError(RuntimeError):
    """The connection or database is not an isolated, empty, idle staging target. Nothing is written."""


@dataclass(frozen=True)
class StageResult:
    cards: int
    edges: int          # latest revision per triple, removals included
    active_edges: int


def _check_texts(texts: Any, planned: Iterable[str]) -> Dict[str, Tuple[str, Optional[str]]]:
    if type(texts) is not dict:
        raise StageInputError("linear stage: texts must be a dict issue UUID -> (title, description)")
    planned = set(planned)
    keys = set(texts)
    if keys != planned:
        missing, extra = sorted(planned - keys), sorted(map(repr, keys - planned))
        raise StageInputError(f"linear stage: text keys do not match the planned issues exactly "
                              f"(missing {missing}, extra {extra}); batch refused")
    out = {}
    for issue_id, value in texts.items():
        if type(value) is not tuple or len(value) != 2:
            raise StageInputError(f"linear stage: text for {issue_id} must be a (title, description) tuple")
        title, description = value
        if type(title) is not str:
            raise StageInputError(f"linear stage: title for {issue_id} must be a str")
        if description is not None and type(description) is not str:
            raise StageInputError(f"linear stage: description for {issue_id} must be a str or None")
        for s in (title, description):
            if s is not None and li._SURROGATE_RE.search(s):
                raise StageInputError(f"linear stage: text for {issue_id} has a lone surrogate (not storable "
                                      "exactly); batch refused")
        out[issue_id] = (title, description)
    return out


def _check_target(conn: sqlite3.Connection) -> None:
    """Runs inside the write transaction, so the verdict holds until COMMIT."""
    dbs = {row[1]: row[2] for row in conn.execute("PRAGMA database_list")}
    if any(name not in ("main", "temp") for name in dbs):
        raise StageStateError("linear stage: connection has an attached database; refused")
    if not dbs.get("main"):   # :memory: or "" (private temp file): nothing recoverable survives the close
        raise StageStateError("linear stage: main is not a named database file; refused")
    # SQLite can replace U+FFFE with U+FFFD when transcoding to UTF-16.
    if conn.execute("PRAGMA main.encoding").fetchone()[0] != "UTF-8":
        raise StageStateError("linear stage: byte-exact recovery requires UTF-8; refused")
    if conn.execute("PRAGMA main.journal_mode").fetchone()[0].lower() == "off":   # ROLLBACK cannot undo spilled pages
        raise StageStateError("linear stage: journal_mode=OFF cannot roll back atomically; refused")
    temp = [n for (n,) in conn.execute("SELECT name FROM temp.sqlite_master") if not n.startswith("sqlite_")]
    if temp:   # a temp table named like a staging table would absorb the writes and fake a success
        raise StageStateError(f"linear stage: connection has a nonempty temp schema ({len(temp)} objects); refused")
    names = {n for (n,) in conn.execute("SELECT name FROM main.sqlite_master") if not n.startswith("sqlite_")}
    if names & set(_OPERATIONAL_MARKERS):
        raise StageStateError("linear stage: this is an operational board database; refused")
    if any(n.startswith(_PREFIX) for n in names):
        raise StageStateError("linear stage: staging database is not empty (a stage already exists); refused")
    if names:
        raise StageStateError(f"linear stage: database is not empty ({len(names)} schema objects); refused")


def stage_batch(conn: sqlite3.Connection, enrollment: li.Enrollment, issues: Iterable[lid.ScopedIssue],
                bindings: Iterable[lid.MigrationBinding], records: Iterable[le.RelationRecord],
                texts: Mapping[str, Tuple[str, Optional[str]]], *, details: Optional[dict] = None) -> StageResult:
    """Stage the whole batch atomically, or raise and write nothing."""
    if not isinstance(conn, sqlite3.Connection):
        raise StageStateError("linear stage: conn must be a sqlite3.Connection")
    issues, bindings, records = tuple(issues), tuple(bindings), tuple(records)   # read once, never mutated

    plan = lid.plan_identities(enrollment, issues, bindings)
    if not plan.entries:
        raise StageInputError("linear stage: empty batch; nothing to stage")
    projection = le.project_edges(enrollment, plan.mapping(), records)
    exact = _check_texts(texts, plan.mapping())
    if details is not None and set(details) != set(exact):
        raise StageInputError("linear stage: recovery details do not cover the staged issues")

    if conn.in_transaction:
        raise StageStateError("linear stage: connection is already inside a transaction; refused")
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:   # busy / locked: another stager holds the write lock
        raise StageStateError(f"linear stage: could not take the write lock ({exc}); refused") from exc
    try:
        _check_target(conn)
        for ddl in _DDL + (_RECOVERY_DDL if details is not None else ()):
            conn.execute(ddl)
        conn.execute("INSERT INTO main.linear_stage_batch (id, schema_version, enrollment_id, workspace_id, team_id, "
                     "card_count, edge_count) VALUES (1, ?, ?, ?, ?, ?, ?)",
                     (SCHEMA_VERSION, enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id,
                      len(plan.entries), len(projection.latest)))
        for entry in plan.entries:
            title, description = exact[entry.issue_id]
            conn.execute("INSERT INTO main.linear_stage_cards (task_id, issue_id, origin, title, description, status, "
                         "assignee, execution_permitted) VALUES (?, ?, ?, ?, ?, ?, NULL, 0)",
                         (entry.task_id, entry.issue_id, entry.origin, title, description, STAGED_STATUS))
            if details is not None:
                conn.execute("INSERT INTO main.linear_stage_recovery (task_id, details) VALUES (?, ?)",
                             (entry.task_id, json.dumps(details[entry.issue_id], sort_keys=True)))
        for parent, child, kind, revision, present in projection.latest:
            conn.execute("INSERT INTO main.linear_stage_edges (parent_task_id, child_task_id, kind, revision, present) "
                         "VALUES (?, ?, ?, ?, ?)", (parent, child, kind, revision, int(present)))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return StageResult(cards=len(plan.entries), edges=len(projection.latest), active_edges=len(projection.active))


def stage_file(path, enrollment, issues, bindings, records, texts, *, details):
    """Create a private stage candidate. Never open an existing file, even if it is empty."""
    with open(path, "xb", opener=_private_file):
        pass
    with contextlib.closing(ssr.connect_tracked(path, tracking_path=path)) as conn:
        return stage_batch(conn, enrollment, issues, bindings, records, texts, details=details)


def _private_file(path, flags):
    import os

    return os.open(path, flags, 0o600)
