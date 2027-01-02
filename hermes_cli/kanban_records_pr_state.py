"""D1 A4. Card holds travel with the card; PR-only state belongs to default."""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Optional

from hermes_cli import kanban_records as rec
from hermes_cli.kanban_records_prs import _key


@dataclass(frozen=True)
class Hold:
    id: int
    repo: Optional[str]
    number: Optional[int]
    task_id: Optional[str]
    blocks: str
    cause: str
    reason: str
    set_by: str
    set_proof: str
    set_at: int
    reads: Optional[str]
    lifted_at: Optional[int]
    lifted_by: Optional[str]
    lifted_head: Optional[str]
    lift_reason: Optional[str]
    held_head: Optional[str]
    board: str
    operator_heads: Optional[str] = None  # a board no writer has opened since the upgrade lacks the column
    session: Optional[str] = None   # these three: None = unknown, '' = the setter gave none
    until: Optional[str] = None
    set_head: Optional[str] = None


@dataclass(frozen=True)
class Change:
    repo: str
    number: int
    head_sha: str
    base_ref: str
    merge_base: str
    change_id: str
    patch_id: Optional[str]
    proof: str
    from_head: Optional[str]
    computed_at: int
    board: str


@dataclass(frozen=True)
class PrLink:
    id: int
    repo: str
    number: int
    kind: str
    to_repo: str
    to_number: int
    to_head: Optional[str]
    set_by: str
    proof: str
    created_at: int
    ended_at: Optional[int]
    board: str


def _matches(a, b):
    a, b = (str(s or '').strip().lower() for s in (a, b))
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def active_holds(repo, number, head, *, carried_from=None, approval_kind):
    """Join card ownership on the same board and snapshot. A carry affects stamps only."""
    from hermes_cli import kanban_db as kb, kanban_sign_grants as grants

    key = _key(repo, number)
    result = []
    with rec._reading('pr_holds'):
        for slug, path in rec._layout():
            with kb.connect_closing(path, readonly=True) as c:
                if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pr_holds'").fetchone():
                    if c.execute('SELECT 1 FROM tasks LIMIT 1').fetchone():
                        raise rec.RecordsAbsent(f'{path}: no pr_holds')
                    continue
                rows = c.execute('''SELECT h.* FROM pr_holds h WHERE
                    (h.repo=? AND h.number=? AND (h.task_id IS NOT NULL OR ?)) OR
                    (h.repo IS NULL AND h.task_id IN (SELECT task_id FROM card_prs
                     WHERE repo=? AND number=? AND role='implements' AND ended_at IS NULL)) ORDER BY h.id''',
                                 (*key, slug == kb.DEFAULT_BOARD, *key))
                for row in rows:
                    h = rec.typed(Hold, row.keys(), row, board=slug)
                    if h.blocks == 'derived' and approval_kind not in ('derived', 'pipeline', 'owner', 'verifier'):
                        continue
                    heads = (head, carried_from) if h.held_head else (head,)
                    if h.held_head and not any(_matches(h.held_head, x) for x in heads):
                        continue
                    if any(_matches(r, x) for r in (h.operator_heads or '').split() for x in heads):
                        continue
                    if h.lifted_at is not None and (h.lifted_head is None or any(_matches(h.lifted_head, x) for x in heads)):
                        # A grant release ceases to permit when the grant is revoked or expires.
                        grant = grants.parse_granted_author(h.lifted_by)
                        if not grant or any(r['stored_author'] == h.lifted_by for r in
                                            grants.operator_rows_with_live_grants(c, h.task_id)):
                            continue
                    result.append(h)
    return result


def _default_rows(cls, table, tail, args):
    from hermes_cli import kanban_db as kb

    with rec._reading(table):
        path = kb._board_db_path_ignoring_pin(kb.DEFAULT_BOARD)
        with kb.connect_closing(path, readonly=True) as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                raise rec.RecordsAbsent(f'{path}: no {table}')
            return [rec.typed(cls, row.keys(), row, board=kb.DEFAULT_BOARD) for row in
                    c.execute(f'SELECT * FROM {table} WHERE repo=? AND number=? {tail}', args)]


def card_held(c, tid):
    """An operator's ``merge-hold:`` comment holds the card: its row is open. Always False while ``records.holds`` is not
    on, and on a board that has no rows yet."""
    from hermes_cli import record_switch

    if record_switch.mode('holds') != 'on' or not c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pr_holds'").fetchone():
        return False
    return c.execute("SELECT 1 FROM pr_holds WHERE task_id=? AND repo IS NULL AND blocks='derived' AND cause='operator' "
                     'AND lifted_at IS NULL', (tid,)).fetchone() is not None


def change_of(repo, number, head):
    rows = _default_rows(Change, 'pr_changes', 'AND head_sha=?', (*_key(repo, number), head.lower()))
    return rows[0] if rows else None


def links(repo, number, *, kind=None):
    """The live links of a PR. A parent can have been closed since its link was written, so a reader asks GitHub for
    it. Merged: the link is met. Open, or no answer: the PR waits. Closed unmerged: it waits too, and the reader says
    so, because the branch may hold the parent's commits and only a person or the card's worker can tell."""
    return _default_rows(PrLink, 'pr_links', 'AND ended_at IS NULL AND (? IS NULL OR kind=?) ORDER BY id',
                         (*_key(repo, number), kind, kind))


# --- comment path --------------------------------------------------------------------------------

_MARKER = re.compile(r'^(merge-hold|lands-after|stacked-on):[ \t]*(\S.*)$', re.I)
_DERIVED = ('main-red-fastlane/', 'pipeline/', 'derived/', 'themis/', 'verifier/')


