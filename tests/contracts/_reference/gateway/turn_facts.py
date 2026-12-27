"""Turn facts staged alongside the reference admission ledger."""

from __future__ import annotations

import secrets
import time
from dataclasses import replace

from persistence.authority.admissions import claim_order, moved_places, overtakes_hold
from persistence.core.errors import PermanentStoreError
from persistence.gateway.turn_facts import TurnFacts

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


def order_key(tables, row):
    fact = tables.get('admission_facts', {}).get(row['admission_id'], {})
    return claim_order(intent=row['intent'], author_kind=fact.get('author_kind'), rank=fact.get('rank'), seq=row['seq'])


def _queued(tables, authority, session_id):
    """The session's queued rows in claim order."""
    return sorted((row for row in authority['admissions'].values() if row['status'] == 'queued'
                   and row['target_session_id'] == session_id), key=lambda row: order_key(tables, row))


def queued_ids(tables, authority, session_id, coalesce_key):
    facts = tables.get('admission_facts', {})
    return [row['admission_id'] for row in _queued(tables, authority, session_id)
            if facts.get(row['admission_id'], {}).get('coalesce_key') == coalesce_key]


def _waiting(tables, authority, session_id, *, redirects):
    return [(row['admission_id'], row['request_id']) for row in _queued(tables, authority, session_id)
            if redirects or row['intent'] != 'redirect']


def hold_overtaking(tables, authority, session_id, admission_id, before=None):
    after = _waiting(tables, authority, session_id, redirects=before is not None)
    if before is None:
        before = [row for row in after if row[0] != admission_id]
    admission_rows.add_held(authority, session_id, overtakes_hold(before, after, admission_rows.held_requests(authority, session_id)))


def begin(tx, *, session_id, head_admission_id, owner_epoch, generation, cause, resume_of=None):
    turns = tx.scope.setdefault('turn_facts', {})
    if any((row.session_id, row.owner_epoch, row.generation) == (session_id, owner_epoch, generation)
           for row in turns.values()):
        raise PermanentStoreError('duplicate turn')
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
            queue = [(other['admission_id'], order_key(staged.scope, other))
                     for other in _queued(staged.scope, authority, row['target_session_id']) if other['admission_id'] in facts]
            places = moved_places(queue, admission_id, before)
            waiting = _waiting(staged.scope, authority, row['target_session_id'], redirects=True)
            for key, rank in (places or {}).items():
                facts[key]['rank'] = rank
            hold_overtaking(staged.scope, authority, row['target_session_id'], admission_id, waiting)
            return places is not None

    def queued_with_key(self, *, session_id, coalesce_key):
        authority = authority_state(self._store, self._store.scope).snapshot
        return next(iter(queued_ids(self._tables(), authority, session_id, coalesce_key)), None)

    def stop(self, *, turn_id, cause, restart_id=None):
        row = self.get(turn_id)
        if row is None or row.stop_cause is not None or row.ended_at is not None:
            return False
        if cause not in ('user_stop', 'user_reset', 'superseded', 'restart', 'timeout', 'crash', 'client_gone'):
            raise PermanentStoreError('invalid stop cause')
        self._tables()['turn_facts'][turn_id] = replace(row, stop_cause=cause, restart_id=restart_id)
        return True

    def finish(self, *, turn_id, user_row, reply_row):
        row = self.get(turn_id)
        if row is None or row.ended_at is not None:
            return False
        self._tables()['turn_facts'][turn_id] = replace(row, user_row=user_row, reply_row=reply_row, ended_at=time.time())
        return True

    def get(self, turn_id):
        return self._tables().get('turn_facts', {}).get(turn_id)

    def cut(self, *, before_epoch):
        turns = self._tables().get('turn_facts', {}).values()
        return sorted((row for row in turns if row.ended_at is None and row.owner_epoch < before_epoch),
                      key=lambda row: (row.started_at, row.turn_id))


register_repository('turn_facts', InMemoryTurnFacts)
