"""Turn facts staged alongside the reference admission ledger."""

from __future__ import annotations

import secrets
import time
from dataclasses import replace

from persistence.authority.admissions import QueuedRow, TurnRows, moved_places, overtakes_hold, stand_in
from persistence.core.errors import PermanentStoreError
from persistence.gateway.turn_facts import TurnFacts
from session_rules.turns import FAILED_TURN_DISPLAY_KIND

from .._authority import authority_state
from ..authority import admissions_rows as admission_rows
from ..backend import register_repository


def note_admission(tx, **facts):
    store_facts(tx.scope, **facts)


def store_facts(tables, *, admission_id, author_kind, wake_kind=None, coalesce_key=None, rank=None):
    if author_kind not in ('person', 'wake', 'goal', 'cron', 'api', 'plugin', 'resume'):
        raise PermanentStoreError('invalid author kind')
    tables.setdefault('admission_facts', {}).setdefault(admission_id, {
        'author_kind': author_kind, 'wake_kind': wake_kind, 'coalesce_key': coalesce_key, 'rank': rank,
        'created_at': time.time()})


def queued_rows(tables, authority, session_id):
    """The session's queued rows in claim order."""
    facts = tables.get('admission_facts', {})
    return sorted((QueuedRow(row['admission_id'], row['request_id'], row['intent'], row['seq'],
                             *(facts.get(row['admission_id'], {}).get(name) for name in ('author_kind', 'coalesce_key', 'rank')))
                   for row in authority['admissions'].values()
                   if row['status'] == 'queued' and row['target_session_id'] == session_id), key=lambda row: row.order)


def hold_overtaking(tables, authority, session_id, before):
    held = admission_rows.held_requests(authority, session_id)
    admission_rows.add_held(authority, session_id, overtakes_hold(before, queued_rows(tables, authority, session_id), held))


def join_key(tables, authority, session_id, key, before):
    """Leave the newest queued row under *key*, in the first one's place and hold."""
    rows = [row for row in queued_rows(tables, authority, session_id) if row.coalesce_key == key]
    newest = max(rows, key=lambda row: row.seq)
    gone = [row for row in rows if row is not newest]
    if admission_rows.held_requests(authority, session_id) & {row.request_id for row in gone}:
        admission_rows.add_held(authority, session_id, (newest.request_id,))
    for row in gone:
        authority['admissions'][row.admission_id].update(status='terminal', outcome='cancelled')
    tables['admission_facts'][newest.admission_id]['rank'] = rows[0].order[2]
    return stand_in(before, [row.admission_id for row in gone], newest, admission_rows.held_requests(authority, session_id))


def begin(tx, *, session_id, head_admission_id, owner_epoch, generation, cause, resume_of=None):
    return start_turn(tx.scope, session_id=session_id, head_admission_id=head_admission_id, owner_epoch=owner_epoch,
                      generation=generation, cause=cause, resume_of=resume_of)


def start_turn(tables, *, session_id, head_admission_id, owner_epoch, generation, cause, resume_of=None):
    turns = tables.setdefault('turn_facts', {})
    for old in [row.turn_id for row in turns.values()
                if (row.session_id, row.owner_epoch, row.generation) == (session_id, owner_epoch, generation)]:
        del turns[old]
    turn_id = 'trn_' + secrets.token_hex(8)
    previous = turns.get(resume_of)
    turns[turn_id] = TurnFacts(turn_id, session_id, head_admission_id, owner_epoch, generation, cause,
                               time.time(), resume_of, previous.attempt + 1 if previous else 1)
    return turn_id


def discard(tx, *, turn_id):
    turns = tx.scope.get('turn_facts', {})
    if turn_id not in turns or turns[turn_id].ended_at is not None:
        return False
    del turns[turn_id]
    return True


def open_turn(tables, row):
    """The unfinished turn of *row*'s execution, by session and generation."""
    found = [turn for turn in tables.get('turn_facts', {}).values() if turn.ended_at is None
             and (turn.session_id, turn.generation) == (row['target_session_id'], row['generation'])]
    return max(found, key=lambda turn: turn.owner_epoch, default=None)


def drop_open_turn(tables, row):
    if (turn := open_turn(tables, row)) is not None:
        del tables['turn_facts'][turn.turn_id]


