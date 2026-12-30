"""Reconstruct D1 records without re-running the verbs that produced the history."""
from __future__ import annotations

import sqlite3
from collections import Counter
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

from hermes_cli import kanban_records as rec, kanban_superseded_open
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_cli import kanban_records_close as close, kanban_records_decisions as decisions
from hermes_cli import kanban_records_pr_state as state, kanban_records_prs as prs
from hermes_cli import kanban_records_reviews as reviews, kanban_sign_grants as grants

_TABLES = ('card_prs', 'review_cycles', 'pr_verdicts', 'decisions', 'close_conditions', 'pr_holds', 'pr_links')
_OPEN = "status NOT IN ('done','archived')"


def setup_parser(sub):
    parser = sub.add_parser('rebuild', help='Preview D1 records from runs, events and comments')
    parser.add_argument('--open-cards', action='store_true', help='Exclude done and archived cards')
    parser.add_argument('--apply', action='store_true', help='Commit the records (default: preview only)')
    parser.add_argument('--into', type=Path, help='Replay with original proof on an existing offline copy only')
    parser.set_defaults(records_run=_command)


def _author(c, row):
    from hermes_cli.kanban_identity import is_operator_label

    by = row['author']
    if row.get('grant_id') or grants.parse_granted_author(by):
        for grant in grants.operator_rows_with_live_grants(c, row['task_id']):
            if grant['id'] == row['id']:
                return grant['author'], 'grant', grant['grant_id']
        return by, 'unverified', None
    if row.get('cron_job') or row.get('via_child'):
        return by, 'machine', None
    if row.get('run_id') is not None and row.get('actor_proof') not in ('gateway', 'token'):
        return by, 'worker_run', None
    if by.startswith('unverified:'):
        return by, 'unverified', None
    # A dashboard display name can be identical to an operator label.
    if is_operator_label(by):
        return by, 'operator' if row.get('actor_proof') in ('gateway', 'token') else 'unverified', None
    return by, 'machine', None


def _cycle(c, tid, assignee, created):
    from hermes_cli import kanban_db as kb

    if reviews._open_row(c, tid):
        return
    first = None
    for eid, kind, payload, at in c.execute(
            "SELECT id,kind,payload,created_at FROM task_events WHERE task_id=? AND kind IN "
            "('review_requested','changes_requested','sendback','archived') ORDER BY id", (tid,)):
        if kind != 'review_requested':
            first = None
        elif first is None or (kb._json_dict(payload).get('source') == 'lifecycle_entry_repair'
                               and reviews._entered_again(c, tid, first[0], eid + 1)):
            first = (eid, kb._json_dict(payload).get('implementer'), at)
    event, implementer, at = first or (None, None, created)
    reviewer = kb._latest_review_provenance(c, tid) or assignee
    c.execute('INSERT INTO review_cycles(task_id,implementer,reviewer,opened_at,open_event) VALUES(?,?,?,?,?)',
              (tid, implementer, reviewer, at, event))


def _own(c, only_open):
    from hermes_cli import kanban_db as kb, kanban_open_pr as op

    where = ' AND t.' + _OPEN if only_open else ''
    for run, tid, at, data in c.execute(
            'SELECT r.id,r.task_id,r.started_at,r.metadata FROM task_runs r JOIN tasks t ON t.id=r.task_id '
            'WHERE r.metadata IS NOT NULL' + where + ' ORDER BY r.id'):
        own = kb._json_dict(data).get('own_prs')
        if own:
            for ref in op.split_fleet(op.extract_pr_refs(metadata={'own_prs': own}))[0]:
                yield tid, run, at, prs._key(ref.repo, ref.number)


def _known(c, tid, key):
    row = c.execute('SELECT role,source,ended_at FROM card_prs WHERE task_id=? AND repo=? AND number=? '
                    'ORDER BY ended_at IS NULL DESC,id DESC LIMIT 1', (tid, *key)).fetchone()
    return row and not (row[0] == prs.WORKS_ON and row[1] in ('stamp', 'rebuilt') and row[2] is None
                        and not prs._implementer(c, *key))


