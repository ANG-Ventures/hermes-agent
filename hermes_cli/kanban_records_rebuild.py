"""Reconstruct D1 records without re-running the verbs that produced the history."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, deque
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from hermes_cli import kanban_actors, kanban_db_waits, kanban_records as rec, kanban_superseded_open, record_switch
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_cli import kanban_records_close as close, kanban_records_decisions as decisions
from hermes_cli import kanban_records_pr_state as state, kanban_records_prs as prs
from hermes_cli import kanban_records_reviews as reviews, kanban_records_schema as schema, kanban_sign_grants as grants

_TABLES = ('card_prs', 'pr_authors', 'review_cycles', 'review_steps', 'review_assignments', 'pr_verdicts', 'decisions', 'close_conditions', 'pr_holds', 'pr_links')
# What records.prs, reviews and decisions read. The other tables belong to switches of their own.
_MANDATORY_TABLES = ('card_prs', 'pr_authors', 'review_cycles', 'review_steps', 'review_assignments', 'pr_verdicts', 'decisions')
_OPEN = "t.status NOT IN ('done','archived')"
# Archiving a card that was never done leaves completed_at empty; the status audit has the time.
_CLOSED_AT = ('coalesce(t.completed_at,(SELECT max(a.changed_at) FROM task_status_audit a '
              'WHERE a.task_id=t.id AND a.new_status=t.status))')
_UNNAMED = ("reviews with no known implementer, name one with 'hermes kanban assign <id> <worker>' (in review: "
            '--request-changes "<reason>")')
_RATE = 50.0  # per minute: the fleet's gh shim refuses a caller after 600 requests in 10 minutes
_WORKERS = 4
_BACKOFF_S, _BACKOFF_MAX_S = 5.0, 300.0
_GIVE_UP = 8  # failures in a row; the pauses between them add up to 615 s, longer than the shim's window
_RECHECK_S = 86400  # a PR that was not merged yet can change, so its kept answer counts for a day


def _since(text):
    from hermes_cli.kanban_db_schedule import parse_until_iso

    at = parse_until_iso(text)
    if at is None:
        raise argparse.ArgumentTypeError(f'expected an ISO date such as 2026-12-15, got {text!r}')
    return at


def _rate(text):
    try:
        rate = float(text)
    except ValueError:
        rate = 0.0
    if not 0 < rate < float('inf'):
        raise argparse.ArgumentTypeError(f'expected lookups per minute above 0, got {text!r}')
    return rate


def setup_parser(sub):
    parser = sub.add_parser(
        'rebuild', help='Preview D1 records from runs, events and comments',
        description=f"Rebuild {', '.join(_TABLES)} from runs, events and comments. pr_changes is not written "
                    "here: 'hermes kanban records change-set' writes it, one row per PR head. "
                    "The state of each PR is asked from GitHub first. Answers are kept in "
                    "<board file>.pr-lookups.jsonl, so running the same command again asks only for the "
                    "missing ones. PRs still open are asked once more just before the end. Nothing is written to the board while an answer is missing. "
                    "--apply commits in batches, so other writers wait only a moment; after an interruption "
                    "run the same command again and it writes the rest.")
    cards = parser.add_mutually_exclusive_group()
    cards.add_argument('--open-cards', action='store_true', help='Exclude done and archived cards')
    cards.add_argument('--since', type=_since, metavar='DATE',
                       help='Open cards, plus only the done and archived cards closed on or after DATE (ISO; '
                            'a bare date is local midnight). A card with no recorded close time is left out')
    parser.add_argument('--rate', type=_rate, default=_RATE, metavar='N',
                        help='PR lookups per minute, retries included (default: %(default)g)')
    parser.add_argument('--apply', action='store_true', help='Commit the records (default: preview only)')
    parser.add_argument('--undo', action='store_true',
                        help='Take back what earlier rebuilds wrote to the board; rows written since by live work stay. '
                             'Refused while records.reviews or records.prs is on')
    parser.add_argument('--check', action='store_true',
                        help='Only count what a rebuild would still write, without asking GitHub. Exit 1 while a row of '
                             f"{', '.join(_MANDATORY_TABLES)} is missing or a pr_authors row is out of date, or a card's review, ruling or PR would be lost: until it "
                             'is 0 on every board, records.prs, reviews and decisions may not go to on')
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
    if is_operator_label(by) or kanban_actors.resolve(by).operator and row.get('actor_proof') == 'token':
        return by, 'operator' if row.get('actor_proof') in ('gateway', 'token') else 'unverified', None
    return by, 'machine', None


# What an undo cannot tell from the rows: review_cycles has no proof column, a named board's links are in the default
# board's file, and a rebuild can change an older card_prs row (``was``) into another (``wrote``).
# Beside the tables, like review_assignments: older readers build their objects from SELECT *.
_UNDO_SQL = ('CREATE TABLE IF NOT EXISTS records_rebuilt(tab TEXT NOT NULL, row_id INTEGER NOT NULL, was TEXT, '
             'wrote TEXT, PRIMARY KEY(tab, row_id))')
# A journal restore gives its rows the proof 'rebuilt' too, so the proof alone does not make a row the rebuild's.
_PROOF = {'decisions': 'proof', 'pr_verdicts': 'proof', 'close_conditions': 'proof', 'pr_holds': 'set_proof'}
_BATCH_S, _PAUSE_S = 0.02, 0.01   # one batch holds the write lock this long, then others get a turn


def _batches(c, steps, apply):
    """Run the generator ``steps``, which writes as it goes, and commit between two of its steps when a batch is full.
    Every step must be safe to find done by the next run. A preview has no other writers and takes one lock."""
    from hermes_cli import kanban_db as kb

    more = True
    while more:
        with kb.write_txn(c):
            until = time.monotonic() + _BATCH_S
            while more := next(steps, False) is not False:   # at least one step, however slow the host is
                if apply and time.monotonic() >= until:
                    break
        if apply and more:
            time.sleep(_PAUSE_S)


def _note(c, tab, row_id):
    c.execute('INSERT OR IGNORE INTO records_rebuilt(tab,row_id) VALUES(?,?)', (tab, row_id))


@contextmanager
def _noting(c):
    """Note the ``_PROOF`` rows added inside; the caller's transaction keeps other writers out."""
    last = {t: c.execute(f'SELECT coalesce(max(rowid),0) FROM {t}').fetchone()[0] for t in _PROOF}
    yield
    for table, proof in _PROOF.items():
        c.execute(f"INSERT OR IGNORE INTO records_rebuilt(tab,row_id) SELECT '{table}',rowid FROM {table} "
                  f"WHERE rowid>? AND {proof}='rebuilt'", (last[table],))


def _change(c, was, **new):
    """Change the card_prs row ``was`` and note both states. A row an earlier rebuild inserted has no note."""
    c.execute(f"UPDATE card_prs SET {','.join(f'{k}=?' for k in new)} WHERE id=?", (*new.values(), was['id']))
    wrote = json.dumps({**dict(was), **new})
    if was['source'] == 'rebuilt':
        c.execute("UPDATE records_rebuilt SET wrote=? WHERE tab='card_prs' AND row_id=?", (wrote, was['id']))
    else:
        c.execute("INSERT OR REPLACE INTO records_rebuilt VALUES('card_prs',?,?,?)",
                  (was['id'], json.dumps(dict(was)), wrote))


def _delete(c, table, where):
    """Steps of 500 rows."""
    while c.execute(f'DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} LIMIT 500)').rowcount:
        yield


def _undo_authors(c):
    """Steps. Before the rebuilt rows go: what an earlier rebuild had written can be among the old ones."""
    for run, was, wrote in c.execute("SELECT row_id,was,wrote FROM records_rebuilt WHERE tab='pr_authors'").fetchall():
        old = json.loads(was)   # else an edit has written the run's rows since, or the card is deleted
        if old and _run_authors(c, run) == wrote and c.execute('SELECT 1 FROM tasks WHERE id=?', (old[0]['task_id'],)).fetchone():
            c.execute('DELETE FROM pr_authors WHERE run_id=?', (run,))
            c.executemany(f"INSERT INTO pr_authors({','.join(old[0])}) VALUES({','.join(f':{k}' for k in old[0])})", old)
        yield


