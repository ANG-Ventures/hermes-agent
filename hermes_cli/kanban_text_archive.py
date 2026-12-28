"""Move the comments and body text of long-closed, local-only cards of a Linear board to ``kanban-archive.db``.

``hermes kanban text-archive`` (t_881a366b, ruling t_881a366b-guarded-text = A). A board under the Linear recovery
checkpoint refuses a raw writer's change to a comment or a body, so the fleet retention job cannot move them. This
does, in the runtime, for cards that are provably no part of what Linear mirrors or a rebuild restores. Off unless the
board owner's ``kanban.linear.boards.<slug>.local_text_archive`` is ``true``; ``restore`` always works.

Nothing is deleted before its exact copy is committed in the archive and read back equal under the board's write lock.
The card row stays, with a shorter body its caller gives (:data:`STUB_MARK` in it). :data:`TABLE` on the board says
what is archived. Deleting a row there IS the restore: a trigger writes the exact body and comments back, in that
transaction, through functions only a runtime connection has. An archive that cannot be read, or whose bytes do not match
the digest, refuses it. The runtime restores a card and what it descends from before it takes the card out of
``done``/``archived`` or links a child to it (:func:`bring_back`), so a card that enters Linear's scope is whole before
anything is sent. Another writer that tries either on an archived card is refused by a trigger that names the command.
That refusal calls no function: SQLite compiles every trigger a statement could fire, so a function there would stop a
raw writer's change to any card. No trigger of this board but the restore may delete from :data:`TABLE`.

On a board that is not on Linear the fleet's retention job shortens bodies itself (hermes-home
scripts/kanban-events-retention.py). It writes the same two tables, so the readers and ``restore`` here serve both.

A card is eligible (:func:`eligible`) only when every condition holds; what is unknown refuses:

* closed (``done``/``archived``) before the cutoff, and its newest comment older than the cutoff too;
* named by the enrollment's exclusion table and outside the live cohort (:data:`cap.LINEAR_EXCLUDED_SELECT`);
* no Linear table, of this enrollment or an earlier one, names the card, a comment or a link of it (:func:`_held`).
  A Linear table this module does not know refuses the whole run;
* no link, of any kind and in either direction, to a card that is open, in scope or missing; nobody works in its
  workspace; no claim, open run, open obligation, wait, wake or close condition;
* no subscriber with an unread event, and every comment below the caller's lowest comment cursor.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from hermes_cli.kanban_archive_read import ARCHIVE_NAME, BODIES, STUB_MARK, TEXT_TABLE as TABLE
from hermes_cli.sqlite_safe_read import connect_tracked

KEY = "local_text_archive"
MIN_DAYS = 14
BATCH = 500
_CLOSED = "('done','archived')"


class TextArchiveRefused(RuntimeError):
    """Nothing (more) was moved; the message says why."""


def digest(value: Any) -> str:
    if isinstance(value, bytes):
        return hashlib.sha256(value).hexdigest()
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, sort_keys=True, default=bytes.hex)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _comments_digest(rows: list[dict]) -> str:
    """Over every stored value; a NULL is left out, so a column added later changes nothing. No comment: ''."""
    return "" if not rows else digest([{k: v for k, v in row.items() if v is not None} for row in sorted(rows, key=lambda r: r["id"])])


# --- the archive file ---------------------------------------------------------------------------------------------
def _exact(raw: bytes) -> Any:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def _dicts(conn: sqlite3.Connection, sql: str, params: Iterable = ()) -> list[dict]:
    """The rows as stored. A board connection reads undecodable text with U+FFFD in it; here such a cell is ``bytes``, as
    a blob is, and :func:`_read` leaves its card whole."""
    was, conn.text_factory = conn.text_factory, _exact
    try:
        cur = conn.execute(sql, tuple(params))
        names = [d[0] for d in cur.description]
        return [dict(zip(names, tuple(row))) for row in cur.fetchall()]
    finally:
        conn.text_factory = was


def _marks(items: Iterable) -> str:
    return ",".join("?" * len(list(items)))


@contextlib.contextmanager
def _archive(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    if not write and not path.is_file():
        raise TextArchiveRefused(f"{path} is missing")
    conn = connect_tracked(f"{path.resolve().as_uri()}?mode={'rwc' if write else 'ro'}", tracking_path=path.resolve(),
                           uri=True, timeout=60, isolation_level=None)
    try:
        if write:
            conn.execute("PRAGMA synchronous=FULL")   # the copy must be on disk before the board lets go of its own
        yield conn
    finally:
        conn.close()


def _archived_comments(arch: sqlite3.Connection, ids: list[int]) -> list[dict]:
    rows: list[dict] = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        rows += _dicts(arch, f"SELECT * FROM task_comments WHERE id IN ({_marks(part)})", part)
    for row in rows:
        row.pop("moved_at", None)
    return rows


def _store(arch: sqlite3.Connection, columns: list[str], comments: list[dict], bodies: list[tuple], now: int) -> None:
    """Commit exact copies. ``task_comments`` has the layout of the retention job's move, so its readers see them."""
    arch.execute("BEGIN IMMEDIATE")
    try:
        arch.execute("CREATE TABLE IF NOT EXISTS task_comments (id INTEGER PRIMARY KEY, "
                     f"{', '.join(c for c in columns if c != 'id')}, moved_at INTEGER NOT NULL)")
        arch.execute("CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments(task_id)")
        have = {r[1] for r in arch.execute("PRAGMA table_info(task_comments)")}
        for column in columns:
            if column not in have:
                arch.execute(f"ALTER TABLE task_comments ADD COLUMN {column}")
        arch.execute(f"CREATE TABLE IF NOT EXISTS {BODIES} (task_id TEXT PRIMARY KEY, body TEXT NOT NULL, "
                     "sha256 TEXT NOT NULL, stub TEXT NOT NULL, moved_at INTEGER NOT NULL)")
        arch.executemany(
            f"INSERT OR REPLACE INTO task_comments ({', '.join(columns)}, moved_at) VALUES ({_marks(columns)}, ?)",
            [(*(row[c] for c in columns), now) for row in comments])
        arch.executemany(f"INSERT OR REPLACE INTO {BODIES} (task_id, body, sha256, stub, moved_at) "
                         "VALUES (?, ?, ?, ?, ?)", [(*b, now) for b in bodies])
        arch.execute("COMMIT")
    except BaseException:
        if arch.in_transaction:
            arch.execute("ROLLBACK")
        raise


