"""The admission ledger's transactions: admit, the row reads, claim and its return, settlement, cancellation, the
steering handoff, rehoming, retargeting, boot recovery and the operator's resolution of an unknown turn.

Each function takes the store holder and runs its statements inside one ``_execute_write`` or ``_read_ctx``. The
SQL-bearing checks the owner passes (the admission gate, the typed extras, the discarded-turn closer) arrive as typed
values and run at a fixed point inside that transaction; their bodies live in :mod:`._admission_owner`.
"""

from __future__ import annotations

import heapq
import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any, Literal

from persistence.authority.vocabulary import (
    ADMISSION_QUEUE_MAX, ADMISSION_WAKE_MAX, ADMITTED_REQUEST_CONFLICT, STEERING, admission_fingerprint, retry_input,
    unnamed_input)
from persistence.authority.admissions import (
    ActiveReplace, QueuedRow, SteerEvidence, SteerTransfers, TurnRows, batch_after, before_admission, budget_depth, check_batch,
    check_facts, check_return_batch, check_turn_cause, has_facts, merged_wait, passes_hold, raise_gate, stand_in, stopped_result, wait_values, wait_view)
from persistence.core.errors import AuthorityRefusal

from .._schema import _delete_meta, _meta_row
from .._session_router import rows_of
from ..gateway.turn_facts import (
    begin, best_effort, discard, end_turn, hold_overtaking, note_admission, open_turn, queue_head, queued_rows,
    set_places, with_facts)
from ._admission_owner import authorize_admission, close_discarded_turn
from ._queue_hold import (add_held, asked_at, drop_releaser, earned, held_requests, inherit_hold, note_asked,
                          release_hold, releaser, resume_hold, set_earned, set_releaser)
from ._runtime import (
    STOP_CAUSE_PREFIX,
    WAIT_PREFIX,
    _CANCEL_QUEUED,
    _admission,
    _epoch,
    _execution_rows,
    _json,
    _requeue_transfer,
    _retire_admission_workers,
    _row,
    _session,
    _text,
    _sqlite_payload_json,
    _sqlite_text,
    check_replaced_input,
    compact_result,
    encode_result,
    replacement_binding,
    retry_terminal_admission,
    settle_steer_transfers,
    steer_evidence_key,
    terminal_admission,
)

__all__ = [
    "_ANY_HEAD",
    "_canonical_chain",
    "admit_session_input",
    "cancel_session_input",
    "claim_session_input",
    "clear_session_wait",
    "earn_session_queue_release",
    "find_session_admission",
    "get_session_admission",
    "hold_session_queue",
    "latest_session_admission",
    "list_session_admissions",
    "queue_hold",
    "queue_release",
    "read_session_stop_cause",
    "read_session_wait",
    "record_session_stop_cause",
    "record_session_wait",
    "recover_session_inputs",
    "rehome_queued_inputs",
    "release_session_queue_hold",
    "resolve_unknown_session_input",
    "retarget_local_automation",
    "return_session_claim",
    "revert_steer_input",
    "settle_session_input",
    "steer_session_input",
]


logger = logging.getLogger("hermes_state")