def _undo(c, links):
    """Steps, for :func:`_batches`. ``links``: the schema whose ``pr_links`` the board writes to.
    The list of what to undo goes last, so an interrupted undo can run again."""
    noted = "IN (SELECT row_id FROM records_rebuilt WHERE tab='{}')".format
    yield from _delete(c, 'card_prs', f"source='rebuilt' AND id NOT {noted('card_prs')}")
    # Active rows first, those to demote before the others: then none stands in the way of one that gets its PR back.
    for row_id, was, wrote in c.execute(
            'SELECT n.row_id,n.was,n.wrote FROM records_rebuilt n JOIN card_prs p ON p.id=n.row_id '
            "WHERE n.tab='card_prs' ORDER BY p.ended_at IS NOT NULL,json_extract(n.was,'$.role')='implements'").fetchall():
        old, wrote = json.loads(was), json.loads(wrote)
        now = c.execute('SELECT * FROM card_prs WHERE id=?', (row_id,)).fetchone()
        if now is None or any(now[k] != wrote[k] for k in ('source', 'role', 'run_id', 'created_at')):
            continue   # a live correction or hand-back has taken the row over
        end = old
        if any(now[k] != wrote[k] for k in ('ended_at', 'end_reason')) or old['ended_at'] is None and c.execute(
                "SELECT 1 FROM card_prs WHERE id!=? AND ended_at IS NULL AND repo=? AND number=? "
                "AND (task_id=? OR (role='implements' AND ?='implements'))",
                (row_id, old['repo'], old['number'], old['task_id'], old['role'])).fetchone():
            end = now   # live work has ended it, or given the PR to another row
            if now['ended_at'] is None:
                continue
        c.execute('UPDATE card_prs SET role=?,source=?,run_id=?,created_at=?,ended_at=?,end_reason=? WHERE id=?',
                  (*(old[k] for k in ('role', 'source', 'run_id', 'created_at')), end['ended_at'], end['end_reason'], row_id))
        yield
    yield from _undo_authors(c)
    for table in ('pr_authors', 'review_steps'):
        yield from _delete(c, table, "source='rebuilt'")
    yield from _delete(c, f'{links}.pr_links', f"proof IN {state.REBUILT} AND id {noted('pr_links')[:-1]} AND was IS NULL)")
    for row_id, was, wrote in c.execute("SELECT row_id,was,wrote FROM records_rebuilt WHERE tab='pr_links' "
                                        'AND was IS NOT NULL').fetchall():
        old, now = json.loads(was), c.execute(f'SELECT * FROM {links}.pr_links WHERE id=?', (row_id,)).fetchone()
        if now and dict(now) == json.loads(wrote):   # else live work has changed it since, or declared it again
            c.execute(f'UPDATE OR IGNORE {links}.pr_links SET to_head=?,set_by=?,proof=?,ended_at=? WHERE id=?',
                      (*(old[k] for k in ('to_head', 'set_by', 'proof', 'ended_at')), row_id))
        yield
    for table, proof in _PROOF.items():
        yield from _delete(c, table, f"{proof}='rebuilt' AND rowid {noted(table)}")
    # A cycle that live work ended, resumed or posted a verdict in is live history by now, and so is its stamp.
    live = set()
    for row_id, was, wrote in c.execute("SELECT row_id,was,wrote FROM records_rebuilt WHERE tab='review_cycles'").fetchall():
        now = c.execute('SELECT * FROM review_cycles WHERE id=?', (row_id,)).fetchone()
        if now is None:
            continue
        if _used(c, now, was, wrote):
            live.add(row_id)
        elif was:
            old = json.loads(was)
            c.execute('UPDATE review_cycles SET closed_at=?,close_event=?,outcome=?,reviewer=?,implementer=? WHERE id=?',
                      (*(old[k] for k in ('closed_at', 'close_event', 'outcome')),
                       *((old if now[k] == json.loads(wrote)[k] else now)[k] for k in _NAMES), row_id))
            # An interrupted undo runs again, and must not take this for live work.
            c.execute("UPDATE records_rebuilt SET wrote=was WHERE tab='review_cycles' AND row_id=?", (row_id,))
        yield
    for row_id, was, wrote in c.execute("SELECT row_id,was,wrote FROM records_rebuilt WHERE tab='review_assignments'").fetchall():
        stamp = json.loads(wrote)
        if _stamp(c, stamp['task_id']) == wrote and stamp['cycle_id'] not in live:   # else the card was assigned since
            if was:
                c.execute('UPDATE review_assignments SET cycle_id=:cycle_id,event_id=:event_id,in_review=:in_review '
                          'WHERE task_id=:task_id', json.loads(was))
            else:
                c.execute('DELETE FROM review_assignments WHERE rowid=?', (row_id,))
        yield
    kept = 0
    for (row_id,) in c.execute("SELECT row_id FROM records_rebuilt WHERE tab='review_cycles' AND was IS NULL").fetchall():
        if row_id not in live and not c.execute('SELECT 1 FROM review_assignments WHERE cycle_id=?', (row_id,)).fetchone():
            c.execute('DELETE FROM review_cycles WHERE id=?', (row_id,))
        else:
            kept += 1
    if kept:
        print(f'{kept} review cycles stay: live work has used them since')
    c.execute('DELETE FROM records_rebuilt')


def _stamp(c, tid):
    row = c.execute('SELECT * FROM review_assignments WHERE task_id=?', (tid,)).fetchone()
    return row and json.dumps(dict(row))


def _end(cycle):
    """How a cycle stands: its row, or the note of one. A note with no text is an older rebuild's: it wrote an open row."""
    if cycle is None:
        return None, None
    row = json.loads(cycle) if isinstance(cycle, str) else cycle
    return row['closed_at'], row['close_event']


def _used(c, cycle, was, wrote):
    """Live work has ended or resumed the cycle since the rebuild that left the note, or posted a verdict in one that
    this rebuild wrote or reopened. An older rebuild's note does not say which verdicts came later: none count."""
    return _end(cycle) != _end(wrote) or (not was or _end(was)[0] is not None and _end(wrote)[0] is None) and c.execute(
        "SELECT 1 FROM pr_verdicts WHERE cycle_id=? AND id>? AND id NOT IN (SELECT row_id FROM records_rebuilt "
        "WHERE tab='pr_verdicts')", (cycle['id'], json.loads(wrote or '{}').get('verdicts', None if was else 0))).fetchone() is not None


_NAMES = ('reviewer', 'implementer')


def _cycle_note(c, row_id):
    return c.execute("SELECT was,wrote FROM records_rebuilt WHERE tab='review_cycles' AND row_id=?", (row_id,)).fetchone()


def _note_cycle(c, tid, had):
    """Note what this rebuild did to the card's last cycle, which was ``had`` before. Where nothing live came between
    this rebuild and an earlier one, an undo goes back to before both: the end and each name on their own."""
    from hermes_cli import kanban_db as kb

    now = kb._last_cycle(c, tid)
    if now is None or had and tuple(now) == tuple(had):
        return
    was = dict(had) if had and had['id'] == now['id'] else None
    noted = _cycle_note(c, now['id'])
    if was and noted:
        first = json.loads(noted[0] or 'null')
        ended = _used(c, had, *noted)
        renamed = [k for k in _NAMES if json.loads(noted[1] or '{}').get(k, had[k]) != had[k]]
        if first is None:   # the earlier rebuild wrote the row: it goes, unless live work has used it
            was = was if ended or renamed else None
        else:
            was.update({k: first[k] for k in ((() if ended else ('closed_at', 'close_event', 'outcome'))
                                              + tuple(k for k in _NAMES if k not in renamed))})
    wrote = {**dict(now), 'verdicts': _last(c, 'pr_verdicts')}
    c.execute("INSERT OR REPLACE INTO records_rebuilt VALUES('review_cycles',?,?,?)",
              (now['id'], was and json.dumps(was), json.dumps(wrote)))


def _named_outside(c, tid, before=sys.maxsize, waits=reviews.WAITS):
    """``(named, back, ended)`` of the card's newest hand-over before the event ``before``. ``named``: the assignments made
    while the review waited (:func:`kanban_records_reviews.named_outside`), newest first. ``back``: the review has gone on
    since. ``ended``: an older hand-over in review is there to go by; ``(who,)`` got the card by it. ``waits``: the
    statuses that count as waiting."""
    from hermes_cli import kanban_db as kb

    named, back, reopened = [], False, False
    for event, kind, payload in c.execute(f"SELECT id,kind,payload {reviews._EVENTS} ('assigned','review_requested','reopened') "
                                          'AND id<? ORDER BY id DESC', (tid, before)):
        said = kb._json_dict(payload)
        if kind == 'reopened':
            if said.get('to_status') == 'review' and said.get('assignee'):   # it named the reviewer itself
                return named, back, (said['assignee'],)
            reopened = said.get('to_status') == 'review'
        elif kind == 'review_requested':
            # The wake of a review assigns nobody. The trigger or a reopen writes it; any other hand-off is a real one, also
            # when the block between it and an unblock is pruned. Only a reopen writes ``provenance``, and other events of
            # its own can come before ``reopened``.
            if named or not (reopened and 'provenance' in said or said.get('source') == 'lifecycle_entry_repair'
                             and reviews.brought_back(c, tid, event)):
                return named, back, (said.get('reviewer') or said.get('implementer'),)
            back, reopened = True, False
        else:
            if not reviews.named_outside(c, tid, event, payload, waits):
                return named, back, (said.get('assignee'),)
            named.append(said)
    return named, back, None


