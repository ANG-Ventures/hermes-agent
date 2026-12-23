"""Who wrote this, person or machine, and was it proven (ontology D2; ``records.actors``).

Skeleton: :func:`resolve` answers from the built-in list that also serves an unreadable registry; the registry
(``config/actors.json``, slice C1) and the comment stamp are slice C2.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional

KINDS = ("person", "operator_agent", "worker", "automation", "external", "unknown")
PROOFS = ("token", "gateway", "run", "cron", "grant", "none")


@dataclass(frozen=True)
class Actor:
    id: str
    kind: str
    operator: bool
    spawnable: bool
    assignee_label: Optional[str]


_BUILTIN = {
    "ace": Actor("ace", "person", True, False, None),
    "apollo": Actor("apollo", "operator_agent", True, False, "human:apollo"),
    "aegis": Actor("aegis", "operator_agent", True, False, None),
}


def resolve(label: Optional[str]) -> Actor:
    """Never raises. An id says who the label claims to be; only a proof grants authority (:func:`may_rule`)."""
    name = str(label or "").strip()
    return _BUILTIN.get(name) or Actor(name or "unknown", "unknown", False, False, None)


def may_rule(actor: Actor, proof: str) -> bool:
    return actor.operator and proof in ("token", "gateway", "grant")


def stamp_comment(conn: sqlite3.Connection, comment_id: int, *, author: str, run_id: Optional[int],
                  session_ref: Optional[str], grant_id: Optional[str], cron_job: Optional[str], proof: str) -> None:
    """Stub (slice C2): set ``task_comments.actor_id``, ``actor_kind``, ``actor_proof`` and ``via_child``."""


def on_comment(conn: sqlite3.Connection, task_id: str, comment_id: int) -> None:
    """Stub (slice C2): derive the proof of the running writer, then :func:`stamp_comment`."""
