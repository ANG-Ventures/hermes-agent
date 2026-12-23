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

Discrepancy output names the record class, key and field, never a stored string:
text is reported by length and a sha256 prefix, an enum value only when it is in
the schema's own vocabulary, a key only when it has the shape kanban_db mints for
that class, and a field name only when it is a record column.

Text is read as raw bytes and decoded strictly, whatever ``text_factory`` the
connection carries: a normal ``kanban_db`` connection decodes invalid UTF-8 to
U+FFFD, which would make a corrupt cell equal to a real U+FFFD. Invalid UTF-8 and
BLOB cells in a record column raise ``ValueError`` instead.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any, NamedTuple

from hermes_cli import kanban_db as _kb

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
                        "artifact_pointer", "asap", "completion_contract", "signature",
                        # typed card records (t_f9dcfae5): written by hooks, no reader yet
                        "close_kind", "assignee_actor", "creator_actor", "home_kind",
                        "home_conversation_id", "home_actor_id", "creator_session_id",
                        "creator_class", "card_kind"),
    },
    "task_comments": {
        "record": ("id", "task_id", "author", "body", "created_at"),
        "execution": ("run_id", "session_ref", "grant_id", "cron_job",
                      "cron_execution_id", "cron_receipt_sha256",
                      "actor_id", "actor_kind", "actor_proof", "via_child"),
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

# Closed vocabularies: a value in one is shown verbatim in a discrepancy, any other
# value of that field is hashed like free text.
ENUM_VALUES: dict[tuple[str, str], frozenset[str]] = {
    ("cards", "status"): frozenset(_kb.VALID_STATUSES),
    ("links", "kind"): frozenset(_kb.VALID_LINK_KINDS),
}
# Key shapes shown verbatim in a report: the shape kanban_db itself mints for that
# class (card ids ``t_`` + 8 hex, integer row ids). Any other key, however id-like,
# is hashed: a key is stored data too.
_CARD_ID = r"t_[0-9a-f]{8}"
_KEY_SHAPES: dict[str, re.Pattern[str]] = {
    "cards": re.compile(_CARD_ID),
    "comments": re.compile(r"[1-9][0-9]{0,18}"),
    "links": re.compile(_CARD_ID + "->" + _CARD_ID),
    "attachments": re.compile(r"[1-9][0-9]{0,18}"),
}
_VALUE_TYPES = (type(None), int, float, str)
_ABSENT = object()  # a field one record has and the other lacks; never equal to null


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


def _strict_row(table: str, cols: tuple[str, ...], row: tuple) -> dict[str, Any]:
    """Pair ``(value, typeof)`` cells; decode TEXT strictly, refuse BLOB."""
    rec: dict[str, Any] = {}
    for i, col in enumerate(cols):
        value, storage = row[2 * i], row[2 * i + 1]  # typeof() is TEXT too: read as bytes
        if storage == b"blob":
            raise ValueError(f"BLOB cell in record column {table}.{col}")
        if storage == b"text":
            try:
                value = bytes(value).decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"invalid UTF-8 in record column {table}.{col}") from None
        rec[col] = value
    return rec


def snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read the record columns of every record table into a normalized snapshot.

    The connection's ``text_factory`` is swapped to ``bytes`` for the read and
    restored on every exit path, so the caller's connection is left as it was.
    """
    snap: dict[str, Any] = {"schema": SNAPSHOT_SCHEMA}
    saved = conn.text_factory
    conn.text_factory = bytes
    try:
        for cls, (table, key_cols) in RECORD_TABLES.items():
            snap[cls] = _read_class(conn, cls, table, key_cols)
    finally:
        conn.text_factory = saved
    return snap


def _read_class(conn: sqlite3.Connection, cls: str, table: str,
                key_cols: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    cols = COLUMN_CLASSES[table]["record"]
    select = ", ".join(f"{c}, typeof({c})" for c in cols)
    records: dict[str, dict[str, Any]] = {}
    for row in conn.execute(f"SELECT {select} FROM {table}").fetchall():
        rec = _strict_row(table, cols, tuple(row))
        key = _record_key(rec, key_cols)
        if key in records:
            raise ValueError(f"duplicate {cls} key {_safe_key(cls, key)}")
        records[key] = {c: rec[c] for c in cols if c not in key_cols}
    return dict(sorted(records.items()))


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


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _safe_key(cls: str, key: str) -> str:
    shape = _KEY_SHAPES.get(cls)
    return key if shape and shape.fullmatch(key) else f"key sha256={_digest(key)}"


def _safe_field(cls: str, field: str) -> str:
    table = RECORD_TABLES[cls][0] if cls in RECORD_TABLES else None
    known = COLUMN_CLASSES[table]["record"] if table else ()
    return field if field in known else f"field sha256={_digest(field)}"


def _shape(cls: str, field: str, value: Any) -> str:
    if value is _ABSENT:
        return "absent"
    if value is None:
        return "null"
    if isinstance(value, str):
        if value in ENUM_VALUES.get((cls, field), ()):
            return value
        return f"str len={len(value)} sha256={_digest(value)}"
    return f"{type(value).__name__} {value!r}"  # int / float only (checked in compare)


def _check_types(cls: str, record: dict[str, Any]) -> None:
    for field, value in record.items():
        if isinstance(value, bool) or not isinstance(value, _VALUE_TYPES):
            raise ValueError(f"unexpected {type(value).__name__} in {cls} field "
                             f"{_safe_field(cls, str(field))}")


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
            _check_types(cls, e)
            _check_types(cls, a)
            for field in sorted(e.keys() | a.keys()):
                ev, av = e.get(field, _ABSENT), a.get(field, _ABSENT)
                if ev is _ABSENT or av is _ABSENT or ev != av or type(ev) is not type(av):
                    out.append(Discrepancy("changed", cls, key, field,
                                           f"{_shape(cls, field, ev)} -> {_shape(cls, field, av)}"))
    return out


def format_report(discrepancies: list[Discrepancy]) -> str:
    """One line per discrepancy; no text payloads."""
    if not discrepancies:
        return "records identical"
    lines = [f"{len(discrepancies)} record discrepancies"]
    for d in discrepancies:
        where = (f"{d.record_class}[{_safe_key(d.record_class, d.key)}]"
                 + (f".{_safe_field(d.record_class, d.field)}" if d.field else ""))
        lines.append(f"{d.verdict} {where}" + (f": {d.detail}" if d.detail else ""))
    return "\n".join(lines)
