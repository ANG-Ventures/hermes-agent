"""The delivery-obligation verbs of the SQLite ``CoordinationRepository``: the ``delivery_obligations`` rows of the
bound profile's ``state.db``, each verb one transaction on the store's writer.

The ledger creates its own table: before a verb's transaction, the table step runs on the store's writer outside any
transaction, once per writer connection. The sweeps take the owner probe as data and claim each row guarded on its
previous owner stamp."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from typing import Any, Callable, Optional, TypeVar

from persistence.authority.coordination import (
    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_MAX_ROWS, OBLIGATION_RECONNECTED_MARKER,
    OBLIGATION_RETENTION_SECONDS, OBLIGATION_STALE_AFTER_SECONDS, ClaimedObligation, FailedObligationRow, OwnerStamp,
    RecordedOwner, RetryCandidate, RetryDue, SessionObligation, flood_not_before, is_flood_error,
)
from persistence.authority.undelivered import OBLIGATION_MAX_UNDELIVERED_ROWS, UndeliveredChat, is_unresendable
from sqlite_support import add_column_if_missing

from .._backend import translated

__all__ = ["LEDGER_PATIENCE_S", "DeliveryObligationVerbs"]

T = TypeVar("T")

# The lock wait, in seconds, of every write and read on the obligations table.
LEDGER_PATIENCE_S = 10.0
# When ``obligations_since`` last found the table missing.
OBLIGATIONS_SINCE_KEY = "gateway.delivery_obligations_since.v1"


# Creates the obligations table and adds ``adapter_profile`` to a table that predates it.
def _ensure_obligations_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS delivery_obligations (
            obligation_id TEXT PRIMARY KEY,
            session_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            thread_id TEXT,
            content TEXT NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            last_error TEXT,
            adapter_profile TEXT,
            routing_metadata TEXT,
            error_kind TEXT,
            retry_after REAL
        )"""
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(delivery_obligations)")}
    if "adapter_profile" not in columns:
        add_column_if_missing(conn, "delivery_obligations", "adapter_profile", "adapter_profile TEXT")
    if "routing_metadata" not in columns:
        add_column_if_missing(conn, "delivery_obligations", "routing_metadata", "routing_metadata TEXT")
    if "error_kind" not in columns:
        add_column_if_missing(conn, "delivery_obligations", "error_kind", "error_kind TEXT")
    if "retry_after" not in columns:
        add_column_if_missing(conn, "delivery_obligations", "retry_after", "retry_after REAL")


# Abandons stale failed rows, drops settled rows past retention, then bounds the rows no resend will deliver and
# the whole table.
def _prune_unlocked(conn, now: float) -> None:
    """Retention DELETEs on the caller's open connection; must run inside the caller's transaction."""
    # A failed row past the stale cutoff is what the sweeps would abandon; a live owner's whole-chat
    # death row is skipped by every runtime sweep, so age it out here instead of waiting for a restart.
    conn.execute(
        """UPDATE delivery_obligations SET state='abandoned', updated_at=?
           WHERE state='failed' AND created_at < ?""", (now, now - OBLIGATION_STALE_AFTER_SECONDS))
    conn.execute(
        """DELETE FROM delivery_obligations
           WHERE state IN ('delivered', 'abandoned') AND updated_at < ?""", (now - OBLIGATION_RETENTION_SECONDS,))
    # Runs in every reply's transaction, so the usual cases below read no rows: fetching one hands the GIL
    # over, and with many turns running a scan of the full table held the write lock for seconds.
    total, undelivered = conn.execute(
        "SELECT COUNT(*), COUNT(CASE WHEN state IN ('failed', 'abandoned') THEN 1 END) FROM delivery_obligations"
    ).fetchone()
    if undelivered > OBLIGATION_MAX_UNDELIVERED_ROWS:
        total -= _evict_unresendable(conn)
    excess = total - OBLIGATION_MAX_ROWS
    if excess > 0:  # Shared cap: delivered first, then rows no resend will deliver, then the owed/in-flight rest.
        excess -= conn.execute(
            """DELETE FROM delivery_obligations WHERE obligation_id IN (
                   SELECT obligation_id FROM delivery_obligations WHERE state='delivered'
                   ORDER BY updated_at, rowid LIMIT ?)""", (excess,)).rowcount
    if excess > 0:
        _evict_undelivered(conn, excess)


