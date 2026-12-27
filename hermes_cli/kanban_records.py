"""Typed card records: what every record slice shares (ontology D1, slice A1).

* :func:`write`: the one way a kernel write adds its record rows, under ``records.<name>``
  (:mod:`hermes_cli.record_switch`).
* :func:`journal`: what a refused record must not leave in the recovery journal.
* :func:`read_everywhere` and the two errors: a read is complete or it raises, never an empty answer for a board that
  could not be read.
* ``hermes kanban records ...``: each record module adds its verbs in :func:`setup_parser`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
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

_SPARE_PAGES, _SPARE_BYTES = 4096, 64 << 20
_DAMAGED: set[Optional[str]] = set()   # board files in which this process found a damaged page


def leave_room(conn: sqlite3.Connection, path: Optional[str]) -> None:
    """Raise when the board file is near its page limit or its disk near full. Called with the record written and not
    yet committed: its rows, however large, never take the last pages from a later board write."""
    limit, used, free = (conn.execute(f"PRAGMA {p}").fetchone()[0]
                         for p in ("max_page_count", "page_count", "freelist_count"))
    if limit - used + free < _SPARE_PAGES or (
            path and shutil.disk_usage(os.path.dirname(path)).free < _SPARE_BYTES):
        raise sqlite3.OperationalError("the board file or its disk is almost full")


def failed(name: str, exc: BaseException) -> None:
    _log.warning("kanban records: %s failed in shadow, its rows are rolled back (%s: %s)", name, type(exc).__name__, exc)


def attempt(conn: sqlite3.Connection, name: str, fn: Callable[[Optional[str]], object],
            catch: type[BaseException] = Exception) -> None:
    """``fn(the board's file)``; whatever it raises is one log line. After a damaged page this process writes no more
    rows of any record to that file."""
    from hermes_cli.kanban_db_connect import _main_db_file

    path = _main_db_file(conn)
    if path in _DAMAGED:
        return
    try:
        fn(path)
    except catch as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_CORRUPT:
            _DAMAGED.add(path)
        failed(name, exc)


def write(conn: sqlite3.Connection, name: str, fn: Callable[[], object],
          needed: Optional[Callable[[], bool]] = None) -> None:
    """Run ``fn``, which writes rows of record ``name``. ``off``: nothing. ``on``: now, in the caller's transaction, and
    a failure fails the board write. ``shadow``: :func:`write_after`."""
    mode = record_switch.mode(name)
    if mode == "on":
        fn()
    elif mode == "shadow":
        write_after(conn, name, fn, needed)


def write_after(conn: sqlite3.Connection, name: str, fn: Callable[[], object],
                needed: Optional[Callable[[], bool]] = None) -> None:
    """Run ``fn`` in a transaction of its own once the caller's has committed, so that nothing it meets (a full file, a
    damaged page, an I/O error, its own bug) can take the board write with it: a failure rolls ``fn`` back and logs one
    line. A process that dies between the two commits leaves no row. ``needed``, called before the lock: is there
    anything to write."""
    from hermes_cli.kanban_db_connect import on_commit
    from hermes_cli.sqlite_util import write_txn

    def rows(path: Optional[str]) -> None:
        if needed is None or needed():
            with write_txn(conn):
                fn()
                leave_room(conn, path)
    on_commit(conn, lambda: attempt(conn, name, rows))


def prepare(name: str, fn: Callable[[], Optional[T]]) -> Optional[T]:
    """``fn()``: what a later :func:`write` needs and is too slow to work out under the write lock. None when ``name``
    is off, or when ``fn`` failed in shadow."""
    mode = record_switch.mode(name)
    if mode == "off":
        return None
    try:
        return fn()
    except Exception as exc:
        if mode == "on":
            raise
        failed(name, exc)
        return None


def journal(conn: sqlite3.Connection, line: Callable[[], object]) -> None:
    """Write a journal line now. The kanban journal is a file: a rollback does not take its lines back, and with a
    record switch ``on`` a refused record rolls a whole board write back. So then every line of a transaction, a nested
    verb's too, waits for the commit, in order; a rollback drops them."""
    from hermes_cli.kanban_db_connect import _POST_COMMIT, on_commit

    if id(conn) in _POST_COMMIT and "on" in record_switch.modes().values():
        on_commit(conn, line)
    else:
        line()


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


def caller_proof() -> tuple[str, str]:
    """``(who, proof)`` of this process (design note D1, section 3.3), worked out from the process, never from a label."""
    from hermes_cli import kanban_identity as ident
    from hermes_cli.profiles import current_profile_name

    who = current_profile_name("user") or "user"
    worker = ident.worker_ancestor_profile()
    if worker:
        return worker, "worker_run"
    if ident.is_operator_label(who):
        return who, "operator" if ident.operator_label_proven(who) else "unverified"
    return who, "machine"


def comment_proof(author: str, *, run_id: Optional[int], grant_id: Optional[str]) -> str:
    """The proof of a comment stored as ``author`` by this process. The label only ever lowers it: ``operator`` needs an
    operator label AND :func:`kanban_identity.operator_label_proven`."""
    from hermes_cli import kanban_identity as ident

    if grant_id:
        return "grant"
    if run_id is not None or ident.worker_ancestor_profile():
        return "worker_run"
    if author.startswith(ident.UNVERIFIED_AUTHOR_PREFIX):
        return "unverified"
    if not ident.is_operator_label(author):
        return "machine"
    return "operator" if ident.operator_label_proven(author) else "unverified"


def own_run(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """The card's current run, when this process runs under the worker the dispatcher stamped on it; else None. The
    ``HERMES_KANBAN_*`` environment proves nothing: any process can set it. Call it under the write lock."""
    from hermes_cli.kanban_db_dispatch import _fingerprints_agree, _process_fingerprint
    from hermes_cli.kanban_identity import _ancestry

    row = conn.execute("SELECT r.id, r.worker_pid, r.worker_started_at FROM tasks t JOIN task_runs r "
                       "ON r.id = t.current_run_id AND r.task_id = t.id WHERE t.id = ? AND r.ended_at IS NULL",
                       (task_id,)).fetchone()
    if row is None or row[1] not in _ancestry() or "|" not in str(row[2]):
        return None
    return int(row[0]) if _fingerprints_agree(str(row[2]), _process_fingerprint(row[1])) else None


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