def _states(c, only_open):
    from hermes_cli import kanban_open_pr as op

    keys = {key for tid, _, _, key in _own(c, only_open) if not _known(c, tid, key)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(keys, pool.map(lambda key: op.query_pr_state(*key), keys)))


def _owners(c, only_open, states, copy):
    for tid, run, at, key in _own(c, only_open):
        if _known(c, tid, key):
            continue
        if not states.get(key):
            raise ValueError(f'cannot verify merge state of {key[0]}#{key[1]}; retry')
        reason = None
        if states[key]['state'] == 'MERGED':
            reason = 'merged'
        elif f'{key[0]}#{key[1]}' in kanban_superseded_open.superseded_prs(c, tid):
            reason = 'superseded'
        role = prs.WORKS_ON if not reason and prs._implementer(c, *key) else prs.IMPLEMENTS
        values = (role, 'handback' if copy else 'rebuilt', run, at, int(time.time()) if reason else None, reason)
        if not c.execute('UPDATE card_prs SET role=?,source=?,run_id=?,created_at=?,ended_at=?,end_reason=? '
                         'WHERE task_id=? AND repo=? AND number=? AND ended_at IS NULL', (*values, tid, *key)).rowcount:
            c.execute('INSERT INTO card_prs(task_id,repo,number,role,source,run_id,created_at,ended_at,end_reason) '
                      'VALUES(?,?,?,?,?,?,?,?,?)', (tid, *key, *values))


def _last(c, table):
    return c.execute(f'SELECT coalesce(max(id),0) FROM {table}').fetchone()[0]


def _verdicts(c, row, said, copy, opened):
    tid, cid = row['task_id'], row['id']
    if not said:
        return
    existing = Counter(r[0] for r in c.execute(
        'SELECT record FROM pr_verdicts WHERE task_id=? AND comment_id=? AND event_id IS NULL', (tid, cid)))
    missing = []
    holds = said.holds
    if holds and existing['{}']:
        existing['{}'] -= 1
        holds = False
    for posted in said.records:
        if existing[posted.text]:
            existing[posted.text] -= 1
        elif copy or not opened or reviews._verdict(posted.record) != 'approve':
            missing.append(posted)
    said = replace(said, records=missing, holds=holds)
    if not said.records and not said.holds:
        return
    last = _last(c, 'pr_verdicts')
    reviews.record_comment(c, tid, said, cid)
    c.execute('UPDATE pr_verdicts SET created_at=? WHERE id>?', (row['created_at'], last))
    if not copy:
        c.execute("UPDATE pr_verdicts SET proof='rebuilt',head_sha=CASE WHEN verdict!='approve' THEN head_sha END "
                  'WHERE id>?', (last,))


def _comment(c, row, *, copy, opened, local, journal=False, tables=_TABLES):
    tid, cid, body, at = (row[k] for k in ('task_id','id','body','created_at'))
    by, proof, grant = _author(c, row)
    run = row.get('run_id')
    with rec.replay_as(proof, copy=copy):
        if 'card_prs' in tables and 'review_coverage:' in body:
            last = _last(c, 'card_prs')
            prs.record_comment(c, tid, body, run_id=run)
            c.execute('UPDATE card_prs SET source=?,created_at=? WHERE id>?', ('stamp' if copy else 'rebuilt', at, last))
        if 'pr_verdicts' in tables and 'review_cycles' in tables:
            said = reviews.read_comment(by, body, run_id=run, grant_id=grant)
            _verdicts(c, row, said, copy, opened)
        decision = decisions.read_comment(by, body, run_id=run, grant_id=grant) if 'decisions' in tables else None
        if decision and not c.execute('SELECT 1 FROM decisions WHERE task_id=? AND comment_id=?', (tid, cid)).fetchone():
            decisions.record_comment(c, tid, decision if copy else replace(decision, proof='rebuilt'), cid, at)
        gate = close.for_comment(c, tid, by, body, None, grant) if 'close_conditions' in tables else None
        if gate and not journal and not copy and c.execute("SELECT 1 FROM close_conditions WHERE task_id=? AND proof!='rebuilt'",
                                                               (tid,)).fetchone():
            gate = None
        if gate:
            close.commented(c, tid, gate if copy else replace(gate, proof='rebuilt'), cid, at)
        if (journal and 'pr_holds' in tables and 'card_prs' in tables
                and ('review_coverage:' in body or 'merge-hold:' in body.lower())):
            _hold(c, row, by, proof, grant, copy)
        if ('pr_links' in tables and 'card_prs' in tables and proof in ('operator','worker_run')
                and ('lands-after:' in body.lower() or 'stacked-on:' in body.lower())):
            state._comment_links(c, tid, body, by, proof, local=local)


