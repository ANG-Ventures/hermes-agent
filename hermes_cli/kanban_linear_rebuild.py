"""Linear backend: the board sync lock and the drained unenrol (t_d2b62ef7).

OFFLINE, shipped off. Nothing calls it; no config key enables it. "Enrolled" means the board carries the capture
enrollment of :mod:`hermes_cli.kanban_db_capture`.

:func:`board_sync_lock` is one exclusive ``fcntl.flock`` lock file next to the board (``<board>.linear-sync.lock``).
Every send, poll, rebuild, :func:`enrol` and :func:`unenrol` holds it, so they run one at a time (design v0.4, S3).
There is no rebuild here: a rebuild is the inbound poll run from cursor zero under this lock (S2, t_f16818da).

:func:`unenrol` (rollback) takes the lock, runs the caller's inbound ``poll`` once, then refuses while ANY captured
revision is unconfirmed (any ``kanban_capture_dirty`` row, of any kind, whether or not its card or comment still has
a row) or any card is in conflict, unless the caller names each one. A dirty row is named by the card id it touches
(a card key, either end of a link key, the card of a comment) or by its raw ``<kind>:<key>``; a comment row whose
card cannot be resolved can only be named raw. Then it drops the capture triggers and renames the three capture
tables to ``kanban_capture_unenrolled_<enrollment id>_*``: verbs behave as on a never-enrolled board, nothing is
deleted. Open conflicts are read from ``kanban_linear_out``'s conflict table after the poll (so conflicts it finds
count), only when its OUT tables belong to this enrollment; those tables are renamed to
``kanban_linear_out_unenrolled_<enrollment id>_*`` in the same transaction, all but ``kanban_linear_out_sent`` (the
key -> remote id map), ``kanban_linear_out_text`` (the text pair confirmed on both sides, and our last sent pair),
``kanban_linear_out_stored`` (the form Linear stored for our last write of each text, W7) and
``kanban_linear_out_secret`` (the remembered secret refusals, E1: still held for the unchanged text) with the operator's
releases of false matches (:mod:`hermes_cli.kanban_linear_secret_release`), ``kanban_linear_out_masked``, ``_hidden``
and ``_creating`` (:mod:`hermes_cli.kanban_linear_mask`), ``kanban_linear_out_history`` (the attachments that show
links to finished cards) and the parts a card's comments are in (:mod:`hermes_cli.kanban_linear_parts`; not what was
seen of them in Linear), which stay live: a
re-enrol of the same file (``enroll`` refuses any other board) starts a fresh snapshot that reads each card's
existing Linear issue back and sends only what differs, a card whose text is still the confirmed pair confirms
without its text being judged again, and Linear text edited while unenrolled reads as a person's edit.
"""
from __future__ import annotations

import contextlib
import errno
import os
import sqlite3
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional

from hermes_cli import kanban_db_capture as cap, kanban_linear_parts as pt

LOCK_SUFFIX, CLAIMS_SUFFIX, RUN_SUFFIX = ".linear-sync.lock", ".claims", ".run"
_CAPTURE_TABLES = ("kanban_capture_meta", "kanban_capture_dirty", "kanban_capture_retained")
# live across unenrol (see the module doc); W7: with the text baseline, the stored form Linear returned for it;
# E1 (t_d94d416c Prism 8e33090d6004): the remembered secret refusals, so a re-enrol of this file still holds them
_KEPT_OUT = ("kanban_linear_out_sent", "kanban_linear_out_text", "kanban_linear_out_stored", "kanban_linear_out_secret",
             "kanban_linear_out_secret_release", "kanban_linear_out_secret_known", "kanban_linear_out_masked",
             "kanban_linear_out_hidden", "kanban_linear_out_creating", "kanban_linear_out_history", *pt.TABLES)


class SyncError(RuntimeError):
    """Refused; nothing was written."""


class SyncLockRefused(SyncError):
    """The board sync lock path is a symlink: never followed, never taken."""


