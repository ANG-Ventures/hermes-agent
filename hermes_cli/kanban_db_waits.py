"""D2: project park and review events into task_waits. Read and settle explicit park waits and track ready-card spawn holds."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import re
import sqlite3
import textwrap
import time
from dataclasses import dataclass
from typing import Iterable, Optional

from hermes_cli import record_switch
from hermes_cli import kanban_records as records
from hermes_cli.kanban_db_schedule import parse_until_iso

HOST_TRANSIENT_REASON_RE = re.compile(
    r"EAGAIN|Resource temporarily unavailable|BlockingIOError|Errno 35"
    r"|process slots|out of process|maxprocperuid|fork\(?\)?:? "
    r"(?:fails|failed|returns|Resource)|host_emergency|\bload1\b|host load",
    re.IGNORECASE,
)
_log = logging.getLogger(__name__)


_told: dict[tuple, object] = {}   # what this process last logged per question and card (with its board, for a whole board)


def _differs(key, old, new):
    """Whether shadow has something new to say: each difference is logged when it appears or changes, not every tick."""
    if old == new:
        _told.pop(key, None)
        return False
    if _told.get(key) == (old, new):
        return False
    _told[key] = (old, new)
    return True


def board_of(conn):
    """The board file: the readers of one process walk many boards."""
    return conn.execute('PRAGMA database_list').fetchone()[2]


def _new_differences(question, board, old, new):
    """The cards whose answers differ in a new way. A card that agrees again, or is no longer asked, starts afresh."""
    told = {key[2] for key in list(_told) if key[:2] == (question, board)}
    return [card for card in sorted(told | old.keys() | new.keys())
            if _differs((question, board, card), old.get(card), new.get(card))]


def answer(question, task_id, legacy, typed, *, hold):
    """Never consult the event fallback on a failed authoritative read. A question about a whole board answers with a
    dict by card and gives ``board_of`` for ``task_id``."""
    switch = mode()
    if switch == 'off':
        return legacy()
    try:
        result = typed()
    except (records.RecordsUnreadable, sqlite3.Error) as exc:
        _log.warning('waits %s %s %s unreadable: %s', switch, question, task_id, exc)
        return hold if switch == 'on' else legacy()
    if switch == 'on':
        return result
    old = legacy()
    if isinstance(old, dict):
        cards = _new_differences(question, task_id, old, result)
    else:
        cards = [task_id] if _differs((question, task_id), old, result) else []
    if cards:
        _log.warning('waits shadow difference: %s %s', question, ' '.join(cards))
    return old


def park(conn, task_id):
    return open_waits(conn, task_id, scope='park')


def host_wait(conn, task_id, cutoff=None):
    """A recovered host cannot clear a second park or a newer raw re-block."""
    rows = park(conn, task_id)
    if len(rows) != 1 or rows[0].kind != 'host_load' or (cutoff is not None and rows[0].opened_at > cutoff):
        return None
    wait = rows[0]
    audit = conn.execute("SELECT changed_at, source FROM task_status_audit WHERE task_id=? "
                         "AND new_status='blocked' AND old_status IS NOT new_status ORDER BY id DESC LIMIT 1",
                         (task_id,)).fetchone()
    if audit and (audit[0] > wait.opened_at or (audit[0] == wait.opened_at and audit[1] == 'unknown')):
        return None
    return wait


def block_source(conn, task_id):
    kinds = {wait.kind for wait in park(conn, task_id)}
    if kinds == {'start_hold'}:
        return 'initial_status'
    return 'explicit' if kinds else None


# ``on_actor`` of what a needs_input block waits on. The block asks the operator, whatever may release it first.
ASKED = 'operator'
QUESTION_SQL = f"(w.kind IN ('ruling','person_step') OR w.on_actor='{ASKED}')"


def question_event(conn, task_id):
    """The event that asked the card's open question: an answer counts only after it."""
    return conn.execute("SELECT MAX(w.opened_event_id) FROM task_waits w WHERE w.task_id=? AND w.scope='park' "
                        f"AND w.state='open' AND {QUESTION_SQL}", (task_id,)).fetchone()[0]


def carried(conn, task_id):
    """``(waits, ids)``: the declared waits that a new wake date keeps, and the rows that hold them. In every mode: once
    the switch is on again, only the date's own event says what the card waits on. Repaired first: after an undo only
    the park's own event names them. ``off`` leaves the rows as they were, and only ``on`` can refuse the date."""
    switch = mode()
    keep, waits = switch != 'off', []
    conn.execute('SAVEPOINT carried_waits')
    try:
        reconcile(conn, [task_id])
        waits = [w for w in park(conn, task_id) if w.source == 'declared' and w.kind != 'time']
    except Exception as exc:  # health: allow BLE001 -- while the rows decide nothing they cannot refuse a new date
        keep = False
        if switch == 'on':
            raise
        records.failed('waits', exc, switch)
    finally:
        if not keep:
            conn.execute('ROLLBACK TO carried_waits')
        conn.execute('RELEASE carried_waits')
    held = {wid for wid, in conn.execute('SELECT id FROM task_waits WHERE task_id=?', (task_id,))} if waits else ()
    return [(w.kind, w.target) for w in waits], [w.id for w in waits if w.id in held]


def pruned_resume(conn, task_id):
    """The phase the card's park resumes in, when retention took the event that says so. Else None: ask the event."""
    if mode() != 'on':
        return None
    opened = [w for w in park(conn, task_id) if w.resume_status and w.opened_event_id is not None]
    wait = max(opened, key=lambda w: w.opened_event_id, default=None)
    if wait is None or conn.execute('SELECT 1 FROM task_events WHERE id=?', (wait.opened_event_id,)).fetchone():
        return None
    return wait.resume_status


def event_gate(conn, task_id):
    """The open event wait that can gate a park: the current park's, or one opened since the card last changed status.
    One bound to a park the card has left waits for the next tick to close it, and gates nothing."""
    rows = [w for w in park(conn, task_id) if w.kind == 'event']
    if not rows:
        return None
    status, moved = conn.execute(
        "SELECT status, (SELECT MAX(changed_at) FROM task_status_audit WHERE task_id=tasks.id "
        "AND old_status IS NOT new_status) FROM tasks WHERE id=?", (task_id,)).fetchone()
    return next((w for w in rows if status in PARKED or (
        w.opened_event_id is None and w.opened_at >= (moved or 0))), None)


SCOPES = ("park", "review", "spawn")
STATES = ("open", "satisfied", "released", "withdrawn")
RELEASE_BY = ("auto", "operator", "opener")
KINDS = ("start_hold", "card_done", "pr_merged", "pr_deployed", "host_up", "episode_closed", "router_health", "event",
         "obligation_resolved", "placement_rule_cleared", "job", "time", "ruling", "person_step", "external",
         "capability", "breaker", "host_load", "pause", "verdict", "checks", "land", "live_evidence",
         "cooldown", "overlap", "pr_owner", "unknown")

_NO_TARGET = frozenset({"start_hold", "time", "host_load", "unknown"})
_PR_TARGET = frozenset({"pr_merged", "pr_deployed", "verdict", "checks", "land", "live_evidence"})
_ONLY_SCOPE = {**dict.fromkeys(("verdict", "checks", "land", "live_evidence"), "review"),
               **dict.fromkeys(("cooldown", "overlap", "pr_owner"), "spawn")}
_PR_RE = re.compile(r"[\w.-]+/[\w.-]+#[1-9][0-9]*")


@dataclass(frozen=True)
class Wait:
    id: int
    task_id: str
    scope: str
    kind: str
    target: Optional[str]
    on_actor: Optional[str]
    release_by: str
    due_at: Optional[int]
    resume_status: Optional[str]
    reason: Optional[str]
    source: str
    opened_event_id: Optional[int]
    opened_run_id: Optional[int]
    opened_by: Optional[str]
    opened_at: int
    obligation_id: Optional[str]
    state: str
    closed_at: Optional[int]
    closed_by: Optional[str]
    evidence: Optional[str]

    def __str__(self):
        what = f"{self.kind}:{self.target}" if self.target else self.kind
        on = f" on {self.on_actor}" if self.on_actor else ""
        due = time.strftime(" until %Y-%m-%d %H:%M:%S %Z", time.localtime(self.due_at)) if self.due_at else ""
        why = f": {textwrap.shorten(self.reason, 160)}" if self.reason else ""
        return f"#{self.id} {what}{on}{due}  [{self.scope}, {self.source}]{why}"