def admit_session_input(holder, *, epoch: int, principal_id: str, session_id: str,
                        request_id: str, payload: Mapping[str, Any], intent: str = 'queue',
                        gate=None, replaces=None, supersedes=None, api_target=None, rewrite=None,
                        hosted=None, fold=None, resumes_hold=False, moves=None,
                        hold_result=None, facts=None, merge=None, select=None) -> tuple[dict, bool]:
    """Admit input; ``(row, created)``. ``gate`` (the owner's ``GateRefusal``, or a callable answered here on every
    attempt) refuses a NEW write after the queue cap, then the typed extras run in the same write before the insert. Exact
    existing and terminal replays bypass both; ``replaces`` runs its replay check on the exact live replay. Only the
    write creating the row touches the queue hold: a held request this one replaces (``replaces``, ``supersedes``,
    ``fold``, the row ``facts`` coalesces) or that moves here (``moves``) holds this one, ``resumes_hold``
    releases it; ``hold_result`` receives that outcome from the same transaction."""
    check_facts(facts)
    for value in (principal_id, session_id, request_id):
        _text(value)
    if intent not in ('queue', 'steer', 'redirect'):
        raise AuthorityRefusal('invalid_params')
    stored_payload = _sqlite_payload_json(payload)
    if hold_result is not None:  # stamped only by the write that creates the row
        hold_result.held, hold_result.kept, hold_result.coalesced = False, False, ()
    retired = retry_terminal_admission(holder, epoch=epoch, principal_id=principal_id, session_id=session_id,
        request_id=request_id, payload=payload, intent=intent)
    if retired is not None:
        return retired, False
    digest = admission_fingerprint(canonical_target=session_id, payload={'input': retry_input(json.loads(stored_payload)), 'intent': intent})
    def write(conn, facts=facts):
        if hold_result is not None:  # this attempt's outcome only: a retried write starts over
            hold_result.held, hold_result.kept, hold_result.coalesced = False, False, ()
        _epoch(conn, epoch)
        _session(conn, session_id)
        old = conn.execute('''SELECT * FROM session_admissions
            WHERE principal_id=? AND target_session_id=? AND request_id=?''', (principal_id, session_id, request_id)).fetchone()
        if old is not None:
            if old['payload_digest'] != digest:
                raise AuthorityRefusal('admission_conflict', **ADMITTED_REQUEST_CONFLICT)
            if replaces is not None:
                check_replaced_input(conn, replaces.admission_id,
                                     replacement_binding(principal_id, session_id, request_id))
            if moves is not None:
                _leave_queue(conn, moves, principal_id, session_id, request_id)
            return _row(old), False
        queue = queued_rows(conn, session_id)
        if select is not None:
            saved = {}
            for row in queue:
                if row.coalesce_key is not None and row.coalesce_key not in saved:
                    saved[row.coalesce_key] = json.loads(_admission(conn, row.admission_id)['payload_json'])
            facts = select(saved)
            check_facts(facts)
        queued = budget_depth(((row.author_kind, row.coalesce_key) for row in queue), facts)
        cap = ADMISSION_WAKE_MAX if facts is not None and facts.is_wake else ADMISSION_QUEUE_MAX
        # Main's cap holds in both states: a FIFO paused behind an unknown turn runs every accepted
        # input after Discard, so it must not grow without bound while nobody resolves it.
        # A row moving here (``moves``) already had a place, and where it leaves from no drain runs it.
        if queued >= cap and moves is None:
            logger.warning(
                'Admission refused (queue_full) for session %s: %d/%d queued (principal=%s)',
                session_id, queued, cap, principal_id,
            )
            raise AuthorityRefusal('queue_full')
        raise_gate(gate)
        authorize_admission(holder, conn, epoch=epoch, principal_id=principal_id, session_id=session_id,
                            request_id=request_id, replaces=replaces, supersedes=supersedes,
                            api_target=api_target, rewrite=rewrite, hosted=hosted, fold=fold)
        # Every way of replacing a held row holds its replacement: the replacement carries its input.
        named = [previous for previous in (replaces and replaces.admission_id, supersedes, fold and fold.admission_id)
                 if previous is not None]
        # Read before the extras cancelled any: a row this one names may be the one whose key and place it takes.
        same_key = [row for row in queue if facts is not None and row.coalesce_key == facts.coalesce_key is not None]
        coalesced = tuple(row.admission_id for row in same_key if row.admission_id not in named)
        for previous in (*named, *coalesced):
            inherit_hold(conn, session_id, previous, request_id)
        conn.executemany(_CANCEL_QUEUED, [(previous,) for previous in coalesced])
        if moves is not None and request_id in held_requests(
                conn, _leave_queue(conn, moves, principal_id, session_id, request_id)):
            add_held(conn, session_id, (request_id,))
        # Fresh chat input passes stopped people without releasing them. Decide in
        # this write, including whether a held wake would otherwise hold it too.
        held = held_requests(conn, session_id)
        past_hold = resumes_hold and principal_id.startswith('messaging:') and any(
            r.request_id in held and _admission(conn, r.admission_id)['principal_id'].startswith('messaging:')
            for r in queue)
        kept = past_hold or (resumes_hold and resume_hold(conn, session_id))
        admission_id = uuid.uuid4().hex
        # Decided here, not by the caller: another producer can queue its input until this write holds the store.
        behind = conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? "
                              "AND status IN ('queued','started','unknown') LIMIT 1", (session_id,)).fetchone()
        kept_payload = stored_payload if behind is None else _sqlite_payload_json(unnamed_input(payload))
        if merge is not None:
            previous = json.loads(_admission(conn, same_key[0].admission_id)['payload_json']) if same_key else None
            kept_payload = _sqlite_payload_json(merge(json.loads(kept_payload), previous))
        conn.execute('''INSERT INTO session_admissions(admission_id,request_id,principal_id,
            target_session_id,lineage_json,payload_json,payload_digest,intent,status,owner_epoch)
            VALUES(?,?,?,?,?,?,?,?,'queued',?)''',
            (admission_id, request_id, principal_id, session_id, json.dumps([session_id]), kept_payload, digest, intent, epoch))
        if facts is not None:
            best_effort(conn, 'admit', lambda: note_admission(
                conn, admission_id=admission_id, author_kind=facts.author_kind, wake_kind=facts.wake_kind,
                coalesce_key=facts.coalesce_key, rank=same_key[0].order[2] if same_key else None))
        new = QueuedRow(admission_id, request_id, intent, 0, facts and facts.author_kind)
        if not past_hold:
            hold_overtaking(conn, session_id, before_admission(queue, (*named, *coalesced), new, held_requests(conn, session_id)))
        if hold_result is not None:  # ``kept`` is the fence's decision: an empty stored hold says nothing of it
            hold_result.held, hold_result.kept = request_id in held_requests(conn, session_id), kept
            hold_result.coalesced = coalesced
        return _row(_admission(conn, admission_id)), True
    return holder._execute_write(write, foreign_keys=not isinstance(rewrite, ActiveReplace))  # that one sets rows aside


def _leave_queue(conn, admission_id, principal_id, session_id, request_id):
    """Cancel the queued row that moves to *session_id* in this write; the session it leaves. Only the same principal's
    same request moves, and only from another session: any other row is not this input's to cancel."""
    row = _admission(conn, admission_id)
    if (row['principal_id'], row['request_id']) != (principal_id, request_id) or row['target_session_id'] == session_id:
        raise AuthorityRefusal('admission_conflict')
    if row['status'] != 'queued':
        raise AuthorityRefusal('stale_generation')
    conn.execute(_CANCEL_QUEUED, (admission_id,))
    return row['target_session_id']


def get_session_admission(holder, *, admission_id: str) -> dict | None:
    with holder._read_ctx() as conn:
        row = conn.execute('SELECT * FROM session_admissions WHERE admission_id=?', (admission_id,)).fetchone()
        return _row(row if row is not None else terminal_admission(conn, admission_id))


def steer_evidence(holder, *, admission_id: str) -> SteerEvidence | None:
    """The delivery evidence an interrupted transfer settled with (``settle_steer_transfers``)."""
    with holder._read_ctx() as conn:
        saved = conn.execute('SELECT value FROM state_meta WHERE key=?', (steer_evidence_key(admission_id),)).fetchone()
    return json.loads(saved[0]) if saved is not None else None