def _can_release(record):
    """The identity in a stamp can only *reduce* the signer's authority (land_on_approve.operator_hold)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_records_reviews import _machine

    who = str(record.get('by') or record.get('reviewer') or '').strip().lower()
    if who.startswith(_DERIVED) or who.endswith('/owner') or _machine(record):
        return False
    if who in ('aegis/operator', 'agora/operator'):
        try:
            (kb.kanban_home() / 'state/peer-operator.disabled').lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False
    if who == 'boomerang/operator':
        try:
            names = json.loads((kb.kanban_home() / 'config/operator-approvers.json').read_text(encoding='utf-8-sig')).get('approvers')
            return isinstance(names, list) and who in names
        except (OSError, ValueError, AttributeError):
            return False
    return True


def _missing_owner(tid):
    logging.getLogger(__name__).warning(
        'No implementing PR for %s; enable records.prs and populate card_prs before resolving card holds or links', tid)


def _operator_heads(saved, *releases):
    """``saved`` plus the head of each ``(head, lifted_by)`` an operator released. A grant's can be revoked."""
    from hermes_cli import kanban_sign_grants as grants

    heads = (saved or '').split() + [h for h, by in releases if h and not grants.parse_granted_author(by)]
    return ' '.join(dict.fromkeys(heads)) or None


def _holds(c, tid, body, by, proof, grant_id):
    from hermes_cli import kanban_sign_grants as grants
    from hermes_cli.kanban_records_reviews import _machine, _pr, _verdict

    now = int(time.time())
    posted, _ = rec.coverage_lines(body)
    if proof == 'operator' and not any(_machine(p.record) for p in posted):
        for value in _markers(body, 'merge-hold'):
            c.execute('''UPDATE pr_holds SET lifted_at=?, lifted_by=?, lift_reason=? WHERE task_id=?
                         AND repo IS NULL AND blocks='derived' AND lifted_at IS NULL''', (now, by, value, tid))
            if value.lower() != 'release':
                if not c.execute("SELECT 1 FROM card_prs WHERE task_id=? AND role='implements' "
                                 "AND ended_at IS NULL", (tid,)).fetchone():
                    _missing_owner(tid)
                c.execute('''INSERT INTO pr_holds(task_id,blocks,cause,reason,set_by,set_proof,set_at)
                             VALUES (?,'derived','operator',?,?,?,?)''', (tid, value, by, proof, now))
    for line in posted:
        record = line.record
        if not line.prose or _verdict(record) != 'approve' or not (record.get('hold') or record.get('release')):
            continue
        repo, n = _pr(record)
        head = str(record.get('head_sha') or '').lower().strip()
        if not repo or not re.fullmatch('[a-f0-9]{7,40}', head):
            continue
        if record.get('hold'):
            c.execute('''INSERT INTO pr_holds(task_id,repo,number,held_head,blocks,cause,reason,set_by,set_proof,set_at)
                         VALUES (?,?,?,?,'all','operator',?,?,?,?)''',
                      (tid, repo, n, head, str(record.get('reason') or 'approval hold'), by, proof, now))
        elif proof in ('operator', 'grant') and _can_release(record):
            # grant_id has been validated under the comment write lock. Keep its identity for read-time revocation.
            if grant_id:
                grant = grants.get(c, grant_id, tid)
                if not grant or 'release' not in json.loads(grant['verbs']):
                    continue
            lifted_by = grants.granted_author(by, grant_id) if grant_id else by
            rows = c.execute('''SELECT id, held_head, lifted_head, lifted_by, operator_heads FROM pr_holds
                                WHERE repo=? AND number=? AND task_id=? AND held_head IS NOT NULL''',
                             (repo, n, tid)).fetchall()
            for row_id, held, prior, actor, released in rows:
                granted = grants.parse_granted_author(actor)
                # lifted_* holds one release. An operator's must outlive a grant's, whichever came first, also one
                # written before this column.
                enduring = _operator_heads(released, (prior, actor), (head, lifted_by))
                c.execute('UPDATE pr_holds SET operator_heads=? WHERE id=?', (enduring, row_id))
                live = granted and any(
                    r['stored_author'] == actor for r in grants.operator_rows_with_live_grants(c, tid))
                # A direct release covers every carry from this stamp. Don't
                # replace it with a narrower lift for a different head.
                if _matches(prior, held) and not _matches(head, held) and (live or not granted):
                    continue
                if live and not grant_id and not _matches(prior, head):
                    continue   # recorded above; the grant's release of another head stands while it lives
                # A revocable repeat of an operator's release adds nothing, and would drop another head's live grant.
                if grant_id and any(_matches(h, head) for h in (enduring or '').split()):
                    continue
                c.execute('''UPDATE pr_holds SET lifted_at=?, lifted_by=?, lifted_head=?,
                             lift_reason='approval release' WHERE id=?''', (now, lifted_by, head, row_id))


def _markers(body, *names):
    lines = body.split('\n')   # the lander's only line end
    prose = rec._prose(lines)
    for i, line in enumerate(lines):
        m = _MARKER.fullmatch(line)
        if i in prose and m and m[1].lower() in names:
            yield m[2].strip()


def check_release(author, body, *, unproven=False):
    """Refuse an operator's ``merge-hold: release <more text>`` line. Only the bare word lifts a hold, so that line was
    stored as a new one, whether it meant a release or a hold (31 open rows on 2027-01-01). Judged on the text as it is
    stored, and inside code blocks too: the lander (``land_on_approve.merge_hold_reason``) reads those lines.
    ``unproven`` (:func:`record_comment`): only a label that holds without proof (``comment_can_hold``) is refused."""
    from hermes_cli import kanban_actors
    from hermes_cli.kanban_close_on_guard import comment_can_hold

    for line in (body or '').strip().split('\n'):
        m = _MARKER.fullmatch(line)
        if not m or m[1].lower() != 'merge-hold' or not re.match(r'release\b\s*\S', m[2], re.I):
            continue
        if comment_can_hold(author, body) or (not unproven and kanban_actors.resolve(author).operator):
            raise ValueError(
                f'comment refused, nothing was posted: `{line.strip()[:160]}` would be stored as a new hold, because '
                'text follows `release` on its line. To lift the hold, post `merge-hold: release` alone on its line '
                'and put the reason on the next line. To set a hold, begin its reason with another word than `release`.')


