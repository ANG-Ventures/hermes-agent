"""The central store: one SQLite file that holds a copy of every conversation, and the rules for what is written to it.

A push is checked in this order: its shape and its grant's signature, its epoch against the session's, its
``prev_hash`` against the head of that epoch's chain. Only a batch that passes all three is applied, in one
transaction. A batch that is stale (an older epoch), a rival (a second batch after the same one) or from a second
host under one epoch is filed as a tail: rows kept beside the conversation and never merged into it.

A conversation row is named by the session and the source store's row id. The conversation's rows all come from one
host and epoch, the ones on its session row; a tail's from the host and epoch on its tail row. A ``message_uid``
names a message, not a row, so it is never the key alone. In a tail (``tail_id`` above 0) nothing names a row: a source
store that went back in time gives one row id to several messages, and one version of a message to several writes, and
a tail holds every one of them. Nothing replaces a row in a tail; the same write sent again is not filed twice.

Nothing applied is dropped unfiled. Rows that a whole-session batch no longer holds, holds in an older version than
the copy does, or holds with other content under the same version, move to the tail of the host and epoch that wrote
them. So do, when a new epoch starts, the rows its history does not carry and the rows the old host
wrote after the version the new history was built on (``base_version``), whether or not the new history holds an
older copy of the same message. A history built on an epoch this copy never held names no version of it, and then
every row of the copy is filed.

A computer put back from an old disk gives its versions a second time. The copy notes each write that arrived under
a version it had already reached, with the highest version it had reached then (``copy_rows.again``). A new host
that pulled at a version above that one pulled after the write arrived, and saw it. Otherwise the version does not say
whether it saw the write: the content is compared with the new history, and the row is filed unless the new history
holds it. A row without that note is judged by its version alone, also when the new host edited it before its first
push. A whole-session batch that itself gives a version a second time, or a row id to another message, shows that its
store went back, not how far:
a row it changes may be a write from before the restore, not an older state of the same history, so each is filed.

A batch may carry the session's LCM summary tree (``session_export.lcm``). Its rows are kept with the numbers of the
computer that sent them and returned on a pull as one whole tree; nothing is renumbered here. Rows are only added to
a tree of the same epoch, since another computer's numbers name other rows. A whole tree without a row says that the
session has none, and the copy then holds none. A tree that a later epoch's own tree replaces is filed with the tail
of the computer and epoch that sent it (``tail_tree``): that computer may have sent it after the later one pulled
(model ``late-tree-acked-then-replaced``). The tree of a batch that is itself filed as a tail is not kept.

An epoch starts on the history the copy holds. The first batch of a new epoch says which epoch's copy its history
was built on (``base_epoch``); when that is below the epoch held, a computer came back with an old copy, and the
answer is ``resend`` with the position: it pulls, then pushes. Epochs are compared, not rows: a new host may rightly
lack the last rows the old host pushed late, and those go to the old host's tail.

A carry manifest is the epoch's only from the computer this store saw hold the epoch (it applied a batch of it).
Any other computer's, a rival's or one for an epoch this store never held, is filed with that computer's tail
(``tails``), not as the epoch's. Once the holder's store is known to have gone back, its versions order nothing
across the restore and its manifests are ordered by the time they were made.

The grant's expiry is not read. The epoch is the fence: a host that still holds the current epoch may push late, and
one that lost it is a tail whatever the clocks say.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple, Optional

from fabric.contracts import wire
from sqlite_support import WalUnsupportedError, is_sqlite_wal_reset_vulnerable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS copy_sessions (
    session_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    version INTEGER NOT NULL,
    export TEXT NOT NULL,
    lcm_epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS copy_lcm (
    session_id TEXT NOT NULL,
    part TEXT NOT NULL,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (session_id, part, seq, name)
);
CREATE TABLE IF NOT EXISTS copy_rows (
    session_id TEXT NOT NULL,
    tail_id INTEGER NOT NULL,
    row_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    message_uid TEXT NOT NULL,
    row TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS copy_tail_row ON copy_rows (session_id, tail_id, row_id);
CREATE UNIQUE INDEX IF NOT EXISTS copy_conversation_row ON copy_rows (session_id, row_id) WHERE tail_id = 0;
CREATE TABLE IF NOT EXISTS copy_chain (
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    batch_hash TEXT NOT NULL,
    PRIMARY KEY (session_id, seq),
    UNIQUE (session_id, batch_hash)
);
CREATE TABLE IF NOT EXISTS copy_manifests (
    session_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    host TEXT NOT NULL,
    manifest TEXT NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (session_id, epoch)
);
CREATE TABLE IF NOT EXISTS copy_manifest_marks (
    session_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    version INTEGER NOT NULL,
    at_ms INTEGER NOT NULL,
    PRIMARY KEY (session_id, epoch)
);
CREATE TABLE IF NOT EXISTS copy_tail_lcm (
    tail_id INTEGER NOT NULL,
    part TEXT NOT NULL,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (tail_id, part, seq, name)
);
CREATE TABLE IF NOT EXISTS copy_tails (
    tail_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    host TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    reason TEXT NOT NULL,
    filed_at_ms INTEGER NOT NULL,
    kept INTEGER NOT NULL DEFAULT 0,
    UNIQUE (session_id, host, epoch)
);
"""
#: Columns added since the first store (table, column, type), added to a store that lacks them when it is opened.
#: An old store's rows have no ``again`` (NULL: not known), and are judged as before the column: by content when
#: their host has a tail, else by version. Its tails have no manifest, no epoch of it is known to have gone back, and
#: the highest version it reached in an epoch is counted from the manifest it holds for that epoch.
_ADDED = (
    # For a write that arrived under a version the copy had already reached in its epoch (the host's store went
    # back): the highest version it had reached then. 0 for any other write.
    ("copy_rows", "again", "INTEGER"),
    # The last manifest made by a computer this store never saw hold the epoch, as it came with its tail.
    ("copy_tails", "manifest", "TEXT"),
    # 1 once the epoch's holder is known to have given versions or row ids twice.
    ("copy_manifest_marks", "went_back", "INTEGER NOT NULL DEFAULT 0"),
)
#: A conversation row is overwritten only by the same message: a row id that names another message means the source
#: store went back in time, and that is a second history (no row is written).
#: The same write sent again keeps its note.
_PUT_ROW = ("INSERT INTO copy_rows VALUES (?, 0, ?, ?, ?, ?, ?) "
            "ON CONFLICT (session_id, row_id) WHERE tail_id = 0 DO UPDATE SET again = CASE WHEN copy_rows.version = "
            "excluded.version AND copy_rows.row = excluded.row THEN copy_rows.again ELSE excluded.again END, "
            "version = excluded.version, row = excluded.row WHERE copy_rows.message_uid = excluded.message_uid")