def _evict_unresendable(conn) -> int:
    """Own bound for rows that will never be resent: abandoned rows (oldest first), then failed rows whose
    chat is dead or whose retries are spent (oldest first). Any other failed row is still owed (reconnect,
    flood, backoff, boot sweep) and is neither counted nor evicted; pending/attempting rows are in flight."""
    terminal = [oid for oid, state, platform, err, attempts, kind in conn.execute(
        """SELECT obligation_id, state, platform, last_error, attempts, error_kind FROM delivery_obligations
           WHERE state IN ('failed', 'abandoned')
           ORDER BY CASE state WHEN 'abandoned' THEN 0 ELSE 1 END, created_at ASC""").fetchall()
        if state == "abandoned" or is_unresendable(platform, err, attempts, max_attempts=OBLIGATION_MAX_ATTEMPTS, error_kind=kind)]
    evicted = terminal[:max(len(terminal) - OBLIGATION_MAX_UNDELIVERED_ROWS, 0)]
    conn.executemany("DELETE FROM delivery_obligations WHERE obligation_id=?", [(oid,) for oid in evicted])
    return len(evicted)


def _evict_undelivered(conn, excess: int) -> None:
    """Drop *excess* rows of a table with no delivered row left: abandoned, then dead failures, then the rest."""
    def _rank(state, platform, err, attempts, kind):
        if state == "abandoned":
            return 1
        dead = state == "failed" and is_unresendable(platform, err, attempts, max_attempts=OBLIGATION_MAX_ATTEMPTS, error_kind=kind)
        return 2 if dead else 3
    rows = sorted(conn.execute(
        "SELECT obligation_id, state, platform, last_error, attempts, error_kind, updated_at FROM delivery_obligations"
    ).fetchall(), key=lambda r: (_rank(*r[1:6]), r[6]))
    conn.executemany("DELETE FROM delivery_obligations WHERE obligation_id=?", [(r[0],) for r in rows[:excess]])


def _claimed_row(oid, session_key, platform, chat_id, thread_id, content, attempts, profile, *,
                 needs_marker: bool, runtime: bool = False, flood: bool = False,
                 last_error: Optional[str] = None, routing_metadata: Optional[str] = None,
                 created_at: float = 0.0) -> ClaimedObligation:
    """A claimed row for redelivery. A marked row names its own cause: ``flood`` gets the flood marker at boot or at
    runtime, a ``runtime`` reconnect replay the reconnect marker, and a boot-recovered crash the caller's restart
    marker default (``marker`` None). ``last_error`` is the row's pre-claim error."""
    marker = OBLIGATION_FLOOD_MARKER if flood else (OBLIGATION_RECONNECTED_MARKER if runtime else None)
    return ClaimedObligation(
        obligation_id=oid, session_key=session_key, platform=platform, chat_id=chat_id, thread_id=thread_id,
        content=content, needs_marker=needs_marker, marker=marker if needs_marker and marker else None,
        profile=profile, runtime_recovery=runtime, last_error=last_error or None, attempts=attempts + 1,
        routing_metadata=routing_metadata, created_at=created_at)


def _expected_profile(profile: Optional[str]) -> str:
    return "default" if not profile or profile == "default" else str(profile)