def check_merge_hold(task_id, author, body, notes=None):
    """Refuse an operator's ``merge-hold:`` comment that names no end a script can check, on a card with no PR an operator
    reads anyway (hermes-home ``scripts/lib/land_hold_comment.py`` decides, rc 4 and its one line; its off switch is
    there). It runs as a process of its own: it reads GitHub and the lander's code, which a gateway must not keep loaded
    from the day it started. No checker, or one that fails, refuses nothing: the lander applies the same rule to the
    comment when it reads the PR. What it prints about a comment it accepts (the hold holds no open PR yet) goes into the
    list ``notes``, for the writer."""
    from hermes_cli.kanban_close_on_guard import _fleet_root, comment_can_hold

    checker = _fleet_root() / 'scripts' / 'lib' / 'land_hold_comment.py'
    lines = (_MARKER.fullmatch(line) for line in (body or '').strip().split('\n'))
    if not any(m and m[1].lower() == 'merge-hold' for m in lines) or not comment_can_hold(author, body) \
            or not checker.is_file():
        return
    try:
        r = subprocess.run([sys.executable, str(checker), 'check', '--card', task_id], input=body, capture_output=True,
                           text=True, encoding='utf-8', errors='replace', timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        logging.getLogger(__name__).warning('merge-hold comment on %s not checked: %s', task_id, exc)
        return
    if r.returncode == 4 and r.stdout.strip():
        raise ValueError(r.stdout.strip())
    if r.returncode or r.stderr.strip():
        logging.getLogger(__name__).warning('merge-hold comment on %s: rc %s %s', task_id, r.returncode,
                                            r.stderr.strip()[-300:])
    if r.returncode == 0 and r.stdout.strip() and notes is not None:
        notes.append(r.stdout.strip())


def land_held_note(task_id, comment_id, author, body):
    """What to tell the operator whose comment says a PR lands (`<repo> <n> at <head>: LAND`, `... read. LAND.`) while a
    hold still stops that PR: such a comment releases nothing. '' when none does. hermes-home ``scripts/lib/land_held.py``
    answers, as a process of its own like the checker above; any LAND is asked about, the grammar is that reader's alone.
    One that fails is said too, with the command to run by hand: silence would read as released. A
    ``HERMES_KANBAN_SANDBOX`` board below the fleet root is not asked about: that reader answers from the fleet's board."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_close_on_guard import _fleet_root, comment_can_hold

    reader = _fleet_root() / 'scripts' / 'lib' / 'land_held.py'
    if not re.search(r'(?<![\w-])LAND(?![\w-])', body or '') or not comment_can_hold(author, body) \
            or not reader.is_file() \
            or (kb.kanban_sandbox_enabled() and kb.kanban_home().resolve() != _fleet_root().resolve()):
        return ''
    command = [sys.executable, str(reader), 'note', '--card', task_id, '--comment', str(comment_id)]
    try:
        r = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
        said, why = r.stdout.strip(), f'rc {r.returncode} {r.stderr.strip()[-200:]}'
        failed = r.returncode != 0
    except subprocess.TimeoutExpired:
        said, why, failed = '', 'no answer in 60 s', True
    except (OSError, subprocess.SubprocessError) as exc:
        said, why, failed = '', str(exc)[:200], True
    if failed:
        said = f'HOLD NOT CHECKED ({why}): a hold may still stop the PR; run by hand: {shlex.join(command)}'
    return '\n' + said if said else ''


def _pr_key(text):
    from hermes_cli.kanban_pr_gate import _QUALIFIED_RE, _URL_RE

    m = _QUALIFIED_RE.fullmatch(text) or _URL_RE.fullmatch(text)
    if not m or int(m[2]) < 1:
        raise ValueError('expected OWNER/REPO#N or a PR URL')
    return _key(m[1], m[2])


def links_db(c):
    """The schema of ``c`` that holds every board's links: the default board's file, attached when ``c`` is another."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import _main_db_file

    # Keep the edge in the comment transaction even on a named board. Never create a missing default DB.
    path = kb._board_db_path_ignoring_pin(kb.DEFAULT_BOARD).resolve()
    db = 'main'
    if _main_db_file(c) != str(path):
        db = 'records_default'
        attached = {name: file for _, name, file in c.execute('PRAGMA database_list')}
        if db not in attached:
            # A non-URI SQLite build treats file:...?mode=rw as a literal filename. Check
            # the existing board, coordinator and child fence before attaching its native path.
            from hermes_cli.kanban_coordinator import refuse_if_away
            kb._assert_live_board_write_allowed(path)
            kb._assert_not_delegated_child_mutation(path)
            kb._refuse_noncanonical_board_path(path)
            refuse_if_away(path)
            path.resolve(strict=True)
            c.execute('ATTACH DATABASE ? AS records_default', (str(path),))
        elif attached[db] != str(path):
            raise ValueError('wrong default board attached')
    return db


def _link(c, source, target, by, proof, *, local=False, replay=None, head=None, changed=None):
    """The id of the new link, or None when the board has it. A declaration without ``head`` is explicit: it takes over
    the inferred link of the same two PRs, which could end by itself. A new one of either kind takes over a link that a
    rebuild made, so an undo of the rebuild leaves it.

    ``replay``: ``(card, when it was said)`` of a line read again. A link that was ended after that stays ended, and no
    other PR of the card takes up the wait; card None: the line names its own PR, so only that one counts. An inferred
    link says nothing about an explicit line, nor, when the parent is the card's own PR, about the card's other PRs.

    A link that an operator declared stays the operator's, whoever says it again, and becomes the operator's when a
    worker said it first: :func:`_link_end` lets a worker end only a worker's."""
    if source == target:
        raise ValueError('a PR cannot land after itself')
    db = 'main' if local else links_db(c)
    if replay and c.execute(
            f"""SELECT 1 FROM {db}.pr_links WHERE kind='lands_after' AND to_repo=? AND to_number=? AND ended_at>=?
                AND (? OR to_head IS NULL) AND ((repo=? AND number=?) OR (
                (repo,number) IN (SELECT repo,number FROM main.card_prs WHERE task_id=? AND role='implements') AND NOT EXISTS
                (SELECT 1 FROM main.card_prs WHERE task_id=? AND role='implements' AND repo=? AND number=?)))""",
            (*target, replay[1], head is not None, *source, replay[0], replay[0], *target)).fetchone():
        return None
    live = c.execute(f"""SELECT to_head,set_by,proof FROM {db}.pr_links WHERE repo=? AND number=? AND kind='lands_after'
                         AND to_repo=? AND to_number=? AND ended_at IS NULL""", (*source, *target)).fetchone()
    if live:
        theirs, ours = _by_operator(live[2]), _by_operator(proof)
        explicit = head is None and live[0] is not None
        taken = live[2] in REBUILT and proof not in REBUILT and not replay
        new = {'to_head': None} if explicit else {}
        if (ours or not theirs) and (explicit or taken or ours > theirs):
            new.update(set_by=by, proof=proof)
        elif taken:
            new['proof'] = 'operator'
        if new:
            _alter(c, db, source, target, changed, '1', **new)
        return None
    done = c.execute(f'''INSERT INTO {db}.pr_links(repo,number,kind,to_repo,to_number,to_head,set_by,proof,created_at)
                         VALUES (?,?,'lands_after',?,?,?,?,?,?) ON CONFLICT DO NOTHING''',
                     (*source, *target, head, by, proof, int(time.time())))
    return done.lastrowid if done.rowcount else None


REBUILT = ('rebuilt', 'rebuilt_worker')   # the proof of a link that a replay wrote: an operator's line, a worker's


def _by_operator(proof):
    """An operator declared the link. The proof says so from the write on: the actor registry can change."""
    return proof in ('operator', 'rebuilt')


def _written_as(proof):
    """The ``proof`` to store for a line whose author :func:`declarer` has proven, or who writes it now."""
    replayed = rec._link_proof.get()
    return 'rebuilt_worker' if replayed == 'rebuilt' and not _by_operator(proof) else replayed or proof


def _alter(c, db, source, target, changed, where, **new):
    """Change the live link of the two PRs, if there is one and it is ``where``; ``changed`` gets the row as it was."""
    was = c.execute(f"SELECT * FROM {db}.pr_links WHERE repo=? AND number=? AND kind='lands_after' AND to_repo=? "
                    f'AND to_number=? AND ended_at IS NULL AND {where}', (*source, *target)).fetchone()
    if was is None:
        return False
    c.execute(f"UPDATE {db}.pr_links SET {','.join(f'{k}=?' for k in new)} WHERE id=?", (*new.values(), was['id']))
    if changed is not None:
        changed.append(dict(was))
    return True


# What workers write (kanban-worker references/stacked-on-open-parent-pr.md): the parent, the head the branch was cut
# from, and often a note after it.
_PARENT_AT = re.compile(r'(?:([\w.-]+/[\w.-]+))?#([1-9]\d*)@([0-9a-f]{7,40})\b.*', re.I)


def _stack(c, target, sources, by, proof, *, head, spent, local, replay, changed):
    """The links of a ``#N@sha`` line, for the card's PRs in the repo of ``target``, the parent: a branch is cut from its own. When
    the parent is the card's PR too, only the later ones wait for it, or a chain of PRs could wait for each other. Its
    row can come after the line was read: the link the line gave an older PR then ends. ``to_head`` marks such a link.
    One in ``spent`` gets no new one."""
    for child in sources:
        if child[0] != target[0] or child == target:
            continue
        if target in sources and child[1] < target[1]:
            _alter(c, 'main' if local else links_db(c), child, target, changed, 'to_head IS NOT NULL',
                   ended_at=int(time.time()))
        elif child not in spent:
            yield _link(c, child, target, by, proof, local=local, replay=replay, head=head, changed=changed)


class _Row(NamedTuple):
    """A PR the card implements or did. ``since`` is the earliest it can have had the PR: a hand-back is recorded at its
    end, so its PR counts from the start of its run. ``pr-link`` gives the card the PR when it runs. ``given`` is when it
    got the PR: a rebuilt row has the start of the run as ``created_at``, and the hand-back was at the run's end."""
    pr: tuple
    given: float
    since: float
    ended: Optional[int]
    reason: Optional[str]


def _history(c, tid, merged):
    """``merged``: when GitHub says a PR merged. Nothing ends the row of a recorded PR when it merges, and one ended
    later for another reason had merged all the same."""
    rows = [_Row((row[0], row[1]), *row[2:]) for row in c.execute(
        """SELECT p.repo,p.number,CASE WHEN p.created_at<=r.started_at THEN coalesce(r.ended_at,p.created_at)
                  ELSE p.created_at END,min(p.created_at,coalesce(r.started_at,p.created_at)),p.ended_at,
                  p.end_reason
           FROM card_prs p LEFT JOIN task_runs r ON r.id=p.run_id AND r.task_id=p.task_id AND p.source!='verb'
           WHERE p.task_id=? AND p.role='implements' ORDER BY p.id""", (tid,))]
    return [row._replace(ended=at, reason='merged') if (at := merged.get(row.pr)) is not None
            and (row.ended is None or at <= row.ended) else row for row in rows]


def _parks(c, tid):
    """``(closed PR, the successor the park named, when)``, oldest first."""
    from hermes_cli import kanban_db as kb

    parks = []
    for payload, at in c.execute("SELECT payload,created_at FROM task_events WHERE task_id=? AND kind='routed_pr_superseded' ORDER BY id", (tid,)):
        for park in kb._json_dict(payload).get('targets') or ():
            try:
                parks.append((_pr_key(park['closed']), _pr_key(park['successor']), at))
            except (KeyError, TypeError, ValueError):   # it names no PR
                continue
    return parks


def _from_parks(rows, parks, had):
    """``rows`` with a park's successor counted from the park. Its hand-back is of the run that the park ended, so
    :func:`_history` counts it from the start of that run, next to the PR it replaced or even before it (296b8c5694d5).
    Half a second after: what the same hand-back gave, and a line of that second, come first. Not when the card has no
    row for the closed PR, one in the same repo: nothing then leads from the line to the park, and its wait would go to
    another PR. ``had``: the PRs the card has a row for, also one it only works on."""
    def dated(row):
        # The park writes its event after the row: it can be of the next second.
        first = min((when for old, new, when in parks if new == row.pr and (old in had or old[0] != new[0])
                     and row.since < when <= row.given + 1), default=None)
        if first is None or row.since == row.given:   # the card's own record says when it got the PR
            return row
        at = min(first, row.given) + .5
        return row._replace(since=at, given=at)

    return [dated(row) for row in rows]


def _had(rows, at):
    """Those of ``rows`` that the card can have had at ``at``, or when it had none, the first it got after that."""
    rows = [row for row in rows if row.ended is None or row.ended >= at]
    had = [row for row in rows if row.since <= at]
    if rows and not had:
        first = min(row.given for row in rows)
        had = [row for row in rows if row.since <= first]
    return had


def _child(every, repo, at, sources, parks):
    """The one PR of ``sources`` that a line without its child is about: the card's only one of then, or when that left
    the card, the one after it: the successor its park names, or without a park (it was reassigned, or the event is
    pruned) the only one the card had then or got next. Once the PR has merged, no later one takes up its wait.
    ``repo``: the line is about a PR of that one, but a park can name a successor in another. The one after that is
    then looked for in both, and of PRs the card had at the same time the one in the successor's repo counts."""
    rows = [row for row in every if repo in (None, row.pr[0])]
    prs, near = {row.pr for row in _had(rows, at)}, []
    while len(prs) == 1:
        pr, = prs
        if pr in sources:
            return pr
        ends = [row for row in every if row.pr == pr and row.ended >= at]
        if not ends or any(row.reason == 'merged' for row in ends):
            return None
        left = min(ends, key=lambda row: row.ended)   # it can have come back, and left again
        named = next((i for i, (closed, _, when) in enumerate(parks) if closed == pr and when >= at), None)
        at = left.ended
        if left.reason == 'superseded' and named is not None:
            successor, parks = parks[named][1], parks[named + 1:]   # only later parks: two PRs can replace each other
            prs = {successor}
            near = [row for row in every if row.pr[0] == successor[0] != repo] if repo else []
        else:
            rows, near = ([row for row in some if row.pr != pr] for some in (rows, near))
            prs = {row.pr for row in _had(near + rows, at)}
            prs = prs & {row.pr for row in near} or prs
    return None


def _spent(rows, at, target):
    """The PRs that the card got after each PR a ``stacked-on:`` line of ``at`` is about had merged. Only a merge spends
    the line: when a PR left the card without one, the line is about the next PR the card got."""
    rows = [row for row in rows if row.ended is None or row.ended >= at]
    others = [row for row in rows if row.pr != target and row.pr[0] == target[0]]
    merged = {row.pr: row.ended for row in rows if row.reason == 'merged'}
    about = _had(others, at)
    for row in about:   # grows
        if row.pr not in merged:
            later = [r for r in others if r != row and row.ended is not None and r.given >= row.ended]
            if not later:
                return set()
            following = min(later, key=lambda r: r.given)
            if following not in about:   # two PRs that left can have the same next one
                about.append(following)
    last = max((merged[row.pr] for row in about if row.pr in merged), default=None)
    return set() if last is None else {row.pr for row in rows} - {row.pr for row in rows if row.since <= last}


def _comment_links(c, tid, body, by, proof, *, local=False, said_at=None, changed=None, merged=None):
    """The ids of the links it made. ``said_at``: the time of a comment that is read again (:func:`_link`).
    ``merged``: PR -> when it merged, for :func:`_history`."""
    merged = merged or {}
    made, replay = [], None if said_at is None else (tid, said_at)
    sources = [tuple(r) for r in c.execute("SELECT repo,number FROM card_prs WHERE task_id=? AND role='implements' "
                                            'AND ended_at IS NULL', (tid,)) if tuple(r) not in merged]
    # What a line without a repo, or without its child, is about: the card can have been given other PRs since.
    history = [] if said_at is None else _history(c, tid, merged)
    parks = [] if said_at is None else _parks(c, tid)
    had = {tuple(r) for r in c.execute('SELECT repo,number FROM card_prs WHERE task_id=?', (tid,))} if parks else set()
    dated = _from_parks(history, parks, had)   # not for _spent: the later date would end waits
    repos = {repo for repo, _ in (sources if said_at is None else [row.pr for row in _had(dated, said_at)])}
    for value in _markers(body, 'lands-after', 'stacked-on'):
        parts, parent = value.split(), _PARENT_AT.fullmatch(value)
        if not sources and (parent or len(parts) == 1 or proof != 'operator'):
            _missing_owner(tid)
            continue
        if value.startswith('#') and len(repos) != 1:   # nothing says whose number it is: neither make nor end a link
            continue
        repo = next(iter(repos)) if value.startswith('#') else None
        if parent:
            # Read again, the line also counts for a PR opened since: it is often posted before the PR. Not for one
            # opened after each PR it was about had merged.
            target = _key(repo or parent[1], int(parent[2]))
            made += _stack(c, target, sources, by, _written_as(proof), head=parent[3].lower(),
                           spent=_spent(history, said_at, target), local=local, replay=replay, changed=changed)
            continue
        try:
            if len(parts) == 2:
                source, target = map(_pr_key, parts)
                if proof != 'operator' and source not in sources:
                    continue
            elif len(parts) == 1:
                target = _pr_key((repo or '') + value)
                # The card may have been given the parent, too, since the line was written.
                if said_at is None:
                    children = [s for s in sources if s != target and repo in (None, s[0])]
                    source = children[0] if len(children) == 1 else None
                else:
                    source = _child([row for row in dated if row.pr != target], repo, said_at, sources, parks)
                if source is None:
                    continue
            else:
                continue
        except ValueError:   # not a declaration
            continue
        if source != target:
            made.append(_link(c, source, target, by, _written_as(proof), local=local, changed=changed,
                              replay=replay and (None if len(parts) == 2 else tid, said_at)))
    return [link for link in made if link is not None]


def _end_closed(made):
    """End those of the replayed links ``made`` whose parent GitHub says is closed unmerged: it never lands, and a
    reader holds the child of a live link until it does. After their commit, so no lock is held while GitHub answers.
    A hand-back waits for this, so the time is bounded: a parent not asked by then keeps its link, as with no answer."""
    from hermes_cli import kanban_db as kb, kanban_open_pr

    if not made:
        return
    try:
        # The file links_db writes to: a named board's worker has its own board pinned.
        with kb.connect_closing(kb._board_db_path_ignoring_pin(kb.DEFAULT_BOARD)) as c:
            rows = c.execute('SELECT to_repo,to_number,id,to_head,set_by,proof FROM pr_links WHERE ended_at IS NULL '
                             f"AND id IN ({','.join('?' * len(made))})", made).fetchall()
            closed, until = set(), time.monotonic() + kanban_open_pr.QUERY_TIMEOUT_SECONDS
            for parent in dict.fromkeys(tuple(row[:2]) for row in rows):
                if time.monotonic() >= until:
                    break
                if (kanban_open_pr.query_pr_state(*parent) or {}).get('state') == 'CLOSED':
                    closed.add(parent)
            with kb.write_txn(c):   # not a link that somebody declared while GitHub was asked
                c.executemany('UPDATE pr_links SET ended_at=? WHERE id=? AND to_head IS ? AND set_by=? AND proof=? '
                              'AND ended_at IS NULL',
                              [(int(time.time()), *row[2:]) for row in rows if tuple(row[:2]) in closed])
    except Exception as exc:  # health: allow BLE001 -- the board write is committed: too late to fail it; logged
        rec.failed('links', exc)


def implements(c, tid, run):
    """The run's stored role says so, or for a run without one its claim. Neither (events are pruned) is no proof."""
    from hermes_cli import kanban_db as kb

    row = c.execute('SELECT * FROM task_runs WHERE task_id=? AND id=?', (tid, run)).fetchone()
    role = kb._row_get(row, 'role')
    if role:
        return role == 'implement'
    claim = kb._latest_event(c, tid, 'claimed', run) if row else None
    return claim is not None and kb._json_dict(claim['payload']).get('source_status') != 'review'


def declarer(c, row, by, proof):
    """The proof that the author of a stored comment may declare links, or None. The comment itself says how an operator
    was proven only when ``records.actors`` is not off; the event of :func:`record_comment` always does."""
    tid = row['task_id']
    # First: an operator who claimed a review writes with that run's id.
    alias = proof == 'machine' and not row.get('cron_job') and not row.get('via_child')   # ``apollo/operator``
    if proof == 'operator' or (alias or proof in ('unverified', 'worker_run')) and c.execute(   # not a cron job's line
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='link_declared' AND json_valid(payload) "
            "AND json_extract(payload,'$.comment_id')=? AND json_extract(payload,'$.by')=?",
            (tid, row['id'], by)).fetchone():
        return 'operator'
    return proof if proof == 'worker_run' and implements(c, tid, row.get('run_id')) else None


def _implementing_run(c, tid):
    """This process is the card's current run, and that run implements."""
    run = rec.own_run(c, tid)
    return run is not None and implements(c, tid, run)


def _in_cron():
    from gateway.session_context import is_cron_session
    from hermes_cli.kanban_identity import CRON_JOB_ID_ENV

    return bool(os.environ.get(CRON_JOB_ID_ENV)) or is_cron_session()


def record_comment(c, tid, author, body, *, run_id, grant_id=None, unproven=False):
    """``unproven``: the process may hold an operator's proof, but not for this author (the dashboard)."""
    # Capture authority while the run and validated grant still belong to this write, not
    # after commit when a shadow callback may see another run.
    def signer(pattern):
        if re.search(pattern, body, re.I):
            if unproven:
                return 'unverified'
            worker_run = run_id
            if run_id is not None and not grant_id:
                from hermes_cli.kanban import _operator_review_run_id
                if _operator_review_run_id(c, tid) == run_id:
                    worker_run = None  # still requires operator_label_proven and no worker ancestor
            return rec.comment_proof(author, run_id=worker_run, grant_id=grant_id)
        return None

    proof = rec.prepare('holds', lambda: signer('merge-hold:|review_coverage:'))
    if proof:
        rec.write(c, 'holds', lambda: _holds(c, tid, body, author, proof, grant_id))

    def implementer():
        actor = signer('lands-after:|stacked-on:')
        from hermes_cli import kanban_db as kb
        if not actor or kb._is_delegated_child():
            return None
        if actor == 'operator' or (actor == 'worker_run' and _implementing_run(c, tid)):
            return actor
        return None

    actor = rec.prepare('links', implementer)
    if actor:
        # Read by `declarer`, for a card that gets its PR later. A comment the journal restores has no cron receipt.
        if actor == 'operator' and not _in_cron():
            from hermes_cli import kanban_db as kb
            comment = c.execute('SELECT max(id) FROM task_comments WHERE task_id=?', (tid,)).fetchone()[0]
            kb._append_event(c, tid, 'link_declared', {'comment_id': comment, 'by': author}, run_id=run_id)
        _write_links(c, lambda: _comment_links(c, tid, body, author, actor))


def _write_links(c, fn, when=None):
    from hermes_cli.kanban_db_connect import on_commit

    def detach():
        # Run after the link writer in either mode: don't lock default on unrelated transactions.
        if any(row[1] == 'records_default' for row in c.execute('PRAGMA database_list')):
            c.execute('DETACH DATABASE records_default')

    rec.write(c, 'links', fn, when=when)
    on_commit(c, detach)


def link_declared(c, tid):
    """The card was given a PR: write the links its earlier comments declare. A worker names the parent when it cuts the
    branch, before its own PR exists. Call it after the write of the ``card_prs`` row."""
    from hermes_cli import record_switch
    from hermes_cli.kanban_db_connect import on_commit

    if record_switch.mode('links') == 'off':
        return

    def lines():
        return c.execute("SELECT * FROM task_comments WHERE task_id=? AND (instr(lower(body), 'lands-after:') "
                         "OR instr(lower(body), 'stacked-on:')) ORDER BY id", (tid,)).fetchall()

    made = []

    def declared():
        from hermes_cli.kanban_records_rebuild import _author

        if not c.execute("SELECT 1 FROM card_prs WHERE task_id=? AND role='implements' AND ended_at IS NULL",
                         (tid,)).fetchone():
            return
        for row in map(dict, lines()):
            by, proof, _ = _author(c, row)
            if proof := declarer(c, row, by, proof):
                made.extend(_comment_links(c, tid, row['body'], by, proof, said_at=row['created_at']))

    def write():
        _write_links(c, declared, when=lines)
        on_commit(c, lambda: _end_closed(made))

    if record_switch.write_mode('prs') == 'shadow':   # its row is written after the commit, whatever the mode of links
        on_commit(c, write)
    else:
        write()


# --- PR-only verbs -------------------------------------------------------------------------------

_CAUSES = ('operator', 'operator_read', 'worker_draft', 'label')
_PROOFS = ('first', 'merge_only', 'retarget', 'same_change', 'generated', 'prose_split', 'new')


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-fA-F]{40}', value):
        raise ValueError('expected a 40-hex SHA')
    return value.lower()


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('expected nonempty text')
    return value.strip()


