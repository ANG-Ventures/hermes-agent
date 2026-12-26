"""Typed card records: what every record slice shares (ontology D1, slice A1).

* :func:`write`: the one way a kernel write adds its record rows, under ``records.<name>``
  (:mod:`hermes_cli.record_switch`).
* :func:`read_everywhere` and the two errors: a read is complete or it raises, never an empty answer for a board that
  could not be read.
* ``hermes kanban records ...``: each record module adds its verbs in :func:`setup_parser`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import re
import sqlite3
import sys
from typing import Callable, Iterator, Optional, TypeVar

from hermes_cli import record_switch

_log = logging.getLogger(__name__)
T = TypeVar("T")


class RecordsUnreadable(RuntimeError):
    """A board could not be read (locked, corrupt, cannot be opened). Never reported as an empty answer."""


class RecordsAbsent(RecordsUnreadable):
    """The table does not exist on this board yet."""


# --- write --------------------------------------------------------------------------------------

def write(conn: sqlite3.Connection, name: str, fn: Callable[[], object]) -> None:
    """Run ``fn``, which writes rows of record ``name``, inside the caller's transaction. ``off``: nothing.
    ``shadow``: a failure rolls ``fn`` back, logs one line, and the board write stands. ``on``: it fails the write."""
    mode = record_switch.mode(name)
    if mode == "off":
        return
    if mode == "on":
        fn()
        return
    from hermes_cli import kanban_db as kb

    try:
        with kb.write_txn(conn, allow_nested=True):
            fn()
    except Exception as exc:
        if not conn.in_transaction:   # SQLite dropped the caller's transaction too: its write is gone, say so
            raise
        _log.warning("kanban records: %s failed in shadow, its rows are rolled back (%s: %s)",
                     name, type(exc).__name__, exc)


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")


def coverage_records(body: str) -> list[dict]:
    """The ``review_coverage:`` records of a comment: lines that start with it, outside a code block. A quoted or
    fenced record is somebody else's words."""
    from hermes_cli.kanban_db import _review_coverage_payload

    out, fence = [], ""
    for line in body.splitlines():
        m = _FENCE.match(line)
        if fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
            continue
        if m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
            continue
        payload = None if line.startswith(("    ", "\t")) else _review_coverage_payload(line)
        if payload is None:
            continue
        try:
            record = json.loads(payload)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def caller_proof(task_id: str) -> tuple[str, str, Optional[int]]:
    """``(who, proof, run id)`` of this process for a write about ``task_id`` (design note D1, section 3.3), worked out
    from the process, never from a label. The run id is set only for the card's own run."""
    from hermes_cli import kanban_identity as ident
    from hermes_cli.profiles import current_profile_name

    who = current_profile_name("user") or "user"
    run_id, _session = ident.safe_comment_provenance(task_id)
    worker = ident.worker_ancestor_profile()
    if worker or run_id is not None:
        return worker or who, "worker_run", run_id
    if ident.is_operator_label(who):
        return who, "operator" if ident.operator_label_proven(who) else "unverified", None
    return who, "machine", None


# --- read ---------------------------------------------------------------------------------------

@contextlib.contextmanager
def _reading(what) -> Iterator[None]:
    try:
        yield
    except RecordsUnreadable:
        raise
    except Exception as exc:
        raise RecordsUnreadable(f"kanban records: {what}: {type(exc).__name__}: {exc}") from exc


def _layout() -> list:
    """``(slug, path)`` of every board, plus a ``HERMES_KANBAN_DB`` pin no board owns. A board directory without a
    ``kanban.db`` holds no card (``board_of_task``'s rule); a missing default board is unreadable."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_board_registry import board_db_layout

    boards = board_db_layout()
    pin = kb.raw_db_pin()
    if pin and kb.pinned_board() == kb.PINNED_SLUG:
        boards.append((kb.PINNED_SLUG, kb.Path(pin).expanduser()))
    return [(slug, path) for slug, path in boards if slug == kb.DEFAULT_BOARD or path.exists()]


def read_everywhere(cls: type[T], table: str, tail: str, args: tuple) -> list[T]:
    """``cls`` rows (the table's columns plus ``board``) from every board. ``tail`` is the SQL after the table name."""
    from hermes_cli import kanban_db as kb

    out: list[T] = []
    with _reading("boards"):
        boards = _layout()
    for slug, path in boards:
        with _reading(path), contextlib.closing(kb.connect_readonly(path)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
                if conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone():
                    raise RecordsAbsent(f"kanban records: {path}: no table {table}")
                continue   # an abandoned board directory with no card has no record either
            cur = conn.execute(f"SELECT * FROM {table} {tail}", args)
            names = [c[0] for c in cur.description]
            out += [cls(**dict(zip(names, row)), board=slug) for row in cur]
    return out


# --- hermes kanban records ... ------------------------------------------------------------------

def setup_parser(p: argparse.ArgumentParser) -> None:
    from hermes_cli import kanban_records_prs

    kanban_records_prs.setup_parser(p.add_subparsers(dest="records_verb", required=True))


def nothing_to_do(args: argparse.Namespace) -> Optional[tuple[int, str]]:
    """``(exit code, why)`` when the verb writes nothing, so the CLI opens no board for it. Else None, with
    ``args.task_id`` set, from which the CLI finds the board."""
    if record_switch.mode(args.records_switch) == "off":
        return args.records_off_rc, f"records.{args.records_switch} is off: nothing written"
    return args.records_prepare(args) if hasattr(args, "records_prepare") else None


def cmd_records(args: argparse.Namespace) -> int:
    nothing = nothing_to_do(args)
    if nothing is None:
        return args.records_run(args)
    print(nothing[1], file=sys.stderr)
    return nothing[0]