def find_session_admission(holder, *, principal_id: str, session_id: str, request_id: str) -> dict | None:
    """The admission at its exact durable identity: the UNIQUE (principal, target, request) key."""
    with holder._read_ctx() as conn:
        return _row(conn.execute('SELECT * FROM session_admissions WHERE principal_id=? AND target_session_id=? '
                                 'AND request_id=?', (principal_id, session_id, request_id)).fetchone())


def list_session_admissions(holder, *, session_id: str, pending_only: bool = True) -> list[dict]:
    with holder._read_ctx() as conn:
        # Pending is an explicit index-range IN, not ``!='terminal'``: a negated status cannot
        # bound the (target, status, seq) index, so every probe scanned the session's history.
        pending = "AND a.status IN ('queued','started','unknown') " if pending_only else ""
        return [_row(row) for row in with_facts(lambda facts: conn.execute(
            f"SELECT a.*, f.author_kind, f.rank, f.admitted_at FROM session_admissions a LEFT JOIN {facts} f USING(admission_id) "
            f"WHERE a.target_session_id=? {pending}ORDER BY a.seq", (session_id,)).fetchall())]


_ADMISSION_STATUSES = ('queued', 'started', 'unknown', 'terminal')  # the table's status CHECK


def latest_session_admission(holder, *, session_id: str, payload_marker: str) -> dict | None:
    """The newest admission whose decoded payload holds the top-level key ``payload_marker``, stopping at the first
    match: a restored lane needs only its latest envelope, not the session's whole history. One newest-first stream
    per status, merged by ``seq``, so each walks the (target, status, seq) index with no sort."""
    sql = "SELECT * FROM session_admissions WHERE target_session_id=? AND status=? ORDER BY seq DESC"
    with holder._read_ctx() as conn:
        cursors = [conn.execute(sql, (session_id, status)) for status in _ADMISSION_STATUSES]
        try:
            rows = heapq.merge(*cursors, key=lambda row: row['seq'], reverse=True)
            return next((row for row in map(_row, rows)
                         if isinstance(row['payload'], dict) and payload_marker in row['payload']), None)
        finally:
            for cursor in cursors:  # before the connection goes back to the pool
                cursor.close()


_ANY_HEAD = object()


def _check_resume_parent(conn, session_id, epoch, cause, parent):
    from ._runtime import RESULT_PREFIX
    # resolve_unknown closes the facts row before the next claim. The old admission
    # distinguishes this interrupted execution from a completed turn without text.
    # A superseded one is recovered only when the owner found that no transcript has its question (``_handoff``).
    if cause != 'resume' or not isinstance(parent, str) or not conn.execute("""
            SELECT 1 FROM turn_facts t JOIN session_admissions a ON a.admission_id=t.head_admission_id
            WHERE t.turn_id=? AND t.session_id=? AND a.target_session_id=t.session_id
              AND a.generation=t.generation AND a.owner_epoch<? AND t.owner_epoch<?
              AND a.status='terminal' AND a.outcome='interrupted' AND t.reply_row IS NULL
              AND (t.stop_cause IS NULL OR t.stop_cause IN ('restart','crash','superseded'))
              AND NOT EXISTS (SELECT 1 FROM state_meta WHERE key=? || a.admission_id)
            """, (parent, session_id, epoch, epoch, RESULT_PREFIX)).fetchone():
        raise AuthorityRefusal('invalid_params', field='resume_of')


def _continues_releaser(conn, session_id, admission_id, parent):
    """Whether *admission_id* continues the cut turn (*parent*) whose completion was to release the hold."""
    named = releaser(conn, session_id)
    return named is not None and (named == admission_id or conn.execute(
        'SELECT 1 FROM turn_facts WHERE turn_id=? AND head_admission_id=?', (parent, named)).fetchone() is not None)