_SAID = ('session', 'until', 'set_head')


def _said(row):
    """What the setter said beside the reason, per :data:`_SAID`: None when the caller does not know it, '' for none."""
    values = [row.get(name) for name in _SAID]
    if not all(v is None or isinstance(v, str) for v in values):
        raise ValueError('expected text in session, until and set_head')
    session, until, head = (v.strip() if v else v for v in values)
    return session, until, _sha(head) if head else head


def _agree(had, said):
    """No value that both know differs."""
    return not any(None not in pair and pair[0] != pair[1] for pair in zip(had, said))


_LIFT = ('lifted_at', 'lifted_head', 'lifted_by', 'lift_reason')


def _replayed(c, hold, proof, named):
    """The rows a replayed hold changed (0 or 1), or None when no row is that hold. A value the row does not know is no
    mismatch, but it is no match either: such a row is this hold when both are open or have the same lift, or when
    each hold of the batch that can be meant (`named`: what the setters of those with the same fields said) has a row,
    and this is the only one or no row would take the lift. Only an operator's import may
    fill in what a row does not know, since a session or an event decides who lifts the hold, or bring it a lift it
    missed: a later one, or one for every head. A row lifted for every head stays so."""
    fields, said, lift = hold
    found = []
    for row_id, at, head, *had in c.execute(f'''SELECT id, lifted_at, lifted_head, {', '.join(_SAID)} FROM pr_holds
            WHERE repo=? AND number=? AND task_id IS NULL AND cause=? AND reason=? AND set_by=? AND set_at=? AND reads IS ? ORDER BY id''', fields):
        if _agree(had, said):
            sure = None not in said and tuple(had) == said
            missed = lift[0] is not None and (at is None or bool(head) and (lift[0] > at or not lift[1]))
            found.append((not sure, (at, head) != lift[:2], sum(v is None for v in had), row_id, missed, had))
    if not found:
        return None
    unsure, other_state, _, row_id, missed, had = min(found)
    if unsure and other_state:
        meant = sum(any(_agree(row[-1], other) for row in found) for other in named)
        if meant > len(found) or len(found) > 1 and any(row[4] for row in found):
            return None
        if len(found) > 1:   # whichever row it is, its lift stands
            return 0
    new = {name: say for name, old, say in zip(_SAID, had, said) if old is None and say is not None}
    if missed:
        new.update(zip(_LIFT, lift))
    if proof != 'operator' or not new:
        return 0
    return c.execute(f"UPDATE pr_holds SET {', '.join(name + '=?' for name in new)} WHERE id=?",
                     (*new.values(), row_id)).rowcount