def _hold(c, row, by, proof, grant, copy):
    last = _last(c, 'pr_holds')
    # A journal overlap may restore an old release after a newer live hold.
    newer = c.execute('SELECT lifted_at,lifted_by,lifted_head,lift_reason,id FROM pr_holds '
                      'WHERE task_id=? AND set_at>?', (row['task_id'], row['created_at'])).fetchall()
    state._holds(c, row['task_id'], row['body'], by, proof, grant)
    c.executemany('UPDATE pr_holds SET lifted_at=?,lifted_by=?,lifted_head=?,lift_reason=? WHERE id=?', newer)
    c.execute('UPDATE pr_holds SET set_proof=?,set_at=? WHERE id>?',
              (proof if copy else 'rebuilt', row['created_at'], last))


def _project_holds(c, tid, comments, copy):
    # A4 has no comment_id. Replay its state machine in isolation so an old
    # release cannot lift a newer live hold. Match repeated stamps in order.
    c.execute('SAVEPOINT project_holds')
    c.execute('DELETE FROM pr_holds WHERE task_id=?', (tid,))
    for row in comments:
        _hold(c, row, *_author(c, row), copy)
    rows = c.execute('SELECT * FROM pr_holds WHERE task_id=? ORDER BY id', (tid,)).fetchall()
    c.execute('ROLLBACK TO project_holds')
    c.execute('RELEASE project_holds')
    seen = set()
    for row in rows:
        matches = c.execute('SELECT id,set_proof,lifted_head,lifted_at FROM pr_holds WHERE task_id=? AND repo IS ? '
                            'AND number IS ? AND held_head IS ? AND blocks=? AND cause=? AND reason=? AND set_by=? AND set_at=? '
                            'ORDER BY id', tuple(row[k] for k in ('task_id','repo','number','held_head','blocks',
                                                               'cause','reason','set_by','set_at')))
        old = next((x for x in matches if x[0] not in seen), None)
        if old:
            seen.add(old[0])
            if (old[1] == 'rebuilt' or copy) and row['lifted_at'] and (not old[3] or old[2] != row['lifted_head']):
                c.execute('UPDATE pr_holds SET lifted_at=?,lifted_by=?,lifted_head=?,lift_reason=? WHERE id=?',
                          (row['lifted_at'], row['lifted_by'], row['lifted_head'], row['lift_reason'], old[0]))
        else:
            columns = row.keys()[1:]
            seen.add(c.execute(f"INSERT INTO pr_holds({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
                               tuple(row)[1:]).lastrowid)


def restored(c, cid, *, actor_proof=None):
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables.isdisjoint(_TABLES):
        return  # pre-D1 snapshot
    row = dict(c.execute('SELECT * FROM task_comments WHERE id=?', (cid,)).fetchone())
    if actor_proof in ('token', 'gateway'):
        row['actor_proof'] = actor_proof
    status = c.execute('SELECT status FROM tasks WHERE id=?', (row['task_id'],)).fetchone()[0]
    _comment(c, row, copy=False, opened=status not in ('done','archived'), local=True, journal=True, tables=tables)


