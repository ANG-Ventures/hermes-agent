"""The kernel hooks of the typed card records (ontology D1, D2): which writer module sees which board write.

The kernel calls :func:`on_event`, :func:`on_comment` and :func:`on_body` inside the transaction of the write that
caused them, and :func:`before_write` at the start of every kernel transaction. A writer module is named here and
imported when its switch is not ``off``, so a slice adds its module without editing ``kanban_db.py``.

======== ==================================================== =======================================
switch   writer fails                                         writer module not in this build
======== ==================================================== =======================================
off      not called                                           not looked up
shadow   logged, its rows rolled back, the board write stands  logged once per process
on       the board write fails                                the board write fails
======== ==================================================== =======================================
"""
from __future__ import annotations

import logging
import sqlite3
from importlib import import_module
from typing import Callable, Optional

from hermes_cli import record_switch

_log = logging.getLogger(__name__)

# (switches, module). Order: D1, then D2, so a D2 writer can read the PR and review rows of the same write.
_WRITERS = (
    (("prs",), "kanban_records_prs"),
    (("reviews",), "kanban_records_reviews"),
    (("decisions",), "kanban_records_decisions"),
    (("holds", "changes", "links"), "kanban_records_pr_state"),
    (("close",), "kanban_records_close"),
    (("waits",), "kanban_db_waits"),
    (("attrs",), "kanban_db_attrs"),
    (("landing",), "kanban_card_state"),
)
_COMMENT_WRITERS = _WRITERS[:5] + ((("actors",), "kanban_actors"),)
_BODY_WRITERS = ((("attrs",), "kanban_db_attrs"),)
_absent: set[str] = set()


class WriterAbsent(RuntimeError):
    """A record switch is ``on`` and this build has no module that writes the record."""


def _load(module: str, strict: bool):
    name = f"hermes_cli.{module}"
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise   # the writer is here; something it imports is not
        if strict:
            raise WriterAbsent(f"a record switch is on but this build has no {name}; set it to off or shadow") from exc
    if module not in _absent:
        _absent.add(module)
        _log.error("kanban records: a switch is shadow but this build has no %s; nothing is written", name)
    return None


def _modes(conn: sqlite3.Connection):
    """The switches, read once per transaction: its triggers and its writers all follow the same modes."""
    from hermes_cli.kanban_db_connect import txn_memo

    return txn_memo(conn, "record_modes", record_switch.modes)


def _run(conn: sqlite3.Connection, writers, call: Callable) -> None:
    modes = _modes(conn)
    for switches, module in writers:
        have = {modes[s] for s in switches}
        if have == {"off"}:
            continue
        strict = "on" in have

        def write() -> None:
            writer = _load(module, strict)
            if writer is not None:
                call(writer)
        _guarded(conn, module, strict, write)


def _guarded(conn: sqlite3.Connection, what: str, strict: bool, fn: Callable[[], None]) -> None:
    if strict:
        fn()
        return
    conn.execute("SAVEPOINT kanban_record_writer")
    try:
        fn()
    except Exception:
        _log.exception("kanban records: %s failed in shadow; its rows are rolled back, the board write stands", what)
        conn.execute("ROLLBACK TO kanban_record_writer")
    conn.execute("RELEASE kanban_record_writer")


def before_write(conn: sqlite3.Connection) -> None:
    """First thing in every ``write_txn``: the wait triggers follow ``records.waits`` BEFORE the status write they
    must see (or, switched off, must not see)."""
    from hermes_cli.kanban_lifecycle_guards import apply_wait_triggers, wait_trigger_changes

    mode = _modes(conn)["waits"]
    changes = wait_trigger_changes(conn, mode != "off")
    if changes:
        _guarded(conn, "wait triggers", mode == "on", lambda: apply_wait_triggers(conn, changes))


def on_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *,
             event_id: int, run_id: Optional[int]) -> None:
    """After every ``task_events`` row the kernel writes: status changes, handback, review, assignment."""
    _run(conn, _WRITERS, lambda m: m.on_event(conn, task_id, kind, payload, event_id=event_id, run_id=run_id))


def on_comment(conn: sqlite3.Connection, task_id: str, comment_id: int) -> None:
    """After every ``task_comments`` row the kernel writes, a comment imported from Linear included."""
    _run(conn, _COMMENT_WRITERS, lambda m: m.on_comment(conn, task_id, comment_id))


def on_body(conn: sqlite3.Connection, task_id: str, body: Optional[str]) -> None:
    """After a card's body is created or edited."""
    _run(conn, _BODY_WRITERS, lambda m: m.sync_body(conn, task_id, body))