def _hold(key, row):
    """A given hold -> (what names it, what its setter said beside the reason, its lift)."""
    cause = row.get('cause', 'operator')
    reads = row.get('reads')
    if cause not in _CAUSES or (reads is not None and (not isinstance(reads, list) or
                                                      not all(isinstance(x, str) for x in reads))):
        raise ValueError('invalid cause or reads (expected a list of filenames)')
    at, lifted = row.get('set_at'), row.get('lifted_at')
    if type(at) is not int or at < 0 or (lifted is not None and (type(lifted) is not int or lifted < at)):
        raise ValueError('expected integer set_at and optional lifted_at')
    head, by = row.get('lifted_head'), row.get('lifted_by')
    if lifted is not None:
        head = None if 'lifted_head' in row and head is None else _sha(head)   # a given null: for every head
        by = _text(by)
    elif head is not None or by is not None:
        raise ValueError('a batch lift needs lifted_at, lifted_head, lifted_by')
    fields = (*key, cause, _text(row.get('reason')), _text(row.get('set_by')), at,
              json.dumps(reads) if reads is not None else None)
    return fields, _said(row), (lifted, head, by, row.get('lift_reason'))


def _set(c, hold, proof):
    fields, said, lift = hold
    return c.execute("""INSERT INTO pr_holds(repo,number,cause,reason,set_by,set_at,reads,blocks,set_proof,
                        lifted_at,lifted_head,lifted_by,lift_reason,session,until,set_head)
                        VALUES (?,?,?,?,?,?,?,'all',?,?,?,?,?,?,?,?)""",
                     (*fields, proof, *lift, *said)).rowcount


