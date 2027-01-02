"""Typed card records: what every record slice shares (ontology D1, slice A1).

* :func:`write`: the one way a kernel write adds its record rows, under ``records.<name>``
  (:mod:`hermes_cli.record_switch`).
* :func:`journal_at_commit`: what a refused record must not leave in the recovery journal.
* :func:`one_card`: what a refused record of one card must not do to the other cards of a dispatcher pass.
* :func:`read_everywhere` and the two errors: a read is complete or it raises, never an empty answer for a board that
  could not be read.
* ``hermes kanban records ...``: each record module adds its verbs in :func:`setup_parser`.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import dataclasses
import functools
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Iterator, Optional, TypeVar

from hermes_cli import record_switch

_log = logging.getLogger(__name__)
T = TypeVar("T")


class RecordsUnreadable(RuntimeError):
    """A board could not be read (locked, corrupt, cannot be opened). Never reported as an empty answer."""


class RecordsAbsent(RecordsUnreadable):
    """The table does not exist on this board yet."""


# --- write --------------------------------------------------------------------------------------

_SPARE_PAGES, _SPARE_BYTES, _WAIT_MS = 4096, 64 << 20, 2000
_DAMAGED: set[Optional[str]] = set()   # board files in which this process found a damaged page


def _leave_room(conn: sqlite3.Connection, path: Optional[str]) -> None:
    """Raise when the board file is near its page limit or its disk near full: a shadow row must not take the pages the
    next board write needs."""
    limit, used, free = (conn.execute(f"PRAGMA {p}").fetchone()[0]
                         for p in ("max_page_count", "page_count", "freelist_count"))
    if limit - used + free < _SPARE_PAGES or (
            path and shutil.disk_usage(os.path.dirname(path)).free < _SPARE_BYTES):
        raise sqlite3.OperationalError("the board file or its disk is almost full")


def failed(name: str, exc: BaseException, mode: str = "shadow") -> None:
    _log.warning("kanban records: %s failed in %s, its rows are rolled back (%s: %s)", name, mode,
                 type(exc).__name__, exc)


_TRIGGER_ERROR = "user-defined function raised exception"   # all that SQLite says of an exception in a trigger's function
_IN_TRIGGER: contextvars.ContextVar[Optional[BaseException]] = contextvars.ContextVar("kanban_records_in_trigger", default=None)


@contextlib.contextmanager
def _named(name: str) -> Iterator[None]:
    """Mark what comes out as the refusal of a mandatory record, for :func:`one_card`. A record with a switch of its own
    still stops the pass: the operator can turn it off."""
    try:
        yield
    except Exception as exc:
        if name in record_switch.MANDATORY:
            setattr(exc, "kanban_record", name)
        raise


def is_refusal(exc: BaseException) -> bool:
    """A mandatory record refused the write: for a caller that goes on after any other error."""
    return getattr(exc, "kanban_record", None) is not None


def refused_in_trigger(exc: BaseException) -> None:
    """A trigger's function raises ``exc``: no review row. SQLite drops it and raises an error that does not say so."""
    setattr(exc, "kanban_record", "reviews")
    _IN_TRIGGER.set(exc)


class Step:
    """One card's turn in a dispatcher pass. ``refused``: nothing of it is written, and the pass goes on."""
    refused = False


@contextlib.contextmanager
def one_card(conn: sqlite3.Connection, task_id: str, pass_name: str) -> Iterator[Step]:
    """Put it around the writes for one card in a pass over many. When a mandatory record refuses them, they are rolled
    back, the card is named in the log, and the pass goes on with the next card; the next tick tries this one again.
    Inside an open transaction the card gets a savepoint. Any other failure (a locked board, say) is the pass's own."""
    from hermes_cli.kanban_db_connect import write_txn

    step, nested, left = Step(), conn.in_transaction, _LEFT.get()
    left_before = list(left or ())
    _IN_TRIGGER.set(None)
    try:
        with write_txn(conn, allow_nested=True) if nested else contextlib.nullcontext():
            yield step
    except Exception as exc:
        cause = _IN_TRIGGER.get() if str(exc) == _TRIGGER_ERROR else exc
        name = getattr(cause, "kanban_record", None)
        if name is None or nested and not conn.in_transaction:   # SQLite has dropped the other cards' writes too
            raise
        step.refused = True
        if left is not None:
            left[:] = left_before   # it did not leave its review
        _log.error("kanban records: %s: the %s row of card %s failed and its board write is rolled back; the other "
                   "cards go on, the next tick tries this one again (%s: %s)", pass_name, name, task_id, type(cause).__name__, cause)