def _handed(c, tid, recorded=None, mine=False, over=None):
    """``(reviewer, in_review)`` of the card's newest hand-over. ``recorded``: the reviewer the records name, who stands
    when nothing older than an assignment made outside review is left: it may have replaced another builder. ``mine``: an
    earlier rebuild wrote the card's stamp, so it is no evidence as long as the events still tell: they do not when that
    hand-over gave the card to another than who has it, for then the assignment the stamp was read from is gone. ``over``:
    the event that ended the review that is asked about. What came after it, and who was named while the card was ready,
    is not about that review."""
    from hermes_cli import kanban_db as kb

    named, back, ended = _named_outside(c, tid) if over is None else _named_outside(c, tid, over, (*reviews.WAITS, 'ready'))
    if named:
        if recorded and not back and not ended:
            return recorded, False
        return (not back and named[-1].get('from')) or kb._event_reviewer(c, tid), False
    holder = c.execute('SELECT assignee FROM tasks WHERE id=?', (tid,)).fetchone()[0]
    known = None if mine and ended == (holder,) else reviews.assignment_stamp(c, tid)
    return kb._event_reviewer(c, tid), kb._review_cycle_scan(c, tid)[1] if known is None else bool(known)


def _reopened_with(c, tid, opened):
    """The builder an operator had named while the review waited, when the card was reopened to review after the event
    ``opened``: the one who built what is reviewed since."""
    from hermes_cli import kanban_db as kb

    for event, payload in c.execute(f"SELECT id,payload {reviews._EVENTS} ('reopened') AND id>? ORDER BY id DESC",
                                    (tid, opened)).fetchall():
        if kb._json_dict(payload).get('to_status') != 'review':
            continue
        own = c.execute(f"SELECT id,payload {reviews._EVENTS} ('review_requested') AND id<? ORDER BY id DESC LIMIT 1",
                        (tid, event)).fetchone()   # the reopen's own hand-off is no hand-over before it
        named = _named_outside(c, tid, own[0] if own and 'provenance' in kb._json_dict(own[1]) else event)[0]
        if named and reviews.is_builder(named[0].get('assignee')):
            return named[0]['assignee']
    return None


def _built_again(c, tid, first, said):
    """The hand-off ``said`` came from a builder, after the review that event ``first`` opened had let the card go. The
    event that ended that review may be pruned; the status moves still tell."""
    from hermes_cli import kanban_db as kb

    left = said.get('review_exit_id') or 0
    if left <= (kb._json_dict(c.execute('SELECT payload FROM task_events WHERE id=?', (first,)).fetchone()[0]).get('review_exit_id') or 0):
        return False   # handed over inside the review
    came = c.execute("SELECT old_status,old_run_id FROM task_status_audit WHERE task_id=? AND new_status='review' AND "
                     "old_status!='review' AND id>? ORDER BY id LIMIT 1", (tid, left)).fetchone()
    return came is not None and (came[0] == 'ready' or came[0] == 'running' and not reviews.review_run(c, tid, came[1]))


def _openings(c, tid):
    """``(open, ended)``: the hand-off that opened the review the card is in, and the one that opened its newest ended
    review, each ``(event, implementer, time)`` or None."""
    from hermes_cli import kanban_db as kb

    first = done = past = None
    for eid, kind, payload, at in c.execute(
            "SELECT id,kind,payload,created_at FROM task_events WHERE task_id=? AND kind IN ('review_requested',"
            "'changes_requested','sendback','completed','archived','triage_resolved','reopened') ORDER BY id", (tid,)):
        said = kb._json_dict(payload)
        if kind == 'reopened' and said.get('to_status') == 'review':   # goes on with the review the completion ended
            first, done = done or first, None
        elif kind == 'triage_resolved' and said.get('to') == 'todo':   # the review goes on
            continue
        elif kind != 'review_requested':
            past = first or past
            first, done = None, first if kind == 'completed' or (kind, said.get('to')) == ('triage_resolved', 'done') else None
        elif first is None or (reviews._entered_again(c, tid, first[0], eid + 1)
                               if said.get('source') == 'lifecycle_entry_repair' else _built_again(c, tid, first[0], said)):
            past = first or past
            name = said.get('implementer')
            # The board's own repair writes a placeholder when it knows no builder.
            if said.get('source') in ('lifecycle_entry_repair', 'lifecycle_repair') and not reviews.is_builder(name):
                name = None
            first = (eid, name, at)
    return first, past


def _past(c, tid):
    """Seed the card's newest review although it has ended: the next hand-off goes to its reviewer, a late send-back to
    its implementer. Older ones answer no question."""
    from hermes_cli import kanban_db as kb

    asked, last = reviews._newest(c, tid, 'review_requested'), kb._last_cycle(c, tid)
    if asked is None or last and max(last['open_event'] or 0, last['close_event'] or 0) >= asked:
        return
    first, past = _openings(c, tid)
    event, implementer, at = first or past
    outcome, end = reviews._ended_by_event(c, tid, event, sys.maxsize) or (reviews.WITHDRAWN, asked)
    reviewer = _handed(c, tid, over=end if end > asked else sys.maxsize)[0]
    implementer = _reopened_with(c, tid, event) or implementer
    row = c.execute('INSERT INTO review_cycles(task_id,implementer,reviewer,opened_at,open_event,closed_at,close_event,outcome) '
                    'VALUES(?,?,?,?,?,(SELECT created_at FROM task_events WHERE id=?),?,?)',
                    (tid, implementer, reviewer or None, at, event, end, end, outcome)).lastrowid
    if kb._cycle_resume(c, tid) == 'review':   # the events say that the card does not wait to go back to it
        c.execute('DELETE FROM review_cycles WHERE id=?', (row,))


def _name_builder(c, tid):
    """A writer that did not know the review it went on with left its cycle without a builder; the hand-off names him. It
    must be of the same review: nothing ended that one before the event the cycle has. With no event, nothing ties them."""
    from hermes_cli import kanban_db as kb

    last = kb._last_cycle(c, tid)
    if last is None or last['implementer'] or last['open_event'] is None:
        return
    for opening in _openings(c, tid):   # the newest first
        if (opening and opening[0] <= last['open_event'] and not reviews._ended_by_event(c, tid, opening[0], last['open_event'])
                and not reviews._entered_again(c, tid, opening[0], last['open_event'] + 1)):
            c.execute('UPDATE review_cycles SET implementer=? WHERE id=?', (opening[1], last['id']))
            return


def _put_stamp(c, tid, status, event, in_review, had):
    """Write the card's stamp and note it. ``had``: its last cycle before this rebuild."""
    was = _stamp(c, tid)
    reviews._assignment(c, tid, reviews._Seen(event, 0, status), in_review)
    noted = had and _cycle_note(c, had['id'])   # an undo leaves the stamp live work has used, as it leaves the cycle
    c.execute("INSERT INTO records_rebuilt SELECT 'review_assignments',rowid,?,? FROM review_assignments WHERE task_id=? "
              'ON CONFLICT DO UPDATE SET was=CASE WHEN wrote=excluded.was AND NOT ? THEN was ELSE excluded.was END,wrote=excluded.wrote',
              (was, _stamp(c, tid), tid, bool(noted and _used(c, had, *noted))))


def _stamp_ended(c, tid, status, had):
    """A card can keep the reviewer of its ended review: only the stamp tells a late send-back that he was not chosen to
    go on with the work."""
    from hermes_cli import kanban_db as kb

    last, given = kb._last_cycle(c, tid), reviews._newest(c, tid, 'assigned', 'review_requested') or 0
    if (last is None or last['closed_at'] is None or given < (last['open_event'] or 0)
            or reviews.assignment_stamp(c, tid) is not None):
        return
    chosen = _named_outside(c, tid, waits=(*reviews.WAITS, 'ready'))[0]
    _put_stamp(c, tid, status, given, not chosen and kb._review_cycle_scan(c, tid)[1], had)


def _cycle(c, tid, assignee, created):
    from hermes_cli import kanban_db as kb

    if reviews._open_row(c, tid):
        return
    # Dated from before its entry, the next rebuild would take that entry for the end of the review.
    entered = c.execute("SELECT max(changed_at) FROM task_status_audit WHERE task_id=? AND new_status='review' AND "
                        "old_status!='review'", (tid,)).fetchone()[0]
    event, implementer, at = _openings(c, tid)[0] or (None, None, entered or created)
    reviewer = _handed(c, tid)[0] or assignee
    last = kb._last_cycle(c, tid)
    if last and event and last['open_event'] == event and last['outcome'] == reviews.WITHDRAWN:
        reviews._reopen(c, last['id'], reviewer)   # it was parked, and came back while nothing was recorded
        return
    c.execute('INSERT INTO review_cycles(task_id,implementer,reviewer,opened_at,open_event) VALUES(?,?,?,?,?)',
              (tid, implementer, reviewer, at, event))


