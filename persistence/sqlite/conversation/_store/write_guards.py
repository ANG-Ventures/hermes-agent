"""Active turn-lease and compression-lock guards on session rows."""


from __future__ import annotations
import time
from typing import Iterable, Optional
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._session_router import live_segment, rows_of
from persistence.sqlite.conversation._store.compression import _session_turn_lease_key_on_conn
from persistence.sqlite.conversation._store.messages import _check_transcript_write_guards
from persistence.sqlite.conversation._store.messages_sql import _TURN_LEASE_ROW_SQL, _stale_holder
from persistence.sqlite.conversation._store.sql_common import _COMPRESSION_LOCK_ROW_SQL


def _guarded_ids(holder: StoreHolder, conn, ids: Iterable[str]) -> set:
    """Ids in *ids* protected by a live turn lease / compression lock. Idle compression-ended
    parents are closed, not live, so they are not guarded (prune and delete share this)."""
    guarded = set()
    for sid in ids:
        held = _held_in_a_file(holder, conn, sid)
        if held or held is None and _write_guards_reject(holder, conn, sid, allow_closed_compression_parent=True):
            guarded.add(sid)
    return guarded


def _held_in_a_file(holder: StoreHolder, conn, sid: str) -> Optional[bool]:
    """The same answer for a session in a file of its own, or one whose live segment is: what guards it is there, and a
    look does not fold it. None: both are in ``state.db``."""
    if holder.session_files is None:
        return None
    now, in_files, found = time.time(), False, False
    for segment, sql, key in ((sid, _COMPRESSION_LOCK_ROW_SQL, sid),
                              (live_segment(conn, sid), _TURN_LEASE_ROW_SQL, _session_turn_lease_key_on_conn(holder, conn, sid))):
        with rows_of(holder, conn, segment) as rows:
            held = rows.execute(sql, (key,)).fetchone()
            in_files = in_files or rows is not conn
        found = found or held is not None and not _stale_holder(held, now)
    return found if in_files else None


def _write_guards_reject(holder: StoreHolder, conn, sid: str, **kwargs) -> bool:
    """True when a live turn lease / compression lock protects ``sid``; expired or
    dead-holder guards are reclaimed and fenced as a side effect."""
    from persistence.sqlite._state.errors import SessionCompressionInProgressError
    from persistence.sqlite._state.errors import SessionTurnLeaseLostError
    try:
        _check_transcript_write_guards(holder,
            conn, sid, compression_lock_holder=None, turn_lease_holder=None,
            reject_active_turn_lease=True, reject_active_compression_lock=True, **kwargs)
    except (SessionCompressionInProgressError, SessionTurnLeaseLostError):
        return True
    return False