def claim_session_input(holder, *, epoch: int, session_id: str, gate=None, head=_ANY_HEAD,
                        batch=(), turn_cause=None, resume_of=None, past_hold=False) -> dict[str, Any] | Literal[False] | None:
    """Claim the queue's head (``CLAIM_ORDER``). ``gate`` (the owner's ``GateRefusal``, or a callable answered here on every attempt)
    refuses right after the epoch fence. ``head`` is the admission id the caller's preclaim checks validated (None: it saw nothing queued); if
    the head is another row by the time this write runs, nothing is claimed and False tells the caller to re-read and
    validate the row that is now first. The claimed row carries ``queued_owner_epoch``, the ``owner_epoch`` it held
    while queued. ``batch`` is the exact ordered ids of the queued rows right after ``head`` that start with it at
    the same generation (one execution); a stale prefix claims nothing and answers False. The claimed head carries
    ``batch``, its siblings' claimed rows. ``turn_cause`` begins the execution's turn record in this write; the head
    carries its ``turn_id``, None when the record could not be written."""
    check_turn_cause(turn_cause)
    batch = check_batch(head if isinstance(head, str) else None, batch)
    def write(conn):
        _epoch(conn, epoch)
        raise_gate(gate)
        session = _session(conn, session_id)
        blocked = conn.execute("SELECT status FROM session_admissions WHERE target_session_id=? AND status IN ('started','unknown')", (session_id,)).fetchall()
        if any(row[0] == 'unknown' for row in blocked):
            raise AuthorityRefusal('unknown_execution')
        from ..workers._runtime_workers import worker_states
        workers = worker_states(conn, session_id)
        if 'unknown' in workers:
            raise AuthorityRefusal('unknown_execution')
        if blocked or workers:
            return None
        if past_hold:
            # The caller picked it: the rows before it (held, or a wake that arrived since) keep their places.
            fresh = next((r for r in queued_rows(conn, session_id) if r.admission_id == head), None)
            row = _admission(conn, fresh.admission_id) if fresh else None
            if batch or not row or not passes_hold(principal_id=row['principal_id'], author_kind=fresh.author_kind):
                return False
        else:
            row = queue_head(conn, session_id)
        if head is not _ANY_HEAD and (row['admission_id'] if row is not None else None) != head:
            return False
        if row is None:
            return None
        if batch and batch_after(queued_rows(conn, session_id), len(batch)) != batch:
            return False
        siblings = [_admission(conn, sibling) for sibling in batch]
        # A person's Stop holds these rows until they resume the queue (``hold_session_queue``), across restarts.
        if held_requests(conn, session_id) & {member['request_id'] for member in (row, *siblings)}:
            raise AuthorityRefusal('queue_held')
        if resume_of is not None:
            _check_resume_parent(conn, session_id, epoch, turn_cause, resume_of)
        if past_hold or (resume_of is not None and _continues_releaser(conn, session_id, row['admission_id'], resume_of)):
            set_releaser(conn, session_id, row['admission_id'])
        generation = session['runtime_generation'] + 1
        conn.execute('UPDATE sessions SET runtime_generation=? WHERE id=?', (generation, session_id))
        # The transcript high-water mark at the claim (``messages.id`` is AUTOINCREMENT across every
        # session): a row above it on this conversation was written by this turn, so settlement can
        # tell this turn's own failed-turn boundary from an earlier turn's (#134889 GW-21), and a
        # branch can stop the child strictly before the running turn's first row.
        # A session in a file of its own counts in the file's id block, below the ids ``state.db`` gives out.
        target = _transcript_target(conn, session_id)
        with rows_of(holder, conn, target) as rows:
            mark = rows.execute('SELECT COALESCE(MAX(id), 0) FROM messages').fetchone()[0]
        started = []
        for member in (row, *siblings):
            changed = conn.execute("UPDATE session_admissions SET status='started',owner_epoch=?,generation=?,"
                                   "transcript_mark=? WHERE admission_id=? AND status='queued'",
                                   (epoch, generation, mark, member['admission_id']))
            if changed.rowcount != 1:
                raise AuthorityRefusal('stale_generation')
            claimed = _row(_admission(conn, member['admission_id']))
            claimed['queued_owner_epoch'] = member['owner_epoch']
            claimed['batch'] = ()
            started.append(claimed)
        # A fresh claim starts with no wait: a returned claim's generation is reused, so its record must not read on.
        _drop_claim_records(conn, *(member['admission_id'] for member in started))
        started[0]['batch'] = tuple(started[1:])
        if turn_cause is not None:
            started[0]['turn_id'] = best_effort(conn, 'claim', lambda: begin(
                conn, session_id=session_id, head_admission_id=row['admission_id'], owner_epoch=epoch,
                generation=generation, cause=turn_cause, resume_of=resume_of))
        return started[0]
    return holder._execute_write(write)


def hold_session_queue(holder, *, epoch: int, session_id: str, request_ids) -> frozenset[str]:
    request_ids = frozenset(request_ids)
    for value in request_ids:
        _text(value)
    def write(conn):
        _epoch(conn, epoch)
        _session(conn, session_id)
        drop_releaser(conn, session_id)  # a Stop outranks the turn that was to release the hold
        return add_held(conn, session_id, request_ids)
    return holder._execute_write(write)


def release_session_queue_hold(holder, *, epoch: int, session_id: str, turn: str | None = None,
                               asked: bool = False) -> bool:
    def write(conn):
        _epoch(conn, epoch)
        if turn is not None and turn not in (releaser(conn, session_id), earned(conn, session_id)):
            return False
        if asked:
            note_asked(conn, session_id)
        return release_hold(conn, session_id)
    return holder._execute_write(write)


def earn_session_queue_release(holder, *, epoch: int, session_id: str, turn: str) -> bool:
    def write(conn):
        _epoch(conn, epoch)
        if releaser(conn, session_id) != turn:
            return False
        set_earned(conn, session_id, turn)
        return True
    return holder._execute_write(write)


def queue_hold(holder, *, session_id: str) -> frozenset[str]:
    with holder._read_ctx() as conn:
        return held_requests(conn, session_id)


def hold_releaser(holder, *, session_id: str) -> str | None:
    with holder._read_ctx() as conn:
        return releaser(conn, session_id)


def queue_release(holder, *, session_id: str) -> tuple[str | None, float | None]:
    with holder._read_ctx() as conn:
        return earned(conn, session_id), asked_at(conn, session_id)