class WaitRefused(ValueError):
    """Unknown kind, scope or releaser, or a target that does not fit its kind. Nothing was written."""


def mode() -> str:
    return record_switch.mode("waits")


def _target(kind: str, target: Optional[str]) -> Optional[str]:
    if kind not in KINDS:
        raise WaitRefused(f"unknown wait kind {kind!r}; one of {', '.join(KINDS)}")
    target = (target or "").strip() or None
    if kind in _NO_TARGET:
        if target:
            raise WaitRefused(f"wait kind {kind!r} takes no target (got {target!r})")
    elif target is None:
        raise WaitRefused(f"wait kind {kind!r} needs a target")
    elif kind in _PR_TARGET:
        if not _PR_RE.fullmatch(target):
            raise WaitRefused(f"wait kind {kind!r} needs owner/repo#n (got {target!r})")
        target = target.lower()
    return target


def parse_spec(spec: str) -> tuple[str, Optional[str]]:
    """``"pr_merged:o/r#1"`` -> ``("pr_merged", "o/r#1")``. A ``time`` wait is not a spec: it is a due date."""
    kind, _, target = str(spec or "").strip().partition(":")
    if kind == "time":
        raise WaitRefused("a time wait is given as a wake time (until / wake_at), not as a spec")
    return kind, _target(kind, target)


def open_wait(conn: sqlite3.Connection, task_id: str, *, scope: str, kind: str, target: Optional[str] = None,
              on_actor: Optional[str] = None, release_by: str = "auto", due_at: Optional[int] = None,
              resume_status: Optional[str] = None, reason: Optional[str] = None, source: str = "declared",
              event_id: Optional[int] = None, run_id: Optional[int] = None, opened_by: Optional[str] = None) -> int:
    # A review can precede PR publication or have no PR at all. Keep declared specs strict.
    if not (source in ('event', 'backfill') and scope == 'review' and _ONLY_SCOPE.get(kind) == scope and target is None):
        target = _target(kind, target)
    if scope not in SCOPES or release_by not in RELEASE_BY:
        raise WaitRefused(f"unknown scope {scope!r} or release_by {release_by!r}")
    if _ONLY_SCOPE.get(kind, scope) != scope:
        raise WaitRefused(f"wait kind {kind!r} belongs to scope {_ONLY_SCOPE[kind]!r}, not {scope!r}")
    if kind == "time" and due_at is None:
        raise WaitRefused("wait kind 'time' needs due_at")
    cur = conn.execute(
        "INSERT INTO task_waits (task_id, scope, kind, target, on_actor, release_by, due_at, resume_status, reason, "
        "source, opened_event_id, opened_run_id, opened_by, opened_at) SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? "
        "WHERE NOT EXISTS (SELECT 1 FROM task_waits WHERE task_id=? AND state='open' AND scope=? "
        "AND kind=? AND target IS ? AND due_at IS ? AND on_actor IS ?)",
        (task_id, scope, kind, target, on_actor, release_by, due_at, resume_status, reason, source, event_id, run_id,
         opened_by, int(time.time()), task_id, scope, kind, target, due_at, on_actor))
    if cur.rowcount:
        return cur.lastrowid
    wid = conn.execute("SELECT id FROM task_waits WHERE task_id=? AND state='open' AND scope=? "
                       "AND kind=? AND target IS ? AND due_at IS ? AND on_actor IS ?",
                       (task_id, scope, kind, target, due_at, on_actor)).fetchone()[0]
    if source == 'declared':   # the board had read the same wait from an event: from now on it is the caller's
        conn.execute("UPDATE task_waits SET source='declared' WHERE id=? AND source IN ('event','backfill')", (wid,))
    return wid


def close_waits(conn: sqlite3.Connection, task_id: str, *, state: str, closed_by: Optional[str] = None,
                evidence: Optional[str] = None, ids: Optional[Iterable[int]] = None, scope: Optional[str] = None,
                kind: Optional[str] = None) -> int:
    """Close the card's open waits that match every given filter; returns how many."""
    if not task_id or not task_id.strip():
        raise WaitRefused("closing waits requires a card id")
    if state not in STATES[1:]:
        raise WaitRefused(f"a wait closes as one of {', '.join(STATES[1:])} (got {state!r})")
    where, args = _filters(task_id=task_id, scope=scope, kind=kind)
    if ids is not None:
        ids = list(ids)
        where += f" AND id IN ({', '.join('?' * len(ids))})"
        args += ids
    return conn.execute(f"UPDATE task_waits SET state = ?, closed_at = ?, closed_by = ?, evidence = ? {where}",
                        (state, int(time.time()), closed_by, evidence, *args)).rowcount


def _filters(**given) -> tuple[str, list]:
    given = {k: v for k, v in given.items() if v is not None}
    return "WHERE state = 'open'" + "".join(f" AND {k} = ?" for k in given), list(given.values())


def open_waits(conn: sqlite3.Connection, task_id: str, *, scope: Optional[str] = None) -> tuple[Wait, ...]:
    """Oldest first. ``()`` means none is open; a table that cannot be read raises ``RecordsUnreadable``."""
    return _read_open(conn, task_id=task_id, scope=scope)


def find_open(conn: sqlite3.Connection, *, kind=None, scope=None) -> tuple[Wait, ...]:
    """Board-wide open waits, with the same fail-closed contract as open_waits."""
    return _read_open(conn, kind=kind, scope=scope)


def _read_open(conn, **filters):
    where, args = _filters(**filters)
    try:
        cur = conn.execute(f"SELECT * FROM task_waits {where} ORDER BY id", args)
        names = [col[0] for col in cur.description]
        return tuple(records.typed(Wait, names, row) for row in cur)
    except (sqlite3.Error, TypeError) as exc:
        error = records.RecordsAbsent if 'no such table' in str(exc) else records.RecordsUnreadable
        raise error(str(exc)) from exc


PARKED = ('blocked', 'scheduled')
OPENERS = (*PARKED, 'gave_up', 'schedule_wake_set', 'block_loop_detected')
_EXITS = {'unblocked', 'promoted', 'promoted_manual', 'requeued', 'claimed', 'archived', 'completed',
          'dependency_wait', 'review_requested', 'reopened', 'demoted', 'changes_requested'}
_UNKNOWN = [('unknown', None, None)]
START_HOLD = ('start_hold', None, None)
_OPERATOR = {'start_hold', 'breaker', 'unknown', 'ruling', 'person_step', 'external', 'capability'}


def _predicate(spec, at):
    kind, _, arg = spec.strip().partition(':')
    if kind == 'after':
        match = re.fullmatch(r'\+?(\d{1,10})([smhd])', arg)
        if match:
            return 'time', None, at + int(match[1]) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[match[2]]
    if kind in ('after', 'time'):
        due = int(arg) if re.fullmatch(r'\d{1,10}', arg) else parse_until_iso(arg)
        if due is not None:
            return 'time', None, due
    elif kind == 'ruling' and arg.strip():
        # A question id can be followed by a sentence explaining the block.
        return kind, _target(kind, arg.split()[0].rstrip('.,;')), None
    elif kind not in _ONLY_SCOPE and kind not in ('start_hold', 'host_load'):
        return (*parse_spec(spec), None)
    raise WaitRefused('invalid park predicate')


def creation_hold(data):
    # The reason alone is caller-controlled. Only pre-tag creation events
    # lack every explicit block provenance field.
    explicit = {'kind', 'source_status', 'recurrences', 'classified_in_place',
                'requested_kind', 'rekind_reason'}
    return data.get('source') == 'initial_status' or (
        data.get('reason') == 'created with initial_status=blocked' and explicit.isdisjoint(data)
    )


def _given(data, name='waits'):
    return [(kind, _target(kind, target), None) for kind, target in data.get(name) or ()]


def _source(spec, data, projected):
    """A caller's wait gates the card's timer. A predicate read from its text (`text_waits`) is an early exit."""
    return 'declared' if spec in _given(data) and spec not in _given(data, 'text_waits') else projected


def _asks(specs):
    return any(name in ('ruling', 'person_step') for name, _, _ in specs)


def _asks_operator(data):
    # A dependency ask without an open parent is stored as needs_input, but waits on time, not on an answer.
    return data.get('kind') == 'needs_input' and data.get('rekind_reason') != 'no_open_parent'