def end_open_turn(tables, row, outcome, known, target):
    turn = open_turn(tables, row)
    if turn is None:
        return
    user, reply = known or TurnRows()
    transcript = tables.get('messages', {}).get('transcripts', {}).get(target)
    written = [r for r in (transcript.active() if transcript is not None else ()) if r.id > row['transcript_mark']]
    if not any(getattr(r.message, 'compressed_summary', False) for r in written):
        if user is None:
            user = min((r.id for r in written if r.message.role == 'user' and not r.message.observed), default=None)
        if reply is None and outcome == 'completed':
            reply = max((r.id for r in written if r.message.role == 'assistant' and not r.message.tool_calls
                         and r.message.display_kind != FAILED_TURN_DISPLAY_KIND), default=None)
    tables['turn_facts'][turn.turn_id] = replace(turn, user_row=user, reply_row=reply, ended_at=time.time())


class InMemoryTurnFacts:
    def __init__(self, store):
        self._store = store

    def _tables(self):
        self._store.backend.require_held(self._store.scope)
        return self._store.scope_store(self._store.scope)

    def move(self, *, admission_id, before):
        self._tables()  # refuses on a closed store
        with authority_state(self._store, self._store.scope).transaction() as staged:
            facts, authority = staged.scope.get('admission_facts', {}), staged.authority
            row = authority['admissions'].get(admission_id)
            if row is None or row['status'] != 'queued':
                return False
            queue = queued_rows(staged.scope, authority, row['target_session_id'])
            places = moved_places([(r.admission_id, r.order) for r in queue if r.author_kind is not None], admission_id, before)
            for key, rank in (places or {}).items():
                facts[key]['rank'] = rank
            hold_overtaking(staged.scope, authority, row['target_session_id'], queue)
            return places is not None

    def queued_with_key(self, *, session_id, coalesce_key):
        authority = authority_state(self._store, self._store.scope).snapshot
        return next((row.admission_id for row in queued_rows(self._tables(), authority, session_id) if row.coalesce_key == coalesce_key), None)

    def stop(self, *, turn_id, cause, restart_id=None):
        row = self.get(turn_id)
        if row is None or row.stop_cause is not None or row.ended_at is not None:
            return False
        if cause not in ('user_stop', 'user_reset', 'superseded', 'restart', 'timeout', 'crash', 'client_gone'):
            raise PermanentStoreError('invalid stop cause')
        self._tables()['turn_facts'][turn_id] = replace(row, stop_cause=cause, restart_id=restart_id)
        return True

    def stop_running(self, *, turns, cause, restart_id=None):
        found = [open_turn(self._tables(), {'target_session_id': session_id, 'generation': generation})
                 for session_id, generation in turns]
        return sum(self.stop(turn_id=turn.turn_id, cause=cause, restart_id=restart_id) for turn in found if turn is not None)

    def finish(self, *, turn_id, user_row, reply_row):
        row = self.get(turn_id)
        if row is None or row.ended_at is not None:
            return False
        self._tables()['turn_facts'][turn_id] = replace(row, user_row=user_row, reply_row=reply_row, ended_at=time.time())
        return True

    def get(self, turn_id):
        return self._tables().get('turn_facts', {}).get(turn_id)

    def execution(self, *, session_id, generation, head_admission_id):
        turns = self._tables().get('turn_facts', {}).values()
        head = authority_state(self._store, self._store.scope).snapshot['admissions'].get(head_admission_id)
        if not head or (head['target_session_id'], head['generation']) != (session_id, generation):
            return None
        turn = max((t for t in turns if (t.session_id, t.generation, t.head_admission_id)
                    == (session_id, generation, head_admission_id)), key=lambda t: t.owner_epoch, default=None)
        return (turn, head.get('transcript_mark')) if turn else None

    def cut(self, *, before_epoch):
        turns = self._tables().get('turn_facts', {}).values()
        admissions = authority_state(self._store, self._store.scope).snapshot['admissions']

        def running(turn):
            head = admissions.get(turn.head_admission_id) or {'status': None}
            return head['status'] == 'started' and head['owner_epoch'] >= before_epoch
        return sorted((row for row in turns if row.ended_at is None and row.owner_epoch < before_epoch and not running(row)),
                      key=lambda row: (row.started_at, row.turn_id))


register_repository('turn_facts', InMemoryTurnFacts)