def count_failure(conn: sqlite3.Connection, task_id: str, error: str, **how: Any) -> Optional[bool]:
    """``kanban_db_dispatch._record_task_failure`` for a pass over many cards. False when a mandatory record refused the
    write: the failure is then not counted and a claim it should have released stays until the sweeps take it."""
    from hermes_cli.kanban_db_dispatch import _record_task_failure

    tripped: Optional[bool] = False
    with one_card(conn, task_id, f"failure count ({how['outcome']})"):
        tripped = _record_task_failure(conn, task_id, error, **how)
    return tripped


def _own_transaction(conn: sqlite3.Connection, path: Optional[str], fn: Callable[[], object], journals: bool) -> None:
    from hermes_cli import kanban_db_connect as dbc
    from hermes_cli.kanban_lock_time import known_board, run_last

    boards = known_board(conn) if journals else []   # a slow lookup: before the lock
    wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute(f"PRAGMA busy_timeout = {_WAIT_MS}")   # the board write is done: its caller does not wait long for us
    try:
        conn.execute("BEGIN IMMEDIATE")
        if journals:   # the lines of ``fn`` wait for the commit and go with a rollback
            dbc._post_commit_open(conn)
            dbc._POST_COMMIT[id(conn)][2].extend(boards)
        fn()
        _leave_room(conn, path)   # after the rows: they count, whatever their size
        if journals:
            run_last(conn)
        conn.execute("COMMIT")
        dbc._post_commit_run(conn)
    finally:
        dbc._post_commit_drop(conn)
        with contextlib.suppress(sqlite3.Error):
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        conn.execute(f"PRAGMA busy_timeout = {wait}")


# Explicit reconstruction runs the same parsers synchronously, even before rollout.
# Never let the process doing recovery lend its own identity to stored comments.
_replay_proof: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("records_replay", default=None)


_link_proof: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("records_link_proof", default=None)


@contextlib.contextmanager
def replay_as(proof: str, *, copy: bool):
    token = _replay_proof.set(proof)
    link = _link_proof.set(None if copy else "rebuilt")
    try:
        yield
    finally:
        _link_proof.reset(link)
        _replay_proof.reset(token)


def write(conn: sqlite3.Connection, name: str, fn: Callable[[], object], *, in_statement: bool = False,
          when: Optional[Callable[[], object]] = None, journals: bool = False) -> None:
    """Run ``fn``, which writes rows of record ``name``, as :func:`record_switch.write_mode` says. ``off``: nothing.
    ``on``: in the caller's transaction, or in one of its own when none is open, and a failure fails the board write.

    ``shadow``: after the caller's commit, in a transaction of its own. A full file, a damaged page or an I/O error
    makes SQLite drop the whole transaction, and no savepoint survives that, so a shadow row never shares one with the
    board write. A failure logs one line. Another process may write in between: ``fn`` must judge by what
    :func:`prepare` read inside the board's transaction, not by what is newest when it runs. ``when``, asked before
    that transaction opens: is there anything to write? Until then nothing may read a record table: a damaged page
    fails a transaction that only reads it, too.

    ``in_statement``: called by a trigger. A statement outside any transaction has no commit to wait for, so ``fn``
    then runs inside it: small rows only, and each statement of ``fn`` right without the next.

    ``journals``: ``fn`` appends journal lines of its rows."""
    mode = "on" if _replay_proof.get() else record_switch.write_mode(name)
    if mode == "off":
        return
    from hermes_cli.kanban_db_connect import _main_db_file, on_commit, write_txn

    if mode == "on":
        with _named(name):
            if not (in_statement or conn.in_transaction) and when is not None and not when():
                return
            with contextlib.nullcontext() if in_statement or conn.in_transaction else write_txn(conn, journals=journals):
                fn()
        return

    def shadow() -> None:
        path = None
        try:
            path = _main_db_file(conn)
            if path in _DAMAGED:
                return
            if when is not None and not when():
                return
            if in_statement and not deferred:
                _leave_room(conn, path)
                fn()
            else:
                _own_transaction(conn, path, fn, journals)
        except Exception as exc:  # health: allow BLE001 -- whatever fails here, the board write stands; it is logged
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_CORRUPT:
                _DAMAGED.add(path)
            failed(name, exc)

    deferred = conn.in_transaction
    on_commit(conn, shadow)   # at once when no transaction is open