def _triage_specs(kind, data, at):
    """A question outlives the move to triage, by the loop breaker or by hand. A hold does not."""
    questions = [spec for spec in _text_specs(at, data.get('reason')) if _asks([spec])]
    specs = list(dict.fromkeys(questions + _given(data)))
    if 'needs_input' in (data.get('kind'), data.get('block_kind')) and not _asks(specs):
        specs.append(('person_step', 'triage' if kind == 'block_loop_detected' else 'needs_input', None))
    return specs


def _specs(kind, data, body, at):
    from hermes_cli.kanban_lifecycle_guards import body_event

    if kind == 'block_loop_detected':
        return _triage_specs(kind, data, at)
    if data.get('waits'):
        given, read = _given(data), _given(data, 'text_waits')
        if kind == 'schedule_wake_set' and data.get('kind') == 'deferred':
            # The event carries the declared waits only. The reason of the deferral stays in force beside them.
            return list(dict.fromkeys([*given, *_early_exits(at, data.get('reason'), body)]))
        # A park without a date follows the event line of its body, as the sweep does, also after an edit.
        event = body_event(body) if kind == 'scheduled' and read and type(data.get('until')) is not int else None
        return [('event', event, None), *(spec for spec in given if spec not in read)] if event else given
    if kind == 'blocked' and creation_hold(data):
        return [START_HOLD]
    if kind == 'gave_up':
        specs = [('breaker', data.get('trigger_outcome') or 'gave_up', None)]
        if data.get('block_kind') == 'needs_input':
            specs.append(('person_step', 'needs_input', None))
        return specs
    wake = {'scheduled': 'until', 'schedule_wake_set': 'wake_at'}.get(kind)
    if wake and type(data.get(wake)) is int:
        exits = _early_exits(at, data.get('reason'), body) if data.get('kind') == 'deferred' else []
        return [('time', None, data[wake]), *exits]
    specs = _text_specs(at, data.get('reason'))
    if kind == 'scheduled' and not specs:
        # Only a card scheduled without a date waits on its body. No reader releases a blocked card on it.
        event = body_event(body)
        specs = [('event', event, None)] if event else []
    if kind == 'blocked' and data.get('kind') == 'transient' and HOST_TRANSIENT_REASON_RE.search(data.get('reason') or ''):
        return [('host_load', None, None), *specs]
    if not specs and _asks_operator(data):
        return [('person_step', 'needs_input', None)]
    return specs or _UNKNOWN


# ``unblock_when: <kind>:<arg>`` in a block reason (grammar owner:
# hermes-home scripts/lib/unblock_when.py; the last one wins). A marker that
# starts its line is a declaration even when its predicate is empty or not
# ``kind:arg``: it overrides an earlier predicate and reads as invalid, so the
# card stays blocked (Prism ed7411c110b4 / b19e1766fad2 r2). A marker inside a
# sentence counts only with a ``kind:arg`` predicate, so a prose mention ("an
# unblock_when: field") never overrides a real one (Prism b19e1766fad2 r1). An
# unquoted empty marker that ends its line ("Correction: unblock_when:") is no
# mention: it takes the earlier predicate back (Prism 8ace31ed78dc).
MARKER_RE = re.compile(
    r"(?<![\w-])unblock_when[ \t]*:[*_]*[ \t]*`?([^\s`]*)",
    re.IGNORECASE,
)
_PREDICATE_RE = re.compile(r"[A-Za-z_]+:\S+")
_LINE_LEAD = " \t`*>-"
# A span closes on a run of the same length. An escaped backtick opens none, and neither does a run that never closes.
_CODE_SPAN = re.compile(r"\\[\\`]|(`+)(?!`).+?(?<!`)\1(?!`)|`+", re.DOTALL)


def _joined(above: str, below: str) -> bool:
    """Whether two lines are of one paragraph. A code span can run on from one to the other, never past that."""
    if any(not line.strip() or _FENCE.match(line) or _OWN_BLOCK.fullmatch(line.rstrip()) for line in (above, below)):
        return False
    return not _ITEM.match(below) and above.lstrip().startswith(">") == below.lstrip().startswith(">")


def _in_code_span(text: str, at: int) -> bool:
    lines = text.split("\n")
    first = last = text.count("\n", 0, at)
    while first and _joined(lines[first - 1], lines[first]):
        first -= 1
    while last + 1 < len(lines) and _joined(lines[last], lines[last + 1]):
        last += 1
    at -= sum(len(line) + 1 for line in lines[:first])
    return any(span[1] and span.start() < at < span.end() for span in _CODE_SPAN.finditer("\n".join(lines[first:last + 1])))


def declares(m: re.Match) -> bool:
    """Whether this ``MARKER_RE`` match is a declaration, not a mention in a sentence."""
    head = m.string[m.string.rfind("\n", 0, m.start()) + 1:m.start()]
    tail = m.string[m.end():].partition("\n")[0]
    if _PREDICATE_RE.fullmatch(m[1]) or not head.strip(_LINE_LEAD):
        return True
    if m[1] or tail.strip(" \t\r*_"):
        return False
    return not _in_code_span(m.string, m.start())


# One marker anywhere in the text, as the PR gate and the unblock_when sweep (hermes-home scripts/lib/unblock_when.py)
# find it. Those two act on the last marker of a block reason, wherever it stands on its line.
_FENCE = re.compile(r'\s*(`{3,}(?=[^`]*$)|~{3,})')   # a backtick after the opening run makes it inline code
_RULE = r'(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}'
_ITEM = re.compile(rf'(?!\s*(?:{_RULE})$)\s*(?:[-*+]|\d{{1,9}}[.)])\s+')   # "* * *" is a rule, not a list
# A heading, an underline or a rule is a block of its own: an indented line right after it is code.
_OWN_BLOCK = re.compile(rf'\s*(?:#{{1,6}}(?:\s.*)?|=+|--\s*|{_RULE})')
# Kinds whose trailing punctuation may belong to the target: the sweep refuses such a token, so nobody acts on it.
_FREEFORM = ('episode_closed', 'router_health')


def _unwrap(text, before):
    """``text`` without the ``*`` or ``**`` that closes an emphasis opened in ``before``."""
    mark = '**' if before.count('**') % 2 else '*' if before.count('*') % 2 else ''
    closed = mark and re.fullmatch(r'(.*?)' + re.escape(mark) + r'([^\w*]*)', text)
    return closed[1] + closed[2] if closed else text


def _markers(text):
    """``(predicate, rest of its line, starts the line)`` of each marker outside quotes and code blocks, and None for a
    line of other words, which ends a list."""
    fence, item, opens = None, 0, True   # item: where the text of the open list item starts; opens: code may start here
    lines = textwrap.dedent((text or '').expandtabs(4)).splitlines()
    text, end = '\n'.join(lines), -1
    for line in lines:
        start, end = end + 1, end + 1 + len(line)   # where the line stands in ``text``
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence, opens = None, True
            continue
        if not line.strip():
            opens = True
            continue
        indent = len(line) - len(line.lstrip())
        if indent < item:
            item = 0
        if opens and indent >= item + 4:
            continue
        bullet = _ITEM.match(line)
        if bullet:
            item = bullet.end()
        inner = line[bullet.end():] if bullet else line
        opens = bool(_OWN_BLOCK.fullmatch(inner))
        mark = _FENCE.match(inner)
        if mark:
            fence = mark[1]
            continue
        if inner.lstrip().startswith('>'):
            continue
        found = False
        for m in MARKER_RE.finditer(text, start, end):
            if declares(m):
                found = True
                before = text[start + (bullet.end() if bullet else 0):m.start(1)]
                yield (_unwrap(m[1], before), _unwrap(text[m.start(1):end].strip(), before),
                       not text[start:m.start()].strip(_LINE_LEAD))
        if not found:
            yield None


def _declared_specs(text):
    """The predicates in force: the last marker, with the line-start declarations directly before it. A bare or
    sentence-inner marker replaces what stood before it."""
    out, listed = [], False
    for mark in _markers(text):
        if mark is None:
            listed = False
            continue
        spec, rest, starts = mark
        if not (starts and listed and spec):
            out = []
        listed = bool(starts and spec)
        kind = spec.partition(':')[0].lower()
        if kind in ('external', 'person_step', 'capability', 'job'):
            spec = rest.rstrip('`')   # not in the sweep's grammar; a person reads the words
        else:
            token = spec.rstrip('.,;:\'"')
            for close, opened in (')(', ']['):
                while token.endswith(close) and token.count(close) > token.count(opened):
                    token = token[:-1].rstrip('.,;:\'"')
            spec = '' if token != spec and kind in _FREEFORM else token
        out.append(kind + spec[len(kind):] if spec else '')
    return out