def _set_many(c, args, who, proof):
    if args.batch is None:
        if not args.pr or not args.reason:
            raise ValueError('hold set requires PR and --reason, or --batch FILE')
        return _set(c, _hold(_pr_key(args.pr), dict(reason=args.reason, set_by=args.set_by or who,
                    set_at=int(time.time()), cause=args.cause, reads=args.reads)), proof)
    if args.pr:
        raise ValueError('hold set --batch takes no PR argument')
    rows = json.loads(Path(args.batch).read_text(encoding='utf-8-sig'))
    if not isinstance(rows, list):
        raise ValueError('batch must be a JSON array')
    # Anyone may set a hold: hermes-home mirrors its ledger here from cron jobs, which have no operator token.
    if proof != 'operator' and any(isinstance(row, dict) and row.get('lifted_at') is not None for row in rows):
        raise ValueError('only an operator may import a lifted hold')
    holds = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get('number')) is not int or row.get('task_id') is not None:
            raise ValueError('expected a PR-only batch row with an integer number')
        key = _pr_key(f"{row.get('repo')}#{row['number']}")
        holds.append(_hold(key, row))
    named = {}
    for fields, said, _ in holds:   # the same hold given twice is one
        named.setdefault(fields, set()).add(said)
    count = 0
    for hold in holds:
        changed = _replayed(c, hold, proof, named[hold[0]])
        count += _set(c, hold, proof) if changed is None else changed   # a replay never reopens a lifted hold
    return count


