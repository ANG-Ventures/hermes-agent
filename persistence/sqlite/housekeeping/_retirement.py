"""The reclaim of aged-out deletion tombstones, a module function on the open connection: the prune runs it after its
deletes, and ``expire_retired_receipts`` runs it alone, so it does not depend on ``sessions.auto_prune``.
The deletion fence itself is the conversation store's (``conversation._store.retirement``)."""

from __future__ import annotations

import json
import time

from persistence.conversation.sessions import SESSION_TEXT_PREFIXES

from ..conversation._store.retirement import RETIRED_PREFIX
from ..conversation._store.terminal import ADMISSION_PREFIX, RESULT_PREFIX, WORKER_PREFIX, identity_key, steer_evidence_key
from ..gateway._routes import _EXPIRED, RETRY_HORIZON_S, ROUTE_FENCE_PREFIX, _reclaim_expired

__all__ = ["prune_retired_tombstones"]


def prune_retired_tombstones(conn, older_than=RETRY_HORIZON_S):
    """Reclaim deletion tombstones retired more than *older_than* seconds ago: the terminal admission
    with its identity pointer, terminal workers and a sweep's (``expires``)
    retired-session marker or shared routing fence. An admission's interrupted-steer evidence goes with its tombstone. A user delete's marker is the deletion fence itself and is never
    reclaimed: it holds only ``retired_at``, and without it a deleted id could be recreated,
    re-admitted or reissued as a Bot Chat generation.
    Tombstones written before ``retired_at`` existed are stamped now and age from this pass.
    The chat text an earlier release's delete left behind goes too (:func:`_drop_left_behind_text`).
    Returns how many rows of it went."""
    from ..gateway.turn_facts import prune as prune_turn_facts

    prefixes = (ADMISSION_PREFIX, WORKER_PREFIX)
    now = time.time()
    for prefix in prefixes:
        conn.execute("UPDATE state_meta SET value=json_set(value, '$.retired_at', ?) WHERE key GLOB ? "
                     "AND json_valid(value) AND json_extract(value, '$.retired_at') IS NULL", (now, prefix + '*'))
    cutoff = now - older_than
    left_behind = _drop_left_behind_text(conn, cutoff)
    for key, raw in conn.execute(f'SELECT key,value FROM state_meta WHERE key GLOB ? AND {_EXPIRED}',
                                 (ADMISSION_PREFIX + '*', cutoff)).fetchall():
        row = json.loads(raw)
        conn.execute('DELETE FROM state_meta WHERE key IN (?,?,?)', (key,
                     identity_key(row['principal_id'], row['target_session_id'], row['request_id']),
                     steer_evidence_key(row['admission_id'])))
    conn.execute(f'DELETE FROM state_meta WHERE key GLOB ? AND {_EXPIRED}', (WORKER_PREFIX + '*', cutoff))
    for prefix in (RETIRED_PREFIX, ROUTE_FENCE_PREFIX):
        _reclaim_expired(conn, prefix, cutoff)
    prune_turn_facts(conn, cutoff)
    return left_behind


def _drop_left_behind_text(conn, cutoff):
    """Drop the stored results of retired admissions, and the goal, loop and heartbeat of each session with no row
    (an id recreated beside its marker keeps its own). Deletes used to keep these; returns the rows dropped.

    A retired id's go at once. An id without a marker was deleted before markers existed, or its sweep marker was
    reclaimed; or its chat is new and has a goal before its first turn writes the session row. So those wait until
    every time in the value is before *cutoff*."""
    dropped = conn.execute(
        "DELETE FROM state_meta WHERE key IN (SELECT ? || substr(t.key, ?) FROM state_meta t WHERE t.key GLOB ?)",
        (RESULT_PREFIX, len(ADMISSION_PREFIX) + 1, ADMISSION_PREFIX + '*')).rowcount
    for prefix in SESSION_TEXT_PREFIXES:
        dropped += conn.execute(
            "DELETE FROM state_meta WHERE key GLOB :prefix || '*' "
            "AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.id = substr(state_meta.key, :start)) "
            "AND (EXISTS (SELECT 1 FROM state_meta r WHERE r.key = :retired || substr(state_meta.key, :start)) "
            "OR NOT EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(state_meta.value) THEN state_meta.value "
            "ELSE '{}' END) f WHERE f.type IN ('integer', 'real') AND f.key GLOB '*_at' AND f.atom >= :cutoff))",
            {'prefix': prefix, 'start': len(prefix) + 1, 'retired': RETIRED_PREFIX, 'cutoff': cutoff}).rowcount
    return dropped