def _fill(c, only_open, states, copy, local):
    from hermes_cli import kanban_db as kb

    _owners(c, only_open, states, copy)
    for tid, status, assignee, created in c.execute('SELECT id,status,assignee,created_at FROM tasks' +
                                                   (' WHERE ' + _OPEN if only_open else '')):
        if status == 'review' or (status == 'running' and kb._retry_status_for_run(c, tid) == 'review'):
            _cycle(c, tid, assignee, created)
        holds = []
        for comment in c.execute('SELECT * FROM task_comments WHERE task_id=? ORDER BY id', (tid,)):
            row = dict(comment)
            _comment(c, row, copy=copy, opened=status not in ('done','archived'), local=local)
            if 'review_coverage:' in row['body'] or 'merge-hold:' in row['body'].lower():
                holds.append(row)
        if holds:
            _project_holds(c, tid, holds, copy)


def _counts(c, default=None):
    from hermes_cli import kanban_db as kb

    counts = {table: c.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in _TABLES}
    if default:
        if any(x[1] == 'records_default' for x in c.execute('PRAGMA database_list')):
            counts['pr_links'] = c.execute('SELECT count(*) FROM records_default.pr_links').fetchone()[0]
        else:
            with kb.connect_closing(default, readonly=True) as source:
                counts['pr_links'] = source.execute('SELECT count(*) FROM pr_links').fetchone()[0]
    return counts


@contextmanager
def _target(path, apply):
    from hermes_cli import kanban_db as kb

    if apply:
        # Ordinary connect can migrate tasks/runs. Open the existing board
        # with the store's pin and writer fences, but no schema initialization.
        from hermes_cli import kanban_db_connect as store
        from hermes_cli.kanban_coordinator import refuse_if_away

        kb._assert_live_board_write_allowed(path)
        kb._assert_not_delegated_child_mutation(path)
        kb._refuse_noncanonical_board_path(path)
        refuse_if_away(path)
        with closing(store._sqlite_connect(path)) as c:
            c.row_factory = sqlite3.Row
            yield c
    else:
        with closing(connect_tracked(':memory:', isolation_level=None)) as c:
            c.row_factory = sqlite3.Row
            with kb.connect_closing(path, readonly=True) as source:
                source.backup(c)
            yield c


def _command(args):
    from hermes_cli import kanban_board_select, kanban_db as kb
    from hermes_cli.kanban_db_board_registry import board_db_layout

    try:
        copy = args.into is not None
        if copy:
            path = args.into.expanduser().resolve(strict=True)
            if any(kb._pin_file_agrees(p, path) for _, p in board_db_layout() + rec._layout()):
                raise ValueError('--into requires an offline copy, not a registered or pinned board')
            board = 'copy'
        else:
            board = kanban_board_select.resolve(args)
            path = kb.kanban_db_path(board=board).resolve(strict=True)
        default = None if copy or board == kb.DEFAULT_BOARD else kb._board_db_path_ignoring_pin(kb.DEFAULT_BOARD)
        if default:
            try:
                default.stat()
            except FileNotFoundError:
                default = None  # A4 still refuses to attach a missing DB if a link actually needs writing.
        with _target(path, args.apply) as c:
            if default and not args.apply:
                # A named board's links live on default. Seed only that table
                # in the private preview, including already-existing edges.
                c.execute('DELETE FROM pr_links')
                with kb.connect_closing(default, readonly=True) as source:
                    c.executemany('INSERT INTO pr_links VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                  source.execute('SELECT * FROM pr_links'))
                default = None
            states = _states(c, args.open_cards)  # no network inside a write transaction
            with kb.write_txn(c):
                before = _counts(c, default)
                _fill(c, args.open_cards, states, copy, copy or not args.apply)
                after = _counts(c, default)
        print(f"{board}: {'applied' if args.apply else 'dry run'}")
        if not copy:
            print('Skipping approvals for open cards; rebuilt approvals never permit landing.')
        for table in _TABLES:
            print(f'{table}: {before[table]} -> {after[table]} (+{after[table] - before[table]})')
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'records rebuild: {exc}', file=sys.stderr)
        return 1