def return_session_claim(holder, *, epoch: int, admission_id: str, generation: int, queued_owner_epoch,
                         batch=None) -> dict:
    """Undo a claim whose turn never started: the claim's two updates reversed, so the ledger is the one a claim
    refused by its gate leaves. A row already queued with no generation is returned unchanged; otherwise the row
    must still be this owner's started claim at ``generation``, the session at ``generation``, with no worker and
    no steering transfer bound to the claim. Every other member of the execution goes back too, each with its
    ``batch[admission_id]`` queued owner epoch; ``batch`` must name exactly those members."""
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if row['status'] == 'queued' and row['generation'] is None:
            return _row(row)
        if (row['status'] != 'started' or row['owner_epoch'] != epoch
                or type(generation) is not int or row['generation'] != generation):
            raise AuthorityRefusal('stale_generation')
        session = _session(conn, row['target_session_id'])
        lineage = json.loads(row['lineage_json'])
        targets = list({row['target_session_id'], lineage[-1] if lineage else row['target_session_id']})
        if (session['runtime_generation'] != generation
                or conn.execute(f"SELECT 1 FROM worker_executions WHERE session_id IN ({','.join('?' * len(targets))}) "
                                "AND owner_epoch=? AND generation=? LIMIT 1", (*targets, epoch, generation)).fetchone()
                or conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='terminal' "
                                "AND outcome=? AND owner_epoch=? AND generation=? LIMIT 1",
                                (row['target_session_id'], STEERING, epoch, generation)).fetchone()):
            raise AuthorityRefusal('stale_generation')
        others = [member for member in _execution_rows(conn, row) if member['admission_id'] != admission_id]
        if any(member['status'] != 'started' for member in others):
            raise AuthorityRefusal('stale_generation')
        check_return_batch((member['admission_id'] for member in others), batch)
        best_effort(conn, 'return', lambda: discard(conn, turn_id=open_turn(conn, row)))
        epochs = {**(batch or {}), admission_id: queued_owner_epoch}
        for member_id in (admission_id, *(member['admission_id'] for member in others)):
            member_epoch = epochs[member_id]
            conn.execute("UPDATE session_admissions SET status='queued',owner_epoch=?,generation=NULL,transcript_mark=NULL "
                         "WHERE admission_id=? AND status='started'", (member_epoch, member_id))
        conn.execute('UPDATE sessions SET runtime_generation=? WHERE id=?', (generation - 1, row['target_session_id']))
        _drop_claim_records(conn, admission_id, *(member['admission_id'] for member in others))
        return _row(_admission(conn, admission_id))
    return holder._execute_write(write)


def settle_session_input(holder, *, epoch: int, admission_id: str, generation: int, outcome: str,
                         result: Mapping[str, Any] | None = None, _transfers: SteerTransfers | None = None, boundary=None,
                         turn_rows: TurnRows | None = None) -> dict:
    """``boundary`` (a ``TurnBoundary``) closes the turn on its current transcript in this same write, before the
    result and the terminal status are stored; raising rolls the settlement back. The execution's turn record ends here,
    with ``turn_rows``."""
    if outcome not in ('completed', 'interrupted', 'rejected', 'failed'):
        raise AuthorityRefusal('invalid_params')
    def write(conn):
        _epoch(conn, epoch)
        row = _current_claim(conn, epoch, admission_id, generation)
        members = _execution_rows(conn, row)
        _retire_admission_workers(conn, row, epoch)
        if boundary is not None:
            close_discarded_turn(holder, conn, row, boundary.notice, replace_after=boundary.replace_after,
                                 display_metadata=boundary.display_metadata)
        best_effort(conn, 'settle', lambda: _end_turn(holder, conn, row, outcome, turn_rows))
        for member in members:
            if result is not None:
                _store_result(conn, member, result)
            conn.execute("UPDATE session_admissions SET status='terminal',outcome=? WHERE admission_id=?",
                         (outcome, member['admission_id']))
        _drop_claim_records(conn, *(member['admission_id'] for member in members))
        settle_steer_transfers(conn, epoch=epoch, generation=generation, transfers=_transfers, outcome=outcome)
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (row['target_session_id'],))
        return _row(_admission(conn, admission_id))
    return holder._execute_write(write)


def _end_turn(holder, conn, row, outcome, known: TurnRows | None) -> None:
    turn_id = open_turn(conn, row)
    if turn_id is None:
        return
    user_row, reply_row = known or TurnRows()
    if user_row is None or (reply_row is None and outcome == 'completed'):
        target = _transcript_target(conn, row['target_session_id'])
        with rows_of(holder, conn, target) as rows:
            read = _turn_rows(rows, row, outcome, target)
        user_row = read.user_row if user_row is None else user_row
        reply_row = read.reply_row if reply_row is None else reply_row
    end_turn(conn, turn_id=turn_id, user_row=user_row, reply_row=reply_row)


def _transcript_target(conn, session_id):
    """The segment a turn of the conversation writes its rows to."""
    from ._local import local_physical_target
    return _canonical_chain(conn, local_physical_target(conn, session_id))[-1]


def _turn_rows(conn, row, outcome, target) -> TurnRows:
    """The turn's question and reply, read from its transcript (``TurnRows``)."""
    from session_rules.turns import FAILED_TURN_DISPLAY_KIND
    written = 'FROM messages WHERE session_id=? AND id>? AND active=1'
    args = (target, row['transcript_mark'])
    if conn.execute(f'SELECT 1 {written} AND _compressed_summary=1 LIMIT 1', args).fetchone():
        return TurnRows()
    user = conn.execute(f"SELECT MIN(id) {written} AND role='user' AND COALESCE(observed,0)=0", args).fetchone()[0]
    if outcome != 'completed':
        return TurnRows(user)
    return TurnRows(user, conn.execute(
        f"SELECT MAX(id) {written} AND role='assistant' AND COALESCE(tool_calls,'') IN ('','[]') "
        "AND COALESCE(display_kind,'')!=?", (*args, FAILED_TURN_DISPLAY_KIND)).fetchone()[0])


def _store_result(conn, row, result) -> None:
    """``result`` stored for ``row``: compacted against the row's own text, encoded, under its result key."""
    from ._runtime import RESULT_PREFIX
    encoded = _json(encode_result(compact_result(result, user_message=json.loads(row['payload_json']).get('text'))))
    conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (RESULT_PREFIX + row['admission_id'], _sqlite_text(encoded)))


def _current_claim(conn, epoch: int, admission_id: str, generation: int):
    """The admission row while ``(epoch, generation)`` is its live claim (``settle``'s fence), else ``stale_generation``."""
    row = _admission(conn, admission_id)
    session = _session(conn, row['target_session_id'])
    if (row['status'] != 'started' or row['owner_epoch'] != epoch
            or type(generation) is not int or row['generation'] != generation
            or session['runtime_generation'] != generation):
        raise AuthorityRefusal('stale_generation')
    return row


