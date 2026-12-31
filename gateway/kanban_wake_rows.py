"""The wake helpers' state (``kanban_boomerang_wake.BoomerangWakeState``) with ``records.owed_wakes`` in shadow or on:
the claims, handbacks and dead letters are rows of ``owed_wakes`` on their card's board. Off never comes here."""
from __future__ import annotations

import copy
import logging
import time

from gateway import kanban_boomerang_wake as ah, kanban_wake_queue as wake_queue

logger = logging.getLogger("gateway.kanban_boomerang_wake")

#: In the hot file while the rows own the claims. A write with the switch off or in shadow takes it out: switched on
#: again, the rows take over what the files say by then.
ROWS_MARK = 'rows'
_BUDGETS = ('retries', 'blocked_spent', 'restart_spent')


def _by_event(data):
    """Fold legacy successors once at the file boundary. Never parse a suffix to retry a row."""
    events = {}
    for section in ('claims', 'handbacks', 'dead_letters'):
        for name, value in data.get(section, {}).items():
            raw = name if section == 'claims' else value.get('claim_key')
            try:
                if raw:
                    board, task, tail = raw.split('|')
                    event = int(tail.partition('#')[0])
                else:   # an old dead letter names no event; it is kept under event 0
                    board, task, event = value.get('board') or 'default', value['task_id'], int(value.get('event_id') or 0)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning('kanban boomerang-wake: %s record %s names no card event, left out: %r', section, name, exc)
                continue
            key = ah.claim_key(board, task, event)
            item = events.setdefault(key, dict(handbacks={}, dead_letters={}, attempts=0))
            if section == 'claims':
                depth = name.count('#')
                if depth >= item['attempts']:
                    item['claim'] = dict(value, key=key)
                    if '#restart' in name:
                        item['claim']['restart_count'] = name.count('#restart')
                    item['attempts'] = depth + 1
            else:
                item[section][name] = dict(value, claim_key=key)
    return events


def _is_open(change):
    detail = change[3]
    return bool(detail['handbacks'] or detail['dead_letters'] or
                (detail.get('claim') or {}).get('state', ah.STATE_TERMINAL) != ah.STATE_TERMINAL)


#: Shadow: the events this process compared once, so a claim older than the switch is recorded, not reported.
_COMPARED: set = set()