def _send_backs(c, tid, status, copy):
    """The verdicts of the send-backs that no writer recorded. A producer's names its PR, so each one counts, also one
    that met no review. A reviewer's may name none, and the card's PR of today need not be the one he read: only that of
    the review :func:`_past` seeded. The older ones have their comment (:func:`_verdicts`)."""
    for event, at, cycle, opened in c.execute(
            "SELECT e.id,e.created_at,r.id,r.open_event FROM task_events e LEFT JOIN review_cycles r ON r.task_id=e.task_id "
            "AND r.close_event=e.id AND r.outcome=? WHERE e.task_id=? AND (+e.kind='sendback' OR "
            "+e.kind='changes_requested' AND r.id IS NOT NULL) AND NOT EXISTS (SELECT 1 FROM pr_verdicts v WHERE "
            'v.task_id=e.task_id AND v.event_id=e.id) ORDER BY e.id', (reviews.CHANGES_REQUESTED, tid)).fetchall():
        row = reviews._conclude(c, tid, cycle, event if opened is None else opened, reviews.CHANGES_REQUESTED,
                                reviews._Seen(event, 0, status), None)
        c.execute('UPDATE pr_verdicts SET created_at=?,proof=CASE WHEN ? THEN proof ELSE ? END WHERE id=?',
                  (at, copy, 'rebuilt', row))


def _cycle_at(c, tid, cid, at):
    """The cycle that was open when comment ``cid`` was posted, or None when neither events nor times show one."""
    cycles = c.execute('SELECT id,open_event,opened_at,close_event,closed_at FROM review_cycles WHERE task_id=? '
                       'ORDER BY id DESC', (tid,)).fetchall()
    # ``+kind``: by the index on kind SQLite reads every comment event of the board.
    row = cycles and c.execute("SELECT id FROM task_events WHERE task_id=? AND +kind='commented' AND json_valid(payload) "
                               "AND json_extract(payload,'$.comment_id')=?", (tid, cid)).fetchone()
    for cycle, opened, opened_at, closed, closed_at in cycles:
        if row and opened is not None and (closed_at is None or closed is not None):
            inside = opened < row[0] and (closed_at is None or row[0] < closed)
        else:   # an equal second does not say which came first
            inside = opened_at < at and (closed_at is None or at < closed_at)
        if inside:
            return cycle
    return None


def _review_block(c, tid):
    """An event of an older stall escalation or typed breaker block names no phase to go back to. The run it ended, or
    the card's last status move, tells whether it stopped a review: 'seed', 'lost' (an unblock brings it back),
    'gone' (too little is left to seed from) or None."""
    from hermes_cli import kanban_db as kb

    event = reviews._newest(c, tid, *reviews.BLOCKS, 'gave_up', 'scheduled', 'unblocked', 'changes_requested',
                            'sendback', 'completed', 'reopened')
    row = c.execute("SELECT payload,run_id FROM task_events WHERE id=? AND kind='blocked'", (event,)).fetchone()
    if row is None:   # its event was pruned
        if not reviews._was_review(c, tid, "new_status='blocked' AND old_status!='blocked' AND id<=?", sys.maxsize):
            return None
        # With records.waits on, a wait row that is left brings the review back by itself.
        return 'lost' if kanban_db_waits.pruned_resume(c, tid) == 'review' else 'gone'
    if not kb._json_dict(row[0]).keys().isdisjoint(kb.RESUME_PHASE_KEYS):
        return None
    was = (reviews.review_run(c, tid, row[1])
            or reviews._was_review(c, tid, "old_status NOT IN ('blocked','scheduled','todo','triage') AND id<=?", sys.maxsize))
    return 'seed' if was else None


def _review(c, tid, status, assignee, created):
    """Seed the review the card is in, or waits to go back to, and say what the records still cannot tell about it."""
    from hermes_cli import kanban_db as kb

    parked, recorded, had = status in reviews.WAITS, False, kb._last_cycle(c, tid)
    if not (status == 'review' or status == 'running' and reviews.review_run(c, tid, kb._current_run_id(c, tid))
            or parked and kb._event_resume(c, tid) == 'review'):
        block = _review_block(c, tid) if status == 'blocked' else None
        if block is None:
            _past(c, tid)
            _name_builder(c, tid)
            _stamp_ended(c, tid, status, had)
            last = kb._last_cycle(c, tid)
            if (last and last['closed_at'] is not None and not last['implementer'] and status in ('ready', 'todo')
                    and assignee == last['reviewer'] and reviews.assignment_stamp(c, tid)):
                return 'unnamed'   # a late send-back has nobody to go to
        # The records know the review, and go on with it once the switch is on. Only its stamp can be out of date.
        recorded = block in ('gone', 'lost') and kb._cycle_resume(c, tid) == 'review'
        if block != 'seed' and not recorded:
            return block
    if not recorded and (not parked or not (reviews._open_row(c, tid) or reviews._parked(c, tid, reviews._seen(c, tid)))):
        _cycle(c, tid, assignee, created)
        row = reviews._open_row(c, tid)
        assert row is not None
        if status in ('blocked', 'triage') or parked and reviews._blocked(c, tid, row[1] or 0, sys.maxsize):
            # A block withdraws the cycle; reviews._parked finds it again as long as nothing else has happened since.
            event = reviews._newest(c, tid, 'gave_up', *reviews.BLOCKS, 'review_requested', 'completed')
            c.execute('UPDATE review_cycles SET outcome=?,close_event=?,'
                      'closed_at=coalesce((SELECT created_at FROM task_events WHERE id=?),opened_at) WHERE id=?',
                      (reviews.WITHDRAWN, event or 0, event, row[0]))
            if kb._cycle_resume(c, tid) != 'review':   # the status move that took it out of review is gone
                if not had or had[0] != row[0]:
                    c.execute('DELETE FROM review_cycles WHERE id=?', (row[0],))
                return 'lost'
    _name_builder(c, tid)
    last = kb._last_cycle(c, tid)
    if last['open_event'] and (builder := _reopened_with(c, tid, last['open_event'])):
        c.execute('UPDATE review_cycles SET implementer=? WHERE id=?', (builder, last['id']))
    given = reviews._newest(c, tid, 'assigned', 'review_requested') or 0
    fresh = c.execute('SELECT in_review FROM review_assignments WHERE task_id=? AND event_id>=? AND cycle_id=?',
                      (tid, given, last['id'])).fetchone()
    was = _stamp(c, tid)
    # An earlier rebuild's stamp that live work has not moved since is no more right than that rebuild was.
    mine = was and c.execute("SELECT 1 FROM records_rebuilt WHERE tab='review_assignments' AND wrote=? AND row_id="
                             '(SELECT rowid FROM review_assignments WHERE task_id=?)', (was, tid)).fetchone()
    same = had and had[0] == last['id']
    reviewer, in_review = _handed(c, tid, had['reviewer'] if same else None, bool(mine)) if mine or not fresh else (None, None)
    if not fresh or mine and in_review != bool(fresh[0]):
        _put_stamp(c, tid, status, given, in_review, had)
        # A new row has its reviewer. An older one follows the hand-over the stamp is about.
        if same and reviewer:
            c.execute('UPDATE review_cycles SET reviewer=? WHERE id=?', (reviewer, had[0]))
    return None if kb._row_get(kb._last_cycle(c, tid), 'implementer') else 'unnamed'


def _scope(args):
    """The SQL condition on tasks ``t`` that selects the cards to rebuild."""
    if args.open_cards:
        return _OPEN
    return '1' if args.since is None else f'({_OPEN} OR {_CLOSED_AT}>={args.since})'


def _own(c, scope, args=()):
    from hermes_cli import kanban_db as kb, kanban_open_pr as op

    for run, tid, at, outcome, data in c.execute(
            'SELECT r.id,r.task_id,r.started_at,r.outcome,r.metadata FROM task_runs r JOIN tasks t ON t.id=r.task_id '
            f'WHERE r.metadata IS NOT NULL AND {scope} ORDER BY r.id', args):
        said = kb._json_dict(data)
        # As the live writer reads a hand-back: a run older than ``own_prs`` names its PR in pr_url, pr_urls or pr, and
        # ``--survivor-pr`` names the PR that holds the card's work. In a card closed as superseded it is another's.
        kept = said.get('survivor') if not said.get('superseded_by') else None
        kept = [ref.get('pr') for group in ('refs', 'claims') for ref in kept.get(group) or ()
                if isinstance(ref, dict) and not ref.get('supersedes')] if isinstance(kept, dict) else []
        # A run killed after its push: ``handback_pr`` is what the dispatcher found on the card's branch.
        for ref in op.extract_pr_refs(said.get('handback_pr') if outcome == 'timed_out' else None, *op.own_pr_slugs(
                {'own_prs': said['own_prs']} if 'own_prs' in said else said, survivor_pr=kept)):
            yield tid, run, at, prs._key(ref.repo, ref.number)