def _text_specs(at, reason):
    """What a text declares. ``pr_merged:`` names the merge. Only a reason that itself says deploy, or names the deploy
    tree, waits for the deployment: a path in the card's body is no condition (t_6688a0d1)."""
    from hermes_cli.kanban_pr_gate import _deploy_checks, PrRef

    out = []
    for name, target, due in _declared(at, reason):
        if name == 'pr_merged':
            repo, number = target.rsplit('#', 1)
            if _deploy_checks([PrRef(repo, int(number))], reason=_PR_RE.sub(' ', reason), body=None):
                name = 'pr_deployed'
        out.append((name, target, due))
    return out


def _declared(at, text):
    """The predicates of a text as they are written."""
    out = []
    for spec in _declared_specs(text):
        try:
            out.append(_predicate(spec, at))
        except WaitRefused:
            out.extend(_UNKNOWN)
    return out


def add_text_waits(declared, reason, body, *, deferred):
    """Add what the reason of a park declares beside its ``--wait``."""
    from hermes_cli.kanban_db import BlockRefused

    now = int(time.time())
    said = _text_specs(now, reason)
    if any(due is not None or name == 'unknown' for name, _, due in said):
        raise BlockRefused('cannot combine --wait with an invalid or timed unblock_when line')
    for name, target, _ in _early_exits(now, reason, body) if deferred else said:
        if (name, target) not in declared['waits']:
            declared['waits'].append((name, target))
            declared.setdefault('text_waits', []).append((name, target))


def _early_exits(at, reason, body):
    """What lifts a deferred park before its date. The sweep leaves a second clock and an unreadable predicate to the
    date. A deferral may name a condition that a machine can check in the body; a ruling there is prose. The sweep alone
    releases a deferral early, and on the merge: it has no probe for a deployment."""
    said = _declared(at, reason)
    return [spec for spec in said or _declared(at, body)
            if spec[0] not in ('time', 'unknown') and (said or spec[0] != 'ruling')]


def _counter_only(data):
    return 'effective_limit' in data and not data.get('sticky') and not data.get('block_kind')


def _parked_with(conn, task_id, eid, kind, data):
    """A new wake time moves the date of a deferral and leaves its reason in force, as the sweep reads it."""
    if kind != 'schedule_wake_set':
        return data
    row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND +kind='scheduled' AND id<? "
                       'ORDER BY id DESC LIMIT 1', (task_id, eid)).fetchone()
    try:
        parked = json.loads(row[0] or '{}') if row else {}
    except ValueError:
        parked = {}
    if not isinstance(parked, dict) or parked.get('kind') != 'deferred':
        return data   # tasks.block_kind can still name an older park; the park's own event says what this one is
    return {**data, 'kind': 'deferred', 'reason': parked.get('reason')}


def _operator_hold(name, data):
    from hermes_cli.kanban_pr_gate import owner_holds_unblock

    if name == 'breaker':
        return bool(data.get('block_kind'))
    return name in _OPERATOR or (name in ('pr_merged', 'pr_deployed') and owner_holds_unblock(data.get('reason')))


# W1 projected merge waits without operator/deploy constraints. Only trust
# projected rows opened by the corrected writer, never parse prose at gate time.
_PR_WRITER = 'pr_wait_projection'


def _legacy_pr(name, source, opener):
    return name in ('pr_merged', 'pr_deployed') and source in ('event', 'backfill') and opener != _PR_WRITER


def _open(conn, task_id, specs, data, event_id, run_id, source):
    for name, target, due in specs:
        wid = open_wait(conn, task_id, scope='park', kind=name, target=target, due_at=due,
                  on_actor=ASKED if _asks_operator(data) or _asks([(name, target, due)]) else None,
                  reason=data.get('reason', data.get('error')), resume_status=data.get('source_status'),
                  release_by='operator' if _operator_hold(name, data) else 'auto',
                  source=_source((name, target, due), data, source), event_id=event_id, run_id=run_id,
                  opened_by=_PR_WRITER if name in ('pr_merged', 'pr_deployed') else None)
        # Keep provenance across pruning without imposing a second, sticky limit.
        if name == 'breaker' and _counter_only(data):
            close_waits(conn, task_id, ids=[wid], state='released', closed_by='retry_limit')
        if source == 'backfill' and event_id is not None:
            conn.execute('UPDATE task_waits SET opened_at=(SELECT created_at FROM task_events WHERE id=?) WHERE id=?',
                         (event_id, wid))


def card_turn(conn: sqlite3.Connection, task_id: str) -> Optional[Wait]:
    return next(iter(open_waits(conn, task_id, scope='review')), None)


def _review_prs(conn, args):
    first = {}
    for tid, repo, number, ended in conn.execute(
            "SELECT task_id,repo,number,ended_at FROM card_prs WHERE role='implements' "
            "AND (ended_at IS NULL OR end_reason='merged') "
            "AND task_id IN (SELECT value FROM json_each(?)) "
            "ORDER BY ended_at IS NOT NULL,id", args):
        first.setdefault(tid, (repo, number, ended))
    return first


def _approved(conn, task_id, repo, number):
    from hermes_cli import kanban_records_reviews as reviews

    # D1 clears the head when an approval is invalidated by its own comment.
    verdict = conn.execute(
        "SELECT v.verdict,v.head_sha,c.id,c.open_event,c.opened_at FROM pr_verdicts v "
        "JOIN review_cycles c ON c.id=v.cycle_id AND c.task_id=v.task_id "
        "WHERE v.task_id=? AND c.closed_at IS NULL AND v.verdict IN ('approve','changes_requested') "
        "AND (? IS NULL OR (v.repo IS NULL AND v.number IS NULL) OR (v.repo=? AND v.number=?)) "
        "ORDER BY v.id DESC LIMIT 1", (task_id, repo, repo, number)).fetchone()
    if not verdict or verdict[0] != 'approve' or not verdict[1]:
        return False
    # A switch-off or raw exit can leave D1's cycle open. Use its read-only
    # episode checks, never its mutating cycle repair during a preview.
    seen = reviews._seen(conn, task_id)
    after = verdict[3] or 0
    return not (reviews._ended_by_event(conn, task_id, after, seen.event)
                or reviews._entered_again(conn, task_id, after, seen.event)
                or reviews._ended_raw(conn, task_id, verdict[2:], seen)
                or _held(conn, task_id, repo, number, verdict[1]))


def _held(conn, task_id, repo, number, head):
    """An approval with ``hold: true`` keeps the turn with its reviewer: nothing lands at this head until it is lifted."""
    from hermes_cli.kanban_records_pr_state import _matches

    return any(not held or _matches(held, head) for held, in conn.execute(
        "SELECT held_head FROM pr_holds WHERE ((repo=? AND number=?) OR (task_id=? AND (? IS NULL OR repo IS NULL))) "
        "AND blocks='all' AND lifted_at IS NULL", (repo, number, task_id, repo)))


def _review_spec(conn, task_id, reviewer, prs):
    from hermes_cli.kanban_db import is_review_hold_assignee

    repo, number, ended = prs.get(task_id, (None, None, None))
    target = f'{repo}#{number}' if repo else None
    if ended is not None and conn.execute(
            "SELECT 1 FROM close_conditions WHERE task_id=? AND kind='evidence' AND state='open'",
            (task_id,)).fetchone():
        return 'live_evidence', target, None
    # After merge the review lane owns final closure, not the lander.
    if ended is None and _approved(conn, task_id, repo, number):
        return 'land', target, None
    if is_review_hold_assignee(reviewer):
        return 'checks', target, None
    return 'verdict', target, reviewer


def _holds_turn(current, spec):
    # During handoff both waits must survive until the caller closes checks by id.
    # Approval, evidence and a change of PR still advance the projection.
    kind, target, _ = spec
    return kind == 'verdict' and mode() == 'on' and any(
        w.kind == 'checks' and w.target and (not target or w.target == target) for w in current)


def _declared_turn(current, spec, reroute):
    """The verdict an operator declared, while a verdict is what the review waits for. It outlives events and repairs.
    A hand-over to somebody else (a new review request, an assignment) is the newer decision and replaces it."""
    kind, target, actor = spec
    if kind != 'verdict':
        return ()
    return [w for w in current if w.source == 'declared' and w.kind == 'verdict' and (
        not reroute or (w.on_actor == actor and (not target or w.target == target)))]