# --- the board's own restore ----------------------------------------------------------------------------------------
def bind(conn: sqlite3.Connection, db: Path) -> None:
    """The two functions the restore trigger calls. Every runtime connection gets them; a raw one has none, and
    SQLite then refuses the statement that would need them."""
    path, last = db.with_name(ARCHIVE_NAME), {}

    def refusing(fn):
        def call(*args):
            try:
                return fn(*args)
            except Exception as exc:
                setattr(conn, "_hermes_checkpoint_refusal", f"archived text of {args[0]}: {exc}")   # write_txn says it
                raise
        return call

    def body(task_id, sha256):
        with _archive(path) as arch:
            row = arch.execute(f"SELECT CAST(body AS BLOB) FROM {BODIES} WHERE task_id = ?", (task_id,)).fetchone()
        if row is None or digest(row[0]) != sha256:
            raise TextArchiveRefused(f"{ARCHIVE_NAME} does not hold its exact body")
        return row[0].decode("utf-8")

    def comment(task_id, ids, sha256, comment_id, column):
        if last.get("key") != (task_id, sha256):
            with _archive(path) as arch:
                rows = _archived_comments(arch, json.loads(ids))
            if _comments_digest(rows) != sha256:
                raise TextArchiveRefused(f"{ARCHIVE_NAME} does not hold its exact comments")
            last.update(key=(task_id, sha256), rows={row["id"]: row for row in rows})
        return last["rows"][comment_id].get(column)

    conn.create_function("hermes_archived_body", 2, refusing(body))
    conn.create_function("hermes_archived_comment", 5, refusing(comment))