class DeliveryObligationVerbs:
    """The obligation verbs; the host class provides ``_ledger_write``, ``_ledger_read``, ``_ledger_probe_read`` and ``_ledger_setup``."""

    _ledger_write: Callable[..., Any]
    _ledger_read: Callable[..., Any]
    _ledger_probe_read: Callable[..., Any]
    _ledger_setup: Callable[..., Any]

    def _obligation_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """``fn(conn)`` through ``_ledger_write``, after the table step."""
        self._ledger_setup(_ensure_obligations_table)
        return self._ledger_write(fn)

    def _obligation_read(self, read: Callable[[sqlite3.Connection], T]) -> T:
        """``read(conn)`` through ``_ledger_read``, after the table step."""
        self._ledger_setup(_ensure_obligations_table)
        return self._ledger_read(read)

    # Records a pending obligation owned by ``owner``, replacing a row with the same id, then prunes.
    def record_delivery_obligation(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                   thread_id: Optional[str], content: str, adapter_profile: Optional[str] = None,
                                   owner: OwnerStamp, routing_metadata: Optional[str] = None) -> None:
        now, (pid, started) = time.time(), (owner.pid, owner.started_at)
        def _do(conn):
            conn.execute(
                """INSERT OR REPLACE INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile, routing_metadata)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?)""",
                (obligation_id, session_key, platform, str(chat_id), str(thread_id) if thread_id else None,
                 content, now, now, pid, started, str(adapter_profile).strip() if adapter_profile else "default",
                 routing_metadata))
            _prune_unlocked(conn, now)
        with translated():
            self._obligation_write(_do)

    def record_crash_left_reply(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                thread_id: Optional[str], content: str, since: float,
                                adapter_profile: Optional[str] = None,
                                routing_metadata: Optional[str] = None) -> None:
        """Adopt a reply a killed process persisted but never ledgered: unowned and ``attempting``, a no-op when the
        same reply was ledgered since ``since``."""
        now = time.time()
        def _do(conn):
            conn.execute(
                """INSERT OR IGNORE INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile, routing_metadata)
                   SELECT ?, ?, ?, ?, ?, ?, 'attempting', 0, ?, ?, NULL, NULL, ?, ?
                   WHERE NOT EXISTS (SELECT 1 FROM delivery_obligations
                                     WHERE session_key = ? AND content = ? AND created_at >= ?)""",
                (obligation_id, session_key, platform, str(chat_id), str(thread_id) if thread_id else None,
                 content, now, now, str(adapter_profile).strip() if adapter_profile else "default",
                 routing_metadata, session_key, content, since))
        with translated():
            self._obligation_write(_do)

    # Sets one row's state and error whatever its owner; the error keeps its first 500 characters. An ``abandoned``
    # row stays as it is: a send in flight when its profile was purged reports back later, and must not revive it.
    def _update_state(self, obligation_id: str, state: str, error: str = "",
                      error_kind: Optional[str] = None, retry_after: Optional[float] = None) -> None:
        def _do(conn):
            conn.execute(
                """UPDATE delivery_obligations
                   SET state=?, updated_at=?, last_error=?, error_kind=?, retry_after=?
                   WHERE obligation_id=? AND state<>'abandoned'""",
                (state, time.time(), error[:500] if error else None, error_kind, retry_after, obligation_id))
        with translated():
            self._obligation_write(_do)

    def mark_obligation_attempting(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, "attempting")

    def mark_obligation_delivered(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, "delivered")

    def mark_obligation_failed(self, *, obligation_id: str, error: str = "",
                               error_kind: Optional[str] = None, retry_after: Optional[float] = None) -> None:
        self._update_state(obligation_id, "failed", error, error_kind, retry_after)

    def release_runtime_obligation_claim(self, *, obligation_id: str, error: str = '', owner: OwnerStamp,
                                         refund: bool = True) -> bool:
        """Return an unsent runtime claim to ``failed``, its attempt given back with ``refund``, fail-closed to the exact
        process instance and ``attempting`` state."""
        pid, started = owner.pid, owner.started_at
        if started is None:
            return False
        def _do(conn):
            cursor = conn.execute(
                """UPDATE delivery_obligations
                   SET state='failed', attempts=MAX(0, attempts - ?),
                       updated_at=?, last_error=?,
                       error_kind=CASE WHEN error_kind='rate_limited' THEN error_kind END
                   WHERE obligation_id=? AND state='attempting'
                     AND owner_pid IS ? AND owner_started_at IS ?""",
                (int(refund), time.time(), error[:500] if error else None, obligation_id, pid, started))
            return bool(cursor.rowcount)
        with translated():
            return self._obligation_write(_do)

    def spend_obligation_attempt(self, *, obligation_id: str, owner: OwnerStamp) -> bool:
        if owner.started_at is None:
            return False
        def _do(conn):
            return bool(conn.execute(
                """UPDATE delivery_obligations SET attempts=attempts+1
                    WHERE obligation_id=? AND state IN ('attempting', 'failed')
                      AND owner_pid IS ? AND owner_started_at IS ?""",
                (obligation_id, owner.pid, owner.started_at)).rowcount)
        with translated():
            return self._obligation_write(_do)

    # The caller probes owner liveness and passes the dead owners as ``dead_owners``.
    def sweep_recoverable_obligations(self, *, now: Optional[float] = None,
                                      deliverable_platforms: Optional[frozenset[str]] = None,
                                      deliverable_targets: Optional[frozenset[tuple[str, str]]] = None,
                                      owner: OwnerStamp,
                                      dead_owners: frozenset[RecordedOwner], spend: bool = True) -> tuple[ClaimedObligation, ...]:
        """Claim undelivered rows of dead owners: each claim re-stamps the owner, moves the row to ``attempting`` and
        spends an attempt (unless ``spend`` is off), guarded on the previous owner stamp. Exhausted or stale rows become ``abandoned``; a
        flood row inside its wait is adopted without spending an attempt; rows of a platform or target the caller
        cannot send on are left alone."""
        now, (pid, started) = now if now is not None else time.time(), (owner.pid, owner.started_at)
        def _do(conn):
            claimed: list[ClaimedObligation] = []
            rows = conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, state, attempts, created_at,
                          owner_pid, owner_started_at, adapter_profile, last_error, updated_at, routing_metadata, error_kind, retry_after
                   FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')"""
            ).fetchall()
            for (oid, session_key, platform, chat_id, thread_id, content, state, attempts, created_at,
                 owner_pid, owner_started_at, adapter_profile, last_error, updated_at, routing_metadata, error_kind, retry_after) in rows:
                if RecordedOwner(pid=owner_pid, started_at=owner_started_at) not in dead_owners:
                    continue  # a live gateway still owns this row
                if (attempts >= OBLIGATION_MAX_ATTEMPTS or (now - created_at) > OBLIGATION_STALE_AFTER_SECONDS
                        or (state == "failed" and platform == "discord" and error_kind == "not_found")):
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=? WHERE obligation_id=?""", (now, oid))
                    continue
                if ((deliverable_platforms is not None and platform not in deliverable_platforms)
                        or (deliverable_targets is not None
                            and (platform, adapter_profile) not in deliverable_targets)):
                    continue  # no adapter this boot: claiming would spend an attempt on a no-op
                flood_row = state == "failed" and is_flood_error(last_error, error_kind, retry_after)
                if flood_row and now < flood_not_before(updated_at, last_error, error_kind, retry_after):
                    # Still inside the platform's wait: adopt the dead owner's row without spending an attempt.
                    cursor = conn.execute(
                        """UPDATE delivery_obligations
                           SET owner_pid=?, owner_started_at=?,
                               adapter_profile=COALESCE(adapter_profile, 'default')
                           WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                        (pid, started, oid, owner_pid, owner_pid))
                    if cursor.rowcount:
                        claimed.append(ClaimedObligation(
                            obligation_id=oid, session_key=session_key, platform=platform, chat_id=chat_id,
                            thread_id=thread_id, content=content, profile=adapter_profile or "default",
                            attempts=attempts, created_at=created_at, adopted=True, not_before=flood_not_before(updated_at, last_error, error_kind, retry_after)))
                    continue
                # Every claim starts a send, so the row leaves 'pending'/'failed' for 'attempting' in the same CAS; a
                # claimed flood row also drops its stale refusal.
                cursor = conn.execute(
                    """UPDATE delivery_obligations
                       SET owner_pid=?, owner_started_at=?, attempts=attempts+?, updated_at=?,
                           adapter_profile=COALESCE(adapter_profile, 'default'), state='attempting',
                           last_error=CASE WHEN ? THEN NULL ELSE last_error END
                       WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                    (pid, started, int(spend), now, 1 if flood_row else 0, oid, owner_pid, owner_pid))
                if cursor.rowcount:
                    # A never-claimed pending row was never sent: redeliver plainly; anything else carries a marker.
                    claimed.append(_claimed_row(oid, session_key, platform, chat_id, thread_id, content, attempts,
                                                adapter_profile or "default",
                                                needs_marker=state != "pending" or attempts > 0, flood=flood_row,
                                                last_error=last_error, created_at=created_at,
                                                routing_metadata=routing_metadata))
            return tuple(claimed)
        with translated():
            return self._obligation_write(_do)

    # The caller computes each row's deadline and passes it in ``due``; a row is claimed only while it is as the
    # candidate read saw it.
    def sweep_failed_obligations_for_runtime(self, platform: str, *, now: Optional[float] = None,
                                             profile: Optional[str] = None, owner: OwnerStamp,
                                             due: Sequence[RetryDue], spend: bool = True) -> tuple[ClaimedObligation, ...]:
        """Claim this process's failed rows that are due for another send, for one adapter: only rows stamped to
        this exact process instance and profile, every update guarded by the prior owner stamp and ``failed``
        state. Claimed rows always carry a marker: the reconnect one, or the flood one."""
        now, (pid, started) = now if now is not None else time.time(), (owner.pid, owner.started_at)
        if started is None:  # PID alone cannot tell this process from a stale row left after PID reuse
            return ()
        expected_profile = _expected_profile(profile)
        def _do(conn):
            claimed: list[ClaimedObligation] = []
            rows = conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, attempts, created_at, owner_pid,
                          owner_started_at, last_error, adapter_profile, updated_at, routing_metadata, error_kind, retry_after
                   FROM delivery_obligations
                   WHERE state='failed' AND platform=?""", (platform,)).fetchall()
            current = {row[0]: row for row in rows}
            for item in due:
                row = current.get(item.obligation_id)
                if row is None:
                    continue
                (oid, session_key, row_platform, chat_id, thread_id, content, attempts, created_at,
                 owner_pid, owner_started_at, last_error, adapter_profile, updated_at, routing_metadata, error_kind, retry_after) = row
                # Exact process-start matching prevents PID reuse from stealing work.
                if adapter_profile != expected_profile or owner_pid != pid or owner_started_at != started:
                    continue
                if (updated_at, last_error, attempts, error_kind, retry_after) != (
                        item.updated_at, item.last_error, item.attempts, item.error_kind, item.retry_after):
                    continue  # changed since the candidate read
                owner_guard = (now, oid, owner_pid, owner_started_at)
                if attempts >= OBLIGATION_MAX_ATTEMPTS or (now - created_at) > OBLIGATION_STALE_AFTER_SECONDS:
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=?
                           WHERE obligation_id=? AND state='failed'
                             AND owner_pid IS ? AND owner_started_at IS ?""", owner_guard)
                    continue
                if now < item.not_before:
                    continue  # the platform's wait or the backoff has not passed
                # Keep typed fields until settlement: an unsent claim can be refunded
                # without losing the platform wait, even if the error text was opaque.
                cursor = conn.execute(
                    """UPDATE delivery_obligations
                       SET state='attempting', attempts=attempts+?, updated_at=?, last_error=NULL
                       WHERE obligation_id=? AND state='failed'
                         AND owner_pid IS ? AND owner_started_at IS ?""", (int(spend), *owner_guard))
                if cursor.rowcount:
                    claimed.append(_claimed_row(oid, session_key, row_platform, chat_id, thread_id, content,
                                                attempts, adapter_profile, needs_marker=True, runtime=True,
                                                flood=is_flood_error(last_error, error_kind, retry_after), last_error=last_error,
                                                routing_metadata=routing_metadata, created_at=created_at))
            return tuple(claimed)
        with translated():
            return self._obligation_write(_do)

    # The read behind the retry schedule; the caller aggregates it per adapter.
    def list_owned_failed_obligations(self, *, owner: OwnerStamp) -> tuple[FailedObligationRow, ...]:
        pid, started = owner.pid, owner.started_at
        if started is None:
            return ()
        def _read(conn):
            return conn.execute(
                """SELECT obligation_id, platform, adapter_profile, updated_at, last_error, attempts, created_at, error_kind, retry_after
                   FROM delivery_obligations
                   WHERE state='failed' AND owner_pid IS ? AND owner_started_at IS ?""", (pid, started)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(FailedObligationRow(obligation_id=oid, platform=platform, adapter_profile=adapter_profile, updated_at=updated_at,
                                         last_error=last_error, attempts=attempts, created_at=created_at,
                                         error_kind=error_kind, retry_after=retry_after)
                     for oid, platform, adapter_profile, updated_at, last_error, attempts, created_at, error_kind, retry_after in rows)

    # The read behind the gateway's failed-day report.
    def list_undelivered_chats(self, *, since: float) -> tuple[UndeliveredChat, ...]:
        def _read(conn):
            return conn.execute(
                """SELECT platform, chat_id, COUNT(*), MAX(last_error) FROM delivery_obligations
                   WHERE state IN ('failed', 'abandoned') AND created_at >= ?
                   GROUP BY platform, chat_id ORDER BY COUNT(*) DESC, platform, chat_id""", (since,)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(UndeliveredChat(platform=platform, chat_id=chat_id, count=count, last_error=last_error)
                     for platform, chat_id, count, last_error in rows)

    # The owner stamps of rows still awaiting delivery: pending, attempting or failed.
    def list_obligation_owners(self) -> frozenset[RecordedOwner]:
        def _read(conn):
            return conn.execute(
                """SELECT DISTINCT owner_pid, owner_started_at
                   FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')""").fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return frozenset(RecordedOwner(pid=pid, started_at=started) for pid, started in rows)

    # The candidate read of ``sweep_failed_obligations_for_runtime``, kept to this process instance and profile.
    def list_runtime_retry_candidates(self, platform: str, *, profile: Optional[str] = None,
                                      owner: OwnerStamp) -> tuple[RetryCandidate, ...]:
        pid, started = owner.pid, owner.started_at
        if started is None:
            return ()
        expected_profile = _expected_profile(profile)
        def _read(conn):
            return conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, attempts, created_at, owner_pid,
                          owner_started_at, last_error, adapter_profile, updated_at, error_kind, retry_after
                   FROM delivery_obligations
                   WHERE state='failed' AND platform=?""", (platform,)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(RetryCandidate(obligation_id=oid, updated_at=updated_at, last_error=last_error, attempts=attempts,
                                    error_kind=error_kind, retry_after=retry_after)
                     for (oid, _session_key, _platform, _chat_id, _thread_id, _content, attempts, _created_at,
                          owner_pid, owner_started_at, last_error, adapter_profile, updated_at, error_kind, retry_after) in rows
                     if adapter_profile == expected_profile and owner_pid == pid and owner_started_at == started)

    # Every obligation of one conversation, oldest first. Every claim of a chat's message reads this, so it does not
    # create the table: that takes the writer, and a held writer would stall the claim for ``LEDGER_PATIENCE_S``.
    def list_session_obligations(self, *, session_key: str) -> tuple[SessionObligation, ...]:
        def _read(conn):
            columns = {row[1] for row in conn.execute("PRAGMA table_info(delivery_obligations)")}
            if "retry_after" not in columns:
                return None if columns else ()  # None: an older build's table, which gets its missing columns first
            return conn.execute(
                """SELECT obligation_id, platform, state, owner_pid, owner_started_at, attempts, created_at, updated_at,
                          last_error, error_kind, retry_after
                   FROM delivery_obligations WHERE session_key=? ORDER BY created_at, rowid""", (session_key,)).fetchall()
        with translated():
            if (rows := self._ledger_read(_read)) is None:
                rows = self._obligation_read(_read)
        return tuple(SessionObligation(oid, platform, state, RecordedOwner(pid=pid, started_at=started), *rest)
                     for oid, platform, state, pid, started, *rest in rows)

    def obligations_since(self) -> float:
        def _read(conn):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_obligations'").fetchone():
                return None
            row = conn.execute("SELECT value FROM state_meta WHERE key=?", (OBLIGATIONS_SINCE_KEY,)).fetchone()
            return float(row[0]) if row else 0.0
        def _create(conn):
            if (since := _read(conn)) is None:
                _ensure_obligations_table(conn)
                since = time.time()
                conn.execute("INSERT OR REPLACE INTO state_meta(key, value) VALUES (?, ?)", (OBLIGATIONS_SINCE_KEY, repr(since)))
            return since
        with translated():
            if (since := self._ledger_read(_read)) is None:
                since = self._ledger_write(_create)
            self._ledger_setup(_ensure_obligations_table)  # done once, so no later verb makes a lost table again unnoticed
            return since

    # Non-creating probe read: sessions with an undelivered obligation and the newest one's ``created_at``, keeping
    # the handle's own lock wait.
    def list_pending_obligation_sessions(self) -> dict[str, float]:
        def _read(conn):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_obligations'"
            ).fetchone():
                return ()
            return conn.execute(
                """SELECT session_key, MAX(created_at) FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed') GROUP BY session_key""").fetchall()
        with translated():
            rows = self._ledger_probe_read(_read)
        return dict(rows)