def _claimed(c, card, key):
    """``(earliest, latest)`` the card can first have handed the PR back, each ``(time, event)``, or None when no run names
    it. A run has the order of its hand-back's event, not that of its id: that one dates from the claim. An edit of the
    finished run may be what named the PR, or may have named it once more: the span holds both, unless the rows written
    at the hand-back tell."""
    spans = []
    for _, run, _, pr in _own(c, 't.id=?', (card,)):
        if pr != key:
            continue
        started, at, event = c.execute(
            "SELECT started_at,coalesce(ended_at,started_at),(SELECT min(id) FROM task_events WHERE task_id=r.task_id AND "
            "run_id=r.id AND +kind IN ('completed','review_requested')) FROM task_runs r WHERE id=?", (run,)).fetchone()
        first, last = (at, event or 0), (at, event or sys.maxsize)
        edits = [tuple(r) for r in c.execute(
            "SELECT created_at,id FROM task_events WHERE task_id=? AND run_id=? AND +kind='edited' AND json_valid(payload) "
            "AND instr(json_extract(payload,'$.fields'),'\"metadata\"') ORDER BY id", (card, run))]
        if edits:
            # A row of an offline copy's rebuild has the time its run started.
            live = {tuple(r) for r in c.execute(
                "SELECT repo,number FROM card_prs WHERE task_id=? AND run_id=? AND source='handback' AND created_at>=? "
                'AND created_at>? AND created_at<?', (card, run, at, started, edits[0][0]))}
            if key not in live:
                first, last = edits[0] if live else first, max(last, edits[-1])
        spans.append((first, last))
    return (min(first for first, _ in spans), min(last for _, last in spans)) if spans else None


def _first(c, tid, holder, key):
    """The card handed the PR back before the card ``holder`` that implements it: its writer recorded nothing then, and the
    later card's did. None when nothing tells who was first. A correction by hand stands, also one that confirmed the
    holder: then only its event tells."""
    source, created = c.execute('SELECT source,created_at FROM card_prs WHERE task_id=? AND repo=? AND number=? '
                                'AND ended_at IS NULL', (holder, *key)).fetchone()
    said = c.execute("SELECT json_extract(payload,'$.role') FROM task_events WHERE task_id=? AND +kind='card_pr_linked' AND "
                     "json_valid(payload) AND json_extract(payload,'$.pr')=? ORDER BY id DESC LIMIT 1",
                     (holder, f'{key[0]}#{key[1]}')).fetchone()
    mine = _claimed(c, tid, key)
    if source == 'verb' or said and said[0] == prs.IMPLEMENTS or mine is None:
        return False
    theirs, row = _claimed(c, holder, key), ((created, 0), (created, sys.maxsize))
    if theirs is None:   # the run is gone
        theirs = row
    elif source == 'opened':   # its branch claimed the PR
        theirs = min(theirs[0], row[0]), min(theirs[1], row[1])
    return True if mine[1] < theirs[0] else False if theirs[1] < mine[0] else None


def _unsettled(c, scope):
    """``(PR, its card, the other)`` where another card may have handed the PR back first and nothing tells."""
    found = set()
    for tid, _, _, key in _own(c, scope):
        role, source = prs._open_row(c, tid, *key)
        holder = role == prs.WORKS_ON and source != 'verb' and prs._implementer(c, *key)
        if holder and _first(c, tid, holder, key) is None:
            found.add((f'{key[0]}#{key[1]}', holder, tid))
    return sorted(found)


def _known(c, tid, key, *, sure=False):
    """The card's row for the PR needs no rebuild. ``sure``: nor will it when another card's row has ended meanwhile."""
    row = c.execute('SELECT role,source,ended_at,end_reason FROM card_prs WHERE task_id=? AND repo=? AND number=? '
                    'ORDER BY ended_at IS NULL DESC,id DESC LIMIT 1', (tid, *key)).fetchone()
    if row and row[3] == 'superseded':
        # A later park can route the card back onto the PR, reopened: the ended row stays, and it needs an active one.
        successors = {}
        kanban_superseded_open.superseded_prs(c, tid, successors=successors)
        if f'{key[0]}#{key[1]}' in successors:
            return None
    if not row or row[0] != prs.WORKS_ON or row[1] == 'verb' or row[2] is not None:
        return row
    holder = prs._implementer(c, *key)
    return not (row[1] in ('stamp', 'rebuilt') and (sure or not holder) or holder and _first(c, tid, holder, key))


def _answers(path):
    """The usable answers earlier runs kept. A line cut off by a kill is skipped, so that PR is asked again, and so is
    a merged one without its time, from an older build."""
    kept = {}
    try:
        lines = path.read_text(encoding='utf-8-sig', errors='replace').splitlines()
    except FileNotFoundError:
        return kept
    for line in lines:
        try:
            row = json.loads(line)
            if row.get('merged_at') if row['state'] == 'MERGED' else row['at'] > time.time() - _RECHECK_S:
                kept[row['repo'], row['number']] = {'state': row['state'], 'merged_at': row.get('merged_at')}
        except (ValueError, KeyError, TypeError):
            continue
    return kept


def _ask(todo, rate, keep):
    """Ask GitHub for each PR in ``todo`` at ``rate`` per minute and yield ``(key, answered)`` per request.

    A failed lookup pauses every lookup, longer for each failure in a row, and goes to the back of the queue.
    After ``_GIVE_UP`` failures in a row the rest is left for the next run.
    """
    from hermes_cli import kanban_open_pr as op

    running, streak, paused_at, next_at = {}, 0, 0.0, 0.0
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        while todo or running:
            due = next_at - time.monotonic()
            free = todo and len(running) < _WORKERS
            if free and due <= 0:
                key = todo.popleft()
                started = time.monotonic()
                next_at = started + 60 / rate
                running[pool.submit(op.query_pr_state, *key)] = key, started
                continue
            if not running:
                time.sleep(due)
                continue
            for future in wait(running, timeout=due if free else None, return_when=FIRST_COMPLETED).done:
                key, started = running.pop(future)
                answer = future.result()
                if answer:
                    streak = 0
                    keep(key, answer)
                else:
                    todo.append(key)
                    if started >= paused_at:  # lookups already under way when a pause began count once
                        paused_at = time.monotonic()
                        pause = min(_BACKOFF_S * 2 ** streak, _BACKOFF_MAX_S)
                        next_at = max(next_at, paused_at + pause)
                        streak += 1
                        if streak < _GIVE_UP:
                            print(f'no answer for {key[0]}#{key[1]}; next lookup in {pause:g} s', file=sys.stderr)
                yield key, bool(answer)
            if streak >= _GIVE_UP:
                todo.clear()


def _to_ask(c, scope):
    """The PRs without a usable row, and the recorded ones of a card with a link line: which of them had merged when it
    was written says whose wait it is."""
    line = "(instr(lower(m.body),'lands-after:') OR instr(lower(m.body),'stacked-on:'))"   # also in prose or a fence
    said = {tid for tid, body in c.execute(f'SELECT m.task_id,m.body FROM task_comments m JOIN tasks t ON t.id=m.task_id '
                                           f'WHERE {scope} AND {line}') if any(state._markers(body, 'lands-after', 'stacked-on'))}
    return {key for tid, _, _, key in _own(c, scope) if not _known(c, tid, key, sure=True)} | {
        tuple(row) for tid in said for row in c.execute(
            "SELECT repo,number FROM card_prs WHERE role='implements' AND task_id=?", (tid,))}


def _merged_at(answer):
    at = answer['state'] == 'MERGED' and answer.get('merged_at')
    return int(datetime.fromisoformat(at).timestamp()) if at else None


def _states(c, scope, path, rate):
    keys = _to_ask(c, scope)
    kept = _answers(path)
    states = {key: kept[key] for key in keys if key in kept}
    reused, begun = len(states), time.monotonic()
    requests, failed = Counter(), set()
    refreshed = False
    if keys == states.keys() and not any(state['state'] == 'OPEN' for state in states.values()):
        print(f'lookups: asked 0, reused {reused}, failed 0')
        return states
    with path.open('a+b') as file:
        if file.tell():
            file.seek(-1, 2)
            if file.read(1) != b'\n':
                file.write(b'\n')

        def keep(key, answer):
            states[key] = answer
            row = dict(repo=key[0], number=key[1], state=answer['state'], merged_at=answer.get('merged_at'),
                       at=int(time.time()))
            file.write(json.dumps(row).encode() + b'\n')
            file.flush()

        try:
            while True:
                for key, answered in _ask(deque(sorted(keys - states.keys())), rate, keep):
                    requests[key] += 1
                    (failed.discard if answered else failed.add)(key)
                    if answered and len(states) % 100 == 0:
                        print(f'{len(states)} of {len(keys)} PRs answered', file=sys.stderr)
                if keys != states.keys():
                    break
                # The lookups can take hours. Nothing ends a row when its PR merges later, so ask once more about
                # the PRs that were open, and about any handed back meanwhile.
                keys |= _to_ask(c, scope)
                if not refreshed:
                    states = {key: state for key, state in states.items() if state['state'] != 'OPEN'}
                    refreshed = True
                elif keys == states.keys():
                    break
        finally:
            left = len(keys) - len(states) - len(failed)
            print(f'lookups: asked {len(requests)}, reused {reused}, failed {len(failed)}, not reached {left} '
                  f'({requests.total()} requests, {time.monotonic() - begun:.0f} s)')
    missing = sorted(keys - states.keys())
    if missing:
        names = ', '.join(f'{repo}#{number}' for repo, number in missing[:5])
        raise ValueError(f'no answer from GitHub for {len(missing)} PRs ({names}{", ..." if missing[5:] else ""}); '
                         f'no records written. The answers so far are in {path}: run the same command again to '
                         'ask only for the missing ones')
    return states


