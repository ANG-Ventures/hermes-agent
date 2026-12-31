"""Move the comments of old closed cards off an enrolled board, to ``kanban-archive.db``.

``hermes kanban comment-archive`` (t_9e527912). A board under the Linear recovery checkpoint refuses a raw writer's change
to a comment, so the fleet retention job (hermes-home ``scripts/kanban-events-retention.py``, rule R8) cannot move them
there. It calls this instead. A board that is not under the checkpoint is refused: there the job moves them itself.

Which cards (:func:`eligible`): closed before the cutoff, no open child, and one of two kinds. Every other card keeps every
comment.

* Linear holds nothing of it: in ``kanban_linear_out_excluded``, outside the live cohort, no id in Linear for the card or
  any comment of it.
* Linear holds all of it (t_938f87d7, :func:`_in_linear`), on a ``checkpoint_as_of`` board only: the witness of any other is
  compared with the text on the board. The Linear ids and the read-back receipts stay on the board, so the checkpoint counts
  the same comments as before; it, a cold rebuild and the poll never ask for the text.

A batch is first copied: its rows are committed to the archive and read back equal, while the board stays free. Then ONE
write transaction of the board chooses the cards again, reads their rows and the archive's again, and deletes only what is
there as it is on the board. A crash leaves a spare copy, never a loss. The archive is in rollback-journal mode and other
jobs scan it for seconds at a time, and one reader is enough to stop a commit there. So no wait for it is made under the
board's write lock: a busy file ends the attempt within ``TRY_S``, and the batch is tried again until ``GIVE_UP_S``
(:func:`_patiently`, t_43dee910). No trigger is bypassed: the
deletes run on a runtime connection, so the checkpoint's own triggers judge each of them. A ``checkpoint_as_of`` witness
speaks only of cards in scope and stays clean; any other goes pending and the next ``linear-sync`` certifies the board
again. Capture keeps a deleted comment in ``kanban_capture_retained`` and its queue entry for the sender. This card is
never sent, or nothing of it is unsent, so both go too: the text would otherwise stay in the file, and the entry would read
as an unsent deletion.

:data:`TABLE` on the board names, per card, the moved ids and one digest over their rows. What enters Linear's scope must
be whole, so the runtime writes the comments back (:func:`bring_back`) in the transaction that reopens the card or links an
open one below it, and refuses that by name when the archive does not hold them. A comment that comes back as Linear was
last read to hold it is not queued to be sent again.

The archive never loses a row: nothing in it is replaced, and what is read back is checked against the digest. A copy of a
board is whole or it failed: :func:`make_whole` writes the moved comments into every backup, snapshot and export. So no
restore needs a second file, and the archive of a checkpointed board is not replaced by one (:func:`restore_refusal`).
"""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from hermes_cli.kanban_archive_read import ARCHIVE_NAME, MOVED_TABLE as TABLE, archived_comments, digest, exact_rows, known
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_cli.sqlite_util import is_busy_error

_log = logging.getLogger(__name__)
BOARD_NAME = "kanban.db"
MIN_DAYS = 7             # THE age, for both kinds of card: the retention job's own on every other board (Ace, Discord 1572486016990838885)
BATCH = 25               # cards in one write transaction
ARCHIVE_WAIT_S = 5       # to read moved comments back; the board's write lock is held meanwhile
TRY_S = 0.5              # one attempt of a move at the archive. While its commit waits, no new reader gets in
PAUSE_S = 0.25           # with no lock held, after each batch and attempt: a waiting writer looks every 0.1 s
GIVE_UP_S = 300          # for one batch, and for the drop before them
BUSY = "comment_archive_busy"


class CommentsNotMoved(ValueError):
    """Refused; the message says why and what to do."""


