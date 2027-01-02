"""The deletion fence: retired-id checks, retirement of sessions with their receipts and routes; clearing a transcript."""


import json
import logging
import sqlite3
import time
import uuid
import weakref
from contextlib import contextmanager
from persistence.conversation.messages import ReadCheck
from persistence.core.errors import AuthorityRefusal, SessionFileRefused
from persistence.conversation.sessions import PROVIDER_OUTAGE_PREFIX, SESSION_TEXT_PREFIXES
from persistence.sqlite._last_active import _recompute_effective_last_active_for_session
from persistence.sqlite._state.keys import admission_fingerprint, prefix_range
from persistence.sqlite._state.readpool import _LONG_READ_FDS, _fd_headroom_ok
from persistence.core.canonical import canonical_json as _json
from persistence.sqlite.authority._queue_hold import (
    HOLD_EARNED_PREFIX, HOLD_RELEASE_PREFIX, QUEUE_HOLD_PREFIX, QUEUE_RUN_PREFIX)
from persistence.sqlite.conversation._store.messages_sql import _RESET_COUNTERS_SQL
from sqlite_support import _on_disk_journal_mode, apply_database_pragmas


RETIRED_PREFIX = 'gateway.retired_session.v1.'
#: The ``state_meta`` row a user's delete writes in its own transaction: the text it removed is still in the ``-wal``.
#: ``SQLiteSessionMaintenance.scrub_wal`` takes it back.
WAL_SCRUB_DUE = 'wal.scrub.due.v1'
#: Its twin for the full-text indexes, which keep the words of a deleted row until their segments merge.
#: ``SQLiteSessionMaintenance.scrub_index`` takes it back.
INDEX_SCRUB_DUE = 'fts.scrub.due.v1'
#: One row per chat a user deleted, ``<prefix><session id>``: the context engine's own store may still hold it.
#: ``SQLiteSessionMaintenance.settle_context_forget`` takes it back.
CONTEXT_FORGET_PREFIX = 'context.forget.due.v1.'
logger = logging.getLogger("hermes_state")
#: The holders of the stores opened under ``sqlite-sessions``, which have the home-file pieces: a delete on one gives
#: up a session's own file first (``files=holder in FILE_STORES``). On any other store no statement is run for them.
FILE_STORES: weakref.WeakSet = weakref.WeakSet()


VIEWER_CLOSE_PREFIX = 'gateway.viewer_close.v1:'


def retired_in(conn, session_id):
    return conn.execute('SELECT 1 FROM state_meta WHERE key=?', (RETIRED_PREFIX + session_id,)).fetchone() is not None


def create_conflict(conn, session_id):
    """``(code, message)`` refusing a create of the explicit *session_id*, else None: a live row, or a
    deleted (retired) id. A row recreated beside the fence would list fine and refuse every turn."""
    if conn.execute('SELECT 1 FROM sessions WHERE id=?', (session_id,)).fetchone():
        return 'session_exists', 'Session already exists'
    if retired_in(conn, session_id):
        return 'session_deleted', 'Session was deleted; its id cannot be reused'
    return None


_TRANSCRIPT_FIELDS = frozenset({'messages', 'last_reasoning', 'tools', '_turn_user_row'})


def _compact_result(conn, admission_id):
    """A live session's result past the retry horizon keeps its outcome (final response, flags,
    usage/accounting) but not the transcript copies a turn result carries (cumulative ``messages``,
    reasoning, the settled ``_turn_user_row``). A deleted session's result is dropped whole."""
    from persistence.sqlite.conversation._store.terminal import RESULT_PREFIX, encode_result, load_result
    saved = conn.execute('SELECT value FROM state_meta WHERE key=?', (RESULT_PREFIX + admission_id,)).fetchone()
    if saved is None:
        return
    value = load_result(saved[0])
    result = value.get('result')
    if isinstance(result, dict):
        value['result'] = {**{k: v for k, v in result.items() if k not in _TRANSCRIPT_FIELDS}, 'messages': []}
    conn.execute('UPDATE state_meta SET value=? WHERE key=?', (_json(encode_result(value)), RESULT_PREFIX + admission_id))