def _held_wait(conn, admission_id):
    row = _meta_row(conn, WAIT_PREFIX + admission_id)
    return None if row is None else json.loads(row[0])


def _drop_wait(conn, *admission_ids: str) -> None:
    _delete_meta(conn, *(WAIT_PREFIX + admission_id for admission_id in admission_ids))


def _drop_claim_records(conn, *admission_ids: str) -> None:
    """What was recorded beside a claim ends with it: its wait and its Stop cause."""
    _delete_meta(conn, *(prefix + admission_id for prefix in (WAIT_PREFIX, STOP_CAUSE_PREFIX)
                         for admission_id in admission_ids))


def _held_stop_cause(conn, row) -> str | None:
    """The cause recorded for *row*'s own generation; its epoch may have moved on (an adopted turn). A value that
    does not read is no cause: it labels a turn, and must not keep an unknown one from being discarded."""
    # As bytes: text that is not UTF-8 would fail the fetch itself.
    held = conn.execute('SELECT CAST(value AS BLOB) FROM state_meta WHERE key=?',
                        (STOP_CAUSE_PREFIX + row['admission_id'],)).fetchone()
    if held is None:
        return None
    try:
        record = json.loads(held[0])
        generation, cause = record['generation'], _text(record['cause'])
    except (ValueError, TypeError, KeyError, RecursionError, AuthorityRefusal):
        logger.warning('Stop cause of admission %s is unreadable; read as none', row['admission_id'])
        return None
    return cause if generation == row['generation'] else None


def record_session_stop_cause(holder, *, epoch: int, admission_id: str, generation: int, cause: str) -> None:
    """``AdmissionRepository.record_stop_cause``: beside every member of the claim, under ``settle``'s fence."""
    _text(cause)
    def write(conn):
        _epoch(conn, epoch)
        row = _current_claim(conn, epoch, admission_id, generation)
        record = _json({'generation': generation, 'cause': cause})
        for member in _execution_rows(conn, row):
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (STOP_CAUSE_PREFIX + member['admission_id'], record))
    holder._execute_write(write)


def read_session_stop_cause(holder, *, admission_id: str) -> str | None:
    """``AdmissionRepository.stop_cause``; writes nothing."""
    with holder._read_ctx() as conn:
        row = conn.execute("SELECT admission_id, generation FROM session_admissions WHERE admission_id=? "
                           "AND status IN ('started','unknown')", (admission_id,)).fetchone()
        return None if row is None else _held_stop_cause(conn, row)


def record_session_wait(holder, *, epoch: int, admission_id: str, generation: int,
                        first_observed_at: float, deadline_at: float):
    """``AdmissionRepository.record_wait``: evidence beside the claim, under ``settle``'s fence."""
    first, deadline = wait_values(first_observed_at, deadline_at)
    def write(conn):
        _epoch(conn, epoch)
        row = _current_claim(conn, epoch, admission_id, generation)
        record = merged_wait(_held_wait(conn, admission_id), epoch=epoch, generation=generation,
                             first=first, deadline=deadline)
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (WAIT_PREFIX + admission_id, _json(record)))
        return wait_view(admission_id, record, row['status'], row['owner_epoch'], row['generation'])
    # Evidence written from inside the live wait: a busy writer must not hold the turn for the full write budget.
    return holder._execute_write(write, patience_s=holder._ACTIVITY_WRITE_PATIENCE_S)


def clear_session_wait(holder, *, epoch: int, admission_id: str, generation: int) -> bool:
    """``AdmissionRepository.clear_wait``: only the caller's own fence's record goes."""
    def write(conn):
        _epoch(conn, epoch)
        held = _held_wait(conn, admission_id)
        if held is None or held.get('epoch') != epoch or held.get('generation') != generation:
            return False
        _drop_wait(conn, admission_id)
        return True
    # Run on every wait exit, Stop included; a record it leaves behind is dropped by settlement.
    return holder._execute_write(write, patience_s=holder._ACTIVITY_WRITE_PATIENCE_S)


def read_session_wait(holder, *, admission_id: str):
    """``AdmissionRepository.wait``: the record read against the row's current claim; writes nothing."""
    with holder._read_ctx() as conn:
        held = _held_wait(conn, admission_id)
        if held is None:
            return None
        row = conn.execute('SELECT status, owner_epoch, generation FROM session_admissions WHERE admission_id=?',
                           (admission_id,)).fetchone()
        return None if row is None else wait_view(admission_id, held, row[0], row[1], row[2])


def replace_queued_text(holder, epoch, session_id, admission_id, text):
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if row['status'] != 'queued' or row['target_session_id'] != session_id:
            raise AuthorityRefusal('stale_generation')
        payload = json.loads(row['payload_json'])
        payload['text'] = text
        native = payload.get('native_text_v1', {})
        for note in ('one_message', 'sent'):    # its message, or messages, did not say the new text
            native.pop(note, None)
        if native.get('event', {}).get('message_id'):   # as ``inbound_record.mark_edited``
            native.pop('delivery_id', None)
        if 'inbound_record' in native:   # likewise: it keeps the words he sent
            native['inbound_record']['edited'] = True
        conn.execute('UPDATE session_admissions SET payload_json=? WHERE admission_id=?',
                     (_sqlite_payload_json(payload), admission_id))
    holder._execute_write(write)


def cancel_session_input(holder, *, epoch: int, admission_id: str) -> dict:
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if row['status'] == 'unknown':
            raise AuthorityRefusal('unknown_execution')
        # A steer in transfer reads as its running claim and settles with it: as started, not cancellable.
        if row['status'] == 'started' or row['outcome'] == STEERING:
            raise AuthorityRefusal('stale_generation')
        if row['status'] == 'queued':
            conn.execute(_CANCEL_QUEUED, (admission_id,))
        return _row(_admission(conn, admission_id))
    return holder._execute_write(write)