def _parked(c, tid):
    """When a park of the card replaced each PR. A link set by hand after the park stands."""
    from hermes_cli import kanban_db as kb

    parked = {}
    for kind, payload, at in c.execute("SELECT kind,payload,created_at FROM task_events WHERE task_id=? AND kind IN "
                                       "('routed_pr_superseded','card_pr_linked') ORDER BY id", (tid,)):
        said = kb._json_dict(payload)
        if kind == 'card_pr_linked':
            parked.pop(said.get('pr'), None)
        else:
            parked.update((str(t.get('closed')).lower(), at) for t in said.get('targets') or () if isinstance(t, dict))
    return parked


def _supersede(c, tid):
    """End the rows of PRs a park of the card replaced. Its event tells when: a correction can change a row that is
    older than the park."""
    closed, parked = kanban_superseded_open.superseded_prs(c, tid), _parked(c, tid)
    for row in c.execute('SELECT * FROM card_prs WHERE task_id=? AND ended_at IS NULL', (tid,)).fetchall():
        pr = f"{row['repo']}#{row['number']}"
        if pr in closed and pr in parked:
            _change(c, row, ended_at=parked[pr], end_reason='superseded')


def _owner(c, states, copy, scope, item):
    tid, run, at, key = item
    if not _known(c, tid, key):
        if not states.get(key):
            raise ValueError(f'cannot verify merge state of {key[0]}#{key[1]}; retry')
        reason, ended = None, int(time.time())
        if states[key]['state'] == 'MERGED':
            reason = 'merged'
            ended = _merged_at(states[key]) or ended   # a comment read again asks which PRs the card had then
        elif f'{key[0]}#{key[1]}' in kanban_superseded_open.superseded_prs(c, tid):
            reason = 'superseded'
            ended = _parked(c, tid).get(f'{key[0]}#{key[1]}', ended)
        holder = None if reason else prs._implementer(c, *key)
        if holder and _first(c, tid, holder, key):
            if not c.execute(f'SELECT 1 FROM tasks t WHERE t.id=? AND {scope}', (holder,)).fetchone():
                # Only a rebuild that also covers the holder may take the PR from it.
                if prs._open_row(c, tid, *key)[0]:
                    return
            else:
                _change(c, c.execute("SELECT * FROM card_prs WHERE task_id=? AND repo=? AND number=? AND ended_at IS NULL",
                                     (holder, *key)).fetchone(), role=prs.WORKS_ON)
                holder = None
        role = prs.WORKS_ON if holder else prs.IMPLEMENTS
        values = dict(role=role, source='handback' if copy else 'rebuilt', run_id=run, created_at=at,
                      ended_at=ended if reason else None, end_reason=reason)
        have = c.execute('SELECT * FROM card_prs WHERE task_id=? AND repo=? AND number=? AND ended_at IS NULL',
                         (tid, *key)).fetchone()
        if have:
            _change(c, have, **values)
        else:
            c.execute('INSERT INTO card_prs(task_id,repo,number,role,source,run_id,created_at,ended_at,end_reason) '
                      'VALUES(?,?,?,?,?,?,?,?,?)', (tid, *key, *values.values()))


def _last(c, table):
    return c.execute(f'SELECT coalesce(max(id),0) FROM {table}').fetchone()[0]


def _verdicts(c, row, said, copy, opened, proof='rebuilt'):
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
    c.execute('UPDATE pr_verdicts SET created_at=?,cycle_id=? WHERE id>?',
              (row['created_at'], _cycle_at(c, tid, cid, row['created_at']), last))
    if not copy:
        # Storing the comment can also end the review: that row has an event, and ``proof`` is not about it.
        c.execute("UPDATE pr_verdicts SET proof=CASE WHEN event_id IS NULL THEN ? ELSE 'rebuilt' END,"
                  "head_sha=CASE WHEN verdict!='approve' THEN head_sha END WHERE id>?", (proof, last))


def _comment(c, row, *, copy, opened, local, journal=False, tables=_TABLES, merged=None, machine=False,
             verdict_proof=None):
    tid, cid, body, at = (row[k] for k in ('task_id','id','body','created_at'))
    by, proof, grant = _author(c, row)
    run = row.get('run_id')
    with rec.replay_as(proof, copy=copy):
        if 'card_prs' in tables and 'review_coverage:' in body:
            last = _last(c, 'card_prs')
            prs.record_comment(c, tid, body, run_id=run)
            c.execute('UPDATE card_prs SET source=?,created_at=? WHERE id>?', ('stamp' if copy or journal else 'rebuilt', at, last))
        if 'pr_verdicts' in tables and 'review_cycles' in tables:
            said = reviews.read_comment(by, body.strip(), run_id=run, grant_id=grant)   # as the live writer reads it
            if said and machine:   # as reviews.sent_back has it
                said = replace(said, proof='machine', holds=False)
            _verdicts(c, row, said, copy, opened, 'machine' if machine and verdict_proof == 'machine' else 'rebuilt')
        decision = decisions.read_comment(by, body, run_id=run, grant_id=grant) if 'decisions' in tables else None
        if decision and not c.execute('SELECT 1 FROM decisions WHERE task_id=? AND comment_id=?', (tid, cid)).fetchone():
            decisions.record_comment(c, tid, decision if copy else replace(decision, proof='rebuilt'), cid, at)
        gate = close.for_comment(c, tid, by, body, None, grant) if 'close_conditions' in tables and not machine else None
        if gate and not journal and not copy and c.execute("SELECT 1 FROM close_conditions WHERE task_id=? AND proof!='rebuilt'",
                                                               (tid,)).fetchone():
            gate = None
        if gate:
            close.commented(c, tid, gate if copy else replace(gate, proof='rebuilt'), cid, at)
        if (journal and 'pr_holds' in tables and 'card_prs' in tables
                and ('review_coverage:' in body or 'merge-hold:' in body.lower())):
            _hold(c, row, by, proof, grant, copy)
        if ('pr_links' in tables and 'card_prs' in tables
                and ('lands-after:' in body.lower() or 'stacked-on:' in body.lower())
                and (may := state.declarer(c, row, by, proof))):
            changed = []
            made = state._comment_links(c, tid, body, by, may, local=local, said_at=at, changed=changed, merged=merged)
            if not journal:
                for link in made:
                    _note(c, 'pr_links', link)
                if changed:
                    _note_links(c, changed, 'main' if local else state.links_db(c))


def _note_links(c, changed, db):
    """Links the rebuild changed. One it made itself has a note without ``was``: an undo deletes it."""
    for was in changed:
        wrote = json.dumps(dict(c.execute(f'SELECT * FROM {db}.pr_links WHERE id=?', (was['id'],)).fetchone()))
        c.execute("INSERT INTO records_rebuilt VALUES('pr_links',?,?,?) ON CONFLICT(tab,row_id) DO UPDATE SET "
                  'wrote=excluded.wrote WHERE was IS NOT NULL', (was['id'], json.dumps(was), wrote))