def retire_terminal_receipts(conn, session_ids, *, media_root):
    from persistence.sqlite.conversation._store.terminal import ADMISSION_PREFIX, RESULT_PREFIX, WORKER_PREFIX, identity_key
    for sid in session_ids:
        admissions = conn.execute('SELECT * FROM session_admissions WHERE target_session_id=?', (sid,)).fetchall()
        workers = conn.execute('SELECT * FROM worker_executions WHERE session_id=?', (sid,)).fetchall()
        states = {r['status'] for r in [*admissions, *workers]} - {'terminal'}
        if states:
            raise AuthorityRefusal('unknown_execution' if 'unknown' in states else 'session_busy')
        for raw in admissions:
            row = dict(raw)
            from persistence.sqlite.conversation._store.media import retire_media
            retire_media(conn, json.loads(row['payload_json']), row['request_id'], media_root=media_root)
            # Keep the digest and outcome, so an exact retry is recognised and never runs again, but no
            # copy of what was said: not the input, and not the reply its stored result holds.
            row['payload_json'] = '{}'
            row['lineage_json'] = '[]'
            row['retired_at'] = time.time()
            conn.execute('DELETE FROM state_meta WHERE key=?', (RESULT_PREFIX + row['admission_id'],))
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                         (ADMISSION_PREFIX + row['admission_id'], _json(row)))
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                         (identity_key(row['principal_id'], sid, row['request_id']), json.dumps(row['admission_id'])))
        for raw in workers:
            row = dict(raw)
            receipts = [dict(r) for r in conn.execute(
                'SELECT sequence,payload_digest,result_json FROM worker_receipts WHERE execution_id=? ORDER BY sequence',
                (row['execution_id'],))]
            # A terminal worker can only replay an explicit ``execution.finish`` receipt. Every
            # other result (history/context reads) is user data that must not outlive the delete,
            # even when it is the last one: settlement terminalizes a failed worker without a
            # finish receipt. Digests stay so a late duplicate is still recognised as a conflict.
            closing = admission_fingerprint(canonical_target=sid,
                payload={'operation': 'execution.finish', 'payload': {}})
            for receipt in receipts:
                if receipt['payload_digest'] != closing:
                    receipt['result_json'] = None
            row['receipts'] = receipts
            row['retired_at'] = time.time()
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                         (WORKER_PREFIX + row['execution_id'], _json(row)))
            conn.execute('DELETE FROM worker_receipts WHERE execution_id=?', (row['execution_id'],))
            from persistence.sqlite.workers._receipt import drop_annotation_pages
            drop_annotation_pages(conn, row['execution_id'])
        conn.execute('DELETE FROM worker_executions WHERE session_id=?', (sid,))
        conn.execute('DELETE FROM session_admissions WHERE target_session_id=?', (sid,))