_UP = ("(WITH RECURSIVE up(id) AS ({} UNION SELECT l.parent_id FROM task_links l JOIN up ON l.child_id = up.id) "
       "SELECT id FROM up)")


def _triggers(columns: list[str]) -> dict[str, str]:
    def refuse(name: str, event: str, card: str, when: str = "") -> str:
        return (f"CREATE TRIGGER {TABLE}_{name} BEFORE {event} WHEN {when}EXISTS (SELECT 1 FROM {TABLE} WHERE task_id IN "
                f"{_UP.format('SELECT ' + card)}) BEGIN SELECT RAISE(ABORT, 'this card, or one it descends from, has "
                "archived text: hermes kanban text-archive restore <card> first'); END")
    values = ", ".join(f"hermes_archived_comment(OLD.task_id, OLD.comments, OLD.comments_sha256, j.value, '{c}')"
                       for c in columns)
    return {
        f"{TABLE}_restore": (
            f"CREATE TRIGGER {TABLE}_restore AFTER DELETE ON {TABLE} "
            "WHEN EXISTS (SELECT 1 FROM tasks WHERE id = OLD.task_id) BEGIN "
            "UPDATE tasks SET body = hermes_archived_body(OLD.task_id, OLD.body_sha256) "
            "WHERE id = OLD.task_id AND OLD.body_sha256 IS NOT NULL; "
            f"INSERT INTO task_comments ({', '.join(columns)}) SELECT {values} FROM json_each(OLD.comments) j; END"),
        f"{TABLE}_status": refuse("status", "UPDATE OF status ON tasks", "NEW.id",
                                  f"OLD.status IN {_CLOSED} AND NEW.status NOT IN {_CLOSED} AND "),
        f"{TABLE}_link": refuse("link", "INSERT ON task_links", "NEW.parent_id"),
        f"{TABLE}_relink": refuse("relink", "UPDATE OF parent_id, child_id ON task_links", "NEW.parent_id"),   # a kind adds no link
        # An edit of the short body would leave the original behind it: restore first (kanban_db.edit_task does).
        f"{TABLE}_body": (
            f"CREATE TRIGGER {TABLE}_body BEFORE UPDATE OF body ON tasks WHEN NEW.body IS NOT OLD.body AND EXISTS "
            f"(SELECT 1 FROM {TABLE} WHERE task_id = OLD.id AND body_sha256 IS NOT NULL) BEGIN "
            "SELECT RAISE(ABORT, 'the body of this card is archived: hermes kanban text-archive restore <card> first'); "
            "END"),
    }


def _has(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _columns(conn: sqlite3.Connection) -> list[str]:
    return [r[1] for r in conn.execute("PRAGMA main.table_info(task_comments)")]


def _install(conn: sqlite3.Connection, columns: list[str], only: Iterable[str] = ()) -> None:
    """Inside the caller's write transaction. A column added to the comments since is taken into the triggers."""
    conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (task_id TEXT PRIMARY KEY, body_sha256 TEXT, "
                 "comments TEXT NOT NULL, comments_sha256 TEXT NOT NULL, archived_at INTEGER NOT NULL)")
    have = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())
    for name, sql in _triggers(columns).items():
        if have.get(name) != sql and (not only or name in only):
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(sql)


