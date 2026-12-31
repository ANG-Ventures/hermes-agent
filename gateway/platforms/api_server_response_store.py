"""SQLite-backed store for Responses API state (``previous_response_id`` chaining, named conversations)."""

import functools
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from gateway.platforms.api_server_deleted_sessions import (
    deleted_sessions, mark_scrub_due, prepare_scrub, scrub, scrub_if_due, session_store)
from persistence import STORE_FAILURES, AuthorityRefusal
from sqlite_support import add_column_if_missing, apply_wal_with_fallback, secure_db_files

# Logger parity with the origin module (moved log records keep their name).
logger = logging.getLogger("gateway.platforms.api_server")

MAX_STORED_RESPONSES = 100
# Settled Idempotency-Key identities retained per response-body slot (see ResponseStore).
IDENTITY_RETENTION_FACTOR = 10
# The stored terminal envelope of a body row; a corrupt body reads as absent, never raises.
_RECORD = "json_extract(CASE WHEN json_valid(data) THEN data END, '$.response"


def _locked(method):
    """Hold the store's lock for the call: one sqlite3 connection, used from the loop's worker threads
    and the admission steps, must never interleave two callers' statements or commits."""
    @functools.wraps(method)
    def _call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return _call


def _without_live_turn_keys(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` with the agent's in-memory turn bookkeeping (turn token, merge layout) dropped from its rows."""
    from session_rules.results import without_live_turn_keys

    if not isinstance(data, dict):
        return data
    return {k: without_live_turn_keys(v) if isinstance(v, list) else v for k, v in data.items()}


def forget_deleted_sessions(home: Path) -> None:
    """Drop what *home*'s response store holds of the chats the user deleted: opening the store does it. Then empty its
    ``-wal``, also when nothing was dropped: a response evicted or deleted before its chat left its text there.

    A connection of its own: the delete may run in another process than the gateway's. It waits a second at most
    for a lock, and what it misses is refused and dropped by the store's next read or write."""
    path = home / "response_store.db"
    if not path.exists():
        return
    store = ResponseStore(db_path=str(path), busy_s=1.0)
    store.scrub()
    store.close()
    if store._db_path is None:
        raise OSError("the store could not be opened")


class ResponseStore:
    """SQLite-backed LRU store for Responses API state (full conversation history per response
    for ``previous_response_id`` chaining). Persists across restarts; in-memory fallback.

    Idempotency-Key identity (``response_keys`` + ``response_admissions`` +
    ``response_output_order``) deliberately outlives body LRU eviction so an exact retry still
    replays, conflicts or reconstructs its terminal result. Its own lifecycle is a count bound:
    at most ``_identity_bound()`` *settled* identities (a terminal idempotency record was
    stored), ``IDENTITY_RETENTION_FACTOR * max_size`` unless ``max_identities`` is given. Past
    the bound the oldest-settled are dropped from all three tables plus their ``idem:`` replay
    record, in the same transaction as body eviction. An unsettled identity (admission pending,
    running, or outcome unknown) neither counts nor is ever dropped; it joins the bound once an
    observer stores its record or, with no observer left, once its canonical admission is terminal. Public ``delete`` of a settled response drops its identity the same way.

    An expired or deleted key is not a new request: the canonical admission still carries the
    request id, so a reuse is refused with ``admission_conflict`` and never re-executes.

    Each body names the sessions it came from (``response_sessions``). ``state.db`` says which of them the user
    deleted: such a body is never read back, and every write and open drops it. Its public id stays in
    ``deleted_responses``, without text, so a chain from it is refused with ``session_deleted``.
    """

    def __init__(self, max_size: int = MAX_STORED_RESPONSES, db_path: Optional[str] = None,
                 max_identities: Optional[int] = None, drain_gate: Optional[Any] = None, busy_s: float = 5.0):
        self._lock = threading.RLock()
        self._max_size = max_size
        self._max_identities = max_identities
        self._drain_gate = drain_gate
        if db_path is None:
            db_path = ":memory:"
            with suppress(Exception):
                from hermes_cli.config import get_hermes_home
                db_path = str(get_hermes_home() / "response_store.db")
        self._db_path: Optional[str] = db_path if db_path != ":memory:" else None
        self._home = Path(db_path).parent if self._db_path else None  # whose state.db names the deleted sessions
        try:
            if self._db_path and os.name != "nt":
                # Keep the profile path for settlement, but prepare the same files SQLite opens.
                db_path = str(Path(self._db_path).resolve())
                self._tighten_file_permissions(Path(db_path))
            self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=busy_s)
        except Exception as exc:  # health: allow BLE001 -- preserve fallback without logging profile paths
            logger.warning(
                "Could not prepare or open response_store.db (%s). Using memory only: "
                "prior responses are unavailable and new ones will not survive a restart.",
                type(exc).__name__,
            )
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._db_path = None
        if self._db_path is not None:
            apply_wal_with_fallback(self._conn, db_label="response_store.db")
        prepare_scrub(self._conn)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS responses ("
            "response_id TEXT PRIMARY KEY, data TEXT NOT NULL, accessed_at REAL NOT NULL)")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS conversations (name TEXT PRIMARY KEY, response_id TEXT NOT NULL)")
        # Compact immutable request identity outlives the LRU response bodies.
        # Distinct canonical session targets must not turn a global retry key
        # into a last-writer-wins response cache entry.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS response_keys (request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, created_at INTEGER NOT NULL)")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS response_admissions (request_key TEXT PRIMARY KEY, admission_id TEXT NOT NULL)")
        self._conn.execute('CREATE TABLE IF NOT EXISTS response_output_order '
            '(request_key TEXT NOT NULL, item_id TEXT NOT NULL, output_index INTEGER NOT NULL, '
            'PRIMARY KEY(request_key,item_id), UNIQUE(request_key,output_index))')
        add_column_if_missing(self._conn, 'response_keys', 'model_json', 'model_json TEXT')
        add_column_if_missing(self._conn, 'response_keys', 'settled_at', 'settled_at REAL')
        add_column_if_missing(self._conn, 'response_keys', 'response_id', 'response_id TEXT')
        self._conn.execute('CREATE INDEX IF NOT EXISTS response_keys_settled ON response_keys(settled_at)')
        self._conn.execute('CREATE INDEX IF NOT EXISTS response_keys_response ON response_keys(response_id)')
        self._conn.execute('CREATE TABLE IF NOT EXISTS response_sessions '
            '(response_id TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY(response_id, session_id))')
        self._conn.execute(
            'CREATE TABLE IF NOT EXISTS deleted_responses (response_id TEXT PRIMARY KEY, deleted_at REAL NOT NULL)')
        self._name_sessions_of_older_rows()
        # Rows written before settlement was tracked: settled iff their replay record survives.
        self._mark_settled('1', ())
        self._settle_terminal_admissions()
        # The identity bound holds from open, not only from the next write (a lowered bound or a
        # store that crashed past it would otherwise keep every settled identity until then).
        self._evict_and_commit()

    def atomically(self, fn, /, *args, **kwargs):
        """Run ``fn`` (a sequence of this store's calls) as one unit no other caller interleaves."""
        with self._lock:
            return fn(*args, **kwargs)

    async def off_loop(self, fn, /, *args, **kwargs):
        """``atomically`` on a worker thread. Every read or write an event-loop handler makes goes
        through here: ``put`` serialises the whole chained conversation_history and commits, which on
        the loop stalled every other request for as long as it took (#142641). Awaited, so a handler
        still sees its own write before it answers: a response id it returns is readable at once."""
        if self._drain_gate is not None:
            return await self._drain_gate.to_thread(self.atomically, fn, *args, **kwargs)
        from gateway.platforms.api_server_drain import to_thread  # counted: disconnect closes after it (#165801)
        return await to_thread(self.atomically, fn, *args, **kwargs)

    @staticmethod
    def _tighten_file_permissions(path: Path) -> None:
        """Force owner-only permissions on the DB and SQLite sidecars."""
        # Conversation history lives here: owner-only perms once at init, before
        # SQLite can recover a journal or copy the main file mode to new sidecars.
        try:
            secure_db_files(path, create_main=True, best_effort_log=logger)
        except OSError:
            # Creation can fail before the helper reaches existing sidecars.
            secure_db_files(path, best_effort_log=logger)
        journal = path.with_name(path.name + "-journal")
        try:
            if stat.S_ISREG(journal.lstat().st_mode):
                journal.chmod(0o600)
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug("Failed to restrict response store journal permissions", exc_info=True)

        # Finish all repairs before deciding whether disk storage is usable.
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = path.with_name(path.name + suffix)
            try:
                mode = candidate.lstat().st_mode
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise PermissionError(f"Expected owner-only response store file: {candidate}")

    @_locked
    def get(self, response_id: str) -> Optional[dict[str, Any]]:
        """Retrieve a stored response by ID (updates access time for LRU). Refuses ``storage_unavailable`` when
        ``state.db`` cannot say whether its session was deleted."""
        scrub_if_due(self._conn, "response_store.db")
        row = self._conn.execute(
            "SELECT data FROM responses WHERE response_id = ?", (response_id,)).fetchone()
        if row is None:
            return None
        if deleted_sessions(self._home, self._sessions_of(response_id)):
            self._evict_and_commit()  # drops it: the delete's own cleanup did not get here
            return None
        self._conn.execute(
            "UPDATE responses SET accessed_at = ? WHERE response_id = ?",
            (time.time(), response_id))
        self._conn.commit()
        try:
            return json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            logger.warning("Corrupted JSON in response store for id=%s, evicting entry", response_id)
            self._conn.execute("DELETE FROM responses WHERE response_id = ?", (response_id,))
            self._conn.commit()
            return None

    @_locked
    def put(self, response_id: str, data: dict[str, Any], *, sessions: tuple = (), more: bool = False) -> bool:
        """Store a response, evicting the oldest if at capacity. *sessions*: the ones it came from, beside its own
        ``session_id``. False when one of them was deleted: nothing is stored. ``state.db`` is asked inside this
        write, so a delete that commits later finds the body here, waiting on this store's write lock. *more*: the
        same request writes again, and that write asks; ``get`` asks for itself."""
        from gateway.inbound_record import client_request
        scrub_if_due(self._conn, "response_store.db")
        data = _without_live_turn_keys(data)
        if data.get("conversation_history") or data.get("instructions"):   # what the client's user said
            _, history, instructions = client_request("", data.get("conversation_history"), data.get("instructions"))
            data = {**data, **({"conversation_history": history} if history else {}),
                    **({"instructions": instructions} if instructions else {})}
        insert = 'INSERT OR IGNORE' if response_id.startswith('idem:') else 'INSERT OR REPLACE'
        self._conn.execute(
            insert + " INTO responses (response_id, data, accessed_at) VALUES (?, ?, ?)",
            (response_id, json.dumps(data, default=str), time.time()))
        self._conn.executemany('INSERT OR IGNORE INTO response_sessions VALUES (?,?)',
                               [(response_id, sid) for sid in {data.get('session_id'), *sessions} if sid])
        if response_id.startswith('idem:'):
            self._mark_settled('request_key = ?', (response_id,))
        return response_id not in self._evict_and_commit(ask=not more)

    def _sessions_of(self, response_id: str) -> list[str]:
        return [sid for (sid,) in self._conn.execute(
            'SELECT session_id FROM response_sessions WHERE response_id=?', (response_id,))]

    def _name_sessions_of_older_rows(self) -> None:
        """The sessions of the bodies an earlier release stored: a snapshot's own, a replay record's header and
        those of the snapshot it answered with."""
        for response_id, own, header in self._conn.execute(
                "SELECT response_id, json_extract(data, '$.session_id'), json_extract(data, '$.headers.\"X-Hermes-Session-Id\"') "
                "FROM (SELECT response_id, CASE WHEN json_valid(data) THEN data END AS data FROM responses "
                "WHERE response_id NOT IN (SELECT response_id FROM response_sessions)) "
                "ORDER BY response_id LIKE 'idem:%'").fetchall():
            self._conn.executemany('INSERT OR IGNORE INTO response_sessions VALUES (?,?)',
                                   [(response_id, sid) for sid in (own, header) if sid])
            if response_id.startswith('idem:'):
                self._conn.execute(
                    'INSERT OR IGNORE INTO response_sessions SELECT k.request_key, s.session_id FROM response_keys k '
                    'JOIN response_sessions s ON s.response_id=k.response_id WHERE k.request_key=?', (response_id,))

    def _drop_deleted(self) -> set[str]:
        """Drop every body of a deleted session, inside the caller's transaction -> the dropped ids."""
        self._conn.execute('DELETE FROM response_sessions WHERE response_id NOT IN (SELECT response_id FROM responses)')
        try:
            deleted = deleted_sessions(self._home, [
                sid for (sid,) in self._conn.execute('SELECT DISTINCT session_id FROM response_sessions')])
        except AuthorityRefusal:
            return set()  # they stay unserved (``get`` asks too), and the next write or read drops them
        dropped = {response_id for sid in deleted for (response_id,) in self._conn.execute(
            'SELECT response_id FROM response_sessions WHERE session_id=?', (sid,))}
        ids = [(response_id,) for response_id in dropped]
        for table in ('responses', 'response_sessions', 'conversations'):
            self._conn.executemany(f'DELETE FROM {table} WHERE response_id=?', ids)
        self._conn.executemany('INSERT OR IGNORE INTO deleted_responses VALUES (?,?)',
                               [(rid, time.time()) for rid in dropped if not rid.startswith('idem:')])
        self._conn.execute('DELETE FROM deleted_responses WHERE rowid NOT IN '
                           '(SELECT rowid FROM deleted_responses ORDER BY deleted_at DESC LIMIT ?)', (self._identity_bound(),))
        return dropped

    @_locked
    def was_deleted(self, response_id: str) -> bool:
        """Whether *response_id* went with its deleted session."""
        return self._conn.execute(
            'SELECT 1 FROM deleted_responses WHERE response_id=?', (response_id,)).fetchone() is not None

    def _mark_settled(self, selector: str, params: tuple) -> None:
        """A stored terminal replay record settles its identity; only then may it age out."""
        self._conn.execute(
            f"UPDATE response_keys SET settled_at=?, response_id=(SELECT {_RECORD}.id') FROM responses "
            "WHERE responses.response_id=request_key) WHERE settled_at IS NULL AND "
            f"{selector} AND EXISTS (SELECT 1 FROM responses WHERE responses.response_id=request_key "
            f"AND {_RECORD}') IS NOT NULL)", (time.time(), *params))

    def _settle_terminal_admissions(self, at: Optional[float] = None) -> None:
        """Settle an identity whose canonical admission already finished but left no replay
        record: rows migrated from a release that did not track settlement (their record aged
        out of the old body LRU), or a request whose client left before the record was written
        (a disconnected stream's observer is gone, so nothing else would ever settle it).

        Runs at open and before every bound or delete decision, so it does not depend on any
        HTTP observer. The authority is this home's ``state.db`` (live row or retired
        tombstone), read-only. Only a terminal admission settles: at ``at``, or on open at its
        acceptance time so a migrated row ages out first. Its deterministic response id is
        recorded so ``DELETE /v1/responses/<id>`` reaches it. A queued/started/unknown one keeps
        its identity, so its exact retry is unchanged."""
        if not self._db_path:
            return
        pending = dict(self._conn.execute(
            'SELECT a.admission_id, k.request_key FROM response_keys k JOIN response_admissions a '
            'ON a.request_key=k.request_key WHERE k.settled_at IS NULL').fetchall())
        if not pending:
            return
        try:
            with session_store(self._home) as canon:
                terminal = canon.admissions.terminal_ids(list(pending)) if canon is not None else ()
        except STORE_FAILURES:
            # Unreadable canonical store: nothing is proven terminal, so nothing is settled.
            logger.debug('Responses identity settlement skipped: the store of %s is unreadable', self._home, exc_info=True)
            return
        from gateway.platforms.api_server_response_identity import durable_response_id
        self._conn.executemany(
            'UPDATE response_keys SET settled_at=COALESCE(?, created_at), response_id=COALESCE(response_id, ?) '
            'WHERE request_key=? AND settled_at IS NULL',
            [(at, durable_response_id(pending[a]), pending[a]) for a in set(terminal)])

    def _identity_bound(self) -> int:
        return self._max_identities or IDENTITY_RETENTION_FACTOR * self._max_size

    def _forget_identities(self, selector: str, params: tuple) -> int:
        """Drop the selected settled identities from every compact table and their replay record.

        Runs inside the caller's open transaction; ``response_keys`` goes last so the selector
        sees the same rows for each table."""
        keys = f'SELECT request_key FROM response_keys WHERE settled_at IS NOT NULL AND {selector}'
        for table, column in (('response_output_order', 'request_key'),
                              ('response_admissions', 'request_key'), ('responses', 'response_id')):
            self._conn.execute(f'DELETE FROM {table} WHERE {column} IN ({keys})', params)
        return self._conn.execute(f'DELETE FROM response_keys WHERE request_key IN ({keys})', params).rowcount

    def _evict_and_commit(self, *, ask: bool = True) -> set[str]:
        """The bounds and the deleted sessions' bodies, then the commit -> the ids dropped for a deleted session.
        Without *ask* it leaves what needs ``state.db`` to the write that follows."""
        dropped = self._drop_deleted() if ask else set()
        count = self._conn.execute("SELECT COUNT(*) FROM responses").fetchone()[0]
        if count > self._max_size:
            evict_ids = [row[0] for row in self._conn.execute(
                "SELECT response_id FROM responses ORDER BY accessed_at ASC LIMIT ?",
                (count - self._max_size,)).fetchall()]
            if evict_ids:
                placeholders = ",".join("?" for _ in evict_ids)
                # Conversation mappings pointing at evicted responses go too.
                self._conn.execute(f"DELETE FROM conversations WHERE response_id IN ({placeholders})", evict_ids)
                self._conn.execute(f"DELETE FROM responses WHERE response_id IN ({placeholders})", evict_ids)
        if ask:
            self._settle_terminal_admissions(time.time())
        excess = self._conn.execute(
            'SELECT COUNT(*) FROM response_keys WHERE settled_at IS NOT NULL').fetchone()[0] - self._identity_bound()
        if excess > 0:
            self._forget_identities('1 ORDER BY settled_at, rowid LIMIT ?', (excess,))
            # A late observer of an already-retired key may have re-allocated derivative rows.
            for table in ('response_output_order', 'response_admissions'):
                self._conn.execute(f'DELETE FROM {table} WHERE request_key NOT IN (SELECT request_key FROM response_keys)')
        if dropped:
            mark_scrub_due(self._conn)
        self._conn.commit()
        if dropped:
            self.scrub()
        return dropped

    @_locked
    def scrub(self) -> None:
        """Take text a user's delete removed out of the ``-wal`` too."""
        if self._db_path is not None:
            scrub(self._conn, "response_store.db")

    @_locked
    def scrub_if_due(self) -> None:
        """The minute timer's turn at the ``-wal`` a delete could not empty."""
        scrub_if_due(self._conn, "response_store.db")

    @_locked
    def has_answer(self, response_id: str) -> bool:
        """Whether a body with an answer is stored under the id. Nothing of it is served, so ``state.db`` is not asked."""
        return self._conn.execute(f"SELECT 1 FROM responses WHERE response_id=? AND {_RECORD}') IS NOT NULL",
                                  (response_id,)).fetchone() is not None

    @_locked
    def bind_request_key(self, key: str, fingerprint: str, *, model=None) -> bool:
        """Reserve one immutable digest before any canonical admission can run."""
        with self._conn:
            self._conn.execute('INSERT OR IGNORE INTO response_keys '
                '(request_key,fingerprint,created_at,model_json) VALUES (?,?,?,?)',
                (key, fingerprint, int(time.time()), json.dumps(model)))
            row = self._conn.execute('SELECT fingerprint FROM response_keys WHERE request_key=?', (key,)).fetchone()
        return row[0] == fingerprint

    @_locked
    def request_model(self, key: str, fallback):
        """The accepted wire label survives route changes and response-body LRU eviction."""
        with self._conn:
            # Upgrade older compact bindings only on a cache miss; their existing cached
            # envelopes keep replaying byte-for-byte through the ordinary fast path.
            self._conn.execute('UPDATE response_keys SET model_json=? WHERE request_key=? AND model_json IS NULL',
                               (json.dumps(fallback), key))
            row = self._conn.execute('SELECT model_json FROM response_keys WHERE request_key=?', (key,)).fetchone()
        return json.loads(row[0]) if row is not None else fallback

    @_locked
    def output_index(self, key: str, item_id: str) -> int:
        """Allocate before live publication; retries and parallel observers share this order.

        One compact id/integer pair per output item survives body LRU eviction. No tool output,
        reasoning text or cumulative conversation is copied into this identity table.
        """
        with self._conn:
            self._conn.execute('INSERT OR IGNORE INTO response_output_order '
                '(request_key,item_id,output_index) SELECT ?,?,COALESCE(MAX(output_index)+1,0) '
                'FROM response_output_order WHERE request_key=?', (key, item_id, key))
            row = self._conn.execute('SELECT output_index FROM response_output_order WHERE request_key=? AND item_id=?',
                                     (key, item_id)).fetchone()
        return row[0]

    @_locked
    def order_output(self, key: str, items):
        return sorted(items, key=lambda item: self.output_index(key, item['id']))

    @_locked
    def request_created_at(self, key: str) -> Optional[int]:
        row = self._conn.execute('SELECT created_at FROM response_keys WHERE request_key=?', (key,)).fetchone()
        return row[0] if row else None

    @_locked
    def request_key_matches(self, key: str, fingerprint: str) -> bool:
        row = self._conn.execute('SELECT fingerprint FROM response_keys WHERE request_key=?', (key,)).fetchone()
        return row is None or row[0] == fingerprint

    @_locked
    def request_admission(self, key: str) -> Optional[str]:
        row = self._conn.execute('SELECT admission_id FROM response_admissions WHERE request_key=?', (key,)).fetchone()
        return row[0] if row else None

    @_locked
    def bind_request_admission(self, key: str, admission_id: str) -> None:
        from persistence.core.errors import AuthorityRefusal
        with self._conn:
            self._conn.execute('INSERT OR IGNORE INTO response_admissions VALUES (?,?)', (key, admission_id))
            if self.request_admission(key) != admission_id:
                raise AuthorityRefusal('admission_conflict')

    @_locked
    def forget_unadmitted_request(self, key: str) -> None:
        with self._conn:
            self._conn.execute('DELETE FROM response_keys WHERE request_key=? AND NOT EXISTS '
                '(SELECT 1 FROM response_admissions WHERE request_key=?)', (key, key))

    @_locked
    def delete(self, response_id: str) -> bool:
        """Remove a response, conversation mappings to it and its settled Idempotency-Key
        identity (replay record included); their text leaves the ``-wal`` too. True if anything was found and deleted."""
        self._conn.execute("DELETE FROM conversations WHERE response_id = ?", (response_id,))
        cursor = self._conn.execute("DELETE FROM responses WHERE response_id = ?", (response_id,))
        self._settle_terminal_admissions(time.time())
        forgotten = self._forget_identities('response_id = ?', (response_id,))
        mark_scrub_due(self._conn)
        self._conn.commit()
        self.scrub()
        return cursor.rowcount > 0 or forgotten > 0

    @_locked
    def get_conversation(self, name: str) -> Optional[str]:
        """Get the latest response_id for a conversation name."""
        row = self._conn.execute("SELECT response_id FROM conversations WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None

    @_locked
    def set_conversation(self, name: str, response_id: str) -> None:
        """Map a conversation name to its latest response_id."""
        self._conn.execute("INSERT OR REPLACE INTO conversations (name, response_id) VALUES (?, ?)", (name, response_id))
        self._conn.commit()

    @_locked
    def close(self) -> None:
        """Close the database connection."""
        with suppress(Exception):
            self._conn.close()

    @_locked
    def __len__(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM responses").fetchone()
        return row[0] if row else 0