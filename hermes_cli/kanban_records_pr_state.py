"""Writer of ``pr_holds``, ``pr_changes`` and ``pr_links`` (ontology D1; ``records.holds``, ``changes``, ``links``). Stub: slice A4 fills it in.

Called by :mod:`hermes_cli.kanban_records` inside the kernel's transaction, only while the switch is not ``off``.
"""
from __future__ import annotations

import sqlite3
from typing import Optional


def on_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *,
             event_id: int, run_id: Optional[int]) -> None:
    """The event row is written; for a run's end the ``task_runs`` row is already closed, metadata included."""


def on_comment(conn: sqlite3.Connection, task_id: str, comment_id: int) -> None:
    """The comment row is stored; read author, body, run, session and grant from it."""


def setup_parser(sub) -> None:
    """Add this module's ``hermes kanban records`` verbs; each sets ``records_run``."""