def _edited(conn: sqlite3.Connection, card: str) -> bool:
    """Has the short body been replaced since? A raw writer can do that on a board that has no trigger of this module.
    An archive that does not answer, or holds another body than the board says, is no yes: the restore then refuses."""
    path = Path(next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")).with_name(ARCHIVE_NAME)
    try:
        with _archive(path) as arch:
            row = arch.execute(f"SELECT stub, CAST(body AS BLOB) FROM {BODIES} WHERE task_id = ?", (card,)).fetchone()
    except (TextArchiveRefused, sqlite3.Error):
        return False
    return row is not None and conn.execute(
        f"SELECT 1 FROM tasks t JOIN {TABLE} a ON a.task_id = t.id WHERE t.id = ? AND t.body IS NOT ? AND a.body_sha256 = ?",
        (card, row[0], digest(row[1]))).fetchone() is not None


def restore(conn: sqlite3.Connection, cards: Optional[Iterable[str]] = None) -> list[str]:
    """Write the exact text of ``cards`` (None: all, then the table and its triggers go too) back to the board, inside
    the caller's write transaction. Returns the cards that had any archived."""
    if not _has(conn, TABLE):
        return []
    held = [r[0] for r in conn.execute(f"SELECT task_id FROM {TABLE} ORDER BY task_id")]
    todo = held if cards is None else sorted(set(cards).intersection(held))
    if todo:   # the retention job of a board that is not on Linear leaves no trigger
        _install(conn, _columns(conn), only=(f"{TABLE}_restore",))
    for card in todo:
        if _edited(conn, card):   # that text is newer than the archived one, and stays
            conn.execute(f"UPDATE {TABLE} SET body_sha256 = NULL WHERE task_id = ?", (card,))
        conn.execute(f"DELETE FROM {TABLE} WHERE task_id = ?", (card,))
    if cards is None:
        for name in _triggers(_columns(conn)):
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(f"DROP TABLE {TABLE}")
    return todo


def bring_back(conn: sqlite3.Connection, *cards: str) -> None:
    """Restore ``cards`` and everything they descend from, inside the caller's write transaction and before its own
    statement: one of them is about to be open, or to get a child."""
    if _has(conn, TABLE):
        restore(conn, [r[0] for r in conn.execute(
            f"SELECT task_id FROM {TABLE} WHERE task_id IN {_UP.format('SELECT value FROM json_each(?)')}",
            (json.dumps(cards),))])


# --- which cards -----------------------------------------------------------------------------------------------------
_LINEAR_TABLE = re.compile(r"(?:kanban_linear|linear_in|kanban_capture)_")
_EARLIER = re.compile(r"_unenrolled_[0-9a-f]{32}")
# Name no card, or every card whatever its scope: the exclusions themselves, the capture queue, an enrollment's one row,
# rows keyed by a Linear object (its id is in ``_sent`` too), hashes of secret values.
_NAMES_NO_CARD = {"kanban_linear_out_excluded", "kanban_capture_dirty", "kanban_capture_meta", "kanban_linear_out_meta",
                  "kanban_linear_out_format", "kanban_linear_out_stored", "kanban_linear_out_issue_ack",
                  "kanban_linear_out_secret_known", "kanban_linear_out_part_gate", "kanban_linear_out_drift_at",
                  "kanban_linear_checkpoint_local", "linear_in_state", "linear_in_watermarks", "kanban_linear_in_state"}


def _held(conn: sqlite3.Connection, ids: list[str]) -> set[str]:
    """The cards of ``ids`` a Linear table names, themselves or by a comment or a link of theirs."""
    want = set(ids)
    of = {str(r[0]): r[1] for r in conn.execute(
        "SELECT id, task_id FROM task_comments WHERE task_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))}
    keys, held = json.dumps([*want, *of]), set()
    for name, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        base = _EARLIER.sub("", name)
        if not _LINEAR_TABLE.match(name) or base in _NAMES_NO_CARD:
            continue
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info("{name}")')}
        names = columns.intersection(("card", "task_id", "key", "child", "blocker"))
        if not names:
            raise TextArchiveRefused(f"unknown Linear table {name}: cannot tell which cards it holds")
        for column in names:
            for key, in conn.execute(f'SELECT DISTINCT {column} FROM "{name}" WHERE {column} IN '
                                     f"(SELECT value FROM json_each(?)) OR instr({column}, '>') > 0", (keys,)):
                held.update(want.intersection(key.split(">")) if ">" in key else {of.get(key, key)})
    return held & want


_NEEDED = ("tasks", "task_comments", "task_links", "task_runs", "task_events", "kanban_notify_subs", "obligations",
           "owed_wakes", "task_waits", "close_conditions", "kanban_linear_out_excluded", "kanban_linear_out_sent",
           "kanban_linear_out_confirmed", "kanban_linear_out_meta", "kanban_capture_dirty", "kanban_capture_retained")
_QUIET = f"""
SELECT t.id FROM tasks t WHERE t.id IN (SELECT value FROM json_each(:ids)) AND t.status IN {_CLOSED}
 AND typeof(t.completed_at) = 'integer' AND t.completed_at < :cut
 AND t.claim_lock IS NULL AND t.worker_pid IS NULL AND t.current_run_id IS NULL
 AND NOT EXISTS (SELECT 1 FROM task_runs r WHERE r.task_id = t.id AND r.ended_at IS NULL)
 AND NOT EXISTS (SELECT 1 FROM task_comments c WHERE c.task_id = t.id
                 AND NOT (typeof(c.created_at) = 'integer' AND c.created_at < :cut AND c.id < :below))
 AND NOT EXISTS (SELECT 1 FROM kanban_notify_subs s JOIN task_events e ON e.task_id = s.task_id
                 WHERE s.task_id = t.id AND e.id > s.last_event_id)
 AND NOT EXISTS (SELECT 1 FROM obligations o WHERE o.task_id = t.id AND o.state NOT IN ('resolved', 'superseded'))
 AND NOT EXISTS (SELECT 1 FROM owed_wakes w WHERE w.task_id = t.id AND w.state NOT IN ('handled', 'dropped', 'dead'))
 AND NOT EXISTS (SELECT 1 FROM task_waits w WHERE w.task_id = t.id)
 AND NOT EXISTS (SELECT 1 FROM close_conditions w WHERE w.task_id = t.id AND w.state NOT IN ('met', 'waived'))
"""


def eligible(conn: sqlite3.Connection, *, cut: int, comments_below: int, ids: Optional[list[str]] = None) -> list[str]:
    """The cards of ``ids`` (None: of the board) that may be archived, on the caller's snapshot. See the module."""
    from hermes_cli import kanban_db_capture as cap

    missing = [name for name in _NEEDED if not _has(conn, name)]
    if missing:
        raise TextArchiveRefused(f"the board has no {', '.join(missing)}: cannot tell which cards are local only")
    out = cap.linear_excluded_cards(conn)
    if ids is None:
        ids = [r[0] for r in conn.execute(f"SELECT id FROM tasks WHERE status IN {_CLOSED} AND completed_at < ?", (cut,))]
    ids = [card for card in ids if card in out]
    status = dict(conn.execute("SELECT id, status FROM tasks").fetchall())
    needed = {r[0] for r in conn.execute(f"SELECT workspace_of FROM tasks WHERE workspace_of IS NOT NULL "
                                         f"AND status NOT IN {_CLOSED}")}
    for parent, child in conn.execute("SELECT parent_id, child_id FROM task_links"):
        for card, other in ((parent, child), (child, parent)):
            if other not in out or status.get(other) not in ("done", "archived"):
                needed.add(card)
    ids, good = [card for card in ids if card not in needed], []
    for i in range(0, len(ids), 2000):
        part = [r[0] for r in conn.execute(_QUIET, {"ids": json.dumps(ids[i:i + 2000]), "cut": cut,
                                                    "below": comments_below})]
        held = _held(conn, part)
        good += [card for card in part if card not in held]
    return sorted(good)


# --- the run ---------------------------------------------------------------------------------------------------------
def _switched_on(conn: sqlite3.Connection) -> str:
    from hermes_cli import kanban_linear_out as lo

    try:
        found = lo.linear_settings(conn)
    except lo.LinearOutRefused as exc:
        raise TextArchiveRefused(str(exc)) from exc
    if found is None:
        raise TextArchiveRefused("this board is not enrolled for Linear; the retention job moves its text")
    board, settings, _ = found
    if not settings.get(KEY):
        raise TextArchiveRefused(f"off: kanban.linear.boards.{board}.{KEY} is not true")
    return board


def _certified(conn: sqlite3.Connection) -> None:
    """The recovery checkpoint is there, clean and of a named moment (``checkpoint_as_of``: without it the first batch's own
    write would leave it pending), so nothing sent is unaccounted for. Caller holds the sync lock."""
    from hermes_cli import kanban_linear_checkpoint as cp

    try:
        cp._guard_intact(conn)
        witness = cp.read(cp._path(cp._bound(conn)[0]))
    except (cp.CheckpointError, OSError) as exc:
        raise TextArchiveRefused(f"the Linear recovery checkpoint cannot be read: {exc}") from exc
    if witness is None or witness["state"] != "clean" or cp.AS_OF not in witness:
        raise TextArchiveRefused("the Linear recovery checkpoint is not clean as of its last sync (kanban.linear.boards.<slug>."
                                 "checkpoint_as_of); run again after the next linear-sync")


def _stub_ok(body: Any, given: Optional[dict]) -> bool:
    """Is the caller's short body one of exactly this text?"""
    return (isinstance(body, str) and given is not None and STUB_MARK not in body and digest(body) == given["sha256"]
            and STUB_MARK in given["stub"] and len(given["stub"].encode()) < len(body.encode()))


def _read(conn: sqlite3.Connection, ids: list[str], stubs: dict[str, dict]) -> tuple[list[dict], list[tuple]]:
    """``(comments, [(card, body, sha256, stub)])`` as they are on the board now, but for a card with a cell that is not
    exact text: nothing of it."""
    comments = _dicts(conn, "SELECT * FROM task_comments WHERE task_id IN (SELECT value FROM json_each(?)) ORDER BY id",
                      (json.dumps(ids),))
    tasks = _dicts(conn, "SELECT id, body FROM tasks WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
                   (json.dumps(ids),))
    odd = {row["task_id"] for row in comments if any(isinstance(v, bytes) for v in row.values())} \
        | {row["id"] for row in tasks if isinstance(row["body"], bytes)}
    bodies = [(row["id"], row["body"], digest(row["body"]), stubs[row["id"]]["stub"]) for row in tasks
              if row["id"] not in odd and _stub_ok(row["body"], stubs.get(row["id"]))]
    return [row for row in comments if row["task_id"] not in odd], bodies


def _damaged(arch: sqlite3.Connection, before: dict[str, tuple]) -> set[str]:
    """The cards of ``before`` (``{card: (body_sha256, comment ids, comments_sha256)}``) whose archived text no longer
    matches: a new digest over it would make the damage read as the original."""
    bodies = {r[0]: digest(r[1]) for r in arch.execute(
        f"SELECT task_id, CAST(body AS BLOB) FROM {BODIES} WHERE task_id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(before)),))}
    return {card for card, (sha256, ids, comments) in before.items()
            if (sha256 is not None and bodies.get(card) != sha256)
            or _comments_digest(_archived_comments(arch, ids)) != comments}


def _marked(conn: sqlite3.Connection, ids: Optional[list[str]] = None) -> dict[str, tuple]:
    """``{card: (body_sha256, comment ids, comments_sha256)}`` as the board says it is archived; ``ids`` None: every card."""
    if not _has(conn, TABLE):
        return {}
    where, params = ("", ()) if ids is None else (" WHERE task_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
    return {r[0]: (r[1], json.loads(r[2]), r[3]) for r in conn.execute(
        f"SELECT task_id, body_sha256, comments, comments_sha256 FROM {TABLE}{where}", params)}


def unheld(board: Path, archive: Optional[Path]) -> int:
    """How many cards of the board file have archived text that ``archive`` does not hold exactly."""
    with contextlib.closing(connect_tracked(f"{board.resolve().as_uri()}?mode=ro", tracking_path=board.resolve(), uri=True)) as conn:
        marked = _marked(conn)
    if not marked or archive is None:
        return len(marked)
    try:
        with _archive(archive) as arch:
            return len(_damaged(arch, marked))
    except (TextArchiveRefused, sqlite3.Error):
        return len(marked)


def _id_taken(conn: sqlite3.Connection, arch: sqlite3.Connection, ids: list[str]) -> set[str]:
    """The cards of ``ids`` with a comment whose id the archive has for another one: a copy would replace the only text of
    that one. A copy of the card's own that the board does not count on is of an interrupted run, and is replaced."""
    if not _has(arch, "task_comments"):
        return set()
    rows = _dicts(conn, "SELECT * FROM task_comments WHERE task_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
    kept, marked = {row["id"]: row for row in _archived_comments(arch, [row["id"] for row in rows])}, _marked(conn, ids)
    return {row["task_id"] for row in rows if (old := kept.get(row["id"])) is not None and (
        old["task_id"] != row["task_id"] or (row["id"] in marked.get(row["task_id"], (None, ()))[1]
                                             and _comments_digest([old]) != _comments_digest([row])))}


def _take(conn: sqlite3.Connection, arch: sqlite3.Connection, ids: list[str], stubs: dict[str, dict],
          columns: list[str], now: int) -> dict[str, int]:
    """Inside the board's write transaction: drop what the archive holds exactly, and write the restore row."""
    before = _marked(conn, ids)
    damaged = _damaged(arch, before)
    comments, bodies = _read(conn, [card for card in ids if card not in damaged], stubs)
    stored = {row["id"]: row for row in _archived_comments(arch, [row["id"] for row in comments])}
    if any({k: v for k, v in stored.get(row["id"], {}).items() if v is not None}
           != {k: v for k, v in row.items() if v is not None} for row in comments):
        raise TextArchiveRefused("a comment changed after it was copied; nothing of this batch was moved")
    kept = {r[0]: tuple(r[1:]) for r in arch.execute(
        f"SELECT task_id, body, sha256, stub FROM {BODIES} WHERE task_id IN (SELECT value FROM json_each(?))",
        (json.dumps([b[0] for b in bodies]),))}
    if any(kept.get(card) != tuple(rest) for card, *rest in bodies):
        raise TextArchiveRefused("a body changed after it was copied; nothing of this batch was moved")
    _install(conn, columns)
    by_card: dict[str, list[int]] = {}
    for row in comments:
        by_card.setdefault(row["task_id"], []).append(row["id"])
    gone = [(row["id"],) for row in comments]
    conn.executemany("DELETE FROM task_comments WHERE id = ?", gone)
    # capture keeps a pruned comment and its queue entry for the sender; of a card that is never sent, neither is needed,
    # and a restore queues the comment again
    conn.executemany("DELETE FROM kanban_capture_retained WHERE comment_id = ?", gone)
    conn.executemany("DELETE FROM kanban_capture_dirty WHERE kind = 'comment' AND key = CAST(? AS TEXT)", gone)
    conn.executemany("UPDATE tasks SET body = ? WHERE id = ?", [(stub, card) for card, _, _, stub in bodies])
    shas = {card: sha256 for card, _, sha256, _ in bodies}
    for card in sorted({*by_card, *shas}):
        sha256, earlier, _ = before.get(card, (None, [], ""))
        every = sorted({*earlier, *by_card.get(card, [])})
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?, ?)",
                     (card, shas.get(card, sha256), json.dumps(every, separators=(",", ":")),
                      _comments_digest(_archived_comments(arch, every)), now))
    return {"damaged": len(damaged), "cards": len({*by_card, *shas}), "comments": len(comments), "bodies": len(bodies),
            "body_bytes": sum(len(b.encode()) - len(s.encode()) for _, b, _, s in bodies)}


def run(conn: sqlite3.Connection, *, comments_below: int, stubs: dict[str, dict], days: float = MIN_DAYS,
        now: Optional[int] = None, batch: int = BATCH) -> dict[str, Any]:
    """Archive every eligible card, a batch at a time. ``stubs``: ``{card: {"sha256": of its body, "stub": text}}``; a
    card without one keeps its body and only its comments move. Between batches both locks are free."""
    from hermes_cli import kanban_db as kb, kanban_linear_out as lo

    if days < MIN_DAYS:
        raise TextArchiveRefused(f"at least {MIN_DAYS} days")
    _switched_on(conn)
    now = int(time.time()) if now is None else now
    cut, columns = int(now - days * 86400), _columns(conn)
    todo = eligible(conn, cut=cut, comments_below=comments_below)
    commented = {r[0] for r in conn.execute("SELECT DISTINCT task_id FROM task_comments")}
    todo, found = [card for card in todo if card in commented or card in stubs], len(todo)   # the rest was moved before
    total = {"eligible": found, "cards": 0, "comments": 0, "bodies": 0, "body_bytes": 0, "skipped": 0, "damaged": 0,
             "id_taken": 0}
    path = Path(lo.board_path(conn)).with_name(ARCHIVE_NAME)
    with _archive(path, write=True) as arch:
        for i in range(0, len(todo), batch):
            ids = todo[i:i + batch]
            with lo.board_sync_lock(conn):   # no sync or claim decides its scope while this one does
                _certified(conn)
                taken = _id_taken(conn, arch, ids)
                ids = [card for card in ids if card not in taken]
                comments, bodies = _read(conn, ids, stubs)
                _store(arch, columns, comments, bodies, now)
                with kb.write_txn(conn):
                    still = eligible(conn, cut=cut, comments_below=comments_below, ids=ids)
                    done = _take(conn, arch, still, stubs, columns, now)
            total["skipped"] += len(ids) - len(still)
            total["id_taken"] += len(taken)
            for key, n in done.items():
                total[key] += n
    return total


# --- the verb --------------------------------------------------------------------------------------------------------
def setup_parser(p) -> None:
    sub = p.add_subparsers(dest="ta_action", required=True)
    for name, text in (("plan", "Print the ids of the cards that may be archived, as JSON; changes nothing"),
                       ("run", "Archive them")):
        q = sub.add_parser(name, help=text)
        q.add_argument("--comments-below", type=int, required=True, metavar="ID",
                       help="The lowest comment id a reader with a saved cursor has not read yet")
        q.add_argument("--days", type=float, default=MIN_DAYS, help=f"Closed at least this long ago (>= {MIN_DAYS})")
        if name == "run":
            q.add_argument("--stubs", metavar="FILE", help='JSON lines {"id", "sha256", "stub"}: the short body each '
                           "card keeps, for the exact body with that sha256. A card not named keeps its body")
    q = sub.add_parser("restore", help="Write archived text back to the board, exactly as it was")
    q.add_argument("task_ids", nargs="*", metavar="CARD")
    q.add_argument("--all", action="store_true", help="Every card; the board then no longer needs the archive")


def _load_stubs(path: Optional[str]) -> dict[str, dict]:
    stubs: dict[str, dict] = {}
    if path:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                row = json.loads(line)
                if set(row) != {"id", "sha256", "stub"} or not all(isinstance(v, str) for v in row.values()):
                    raise TextArchiveRefused(f"{path}: each line needs exactly the texts id, sha256 and stub")
                stubs[row["id"]] = row
    return stubs


def verb(args) -> int:
    from hermes_cli import kanban as kc, kanban_db as kb, kanban_db_connect as kbc, kanban_linear_out as lo

    refusal = kc._web_chat_child_refusal("text-archive")
    if refusal:
        return kc._err(refusal)
    try:
        with kbc.connect_closing() as conn:
            if args.ta_action == "restore":
                if bool(args.task_ids) == args.all:
                    return kc._err("kanban: text-archive restore: name cards, or --all", 2)
                with kb.write_txn(conn):
                    got: Any = {"restored": restore(conn, None if args.all else args.task_ids)}
            elif args.ta_action == "plan":
                if args.days < MIN_DAYS:
                    raise TextArchiveRefused(f"at least {MIN_DAYS} days")
                _switched_on(conn)
                got = {"db": lo.board_path(conn), "eligible": eligible(conn, cut=int(time.time() - args.days * 86400),
                                            comments_below=args.comments_below)}
            else:
                got = run(conn, comments_below=args.comments_below, stubs=_load_stubs(args.stubs), days=args.days)
    except (TextArchiveRefused, OSError, ValueError, sqlite3.Error) as exc:
        return kc._err(f"kanban: text-archive: {exc}", 2)
    print(json.dumps(got))
    return 0
