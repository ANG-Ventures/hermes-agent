"""What kind of work a card is, which repos and files, where it may run: ``task_attrs`` (ontology D2;
``records.attrs``).

One row per value. Skeleton: the row functions work; the body parser and its hook, and the per-name value
validators, are slice P1.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable, Optional

from hermes_cli.kanban_records_schema import read

NAMES = ("repo", "work_kind", "scope_path", "no_pr", "keep_alive", "publish_ok", "factory_fallback",
         "capability_gap", "requires", "host", "reach")
SOURCES = ("flag", "body", "inherited", "skill", "reroute", "operator", "backfill")
STRENGTHS = ("hard", "soft")


@dataclass(frozen=True)
class Attr:
    name: str
    value: str
    strength: str
    source: str
    reason: Optional[str]
    set_by: Optional[str]
    set_at: int


@dataclass(frozen=True)
class Requirements:
    hard: tuple[str, ...]
    soft: tuple[str, ...]
    host: Optional[str]
    reach: tuple[str, ...]
    none_declared: bool


class AttrRefused(ValueError):
    """Unknown name, source or strength, or an empty value. Nothing was written."""


def _check(name: str, value: str) -> str:
    if name not in NAMES:
        raise AttrRefused(f"unknown card attribute {name!r}; one of {', '.join(NAMES)}")
    value = str(value or "").strip()
    if not value:
        raise AttrRefused(f"card attribute {name!r} needs a value")
    return value


def specs(attrs: Iterable[tuple[str, str]]) -> dict:
    """``attrs=`` of ``create_task`` as the ``created`` payload key the hook reads; ``{}`` for none."""
    out = [[name, _check(name, value)] for name, value in attrs]
    return {"attrs": out} if out else {}


def attrs_from_body(body: Optional[str]) -> tuple[Attr, ...]:
    """The only body parser; pure. Slice P1: until then it refuses, an empty answer would read as "declares nothing"."""
    raise NotImplementedError("the card body parser is slice P1")


def read_attrs(conn: sqlite3.Connection, task_id: str, *names: str) -> tuple[Attr, ...]:
    """Live rows, oldest first; ``()`` means none. A table that cannot be read raises ``RecordsUnreadable``."""
    tail = "WHERE task_id = ? AND removed_at IS NULL"
    if names:
        tail += f" AND name IN ({', '.join('?' * len(names))})"
    return tuple(read(conn, Attr, "task_attrs", tail + " ORDER BY id", (task_id, *names)))


def requirements(conn: sqlite3.Connection, task_id: str) -> Requirements:
    rows = read_attrs(conn, task_id, "requires", "host", "reach")
    need = [a for a in rows if a.name == "requires" and a.value != "none"]
    hosts = [a.value for a in rows if a.name == "host"]
    return Requirements(
        hard=tuple(a.value for a in need if a.strength == "hard"),
        soft=tuple(a.value for a in need if a.strength == "soft"),
        host=hosts[-1] if hosts else None,
        reach=tuple(a.value for a in rows if a.name == "reach"),
        none_declared=any(a.name == "requires" and a.value == "none" for a in rows))


def set_attr(conn: sqlite3.Connection, task_id: str, name: str, value: str, *, source: str,
             strength: str = "hard", reason: Optional[str] = None) -> None:
    value = _check(name, value)
    if source not in SOURCES or strength not in STRENGTHS:
        raise AttrRefused(f"unknown source {source!r} or strength {strength!r}")
    conn.execute(
        "INSERT INTO task_attrs (task_id, name, value, strength, source, reason, set_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (task_id, name, value) WHERE removed_at IS NULL DO UPDATE SET strength = excluded.strength, "
        "source = excluded.source, reason = excluded.reason, set_at = excluded.set_at",
        (task_id, name, value, strength, source, reason, int(time.time())))


def remove_attr(conn: sqlite3.Connection, task_id: str, name: str, value: Optional[str] = None) -> int:
    sql, args = "UPDATE task_attrs SET removed_at = ? WHERE task_id = ? AND name = ? AND removed_at IS NULL", []
    if value is not None:
        sql, args = sql + " AND value = ?", [value]
    return conn.execute(sql, (int(time.time()), task_id, name, *args)).rowcount


def sync_body(conn: sqlite3.Connection, task_id: str, body: Optional[str]) -> None:
    """Stub (slice P1): replace the card's rows with source ``body`` only."""


def on_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *,
             event_id: int, run_id: Optional[int]) -> None:
    """Stub (slice P1). Declared attributes arrive on ``created`` as ``payload["attrs"]``: ``[[name, value], ...]``."""