def _drop_answers_admitted_elsewhere(conn, session_ids):
    """A turn is admitted on the root of a compressed chat and answered on its continuation. When only the
    continuation goes, the root's admission stays (its digest refuses an exact retry), without what was said:
    the stored result keeps the session id, flags and usage, and the payload loses its input."""
    from persistence.sqlite.conversation._store.terminal import RESULT_PREFIX
    ids = json.dumps(list(session_ids))
    rows = conn.execute(
        """WITH RECURSIVE above(id) AS (
               SELECT parent_session_id FROM sessions WHERE id IN (SELECT value FROM json_each(?1))
               UNION SELECT s.parent_session_id FROM sessions s JOIN above ON s.id=above.id)
           SELECT a.admission_id, a.payload_json, m.key, m.value FROM above
           JOIN session_admissions a ON a.target_session_id=above.id AND a.status='terminal'
           JOIN state_meta m ON m.key=?2 || a.admission_id
           WHERE above.id NOT IN (SELECT value FROM json_each(?1))
             AND CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.result.session_id') END
                 IN (SELECT value FROM json_each(?1))""",
        (ids, RESULT_PREFIX)).fetchall()
    for admission_id, raw_payload, key, raw in rows:
        saved, payload = json.loads(raw), json.loads(raw_payload)
        kept = {k: v for k, v in saved['result'].items()
                if k == 'session_id' or v is None or isinstance(v, (bool, int, float))}
        conn.execute('UPDATE state_meta SET value=? WHERE key=?', (_json(
            {'result': {**kept, 'final_response': '', 'messages': []}, 'usage': saved.get('usage') or {}}), key))
        payload['text'] = ''
        if isinstance(payload.get('api_turn_v1'), dict):
            payload['api_turn_v1']['history'] = None
        conn.execute('UPDATE session_admissions SET payload_json=? WHERE admission_id=?', (_json(payload), admission_id))


_LIVE_LEDGER_SQL = """SELECT 1 FROM session_admissions WHERE target_session_id=? AND status IN ('queued','started','unknown')
    UNION ALL SELECT 1 FROM worker_executions WHERE session_id=? AND status IN ('registered','running','unknown') LIMIT 1"""


def retire_sessions(conn, session_ids, *, expiring=(), swept=False, media_root, files=False):
    """The complete deletion fence for ids that are being deleted in this transaction.

    Terminal receipts alone are not enough: without the ``RETIRED_PREFIX`` marker an exact
    retry of a settled request reports ``not_found`` instead of its terminal receipt, a late
    accounting/constructor backfill recreates the deleted row, and the same request is then
    admitted a second time against it. Every delete path (canonical mutate, legacy
    ``delete_session*``, prunes and sweeps) must publish the whole fence, so it lives here once.
    The marker of an id in *expiring* (a housekeeping sweep's) ages out at the retry horizon. Without *swept* the
    marker of every other id says ``deleted``: the user's own delete (``deleted_sessions``), and the text it removes
    is marked as still being in the ``-wal`` (``WAL_SCRUB_DUE``), the search indexes (``INDEX_SCRUB_DUE``) and the
    context engine's store (``CONTEXT_FORGET_PREFIX``). *files*: the store has session files (``FILE_STORES``), so each
    id gives up its own first."""
    if files:
        _give_up_files(conn, session_ids)
    retire_terminal_receipts(conn, session_ids, media_root=media_root)
    _drop_answers_admitted_elsewhere(conn, session_ids)
    retire_mutation_receipts(conn, session_ids)
    retire_routes(conn, session_ids, expiring=expiring, swept=swept)
    from persistence.sqlite.conversation._store.local import retire_local_receipts
    retire_local_receipts(conn, session_ids)
    if not swept and (deleted := set(session_ids).difference(expiring)):
        mark_wal_scrub_due(conn)
        mark_context_forget_due(conn, deleted)
        # Not for an empty chat: a pass over the indexes rewrites them whole.
        if conn.execute('SELECT 1 FROM messages WHERE session_id IN (SELECT value FROM json_each(?)) LIMIT 1',
                        (json.dumps(list(session_ids)),)).fetchone():
            mark_index_scrub_due(conn)


def mark_wal_scrub_due(conn):
    _mark_due(conn, WAL_SCRUB_DUE)


def mark_index_scrub_due(conn):
    _mark_due(conn, INDEX_SCRUB_DUE)


def mark_context_forget_due(conn, session_ids):
    for sid in session_ids:
        _mark_due(conn, CONTEXT_FORGET_PREFIX + sid)


def _mark_due(conn, key):
    conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, uuid.uuid4().hex))