def board_path(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return str(row[2])
    raise SyncError("linear sync: the board connection has no named main file")


@contextlib.contextmanager
def board_sync_lock(path: str, *, yields: bool = False) -> Iterator[None]:
    """Hold the board's one exclusive sync lock. Blocks until granted; released on exit or process death. ``yields``: a
    claim's flush, one of the many a gateway runs at once. They line up on a second lock file and only the first of the
    line waits here, so ``linear-sync`` and ``linear-unenrol`` wait for one of them and not for all (t_a7f3c5ae)."""
    lock = os.fspath(path) + LOCK_SUFFIX
    with _flock(lock + CLAIMS_SUFFIX) if yields else contextlib.nullcontext(), _flock(lock):
        yield


def run_lock(conn: sqlite3.Connection, *, shared: bool = False) -> contextlib.AbstractContextManager:
    """A ``linear-sync`` holds it (``shared``) from its first request to its last write, over all its batches;
    ``linear-off`` takes it alone, so no sync goes on over tables that are gone. Taken before the sync lock."""
    return _flock(board_path(conn) + LOCK_SUFFIX + RUN_SUFFIX, shared)


@contextlib.contextmanager
def _flock(lock: str, shared: bool = False) -> Iterator[None]:
    try:
        import fcntl
        nofollow = os.O_NOFOLLOW
    except (ImportError, AttributeError) as exc:
        raise SyncLockRefused('linear sync: secure board locking unsupported') from exc

    # O_NOFOLLOW: a planted lock symlink (dangling or not) raises ELOOP instead of opening or creating its target.
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        raise SyncLockRefused(f"linear sync: the board sync lock {lock} is a symlink; refused") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)   # releases the flock


def unconfirmed(conn: sqlite3.Connection, *, since: int = 0,
                draining: bool = False) -> Dict[str, FrozenSet[str]]:
    """Captured revisions eligible for sync, plus withheld, previously sent links when draining for unenrol.

    A withheld removal must not be silently archived: a fresh enrollment snapshots only live links.
    """
    from hermes_cli.kanban_linear_out import LINK_WITHHELD, comments_past_cap, link_scope

    # Scope and dirty keys must describe the same SQLite read, but never hold a snapshot during network I/O.
    conn.execute("SAVEPOINT linear_pending_scope")
    try:
        check_sent = draining and conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                               "AND name = 'kanban_linear_out_sent'").fetchone()
        out: Dict[str, FrozenSet[str]] = {}
        past = frozenset().union(*comments_past_cap(conn).values())   # stay local, like a withheld link
        # cards: a comment's may be empty (no hot or retained row names it); excluded: those of them out of scope.
        for kind, key, cards, excluded in cap.linear_dirty_in_scope(conn, since, sent_links=bool(check_sent)):
            if kind == "link":
                if link_scope(conn, key, excluded=excluded, allow_removed=True) == LINK_WITHHELD:
                    if not (check_sent and conn.execute(
                            "SELECT 1 FROM kanban_linear_out_sent WHERE kind = 'link' AND key = ?", (key,)
                    ).fetchone()):
                        continue
                    out[f"{kind}:{key}"] = frozenset(cards)
                    continue
            elif kind == "comment" and key in past:
                continue
            if not cards or cards - excluded:
                out[f"{kind}:{key}"] = frozenset(cards)
        return out
    finally:
        conn.execute("RELEASE linear_pending_scope")


def _require_enrolled(conn: sqlite3.Connection, intact: bool = True) -> cap.Enrollment:
    meta = cap.enrollment(conn)
    if meta is None:
        raise SyncError("linear unenrol: board is not enrolled (no capture enrollment); refused")
    broken = intact and cap._triggers_intact(conn)
    if broken:
        raise SyncError(f"linear unenrol: capture triggers missing or altered ({', '.join(broken)}); refused")
    return meta