_FILE_ROW = ("INSERT INTO copy_rows SELECT :session, :tail, :row_id, :version, :uid, :row, 0 WHERE NOT EXISTS (SELECT 1 "
             "FROM copy_rows WHERE session_id = :session AND tail_id = :tail AND row_id = :row_id "
             "AND message_uid = :uid AND version = :version AND row = :row)")
#: The columns every store numbers for itself: ``import_moved_session`` leaves them out.
_OWN_COLUMNS = frozenset({"id", "display_order"})
_GAP = "prev_hash names a batch this epoch's chain does not hold"
#: No purge reaches a tail filed within the last day, whoever asks.
MIN_PURGE_AGE_MS = 86_400_000


class StoreLocked(RuntimeError):
    """Another process is the central store's writer."""


class _Resend(Exception):
    """The batch cannot be applied to what is held; nothing of it is kept."""


class _Held(NamedTuple):
    host: str
    epoch: int
    version: int
    export: str
    lcm_epoch: int


class _Chain(Sequence):
    """The batch hashes accepted for a session's epoch, oldest first, as ``wire.chain_verdict`` reads them. Each
    read is one indexed lookup, so a long chain is never loaded."""

    def __init__(self, conn: sqlite3.Connection, session_id: str) -> None:
        self._conn, self._session_id = conn, session_id

    def __len__(self) -> int:
        return self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM copy_chain WHERE session_id = ?",
                                  (self._session_id,)).fetchone()[0]

    def __getitem__(self, index: Any) -> Any:
        seq = index + 1 if index >= 0 else len(self) + 1 + index
        row = self._conn.execute("SELECT batch_hash FROM copy_chain WHERE session_id = ? AND seq = ?",
                                 (self._session_id, seq)).fetchone()
        if row is None:
            raise IndexError(index)
        return row[0]

    def __contains__(self, batch_hash: object) -> bool:
        return self._conn.execute("SELECT 1 FROM copy_chain WHERE session_id = ? AND batch_hash = ?",
                                  (self._session_id, batch_hash)).fetchone() is not None


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class CentralStore:
    """The one writer of the central store at *path*. A second one, in this process or another, gets
    ``StoreLocked``; a SQLite whose WAL can corrupt the store gets ``WalUnsupportedError``, before any file is
    opened. *keys* is the keyring lease grants are checked against (key id -> key bytes)."""

    def __init__(self, path: Path, keys: Mapping[str, bytes], *, now_ms: Callable[[], int] = _now_ms) -> None:
        if is_sqlite_wal_reset_vulnerable():
            raise WalUnsupportedError(f"SQLite {sqlite3.sqlite_version} has the WAL-reset bug, which can corrupt the "
                                      "central store (https://sqlite.org/wal.html#walresetbug): run the receiver on "
                                      "SQLite 3.51.3 or later, as Hermes's own Python has")
        self._keys, self._now_ms = dict(keys), now_ms
        # The lock is a transaction held open on a file beside the store: it ends with the process, however it
        # ends, and it leaves the store itself free for readers and page-level copies.
        self._lock = sqlite3.connect(f"{path}.lock", timeout=0, isolation_level=None, check_same_thread=False)
        try:
            self._lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            self._lock.close()
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise StoreLocked(f"{path} already has a writer") from error
        # One thread at a time uses the connection: the service answers one call at a time.
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        for table, column, kind in _ADDED:
            if column not in {found[1] for found in self._conn.execute(f"PRAGMA table_info({table})")}:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        self._conn.close()
        self._lock.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            if self._conn.in_transaction:   # SQLite ends the transaction itself on some errors (a full disk)
                self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # ---- the push

    def push(self, batch: Any) -> dict[str, Any]:
        """Apply *batch*, file it as a tail, or say what to send instead: a ``push_answer``."""
        errors = wire.validate("push_batch", batch) or wire.verify_grant(batch["grant"], self._keys)
        if errors:
            return {"v": wire.VERSION, "result": "refused", "reason": "; ".join(errors)[:2000], "position": None}
        session_id = batch["session_id"]
        try:
            with self._write() as conn:
                result, reason = self._decide(conn, batch)
        except _Resend as resend:
            result, reason = "resend", str(resend)
        return {"v": wire.VERSION, "result": result, "reason": reason, "position": self.position(session_id)}

    def _decide(self, conn: sqlite3.Connection, batch: Mapping[str, Any]) -> tuple[str, str]:
        session_id, host, epoch = batch["session_id"], batch["host"], batch["epoch"]
        row = conn.execute("SELECT host, epoch, version, export, lcm_epoch FROM copy_sessions WHERE session_id = ?",
                           (session_id,)).fetchone()
        held = _Held(*row) if row else None
        if held and epoch < held.epoch:
            return self._tail(conn, batch, f"epoch {epoch} is below the current epoch {held.epoch}",
                              with_manifest=not self._late_manifest(conn, batch))
        if held and epoch == held.epoch and host != held.host:
            return self._tail(conn, batch, f"epoch {epoch} is held by {held.host}", with_manifest=True)
        current = held if held and epoch == held.epoch else None
        if held and current is None and batch["base_epoch"] < held.epoch:
            raise _Resend(f"epoch {epoch}'s history was built on epoch {batch['base_epoch']}, the copy is at epoch "
                          f"{held.epoch}: pull it, then push")
        verdict = wire.chain_verdict(_Chain(conn, session_id) if current else (), batch)
        if verdict == "fork":
            return self._tail(conn, batch, "a second batch after " + (batch["prev_hash"] or "the start of the chain"))
        if verdict != "next":
            return verdict, _GAP if verdict == "gap" else ""
        if batch["after_version"]:
            if current is None:
                raise _Resend(f"epoch {epoch} starts with the whole session")
            if batch["after_version"] != current.version:
                raise _Resend(f"the copy is at version {current.version}, the batch follows {batch['after_version']}")
        self._apply(conn, held, batch)
        return "applied", ""

    def _apply(self, conn: sqlite3.Connection, held: Optional[_Held], batch: Mapping[str, Any]) -> None:
        session_id, host, epoch = batch["session_id"], batch["host"], batch["epoch"]
        # The highest version the copy reached in this epoch. A write at or below it was given its version twice.
        top = max(held.version, *conn.execute("SELECT version FROM copy_manifest_marks WHERE session_id = ? AND "
                                              "epoch = ?", (session_id, epoch)).fetchone() or (0,)) \
            if held and held.epoch == epoch else 0
        # Seen while the host holds the epoch: a whole session below the version it had reached, or one that gives
        # a version or a row id a second time. Kept with the epoch's marks, for the manifests that arrive once it
        # is retired.
        went_back = batch["through_version"] < top
        if held and batch["after_version"] == 0:
            went_back = self._set_aside(conn, held, batch, top) or went_back
        if held is None or held.epoch != epoch:
            conn.execute("DELETE FROM copy_chain WHERE session_id = ?", (session_id,))
        for entry in batch["rows"]:
            self._put_row(conn, session_id, entry, top)
        count = conn.execute("SELECT COUNT(*) FROM copy_rows WHERE session_id = ? AND tail_id = 0",
                             (session_id,)).fetchone()[0]
        if count != batch["row_count"]:
            raise _Resend(f"the copy would hold {count} rows, the session holds {batch['row_count']}")
        export = dict(json.loads(held.export) if held else {}, **batch["session_export"])
        lcm = export.pop("lcm", None)
        if held and lcm is not None and lcm["whole"] and held.lcm_epoch not in (0, epoch):
            self._file_tree(conn, session_id, held)
        lcm_epoch = self._put_tree(conn, session_id, epoch, held.lcm_epoch if held else 0, lcm)
        conn.execute("INSERT OR REPLACE INTO copy_sessions VALUES (?, ?, ?, ?, ?, ?)",
                     (session_id, host, epoch, batch["through_version"], json.dumps(export), lcm_epoch))
        self._put_manifest(conn, batch)
        if went_back:
            conn.execute("UPDATE copy_manifest_marks SET went_back = 1 WHERE session_id = ? AND epoch = ?",
                         (session_id, epoch))
        conn.execute("INSERT INTO copy_chain SELECT ?, COALESCE(MAX(seq), 0) + 1, ? FROM copy_chain "
                     "WHERE session_id = ?", (session_id, wire.batch_hash(batch), session_id))

    def _put_tree(self, conn: sqlite3.Connection, session_id: str, epoch: int, held_epoch: int,
                  lcm: Optional[Mapping[str, Any]]) -> int:
        """Store a batch's summary tree; the epoch of the tree the copy then holds (0: none)."""
        if lcm is None:
            return held_epoch
        if lcm["whole"]:
            conn.execute("DELETE FROM copy_lcm WHERE session_id = ?", (session_id,))
        elif held_epoch != epoch:
            raise _Resend(f"the copy holds no summary tree of epoch {epoch} to add rows to")
        for part in ("messages", "nodes"):
            last = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM copy_lcm WHERE session_id = ? AND part = ?",
                                (session_id, part)).fetchone()[0]
            conn.executemany("INSERT INTO copy_lcm VALUES (?, ?, ?, '', ?)",
                             [(session_id, part, seq, json.dumps(row)) for seq, row in enumerate(lcm[part], last + 1)])
        named = list(lcm["files"].items()) + ([("", lcm["lifecycle"])] if lcm["lifecycle"] is not None else [])
        conn.executemany("INSERT OR REPLACE INTO copy_lcm VALUES (?, ?, 0, ?, ?)",
                         [(session_id, "files" if name else "lifecycle", name, json.dumps(value))
                          for name, value in named])
        return epoch if conn.execute("SELECT 1 FROM copy_lcm WHERE session_id = ?", (session_id,)).fetchone() else 0

    def _file_tree(self, conn: sqlite3.Connection, session_id: str, held: _Held) -> None:
        """A later epoch's whole tree is about to replace the one held, which is another computer's. That computer
        may have sent it after the later one pulled, so the later tree was not built on it, and the sender was
        told it is saved: it goes to the tail of the computer and epoch that sent it."""
        sender = conn.execute("SELECT host FROM copy_manifests WHERE session_id = ? AND epoch = ?",
                              (session_id, held.lcm_epoch)).fetchone()
        tail_id = self._tail_id(conn, session_id, sender[0] if sender else held.host, held.lcm_epoch,
                                "a later epoch's summary tree replaced this one")
        conn.execute("INSERT OR IGNORE INTO copy_tail_lcm SELECT ?, part, seq, name, value FROM copy_lcm "
                     "WHERE session_id = ?", (tail_id, session_id))

    def _tree(self, session_id: str) -> dict[str, Any]:
        """The summary tree held for *session_id*, as one whole ``lcm`` value."""
        return self._tree_of("SELECT part, name, value FROM copy_lcm WHERE session_id = ? ORDER BY part, seq, name",
                             session_id)

    def tail_tree(self, tail_id: int) -> Optional[dict[str, Any]]:
        """The summary tree filed with one tail, as one whole ``lcm`` value; None when it has none."""
        if self._conn.execute("SELECT 1 FROM copy_tail_lcm WHERE tail_id = ?", (tail_id,)).fetchone() is None:
            return None
        return self._tree_of("SELECT part, name, value FROM copy_tail_lcm WHERE tail_id = ? ORDER BY part, seq, name",
                             tail_id)

    def _tree_of(self, query: str, key: Any) -> dict[str, Any]:
        """The rows *query* finds for *key* (part, name, value), as one whole ``lcm`` value."""
        tree: dict[str, Any] = {"whole": True, "messages": [], "nodes": [], "lifecycle": None, "files": {}}
        for part, name, value in self._conn.execute(query, (key,)):
            if part == "files":
                tree["files"][name] = json.loads(value)
            elif part == "lifecycle":
                tree["lifecycle"] = json.loads(value)
            else:
                tree[part].append(json.loads(value))
        return tree

    def _put_row(self, conn: sqlite3.Connection, session_id: str, entry: Mapping[str, Any], top: int) -> None:
        written = conn.execute(_PUT_ROW, (session_id, entry["row_id"], entry["version"], entry["row"]["message_uid"],
                                          json.dumps(entry["row"]), top if entry["version"] <= top else 0)).rowcount
        if written != 1:
            raise _Resend(f"row {entry['row_id']} is another message in the copy")

    def _set_aside(self, conn: sqlite3.Connection, held: _Held, batch: Mapping[str, Any], top: int) -> bool:
        """A whole-session batch replaces the conversation. What it no longer holds goes to the tail of the host and
        epoch that wrote it: under the same epoch, a row the batch does not carry under its row id, and a row it
        carries in an older version than the one held, or in the same version with other content (a store that went
        back gives its versions a second time): that write is filed, not written over, and so is every row the batch
        changes when it gives a version a second time (at or below *top*, and not the write held) or a row id to
        another message: its store went back, and what it changes may be a write from before that; under a new
        epoch, where row ids are another store's, a message the new history does not carry, and every row written
        after the version of this copy the new history was built on (the new host never saw that write): every row,
        when it was built on an epoch this copy never held. A write that arrived under a version the copy had already
        reached (``again``: the highest it had reached) was given its version twice. A new host that pulled above
        that pulled after the write arrived; else the version does not say whether it saw the write, so its content
        is compared with the new history. A row from before that was noted (NULL) is compared when its host has a
        tail.

        True when the batch gives a version a second time, or under the same epoch a row id of the copy or of this
        host's tail to another message: its store went back."""
        session_id, same_epoch = batch["session_id"], held.epoch == batch["epoch"]
        rows = {(entry["row_id"], entry["row"]["message_uid"]): entry for entry in batch["rows"]}
        sent_as: dict[str, list[Mapping[str, Any]]] = {}
        for (_, uid), entry in rows.items():
            sent_as.setdefault(uid, []).append(entry["row"])
        # A history built on an epoch this copy never held names no version of this copy: none of it counts as seen.
        built_here = batch["base_epoch"] == held.epoch
        seen = batch["base_version"] if built_here else 0

        in_copy = conn.execute("SELECT row_id, message_uid, version, row, again FROM copy_rows WHERE session_id = ? "
                               "AND tail_id = 0", (session_id,)).fetchall()
        as_held = {(row_id, uid, version): row for row_id, uid, version, row, _ in in_copy}
        went_back = any(entry["version"] <= top and (
            (row_id, uid, entry["version"]) not in as_held
            or json.loads(as_held[row_id, uid, entry["version"]]) != entry["row"]) for (row_id, uid), entry in rows.items())
        if same_epoch and not went_back:
            # Its versions may all be above *top* by now, and a row id of the copy still names another message.
            sent_ids = {row_id for row_id, _ in rows}
            went_back = any(row_id in sent_ids and (row_id, uid) not in rows for row_id, uid, *_ in in_copy) \
                or self._gave_twice(conn, batch)        # or a message this host's tail already holds

        def written_over(row_id: int, uid: str, version: int, row: str) -> bool:
            sent = rows.get((row_id, uid))
            return sent is None or version > sent["version"] or (
                (went_back or version == sent["version"]) and json.loads(row) != sent["row"])

        may_repeat = not same_epoch and conn.execute(
            "SELECT 1 FROM copy_tails WHERE session_id = ? AND host = ? AND epoch = ?",
            (session_id, held.host, held.epoch)).fetchone() is not None

        def message(row: Mapping[str, Any]) -> dict[str, Any]:
            return {name: value for name, value in row.items() if name not in _OWN_COLUMNS}

        def never_seen(uid: str, version: int, row: str, again: Optional[int]) -> bool:
            return uid not in sent_as or version > seen or (
                (may_repeat if again is None else again >= seen)
                and message(json.loads(row)) not in map(message, sent_as[uid]))

        gone = [row_id for row_id, uid, version, row, again in in_copy
                if (written_over(row_id, uid, version, row) if same_epoch else never_seen(uid, version, row, again))]
        if gone:
            why = "a whole-session batch no longer holds these rows, or holds another write of them" if same_epoch \
                else f"epoch {batch['epoch']}'s history does not carry these rows" if built_here \
                else f"epoch {batch['epoch']}'s history was built on epoch {batch['base_epoch']}, not on this copy"
            tail_id = self._tail_id(conn, session_id, held.host, held.epoch, why)
            conn.executemany("UPDATE copy_rows SET tail_id = ? WHERE session_id = ? AND tail_id = 0 "
                             "AND row_id = ?", [(tail_id, session_id, row_id) for row_id in gone])
            conn.execute("DELETE FROM copy_rows WHERE session_id = :session AND tail_id = :tail AND rowid NOT IN ("
                         "SELECT MIN(rowid) FROM copy_rows WHERE session_id = :session AND tail_id = :tail "
                         "GROUP BY row_id, message_uid, version, row)", {"session": session_id, "tail": tail_id})
        if not same_epoch:
            conn.execute("DELETE FROM copy_rows WHERE session_id = ? AND tail_id = 0", (session_id,))
        return went_back

    # ---- the carry manifest

    def _late_manifest(self, conn: sqlite3.Connection, batch: Mapping[str, Any]) -> bool:
        """Hold a late *batch*'s manifest as its epoch's when it is newer than the one held. False when this store
        never saw the batch's host hold the epoch (another host did, or no batch of the epoch was applied here): it
        cannot say that this manifest is what the epoch's holder carried off, and the manifest goes with the tail.

        Neither the write counter nor the time orders them alone: a host put back from a backup counts again from a
        lower version, and a clock can go back. But a batch delivered again is above the highest version and the
        highest time seen (the epoch's marks) in neither, so a batch above one of them is new. So is one of the same
        millisecond as the manifest held and a higher version than that one's own. The times are the pushing host's.

        A batch from before a restore that arrives after one from after it has the higher version and the older
        manifest. So once the host is known to have gone back (it was above in time and below in version, or gave a
        row id or a version a second time, here or while it held the epoch), a higher version alone makes no
        manifest newer."""
        key = (batch["session_id"], batch["epoch"])
        conn.execute("INSERT OR IGNORE INTO copy_manifest_marks (session_id, epoch, version, at_ms) SELECT session_id, "
                     "epoch, version, json_extract(manifest, '$.at_ms') FROM copy_manifests WHERE session_id = ? AND "
                     "epoch = ?", key)
        row = conn.execute(
            "SELECT m.host, m.version, json_extract(m.manifest, '$.at_ms'), k.version, k.at_ms, k.went_back FROM "
            "copy_manifests m JOIN copy_manifest_marks k USING (session_id, epoch) WHERE m.session_id = ? AND "
            "m.epoch = ?", key).fetchone()
        if row is None or row[0] != batch["host"]:
            return False
        _, version, at_ms, top_version, top_at_ms, went_back = row
        through, made = batch["through_version"], batch["manifest"]["at_ms"]
        later = made > top_at_ms or (made == at_ms and through > version)
        if not went_back and (later and through < top_version or self._gave_twice(conn, batch)):
            went_back = conn.execute("UPDATE copy_manifest_marks SET went_back = 1 WHERE session_id = ? AND epoch = ?",
                                     key).rowcount
        if later or (not went_back and through > top_version):
            self._put_manifest(conn, batch)
        return True

    def _gave_twice(self, conn: sqlite3.Connection, batch: Mapping[str, Any]) -> bool:
        """Whether *batch* and a row its host already has in its tail of this epoch give one row id to two messages,
        or one version of a row to two writes: the host's store went back between them."""
        for entry in batch["rows"]:
            for uid, version, row in conn.execute(
                    "SELECT r.message_uid, r.version, r.row FROM copy_rows r JOIN copy_tails t ON t.session_id = "
                    "r.session_id AND t.tail_id = r.tail_id WHERE t.session_id = ? AND t.host = ? AND t.epoch = ? "
                    "AND r.row_id = ?", (batch["session_id"], batch["host"], batch["epoch"], entry["row_id"])):
                if uid != entry["row"]["message_uid"] or (
                        version == entry["version"] and json.loads(row) != entry["row"]):
                    return True
        return False

    def _put_manifest(self, conn: sqlite3.Connection, batch: Mapping[str, Any]) -> None:
        """Hold *batch*'s manifest as its epoch's, and raise the epoch's marks to it."""
        key, through = (batch["session_id"], batch["epoch"]), batch["through_version"]
        conn.execute("INSERT OR IGNORE INTO copy_manifest_marks (session_id, epoch, version, at_ms) SELECT session_id, "
                     "epoch, version, json_extract(manifest, '$.at_ms') FROM copy_manifests WHERE session_id = ? AND "
                     "epoch = ?", key)
        conn.execute("INSERT INTO copy_manifest_marks (session_id, epoch, version, at_ms) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT (session_id, epoch) DO UPDATE SET "
                     "version = MAX(version, excluded.version), at_ms = MAX(at_ms, excluded.at_ms)",
                     (*key, through, batch["manifest"]["at_ms"]))
        conn.execute("INSERT OR REPLACE INTO copy_manifests VALUES (?, ?, ?, ?, ?)",
                     (*key, batch["host"], json.dumps(batch["manifest"]), through))

    # ---- tails

    def _tail_id(self, conn: sqlite3.Connection, session_id: str, host: str, epoch: int, reason: str) -> int:
        conn.execute("INSERT INTO copy_tails (session_id, host, epoch, reason, filed_at_ms) VALUES (?, ?, ?, ?, ?) "
                     "ON CONFLICT (session_id, host, epoch) DO UPDATE SET reason = excluded.reason, "
                     "filed_at_ms = excluded.filed_at_ms", (session_id, host, epoch, reason, self._now_ms()))
        return conn.execute("SELECT tail_id FROM copy_tails WHERE session_id = ? AND host = ? AND epoch = ?",
                            (session_id, host, epoch)).fetchone()[0]

    def _tail(self, conn: sqlite3.Connection, batch: Mapping[str, Any], reason: str, *,
              with_manifest: bool = False) -> tuple[str, str]:
        """File *batch* under "tail from <host>, epoch N"; *with_manifest*: and its manifest, when it is not older
        by its host's clock than the one the tail has."""
        session_id, host, epoch = batch["session_id"], batch["host"], batch["epoch"]
        tail_id = self._tail_id(conn, session_id, host, epoch, reason)
        if with_manifest:
            conn.execute("UPDATE copy_tails SET manifest = ? WHERE tail_id = ? AND (manifest IS NULL OR "
                         "json_extract(manifest, '$.at_ms') <= ?)",
                         (json.dumps(batch["manifest"]), tail_id, batch["manifest"]["at_ms"]))
        for entry in batch["rows"]:
            conn.execute(_FILE_ROW, {"session": session_id, "tail": tail_id, "row_id": entry["row_id"],
                                     "uid": entry["row"]["message_uid"], "version": entry["version"],
                                     "row": json.dumps(entry["row"])})
        return "tail", f"filed as tail {tail_id}: {reason}"

    def tails(self) -> list[dict[str, Any]]:
        """Every tail, oldest id first, with its age, whether it is marked kept, and the manifest filed with it
        (None: none, or its host's manifest is the epoch's)."""
        now = self._now_ms()
        return [{"tail_id": tail_id, "session_id": session_id, "host": host, "epoch": epoch, "reason": reason,
                 "filed_at_ms": filed, "age_ms": now - filed, "kept": bool(kept), "rows": rows,
                 "manifest": manifest and json.loads(manifest)}
                for tail_id, session_id, host, epoch, reason, filed, kept, rows, manifest in self._conn.execute(
                    "SELECT t.tail_id, t.session_id, t.host, t.epoch, t.reason, t.filed_at_ms, t.kept, "
                    "(SELECT COUNT(*) FROM copy_rows r WHERE r.session_id = t.session_id AND r.tail_id = t.tail_id), "
                    "t.manifest FROM copy_tails t ORDER BY t.tail_id")]

    def tail_rows(self, tail_id: int) -> list[dict[str, Any]]:
        """The rows of one tail, in the order of their source row ids; under one row id, the order they arrived in."""
        return [json.loads(row) for (row,) in self._conn.execute(
            "SELECT r.row FROM copy_rows r JOIN copy_tails t ON t.session_id = r.session_id AND t.tail_id = r.tail_id "
            "WHERE t.tail_id = ? ORDER BY r.row_id, r.rowid", (tail_id,))]

    def keep_tail(self, tail_id: int) -> bool:
        """Mark a tail kept, so no purge deletes it. False when there is no such tail."""
        with self._write() as conn:
            return conn.execute("UPDATE copy_tails SET kept = 1 WHERE tail_id = ?", (tail_id,)).rowcount == 1

    def purge_tails(self, older_than_ms: int) -> int:
        """Delete every tail last filed more than *older_than_ms* ago and not marked kept; how many went.
        ValueError for an age under ``MIN_PURGE_AGE_MS``."""
        if type(older_than_ms) is not int or older_than_ms < MIN_PURGE_AGE_MS:
            raise ValueError(f"older_than_ms: must be a whole number of at least {MIN_PURGE_AGE_MS} (one day)")
        with self._write() as conn:
            old = conn.execute("SELECT tail_id, session_id FROM copy_tails WHERE kept = 0 AND filed_at_ms < ?",
                               (self._now_ms() - older_than_ms,)).fetchall()
            conn.executemany("DELETE FROM copy_rows WHERE tail_id = ? AND session_id = ?", old)
            conn.executemany("DELETE FROM copy_tail_lcm WHERE tail_id = ?", [(tail_id,) for tail_id, _ in old])
            conn.executemany("DELETE FROM copy_tails WHERE tail_id = ?", [(tail_id,) for tail_id, _ in old])
        return len(old)

    # ---- the door's credential

    def refuses_caller(self, credential: Any, name: str, body_bytes: int) -> list[str]:
        """Why the door does not read the body of call *name*: ``[]`` when *credential* is ``wire.sign_call``'s
        for this name and a body of *body_bytes* bytes, made with a key of the keyring and fresh by this store's
        clock. It touches no connection, so any thread may ask."""
        return wire.verify_call_header(credential, name, body_bytes, self._keys, self._now_ms())

    @property
    def keyed(self) -> bool:
        """Whether the keyring holds a key: without one no call verifies."""
        return bool(self._keys)

    # ---- reads

    def position(self, session_id: str) -> Optional[dict[str, Any]]:
        """What is held for *session_id*, as a ``copy_position``; None when nothing is."""
        row = self._conn.execute(
            "SELECT s.host, s.epoch, s.version, "
            "(SELECT batch_hash FROM copy_chain c WHERE c.session_id = s.session_id ORDER BY seq DESC LIMIT 1), "
            "(SELECT COUNT(*) FROM copy_rows r WHERE r.session_id = s.session_id AND r.tail_id = 0) "
            "FROM copy_sessions s WHERE s.session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        host, epoch, version, head, row_count = row
        return {"v": wire.VERSION, "session_id": session_id, "host": host, "epoch": epoch, "head": head or "",
                "version": version, "row_count": row_count}

    def export_session(self, session_id: str) -> Optional[dict[str, Any]]:
        """The conversation in the shape ``import_moved_session`` takes: what the pushes carried of the session's
        export, and every message row in the order of its source row id; with ``lcm``, its summary tree as
        ``import_session_tree`` takes it, when one is held. Each message is as a batch carried it: pass it through ``wire.row_from_wire`` before the import, or a
        bytes column arrives there as ``{"bytes_hex": ...}``. ``position`` is the ``copy_position`` these rows were
        read at: a host that continues from them names its epoch and version as ``base_epoch`` and ``base_version``.
        None when nothing is held."""
        row = self._conn.execute("SELECT export, lcm_epoch FROM copy_sessions WHERE session_id = ?",
                                 (session_id,)).fetchone()
        if row is None:
            return None
        messages = [json.loads(message) for (message,) in self._conn.execute(
            "SELECT row FROM copy_rows WHERE session_id = ? AND tail_id = 0 ORDER BY row_id", (session_id,))]
        return dict(json.loads(row[0]), messages=messages, position=self.position(session_id),
                    **({"lcm": {"session_id": session_id, **self._tree(session_id)}} if row[1] else {}))

    def manifest(self, session_id: str, epoch: Optional[int] = None) -> Optional[dict[str, Any]]:
        """The last carry manifest of the computer that held *session_id* under *epoch* (default: its highest epoch
        with one). None for an epoch this store never applied a batch of: who held it is not known here, and the
        manifests sent for it are with their tails (``tails``)."""
        row = self._conn.execute(
            "SELECT epoch, host, manifest FROM copy_manifests WHERE session_id = ? AND epoch = COALESCE(?, epoch) "
            "ORDER BY epoch DESC LIMIT 1", (session_id, epoch)).fetchone()
        if row is None:
            return None
        return {"session_id": session_id, "epoch": row[0], "host": row[1], "manifest": json.loads(row[2])}