def clear_messages(holder, session_id):
    """Delete every row of a session and zero its message and tool-call counters; no write guard applies. The words
    leave the search indexes as after a delete: a later one finds no row left to ask that for."""
    from persistence.sqlite.conversation._store.deleted_rows import drop_rows_set_aside, set_rows_aside
    def _do(conn):
        aside = set_rows_aside(conn, session_id, cleared=True)
        conn.execute(_RESET_COUNTERS_SQL, (session_id,))
        _recompute_effective_last_active_for_session(conn, session_id)
        return aside
    if holder._execute_write(_do, foreign_keys=False):
        drop_rows_set_aside(holder)


def _in_files(conn, session_ids):
    """Those of *session_ids* whose turn data is in a file of their own (``sqlite-sessions``)."""
    return [row[0] for row in conn.execute(
        "SELECT id FROM sessions WHERE file_state IS NOT NULL AND id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(session_ids)),))]


def _has_file_state(holder) -> bool:
    return holder._read_one("SELECT 1 FROM pragma_table_info('sessions') WHERE name = 'file_state'") is not None


_EXPORT_TRIES = 5


@contextmanager
def _own_reader(holder):
    """A read-only connection of its own on *holder*'s file, or None: the store is not in WAL mode (a read transaction
    would keep its writers waiting), few files can still be opened, or the open failed."""
    conn = None
    try:
        if _fd_headroom_ok(need=_LONG_READ_FDS):
            try:
                conn = holder._connect_read_only(timeout=holder._read_busy_timeout_s)
                apply_database_pragmas(conn, db_label="state.db")
            except sqlite3.Error:
                logger.debug("an export's own reader of %s could not be opened", holder.db_path, exc_info=True)
        yield conn if conn is not None and _on_disk_journal_mode(conn) == "wal" else None
    finally:
        if conn is not None:
            holder._close_conn_logged(conn, "export reader")


@contextmanager
def _one_generation(holder):
    """``transcript_read_snapshot`` that pins a reader of its own where the store has none to give: a read-only store
    (what ``hermes sessions export`` opens), or every pooled reader out."""
    with holder.transcript_read_snapshot() as consistent:
        if consistent.pinned:
            yield consistent
            return
        with _own_reader(holder) as conn:
            if conn is None:
                yield consistent
                return
            conn.execute("BEGIN")
            holder._snapshot_pins.conn = conn
            try:
                yield ReadCheck(lambda: conn.in_transaction, pinned=True)
            finally:
                holder._snapshot_pins.conn = None


def exported_together(holder, read):
    """``read()``, an export's reads and its ``refuse_in_files``: on a store prepared for session files they see ONE
    generation, in one read transaction, so a fold that commits between them cannot pass rows from before it and a turn
    of any session meanwhile costs nothing. Only where none can be held (``_own_reader``) is each read its own: then it
    reads again after any write landed meanwhile, and refuses (``changed``) when that never ends. It also reads again
    when the read itself gave rows of an older release their display slots (``_ensure_display_order``), which the open
    transaction does not see. Any other store has nothing to fold, and no long read transaction is held there. Queued
    usage is written before the transaction begins."""
    holder.flush_for_read()
    if not _has_file_state(holder):
        return read()
    for _ in range(_EXPORT_TRIES):
        holder._snapshot_pins.outdated = False
        with _one_generation(holder) as consistent:
            exported = read()
            if consistent() and not holder._snapshot_pins.outdated:
                return exported
    raise SessionFileRefused("changed", (
        f"the export stopped: in {_EXPORT_TRIES} tries the session store could not be read in one transaction (it is not "
        "in WAL mode, this process has too many files open, or a read failed), so what was read may lack turns. When "
        "less is being written, export again, or export one session at a time"))


def refuse_in_files(holder, session_ids):
    """Raise ``SessionFileRefused`` (``state``) when one of *session_ids* is in a file of its own: the store's rows of it
    are those from before the heat, so an export of them leaves turns out. Asked in the read transaction they were read
    in (``exported_together``). Under any provider (one may be set back with a session still in its file);
    a store that was never prepared has no such column and costs one look."""
    if not _has_file_state(holder):
        return
    found = holder._read_all("SELECT id FROM sessions WHERE file_state IS NOT NULL AND id IN (SELECT value FROM json_each(?)) "
                             "ORDER BY id", (json.dumps(list(session_ids)),))
    if found:
        named = ", ".join(row[0] for row in found[:10]) + (f" and {len(found) - 10} more" if len(found) > 10 else "")
        raise SessionFileRefused("state", (
            f"{len(found)} session(s) cannot be exported, they are in a file of their own and an export does not hold the "
            f"turns that are only there: {named}. Run `hermes sessions fold {found[0][0] if len(found) == 1 else '--all'}` "
            "first, then export again"))


def roots_at_home(holder, conn, roots, expand, skipped_ids, keep_in_files):
    """Those of *roots* a prune may delete (``delete_sessions(keep_in_files=True)``): a root is left out, and added
    to *skipped_ids*, when it, a member of its lineage (*expand*) or a delegate child its delete would take along
    is in a file of its own. The caller is inside the deleting transaction: a look made before it misses a session
    heated in between. Every root when *keep_in_files* is false (the owner's delete gives the file up) and on a
    store without session files."""
    if not keep_in_files or holder not in FILE_STORES:
        return roots
    from persistence.sqlite.conversation._store.sessions import _collect_delegate_child_ids
    in_files = {sid for sid in roots
                if _in_files(conn, [*(members := expand([sid])), *_collect_delegate_child_ids(conn, members)])}
    if skipped_ids is not None:
        skipped_ids.extend(sorted(in_files))
    return [sid for sid in roots if sid not in in_files]


def _give_up_files(conn, session_ids):
    """A session that is being deleted gives up its own file FIRST, in the deleting transaction: the store then
    takes the deletes of its rows (the guard triggers refuse them for a session in a file), and nothing names the
    file, which ``after_sessions_removed`` moves to the trash after the commit."""
    for session_id in _in_files(conn, session_ids):
        conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ?", (session_id,))
        conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (session_id,))


_MUTATION_TRANSCRIPT_FIELDS = ('target_message', 'summary', 'title')


_RECEIPT_SESSION_PATHS = ('$.result.session_id', '$.result.target_message.session_id',
                          '$.result.target_session_id', '$.result.previous_target_session_id')


def retire_mutation_receipts(conn, session_ids):
    """Keep each exact-retry mutation receipt (digest, ids, revision) but drop the user content
    a rewind/compress/rename result carries, so a retry after the delete cannot read it back."""
    if not session_ids:
        return
    named = ' OR '.join(f"json_extract(value,'{path}') IN (SELECT value FROM json_each(?1))"
                        for path in _RECEIPT_SESSION_PATHS)
    rows = conn.execute(
        "SELECT key,value FROM state_meta WHERE key GLOB 'gateway.mutation.v1.*' AND "
        f"CASE WHEN json_valid(value) THEN ({named}) END", (json.dumps(list(session_ids)),)).fetchall()
    for key, raw in rows:
        receipt = json.loads(raw)
        result = receipt.get('result')
        if isinstance(result, dict) and any(f in result for f in _MUTATION_TRANSCRIPT_FIELDS):
            receipt['result'] = {k: (None if k in _MUTATION_TRANSCRIPT_FIELDS else v) for k, v in result.items()}
            conn.execute('UPDATE state_meta SET value=? WHERE key=?', (_json(receipt), key))


_DERIVED_LOCAL_PREFIXES = ('bot-chat:', 'a2a:')


_DERIVED_API_SQL = ("(source='bot_room' OR (source='api_server' AND id GLOB 'api-" + '[0-9a-f]' * 16 + "'))")


def _local_conversations(conn):
    """``(members, derived)``: member id -> every id of its local conversation (the creation id
    (policy, FIFO, generation), each receipt lineage segment and the current target), and the ids
    of every derived (Bot Chat, A2A) conversation. One prefix scan, not a lookup per swept id.
    Malformed receipts name nothing."""
    from persistence.sqlite.conversation._store.local import POLICY_PREFIX
    members, derived = {}, set()
    for (raw,) in conn.execute('SELECT value FROM state_meta WHERE key GLOB ?', (POLICY_PREFIX + '*',)):
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(receipt, dict):
            continue
        entry, lineage = receipt.get('entry'), receipt.get('lineage')
        ids = tuple(x for x in [receipt.get('session_id'), *(lineage if isinstance(lineage, list) else []),
                                entry.get('session_id') if isinstance(entry, dict) else None] if isinstance(x, str))
        members.update(dict.fromkeys(ids, ids))
        if str(receipt.get('request_id') or '').startswith(_DERIVED_LOCAL_PREFIXES):
            derived.update(ids)
    return members, derived


def _derived_api_sessions(conn, session_ids):
    """The ids among *session_ids* of derived API sessions (``_DERIVED_API_SQL``)."""
    return {row[0] for row in conn.execute(
        f"SELECT id FROM sessions WHERE {_DERIVED_API_SQL} AND id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(session_ids)),))}


def retire_prunable(conn, session_ids, *, media_root, filter_quiet=None, files=False):
    """Sweep variant of :func:`retire_sessions`: fence the idle sessions and return only those ids.
    A session with live or unknown work is skipped, so one busy row cannot abort a whole
    prune/empty-session sweep (explicit deletes still refuse with ``session_busy``). A local
    reset/compression conversation is swept only whole: while any of its ids is kept or has live
    work (the owner's queued admission continues on the current segment), every one is skipped.

    A sweep's markers age out at the retry horizon: housekeeping retires thousands of ids a pass
    (cron), and a permanent marker each would grow ``state_meta`` without bound. A derived id's
    stays (Bot Chat, A2A context, header-less chat, a chain's next generation, hosted-room
    member): its conversation resumes on the next generation, and the generation walk stops at the
    first unfenced id, so an aged-out marker would send the next turn back to the swept generation.
    A Bot Chat's mailbox receipts also outlive the horizon. A caller-named API id is not derived:
    its marker ages out, so the caller can use that id again, as for any other swept session."""
    # A sweep is not the owner's delete: a session in a file of its own is left out, never given up, and counted.
    if files and (in_files := set(_in_files(conn, session_ids))):
        session_ids = [sid for sid in session_ids if sid not in in_files]
        logger.warning("%d session(s) were left out of this sweep: their rows are in a file of their own, and a sweep "
                       "does not delete what it cannot read; `hermes sessions fold --all` checks them back in (%s)",
                       len(in_files), ", ".join(sorted(in_files)[:20]))
    swept, (conversations, derived) = set(session_ids), _local_conversations(conn)

    def removable(sid):
        whole = conversations.get(sid, (sid,))
        return swept.issuperset(whole) and not any(conn.execute(_LIVE_LEDGER_SQL, (x, x)).fetchone() for x in whole)
    quiet = [sid for sid in session_ids if removable(sid)]
    if filter_quiet is not None and quiet:
        # Iterate to fixed point so compression-parent retention and whole-conversation
        # retention both hold before retire_sessions mutates tombstones/routes.
        while quiet:
            filtered = filter_quiet(conn, quiet)
            kept_set = set(filtered)
            whole_ok = [sid for sid in filtered if kept_set.issuperset(conversations.get(sid, (sid,)))]
            if len(whole_ok) == len(quiet):
                quiet = whole_ok
                break
            quiet = whole_ok
    derived |= _derived_api_sessions(conn, quiet)
    retire_sessions(conn, quiet, expiring=[sid for sid in quiet if sid not in derived], swept=True,
                    media_root=media_root)  # none is in a file
    return quiet


def entry_session_id(raw):
    """The ``session_id`` a stored routing/receipt JSON object names, else None. Unrelated rows
    are not validated here: a malformed one (an array, invalid JSON) names no target, so it can
    neither be retired nor abort the delete of a different session; the routing loader skips it too."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value.get('session_id') if isinstance(value, dict) else None


def _mark_retired(conn, key, *, expires, **fields):
    # Replace: the marker is a fact, not a receipt; re-retiring an id that was recreated
    # beside its tombstone must not abort the delete that removes it again (and restarts its horizon).
    # An ``expires`` (sweep) marker ages out at the horizon and never shortens a permanent one. Any sweep notes on a
    # user's delete that the chat had come back and was pruned: what the context engine stored since is not of a deleted chat.
    # A permanent marker without ``own`` (an earlier release's, maybe another profile's shared
    # fence) stays unscoped: it is the only fence of that profile's route. An earlier release's
    # sweep marker came only from this store's own sweep, so it is replaced as written.
    value = {'retired_at': time.time(), **fields}
    if expires:
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE '
                     "SET value=CASE WHEN json_extract(state_meta.value, '$.expires') THEN excluded.value "
                     "ELSE json_set(state_meta.value, '$.pruned_since', json('true')) END "
                     "WHERE json_valid(state_meta.value) AND (json_extract(state_meta.value, '$.expires') "
                     "OR json_extract(state_meta.value, '$.deleted'))",
                     (key, json.dumps({**value, 'expires': True})))
    else:
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=CASE '
                     "WHEN NOT json_valid(state_meta.value) THEN json_remove(excluded.value, '$.own') "
                     "WHEN json_extract(state_meta.value, '$.deleted') AND json_extract(excluded.value, '$.deleted') IS NULL "
                     "THEN json_set(state_meta.value, '$.pruned_since', json('true')) "
                     "WHEN json_extract(state_meta.value, '$.own') IS NOT NULL "
                     "OR json_extract(state_meta.value, '$.expires') THEN excluded.value "
                     "ELSE json_remove(excluded.value, '$.own') END", (key, json.dumps(value)))


def retire_routes(conn, session_ids, *, expiring=(), swept=False):
    expiring = set(expiring)
    for sid in session_ids:
        _mark_retired(conn, RETIRED_PREFIX + sid, expires=sid in expiring, own=True,
                      **({} if swept or sid in expiring else {'deleted': True}))
        conn.execute('DELETE FROM state_meta WHERE key=?', ('gateway.api.settings.v1.' + sid,))
        conn.executemany('DELETE FROM state_meta WHERE key=?', [(prefix + sid,) for prefix in (
            QUEUE_HOLD_PREFIX, HOLD_RELEASE_PREFIX, HOLD_EARNED_PREFIX, QUEUE_RUN_PREFIX)])
        conn.execute('DELETE FROM state_meta WHERE key=?', ('codex.persistent_turn.v1.' + sid,))
        conn.execute('DELETE FROM state_meta WHERE key=?', (VIEWER_CLOSE_PREFIX + sid,))
        conn.execute('DELETE FROM state_meta WHERE key=?', ('gateway.prompts.v1.' + sid,))
        conn.executemany('DELETE FROM state_meta WHERE key=?', [(prefix + sid,) for prefix in SESSION_TEXT_PREFIXES])
        # The chat's provider-outage records, one per route, on the key index. The route digest holds no ':', so a
        # key with one after the prefix belongs to another chat whose id starts with '<sid>:'.
        outage_prefix = PROVIDER_OUTAGE_PREFIX + sid + ':'
        conn.execute("DELETE FROM state_meta WHERE key >= ? AND key < ? AND instr(substr(key, ?), ':') = 0",
                     (*prefix_range(outage_prefix), len(outage_prefix) + 1))
    if not session_ids:
        return
    conn.execute(
        "DELETE FROM gateway_routing WHERE json_valid(entry_json) "
        "AND json_extract(entry_json, '$.session_id') IN (SELECT value FROM json_each(?))",
        (json.dumps(list(session_ids)),),
    )