def _lift(c, args, who, proof):
    if proof != 'operator':  # delegates sign a scoped release through add_comment, never a bare PR verb
        raise ValueError('only an operator may lift a PR hold')
    key, head = _pr_key(args.pr), None if args.every_head else _sha(args.head)
    # Only one closed group retains a head. Re-lifting that group after a push moves its head.
    where = 'repo=? AND number=? AND task_id IS NULL'
    if args.cause:
        where += ' AND cause IN (' + ','.join('?' * len(args.cause)) + ')'
        key += tuple(args.cause)
    if head is None:   # also a hold lifted for one head only: a later push is not held by it again
        where += ' AND (lifted_at IS NULL OR lifted_head IS NOT NULL)'
    elif c.execute(f'SELECT 1 FROM pr_holds WHERE {where} AND lifted_at IS NULL', key).fetchone():
        c.execute(f'UPDATE pr_holds SET lifted_head=NULL WHERE {where} AND lifted_head IS NOT NULL', key)
        where += ' AND lifted_at IS NULL'
    else:
        where += ' AND lifted_head IS NOT NULL'
    return c.execute(f'UPDATE pr_holds SET lifted_at=?, lifted_by=?, lifted_head=?, lift_reason=? WHERE {where}',
                     (int(time.time()), who, head, args.reason, *key)).rowcount