def _was_reviewed(conn, task_id, since):
    """Whether the review a wait was declared for has ended: the card left review for work or for good. A park keeps it."""
    # A changes request leaves from the reviewer's run: only its event says that the review ended. A send-back also
    # reaches a card that no review has let go: one in flight, or one still waiting for its first review. It ends only
    # a review that the card had left by then.
    return conn.execute("WITH said AS (SELECT kind,created_at,json_extract(payload,'$.delivery') AS delivery FROM task_events "
                        "WHERE task_id=?1 AND kind IN ('changes_requested','sendback') AND created_at>?2) "
                        "SELECT 1 FROM said WHERE kind='changes_requested' UNION ALL "
                        "SELECT 1 FROM task_status_audit WHERE task_id=?1 AND old_status='review' AND changed_at>=?2 "
                        "AND (new_status NOT IN ('review','running','blocked','scheduled','todo','triage') "
                        "OR EXISTS (SELECT 1 FROM said WHERE kind='sendback' AND delivery='requeued' AND created_at>=changed_at)) LIMIT 1",
                        (task_id, since)).fetchone() is not None


def supersede_projected(conn, task_id, declared_id):
    """A declared verdict is the turn from the moment it is declared, not from the card's next event."""
    projected = [w.id for w in open_waits(conn, task_id, scope='review') if w.kind == 'verdict' and w.id != declared_id]
    if projected:
        close_waits(conn, task_id, ids=projected, state='withdrawn', evidence=f'superseded by wait {declared_id}')


def _review(conn, task_id, status, *, apply, event_id=None, run_id=None, reviewer=None, prs=None, reroute=False):
    from hermes_cli import kanban_db as kb

    current = open_waits(conn, task_id, scope='review')
    if status != 'review' and not (status == 'running' and kb._retry_status_for_run(conn, task_id) == 'review'):
        # An operator can declare a verdict before review: that is not an exit. It ends with the review it was for.
        if status is not None:
            # A review parked for a while resumes on whoever the card is handed to meanwhile.
            handed = reroute and status in PARKED and kb._resume_status_from_events(conn, task_id) == 'review'
            if handed and apply:
                close_waits(conn, task_id, ids=[w.id for w in current if w.source == 'declared'], state='withdrawn',
                            evidence='superseded: the parked review was handed over')
            current = [w for w in current if w.source != 'declared' or handed or (
                status in ('done', 'archived') or status not in (*PARKED, 'todo', 'triage')
                and _was_reviewed(conn, task_id, w.opened_at))]
        if not current:
            return False
        if apply:
            close_waits(conn, task_id, ids=[w.id for w in current], state='released')
        return True
    if reviewer is None:
        task = kb.get_task(conn, task_id)
        if task is None:
            return False
        reviewer = task.assignee
    if prs is None:
        prs = _review_prs(conn, (json.dumps([task_id]),))
    spec = _review_spec(conn, task_id, reviewer, prs)
    if not reroute and _holds_turn(current, spec):
        return False
    kind, target, actor = spec
    ended = [w for w in current if w.source == 'declared' and _was_reviewed(conn, task_id, w.opened_at)]
    if not ended and target is None and len(current) == 1 and (current[0].kind, current[0].on_actor) == (kind, actor):
        # No PR record names the PR (records.prs off, or not linked yet). What the wait already says stands.
        return False
    kept = [w for w in _declared_turn(current, spec, reroute) if w not in ended]
    drop = [w for w in current if w not in kept]
    if kept and not drop or not (kept or ended) and [(w.kind, w.target, w.on_actor) for w in current] == [spec]:
        return False
    if apply:
        replaced = [w.id for w in drop if w.source == 'declared' and kind == 'verdict'] if not kept else [w.id for w in drop]
        if replaced:
            close_waits(conn, task_id, ids=replaced, state='withdrawn',
                        evidence=f'superseded: the review waits on {(kept[0].on_actor if kept else actor) or "nobody named"}')
        close_waits(conn, task_id, ids=[w.id for w in drop], state='satisfied')
        if not kept:
            open_wait(conn, task_id, scope='review', kind=kind, target=target, on_actor=actor,
                      source='event' if event_id is not None else 'backfill', event_id=event_id, run_id=run_id)
    return True


def _repair_reviews(conn, candidates, apply):
    board = candidates is None
    if board:
        candidates = {w.task_id for w in find_open(conn, scope='review')}
    cards = conn.execute("SELECT id,status,assignee FROM tasks WHERE id IN (SELECT value FROM json_each(?)) "
                         "OR (? AND status IN ('review','running')) ORDER BY id",
                         (json.dumps(list(candidates)), board)).fetchall()
    prs = _review_prs(conn, (json.dumps([tid for tid, _, _ in cards]),)) if cards else {}
    return [tid for tid, status, assignee in cards
            if _review(conn, tid, status, apply=apply, reviewer=assignee, prs=prs)]


def _overlap_targets(data):
    """The cards a hold names; () for a hold without usable targets, which stays on the event fallback."""
    hits = data.get('overlaps')
    ids = [hit.get('id') if isinstance(hit, dict) else None for hit in hits] if isinstance(hits, list) else []
    return ids if all(isinstance(tid, str) and tid for tid in ids) else ()


def open_overlap(conn, task_id, event_id, data):
    # Supersede the previous event; each matched card is a distinct target.
    targets = _overlap_targets(data)
    if not targets:
        return
    close_waits(conn, task_id, scope='spawn', kind='overlap', state='withdrawn')
    for target in targets:
        open_wait(conn, task_id, scope='spawn', kind='overlap', target=target,
                  due_at=int(data['hold_until']), event_id=event_id, source='event')


def spawn_deadline(conn, task_id, rows, now, kinds, writable):
    """Trust projected holds even after pruning. Only import unrepresented events (until Z1)."""
    from . import kanban_overlap as overlap
    from .kanban_db_connect import write_txn

    active = [r for r in rows if r.kind == 'overlap']
    current = active[-1] if active else None
    if current and not isinstance(current.due_at, int):
        raise records.RecordsUnreadable('overlap wait missing deadline')
    projected = (current.opened_event_id or 0, current.due_at) if current else None
    event = {}
    until = overlap.overlap_hold_until(conn, task_id, kinds, projected=projected, detail=event)
    if event and until is not None and until > now:
        if _represented(conn, task_id, event['event_id']):
            return None
        if writable and _overlap_targets(event['data']):
            with write_txn(conn, allow_nested=True):
                # Do not resurrect a hold released while we waited for the writer.
                latest = {}
                if overlap.overlap_hold_until(conn, task_id, kinds, detail=latest) != until or latest != event:
                    raise records.RecordsUnreadable('overlap changed during backfill')
                if _represented(conn, task_id, event['event_id']):
                    return None
                open_overlap(conn, task_id, event['event_id'], event['data'])
        return until
    if current and writable and (until is None or until <= now):
        close_waits(conn, task_id, ids=[r.id for r in active], state='released' if until is None else 'satisfied')
    return until if until is not None and until > now else None


def _represented(conn, task_id, event_id):
    # Even a closed wait supersedes older holds left behind by event pruning. A withdrawn one decided nothing: the
    # card left ready, and the hold counts again if it is back before its end.
    return conn.execute("SELECT 1 FROM task_waits WHERE task_id=? AND scope='spawn' AND kind='overlap' "
                        "AND state!='withdrawn' AND opened_event_id>=? LIMIT 1", (task_id, event_id)).fetchone()


def sync_spawn(conn, task_id, rows, hold):
    """Run and PR ownership are live facts. Only write on a change, never per tick."""
    from .kanban_db_connect import write_txn

    active = [r for r in rows if r.kind in ('cooldown', 'pr_owner')]
    if not hold and not active:
        return
    if hold and any((r.kind, r.target, r.due_at) == (hold['kind'], hold['target'], hold.get('due_at'))
                    for r in active):
        return
    with write_txn(conn, allow_nested=True):
        if active:
            close_waits(conn, task_id, ids=[r.id for r in active], state='satisfied')
        if hold:
            open_wait(conn, task_id, scope='spawn', source='trigger', **hold)


def _project(conn, fn, *args):
    switch = mode()
    if switch == 'off':
        return
    if switch == 'on':
        fn(conn, *args)
        return
    conn.execute('SAVEPOINT shadow_waits')
    try:
        fn(conn, *args)
    except Exception as exc:  # health: allow BLE001 -- a failed shadow must not reject the board write
        conn.execute('ROLLBACK TO shadow_waits')
        records.failed('waits', exc)
    finally:
        conn.execute('RELEASE shadow_waits')