def _hold(c, row, by, proof, grant, copy):
    last = _last(c, 'pr_holds')
    # A journal overlap may restore an old release after a newer live hold.
    newer = c.execute('SELECT lifted_at,lifted_by,lifted_head,lift_reason,operator_heads,id FROM pr_holds '
                      'WHERE task_id=? AND set_at>?', (row['task_id'], row['created_at'])).fetchall()
    state._holds(c, row['task_id'], row['body'], by, proof, grant)
    c.executemany('UPDATE pr_holds SET lifted_at=?,lifted_by=?,lifted_head=?,lift_reason=?,operator_heads=? WHERE id=?', newer)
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
        matches = c.execute('SELECT id,set_proof,lifted_head,lifted_at,operator_heads,lifted_by FROM pr_holds WHERE task_id=? AND repo IS ? '
                            'AND number IS ? AND held_head IS ? AND blocks=? AND cause=? AND reason=? AND set_by=? AND set_at=? '
                            'ORDER BY id', tuple(row[k] for k in ('task_id','repo','number','held_head','blocks',
                                                               'cause','reason','set_by','set_at')))
        old = next((x for x in matches if x[0] not in seen), None)
        if old:
            seen.add(old[0])
            # The replay can miss a release (its comment is gone or has no proof), so it only adds to the saved heads.
            heads = state._operator_heads(' '.join(filter(None, (old[4], row['operator_heads']))), (old[2], old[5]))
            if (old[1] == 'rebuilt' or copy) and row['lifted_at'] and (
                    not old[3] or old[2] != row['lifted_head'] or old[4] != heads):
                c.execute('UPDATE pr_holds SET lifted_at=?,lifted_by=?,lifted_head=?,lift_reason=?,operator_heads=? WHERE id=?',
                          (*(row[k] for k in ('lifted_at','lifted_by','lifted_head','lift_reason')), heads, old[0]))
        else:
            columns = row.keys()[1:]
            seen.add(c.execute(f"INSERT INTO pr_holds({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
                               tuple(row)[1:]).lastrowid)


def restored(c, cid, *, actor_proof=None, links=True, indent='', machine=False, verdict_proof=None):
    """The records of a comment a journal restore put back. ``links=False``: the board is not the default one, whose
    file holds every link; the restore lists the comment for the operator instead. ``indent``: what stood before the
    stored text when it was posted. ``machine``: a machine's send-back posted it. ``verdict_proof``: the
    proof its verdicts had; only ``machine`` is kept, which gives no authority."""
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables.isdisjoint(_TABLES):
        return  # pre-D1 snapshot
    schema.migrate_for_rebuild(c)
    if not links:
        tables.discard('pr_links')
    row = dict(c.execute('SELECT * FROM task_comments WHERE id=?', (cid,)).fetchone())
    if actor_proof in ('token', 'gateway'):
        row['actor_proof'] = actor_proof
    row['body'] = indent + row['body']
    status = c.execute('SELECT status FROM tasks WHERE id=?', (row['task_id'],)).fetchone()[0]
    _comment(c, row, copy=False, opened=status not in ('done','archived'), local=True, journal=True, tables=tables,
             machine=machine, verdict_proof=verdict_proof)


def _run_authors(c, run):
    return json.dumps([dict(r) for r in c.execute('SELECT * FROM pr_authors WHERE run_id=? ORDER BY repo,number', (run,))])


def _authors(c, scope):
    """Steps. Every run says itself what it handed back, so GitHub is not asked. An older process can edit a hand-back
    that has its rows: the metadata counts. A run whose metadata is gone or unreadable keeps its rows."""
    for (run,) in c.execute('SELECT r.id FROM task_runs r JOIN tasks t ON t.id=r.task_id '
                            f'WHERE {scope} AND r.metadata IS NOT NULL').fetchall():
        # Read again: the board goes on between two batches.
        row = c.execute('SELECT task_id,profile,metadata,coalesce(ended_at,started_at,0) FROM task_runs WHERE id=?', (run,)).fetchone()
        try:
            said = json.loads(row[2])
        except (TypeError, ValueError):   # the run is gone, or its metadata
            continue
        if isinstance(said, dict):
            _run_says(c, run, *row, said)
        yield


def _run_says(c, run, tid, profile, _, at, said):
    was, says = _run_authors(c, run), prs.authors_of(said)
    wrong = [(r['repo'], r['number']) for r in json.loads(was) if says.get((r['repo'], r['number'])) != bool(r['own'])]
    c.executemany('DELETE FROM pr_authors WHERE run_id=? AND repo=? AND number=?', [(run, *key) for key in wrong])
    prs.write_authors(c, run, tid, profile, said, source='rebuilt', at=at)
    now = _run_authors(c, run)
    if now == was:
        return
    noted = c.execute("SELECT was,wrote FROM records_rebuilt WHERE tab='pr_authors' AND row_id=?", (run,)).fetchone()
    if noted or was != '[]':   # an undo needs no note to delete a rebuilt row
        c.execute("INSERT OR REPLACE INTO records_rebuilt VALUES('pr_authors',?,?,?)",
                  (run, noted[0] if noted and noted[1] == was else was, now))
    gone = [key for key in wrong if key not in says]
    for key in set(gone) - prs.named_by_card(c, tid) if gone else ():   # as the edit itself would have left the links
        for link in prs.links_of_run(c, tid, key, run):
            _change(c, link, ended_at=int(time.time()), end_reason='mistake')
        if later := prs.heir(c, tid, key):
            _change(c, later, role=prs.IMPLEMENTS, created_at=int(time.time()))


def _fill(c, scope, states, copy, local, apply):
    """Owners first, in the order of the hand-backs over all cards: the first one implements an open PR."""
    from hermes_cli import kanban_db as kb

    owed = {'lost': [], 'gone': [], 'unnamed': []}
    merged = {key: at for key, answer in states.items() if (at := _merged_at(answer)) is not None}

    def card(tid):
        # Read again: the board goes on between two batches.
        row = c.execute('SELECT status,assignee,created_at FROM tasks WHERE id=?', (tid,)).fetchone()
        if row is None:
            return
        status, assignee, created = row
        schema.fill_review_steps(c, tid)
        # A cycle that ended while the switch was off is closed first, as the live writer closes it at the card's next
        # move. That is the live history, so an undo leaves it.
        had = kb._last_cycle(c, tid)
        reviews.settle(c, tid)
        reviews.close_ended(c, tid)
        ended = kb._last_cycle(c, tid)
        if had and _end(had) != _end(ended) and ended['close_event'] and (
                reviewer := _handed(c, tid, over=ended['close_event'])[0]):   # he can have taken over since ``had``
            c.execute('UPDATE review_cycles SET reviewer=? WHERE id=?', (reviewer, ended['id']))
            ended = kb._last_cycle(c, tid)
        if lacks := _review(c, tid, status, assignee, created):
            owed[lacks].append(tid)
        with _noting(c):
            _send_backs(c, tid, status, copy)
        _note_cycle(c, tid, had if had and _end(had) == _end(ended) else ended)
        with _noting(c):
            for said, at in c.execute("SELECT payload,created_at FROM task_events WHERE task_id=? AND +kind='operator_override'",
                                      (tid,)).fetchall():
                decisions.record_override(c, tid, said, at, proof='rebuilt')
        holds = []
        for comment in c.execute('SELECT * FROM task_comments WHERE task_id=? ORDER BY id', (tid,)).fetchall():
            yield
            row = dict(comment)
            with _noting(c):
                _comment(c, row, copy=copy, opened=status not in ('done','archived'), local=local, merged=merged)
            if 'review_coverage:' in row['body'] or 'merge-hold:' in row['body'].lower():
                holds.append(row)
        if holds:
            with _noting(c):
                _project_holds(c, tid, holds, copy)

    parked = [r[0] for r in c.execute("SELECT DISTINCT e.task_id FROM task_events e JOIN tasks t ON t.id=e.task_id "
                                      f"WHERE e.kind='routed_pr_superseded' AND {scope}")]
    own = list(_own(c, scope))   # read before the lock: every run's metadata
    cards = [r[0] for r in c.execute(f'SELECT t.id FROM tasks t WHERE {scope}')]
    late = sorted({f'{key[0]}#{key[1]}' for tid, _, _, key in own if key not in states and not _known(c, tid, key, sure=True)})
    if late:
        raise ValueError(f"{', '.join(late[:5])} handed back since the lookups; no records written, run the same command again")

    def steps():
        for tid in parked:
            yield _supersede(c, tid)
        for item in own:
            yield _owner(c, states, copy, scope, item)
        yield from _authors(c, scope)
        for tid in cards:
            yield from card(tid)
            yield
    _batches(c, steps(), apply)
    return owed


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


def _lost(c, said):
    """No reader gets from the rows what the text of the ruling ``said`` gives it. It asks the readers themselves: another
    row counts only for the home that posted it, the message it cites and where its marker stands."""
    from hermes_cli import kanban_db as kb

    tid = said.task_id
    if said.subject == 'home':
        home = c.execute('SELECT session_id FROM tasks WHERE id=?', (tid,)).fetchone()[0]
        sids = {home, *kb.home_ids(home)} if home else set()
        refs = {kb.derive_session_ref(sid) for sid in sids}

        def cited(row):
            ref = c.execute('SELECT session_ref FROM task_comments WHERE id=?', (row.comment_id,)).fetchone()
            return int(row.source_msg) if ref and ref[0] in refs else 0
        events = [kb._json_dict(r[0]) for r in c.execute(   # the reader takes these with the switch on, too
            "SELECT payload FROM task_events WHERE task_id=? AND kind='operator_override'", (tid,))]
        return cited(said) > max((*(cited(row) for row in kb._trusted_decisions(c, tid, 'ruling', 'home')),
                                  *(kb.ruling_msg_id(str(e.get('reason') or '')) or 0 for e in events
                                    if sids & set(e.get('by_sessions') or ()))), default=0)
    if not decisions.opens_its_comment(c, said):
        return False
    if said.kind == 'model_route':
        return not kb._recorded_route(c, tid, said.subject)
    asked = reviews._newest(c, tid, 'blocked', 'block_loop_detected')   # only the answer to the card's newest block counts
    return said.subject == str(asked) and not kb._recorded_answer(c, tid, asked)


