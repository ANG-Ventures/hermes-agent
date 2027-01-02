"""The wake helpers' state (``kanban_boomerang_wake.BoomerangWakeState``) with ``records.owed_wakes`` in shadow or on:
the claims, handbacks and dead letters are rows of ``owed_wakes`` on their card's board. Off never comes here.

Both modes ask the boards while they hold ``ah._LOCK``, several calls to a hold; for a board on another computer each is
an ssh call. All calls of one hold share one deadline, ``CALL_S`` from its read: what is left of it is the limit of the
next call, and past it none is sent. In *on* the read or write then fails as when the home does not answer; in
shadow it is a ``record_mismatch`` line, the files go on, and the next read records again what was not (``_CUT``).
A retry starts from the beginning, so the number of calls of a hold may grow with the boards, never with the claims."""
from __future__ import annotations

import copy
import logging
import math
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
#: Shadow: the events whose last record failed or was cut. Their rows are old, which is no mismatch. Each read compares
#: them, also those whose claim closed or went, until the row is written or matches, or the board is gone.
_CUT: set = set()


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
        self.slugs = {'default': 'default'}   # a board's name in the manifest or a claim -> its name now
        self.refs = {}
        self.before = {}
        self.retired = set()
        self.closing = set()
        self.until = math.inf   # time.monotonic() by which the calls of this hold of _LOCK end

    def _op(self, action, board, **kwargs):
        from hermes_cli.kanban_coordinator import answer_by
        from hermes_cli.kanban_wakes import gateway_op
        with answer_by(self.until):
            return gateway_op(action, board, profile=self.profile, **kwargs)

    @staticmethod
    def _log_import(snapshot):
        logger.info("budget import: cards=%d", len({task for counters in snapshot.values() for task in counters}))

    def _slug(self, board):
        """One name per database, or two snapshots of the budgets overwrite each other."""
        if board not in self.slugs:   # no read of this hold named it
            self.slugs[board] = self._op('slug', board) or board
        return self.slugs[board]

    def _budgets(self, data, events, slug):
        """The counters by board. One that a claim of this write spends goes to the claim's board, in its transaction;
        until the next write the board that had it keeps the old number, and ``_read`` takes a named board's over that
        of ``default``. Any other stays where it is, or joins its card's: a counter can outlive its last open claim."""
        held = {}
        for board, snapshot in self.budgets.items():
            for name, counters in snapshot.items():
                for task, n in counters.items():
                    held[name, task], held[None, task] = (board, n), (board, None)
        claimed = {task: slug(board) for board, task, _ in (key.split('|') for key in events)}
        grouped = {board: {} for board in self.budgets}
        for name in _BUDGETS:
            for task, n in self._restart_spent_of(data, name).items():
                board, old = held.get((name, task)) or held.get((None, task)) or ('default', None)
                if n != old and task in claimed:
                    if old is not None:
                        grouped[board].setdefault(name, {})[task] = old
                    board = claimed[task]
                grouped.setdefault(board, {}).setdefault(name, {})[task] = n
        return grouped

    def _boot(self):
        from gateway.kanban_watchers_notifier import claimant_id
        return claimant_id()

    def _own(self):
        """Same lifetime flock as old gateways. No import or drain beside an old owner."""
        from gateway.runtime_ownership import process_ownership
        if not process_ownership.owns(self.home):
            process_ownership.reserve([self.home])

    def _mirror(self):
        hot, self._disk_sha = wake_queue.read_state(self.path)
        return hot

    def _write_mirror(self, hot):
        super()._write(hot)

    def _commit(self, events, *, importing=False, again=False, data=None):
        batches = {}
        # The import has its own merge of the names below; shadow writes no budgets.
        slug_of = self._slug if data is not None and not importing else str
        for key, detail in events.items():
            board, task, event = key.split('|')
            claim = detail.get('claim') or {}
            if claim.get('state') == ah.STATE_TERMINAL and not detail['handbacks']:
                detail['claim'] = {k: v for k, v in claim.items() if k in ah.TERMINAL_FIELDS or k == 'route'}
            batches.setdefault(slug_of(board), []).append([task, int(event), self.refs.get(key), detail])
        budgets = self._budgets(data, events, slug_of) if data is not None else {}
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
            # The report of a deleted card has no claim and no counter in the files. Nor may an open row or a counter
            # that a resumed import finds on a board: those are kept. ``again`` puts the files' in their place.
            for board in sorted(batches.keys() - {'default'} - self.boards):
                found = self._op('boom_read', board)
                if found and (found[3] or not again and (found[1] or any((found[2] or {}).values()))):
                    self.boards.add(board)
        for board, snapshot in budgets.items():
            if snapshot != self.budgets.get(board):
                batches.setdefault(board, [])
        if importing or not self.boards.issuperset(batches):
            self.boards.update({'default'} if importing else batches)
            batches.setdefault('default', [])
        # Publish a new board before its first non-import claim. A crash can leave
        # an empty board in the manifest, never a committed but invisible claim.
        for board in sorted(batches, key=lambda slug: (slug == 'default') == bool(importing)):
            self._op('boom_write', board, changes=batches[board], boot=self._boot(), importing=importing, again=again,
                     shadow=self.mode == 'shadow', boards=sorted(self.boards) if board == 'default' else None,
                     budgets=budgets.get(board))
            _CUT.difference_update((self.path, ah.claim_key(board, *change[:2])) for change in batches[board])

    def _open_events(self, data):
        """Shadow: what can still change, by event. The closed claims of the archive (15,000) are not folded."""
        pinned = {row.get('claim_key') for row in self._handbacks_of(data).values()} | self.closing
        return _by_event({**data, 'claims': {k: v for k, v in self._claims_of(data).items()
                                             if v.get('state') != ah.STATE_TERMINAL or k in pinned}})

    def _compare(self, data):
        self.before = self._open_events(data)
        items = {key: item for key, item in self.before.items() if item.get('claim')}
        owed = {key for path, key in _CUT if path == self.path} - items.keys()
        if owed:   # what the files say of them now; not in ``before``, or the next write would take them for removed
            now = _by_event({**data, 'claims': {k: v for k, v in self._claims_of(data).items()
                                                if k.partition('#')[0] in owed}})
            items.update((key, now.get(key) or dict(attempts=0, handbacks={}, dead_letters={})) for key in owed)
        boards = {}
        for key in items:
            board, task, event = key.split('|')
            boards.setdefault(board, []).append([task, int(event)])
        older, seen, unmirrored = {}, set(), self.path in wake_queue.UNMIRRORED
        for board, events in boards.items():
            rows = self._op('boom_read', board, events=events)
            if rows is None:   # the board is gone, and its rows with it
                _CUT.difference_update((self.path, ah.claim_key(board, *event)) for event in events)
                continue
            for (task, event), row in zip(events, rows, strict=True):
                key = ah.claim_key(board, task, event)
                differs = (row or {}).get('claim') != items[key].get('claim')
                if not differs:
                    _CUT.discard((self.path, key))   # the cut call did write it
                if differs and (unmirrored or (self.path, key) in _CUT
                                or row is None and (self.path, key) not in _COMPARED):
                    older[key] = copy.deepcopy(items[key])
                elif differs and (self.path, key, 'told') not in _COMPARED:
                    _COMPARED.add((self.path, key, 'told'))
                    logger.warning('record_mismatch name=owed_wakes key=%s boomerang', key)
                seen.add((self.path, key))
        if older:
            self._record(older)
        _COMPARED.update(seen)   # not before: a cut above leaves a claim without a row as new as it was
        wake_queue.UNMIRRORED.discard(self.path)

    def _record(self, events):
        """Shadow: the rows of these events. Until its board has answered, each is one that a cut may have left old."""
        _CUT.update((self.path, key) for key in events)
        self._commit(events)

    def _by_event_rows(self, keys):
        """*On*: key -> its rows, the closed ones too; no entry without one. One call to each board."""
        boards, found = {}, {}
        for key in keys:
            boards.setdefault(key.split('|')[0], []).append(key)
        for board, asked in boards.items():
            closed = [[task, int(event)] for _, task, event in (key.split('|') for key in asked)]
            rows = self._op('boom_read', board, closed=closed)
            if rows:   # None: the board is gone
                found.update((key, of) for key, of in zip(asked, rows, strict=True) if of)
        return found

    def _append_archive(self, records):
        super()._append_archive(records)
        if self.mode == 'shadow':
            self.closing = {r['key'] for r in records}

    def _read(self, *keys, shared=False):
        from hermes_cli import kanban_coordinator
        self.until = time.monotonic() + kanban_coordinator.CALL_S   # every hold of _LOCK that asks a board reads first
        if self.mode == 'shadow':
            data = super()._read(shared=shared)
            try:
                self._compare(data)
            except Exception as exc:
                logger.warning('record_mismatch name=owed_wakes key=%s boomerang read: %s', self.profile, exc,
                               exc_info=True)
            return data
        self._own()
        first = self._op('boom_read', 'default')
        hot = self._mirror()
        unmarked = bool(hot) and not hot.get(ROWS_MARK)
        again = first is not None and unmarked
        self.budgets = {'default': {}}
        if first is None or again:
            data = super()._read()
            self.refs = {}
            self.boards.update(first[0] if first else ())
            self._commit(_by_event(data), again=again, data=data,
                         # The mirror may be lost like the mark: the files replace only what they name.
                         importing='named' if first is None and unmarked else True)
            self._log_import({name: self._restart_spent_of(data, name) for name in _BUDGETS})
            self._archived = {}
            first = self._op('boom_read', 'default')
            hot = self._mirror()
        self.boards = set(first[0])
        rows = first[1]
        retired = first[3]
        self.budgets = {'default': first[2] or {}}
        self.slugs = {'default': 'default'}
        for board in sorted(self.boards - {'default'}):
            result = self._op('boom_read', board)
            if result:
                slug = self.slugs[board] = result[4]
                if slug in self.budgets:   # read already, under its other name
                    continue
                self.slugs[slug] = slug
                rows.extend(result[1])
                self.budgets[slug] = result[2] or {}
                retired.extend(result[3])
        self.boards = {self.slugs.get(board, board) for board in self.boards}
        for of in self._by_event_rows(keys).values():
            rows.extend(of)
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
        left = {k: item for k, item in mirror.items() if k not in self.before}
        found = self._by_event_rows(left)
        for k, item in left.items():
            # A settled notifier can own the row, leaving only the legacy
            # mirror as evidence of the helper's terminal outcome.
            closed = found[k][0][3].get('claim') if k in found else item.get('claim')
            if closed and closed.get('state') == ah.STATE_TERMINAL:
                repair.append({f: v for f, v in closed.items() if f in ah.TERMINAL_FIELDS})
            if k not in found and (item['handbacks'] or item['dead_letters']):
                # Hard deletion cascades to owed_wakes. Preserve the payload
                # without attempting delivery to a former owner.
                self._retire(k, item, data)
        hot, cold = self._partition(data)
        self._append_archive(repair + [row for k, row in cold.items() if k in mirror and mirror[k].get('claim')])
        self._write_mirror(hot)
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
                self._record(self._changes(self._open_events(data)))
            except Exception as exc:
                logger.warning('record_mismatch name=owed_wakes key=%s boomerang: %s', self.profile, exc, exc_info=True)
            self.closing = set()
            return
        changes = self._changes(_by_event(data))
        self._commit(changes, data=data)
        # Only append newly closed rows; a partial snapshot must never compact the archive.
        hot, cold = self._partition(data)
        self._append_archive([row for k, row in cold.items() if k in changes])
        self._write_mirror(hot)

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
            closed = [[task_id, int(event)] for event in event_ids]
            result = self._op('boom_read', board or 'default', closed=closed)   # None: the board is gone
            for event, rows in zip(event_ids, result or ()):
                for _, _, _, detail in rows:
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


class HomeRows(RowState):
    """On the board's home, in a step it runs for a gateway on another computer (``hermes_cli.kanban_board_home``): that
    gateway's rows alone. The files, their import and the process lock are of its computer; this one may run a gateway
    of its own, which holds the lock here. What a step closes, the gateway's next read puts in its archive."""

    def __init__(self, path=None):
        from hermes_cli.kanban_board_home import asker
        from hermes_constants import get_hermes_home
        super().__init__(get_hermes_home() / 'gateway' / ah.STATE_FILENAME)      # a name only: nothing is there for it
        self.asker = asker() or {}
        self.profile = self.asker['profile']

    def _boot(self):
        return self.asker['boot']

    def _own(self):
        first = self._op('boom_read', 'default')
        if first is None or first[2] is None:
            raise RuntimeError(f"the gateway of profile {self.profile} has not put its helpers' claims on the board yet")

    def _mirror(self):
        return {ROWS_MARK: True}

    def _write_mirror(self, hot):
        pass

    def _append_archive(self, records):
        pass