# unblock_task owns its IMMEDIATE transaction. Check the gate's evidence inside
# that transaction, before the ordinary exit projection releases all park rows.
_pr_release = ContextVar('pr_release', default=None)


@contextmanager
def pr_release(conn, task_id, expected):
    token = _pr_release.set((conn, task_id, expected))
    try:
        yield
    finally:
        _pr_release.reset(token)


def on_event(conn, task_id, kind, payload, *, event_id, run_id, landing=None):
    if kind == 'attachment_read':
        return      # an audit row: reading a file neither satisfies nor moves a wait (t_4948f32a)
    release = _pr_release.get()
    if release and release[:2] == (conn, task_id) and kind == 'unblocked':
        expected = release[2]
        if mode() != 'on' or open_waits(conn, task_id) != expected:
            raise WaitRefused('waits changed during PR gate evaluation')
        close_waits(conn, task_id, state='satisfied', ids=[w.id for w in expected], closed_by='pr_gate')
    _project(conn, _event, task_id, kind, payload, event_id, run_id, landing)


def _can_move_turn(conn, comment_id):
    """Only a review record, a send-back in words or a hold line in a comment changes a verdict or a hold. Any other
    comment costs one read by id."""
    from hermes_cli.kanban_records_reviews import _PROSE   # what the verdict writer itself reads as a send-back

    row = conn.execute('SELECT body FROM task_comments WHERE id=?', (comment_id,)).fetchone() if comment_id else None
    return row is None or bool(re.search('review_coverage|merge-hold', row[0] or '', re.I) or _PROSE.search(row[0] or ''))