def _proven(c, row):
    """The readers accept the author of the comment: its stamp, or from before there were stamps, the label alone."""
    from hermes_cli.kanban_identity import is_operator_label

    if row['actor_proof'] is None and not any(row.get(k) for k in ('run_id', 'grant_id', 'cron_job', 'via_child')):
        return is_operator_label(row['author']) and schema.label_was_the_rule(c, row['id'])
    return _author(c, row)[1] == 'operator'


def _unusable(c):
    """The open cards with a proven ruling whose row is ``rebuilt``. Such a row permits nothing and answers nothing, while
    the text does: the card would lose its ruling. One said again since has a row that counts."""
    proven = {}
    for row in c.execute("SELECT d.id AS decision,m.* FROM decisions d JOIN task_comments m ON m.id=d.comment_id JOIN tasks t ON "
                         f"t.id=d.task_id WHERE {_OPEN} AND d.proof='rebuilt' AND d.kind IN ('ruling','model_route')").fetchall():
        if _proven(c, dict(row)):
            proven.setdefault(row['task_id'], set()).add(row['decision'])
    return sorted(tid for tid, ids in proven.items()
                  if any(said.id in ids and _lost(c, said) for said in decisions.decisions(task_id=tid, conn=c)))


def _check(c, board, scope, copy):
    """Rebuild the private copy ``c`` and compare. A PR nobody has asked GitHub about counts as open: its row is missing
    whatever the answer would be."""
    def rows(table):
        return Counter(map(tuple, c.execute(f'SELECT * FROM {table}')))

    before = {table: rows(table) for table in _MANDATORY_TABLES}
    unknown = _to_ask(c, scope)
    owed = _fill(c, scope, dict.fromkeys(unknown, {'state': 'OPEN'}), copy, True, False)
    missing = {table: (rows(table) - before[table]).total() for table in _MANDATORY_TABLES}
    authors = rows('pr_authors')   # a row that goes or changes counts too, once: (run, repo, number) is its key
    missing['pr_authors'] = len({row[:3] for row in (authors - before['pr_authors']) + (before['pr_authors'] - authors)})
    print(f'{board}: ' + ', '.join(f'{table} {n}' for table, n in missing.items())
          + f"; pull requests to ask GitHub about {len(unknown)}; reviews to unblock first {len(owed['lost'])}")
    unusable, unsettled = _unusable(c), _unsettled(c, scope)
    if owed['unnamed']:
        print(f"{_UNNAMED}: {len(owed['unnamed'])}", *owed['unnamed'])
    if unusable:
        print('proven rulings with a rebuilt row, which no reader accepts; say each again in a new comment, '
              'a home ruling from the chat of the card and with its message id: '
              f'{len(unusable)}', *unusable)
    if unsettled:
        print("pull requests that one of two cards handed back first and nothing tells which, name it with 'hermes kanban "
              f"records pr-link <card> <PR> --role implements': {len(unsettled)}",
              *(f'{pr} ({holder} has it, or {other})' for pr, holder, other in unsettled))
    if any(missing.values()) or owed['lost']:
        print('REFUSED: records.prs, reviews and decisions may not go to on: run this command with --apply instead of --check')
    elif owed['unnamed'] or unusable or unsettled:
        print('REFUSED: records.prs, reviews and decisions may not go to on: see to the cards above, --apply cannot')
    else:
        print('complete: the rows hold the history of this board')
        return 0
    return 1


def _command(args):
    from hermes_cli import kanban_board_select, kanban_db as kb
    from hermes_cli.kanban_db_board_registry import board_db_layout

    writing = False
    try:
        copy = args.into is not None
        if args.check and (args.apply or args.undo):
            raise ValueError('--check only reads: use it without --apply and --undo')
        if args.check and (args.open_cards or args.since is not None):
            raise ValueError('--check answers for the whole board: use it without --open-cards and --since')
        if copy:
            path = args.into.expanduser().resolve(strict=True)
            if args.undo:
                raise ValueError('--undo is for a board; to start again on a copy, make a new copy')
            if any(kb._pin_file_agrees(p, path) for _, p in board_db_layout() + rec._layout()):
                raise ValueError('--into requires an offline copy, not a registered or pinned board')
            board = 'copy'
        else:
            board = kanban_board_select.resolve(args)
            path = kb.kanban_db_path(board=board).resolve(strict=True)
            if args.undo:
                rec._switch_boards(args, 'reviews')   # refuses a pinned board of another home: its switch is not read here
                for name, reads in (('reviews', 'steps and cycles'), ('prs', 'authors and links')):
                    if record_switch.mode(name, fresh=True) == 'on':
                        raise ValueError(f"records.{name} is on and reads the {reads} that --undo deletes: "
                                         "set it to 'off' first; nothing written")
        default = None if copy or board == kb.DEFAULT_BOARD else kb._board_db_path_ignoring_pin(kb.DEFAULT_BOARD)
        if default:
            try:
                default.stat()
            except FileNotFoundError:
                default = None  # A4 still refuses to attach a missing DB if a link actually needs writing.
        with _target(path, args.apply) as c:
            c.executescript(schema.D1_SQL)   # a board or an archive that no process has opened since the records exist
            if default and not args.apply:
                # A named board's links live on default. Seed only that table
                # in the private preview, including already-existing edges.
                c.execute('DELETE FROM pr_links')
                with kb.connect_closing(default, readonly=True) as source:
                    c.executemany('INSERT INTO pr_links VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                  source.execute('SELECT * FROM pr_links'))
                default = None
            if args.undo:
                with kb.write_txn(c):
                    c.execute(_UNDO_SQL)
                noted = c.execute("SELECT 1 FROM records_rebuilt WHERE tab='pr_links'").fetchone()
                links = state.links_db(c) if noted and args.apply else 'main'   # a preview has the links in its copy
                before = _counts(c, default)
                _batches(c, _undo(c, links), args.apply)
                after = _counts(c, default)
                print(f"{board}: rebuild undone{'' if args.apply else ' (dry run)'}")
                for table in _TABLES:
                    print(f'{table}: {before[table]} -> {after[table]}')
                return 0
            scope = _scope(args)
            if args.check:
                with kb.write_txn(c):
                    c.execute(_UNDO_SQL)
                    schema.migrate_for_rebuild(c)
                return _check(c, board, scope, copy)
            states = _states(c, scope, path.with_name(path.name + '.pr-lookups.jsonl'), args.rate)  # no network inside a write transaction
            with kb.write_txn(c):
                c.execute(_UNDO_SQL)
                schema.migrate_for_rebuild(c)
            before = _counts(c, default)
            writing = args.apply
            owed = _fill(c, scope, states, copy, copy or not args.apply, args.apply)
            waiting = [tid for tid in owed['gone'] if not kb._parents_satisfied(c, tid)]
            after = _counts(c, default)
        print(f"{board}: {'applied' if args.apply else 'dry run'}")
        if not copy:
            print('Skipping approvals for open cards; rebuilt approvals never permit landing.')
        for table in _TABLES:
            print(f'{table}: {before[table]} -> {after[table]} (+{after[table] - before[table]})')
        print(f"reviews that would go on as implementation with records.reviews on, unblock them first: {len(owed['lost'])}",
              *owed['lost'])
        print("blocked reviews with no history left, an unblock turns them into implementation with records.reviews off too, "
              "restore the review first ('hermes kanban assign <id> <builder>', 'unblock <id>', then 'request-review <id> "
              # Without --force, kanban.review_policy milestone_only or none completes the card instead.
              f"--force --reviewer <who>'): {len(owed['gone'])}", *owed['gone'])
        if waiting:
            # No review starts behind a parent. Without a block event the end of the parents would make the card ready
            # for its builder; only a card of 'human' stays blocked then. Its links are never touched.
            # Done is not enough to go on: an after-merge parent holds the card until its PR has merged too.
            print("of these, still held by a parent, run 'hermes kanban assign <id> human' now and the steps above only when "
                  f"a new run no longer names the card here: {len(waiting)}", *waiting)
        print(f"{_UNNAMED}: {len(owed['unnamed'])}", *owed['unnamed'])
        return 0
    except KeyboardInterrupt:
        print(f"records rebuild: interrupted, {'part of the' if writing else 'no'} records written; "
              'run the same command again to resume', file=sys.stderr)
        return 130
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'records rebuild: {exc}', file=sys.stderr)
        return 1
