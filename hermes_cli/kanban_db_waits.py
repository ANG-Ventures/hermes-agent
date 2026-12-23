"""What a card waits for, who must act and what releases it: ``task_waits`` (ontology D2; ``records.waits``).

One open row per thing waited for; a card is released when none is open. While the switch is not ``off``, a SQL
trigger (:func:`hermes_cli.kanban_lifecycle_guards.sync_wait_triggers`) opens an ``unknown`` wait for a card that
enters ``blocked`` or ``scheduled`` with none, whoever wrote the status. Skeleton: the row functions work;
:func:`on_event`, which turns kernel events into typed waits, is slice W1.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable, Optional

from hermes_cli import record_switch
from hermes_cli.kanban_records_schema import read

SCOPES = ("park", "review", "spawn")
STATES = ("open", "satisfied", "released", "withdrawn")
RELEASE_BY = ("auto", "operator", "opener")
KINDS = ("start_hold", "card_done", "pr_merged", "pr_deployed", "host_up", "episode_closed", "router_health", "event",
         "obligation_resolved", "placement_rule_cleared", "job", "time", "ruling", "person_step", "external",
         "capability", "breaker", "host_load", "pause", "verdict", "checks", "land", "live_evidence",
         "cooldown", "overlap", "pr_owner", "unknown")

_NO_TARGET = frozenset({"start_hold", "time", "host_load", "unknown"})
_PR_TARGET = frozenset({"pr_merged", "pr_deployed", "verdict", "checks", "land", "live_evidence"})
_ONLY_SCOPE = {**dict.fromkeys(("verdict", "checks", "land", "live_evidence"), "review"),
               **dict.fromkeys(("cooldown", "overlap", "pr_owner"), "spawn")}
_PR_RE = re.compile(r"[\w.-]+/[\w.-]+#[1-9][0-9]*")


@dataclass(frozen=True)
class Wait:
    id: int
    task_id: str
    scope: str
    kind: str
    target: Optional[str]
    on_actor: Optional[str]
    release_by: str
    due_at: Optional[int]
    resume_status: Optional[str]
    reason: Optional[str]
    source: str
    opened_event_id: Optional[int]
    opened_run_id: Optional[int]
    opened_by: Optional[str]
    opened_at: int
    obligation_id: Optional[str]
    state: str
    closed_at: Optional[int]
    closed_by: Optional[str]
    evidence: Optional[str]


class WaitRefused(ValueError):
    """Unknown kind, scope or releaser, or a target that does not fit its kind. Nothing was written."""


def mode() -> str:
    return record_switch.mode("waits")


def _target(kind: str, target: Optional[str]) -> Optional[str]:
    if kind not in KINDS:
        raise WaitRefused(f"unknown wait kind {kind!r}; one of {', '.join(KINDS)}")
    target = (target or "").strip() or None
    if kind in _NO_TARGET:
        if target:
            raise WaitRefused(f"wait kind {kind!r} takes no target (got {target!r})")
    elif target is None:
        raise WaitRefused(f"wait kind {kind!r} needs a target")
    elif kind in _PR_TARGET:
        if not _PR_RE.fullmatch(target):
            raise WaitRefused(f"wait kind {kind!r} needs owner/repo#n (got {target!r})")
        target = target.lower()
    return target


def parse_spec(spec: str) -> tuple[str, Optional[str]]:
    """``"pr_merged:o/r#1"`` -> ``("pr_merged", "o/r#1")``. A ``time`` wait is not a spec: it is a due date."""
    kind, _, target = str(spec or "").strip().partition(":")
    if kind == "time":
        raise WaitRefused("a time wait is given as a wake time (until / wake_at), not as a spec")
    return kind, _target(kind, target)


def specs(waits: Iterable[str]) -> dict:
    """``waits=`` of ``block_task`` / ``schedule_task`` as the event payload key the hook reads; ``{}`` for none."""
    out = [list(parse_spec(w)) for w in waits]
    return {"waits": out} if out else {}


def open_wait(conn: sqlite3.Connection, task_id: str, *, scope: str, kind: str, target: Optional[str] = None,
              on_actor: Optional[str] = None, release_by: str = "auto", due_at: Optional[int] = None,
              resume_status: Optional[str] = None, reason: Optional[str] = None, source: str = "declared",
              event_id: Optional[int] = None, run_id: Optional[int] = None) -> int:
    target = _target(kind, target)
    if scope not in SCOPES or release_by not in RELEASE_BY:
        raise WaitRefused(f"unknown scope {scope!r} or release_by {release_by!r}")
    if _ONLY_SCOPE.get(kind, scope) != scope:
        raise WaitRefused(f"wait kind {kind!r} belongs to scope {_ONLY_SCOPE[kind]!r}, not {scope!r}")
    if kind == "time" and due_at is None:
        raise WaitRefused("wait kind 'time' needs due_at")
    cur = conn.execute(
        "INSERT INTO task_waits (task_id, scope, kind, target, on_actor, release_by, due_at, resume_status, reason, "
        "source, opened_event_id, opened_run_id, opened_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, scope, kind, target, on_actor, release_by, due_at, resume_status, reason, source, event_id, run_id,
         int(time.time())))
    return int(cur.lastrowid or 0)


def close_waits(conn: sqlite3.Connection, task_id: str, *, state: str, closed_by: Optional[str] = None,
                evidence: Optional[str] = None, ids: Optional[Iterable[int]] = None, scope: Optional[str] = None,
                kind: Optional[str] = None) -> int:
    """Close the card's open waits that match every given filter; returns how many."""
    if state not in STATES[1:]:
        raise WaitRefused(f"a wait closes as one of {', '.join(STATES[1:])} (got {state!r})")
    where, args = _filters(task_id=task_id, scope=scope, kind=kind)
    if ids is not None:
        ids = list(ids)
        where += f" AND id IN ({', '.join('?' * len(ids))})"
        args += ids
    return conn.execute(f"UPDATE task_waits SET state = ?, closed_at = ?, closed_by = ?, evidence = ? {where}",
                        (state, int(time.time()), closed_by, evidence, *args)).rowcount


def _filters(**given) -> tuple[str, list]:
    given = {k: v for k, v in given.items() if v is not None}
    return "WHERE state = 'open'" + "".join(f" AND {k} = ?" for k in given), list(given.values())


def open_waits(conn: sqlite3.Connection, task_id: str, *, scope: Optional[str] = None) -> tuple[Wait, ...]:
    """Oldest first. ``()`` means none is open; a table that cannot be read raises ``RecordsUnreadable``."""
    where, args = _filters(task_id=task_id, scope=scope)
    return tuple(read(conn, Wait, "task_waits", where + " ORDER BY id", tuple(args)))


def find_open(conn: sqlite3.Connection, *, kind: Optional[str] = None,
              scope: Optional[str] = None) -> tuple[Wait, ...]:
    where, args = _filters(kind=kind, scope=scope)
    return tuple(read(conn, Wait, "task_waits", where + " ORDER BY id", tuple(args)))


def card_turn(conn: sqlite3.Connection, task_id: str) -> Optional[Wait]:
    """Whose turn a card in review is: its oldest open review wait."""
    waits = open_waits(conn, task_id, scope="review")
    return waits[0] if waits else None


def on_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *,
             event_id: int, run_id: Optional[int]) -> None:
    """Stub (slice W1). Declared waits arrive as ``payload["waits"]``: ``[[kind, target], ...]``."""