def enrol(conn: sqlite3.Connection, namespace: str) -> cap.Enrollment:
    """:func:`kanban_db_capture.enroll` under the board sync lock."""
    with board_sync_lock(board_path(conn)):
        return cap.enroll(conn, namespace)


def unenrol(conn: sqlite3.Connection, *, named: Iterable[str] = (),
            poll: Optional[Callable[[], Any]] = None, let_go: bool = False) -> List[str]:
    """Roll the board back to never-enrolled behaviour; see the module docstring. Returns the archived table names.
    ``let_go`` (``linear-off``): whatever is unconfirmed or in conflict is let go without a name, and neither a damaged
    capture trigger nor a checkpoint that cannot be retired keeps the board enrolled."""
    named = frozenset(named)
    if conn.in_transaction:
        raise SyncError("linear unenrol: connection is already inside a transaction; refused")
    with board_sync_lock(board_path(conn)):   # waits for every send or poll in flight
        _require_enrolled(conn, not let_go)   # before the poll, so a refused unenrol never runs it (rechecked below)
        if poll is not None:
            poll()
        conn.execute("BEGIN IMMEDIATE")
        try:
            meta = _require_enrolled(conn, not let_go)
            from hermes_cli.kanban_linear_out import OUT_TABLES
            out_tables = [t for t in OUT_TABLES if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (t,)).fetchone()]
            # read after the poll, under the lock: it may add conflicts. Only this enrollment's (its OUT meta matches)
            mine = "kanban_linear_out_meta" in out_tables and conn.execute(
                "SELECT 1 FROM kanban_linear_out_meta WHERE enrollment_id = ?", (meta.enrollment_id,)).fetchone()
            open_conflicts = frozenset(r[0] for r in conn.execute(
                "SELECT key FROM kanban_linear_out_conflict WHERE kind = 'card'")) if mine else frozenset()
            held = [] if let_go else sorted([raw for raw, cards in unconfirmed(conn, draining=True).items()
                                             if raw not in named and not cards & named]
                                            + [f"conflict:{c}" for c in open_conflicts - named])
            if held:
                raise SyncError(f"linear unenrol: unconfirmed or in conflict and not named: {held}; refused")
            from hermes_cli.kanban_linear_checkpoint import CheckpointError, archive_local, retire
            try:
                retire(conn, meta)
            except (CheckpointError, OSError) as exc:
                if not let_go:
                    raise SyncError(f"linear unenrol: checkpoint refused: {exc}") from exc
                archive_local(conn, meta.enrollment_id)
            for name in cap.CAPTURE_TRIGGERS:
                conn.execute(f'DROP TRIGGER {"IF EXISTS " if let_go else ""}"{name}"')
            archived = []
            for table in _CAPTURE_TABLES:
                new = f"kanban_capture_unenrolled_{meta.enrollment_id}_{table[len('kanban_capture_'):]}"
                conn.execute(f'ALTER TABLE "{table}" RENAME TO "{new}"')
                archived.append(new)
            # outbound state belongs to this enrollment, except the key -> remote id map: a card keeps its Linear
            # issue (and a comment or link its remote object) across unenrol and a re-enrol of this same file; and
            # the text baseline: the pair both sides held stays the pair a re-enrol compares against (W6 r1)
            for table in (t for t in out_tables if t not in _KEPT_OUT):
                new = f"kanban_linear_out_unenrolled_{meta.enrollment_id}_{table[len('kanban_linear_out_'):]}"
                conn.execute(f'ALTER TABLE "{table}" RENAME TO "{new}"')
                archived.append(new)
            pt.unenrolled(conn)
            # the inbound cursor names this enrollment: retire it, or a re-enrol's poll refuses on the old id.
            # linear_in_watermarks / linear_in_comments stay: they stop a re-enrol re-importing comments.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_in_state'").fetchone():
                new = f"kanban_linear_in_unenrolled_{meta.enrollment_id}_state"
                conn.execute(f'ALTER TABLE "linear_in_state" RENAME TO "{new}"')
                archived.append(new)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return archived
