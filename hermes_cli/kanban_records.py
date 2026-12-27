"""Typed card records: what every record slice shares (ontology D1, slice A1).

* :func:`write`: the one way a kernel write adds its record rows, under ``records.<name>``
  (:mod:`hermes_cli.record_switch`).
* :func:`journal_at_commit`: what a refused record must not leave in the recovery journal.
* :func:`read_everywhere` and the two errors: a read is complete or it raises, never an empty answer for a board that
  could not be read.
* ``hermes kanban records ...``: each record module adds its verbs in :func:`setup_parser`.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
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
_SHADOW_WAIT_MS = 2000
_DAMAGED: set[Optional[str]] = set()   # board files in which this process found a damaged page


def _leave_room(conn: sqlite3.Connection, path: Optional[str], before: int = 0) -> None:
    """Raise when the board file is near its page limit or its disk near full: a shadow row must not take the space the
    next board write needs. ``before``: the file's pages when the open transaction began."""
    limit, used, free, size = (conn.execute(f"PRAGMA {p}").fetchone()[0]
                               for p in ("max_page_count", "page_count", "freelist_count", "page_size"))
    grown = max(used - before, 0) * size if before else 0
    if limit - used + free < _SPARE_PAGES or (
            path and shutil.disk_usage(os.path.dirname(path)).free < _SPARE_BYTES + grown):
        raise sqlite3.OperationalError("the board file or its disk is almost full")


def _failed(name: str, exc: BaseException) -> None:
    _log.warning("kanban records: %s failed in shadow, its rows are rolled back (%s: %s)", name, type(exc).__name__, exc)


def _shadow(conn: sqlite3.Connection, name: str, fn: Callable[[], object]) -> None:
    """``fn`` in a transaction of its own, after the board's has committed: nothing that goes wrong here (a full file, a
    damaged page, an I/O error, a bug) can reach the board write. It waits two seconds for the lock, no more."""
    from hermes_cli.kanban_db_connect import _main_db_file

    path = _main_db_file(conn)
    if path in _DAMAGED:
        return
    wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute(f"PRAGMA busy_timeout = {_SHADOW_WAIT_MS}")
        conn.execute("BEGIN IMMEDIATE")
        before = conn.execute("PRAGMA page_count").fetchone()[0]
        _leave_room(conn, path)
        fn()
        _leave_room(conn, path, before)
        conn.execute("COMMIT")
    except Exception as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_CORRUPT:
            _DAMAGED.add(path)
        _failed(name, exc)
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.execute(f"PRAGMA busy_timeout = {wait}")


def write(conn: sqlite3.Connection, name: str, fn: Callable[[], object]) -> None:
    """Run ``fn``, which writes rows of record ``name``; call it inside the board write's ``write_txn``. ``off``: nothing.
    ``shadow``: once that transaction has committed, in one of its own (:func:`_shadow`); a failure logs one line.
    ``on``: now, in the caller's transaction, and a failure fails the board write.

    So in ``shadow`` another process may write the card between the two: ``fn`` must not take the state it finds for
    the state its caller left."""
    mode = record_switch.mode(name)
    if mode == "off":
        return
    if mode == "on":
        fn()
        return
    from hermes_cli.kanban_db_connect import on_commit

    on_commit(conn, lambda: _shadow(conn, name, fn))


def write_in_statement(conn: sqlite3.Connection, name: str, table: str, sql: str, args: tuple) -> None:
    """One record statement while a statement of the caller runs outside ``write_txn``, where nothing runs after the
    commit. The reads come first: they find a damaged page or a full file without harm to the caller's statement."""
    from hermes_cli.kanban_db_connect import _main_db_file

    path = _main_db_file(conn)
    if path in _DAMAGED:
        return
    try:
        _leave_room(conn, path)
        conn.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 1").fetchall()
        conn.execute(sql, args)
    except Exception as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_CORRUPT:
            _DAMAGED.add(path)
        _failed(name, exc)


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
        _failed(name, exc)
        return None


# The kanban journal is a file: a rollback does not take its lines back. In ``on`` a refused record rolls back a whole
# board write, so a verb that journals before its record holds its lines until the commit.
_AT_COMMIT: contextvars.ContextVar[bool] = contextvars.ContextVar("kanban_journal_at_commit", default=False)


@contextlib.contextmanager
def journal_at_commit(conn: sqlite3.Connection) -> Iterator[None]:
    """Put it around a verb's ``write_txn``. Changes nothing unless a record switch is ``on``. Inside a caller's
    transaction it does as the caller does: a held line would be overtaken by the caller's later ones."""
    token = _AT_COMMIT.set(_AT_COMMIT.get() or not conn.in_transaction and "on" in record_switch.modes().values())
    try:
        yield
    finally:
        _AT_COMMIT.reset(token)


def journal(conn: sqlite3.Connection, line: Callable[[], object]) -> None:
    """Write a journal line now, or once the transaction commits (:func:`journal_at_commit`), in the same order."""
    if not _AT_COMMIT.get():
        line()
        return
    from hermes_cli.kanban_db_connect import on_commit

    on_commit(conn, line)


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
_NESTED_FENCE = re.compile(r"[ \t>*+\-\d.)]*(?:`{3,}(?!.*`)|~{3,})")


def prose_lines(body: str) -> Iterator[str]:
    """The lines of a comment outside its code blocks. A fence inside a list item or a quote ends the read: where such
    a block closes depends on its container, and a quoted record must never pass for the writer's own."""
    fence = ""
    for line in body.splitlines():
        m = _FENCE.match(line)
        if fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
            continue
        if m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
            continue
        if not m and _NESTED_FENCE.match(line):
            return
        if not line.expandtabs(4).startswith("    "):
            yield line


def coverage_lines(body: str) -> list[tuple[str, dict]]:
    """``(JSON as posted, record)`` of each ``review_coverage:`` line of a comment: lines that start with it, outside a
    code block. A quoted or fenced record is somebody else's words."""
    from hermes_cli.kanban_db import _review_coverage_payload

    out = []
    for line in prose_lines(body):
        payload = _review_coverage_payload(line)
        if payload is None:
            continue
        try:
            record = json.loads(payload)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append((payload, record))
    return out


def coverage_records(body: str) -> list[dict]:
    return [record for _payload, record in coverage_lines(body)]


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
