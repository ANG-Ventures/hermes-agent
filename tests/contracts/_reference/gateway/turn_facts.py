"""Turn facts staged alongside the reference admission ledger."""

from __future__ import annotations

import secrets
import time
from dataclasses import replace

from persistence.core.errors import PermanentStoreError
from persistence.gateway.turn_facts import TurnFacts

from .._authority import authority_state
from ..backend import register_repository


def note_admission(tx, *, admission_id, author_kind, wake_kind=None, coalesce_key=None):
    if author_kind not in ('person', 'wake', 'goal', 'cron', 'api', 'plugin', 'resume'):
        raise PermanentStoreError('invalid author kind')
    tx.scope.setdefault('admission_facts', {}).setdefault(admission_id, {
        'author_kind': author_kind, 'wake_kind': wake_kind, 'coalesce_key': coalesce_key, 'created_at': time.time()})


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

    def _queue(self, session_id):
        facts = self._tables().get('admission_facts', {})
        rows = authority_state(self._store, self._store.scope).snapshot['admissions']
        ids = [key for key, row in rows.items() if key in facts and row['status'] == 'queued'
               and row['target_session_id'] == session_id]
        return sorted(ids, key=lambda key: (facts[key].get('rank', rows[key]['seq']), rows[key]['seq']))

    def move(self, *, admission_id, before):
        facts = self._tables().get('admission_facts', {})
        row = authority_state(self._store, self._store.scope).snapshot['admissions'].get(admission_id)
        ids = self._queue(row['target_session_id']) if row else []
        if admission_id not in ids or (before is not None and before not in ids):
            return False
        if admission_id != before:
            ids.remove(admission_id)
            ids.insert(len(ids) if before is None else ids.index(before), admission_id)
            for rank, key in enumerate(ids, 1):
                facts[key]['rank'] = rank
        return True

    def queued_with_key(self, *, session_id, coalesce_key):
        facts = self._tables().get('admission_facts', {})
        return next((key for key in self._queue(session_id) if facts[key]['coalesce_key'] == coalesce_key), None)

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