def steer_replayed(row) -> bool:
    """``row`` is a committed transfer (still in flight, or settled ``steered``): an exact retry of
    ``prompt.steer_queued`` replays it."""
    return row['status'] == 'terminal' and row['outcome'] in (STEERING, 'steered')


def steer_session_input(holder, *, epoch: int, admission_id: str, generation: int) -> tuple[dict, bool]:
    """Hand a still-queued admission to its FIFO's running claim: queued -> terminal ``steering``
    bound to ``generation`` in one write, only while ``generation`` is the started claim this owner
    holds, so the drain can never also claim it. ``(row, True)`` when this call committed the
    transfer, ``(row, False)`` for an exact retry of one already committed (never delivered twice)."""
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if steer_replayed(row):
            return _row(row), False
        if row['status'] != 'queued':
            raise AuthorityRefusal('admission_started')
        if type(generation) is not int or conn.execute(
                "SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='started' "
                "AND owner_epoch=? AND generation=?", (row['target_session_id'], epoch, generation)).fetchone() is None:
            raise AuthorityRefusal('session_idle')
        conn.execute("UPDATE session_admissions SET status='terminal',outcome=?,owner_epoch=?,generation=? "
                     "WHERE admission_id=?", (STEERING, epoch, generation, admission_id))
        return _row(_admission(conn, admission_id)), True
    return holder._execute_write(write)


def revert_steer_input(holder, *, epoch: int, admission_id: str, generation: int) -> bool:
    """A transfer whose text never reached the claim's agent: the admission is queued again, in its
    original FIFO place (its ``seq``). False when the claim's settlement already decided it."""
    def write(conn):
        _epoch(conn, epoch)
        return _requeue_transfer(conn, admission_id=admission_id, epoch=epoch, generation=generation)
    return holder._execute_write(write)


def _join_key(conn, session_id, key, before):
    """Leave one of the session's queued rows under *key*, the newest, in the first one's place and hold: *before*
    (the order the write found) with it standing in for the rows cancelled."""
    rows = [row for row in queued_rows(conn, session_id) if row.coalesce_key == key]
    newest = max(rows, key=lambda row: row.seq)
    gone = [row.admission_id for row in rows if row is not newest]
    for previous in gone:
        inherit_hold(conn, session_id, previous, newest.request_id)
    conn.executemany(_CANCEL_QUEUED, [(previous,) for previous in gone])
    set_places(conn, {newest.admission_id: rows[0].order[2]})
    return stand_in(before, gone, newest, held_requests(conn, session_id))


def rehome_queued_inputs(holder, *, epoch: int, old_session_id: str, new_session_id: str,
                         principal_prefix: str) -> list[str]:
    """Re-target the old owner's still-queued ``principal_prefix*`` admissions onto
    ``new_session_id`` in one transaction (the compression-exhaustion auto-reset). Each row keeps
    its admission id, request id and seq, so FIFO order and retry dedupe survive; the digest is
    re-keyed to the new target, and a moved row a person's Stop held stays held on the new session. Where any row has
    facts, the new session's own Stop holds what sorts ahead of its held rows, and a moved key leaves one row there.
    Nothing moves while the old FIFO holds an ``unknown`` row (the operator's to resume). Returns the
    moved admission ids in FIFO order."""
    for value in (old_session_id, new_session_id, principal_prefix):
        _text(value)
    def write(conn):
        _epoch(conn, epoch)
        _session(conn, new_session_id)
        if conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='unknown'",
                        (old_session_id,)).fetchone():
            return []
        rows = conn.execute("SELECT * FROM session_admissions WHERE target_session_id=? AND status='queued' "
                            "AND substr(principal_id,1,?)=? ORDER BY seq",
                            (old_session_id, len(principal_prefix), principal_prefix)).fetchall()
        ids = {row['admission_id'] for row in rows}
        arrived = [row for row in queued_rows(conn, old_session_id) if row.admission_id in ids]
        before = [*queued_rows(conn, new_session_id), *arrived]  # what moves here waits behind what is here
        for row in rows:
            digest = admission_fingerprint(canonical_target=new_session_id, payload={
                'input': retry_input(json.loads(row['payload_json'])), 'intent': row['intent']})
            conn.execute("UPDATE session_admissions SET target_session_id=?,lineage_json=?,payload_digest=? "
                         "WHERE admission_id=? AND status='queued'",
                         (new_session_id, json.dumps([new_session_id]), digest, row['admission_id']))
        if rows:
            # A held row stays held where it moved: only a Resume or a person's new input releases it.
            add_held(conn, new_session_id, held_requests(conn, old_session_id) & {row['request_id'] for row in rows})
            if has_facts(before):
                for key in dict.fromkeys(row.coalesce_key for row in arrived if row.coalesce_key is not None):
                    before = _join_key(conn, new_session_id, key, before)
                hold_overtaking(conn, new_session_id, before)
            for sid in (old_session_id, new_session_id):
                conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (sid,))
        return [row['admission_id'] for row in rows]
    return holder._execute_write(write)


