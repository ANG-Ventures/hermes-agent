"""Normalized record snapshot of a kanban board, and a lossless comparison of two.

Test oracle for blank-cache recovery: a board rebuilt from some other store must
hold the same RECORDS as the board it came from. This module reads a board's
SQLite tables (the real ``kanban_db`` schema) into a deterministic snapshot and
compares two snapshots record by record. It knows nothing about any other storage
format, encodes nothing and restores nothing; it only says whether two boards
hold the same records, and which ones differ.

A snapshot holds four record classes, keyed by a stable id:

* ``cards``        -- ``tasks`` rows by card id
* ``comments``     -- ``task_comments`` rows by comment id
* ``links``        -- ``task_links`` rows by ``parent->child`` (directed; the kind is a field)
* ``attachments``  -- ``task_attachments`` rows by attachment id, portable metadata only

Every column of those tables is classified (see ``COLUMN_CLASSES``):

* ``record``          -- in the snapshot and compared exactly;
* ``execution``       -- run, claim and worker state a recovery regenerates; never compared;
* ``machine``         -- host-local (the attachment blob path); never compared;
* ``not_covered``     -- card configuration outside this oracle's record contract; listed
                         so the decision is visible, never compared.

A column the schema has and this module does not classify fails
``unclassified_columns`` (and the test that calls it), so a new column forces a
decision instead of silently dropping out of the comparison.

Discrepancy output names the record class, key and field, never the value of a
text field: text is reported by length and a sha256 prefix.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, NamedTuple

SNAPSHOT_SCHEMA = "kanban-record-snapshot/1"

# table -> record class name, key columns
RECORD_TABLES = {
    "cards": ("tasks", ("id",)),
    "comments": ("task_comments", ("id",)),
    "links": ("task_links", ("parent_id", "child_id")),
    "attachments": ("task_attachments", ("id",)),
}

COLUMN_CLASSES: dict[str, dict[str, tuple[str, ...]]] = {
    "tasks": {
        "record": ("id", "title", "body", "assignee", "status", "priority",
                   "created_by", "created_at"),
        "execution": ("started_at", "completed_at", "claim_lock", "claim_expires",
                      "consecutive_failures", "worker_pid", "worker_started_at",
                      "last_failure_error", "last_heartbeat_at", "current_run_id",
                      "next_eligible_at", "block_recurrences", "origin_host"),
        "machine": ("workspace_path",),
        "not_covered": ("workspace_kind", "branch_name", "project_id", "tenant", "result",
                        "idempotency_key", "max_runtime_seconds", "workflow_template_id",
                        "current_step_key", "skills", "model_override", "provider_override",
                        "reasoning_effort", "brain", "pin_sub_reason", "pin_sub_fallback",
                        "max_retries", "goal_mode", "goal_max_turns", "session_id",
                        "block_kind", "no_worker", "workspace_of", "boomerang_wake",
                        "artifact_pointer", "asap", "completion_contract", "signature"),
    },
    "task_comments": {
        "record": ("id", "task_id", "author", "body", "created_at"),
        "execution": ("run_id", "session_ref", "grant_id", "cron_job",
                      "cron_execution_id", "cron_receipt_sha256"),
    },
    "task_links": {
        "record": ("parent_id", "child_id", "kind"),
    },
    "task_attachments": {
        "record": ("id", "task_id", "filename", "content_type", "size",
                   "uploaded_by", "created_at"),
        "machine": ("stored_path",),
    },
}

# Closed-vocabulary fields whose value is shown verbatim in a discrepancy.
ENUM_FIELDS = frozenset({"status", "kind"})


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def unclassified_columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Columns present in the live schema and absent from ``COLUMN_CLASSES`` (or the reverse)."""
    out: dict[str, list[str]] = {}
    for table, classes in COLUMN_CLASSES.items():
        actual = set(_table_columns(conn, table))
        known = {c for cols in classes.values() for c in cols}
        diff = sorted(actual ^ known)
        if diff:
            out[table] = diff
    return out


def _record_key(row: dict[str, Any], key_cols: tuple[str, ...]) -> str:
    return "->".join(str(row[c]) for c in key_cols)


def snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read the record columns of every record table into a normalized snapshot."""
    snap: dict[str, Any] = {"schema": SNAPSHOT_SCHEMA}
    for cls, (table, key_cols) in RECORD_TABLES.items():
        cols = COLUMN_CLASSES[table]["record"]
        rows = conn.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
        records: dict[str, dict[str, Any]] = {}
        for row in rows:
            rec = dict(zip(cols, tuple(row)))
            key = _record_key(rec, key_cols)
            if key in records:
                raise ValueError(f"duplicate {cls} key {key}")
            records[key] = {c: rec[c] for c in cols if c not in key_cols}
        snap[cls] = dict(sorted(records.items()))
    return snap


def canonical_bytes(snap: dict[str, Any]) -> bytes:
    """Deterministic UTF-8 JSON of a snapshot (sorted keys, no ASCII escaping)."""
    return json.dumps(snap, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


class Discrepancy(NamedTuple):
    verdict: str          # missing | changed | extra
    record_class: str     # cards | comments | links | attachments
    key: str
    field: str | None     # the changed field, None for missing/extra
    detail: str           # value shape only, never a text payload


def _shape(field: str, value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        if field in ENUM_FIELDS:
            return value
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"str len={len(value)} sha256={digest}"
    return f"{type(value).__name__} {value!r}"


def compare(expected: dict[str, Any], actual: dict[str, Any]) -> list[Discrepancy]:
    """Every record that is missing from, changed in, or extra in ``actual``."""
    for snap in (expected, actual):
        if snap.get("schema") != SNAPSHOT_SCHEMA:
            raise ValueError(f"not a {SNAPSHOT_SCHEMA} snapshot")
    out: list[Discrepancy] = []
    for cls in RECORD_TABLES:
        exp, act = expected[cls], actual[cls]
        for key in sorted(exp.keys() - act.keys()):
            out.append(Discrepancy("missing", cls, key, None, ""))
        for key in sorted(act.keys() - exp.keys()):
            out.append(Discrepancy("extra", cls, key, None, ""))
        for key in sorted(exp.keys() & act.keys()):
            e, a = exp[key], act[key]
            for field in sorted(e.keys() | a.keys()):
                ev, av = e.get(field), a.get(field)
                if ev != av or type(ev) is not type(av):
                    out.append(Discrepancy("changed", cls, key, field,
                                           f"{_shape(field, ev)} -> {_shape(field, av)}"))
    return out


def format_report(discrepancies: list[Discrepancy]) -> str:
    """One line per discrepancy; no text payloads."""
    if not discrepancies:
        return "records identical"
    lines = [f"{len(discrepancies)} record discrepancies"]
    for d in discrepancies:
        where = f"{d.record_class}[{d.key}]" + (f".{d.field}" if d.field else "")
        lines.append(f"{d.verdict} {where}" + (f": {d.detail}" if d.detail else ""))
    return "\n".join(lines)