def _event(conn, task_id, kind, data, event_id, run_id, landing):
    data = data if isinstance(data, dict) else {}
    from . import kanban_db as kb, kanban_overlap as overlap

    if (kind == overlap.OVERLAP_EVENT and isinstance(data.get('hold_until'), (int, float))
            and not isinstance(data['hold_until'], bool)):
        open_overlap(conn, task_id, event_id, data)
    elif kind in kb._RESPAWN_GUARD_OPERATOR_REQUEUE_KINDS:
        # Requeue can precede the first guard after cutover. Persist the release
        # even if the requeue event itself is pruned before the hold event.
        event = {}
        until = overlap.overlap_hold_until(conn, task_id, (), detail=event)
        if until and until > time.time() and not _represented(conn, task_id, event['event_id']):
            open_overlap(conn, task_id, event['event_id'], event['data'])
        close_waits(conn, task_id, scope='spawn', kind='overlap', state='released')
    elif kind == 'respawn_guarded' and data.get('reason') == 'pr_owner_busy' and data.get('owner'):
        sync_spawn(conn, task_id, open_waits(conn, task_id, scope='spawn'),
                   dict(kind='pr_owner', target=data['owner']))
    elif kind == 'pr_owner_reassigned' and data.get('to') == task_id:
        active = open_waits(conn, task_id, scope='spawn')
        close_waits(conn, task_id, ids=[r.id for r in active if r.kind == 'cooldown' or
                                       (r.kind == 'pr_owner' and r.target == data.get('from'))], state='satisfied')
    status = landing or data.get('status_after') or data.get('status')
    if not status or kind in OPENERS:
        row = conn.execute('SELECT status, body FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            return
        status = status or row[0]
    if kind == 'assigned' and data.get('assignee') and data.get('assignee') != data.get('from'):
        # tasks.block_kind persists across unblocks for recurrence tracking.
        automatic = [w.id for w in park(conn, task_id) if w.kind == 'breaker' and w.release_by == 'auto']
        if automatic:
            close_waits(conn, task_id, ids=automatic, state='released', closed_by='assigned')
    if kind != 'commented' or _can_move_turn(conn, data.get('comment_id')):
        _review(conn, task_id, None if kind == 'changes_requested' else status, apply=True,
                reroute=(kind == 'assigned' and data.get('assignee') != data.get('from')) or kind == 'review_requested' or (
                    kind == 'completion_routed_to_review' and mode() != 'on'),
                event_id=event_id, run_id=run_id, reviewer=data.get('reviewer') if kind == 'review_requested' else None)
    if status != 'ready':
        close_waits(conn, task_id, scope='spawn', kind='overlap', state='withdrawn')
        close_waits(conn, task_id, scope='spawn', state='released')
    if status not in PARKED and status != 'triage':
        close_waits(conn, task_id, scope='park', state='released')
    elif kind in OPENERS:
        at = conn.execute('SELECT created_at FROM task_events WHERE id=?', (event_id,)).fetchone()[0]
        if kind == 'blocked' and data.get('auto'):
            _, kind, data, _, _ = _current(conn, task_id, None)
        data = _parked_with(conn, task_id, event_id, kind, data)
        specs = _specs(kind, data, row[1], at)
        kept = set(_kept_holds(conn, task_id, specs)) if status in PARKED else set()
        if kept:
            specs = [spec for spec in specs if spec != START_HOLD]
        if kind == 'scheduled' and data.get('waits') and len(specs) == 1 and specs[0][0] == 'event':
            wid = open_wait(conn, task_id, scope='park', kind='event', target=specs[0][1])
            conn.execute("UPDATE task_waits SET opened_event_id=?, opened_run_id=?, opened_at=?, "
                         "resume_status=?, reason=?, source=? WHERE id=?",
                         (event_id, run_id, at, data.get('source_status'), data.get('reason'),
                          _source(specs[0], data, 'event'), wid))
            close_waits(conn, task_id, scope='park', state='withdrawn',
                        ids=[wait.id for wait in park(conn, task_id) if wait.id != wid and wait.id not in kept])
            return
        carried = set(data.get('carried_wait_ids', ())) if kind == 'schedule_wake_set' else set()
        if carried:
            parked = open_waits(conn, task_id, scope='park')
            retained = {(w.kind, w.target, w.due_at) for w in parked if w.id in carried}
            specs = [spec for spec in specs if spec not in retained]
            close_waits(conn, task_id, state='withdrawn', ids=[w.id for w in parked if w.id not in carried | kept])
        else:
            close_waits(conn, task_id, state='withdrawn', ids=[w.id for w in park(conn, task_id) if w.id not in kept])
        _open(conn, task_id, specs, data, event_id, run_id, 'event')


def _payload(text):
    try:
        data = json.loads(text or '{}')
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _exits(kind, data, parked):
    status = data.get('status_after')
    return status not in parked if status else kind in _EXITS


def _current(conn, task_id, audit):
    # Walk only the suffix since the last park or exit. Event ids order ties; raw SQL has no event id.
    sticky = None
    for eid, kind, payload, at, run in conn.execute(
            "SELECT id,kind,payload,created_at,run_id FROM task_events "
            "WHERE task_id=? AND kind != 'heartbeat' ORDER BY id DESC", (task_id,)):
        data = _payload(payload)
        if sticky:
            # A typed trip emits gave_up then an automatic sticky blocked marker.
            # Keep the marker's provenance but recover the actual trigger outcome.
            if kind == 'gave_up' and data.get('block_kind') == sticky[2].get('kind'):
                return sticky[0], kind, data, sticky[3], sticky[4]
            return sticky
        if _exits(kind, data, (*PARKED, 'triage')):
            break
        if kind in OPENERS:
            if audit and (at < audit[0] or (at == audit[0] and audit[1] == 'unknown')):
                break
            if kind == 'blocked' and data.get('auto'):
                sticky = (eid, kind, data, at, run)
                continue
            return eid, kind, data, at, run
    return sticky or (None, None, {}, None, None)


def _left(conn, task_id, origin, opened):
    """Whether the card left its parks after the event ``origin`` (or, without one, the second ``opened``)."""
    for kind, payload in conn.execute(
            "SELECT kind,payload FROM task_events WHERE task_id=?1 AND kind!='heartbeat' "
            "AND CASE WHEN ?2 IS NULL THEN created_at>?3 ELSE id>?2 END", (task_id, origin, opened)):
        if _exits(kind, _payload(payload), PARKED):
            return True
    # A raw write leaves no event. Without an origin, a move in the same second counts as the one before the wait.
    return conn.execute("SELECT 1 FROM task_status_audit WHERE task_id=? AND new_status IS NOT old_status "
                        "AND new_status NOT IN ('blocked','scheduled') AND changed_at>=? LIMIT 1",
                        (task_id, opened + (origin is None))).fetchone() is not None


def _creation_park(conn, task_id):
    """``(event id, payload, run)`` of the creation hold while no release followed it. A new reason alone parks the card
    again and leaves the hold on: it waits for its operator (t_b4c6350f). See ``_says_when``."""
    for eid, payload, at, run in conn.execute(
            "SELECT id,payload,created_at,run_id FROM task_events WHERE task_id=? AND +kind='blocked' ORDER BY id DESC",
            (task_id,)):
        if creation_hold(data := _payload(payload)):
            return None if _left(conn, task_id, eid, at) else (eid, data, run)
    return None


def _says_when(specs):
    """Whether a park says when the card starts: a date, or a condition that is met without a person. Only an operator
    parks a card that is held since its creation, so this replaces the hold (t_6688a0d1). A question, a busy host or no
    condition does not, and ``--wait start_hold`` beside a date keeps the hold."""
    return START_HOLD not in specs and any(name not in _OPERATOR and name != 'host_load' for name, _, _ in specs)


def _kept_holds(conn, task_id, specs):
    if _says_when(specs):
        return []
    return [w.id for w in park(conn, task_id)
            if w.kind == 'start_hold' and not _left(conn, task_id, w.opened_event_id, w.opened_at)]


def _with_hold(conn, task_id, specs, eid, waits):
    """``(specs, the hold's own park, ids of its rows)`` for a parked card, with the start hold that is still on.
    Done parents release it, so beside another wait it is dropped. Alone it stays: recompute_ready promotes the card."""
    from hermes_cli import kanban_db as kb

    if _says_when(specs):
        return specs, None, ()
    rows = [w[0] for w in waits if w[1] == 'start_hold' and not _left(conn, task_id, w[2], w[3])]
    hold = _creation_park(conn, task_id)
    if (hold or any(w[0] in rows and w[4] == 'open' for w in waits)) and START_HOLD not in specs:
        others = [w[4] for w in waits if w[1] != 'start_hold' and w[2] == eid]
        if eid and (not others or 'open' in others) and kb._parents_release_hold(conn, task_id):
            return specs, None, ()
        specs = [*(specs if eid else ()), START_HOLD]
    return specs, hold, rows


def _repair(conn, task_id, status, body, waits, *, apply):
    # A parked card moved to triage keeps its question: there the episode starts where the card was first parked.
    since = json.dumps([*PARKED, 'triage'] if status == 'triage' else [status])
    audit = conn.execute('SELECT changed_at,source FROM task_status_audit WHERE task_id=?1 '
                         'AND new_status IN (SELECT value FROM json_each(?2)) '
                         "AND COALESCE(old_status,'') NOT IN (SELECT value FROM json_each(?2)) "
                         'ORDER BY id DESC LIMIT 1', (task_id, since)).fetchone()
    eid, kind, data, at, run = _current(conn, task_id, audit)
    data = _parked_with(conn, task_id, eid, kind, data)
    # Retention is not an exit. Preserve the original wait (including a deliberate
    # close) unless a later status transition proves it belongs to an older park.
    if eid is None and any(origin is not None and (not audit or opened > audit[0] or
            (opened == audit[0] and audit[1] != 'unknown')) and not conn.execute(
                'SELECT 1 FROM task_events WHERE id=?', (origin,)).fetchone()
            for _, _, origin, opened, *_ in waits):
        return False
    if status == 'triage':
        specs = _triage_specs(kind, data, at) if eid else []
    else:
        specs = _specs(kind, data, body, at) if eid else _UNKNOWN
    hold, holds = None, ()
    if status in PARKED:
        specs, hold, holds = _with_hold(conn, task_id, specs, eid, waits)
    known = any(name != 'unknown' for name, _, _ in specs)
    replace = []
    missing = set(specs)
    for wid, name, origin, opened, state, target, due, writer, closer, release_by, opener, actor in waits:
        stale = origin != eid if origin is not None else audit and opened < audit[0]
        # A reschedule changes the deadline, not the origin of retained predicates.
        carried = kind == 'schedule_wake_set' and wid in data.get('carried_wait_ids', ())
        if carried or wid in holds:
            stale = False
        if state != 'open':
            # A deliberate close is not a hole. Never resurrect a predicate from this park.
            # A hold that a later park withdrew (no closer, before t_b4c6350f) was not released.
            superseded = closer == 'wait_reconcile' or (wid in holds and state == 'withdrawn' and closer is None)
            if not superseded and not stale and (carried or origin is not None or (eid is None and audit)):
                missing.discard((name, target, due))
        elif (name == 'breaker' and writer in ('event', 'backfill') and kind == 'gave_up'
              and (_counter_only(data) or (not data.get('block_kind') and release_by != 'auto'))):
            replace.append(wid)
        elif stale or (status == 'triage' and not specs) or (writer in ('event', 'backfill') and (name == 'unknown' or eid)
                       and (name, target, due) not in specs):
            replace.append(wid)
        elif release_by == 'auto' and (
                _legacy_pr(name, writer, opener) or (origin is not None and (
                    _operator_hold(name, data) or actor is None and _asks_operator(data)))):
            # Replace W1 projections even when the predicate itself is unchanged.
            replace.append(wid)
        elif not known:
            missing.clear()
        else:
            missing.discard((name, target, due))
    changed = bool(missing or replace)
    if apply:
        if replace:
            # An edited body can later restore the same predicate. This isn't a manual close.
            close_waits(conn, task_id, state='withdrawn', ids=replace, closed_by='wait_reconcile')
        if missing:
            if hold and START_HOLD in missing:
                missing.discard(START_HOLD)
                _open(conn, task_id, [START_HOLD], hold[1], hold[0], hold[2], 'backfill')
            _open(conn, task_id, [spec for spec in specs if spec in missing], data, eid, run, 'backfill')
    return changed


def reconcile(conn, candidates=None, *, apply=True):
    """Preview the board or recheck only the selected cards in the write transaction."""
    # Bind one list even on boards larger than SQLite's parameter limit.
    args = (json.dumps(candidates) if candidates is not None else None,)
    stale = [tid for tid, in conn.execute(
        "SELECT DISTINCT task_id FROM task_waits WHERE state='open' AND scope='park' "
        "AND NOT EXISTS (SELECT 1 FROM tasks WHERE id=task_id AND status IN ('blocked','scheduled','triage')) "
        " AND (?1 IS NULL OR task_id IN (SELECT value FROM json_each(?1))) ORDER BY task_id", args)]
    if apply:
        for tid in stale:
            close_waits(conn, tid, state='released', scope='park')
    # Only open waits are indexed. Group history once rather than scan it for each card.
    by_card = {}
    for tid, *wait in conn.execute(
            "SELECT w.task_id,w.id,w.kind,w.opened_event_id,w.opened_at,w.state,w.target,w.due_at,w.source,"
            "w.closed_by,w.release_by,w.opened_by,w.on_actor "
            "FROM task_waits w JOIN tasks t ON t.id=w.task_id "
            "WHERE w.scope='park' AND t.status IN ('blocked','scheduled','triage')"
            " AND (?1 IS NULL OR w.task_id IN (SELECT value FROM json_each(?1)))", args):
        by_card.setdefault(tid, []).append(wait)
    parked = stale + [tid for tid, status, body in conn.execute(
        "SELECT id,status,body FROM tasks WHERE status IN ('blocked','scheduled','triage')"
        " AND (?1 IS NULL OR id IN (SELECT value FROM json_each(?1))) ORDER BY id", args)
        if _repair(conn, tid, status, body, by_card.get(tid, ()), apply=apply)]
    return list(dict.fromkeys(parked + _repair_reviews(conn, candidates, apply)))


def pending_repairs(conn):
    return [] if mode() == 'off' else reconcile(conn, apply=False)


def repair_tick(conn):
    """The dispatcher's repair of the board's waits. A failure is logged and never stops the tick. False: the switch is
    ``on`` and the rows could not be judged, so no card may move on what they say."""
    from hermes_cli.kanban_db_connect import write_txn

    switch = mode()
    try:
        cards = pending_repairs(conn)
        if cards:
            with write_txn(conn):
                on_tick(conn, cards)
        return True
    except Exception as exc:  # health: allow BLE001 -- a projection fault cannot stop promotions; it is logged
        records.failed('waits', exc, switch)
        if switch == 'on':
            return False
        # A long-lived connection can still carry the previous on-mode trigger.
        # SQLite resolves its table even for unrelated status updates.
        from hermes_cli import kanban_lifecycle_guards
        kanban_lifecycle_guards.install(conn)
        return True


def recheck(conn, task_ids):
    """In ``on``, repair these parked cards inside the caller's transaction before their waits decide: a raw re-park
    has no row until the next tick. False: they could not be judged."""
    if mode() != 'on' or not task_ids:
        return True
    conn.execute('SAVEPOINT recheck_waits')
    try:
        reconcile(conn, task_ids)
        return True
    except Exception as exc:  # health: allow BLE001 -- the caller keeps the cards parked; it is logged
        conn.execute('ROLLBACK TO recheck_waits')
        records.failed('waits', exc, 'on')
        return False
    finally:
        conn.execute('RELEASE recheck_waits')


# The block that puts a card back under its start hold. "waiting for" makes it a wake (kanban_owner_wake).
# ``asks``: it is a question to the operator, so it reaches the subscriber of an operator-homed card too.
PAST_DATE = {'reason': 'its date has passed; waiting for the operator to release the start hold',
             'source': 'initial_status', 'asks': 'release'}


def held_past_date(conn, task_id):
    """What keeps a card from starting on its date, in ``on``: ``start_hold``, ``wait`` or None. next_eligible_at is the
    timer. What the board read from text is an early exit, never an extra gate. A date replaces the creation hold, so
    ``start_hold`` is one declared beside the date."""
    # The rows can be gone (undone while the switch was off): repair them before they answer.
    if not recheck(conn, [task_id]):
        return 'wait'
    parked = park(conn, task_id)
    if any(w.source == 'declared' and w.kind not in ('time', 'start_hold') for w in parked):
        return 'wait'
    return 'start_hold' if any(w.kind == 'start_hold' for w in parked) else None


def on_tick(conn, candidates):
    _project(conn, reconcile, candidates)


def _as_written(target, reason):
    """The PR in the letters the block used: the gate's comment and event name it so. The row holds it lower-cased."""
    found = re.search(re.escape(target) + r'(?!\d)', reason or '', re.I)
    return found[0] if found else target


def pr_cards(conn, contexts=None):
    """Group by card, retaining non-PR and manual holds for the all-clear check."""
    from hermes_cli import kanban_db as kb, kanban_pr_gate as gate

    groups = {}
    try:
        for row in find_open(conn):
            groups.setdefault(row.task_id, []).append(row)
        cards = {}
        for tid, rows in sorted(groups.items()):
            refs = {}
            for row in rows:
                if row.scope == 'park' and row.release_by == 'auto' and row.kind in ('pr_merged', 'pr_deployed'):
                    repo, number = _as_written(_target(row.kind, row.target), row.reason).rsplit('#', 1)
                    refs[row.id] = gate.PrRef(repo, int(number))
            status = kb._task_status(conn, tid) if refs else None
            if status == 'scheduled':
                # Its timer wakes it. Only a declared wait holds the timer back, and this gate is what closes that.
                rows = [row for row in rows if row.id in refs and row.source == 'declared']
                refs = {row.id: refs[row.id] for row in rows}
            if not refs or status not in PARKED:
                continue
            snapshot = tuple(rows)
            if contexts is None or contexts.get(tid) == (snapshot, None):
                cards[tid] = snapshot, refs
        # Edits while projection was off leave even corrected writers stale. Beside an explicit wait, a start hold from
        # that time can have no row yet. The tick repairs both after this gate.
        if cards:
            for tid in reconcile(conn, list(cards), apply=False):
                cards.pop(tid, None)
        return cards
    except (records.RecordsUnreadable, sqlite3.Error, ValueError, AttributeError) as exc:
        gate._log.warning('kanban PR-gate: waits unavailable; holding row decisions: %s', exc)
        return {}


def _met_beside_timer(conn, tid, rows, satisfied):
    """The satisfied waits of a scheduled card that can close now. A deployment can roll back before the card wakes: it
    counts once the timer and every other declared wait are through. What the board read from text is an early exit and
    holds nothing back."""
    from hermes_cli import kanban_db as kb

    task = kb.get_task(conn, tid)
    if task is None or task.status != 'scheduled':
        return []
    last = (task.next_eligible_at or float('inf')) <= time.time() and all(
        w.id in satisfied or w.source != 'declared' or w.kind == 'time' for w in open_waits(conn, tid, scope='park'))
    return [row.id for row in rows if row.id in satisfied and (row.kind == 'pr_merged' or last)]


def pr_outcome(conn, tid, rows, refs, resolver, prefetched, deploy_fn, apply, warned):
    from hermes_cli import kanban_db as kb, kanban_pr_gate as gate

    names = tuple(dict.fromkeys(map(str, refs.values())))
    entries = {ref: resolver.resolve(ref) for ref in dict.fromkeys(refs.values())}
    missing = [ref for ref, entry in entries.items() if entry is None]
    satisfied, pending = [], []
    for row in rows:
        ref = refs.get(row.id)
        if not entries.get(ref) or entries[ref].state != 'MERGED':
            continue
        entry = entries[ref]
        if row.kind == 'pr_deployed':
            tree = gate.deploy_tree_for(ref.repo)
            live = gate._deployment(tree, entry.sha, prefetched, deploy_fn)
            if not live:
                if live is False:
                    pending.append((ref, entry, tree))
                continue
        satisfied.append(row.id)

    if kb._task_status(conn, tid) == 'scheduled':
        done = _met_beside_timer(conn, tid, rows, satisfied)
        if done and apply:
            with kb.write_txn(conn):
                done = _met_beside_timer(conn, tid, rows, satisfied)   # a new date can have come before the lock
                close_waits(conn, tid, ids=done, state='satisfied', closed_by='pr_gate')
        if len(done) == len(rows):
            return gate.GateOutcome(tid, 'held', names, 'every declared PR wait is satisfied; the timer wakes the card')
    elif len(satisfied) == len(rows):
        detail = gate._satisfied_sentence(list(entries.items()))
        if not apply:
            return gate.GateOutcome(tid, 'unblocked', names, detail)
        with pr_release(conn, tid, rows):
            return gate._apply_satisfied(conn, tid, names, detail)
    # A merge is permanent. A deploy can roll back before the last sibling clears.
    satisfied = [row.id for row in rows if row.id in satisfied and row.kind == 'pr_merged']
    if satisfied and apply:
        with kb.write_txn(conn):
            if open_waits(conn, tid) == rows and kb._task_status(conn, tid) == 'blocked':
                close_waits(conn, tid, ids=satisfied, state='satisfied', closed_by='pr_gate')
    if missing:
        if resolver.budget_exhausted:
            return gate.GateOutcome(tid, 'budget_exhausted', names, 'lookup budget spent this tick; deferred')
        for ref in missing:
            if apply and ref not in warned:
                gate._log.warning('kanban PR-gate: could not resolve PR state for %s (%s); taking no action', tid, ref)
                warned.add(ref)
        return gate.GateOutcome(tid, 'lookup_failed', names, 'PR state lookup failed')

    return _wait_hold(conn, tid, names, entries, pending, apply)


def _wait_hold(conn, tid, names, entries, pending, apply):
    from hermes_cli import kanban_pr_gate as gate

    closed = [(r, e) for r, e in entries.items() if e.state == 'CLOSED']
    if closed:
        detail = gate._closed_sentence(closed)
        if apply and not gate._already_flagged_closed(conn, tid, (r for r, _ in closed)):
            gate._safe_comment(conn, tid, detail)
        return gate.GateOutcome(tid, 'closed_unmerged', names, detail)
    if pending:
        detail = gate._awaiting_deploy_sentence(pending)
        marker = gate._deploy_marker((tree or gate._UNVERIFIABLE_TREE, e.sha) for _, e, tree in pending)
        if apply and not gate._has_comment_marker(conn, tid, marker):
            gate._safe_comment(conn, tid, detail)
        return gate.GateOutcome(tid, 'awaiting_deploy', names, detail)
    return gate.GateOutcome(tid, 'held', names, 'at least one wait is still open')


def compare_pr_outcomes(conn, cards, outcomes, resolver, prefetched, deploy_fn):
    from hermes_cli import kanban_pr_gate as gate

    # Only a release changes the board. The ways to hold differ by name (history_only against held) and are no finding.
    old = {o.task_id: o.action for o in outcomes}
    new = {tid: pr_outcome(conn, tid, rows, refs, resolver, prefetched, deploy_fn, False, set()).action
           for tid, (rows, refs) in cards.items()}
    was, now = ({tid: action for tid, action in o.items() if action == 'unblocked'} for o in (old, new))
    for tid in _new_differences('pr_gate', board_of(conn), was, now):
        gate._log.warning('kanban PR-gate shadow %s: text=%s waits=%s', tid, old.get(tid), new.get(tid))