def retarget_local_automation(holder, *, epoch: int, session_id: str, principal_id: str,
                               old_targets, new_target: str) -> list[str]:
    """Point a LOCAL owner's still-queued ``principal_id`` automation rows (a Bot Chat's queued
    ``hermes peer dm`` turns, plugin and completion notices) that name a pre-reset transcript in
    ``old_targets`` at ``new_target``, in one transaction (the compression-exhaustion auto-reset).
    A LOCAL FIFO's owner is its receipt id and survives the reset; only the descriptor's ``target``
    goes stale, and the drain refuses a stale one (``admission_conflict``), pausing the FIFO for
    good. Admission id, request id and seq are kept; the digest is re-keyed to the new payload.
    Nothing moves behind an ``unknown`` head. Returns the retargeted admission ids in FIFO order."""
    for value in (session_id, principal_id, new_target, *old_targets):
        _text(value)
    old_targets = set(old_targets)

    def write(conn):
        _epoch(conn, epoch)
        _session(conn, new_target)
        if conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='unknown'",
                        (session_id,)).fetchone():
            return []
        moved = []
        for row in conn.execute("SELECT * FROM session_admissions WHERE target_session_id=? AND status='queued' "
                                "AND principal_id=? ORDER BY seq", (session_id, principal_id)).fetchall():
            payload = json.loads(row['payload_json'])
            descriptor = payload.get('local_automation_v1') if isinstance(payload, dict) else None
            if not isinstance(descriptor, dict) or descriptor.get('target') not in old_targets:
                continue
            descriptor['target'] = new_target
            stored_payload = _sqlite_payload_json(payload)
            digest = admission_fingerprint(canonical_target=session_id, payload={
                'input': retry_input(json.loads(stored_payload)), 'intent': row['intent']})
            conn.execute("UPDATE session_admissions SET payload_json=?,payload_digest=? WHERE admission_id=? AND status='queued'",
                         (stored_payload, digest, row['admission_id']))
            moved.append(row['admission_id'])
        if moved:
            conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (session_id,))
        return moved
    return holder._execute_write(write)


def recover_session_inputs(holder, *, epoch: int) -> int:
    """Never replay started work. Spare only the declared surviving worker for the same turn."""
    def write(conn):
        _epoch(conn, epoch)
        from ..workers._runtime_workers import retire_stale_children, transfer_detached_workers
        transfer_detached_workers(conn, epoch)
        retire_stale_children(conn, epoch)
        conn.execute("UPDATE worker_executions SET status='unknown' WHERE status IN ('registered','running') AND owner_epoch!=?", (epoch,))
        # A steer handed to a lost claim may or may not have reached its agent: never replayed.
        conn.execute("UPDATE session_admissions SET outcome='interrupted' WHERE status='terminal' AND outcome=? "
                     "AND owner_epoch!=?", (STEERING, epoch))
        return conn.execute("UPDATE session_admissions SET status='unknown' WHERE status='started' AND owner_epoch!=?", (epoch,)).rowcount
    return holder._execute_write(write)


def _canonical_chain(conn, session_id):
    # Same selector as the store's get_compression_chain, on OUR transaction connection.
    from ..conversation._store.compression import _CHAIN_STEP_SQL
    _session(conn, session_id)
    chain = [session_id]
    for _ in range(100):
        child = conn.execute(_CHAIN_STEP_SQL, (chain[-1],)).fetchone()
        if child is None:
            return chain
        if child['id'] in chain:
            raise AuthorityRefusal('admission_conflict')
        chain.append(child['id'])
    raise AuthorityRefusal('admission_conflict')


def resolve_unknown_session_input(holder, *, epoch: int, admission_id: str, generation: int,
                                  notice=None, _captured=None, owner_settle=False) -> dict:
    """Explicit operator acknowledgement; resolves uncertainty, never requeues it.

    The discarded turn's transcript boundary commits in this same write, so the FIFO can never advance past an
    unclosed lost turn; it carries ``notice`` unless the captured result commits.
    ``_captured=(outcome, stored_result)`` is the exact result this owner captured for the turn
    before its settlement write failed; it commits with the resolution (only for an ``unknown``
    row stamped by this same owner epoch), so the finished answer is not thrown away."""
    from ._runtime import RESULT_PREFIX
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if (not owner_settle and type(generation) is int and row['generation'] == generation and row['status'] == 'terminal'
                and (row['outcome'] == 'interrupted' or conn.execute(
                    'SELECT 1 FROM state_meta WHERE key=?', (RESULT_PREFIX + admission_id,)).fetchone())):
            return _row(row)
        if type(generation) is not int or row['status'] != 'unknown' or row['generation'] != generation:
            raise AuthorityRefusal('stale_generation')
        from ..workers._runtime_workers import detached_hold_for_admission
        members = [member for member in _execution_rows(conn, row) if member['status'] == 'unknown']
        # The hold is keyed on the group's head: a sibling's id must not resolve the held group.
        if any(detached_hold_for_admission(conn, member['admission_id']) is not None for member in members):
            raise AuthorityRefusal('unknown_execution', detail='detached_worker_unverified')
        outcome = 'interrupted'
        if _captured is not None and row['owner_epoch'] == epoch:
            outcome, stored = _captured
            if outcome not in ('completed', 'interrupted', 'failed'):
                raise AuthorityRefusal('invalid_params')
            for member in members:
                _store_result(conn, member, stored)
        else:
            for member in members:
                if (cause := _held_stop_cause(conn, member)) is not None:
                    _store_result(conn, member, stopped_result(cause))
        # ``notice`` says the turn was interrupted: never beside a captured result this resolution commits.
        close_discarded_turn(holder, conn, row, None if (
            _captured is not None and row['owner_epoch'] == epoch) else notice)
        _retire_admission_workers(conn, row, row['owner_epoch'])
        best_effort(conn, 'resolve', lambda: _end_turn(holder, conn, row, outcome, None))
        for member in members:
            conn.execute("UPDATE session_admissions SET status='terminal',outcome=? WHERE admission_id=?",
                         (outcome, member['admission_id']))
        _drop_claim_records(conn, *(member['admission_id'] for member in members))
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (row['target_session_id'],))
        return _row(_admission(conn, admission_id))
    return holder._execute_write(write)