def _change(c, args, who, proof):
    # The landing reader trusts these rows. The webhook child and the lander present the operator token.
    if proof != 'operator':
        raise ValueError(f'records change-set: only the webhook child and the lander write a change, with the operator '
                         f'token (you are {who}, {proof}); nothing written')
    repo, n = _pr_key(args.pr)
    head, base = _sha(args.head), _sha(args.merge_base)
    prefix, _, first = args.change_id.partition(':')
    _sha(first)
    if prefix.lower() != f'{repo}#{n}':
        raise ValueError('expected change_id OWNER/REPO#N:SHA for this PR')
    previous = _sha(args.from_head) if args.from_head is not None else None
    if (args.proof in ('first', 'new')) != (previous is None):
        raise ValueError('only a carried change needs --from-head')
    patch = _sha(args.patch_id) if args.patch_id is not None else None
    existing = c.execute('SELECT base_ref, merge_base FROM pr_changes WHERE repo=? AND number=? AND head_sha=?',
                         (repo, n, head)).fetchone()
    if existing and tuple(existing) != (_text(args.base_ref), base):
        raise ValueError('change already recorded for this head with a different base')
    return c.execute('''INSERT INTO pr_changes(repo,number,head_sha,base_ref,merge_base,change_id,patch_id,proof,
                        from_head,computed_at) VALUES (?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(repo,number,head_sha) DO NOTHING''',
                     (repo, n, head, _text(args.base_ref), base, args.change_id, patch, args.proof, previous,
                      int(time.time()))).rowcount


def _linker(source, proof):
    """Refuse a caller that is neither an operator nor the run that implements the PR ``source``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_records_prs import implementer_card

    if proof != 'operator':
        card = implementer_card(*source)
        if not card or proof != 'worker_run':
            raise ValueError('expected the implementing run or an operator')
        with kb.connect_closing(board=card.board, readonly=True) as board:
            if not _implementing_run(board, card.task_id):
                raise ValueError('not the implementing run')


def _lands_after(c, args, who, proof):
    source = _pr_key(args.pr)
    _linker(source, proof)
    changed = []
    made = _link(c, source, _pr_key(args.target), who, proof, changed=changed)
    if made is None and not changed:
        print(f'{args.pr} is already declared to land after {args.target}')
    return int(made is not None or bool(changed))


def _link_end(c, args, who, proof):
    """End one wait by hand. The row then names who ended it, so an undo of a rebuild leaves it, and has no head, so an
    explicit line from before counts as answered too: no replay or rebuild opens the wait again. A later line does."""
    source, target = _pr_key(args.pr), _pr_key(args.target)
    _linker(source, proof)
    where = '1' if proof == 'operator' else "proof='worker_run'"
    if not _alter(c, links_db(c), source, target, None, where, ended_at=int(time.time()), to_head=None, set_by=who, proof=proof):
        only = '' if proof == 'operator' else ' that a worker declared; only an operator ends another'
        raise ValueError(f'{args.pr} has no live link to {args.target}{only}')
    return 1


def _default_board(args):
    if getattr(args, 'board', None) not in (None, 'default'):
        return 1, 'PR records belong to the default board'
    args.board = 'default'
    return None


def _any_board(args):
    """A link verb runs on the board that a worker is pinned to: :func:`links_db` finds the links from there."""
    from hermes_cli import kanban_db as kb

    pinned = kb.pinned_board()
    if getattr(args, 'board', None) == pinned:
        args.board = None
    refused = _default_board(args)
    if pinned and not refused:
        args.board = None   # the pin decides
    return refused


def _run(args):
    from hermes_cli import kanban_db as kb

    who, proof = rec.caller_proof()
    with kb.connect_closing(board=args.board) as c, kb.write_txn(c):
        count = args.write_rows(c, args, who, proof)
    print(f'records.{args.records_switch}: {count} row(s) written')
    return 0


def setup_parser(sub):
    def verb(parent, name, switch, fn):
        p = parent.add_parser(name)
        p.set_defaults(records_switch=switch, records_off_rc=1,
                       records_prepare=_any_board if switch == 'links' else _default_board,
                       records_run=_run, write_rows=fn)
        return p

    hold = sub.add_parser('hold').add_subparsers(dest='hold_action', required=True)
    p = verb(hold, 'set', 'holds', _set_many)
    p.add_argument('pr', nargs='?')
    p.add_argument('--batch', help='JSON array of PR hold rows; only an operator may give a lifted one')
    p.add_argument('--cause', choices=_CAUSES, default='operator')
    p.add_argument('--reason')
    p.add_argument('--set-by', help='Ledger or label attribution, never proof')
    p.add_argument('--read', dest='reads', action='append')
    p = verb(hold, 'lift', 'holds', _lift)
    p.add_argument('pr')
    p.add_argument('--cause', action='append', choices=_CAUSES)
    heads = p.add_mutually_exclusive_group(required=True)
    heads.add_argument('--head')
    heads.add_argument('--every-head', action='store_true', help='What the hold waited for has happened: also after a push')
    p.add_argument('--reason')
    p = verb(sub, 'change-set', 'changes', _change)
    p.add_argument('pr')
    for field in ('head', 'base-ref', 'merge-base', 'change-id'):
        p.add_argument('--' + field, required=True)
    p.add_argument('--proof', required=True, choices=_PROOFS)
    p.add_argument('--from-head')
    p.add_argument('--patch-id')
    for name, fn in ('lands-after', _lands_after), ('link-end', _link_end):   # the second takes back the first
        p = verb(sub, name, 'links', fn)
        p.add_argument('pr')
        p.add_argument('target')