def prepare(name: str, fn: Callable[[], Optional[T]]) -> Optional[T]:
    """``fn()``: what a later :func:`write` needs, read at the time of the board write, or before its lock when it is
    slow. None when ``name`` is off, or when ``fn`` failed in shadow."""
    mode = "on" if _replay_proof.get() else record_switch.write_mode(name)
    if mode == "off":
        return None
    if mode == "on":
        with _named(name):
            return fn()
    try:
        return fn()
    except Exception as exc:  # health: allow BLE001 -- shadow: the board write goes on without the row; it is logged
        failed(name, exc)
        return None


def guarded(name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """For a function a board verb calls inside its transaction to record something. In ``shadow`` nothing it does can
    fail the verb, also not a line outside :func:`prepare` and :func:`write`: the record is lost and logged."""
    def wrap(record: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(record)
        def call(*args: Any, **kwargs: Any) -> None:
            try:
                with _named(name):
                    record(*args, **kwargs)
            except Exception as exc:
                if _replay_proof.get() or record_switch.write_mode(name) != "shadow":
                    raise
                failed(name, exc)
        return call
    return wrap


# The kanban journal is a file: a rollback does not take its lines back. A refused mandatory record rolls back a whole
# board write, so a verb that journals before its record holds its lines until every write has succeeded. They are queued
# under the writer lock, which gives them their place in the commit order, and written right after COMMIT
# (``kanban_lock_time.append_journal_line``, also for a board that is not in WAL mode).
# True: queued only once the commit is done.
_AT_COMMIT: contextvars.ContextVar[Any] = contextvars.ContextVar("kanban_journal_at_commit", default=False)
_LAST = "last"
_LEFT: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("kanban_records_left_review", default=None)
_RESUMED: contextvars.ContextVar[Optional[set]] = contextvars.ContextVar("kanban_records_resumed", default=None)
# The ``kanban_actors.Ahead`` of the running verb, so that the process is not looked at twice.
_AHEAD: contextvars.ContextVar[Any] = contextvars.ContextVar("kanban_records_ahead", default=None)
_CALLER: contextvars.ContextVar[Optional[tuple[str, str]]] = contextvars.ContextVar("kanban_records_caller", default=None)


def _was_handed_over(conn: sqlite3.Connection, task_id: str) -> bool:
    # ``+kind``: by the index on kind SQLite reads every such event of the board.
    return conn.execute("SELECT 1 FROM tasks WHERE id = ? AND status = 'review' UNION ALL SELECT 1 FROM task_events "
                        "WHERE task_id = ? AND +kind = 'review_requested' LIMIT 1", (task_id, task_id)).fetchone() is not None


@contextlib.contextmanager
def journal_at_commit(conn: sqlite3.Connection, task_id: Optional[str] = None, ahead: Any = None) -> Iterator[None]:
    """Put it around the ``write_txn`` of a verb that writes records: its journal lines are queued as the last step
    under the writer lock and written right after COMMIT. A refused write leaves none, and a line that cannot be written
    is logged: the board write stands. Inside a caller's transaction it does what the caller does: lines it held alone
    would be overtaken by the caller's later ones, and lines it let through would outlive the caller's refusal.

    Such a verb names the end of a review itself. The cards it took out of review (:func:`left_review`) are looked at
    once more after its commit, so that a verb which forgot leaves a record too.

    ``task_id``: the verb may end this card's review. Who ends it is then worked out here, before the write lock,
    because that opens every board (:func:`caller_proof`). ``ahead``: what the verb has already found out about that."""
    at_commit = _AT_COMMIT.set(_AT_COMMIT.get() if conn.in_transaction else _LAST)
    outer = _LEFT.get()
    left = _LEFT.set([] if outer is None else outer)
    resumed_now = _RESUMED.set(set() if outer is None else _RESUMED.get())
    looked = _AHEAD.set(ahead)
    caller = _CALLER.set(_CALLER.get())
    try:
        if task_id and not conn.in_transaction and _was_handed_over(conn, task_id):
            _CALLER.set(prepare("reviews", caller_proof))
        yield
        moved = [] if outer is not None else _LEFT.get() or []
    finally:
        _CALLER.reset(caller)
        _AHEAD.reset(looked)
        _RESUMED.reset(resumed_now)
        _LEFT.reset(left)
        _AT_COMMIT.reset(at_commit)
    if moved:
        from hermes_cli.kanban_records_reviews import record_exit

        for task_id in dict.fromkeys(moved):
            try:
                record_exit(conn, task_id, in_statement=False)
            except Exception as exc:  # health: allow BLE001 -- the board write is committed: too late to fail it; logged
                failed("reviews", exc)


def in_verb() -> bool:
    return _LEFT.get() is not None


def left_review(task_id: str) -> bool:
    """A status write took the card out of review. True: a verb is running and will be asked about it."""
    left = _LEFT.get()
    if left is None:
        return False
    left.append(task_id)
    return True


def mark_resumed(task_id: str) -> None:
    """The running verb takes the card back to its review. Its event comes last, after a comment that may hold a verdict."""
    cards = _RESUMED.get()
    if cards is not None:
        cards.add(task_id)


def resumed(task_id: str) -> bool:
    return task_id in (_RESUMED.get() or ())


def end_named(task_id: str) -> None:
    """The verb names the end of the card's review: no second look."""
    left = _LEFT.get()
    if left and task_id in left:
        left[:] = [t for t in left if t != task_id]


def journal(conn: sqlite3.Connection, line: Callable[[], object]) -> None:
    """Take a journal line now, or at the end of the transaction (:func:`journal_at_commit`), in the same order."""
    when = _AT_COMMIT.get()
    if not when:
        line()
        return
    from hermes_cli.kanban_db_connect import on_commit
    from hermes_cli.kanban_lock_time import before_commit

    (before_commit if when == _LAST else on_commit)(conn, line)


def newest_event(conn: sqlite3.Connection) -> Optional[int]:
    """Its id; None when the file has no table of events."""
    try:
        return conn.execute("SELECT coalesce(max(id), 0) FROM task_events").fetchone()[0]
    except sqlite3.OperationalError:
        return None


def _raw_payload(text: Any) -> dict:
    """A raw writer's payload for a journal line, which holds only an object: anything else goes in as its text, so that
    the event keeps its line."""
    if text is None:
        return {}
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        payload = text
    return payload if isinstance(payload, dict) else {"unreadable_payload": str(text)}


def _lines_taken(conn: sqlite3.Connection) -> dict[str, dict]:
    """The journal lines this transaction holds for its events, by ``line_id``."""
    from hermes_cli import kanban_db_connect as kbc, kanban_journal

    held = [a for a in kbc._POST_COMMIT[id(conn)][1] if isinstance(a, kanban_journal.OpenJournal)]
    lines = [json.loads(line) for one in held for line in one._lines]
    return {line["line_id"]: line for line in lines if "line_id" in line}


def line_raw_events(conn: sqlite3.Connection) -> None:
    """Give each event of this transaction that ``_append_event`` did not write (a trigger, raw SQL) its journal line.
    Without one the event is lost in a recovery, and as a snapshot's newest event it hides where the snapshot ends.

    It runs once every other line is taken, since a handoff can take over a trigger's event until then. So an event that
    was followed by one with a line gets its place just before that line: replay must not turn the two round."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_journal, kanban_lock_time as klt

    before = kbc._POST_COMMIT[id(conn)][3]
    if before is None:
        return
    try:
        rows = conn.execute("SELECT id, task_id, run_id, kind, payload, created_at, line_id FROM task_events "
                            "WHERE id > ? ORDER BY id", (before,)).fetchall()
    except sqlite3.OperationalError:
        return      # a board from before the column
    if all(row[6] for row in rows):
        return
    board = klt.journal_board(conn)
    taken, following, places = _lines_taken(conn), None, {}
    for row in reversed(rows):
        line = taken.get(row[6])
        if line and (following is None or (line.get("mono", [])[1:], line["seq"])
                     < (following.get("mono", [])[1:], following["seq"])):
            following = line
        places[row[0]] = following
    for event_id, task_id, run_id, kind, payload, second, line_id in rows:
        if line_id:
            continue
        line_id = "ln_" + secrets.token_hex(8)
        conn.execute("UPDATE task_events SET line_id=? WHERE id=?", (line_id, event_id))
        if board is kb._NO_JOURNAL_BOARD:
            continue
        seq, mono, wall = time.time_ns(), kanban_journal.monotonic(), time.time()
        if (after := places[event_id]) is not None:
            seq, wall = after["seq"] - 1, after.get("wall", after["ts"])
            mono = [after["mono"][0], after["mono"][1] - 1] if "mono" in after else []
        ts = max(second, min(wall, second + 0.999))      # replay takes the event's second from it
        klt.append_journal_line(conn, board, task_id, kind, _raw_payload(payload), run_id=run_id, line_id=line_id, ts=ts,
                                wall=wall, seq=seq, mono=mono)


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


# The verdict rows are read more strictly than ``records.prs`` above: as the landing gate reads a comment.
_TOP_FENCE = re.compile(r"(`{3,}|~{3,})(.*)$")
_FENCE_ELSEWHERE = re.compile(r"[ \t>*+\-\d.)]*(?:`{3,}|~{3,})")
_INDENTED_FENCE = re.compile(r" {1,3}(?:`{3,}|~{3,})")


def _prose(lines: list[str]) -> set[int]:
    """Which lines of a comment are outside its code blocks, as the landing gate reads it (hermes-home
    scripts/review_of_record.py, ``prose_index``). Only a fence at column 0 is followed to its end. One inside a list
    item or a quote ends the read: where it closes depends on its container, and a quoted approval must never pass for
    the writer's own."""
    out: set[int] = set()
    fence = ""
    for i, line in enumerate(lines):
        m = _TOP_FENCE.match(line)
        if fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
            elif _INDENTED_FENCE.match(line):
                break
        elif m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
        elif _FENCE_ELSEWHERE.match(line):
            break
        elif not line.expandtabs(4).startswith("    "):
            out.add(i)
    return out


@dataclasses.dataclass(frozen=True)
class Posted:
    """A ``review_coverage:`` line of a comment."""
    text: str      # the JSON as posted
    record: dict
    prose: bool    # outside a code block


def coverage_lines(body: str) -> tuple[list[Posted], list[str]]:
    """The records of a comment, and its other lines. A line in backticks is a quote, as for the landing gate, which
    reads only a line that starts with ``review_coverage:``."""
    from hermes_cli.kanban_db import _review_coverage_payload

    lines = body.splitlines()
    prose, posted, rest = _prose(lines), [], []
    for i, line in enumerate(lines):
        payload = _review_coverage_payload(line) if line.strip().startswith("review_coverage:") else None
        try:
            record = json.loads(payload) if payload is not None else None
        except ValueError:
            record = None
        if isinstance(record, dict):
            posted.append(Posted(str(payload), record, i in prose))
        else:
            rest.append(line)
    return posted, rest


def caller_proof() -> tuple[str, str]:
    """``(who, proof)`` of this process (design note D1, section 3.3), worked out from the process, never from a label."""
    from hermes_cli import kanban_identity as ident
    from hermes_cli.profiles import current_profile_name

    if known := _CALLER.get():
        return known
    who, ahead = current_profile_name("user") or "user", _AHEAD.get()
    worker = ahead.worker if ahead else ident.worker_ancestor_profile()
    if worker:
        return worker, "worker_run"
    if ident.needs_operator_proof(who):
        proven = ahead.gateway if ahead and ahead.author == who else False
        return who, "operator" if proven or ident.operator_label_proven(who) else "unverified"
    return who, "machine"


def comment_proof(author: str, *, run_id: Optional[int], grant_id: Optional[str]) -> str:
    """The proof of a comment stored as ``author`` by this process. The label only ever lowers it: ``operator`` needs an
    operator label AND :func:`kanban_identity.operator_label_proven`."""
    from hermes_cli import kanban_identity as ident

    if stored := _replay_proof.get():
        return stored
    if grant_id:
        return "grant"
    if run_id is not None or ident.worker_ancestor_profile():
        return "worker_run"
    if author.startswith(ident.UNVERIFIED_AUTHOR_PREFIX):
        return "unverified"
    if ident.is_operator_label(author):
        return "operator" if ident.operator_label_proven(author) else "unverified"
    # Another name of an operator (``apollo/operator``): as the actor stamp has it, only the token proves that one.
    from hermes_cli import kanban_actors, kanban_db as kb

    return "operator" if kanban_actors.resolve(author).operator and kb._operator_token_state() == "ok" else "machine"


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

def answer(name: str, key: str, field: str, legacy: Callable[[], T], recorded: Callable[[], T]) -> T:
    """``legacy()`` while ``records.<name>`` is off or in shadow, ``recorded()`` when it is on. Shadow reads both and
    logs a difference; rows it cannot read are one line in the log, never a different answer. ``on`` raises."""
    mode = record_switch.mode(name)
    if mode == "off":
        return legacy()
    if mode == "on":
        return recorded()
    old = legacy()
    try:
        new = recorded()
    except (RecordsUnreadable, sqlite3.Error) as exc:
        _log.warning("record_mismatch name=%s key=%s field=%s old=%r new=unreadable (%s: %s)",
                     name, key, field, old, type(exc).__name__, exc)
        return old
    if old != new:
        _log.warning("record_mismatch name=%s key=%s field=%s old=%r new=%r", name, key, field, old, new)
    return old


@contextlib.contextmanager
def _reading(what) -> Iterator[None]:
    try:
        yield
    except RecordsUnreadable:
        raise
    except Exception as exc:
        raise RecordsUnreadable(f"kanban records: {what}: {type(exc).__name__}: {exc}") from exc


def _layout() -> list:
    """``(slug, path)`` of every board ``board_of_task`` searches, plus the ``HERMES_KANBAN_DB`` pin's (the caller
    chose it, archived or not). A board directory without a ``kanban.db`` holds no card; a missing default board is
    unreadable."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_board_registry import searched_boards

    pin = kb.raw_db_pin()
    pinned = kb.pinned_board()
    boards, _, _ = searched_boards(keep=pinned)
    if pinned == kb.PINNED_SLUG:
        boards.append((kb.PINNED_SLUG, kb.Path(pin).expanduser()))
    return [(slug, path) for slug, path in boards if slug == kb.DEFAULT_BOARD or path.exists()]


def placement_attrs_for_edit(conn: sqlite3.Connection, task_id: str):
    """Keep row ownership for edit preflight; the worker's boot check reads here too. None means legacy body mode,
    not empty rows."""
    if record_switch.mode("placement") != "on":
        return None
    from hermes_cli.kanban_db_attrs import read_attrs
    return read_attrs(conn, task_id, "requires", "host", "reach")


def placement_edit_view(conn: sqlite3.Connection, task_id: str):
    """``(rows, pairs taken out by hand)`` for a check that runs before a body edit, or None in legacy body mode."""
    rows = placement_attrs_for_edit(conn, task_id)
    if rows is None:
        return None
    from hermes_cli.kanban_db_attrs import removed_by_hand
    with _reading("task_attrs"):
        return rows, removed_by_hand(conn, task_id)


def ready_requirements(conn: sqlite3.Connection) -> dict:
    """Every claimable card's placement, without loading the cards: the gate asks on each tick."""
    from hermes_cli.kanban_db_attrs import batch_requirements
    return batch_requirements(conn, [tid for tid, in conn.execute(
        "SELECT id FROM tasks WHERE status='ready' AND claim_lock IS NULL")])


def card_facts(conn: sqlite3.Connection, task_id: str) -> Optional[dict[str, Any]]:
    """What a dispatcher turn is decided on: the card's row, its newest comment that is not the dispatcher's own (the turn
    itself may have written one) and the board's newest run. None for a card that is gone."""
    row = conn.execute(
        "SELECT t.*, (SELECT MAX(id) FROM task_runs) AS _board_run, "
        "(SELECT MAX(id) FROM task_comments WHERE task_id = t.id "
        "AND author NOT IN ('dispatcher', 'kanban-dispatcher')) AS _comment "
        "FROM tasks t WHERE t.id = ?", (task_id,)).fetchone()
    return dict(row) if row is not None else None


def typed(cls: type[T], names: Iterable[str], row: Iterable[Any], **extra: Any) -> T:
    """One row of a ``SELECT *`` as ``cls``. Builds of different age share a board, and the newest one adds its columns
    when it opens it: a column ``cls`` does not have is left out."""
    values = dict(zip(names, row))
    if dataclasses.is_dataclass(cls):
        known = {f.name for f in dataclasses.fields(cls)}
        values = {name: value for name, value in values.items() if name in known}
    return cls(**values, **extra)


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
            out += [typed(cls, names, row, board=slug) for row in cur]
    return out


# --- records.landing: what a card closed as, and the undo ----------------------------------------

def historical_close(conn: sqlite3.Connection, task_id: str) -> str:
    """The close kind of a done card that has none stored: its latest completion, not an earlier cycle before a reopen."""
    from hermes_cli.kanban_db import _json_dict

    event = conn.execute(
        "SELECT kind,payload FROM task_events WHERE task_id=? AND kind IN "
        "('completed','triage_resolved','reopened','descendant_invalidated') ORDER BY id DESC LIMIT 1",
        (task_id,)).fetchone()
    if event:
        payload = _json_dict(event["payload"]) if event["kind"] == "completed" else {}
        if payload.get("superseded_by"):
            return "superseded"
        return "external" if payload.get("external") else "completed"
    run = conn.execute("SELECT outcome FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
                       (task_id,)).fetchone()
    return run[0] if run and run[0] in ("superseded", "external") else "completed"


_RELEASED_EDGES = ("kind='after-merge' AND EXISTS (SELECT 1 FROM task_link_releases r WHERE r.parent_id=task_links.parent_id "
                   "AND r.child_id=task_links.child_id AND r.released_why NOT LIKE 'shadow:%')")
_LEFT_BY_LANDING = (   # what is counted, and the statement that removes it; the edges first, they read the rows
    ("released edges", f"SELECT count(*) FROM task_links WHERE {_RELEASED_EDGES}",
     f"UPDATE task_links SET kind='derived-from' WHERE {_RELEASED_EDGES}"),
    ("release rows", "SELECT count(*) FROM task_link_releases", "DELETE FROM task_link_releases"),
    ("close kinds", "SELECT count(*) FROM tasks WHERE close_kind IS NOT NULL",
     "UPDATE tasks SET close_kind=NULL WHERE close_kind IS NOT NULL"))


def landing_left(conn: sqlite3.Connection) -> dict[str, int]:
    """``{what: count}`` of the landing records on the board; none on one from before these records."""
    if not conn.execute("SELECT 1 FROM pragma_table_info('task_link_releases'), pragma_table_info('tasks') t "
                        "WHERE t.name='close_kind'").fetchone():
        return {what: 0 for what, _, _ in _LEFT_BY_LANDING}
    return {what: conn.execute(count).fetchone()[0] for what, count, _ in _LEFT_BY_LANDING}


def undo_landing(conn: sqlite3.Connection) -> dict[str, int]:
    """Turn every released edge into the ``derived-from`` edge a release writes with the switch off, and drop the
    landing records. Returns ``{what: rows changed}``."""
    from hermes_cli.kanban_db import write_txn

    with write_txn(conn):
        return {what: conn.execute(change).rowcount for what, _, change in _LEFT_BY_LANDING}


def _undo_board(path, *, apply: bool) -> str:
    """What the undo changed on one board, or would change. Raises with the board as it was."""
    from hermes_cli import kanban_db as kb

    backup = ""
    # Read-only until the backup is there: opening a board for writing may migrate it.
    with contextlib.closing(kb.connect_readonly(path)) as conn:
        found = landing_left(conn)
        if apply and any(found.values()):
            # A name of its own: a second run in the same second must not copy the changed board over this backup.
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            fd, backup = tempfile.mkstemp(prefix=f"{path.name}.before-landing-undo-{stamp}-", dir=path.parent)
            os.close(fd)
            try:
                # Through SQLite: a plain open and close of the board file would drop the locks this process holds on it.
                conn.execute("VACUUM INTO ?", (backup,))
            except sqlite3.Error:
                os.unlink(backup)
                raise
    if backup:
        with kb.connect_closing(path) as conn:
            found = undo_landing(conn)
    return f"{'changed' if apply else 'to change'}: " + ", ".join(f"{n} {what}" for what, n in found.items()) + (
        f"; backup {backup}" if backup else "")


def _switch_boards(args: argparse.Namespace, name: str) -> list:
    """The board files a switch covers: every live board of the home, unless the caller names one."""
    from hermes_cli import kanban_db as kb

    if args.board or kb.raw_db_pin():
        paths = [kb.kanban_db_path()]
        if not kb._pin_tree_agrees(paths[0].resolve(), kb.kanban_home().resolve()):
            raise ValueError(f"{paths[0]} belongs to another home, whose records.{name} was not read: run it from there")
    else:
        paths = [kb._board_db_path_ignoring_pin(b["slug"]) for b in kb.list_boards(include_archived=False)]
    return [p for p in paths if p.is_file()]


def _cmd_landing_undo(args: argparse.Namespace) -> int:
    """A board that cannot be read or backed up is named and left as it is, and the others are still done."""
    if args.apply and caller_proof()[1] == "worker_run":
        raise ValueError("landing-undo changes whole boards: an operator runs it, not a card's worker")
    failed = 0
    for path in _switch_boards(args, "landing"):
        try:
            print(f"{path}: {_undo_board(path, apply=args.apply)}")
        except (sqlite3.Error, OSError, RuntimeError) as exc:   # RuntimeError: what connect raises for a corrupt board
            failed = 1
            print(f"{path}: nothing changed: {type(exc).__name__}: {exc}", file=sys.stderr)
    return failed


# --- records.attrs: may it go on? -----------------------------------------------------------------

def scope_gaps(conn: sqlite3.Connection) -> tuple[list[str], list[str], int]:
    """``(declared, prose, open cards)``: the open cards that hand back unrestricted once the rows alone decide, because
    their declared scope has no row, or because their text only names paths in prose and so never gets one."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_attrs import read_attrs

    declared, prose = [], []
    ids = [row[0] for row in conn.execute("SELECT id FROM tasks WHERE status NOT IN ('done','archived') ORDER BY id")]
    for tid in ids:
        task = kb.get_task(conn, tid)
        if task is None or read_attrs(conn, tid, "scope_path"):
            continue
        paths, source = kb.card_declared_scope(task.body)
        if source != "inferred":
            declared.append(tid)
        elif paths:
            prose.append(tid)
    return declared, prose, len(ids)


def _cmd_scope_check(args: argparse.Namespace) -> int:
    """Reads only. A board that cannot be read is a no, and so is finding no board."""
    from hermes_cli import kanban_db as kb

    paths = _switch_boards(args, "attrs")
    total = missing = only_prose = 0
    refused = not paths
    for path in paths:
        try:
            with _reading(path), contextlib.closing(kb.connect_readonly(path)) as conn:
                conn.row_factory = sqlite3.Row   # get_task reads by name
                conn.execute("BEGIN")
                declared, prose, cards = scope_gaps(conn)
        except RecordsUnreadable as exc:
            refused = True
            print(f"{path}: {exc}")
            continue
        total, missing, only_prose = total + cards, missing + len(declared), only_prose + len(prose)
        for tid in declared:
            print(f"{path}: {tid}: declared scope, no row")
        for tid in prose if args.list_prose else ():
            print(f"{path}: {tid}: prose only")
    print(f"boards={len(paths)} open={total} declared_without_row={missing} prose_only={only_prose}")
    refused = refused or bool(missing)
    print("REFUSED: records.attrs may not go to 'on' yet" if refused else "scope rows are complete")
    return int(refused)


# --- hermes kanban records ... ------------------------------------------------------------------

def setup_parser(p: argparse.ArgumentParser) -> None:
    from hermes_cli import kanban_records_close, kanban_records_pr_state, kanban_records_prs

    sub = p.add_subparsers(dest="records_verb", required=True)
    kanban_records_prs.setup_parser(sub)
    kanban_records_pr_state.setup_parser(sub)
    kanban_records_close.setup_parser(sub)
    from hermes_cli import kanban_records_landing, kanban_records_rebuild
    kanban_records_rebuild.setup_parser(sub)
    kanban_records_landing.setup_parser(sub)
    p = sub.add_parser("landing-undo", help="After records.landing went back to off: put released after-merge edges in "
                                            "their old form and clear the landing records, on every board")
    p.add_argument("--apply", action="store_true", help="Back up each board, then change it (default: only count)")
    p.set_defaults(records_switch="landing", records_undo=True, records_run=_cmd_landing_undo)
    p = sub.add_parser("scope-check", help="Before records.attrs goes to 'on': exit 1 while an open card on any board "
                                           "declares a file scope that has no row. Reads only")
    p.add_argument("--list-prose", action="store_true",
                   help="Also name the cards whose paths are prose only: 'on' leaves their handback unrestricted")
    p.set_defaults(records_run=_cmd_scope_check)


_NO_SWITCH = ("rebuild", "scope-check", "landing-rehearse")   # they open their board files themselves, whatever the switches say


def nothing_to_do(args: argparse.Namespace) -> Optional[tuple[int, str]]:
    """``(exit code, why)`` when the verb writes nothing, so the CLI opens no board for it. Else None, with
    ``args.task_id`` set, from which the CLI finds the board."""
    if getattr(args, "records_verb", None) in _NO_SWITCH:
        # Dispatch before auto-init: neither a dry run, --into nor a check can migrate the selected board.
        return (0, "")
    mode = record_switch.write_mode(args.records_switch)
    if getattr(args, "records_undo", False):   # the other way round: a writer still at work would leave new rows
        return None if mode == "off" else (
            1, f"records.{args.records_switch} is {mode}: set it to 'off' first; nothing written")
    if mode == "off":
        return args.records_off_rc, f"records.{args.records_switch} is off: nothing written"
    return args.records_prepare(args) if hasattr(args, "records_prepare") else None


def cmd_records(args: argparse.Namespace) -> int:
    if getattr(args, "records_verb", None) in _NO_SWITCH:
        return args.records_run(args)
    nothing = nothing_to_do(args)
    if nothing is None:
        return args.records_run(args)
    print(nothing[1], file=sys.stderr)
    return nothing[0]