class RowState(ah.BoomerangWakeState):
    """The queue still edits a snapshot under _LOCK. Commit only changed events, CAS by
    their read generations. The hot file is the approval mirror, never a second queue."""

    mode: str       # 'shadow' or 'on'; set by BoomerangWakeState.__new__

    def __init__(self, path=None):
        super().__init__(path)
        from hermes_constants import profile_name_for_home
        self.home = self.path.parent.parent
        self.profile = profile_name_for_home(self.home) or 'default'
        self.boards = {'default'}
        self.refs = {}
        self.before = {}
        self.retired = set()
        self.closing = set()

    def _op(self, action, board, **kwargs):
        from hermes_cli.kanban_wakes import gateway_op
        return gateway_op(action, board, profile=self.profile, **kwargs)

    @staticmethod
    def _log_import(snapshot):
        logger.info("budget import: cards=%d", len({task for counters in snapshot.values() for task in counters}))

    def _budgets(self, data, events):
        # A counter can outlive its last open claim. Keep its board even then.
        owners = {task: board for board, snapshot in self.budgets.items()
                  for counters in snapshot.values() for task in counters}
        for key in events:
            board, task, _ = key.split('|')
            owners.setdefault(task, board)
        grouped = {board: {} for board in self.budgets}
        for name in _BUDGETS:
            for task, n in self._restart_spent_of(data, name).items():
                board = owners.get(task, 'default')
                grouped.setdefault(board, {}).setdefault(name, {})[task] = n
        return grouped

    def _commit(self, events, *, importing=False, again=False, data=None):
        from gateway.kanban_watchers_notifier import claimant_id
        batches = {}
        for key, detail in events.items():
            board, task, event = key.split('|')
            claim = detail.get('claim') or {}
            if claim.get('state') == ah.STATE_TERMINAL and not detail['handbacks']:
                detail['claim'] = {k: v for k, v in claim.items() if k in ah.TERMINAL_FIELDS or k == 'route'}
            batches.setdefault(board, []).append([task, int(event), self.refs.get(key), detail])
        budgets = self._budgets(data, events) if data is not None else {}
        if importing:
            budgets.setdefault('default', {})
            for board in {*batches, *self.boards} - {'default'}:
                changes = batches.pop(board, [])
                slug = self._op('slug', board)
                if slug:
                    budgets.setdefault(slug, {})
                if board in budgets and board != slug:
                    counters = budgets.pop(board)
                    for name, values in counters.items():
                        budgets.setdefault(slug or 'default', {}).setdefault(name, {}).update(values)
                if slug is None:   # its reports stay in the file as dead letters: see _read
                    logger.warning('kanban boomerang-wake: board %s is gone, %d event(s) not imported', board,
                                   len(changes))
                else:   # One import per database: a renamed board has two names in the files, and may have none by now.
                    batches[slug] = batches.get(slug, []) + changes
            # Each read asks these boards: one with closed claims only is not among them.
            self.boards = {board for board, changes in batches.items() if any(map(_is_open, changes))}
            self.boards.update(board for board, snapshot in budgets.items() if snapshot)
        for board, snapshot in budgets.items():
            if snapshot != self.budgets.get(board):
                batches.setdefault(board, [])
        if importing or not self.boards.issuperset(batches):
            self.boards.update({'default'} if importing else batches)
            batches.setdefault('default', [])
        # Publish a new board before its first non-import claim. A crash can leave
        # an empty board in the manifest, never a committed but invisible claim.
        for board in sorted(batches, key=lambda slug: (slug == 'default') == importing):
            self._op('boom_write', board, changes=batches[board], boot=claimant_id(), importing=importing, again=again,
                     shadow=self.mode == 'shadow', boards=sorted(self.boards) if board == 'default' else None,
                     budgets=budgets.get(board))

    def _open_events(self, data):
        """Shadow: what can still change, by event. The closed claims of the archive (15,000) are not folded."""
        pinned = {row.get('claim_key') for row in self._handbacks_of(data).values()} | self.closing
        return _by_event({**data, 'claims': {k: v for k, v in self._claims_of(data).items()
                                             if v.get('state') != ah.STATE_TERMINAL or k in pinned}})

    def _compare(self, data):
        self.before = self._open_events(data)
        boards = {}
        for key, item in self.before.items():
            if item.get('claim'):
                board, task, event = key.split('|')
                boards.setdefault(board, []).append([task, int(event)])
        older = {}
        for board, events in boards.items():
            rows = self._op('boom_read', board, events=events)
            for (task, event), row in zip(events, rows, strict=True):
                key = ah.claim_key(board, task, event)
                if row is None and (self.path, key) not in _COMPARED:
                    older[key] = copy.deepcopy(self.before[key])
                elif (row or {}).get('claim') != self.before[key]['claim'] and (self.path, key, 'told') not in _COMPARED:
                    _COMPARED.add((self.path, key, 'told'))
                    logger.warning('record_mismatch name=owed_wakes key=%s boomerang', key)
                _COMPARED.add((self.path, key))
        if older:
            self._commit(older)

    def _append_archive(self, records):
        super()._append_archive(records)
        if self.mode == 'shadow':
            self.closing = {r['key'] for r in records}

    def _read(self, *keys, shared=False):
        if self.mode == 'shadow':
            data = super()._read(shared=shared)
            try:
                self._compare(data)
            except Exception as exc:
                logger.warning('record_mismatch name=owed_wakes key=%s boomerang read: %s', self.profile, exc,
                               exc_info=True)
            return data
        from gateway.runtime_ownership import process_ownership
        # Same lifetime flock as old gateways. No import or drain beside an old owner.
        if not process_ownership.owns(self.home):
            process_ownership.reserve([self.home])
        first = self._op('boom_read', 'default')
        hot, self._disk_sha = wake_queue.read_state(self.path)
        again = first is not None and bool(hot) and not hot.get(ROWS_MARK)
        self.budgets = {'default': {}}
        if first is None or again:
            data = super()._read()
            self.refs = {}
            self.boards.update(first[0] if first else ())
            self._commit(_by_event(data), importing=True, again=again, data=data)
            self._log_import({name: self._restart_spent_of(data, name) for name in _BUDGETS})
            self._archived = {}
            first = self._op('boom_read', 'default')
            hot, self._disk_sha = wake_queue.read_state(self.path)
        self.boards = set(first[0])
        rows = first[1]
        retired = first[3]
        self.budgets = {'default': first[2] or {}}
        for board in self.boards - {'default'}:
            result = self._op('boom_read', board)
            if result:
                rows.extend(result[1])
                self.budgets[board] = result[2] or {}
                retired.extend(result[3])
        for key in keys:
            board, task, event = key.split('|')
            found = self._op('boom_read', board, event=[task, int(event)])
            if found:
                rows.extend(found[1])
        data = hot
        if first[2] is None:
            # Upgrade an already imported board without replaying its claims.
            seed = {name: self._restart_spent_of(data, name) for name in _BUDGETS}
            self._op('boom_write', 'default', changes=[], boot='', budgets=seed)
            self._log_import(seed)
            self.budgets['default'] = seed
        for name in _BUDGETS:
            data[name] = {task: n for snapshot in self.budgets.values() for task, n in snapshot.get(name, {}).items()}
        mirror = _by_event(data)
        data.update({'claims': {}, 'handbacks': {}, 'dead_letters': {}, ROWS_MARK: True})
        self.refs, self.before = {}, {}
        self.retired = set()
        for wid, gen, attempts, detail in rows:
            claim = detail.get('claim')
            if claim:
                k = claim['key']
                data['claims'][k] = claim
            elif not (detail['handbacks'] or detail['dead_letters']):
                continue   # read by event: what a report without a claim leaves once it is delivered
            else:
                k = next(iter(detail['handbacks'].values() or detail['dead_letters'].values()))['claim_key']
            data['handbacks'].update(detail['handbacks'])
            data['dead_letters'].update(detail['dead_letters'])
            self.refs[k] = [wid, gen]
            detail.pop('gateway_profile')
            detail['attempts'] = attempts
            self.before[k] = detail if shared else copy.deepcopy(detail)   # no write follows a shared read
        # A crash after settlement can leave the old hot copy as the only
        # indication that a terminal archive append is still owed. Check only
        # missing mirror events, never scan the archive or replay a stale send.
        for item in retired:
            report = next(iter(item['handbacks'].values() or item['dead_letters'].values()))
            key = report['claim_key']
            self._retire(key, item, data, removed_at=item['removed_at'])
        repair = []
        for k, item in mirror.items():
            if k in self.before:
                continue
            board, task, event = k.split('|')
            found = self._op('boom_read', board, event=[task, int(event)])
            # A settled notifier can own the row, leaving only the legacy
            # mirror as evidence of the helper's terminal outcome.
            closed = found[1][0][3].get('claim') if found and found[1] else item.get('claim')
            if closed and closed.get('state') == ah.STATE_TERMINAL:
                repair.append({f: v for f, v in closed.items() if f in ah.TERMINAL_FIELDS})
            if not (found and found[1]) and (item['handbacks'] or item['dead_letters']):
                # Hard deletion cascades to owed_wakes. Preserve the payload
                # without attempting delivery to a former owner.
                self._retire(k, item, data)
        hot, cold = self._partition(data)
        self._append_archive(repair + [row for k, row in cold.items() if k in mirror and mirror[k].get('claim')])
        super()._write(hot)
        return data

    def _retire(self, key, item, data, removed_at=None):
        self.retired.add(key)
        dead = item['dead_letters']
        for did, row in item['handbacks'].items():
            why = {part: 'card or board removed' for part in row.get('parts', [])}
            previous = dead.get(did, {})
            merged = {**previous, **row, 'dead_at': removed_at or time.time(),
                      'reasons': {**previous.get('reasons', {}), **why},
                      'parts': sorted(set(previous.get('parts', [])) | why.keys())}
            if len(previous.get('turn') or '') > len(row.get('turn') or ''):
                merged['turn'] = previous['turn']
            dead[did] = merged
            if not removed_at:
                logger.warning('kanban boomerang-wake: retired handback %s for %s', did, key)
        data['dead_letters'].update(dead)
        self.before[key] = dict(dead_letters=copy.deepcopy(dead), handbacks={}, attempts=0)

    def _write(self, data):
        if self.mode == 'shadow':
            self.closing = set()
            super()._write(data)
            try:
                self._commit(self._changes(self._open_events(data)))
            except Exception as exc:
                logger.warning('record_mismatch name=owed_wakes key=%s boomerang: %s', self.profile, exc, exc_info=True)
            self.closing = set()
            return
        changes = self._changes(_by_event(data))
        self._commit(changes, data=data)
        # Only append newly closed rows; a partial snapshot must never compact the archive.
        hot, cold = self._partition(data)
        self._append_archive([row for k, row in cold.items() if k in changes])
        super()._write(hot)

    def _changes(self, events):
        changes = {}
        for key, item in events.items():
            old = self.before.get(key)
            if old and self.mode == 'on':
                item['attempts'] = old['attempts']
                child = (item.get('claim') or {}).get('delegation_id')
                if child and child != (old.get('claim') or {}).get('delegation_id'):
                    item['attempts'] += 1
            if item != old:
                if not old and key in self.held:
                    item['held'] = self.held.pop(key)
                changes[key] = item
        for key in self.before.keys() - events.keys():
            if key not in self.retired:
                changes[key] = dict(attempts=self.before[key]['attempts'], handbacks={}, dead_letters={})
        return changes

    def get_claim(self, key):
        # Shadow: a lookup of one claim compares nothing; the reads of the tick do.
        return self.claims_of([key]).get(key) if key else None

    def claim_outcomes(self, board, task_id, event_ids):
        """Include closed events; use the claim stored on each matching board row."""
        with ah._LOCK:
            self._read(shared=True)  # finish the legacy import before looking up closed rows
            outcomes = {}
            for event in event_ids:
                result = self._op('boom_read', board or 'default', event=[task_id, int(event)])
                for _, _, _, detail in result[1] if result else ():
                    if claim := detail.get('claim'):
                        outcomes[event] = claim.get('outcome')
            return outcomes

    def claims_of(self, keys):
        """These claims, the closed ones too: ``claims`` and ``_read`` alone give the open ones in *on*."""
        with ah._LOCK:
            data = self._read(*keys, shared=True) if self.mode == 'on' else ah.BoomerangWakeState._read(self, shared=True)
            claims = self._claims_of(data)
            return {k: dict(claims[k]) for k in keys if isinstance(claims.get(k), dict)}

    def has_claim(self, key):
        return self.get_claim(key) is not None