def _has(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _path(conn: sqlite3.Connection) -> Path:
    return Path(next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"))


# --- the archive file -------------------------------------------------------------------------------------------------
@contextlib.contextmanager
def _archive(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    if not write and not path.is_file():
        raise CommentsNotMoved(f"{path} is missing")
    conn = connect_tracked(f"{path.resolve().as_uri()}?mode={'rwc' if write else 'ro'}", tracking_path=path.resolve(),
                           uri=True, timeout=TRY_S if write else ARCHIVE_WAIT_S, isolation_level=None)
    try:
        if write:
            conn.execute("PRAGMA synchronous=EXTRA")   # on disk before the board lets go of its own, the journal's unlink too
        yield conn
    finally:
        conn.close()


def _store(arch: sqlite3.Connection, columns: list[str], rows: list[dict], now: int) -> None:
    """Commit the rows in the layout of the retention job's own move, so its readers see them. Nothing in the archive ever
    changes: under its own write lock a row that is there with another text refuses the batch, one that is there as it is
    stays, and only a missing one is inserted. The board's write lock does not cover two board files that share an archive."""
    arch.execute("BEGIN IMMEDIATE")
    try:
        arch.execute("CREATE TABLE IF NOT EXISTS task_comments (id INTEGER PRIMARY KEY, "
                     f"{', '.join(c for c in columns if c != 'id')}, moved_at INTEGER NOT NULL)")
        arch.execute("CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments(task_id)")
        have = {r[1] for r in arch.execute("PRAGMA table_info(task_comments)")}
        for column in columns:
            if column not in have:
                arch.execute(f"ALTER TABLE task_comments ADD COLUMN {column}")
        there = archived_comments(arch, [r["id"] for r in rows])
        if any(r["id"] in there and known(there[r["id"]]) != known(r) for r in rows):
            raise CommentsNotMoved("the archive got another text under one of these comment ids meanwhile; nothing of this "
                                   "batch was moved")
        arch.executemany(f"INSERT INTO task_comments ({', '.join(columns)}, moved_at) "
                         f"VALUES ({', '.join('?' * len(columns))}, ?)",
                         [(*(r[c] for c in columns), now) for r in rows if r["id"] not in there])
        arch.execute("COMMIT")
    except BaseException:
        if arch.in_transaction:
            arch.execute("ROLLBACK")
        raise


# --- what the board says it moved ---------------------------------------------------------------------------------------
def moved(conn: sqlite3.Connection, cards: Optional[Iterable[str]] = None) -> dict[str, tuple[list[int], str]]:
    """``{card: (comment ids, digest)}`` of the stored ``cards`` (None: of all) with moved comments."""
    if not _has(conn, TABLE):
        return {}
    only, params = ("", ()) if cards is None else (" AND m.task_id IN (SELECT value FROM json_each(?))",
                                                   (json.dumps(list(cards)),))
    return {r[0]: (json.loads(r[1]), r[2]) for r in conn.execute(
        f"SELECT m.task_id, m.ids, m.sha256 FROM {TABLE} m JOIN tasks t ON t.id = m.task_id WHERE 1{only}", params)}


def _held(arch: sqlite3.Connection, marks: dict[str, tuple[list[int], str]]) -> dict[str, list[dict]]:
    return {card: list(archived_comments(arch, ids).values()) for card, (ids, _) in marks.items()}


def _lost(held: dict[str, list[dict]], marks: dict[str, tuple[list[int], str]]) -> list[str]:
    """The cards of ``marks`` whose comments, as :func:`_held` read them, are not exactly those that were moved."""
    return sorted(card for card, rows in held.items() if digest(rows) != marks[card][1])


def marked(board: Path) -> dict[str, tuple[list[int], str]]:
    """:func:`moved` of a board file."""
    with contextlib.closing(connect_tracked(f"{board.resolve().as_uri()}?mode=ro", tracking_path=board.resolve(),
                                            uri=True)) as conn:
        return moved(conn)


def unheld(board: Path, archive: Path) -> list[str]:
    """The cards of the board file ``board`` with moved comments that the file ``archive`` does not hold exactly."""
    if not (marks := marked(board)):
        return []
    try:
        with _archive(archive) as arch:
            return _lost(_held(arch, marks), marks)
    except (CommentsNotMoved, sqlite3.Error):
        return sorted(marks)


def bring_back_parents(conn: sqlite3.Connection, parents: Iterable[str], kind: str) -> None:
    """:func:`bring_back` before a link of ``kind`` to ``parents``: one that waits on them takes them into the scope."""
    from hermes_cli.kanban_db import GATING_LINK_KINDS

    if kind in GATING_LINK_KINDS:
        bring_back(conn, parents)


def bring_back(conn: sqlite3.Connection, cards: Optional[Iterable[str]], *, archive: Optional[Path] = None,
               required: bool = True) -> list[str]:
    """Write the moved comments of ``cards`` (None: of all) back, exactly, inside the caller's write transaction and before
    its own statement; with ``required`` also those of every card they require, which enter the scope with them. Nothing
    is written when one of them cannot be."""
    if not _has(conn, TABLE):
        return []
    if cards is not None:
        from hermes_cli.kanban_db_capture import linear_required_by

        marks = moved(conn, {c for card in cards for c in linear_required_by(conn, card)} if required else cards)
    else:
        marks = moved(conn)
    if not marks:
        return []
    path = archive or _path(conn).with_name(ARCHIVE_NAME)
    try:
        with _archive(path) as arch:
            held = _held(arch, marks)
    except (CommentsNotMoved, sqlite3.Error) as exc:
        raise CommentsNotMoved(f"the comments of {_names(marks)} were moved to {ARCHIVE_NAME}, which cannot be read "
                               f"({exc}): put that file back beside the board, then try again") from exc
    if lost := _lost(held, marks):
        raise CommentsNotMoved(f"the comments of {_names(lost)} were moved to {path}, which no longer holds them as they "
                               "were: put the right file back from a backup, then try again")
    _write_back(conn, [r for mine in held.values() for r in mine])   # those that were checked, not a second read
    conn.executemany(f"DELETE FROM {TABLE} WHERE task_id = ?", [(card,) for card in marks])
    return sorted(marks)


def _write_back(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Insert ``rows`` of the archive. Capture queues each for Linear; one that Linear holds as it is leaves the queue."""
    from hermes_cli import kanban_linear_checkpoint as cp

    here = dict(conn.execute("SELECT id, task_id FROM task_comments WHERE id IN (SELECT value FROM json_each(?))",
                             (json.dumps([r["id"] for r in rows]),)).fetchall())
    if used := sorted({r["task_id"] for r in rows if here.get(r["id"], r["task_id"]) != r["task_id"]}):
        raise CommentsNotMoved(f"a moved comment of {_names(used)} has the id of another card's comment on this board")
    rows = [r for r in rows if r["id"] not in here]   # one that is on the board already is the newer
    settled = cp.proven_comments(conn, rows)   # a dry run's copy has the receipts too
    if settled:   # what was queued before this, by a send or a check of its own, stays queued
        settled -= {int(key) for key, in conn.execute("SELECT key FROM kanban_capture_dirty WHERE kind = 'comment' AND key IN "
                                                      "(SELECT CAST(value AS TEXT) FROM json_each(?))", (json.dumps(sorted(settled)),))}
    columns = [r[1] for r in conn.execute("PRAGMA main.table_info(task_comments)")]
    for row in rows:
        cells = {k: v for k, v in known(row).items() if k in columns}
        conn.execute(f"INSERT INTO task_comments ({', '.join(cells)}) VALUES ({', '.join('?' * len(cells))})",
                     tuple(cells.values()))
    if settled:
        conn.executemany("DELETE FROM kanban_capture_dirty WHERE kind = 'comment' AND key = ?", [(str(cid),) for cid in settled])


def make_whole(copy: Path, archive: Path) -> None:
    """Write the moved comments back into ``copy``, a board file nobody uses yet. It keeps the revision it was copied at:
    the checkpoint knows a restored older file by it."""
    with contextlib.closing(connect_tracked(copy, isolation_level=None)) as conn:
        if not moved(conn):
            return
        conn.create_function("hermes_linear_checkpoint_dirty", 2, lambda *_: 1)   # no witness speaks of a copy
        conn.execute("BEGIN IMMEDIATE")
        captured = _has(conn, "kanban_capture_meta")
        revision = conn.execute("SELECT MAX(revision) FROM kanban_capture_meta").fetchone()[0] if captured else None
        bring_back(conn, None, archive=archive)   # on a refusal the close rolls back
        if revision is not None:
            conn.execute("UPDATE kanban_capture_meta SET revision = ?", (revision,))
            conn.execute("UPDATE kanban_capture_dirty SET generation = ? WHERE generation > ?", (revision, revision))
        conn.execute("COMMIT")


def whole_copy(source: Path, copy: Path) -> bool:
    """:func:`make_whole` for a backup of any database. False: its archive cannot be read, so ``copy`` lacks them."""
    if source.name == BOARD_NAME:
        try:
            make_whole(copy, source.resolve().with_name(ARCHIVE_NAME))
        except (CommentsNotMoved, sqlite3.Error) as exc:
            print(f"  ⚠ Backup: {source} was copied WITHOUT its moved comments: {exc}")
            _log.error("backup of %s lacks its moved comments: %s", source, exc)
            return False
    return True


def _served_board(archive: Path) -> Optional[Path]:
    """The board file beside ``archive`` that is under the recovery checkpoint or has moved comments. By what the file is,
    not its name: ``kanban.db`` can be a link to it."""
    from hermes_cli import kanban_linear_checkpoint as cp

    # Lock files are no boards. On macOS a held one (``gateway.lock``) would answer "locked", not "no database": there an
    # flock and SQLite's own lock exclude each other.
    for path in sorted(p for p in archive.parent.iterdir() if p.is_file() and p != archive and p.suffix != ".lock"):
        try:   # through sqlite only: closing a raw descriptor of a database drops this process's locks on it
            with contextlib.closing(connect_tracked(f"{path.as_uri()}?mode=ro", tracking_path=path, uri=True)) as conn:
                if cp._present(conn) or moved(conn):
                    return path
        except sqlite3.DatabaseError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_NOTADB:
                return path   # a locked or damaged database may be that board: the archive stays
    return None


def restore_refusal(src: Path, dst: Path) -> str:
    """Why the file ``src`` may not be restored as ``dst``; '' when it may."""
    archive = dst.resolve().with_name(ARCHIVE_NAME)
    try:
        if dst.name == ARCHIVE_NAME and archive.is_file() and (board := _served_board(archive)):
            return (f"it can hold the only copy of comments moved off {board}, which is under the Linear recovery "
                    f"checkpoint or lists such comments. To use the other file all the same, move {archive} away by hand "
                    "first, and keep it")
        if dst.name == BOARD_NAME and (lost := unheld(src, archive)):
            return (f"it lacks the comments of {_names(lost)}, which were moved to {ARCHIVE_NAME}, and the one in "
                    f"{archive.parent} does not hold them: put the right {ARCHIVE_NAME} there first")
    except (OSError, sqlite3.Error) as exc:
        return f"cannot tell which of its comments were moved: {exc}"
    return ""


def _names(cards: Iterable[str]) -> str:
    cards = sorted(cards)
    return ", ".join(cards[:5]) + (f" and {len(cards) - 5} more" if len(cards) > 5 else "")


# --- which cards --------------------------------------------------------------------------------------------------------
_IN_LINEAR = ("kanban_linear_out_sent", "kanban_linear_out_confirmed")
_NEEDED = (*_IN_LINEAR, "kanban_linear_out_excluded", "kanban_capture_dirty", "kanban_capture_retained")


def eligible(conn: sqlite3.Connection, before: int, cards: Optional[list[str]] = None) -> list[str]:
    """The cards of ``cards`` (None: of the board) whose comments may move, on the caller's snapshot."""
    from hermes_cli import kanban_db_capture as cap

    if missing := [name for name in _NEEDED if not _has(conn, name)]:
        raise CommentsNotMoved(f"the board has no {', '.join(missing)}: cannot tell which cards Linear holds")
    closed = ", ".join(repr(s) for s in cap._LINEAR_INACTIVE)
    held = [f"SELECT 1 FROM {t} s WHERE s.kind = 'card' AND s.key = t.id" for t in _IN_LINEAR]
    held += [f"SELECT 1 FROM task_comments c JOIN {t} s ON s.kind = 'comment' AND s.key = CAST(c.id AS TEXT) "
             "WHERE c.task_id = t.id" for t in _IN_LINEAR]
    if _has(conn, "linear_in_comments"):
        held.append("SELECT 1 FROM linear_in_comments i WHERE i.task_id = t.id")
    sql = (f"SELECT t.id FROM tasks t JOIN kanban_linear_out_excluded x ON x.card = t.id WHERE t.status IN ({closed}) "
           "AND typeof(t.completed_at) = 'integer' AND t.completed_at < ? "
           "AND EXISTS (SELECT 1 FROM task_comments c WHERE c.task_id = t.id) "
           "AND NOT EXISTS (SELECT 1 FROM task_links l JOIN tasks o ON o.id = l.child_id "
           f"WHERE l.parent_id = t.id AND o.status NOT IN ({closed}))"
           + "".join(f" AND NOT EXISTS ({one})" for one in held))
    if cards is None:
        out = cap.linear_excluded_cards(conn)
        return sorted([r[0] for r in conn.execute(sql, (before,)) if r[0] in out] + _in_linear(conn, before, None))
    found = [r[0] for r in conn.execute(sql + " AND t.id IN (SELECT value FROM json_each(?))", (before, json.dumps(cards)))]
    return sorted([card for card in found if not cap.linear_card_included(conn, card)] + _in_linear(conn, before, cards))


def _in_linear(conn: sqlite3.Connection, before: int, cards: Optional[list[str]]) -> list[str]:
    """Those of which Linear holds every comment on the board, by a read-back that equals its text now. A whole card or
    nothing of it: none with anything unsent or in conflict, the deletion of a comment or a link its issue carries too, with
    a comment in a further part of its issue
    (:mod:`hermes_cli.kanban_linear_parts`), one that a person wrote in Linear, or one sent masked."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_checkpoint as cp, kanban_linear_out as lo
    from hermes_cli.kanban_linear_parts import PLACED

    try:
        found = lo.linear_settings(conn)
    except lo.LinearOutRefused:   # its Linear state needs repair: what Linear holds is not known
        return []
    if found is None or not found[1].get(cp.AS_OF):
        return []
    closed = ", ".join(repr(s) for s in cap._LINEAR_INACTIVE)
    never = ["SELECT 1 FROM task_links l JOIN tasks o ON o.id = l.child_id WHERE l.parent_id = t.id "
             f"AND o.status NOT IN ({closed})",
             "SELECT 1 FROM kanban_capture_dirty d WHERE d.kind = 'card' AND d.key = t.id",
             "SELECT 1 FROM kanban_linear_out_conflict x WHERE x.kind = 'card' AND x.key = t.id",
             "SELECT 1 FROM task_comments c LEFT JOIN kanban_linear_out_confirmed f ON f.kind = 'comment' "
             f"AND f.key = CAST(c.id AS TEXT) LEFT JOIN {cp.PROOF} p ON p.kind = 'comment' AND p.key = f.key "
             "AND p.generation = f.generation WHERE c.task_id = t.id AND (p.key IS NULL "
             "OR EXISTS (SELECT 1 FROM kanban_capture_dirty d WHERE d.kind = 'comment' AND d.key = p.key) "
             "OR EXISTS (SELECT 1 FROM kanban_linear_out_conflict x WHERE x.kind = 'comment' AND x.key = p.key))",
             "SELECT 1 FROM kanban_capture_retained r WHERE r.task_id = t.id AND ("
             "EXISTS (SELECT 1 FROM kanban_capture_dirty d WHERE d.kind = 'comment' AND d.key = CAST(r.comment_id AS TEXT)) "
             "OR EXISTS (SELECT 1 FROM kanban_linear_out_conflict x WHERE x.kind = 'comment' AND x.key = CAST(r.comment_id AS TEXT)))"]
    never += [f"SELECT 1 FROM {table} o WHERE o.{column} = t.id{more}" for table, column, more in (
        (PLACED, "card", ""), ("linear_in_comments", "task_id", ""), ("kanban_linear_out_drift", "card", " AND o.stops"))
        if _has(conn, table)]
    only, params = ("", ()) if cards is None else (" AND t.id IN (SELECT value FROM json_each(?))", (json.dumps(cards),))
    out = cap.linear_excluded_cards(conn) if cards is None else {c for c in cards if not cap.linear_card_included(conn, c)}
    todo = [r[0] for r in conn.execute(
        "SELECT t.id FROM tasks t JOIN kanban_linear_out_confirmed k ON k.kind = 'card' AND k.key = t.id "
        f"WHERE t.status IN ({closed}) AND typeof(t.completed_at) = 'integer' AND t.completed_at < ? "
        "AND EXISTS (SELECT 1 FROM task_comments c WHERE c.task_id = t.id)"
        + "".join(f" AND NOT EXISTS ({one})" for one in never) + only, (before, *params)) if r[0] not in out]
    # A link goes to its child's issue, by the sender's own rule: one with an end out of scope waits there for good.
    unsent = {key.partition(">")[2] for key, in conn.execute(
        "SELECT d.key FROM kanban_capture_dirty d LEFT JOIN kanban_linear_out_confirmed c USING (kind, key) "
        "WHERE d.kind = 'link' AND (c.generation IS NULL OR c.generation < d.generation) "
        "AND substr(d.key, instr(d.key, '>') + 1) IN (SELECT value FROM json_each(?))", (json.dumps(todo),)).fetchall()
        if lo.link_scope(conn, key, excluded=out if cards is None else None, allow_removed=True) != lo.LINK_WITHHELD}
    todo = [card for card in todo if card not in unsent]
    good = []
    for i in range(0, len(todo), BATCH):
        rows = [dict(zip(("id", "task_id", "author", "body", "created_at"), tuple(r))) for r in conn.execute(
            "SELECT id, task_id, author, body, created_at FROM task_comments WHERE task_id IN (SELECT value FROM json_each(?))",
            (json.dumps(todo[i:i + BATCH]),))]
        proven = cp.proven_comments(conn, rows)
        good += set(todo[i:i + BATCH]) - {r["task_id"] for r in rows if r["id"] not in proven}
    return good


# --- the move ----------------------------------------------------------------------------------------------------------
def _checked(conn: sqlite3.Connection, before: int, now: int) -> None:
    from hermes_cli import kanban_linear_checkpoint as cp

    if before > now - MIN_DAYS * 86400:
        raise CommentsNotMoved(f"only cards closed at least {MIN_DAYS} days ago")
    if not cp._present(conn):
        raise CommentsNotMoved("this board is not under the Linear recovery checkpoint; the retention job moves its comments")
    try:
        cp._guard_intact(conn)
    except cp.CheckpointError as exc:
        raise CommentsNotMoved(str(exc)) from exc


def _move_batch(conn: sqlite3.Connection, arch: sqlite3.Connection, cards: list[str], before: int, now: int, *,
                copy: bool) -> dict:
    """``copy``: commit to the archive what it lacks of the batch; the board is only read, nothing on it is locked. Then
    without it, inside the board's write transaction: delete what the archive has; nothing is written to the archive."""
    by_card: dict[str, list[dict]] = {}
    for row in exact_rows(conn, "SELECT * FROM task_comments WHERE task_id IN (SELECT value FROM json_each(?)) ORDER BY id",
                          (json.dumps(eligible(conn, before, cards)),)):
        by_card.setdefault(str(row["task_id"]), []).append(row)
    marks = moved(conn, by_card)
    there = archived_comments(arch, [r["id"] for rows in by_card.values() for r in rows])
    skipped = dict.fromkeys(_lost(_held(arch, marks), marks), "the archive no longer holds its earlier comments as they were")
    for card, rows in by_card.items():
        if any(isinstance(v, bytes) for r in rows for v in r.values()):
            skipped[card] = "a comment is not exact text"
        elif any(r["id"] in there and known(there[r["id"]]) != known(r) for r in rows):
            skipped[card] = "the archive has another text under one of its comment ids"   # maybe the only copy of that one
    if copy:
        rows = [r for card, mine in by_card.items() if card not in skipped for r in mine if r["id"] not in there]
        if rows:
            _store(arch, list(rows[0]), rows, now)
            if {k: known(v) for k, v in archived_comments(arch, [r["id"] for r in rows]).items()} != {r["id"]: known(r) for r in rows}:
                raise CommentsNotMoved("the archive did not read back what was written to it; nothing of this batch was moved")
        return {}
    for card, mine in by_card.items():
        if any(r["id"] not in there for r in mine):
            skipped.setdefault(card, "it got a comment during the move: run it again")
    rows = [r for card, mine in by_card.items() if card not in skipped for r in mine]
    if rows:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (task_id TEXT PRIMARY KEY, ids TEXT NOT NULL, "
                     "sha256 TEXT NOT NULL, moved_at INTEGER NOT NULL)")
        gone = json.dumps([r["id"] for r in rows])
        conn.execute("DELETE FROM task_comments WHERE id IN (SELECT value FROM json_each(?))", (gone,))
        conn.execute("DELETE FROM kanban_capture_retained WHERE comment_id IN (SELECT value FROM json_each(?))", (gone,))
        conn.execute("DELETE FROM kanban_capture_dirty WHERE kind = 'comment' AND key IN "
                     "(SELECT CAST(value AS TEXT) FROM json_each(?))", (gone,))
        for card in by_card.keys() - skipped.keys():
            ids = sorted({*marks.get(card, ([], ""))[0], *(r["id"] for r in by_card[card])})
            conn.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?)",
                         (card, json.dumps(ids, separators=(",", ":")), digest(archived_comments(arch, ids).values()), now))
    return {"cards": len(by_card) - len(skipped), "comments": len(rows), "skipped": skipped,
            "bytes": sum(len(str(r["body"]).encode()) for r in rows)}


def _patiently(attempt: Callable[[], Any], so_far: dict) -> Any:
    """``attempt()``, again after a pause while a file is locked; refused by name after ``GIVE_UP_S``. A failed attempt
    has rolled back, so no lock is held in the pause."""
    until = time.monotonic() + GIVE_UP_S
    while True:
        try:
            return attempt()
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc):
                raise
            if time.monotonic() >= until:
                raise CommentsNotMoved(f"{BUSY}: the board or {ARCHIVE_NAME} stayed locked by others for {GIVE_UP_S} s "
                                       f"({exc}). {so_far['comments']} comment(s) of {so_far['cards']} card(s) were moved, "
                                       "the others are still on the board: run it again") from exc
        time.sleep(PAUSE_S)


def move(conn: sqlite3.Connection, before: int, *, batch: int = BATCH, now: Optional[int] = None) -> dict[str, Any]:
    """Move the comments of every eligible card closed before ``before``, ``batch`` cards in one write transaction. First
    drop the tables of earlier enrollments that nothing reads any more (:func:`kanban_linear_checkpoint.drop_spent`)."""
    from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp

    now = int(time.time()) if now is None else now
    _checked(conn, before, now)
    out: dict[str, Any] = {"eligible": 0, "cards": 0, "comments": 0, "bytes": 0, "skipped": {}, "dropped": []}

    def drop() -> list[str]:
        with kb.write_txn(conn):
            return cp.drop_spent(conn)

    out["dropped"] = _patiently(drop, out)
    todo = eligible(conn, before)
    out["eligible"] = len(todo)
    if todo:
        with _archive(_path(conn).with_name(ARCHIVE_NAME), write=True) as arch:
            for i in range(0, len(todo), batch):
                def attempt(cards=todo[i:i + batch]) -> dict:
                    _move_batch(conn, arch, cards, before, now, copy=True)
                    with kb.write_txn(conn):
                        return _move_batch(conn, arch, cards, before, now, copy=False)

                if i:
                    time.sleep(PAUSE_S)
                done = _patiently(attempt, out)
                out["skipped"].update(done.pop("skipped"))
                for key, n in done.items():
                    out[key] += n
    return out


# --- a second enrolment ------------------------------------------------------------------------------------------------
ENROL_MISSING = "linear_enrol_comment_missing"


def _enrol_plan(conn: sqlite3.Connection, board: Optional[str]) -> tuple[list[str], list[dict], dict[int, str], str]:
    """What an earlier enrolment gave a Linear id and the board has no text of: ``(cards to bring back, other rows of the
    archive to write back, {comment that is lost: its card}, why the archive cannot be read)``."""
    from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp

    # Whose each is: deleted while enrolled (the checkpoint takes those over), or still in the table. Either is of use
    # only while its card is on the board: capture reads a comment without its card as gone.
    card_of = dict(r for name in cp.retained_before(conn) for r in conn.execute(f'SELECT comment_id, task_id FROM "{name}"'))
    card_of |= dict(tuple(r) for r in conn.execute(
        "SELECT c.id, c.task_id FROM kanban_linear_out_sent s JOIN task_comments c ON c.id = CAST(s.key AS INTEGER) "
        "WHERE s.kind = 'comment'"))
    here = {card for card, in conn.execute("SELECT id FROM tasks")}
    gone = {int(key) for key, in conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind = 'comment'")
            if card_of.get(int(key)) not in here}
    if not gone:
        return [], [], {}, ""
    marks = {card: mark for card, mark in moved(conn).items() if not gone.isdisjoint(mark[0])}
    try:
        with _archive(kb.kanban_db_path(board).resolve().with_name(ARCHIVE_NAME)) as arch:
            bad, held, why = set(_lost(_held(arch, marks), marks)), archived_comments(arch, sorted(gone)), ""
    except (CommentsNotMoved, sqlite3.Error) as exc:
        bad, held, why = set(marks), {}, f"{ARCHIVE_NAME} cannot be read ({exc})"
    mark_of = {cid: card for card, (ids, _) in marks.items() for cid in ids}
    # The retention job's own move names no card, and the archive may be another board's: only a receipt here says whose it is.
    others = [held[cid] for cid in sorted(gone - mark_of.keys()) if cid in held and held[cid]["task_id"] in here
              and not any(isinstance(v, bytes) for v in held[cid].values())]
    proven = cp.proven_before(conn, others)
    others = [r for r in others if r["id"] in proven]
    lost = gone - {cid for cid, card in mark_of.items() if card not in bad} - {r["id"] for r in others}
    return sorted(marks.keys() - bad), others, {cid: mark_of.get(cid) or card_of.get(cid) or (
        str(held[cid]["task_id"]) if cid in held else "unknown") for cid in sorted(lost)}, why


def enrol_refusal(conn: sqlite3.Connection, board: Optional[str]) -> str:
    """t_48f28107: why ``board`` may not go on with what an earlier enrolment put in Linear, a line per card; '' when it
    may. Its id map names comments whose text neither the board nor the archive beside it has. No sync could read such a
    comment back, so no checkpoint would ever confirm. Its id is not dropped instead: Linear still has the comment, and a
    rebuild refuses a checkpoint without it. ``conn`` may be a dry run's copy; the archive is the one beside the board."""
    _, _, lost, why = _enrol_plan(conn, board)
    return _names_lost(conn, lost, why) if lost else ""


def _names_lost(conn: sqlite3.Connection, lost: dict[int, str], why: str) -> str:
    here = {card for card, in conn.execute("SELECT id FROM tasks")}
    cards: dict[str, list[int]] = {}
    for cid, card in lost.items():
        cards.setdefault(card, []).append(cid)
    lines = [f"{ENROL_MISSING}:{card}/{ids[0]}" + (f" and {len(ids) - 1} more" if len(ids) > 1 else "")
             for card, ids in sorted(cards.items())]
    deleted = [key for key, in conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind = 'card'") if key not in here]
    return "\n".join([
        f"refused ({ENROL_MISSING}): {len(lost)} comment(s) an earlier enrolment gave a Linear id are not on this board, or "
        f"their card is not, so no checkpoint could confirm; nothing enrolled, nothing sent. "
        f"{why or f'{ARCHIVE_NAME} does not hold them for a card of this board'}: write them back to the board with their "
        "card, or put the right archive beside it (from a backup), then try again", *lines[:20],
        *([f"and {len(lines) - 20} more card(s)"] if len(lines) > 20 else []),
        *([f"cards deleted from the board since: {_names(deleted)}"] if deleted else [])])


def enrol_restore(conn: sqlite3.Connection, board: Optional[str]) -> None:
    """Inside the transaction that enrols ``board`` again, before its snapshot: the comments Linear holds are on the board.
    Refused as :func:`enrol_refusal` says."""
    from hermes_cli import kanban_db as kb, kanban_linear_out as lo

    cards, others, lost, why = _enrol_plan(conn, board)
    if lost:
        raise lo.LinearOutRefused(ENROL_MISSING, _names_lost(conn, lost, why))
    if cards:
        bring_back(conn, cards, required=False, archive=kb.kanban_db_path(board).resolve().with_name(ARCHIVE_NAME))
    _write_back(conn, others)


def require_attributed(conn: sqlite3.Connection) -> None:
    """Refuse ``linear-sync --attribution-upgrade``, which reads comments off the board, while Linear holds a moved one
    without author and time."""
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo

    sent = {int(key) for key, in conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind = 'comment'")}
    marks = {card: mark for card, mark in moved(conn).items() if not sent.isdisjoint(mark[0]) and lo.included(conn, card)}
    if not marks:
        return
    try:
        with _archive(_path(conn).with_name(ARCHIVE_NAME)) as arch:
            held = _held(arch, marks)
    except (CommentsNotMoved, sqlite3.Error) as exc:
        raise CommentsNotMoved(f"the comments of {_names(marks)} are in {ARCHIVE_NAME}, which cannot be read ({exc})") from exc
    rows = [r for mine in held.values() for r in mine]
    proven = cp.proven_comments(conn, rows, attributed=True)
    if cards := {*_lost(held, marks), *(r["task_id"] for r in rows if r["id"] not in proven)}:
        raise CommentsNotMoved(f"the comments of {_names(cards)} are in {ARCHIVE_NAME}, and Linear holds them without author "
                               "and time: run `hermes kanban comment-archive restore --all`, then again")


# --- the verb ----------------------------------------------------------------------------------------------------------
def setup_parser(p) -> None:
    sub = p.add_subparsers(dest="ca_action", required=True)
    run = sub.add_parser("run", help="Move them, and print the counts as JSON")
    run.add_argument("--closed-before", type=int, metavar="EPOCH",
                     help=f"Only cards closed before this time, at least {MIN_DAYS} days ago (default: {MIN_DAYS} days ago)")
    run.add_argument("--dry-run", action="store_true", help="Only count them")
    back = sub.add_parser("restore", help="Write moved comments back to the board, exactly as they were")
    back.add_argument("task_ids", nargs="*", metavar="CARD")
    back.add_argument("--all", action="store_true", help="Of every card")
    whole = sub.add_parser("whole", help="Write the moved comments into a copy of a board, so it needs no archive")
    whole.add_argument("copy", metavar="COPY", help="The copy; a board in use is refused")
    whole.add_argument("--archive", required=True, metavar="PATH", help=f"The {ARCHIVE_NAME} of the board it was copied from")
    for q in (run, back):
        q.add_argument("--db", metavar="PATH", help="Refuse unless this is the board's file")


def _whole(copy: Path, archive: Path) -> dict:
    if copy.name == BOARD_NAME or copy.with_name(ARCHIVE_NAME).exists():
        raise CommentsNotMoved(f"{copy} is a board in use, not a copy")
    cards = len(marked(copy))
    make_whole(copy, archive)
    return {"copy": str(copy), "cards": cards}


def verb(args) -> int:
    from hermes_cli import kanban as kc, kanban_db as kb, kanban_db_connect as kbc

    if refusal := kc._web_chat_child_refusal("comment-archive"):
        return kc._err(refusal)
    try:
        if args.ca_action == "whole":
            print(json.dumps(_whole(Path(args.copy).resolve(), Path(args.archive))))
            return 0
        path = kb.kanban_db_path().resolve()   # asked before anything opens it: that can create or migrate it
        if args.db and Path(args.db).resolve() != path:
            raise CommentsNotMoved(f"the board here is {path}, not {args.db}")
        before = getattr(args, "closed_before", None)
        if before is None:
            before = int(time.time()) - MIN_DAYS * 86400
        with kbc.connect_closing(readonly=getattr(args, "dry_run", False)) as conn:
            if args.ca_action == "restore":
                if bool(args.task_ids) == args.all:
                    return kc._err("kanban: comment-archive restore: name cards, or --all", 2)
                with kb.write_txn(conn):
                    got: Any = {"restored": bring_back(conn, args.task_ids or None, required=False)}
            elif args.dry_run:
                _checked(conn, before, int(time.time()))
                cards = eligible(conn, before)
                got = {"eligible": len(cards), "comments": conn.execute(
                    "SELECT COUNT(*) FROM task_comments WHERE task_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(cards),)).fetchone()[0]}
            else:
                got = move(conn, before)
    except (CommentsNotMoved, OSError, sqlite3.Error) as exc:
        return kc._err(f"kanban: comment-archive: {exc}", 2)
    print(json.dumps({"db": str(path), **got}))
    return 0
