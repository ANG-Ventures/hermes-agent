"""``review_cycles`` and ``pr_verdicts``: a card's review turns, and the verdicts on its PRs (ontology D1, slice A2;
switch ``records.reviews``).

A cycle opens when an implementer hands the card to review and ends with the send-back, the approval or a withdrawal.
A hand-over from one reviewer to the next stays inside it: ``implementer`` keeps the name it opened with, ``reviewer``
follows. A card that enters review with no hand-off gets a cycle whose ``implementer`` is NULL
(:func:`kanban_lifecycle_guards.install_session`).

A verdict is one row for each ``review_coverage:`` line of a comment, for each end of a review (:func:`_close`), and
for an operator's prose "CHANGES REQUESTED". A row with no ``head_sha`` holds and never permits. ``proof`` says how
the writer was proven; a reader that lets a PR through checks it.

Processes with the switch off, or with a connection older than the switch, write the same board. So an open row is
only believed after a look at the card's own events and status moves (:func:`_current`): a verdict whose cycle they
do not confirm has none.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable, NamedTuple, Optional

from hermes_cli import kanban_records as rec
from hermes_cli.kanban_records_prs import IMPLEMENTS, _key, prs_for_card
from hermes_cli.kanban_records_schema import STEP_KINDS, step_now
from hermes_cli.kanban_review_schema import HEAD_SHA_PATTERN

_log = logging.getLogger(__name__)


def _said(payload: Optional[str]) -> dict:
    """An event's payload. One that is no JSON object says nothing, as for the event readers: the card must stay
    completable."""
    from hermes_cli.kanban_db import _json_dict

    return _json_dict(payload)


APPROVED, CHANGES_REQUESTED, WITHDRAWN = "approved", "changes_requested", "withdrawn"
BLOCKS = ("blocked", "block_loop_detected", "dependency_wait")
WAITS = ("blocked", "scheduled", "todo", "triage")
OUT = ("ready", "blocked", "done", "archived")   # a card with one of these statuses is in no review
_OPERATOR_PROOFS = ("operator", "grant")
_VERDICTS = {**dict.fromkeys(("approve", "approved"), "approve"),
             **dict.fromkeys(("changes_requested", "request_changes", "changes_needed", "block", "blocked", "reject",
                              "rejected"), CHANGES_REQUESTED)}
_KINDS = {"derived": "derived", "owner": "owner", "auto_revert": "auto_revert", "verifier": "verifier",
          "scoped": "verifier"}   # ``scoped``: what a verifier's own stamps carry
# Anywhere in a comment, negated or in a code block too ("No CHANGES REQUESTED here"): the landing gate of today
# (hermes-home scripts/changes_hold.py, CR_RE) holds on the same words, and a row that says less would let a held PR
# through. ``_LEADS`` is its rule for a send-back that quotes records (scripts/lib/operator_identity.py).
_PROSE = re.compile(r"\b(?:CHANGES[-_ ]REQUESTED|REQUEST[-_ ]CHANGES)\b")
_LEADS = re.compile(r"[\s>*_#`~+\-]*(?:(?i:verdict)\s*[:=]\s*[*_`]*\s*)?(?:CHANGES[-_ ](?:REQUESTED|NEEDED)|"
                    r"REQUEST[-_ ]CHANGES|REJECT(?:ED)?|BLOCK(?:ED)?)\b")
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_SHORT_SHA = re.compile(HEAD_SHA_PATTERN)


@dataclass(frozen=True)
class ReviewCycle:
    id: int
    task_id: str
    implementer: Optional[str]
    reviewer: Optional[str]
    opened_at: int
    open_event: Optional[int]
    closed_at: Optional[int]
    close_event: Optional[int]
    outcome: Optional[str]
    board: str


@dataclass(frozen=True)
class Verdict:
    id: int
    task_id: str
    cycle_id: Optional[int]
    repo: Optional[str]
    number: Optional[int]
    head_sha: Optional[str]
    base_sha: Optional[str]
    verdict: str
    kind: str
    by_actor: str
    proof: str
    read_event: Optional[int]
    override_why: Optional[str]
    record: str
    comment_id: Optional[int]
    event_id: Optional[int]
    grant_id: Optional[str]
    run_id: Optional[int]
    created_at: int
    board: str


# --- read: every board, or RecordsUnreadable -----------------------------------------------------

def open_cycle(task_id: str) -> Optional[ReviewCycle]:
    rows = rec.read_everywhere(ReviewCycle, "review_cycles", "WHERE task_id = ? AND closed_at IS NULL", (task_id,))
    return rows[0] if rows else None


def last_cycle(task_id: str) -> Optional[ReviewCycle]:
    rows = rec.read_everywhere(ReviewCycle, "review_cycles", "WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,))
    return rows[0] if rows else None


def verdicts(repo: str, number: int, *, task_ids: Iterable[str] = ()) -> list[Verdict]:
    """Newest first: the PR's own rows, and the rows of the cards ``task_ids`` that are for every PR of the card."""
    cards = tuple(task_ids)
    tail = ("WHERE (repo = ? AND number = ?) OR (number IS NULL AND task_id IN "
            f"({', '.join('?' * len(cards))})) ORDER BY id")
    rows = rec.read_everywhere(Verdict, "pr_verdicts", tail, (*_key(repo, number), *cards))
    return sorted(rows, key=lambda v: (v.created_at, v.id), reverse=True)


# --- review_cycles: inside the caller's transaction, after its events ----------------------------

# The card's own events, newest first. ``+kind``: by the index on kind SQLite reads every event of the board of that kind.
_EVENTS = "FROM task_events WHERE task_id = ? AND kind != 'heartbeat' AND +kind IN "


def _newest(conn: sqlite3.Connection, task_id: str, *kinds: str) -> Optional[int]:
    row = conn.execute(f"SELECT id {_EVENTS} ({', '.join('?' * len(kinds))}) ORDER BY id DESC LIMIT 1",
                       (task_id, *kinds)).fetchone()
    return row[0] if row else None


def cycle_steps(conn: sqlite3.Connection, task_id: str, before: int, stamp: Optional[tuple] = None) -> tuple[Optional[list], bool]:
    """The answer of ``kanban_db._review_cycle_scan`` from the recorded steps, or from the events of a card whose steps
    are not all there (:func:`steps_missing`)."""
    # The hand-off that began the cycle: the newest one, but not one that a raw move made up as long as there is another.
    newest, oldest = conn.execute(
        "SELECT max(CASE WHEN NOT repaired THEN event_id END), min(event_id) FROM review_steps "
        "WHERE task_id = ? AND kind = 'review_requested' AND event_id < ?", (task_id, before)).fetchone()
    began, last_inside, inside = stamp or (newest or oldest, True, True)
    known = oldest if stamp else newest   # with a step this old there, none after it is missing
    if (known is None or known > began) and steps_missing(conn, task_id, stamp[0] if stamp else 0, before - 1, "steps"):
        from hermes_cli.kanban_db import _event_cycle_scan

        return _event_cycle_scan(conn, task_id, before, stamp)
    if began is None:
        return None, True
    swaps: list = []
    for event, kind, phase, assignee, resumed, left in conn.execute(
            "SELECT event_id, kind, phase, assignee, resumed, exit_id FROM review_steps WHERE task_id = ? AND event_id > ? AND "
            "event_id < ? ORDER BY event_id", (task_id, began, before)):
        if kind == "review_requested":
            last_inside = last_inside or not (
                resumed or rec.resumed(task_id) and event == _newest_but_comments(conn, task_id)
                or inside and _retried(conn, task_id, left))
            swaps, inside = [], True
        elif phase == "assigned":
            last_inside = inside
            if inside and assignee:
                swaps.append(assignee)
        elif phase:
            inside = phase == "in"
            if inside and assignee:
                last_inside = True
                swaps.append(assignee)
    return swaps, last_inside


def steps_missing(conn: sqlite3.Connection, task_id: str, after: int, last: int, field: str) -> bool:
    """An event of the card later than ``after``, up to ``last``, has no step: it is from before the triggers, and no ``records rebuild
    --apply`` has run since. Then the events are what tells. Each such read is one ``records_unfilled`` line in the log.

    The triggers write every step from the day they are there, so what is missing is older than what is there. A reader
    that has found a step old enough for its answer need not ask, and so reads no event."""
    gap = conn.execute(f"SELECT 1 FROM task_events e WHERE e.task_id = ? AND +e.kind IN ({STEP_KINDS}) AND e.id > ? AND e.id <= ? "
                       "AND NOT EXISTS (SELECT 1 FROM review_steps s WHERE s.event_id = e.id) LIMIT 1",
                       (task_id, after, last)).fetchone()
    if gap:
        _log.warning("records_unfilled name=reviews key=%s field=%s: read from the events; run 'records rebuild --apply'", task_id, field)
    return gap is not None


def _newest_but_comments(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    return conn.execute("SELECT max(id) FROM task_events WHERE task_id = ? AND kind <> 'commented'", (task_id,)).fetchone()[0]


def entered_review(conn: sqlite3.Connection, task_id: str, trigger: int) -> Optional[int]:
    """The event that last put the card into review at or before the event ``trigger``. None: no step says so, which is
    no answer while :func:`steps_missing`."""
    return conn.execute("SELECT max(event_id) FROM review_steps WHERE task_id = ? AND event_id <= ? AND phase = 'in'",
                        (task_id, trigger)).fetchone()[0]


class _Seen(NamedTuple):
    """The board inside the transaction of its write. A shadow row is written after it, when others may have written."""
    event: int     # the event the record is about; with none, one past the card's newest
    audit: int     # the card's newest status move in task_status_audit
    status: str


def _seen(conn: sqlite3.Connection, task_id: str, *kinds: str, moved: bool = False) -> _Seen:
    """``moved``: the event came with a status move of its own, which is no sign of an earlier end."""
    event = _newest(conn, task_id, *kinds) if kinds else conn.execute(
        "SELECT COALESCE(max(id), 0) + 1 FROM task_events WHERE task_id = ?", (task_id,)).fetchone()[0]
    last = [tuple(r) for r in conn.execute(
        "SELECT id, old_status, new_status FROM task_status_audit WHERE task_id = ? AND old_status IS NOT new_status "
        "ORDER BY id DESC LIMIT 2", (task_id,))]
    audit = last[0][0] if last else 0
    # A ready card with a human assignee goes on to todo inside the same statement, and that move is audited first.
    if moved and len(last) == 2 and last[0][2] == "ready" and last[1][1:] == ("ready", "todo"):
        audit = last[1][0] - 1
    status = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _Seen(event or 0, audit, status[0] if status else "")


def _close(conn: sqlite3.Connection, task_id: str, cycle: tuple, outcome: str, seen: _Seen,
           by: Optional[tuple[str, str]], *, raw: bool = False) -> None:
    """The one place a review ends, whoever ended it: ``cycle`` (:func:`_open_row`) is closed and its verdict written,
    both or neither. Inside a trigger's statement there is no transaction to undo, so the verdict comes first and is
    taken back if the close fails: a closed cycle is never looked at again.
    ``raw``: the move left no event, so ``close_event`` is the card's newest one: :func:`_parked` counts from there."""
    at = conn.execute("SELECT created_at FROM task_events WHERE id = ?", (seen.event,)).fetchone()
    verdict = _conclude(conn, task_id, cycle[0], cycle[1] or 0, outcome, seen, by, raw=raw)
    try:
        conn.execute("UPDATE review_cycles SET closed_at = ?, close_event = ?, outcome = ? WHERE id = ?",
                     (int(time.time()) if raw or at is None else at[0], seen.event - raw, outcome, cycle[0]))
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):   # the first error is the one to report
            conn.execute("DELETE FROM pr_verdicts WHERE id = ?", (verdict,))
        raise


def _conclude(conn: sqlite3.Connection, task_id: str, cycle_id: Optional[int], opened: int, outcome: str, seen: _Seen,
              by: Optional[tuple[str, str]], *, raw: bool = False) -> Optional[int]:
    """The verdict a review ended with: ``changes_requested``, else ``no_verdict``; its id when the row is new. A
    completed card is no approval of a head: only a posted record is. The PR and the head come from what the send-back
    names, then from the newest record the reviewer's run posted, then from the card's own PR; what nobody named stays
    NULL, and nothing is taken from a record about another PR. ``by`` None: another process ended it."""
    event = None if raw else conn.execute(
        "SELECT kind, payload, actor_profile, run_id FROM task_events WHERE id = ?", (seen.event,)).fetchone()
    kind, said, actor = (event[0], _said(event[1]), event[2]) if event else ("", {}, None)
    if event:
        have = conn.execute("SELECT id FROM pr_verdicts WHERE task_id = ? AND event_id = ?", (task_id, seen.event)).fetchone()
        if have:   # another process saw this end first; who did it is known here
            if by:
                conn.execute("UPDATE pr_verdicts SET by_actor = ?, proof = ? WHERE id = ?", (*by, have[0]))
            return None
    # The closing verb knows which run it ended. A surviving earlier claim
    # may belong to a different reviewer and a different head.
    run_id = event[3] if kind == "changes_requested" else None
    if run_id is None:
        run = conn.execute(f"SELECT run_id {_EVENTS} ('claimed') AND id > ? AND id <= ? AND json_valid(payload) AND "
                           "json_extract(payload, '$.source_status') = 'review' ORDER BY id DESC LIMIT 1", (task_id, opened, seen.event)).fetchone()
        run_id = run[0] if run else None
    record, comment_id = _run_record(conn, task_id, run_id) if run_id is not None else ({}, None)
    target = _pr({"pr": f"{said.get('repo')}#{said.get('pr')}"}) if kind == "sendback" else \
        _pr(said) if kind == "changes_requested" else (None, None)
    named = target if kind == "sendback" or target[1] else _routed(conn, task_id)
    read = _sha(said.get("head" if kind == "sendback" else "head_sha"))   # the head of ``named``
    if target[1] and _pr(record) != target and (kind == "sendback" or _pr(record)[1]):
        record, comment_id = {}, None   # about another PR, or about one it does not name
    pr, head = _pr(record), _sha(record.get("head_sha"))
    if target[1]:   # a producer's payload names the head it judged; beside a reviewer's record it was only looked up
        pr, head = target, read or head if kind == "sendback" else head or read
    elif pr[1] is None:
        mine = conn.execute("SELECT repo, number FROM card_prs WHERE task_id = ? AND role = 'implements' "
                            "AND ended_at IS NULL", (task_id,)).fetchall()
        pr = tuple(mine[0]) if len(mine) == 1 else named if head in (None, read) else pr
    if head is None and pr in (named, (None, None)):   # never another PR's head
        head = read
    who, proof = by or (actor or "unknown", "unverified")
    if kind == "sendback" or _text(said.get("operator_kind")) == "machine":
        record = {**record, "operator_kind": "machine"}
    posted = json.dumps(record) if comment_id else "{}"
    # A base goes with the head it was read with. A producer's own words come first, else the reviewer's.
    told = [(_sha(record.get("head_sha")), record), (read, said)]
    order = reversed(told) if kind == "sendback" else told
    bases = [_sha(by.get("base_sha")) for at, by in order if head and at == head]
    record = {**record, "base_sha": next(filter(None, bases), None)}
    return _add(conn, task_id, record, verdict=CHANGES_REQUESTED if outcome == CHANGES_REQUESTED else "no_verdict",
                head=head, by=who, proof=proof, posted=posted, pr=pr, cycle_id=cycle_id, comment_id=comment_id,
                event_id=seen.event if event else None, run_id=run_id)


def _run_record(conn: sqlite3.Connection, task_id: str, run_id: int) -> tuple[dict, Optional[int]]:
    from hermes_cli.kanban_db import _latest_review_coverage

    for row in conn.execute("SELECT id, body FROM task_comments WHERE task_id = ? AND run_id = ? "
                            "ORDER BY id DESC", (task_id, run_id)).fetchall():
        record = _latest_review_coverage([{"body": row[1]}])[0]
        if record is not None:
            return record, row[0]
    return {}, None


def _routed(conn: sqlite3.Connection, task_id: str) -> tuple:
    """The PR ``request_changes`` reads the head of (``kanban_verb_input._routed_pr_head``), without its network read."""
    from hermes_cli.kanban_open_pr import extract_pr_refs, recorded_pr_refs, split_fleet

    for (metadata,) in conn.execute("SELECT metadata FROM task_runs WHERE task_id = ? AND metadata IS NOT NULL "
                                    "ORDER BY id DESC", (task_id,)):
        refs = split_fleet(extract_pr_refs(*recorded_pr_refs(_said(metadata))))[0]
        if refs:
            return _key(refs[0].repo, refs[0].number)
    return None, None


def _reopen(conn: sqlite3.Connection, cycle_id: int, reviewer: Optional[str] = None) -> None:
    conn.execute("UPDATE review_cycles SET closed_at = NULL, close_event = NULL, outcome = NULL, "
                 "reviewer = COALESCE(?, reviewer) WHERE id = ?", (reviewer, cycle_id))


def _insert(conn: sqlite3.Connection, task_id: str, implementer: Optional[str], reviewer: Optional[str],
            event_id: Optional[int]) -> None:
    conn.execute("INSERT INTO review_cycles (task_id, implementer, reviewer, opened_at, open_event) "
                 "VALUES (?, ?, ?, ?, ?)", (task_id, implementer, reviewer, int(time.time()), event_id))
    _settle(conn, task_id)


def _settle(conn: sqlite3.Connection, task_id: str) -> None:
    """Another process may have ended the review before its row was written."""
    _current(conn, task_id, _seen(conn, task_id))


def _open_row(conn: sqlite3.Connection, task_id: str) -> Optional[tuple]:
    """``(id, open_event, opened_at)`` of the card's open cycle."""
    row = conn.execute("SELECT id, open_event, opened_at FROM review_cycles WHERE task_id = ? AND closed_at IS NULL",
                       (task_id,)).fetchone()
    return tuple(row) if row else None


def _ended_by_event(conn: sqlite3.Connection, task_id: str, after: int, before: int) -> Optional[tuple]:
    """``(outcome, event)`` of the first event between the two that ended a review and was not undone."""
    end = None
    for event, kind, payload, at in conn.execute(
            f"SELECT id, kind, payload, created_at {_EVENTS} ('changes_requested', 'sendback', 'completed', 'archived', "
            "'triage_resolved', 'reopened') AND id > ? AND id < ? ORDER BY id", (task_id, after, before)):
        said = _said(payload)
        if kind == "reopened":   # voids the completion: the review goes on, or was withdrawn
            if end and said.get("to_status") != "review":
                return WITHDRAWN, end[1]
            end = None
        elif end:
            return end
        elif kind in ("changes_requested", "sendback"):
            return CHANGES_REQUESTED, event
        elif kind == "completed":
            approved = not said.get("superseded_by") and not said.get("external") and _was_review(
                conn, task_id, "new_status = 'done' AND changed_at <= ?", at)
            end = (APPROVED if approved else WITHDRAWN), event
        elif kind == "archived" or said.get("to") != "todo":
            return WITHDRAWN, event
    return end


def review_run(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> bool:
    """The run was a reviewer's, whatever the switch says: its role is written with the switch off too, and outlives
    its ``claimed`` event."""
    from hermes_cli.kanban_db import _retry_status_for_run

    if run_id is None:
        return False
    row = conn.execute("SELECT role FROM task_runs WHERE task_id = ? AND id = ?", (task_id, run_id)).fetchone()
    return row[0] == "review" if row and row[0] else _retry_status_for_run(conn, task_id, run_id) == "review"


def _was_review(conn: sqlite3.Connection, task_id: str, which: str, bound: int) -> bool:
    """The newest status move ``which`` took the card out of review, or out of a reviewer's run."""
    row = conn.execute("SELECT old_status, old_run_id FROM task_status_audit WHERE task_id = ? AND old_status IS NOT "
                       f"new_status AND {which} ORDER BY id DESC LIMIT 1", (task_id, bound)).fetchone()
    return row is not None and (row[0] == "review" or (
        row[0] == "running" and review_run(conn, task_id, row[1])))


def block_lost(conn: sqlite3.Connection, task_id: str) -> bool:
    """The blocked card was in review when it was blocked. Asked when no event says so any more (the block's own was
    pruned): what the block waits for is unknown, so only a person ends it."""
    return _was_review(conn, task_id, "new_status = 'blocked' AND id <= ?", sys.maxsize)


def _blocked(conn: sqlite3.Connection, task_id: str, after: int, before: int) -> bool:
    """The card's newest block or return between the two events is a block, whatever status it waits in."""
    row = conn.execute(f"SELECT kind {_EVENTS} (?, ?, ?, 'unblocked', 'promoted', 'review_requested', 'reopened') AND id > ? "
                       "AND id < ? ORDER BY id DESC LIMIT 1", (task_id, *BLOCKS, after, before)).fetchone()
    return row is not None and row[0] in BLOCKS


def brought_back(conn: sqlite3.Connection, task_id: str, entry: int) -> bool:
    """The trigger wrote the hand-off event ``entry`` because a verb brought the card back to its review. The verb's own
    event comes next, after the comment it may add; until then the verb says so itself."""
    then = conn.execute("SELECT kind FROM task_events WHERE task_id = ? AND id > ? AND kind != 'commented' ORDER BY id LIMIT 1",
                        (task_id, entry)).fetchone()
    return then[0] in ("unblocked", "promoted", "reopened") if then else rec.resumed(task_id)


def goes_on(conn: sqlite3.Connection, task_id: str, entry: sqlite3.Row, in_review: bool) -> bool:
    """The trigger wrote the hand-off event ``entry`` for a review that goes on: :func:`brought_back`, or the retry of a
    reviewer's run whose round had lost its own hand-off. ``in_review``: the events before it leave the card in review;
    otherwise another round began after the last exit they tell of, and that round lost its hand-off."""
    from hermes_cli.kanban_db import _json_dict

    return brought_back(conn, task_id, entry["id"]) or in_review and _retried(
        conn, task_id, _json_dict(entry["payload"]).get("review_exit_id"))


def _retried(conn: sqlite3.Connection, task_id: str, left: Optional[int]) -> bool:
    """The first entry into review after the exit ``left`` was the retry of a reviewer's run."""
    came = conn.execute("SELECT old_run_id FROM task_status_audit WHERE task_id = ? AND new_status = 'review' AND "
                        "old_status != 'review' AND id > ? ORDER BY id LIMIT 1",
                        (task_id, left)).fetchone()
    return came is not None and review_run(conn, task_id, came[0])


def parked_phase(conn: sqlite3.Connection, task_id: str) -> str:
    """The phase a blocked card goes back to, for one more block event on it. A review that only the events know (no
    cycle was written for it) stays one, or neither ``records rebuild`` nor a rollback could find it again."""
    from hermes_cli.kanban_db import _event_resume, _resume_status_from_events

    return "review" if _event_resume(conn, task_id) == "review" else _resume_status_from_events(conn, task_id)


def _entered_again(conn: sqlite3.Connection, task_id: str, after: int, before: int) -> bool:
    """Between the two events a raw move brought the card back to review after its review had ended."""
    for event, left in conn.execute(
            f"SELECT id, json_extract(payload, '$.review_exit_id') {_EVENTS} ('review_requested') AND id > ? AND id < ? "
            "AND json_valid(payload) AND json_extract(payload, '$.source') = 'lifecycle_entry_repair'", (task_id, after, before)).fetchall():
        came = conn.execute("SELECT old_status FROM task_status_audit WHERE task_id = ? AND new_status = 'review' AND "
                            "old_status != 'review' AND id > ? ORDER BY id LIMIT 1", (task_id, left)).fetchone()
        if brought_back(conn, task_id, event):
            continue
        if came and came[0] in OUT or _blocked(conn, task_id, after, event):
            return True
    return False


def _ended_raw(conn: sqlite3.Connection, task_id: str, row: tuple, seen: _Seen) -> bool:
    """The card was ready, done or archived after it entered the review of ``row`` (:func:`_open_row`) and has moved on.
    Whoever moved it: the file's own trigger writes the audit. A completion that ``reopen_task`` voided does not count.
    With the event that opened the cycle gone, an older hand-off is another round's: the times tell the entry."""
    opened = conn.execute(f"SELECT payload {_EVENTS} ('review_requested') AND id <= ? AND EXISTS (SELECT 1 FROM "
                          "task_events WHERE id = ?) ORDER BY id DESC LIMIT 1", (task_id, row[1] or 0, row[1])).fetchone()
    gone = _said(opened[0]).get("review_exit_id") if opened else None
    entries = "FROM task_status_audit WHERE task_id = ? AND new_status = 'review' AND old_status != 'review'"
    entered = conn.execute(f"SELECT min(id) {entries} AND id > ?", (task_id, gone)).fetchone()[0] or gone \
        if gone is not None else conn.execute(f"SELECT max(id) {entries} AND changed_at <= ?", (task_id, row[2])).fetchone()[0]
    return conn.execute(
        "SELECT 1 FROM task_status_audit WHERE task_id = ? AND id > ? AND id <= ? AND old_status IS NOT new_status "
        "AND (old_status IN ('ready', 'archived') OR (old_status = 'done' AND "
        "NOT EXISTS (SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'reopened' AND id > ?))) LIMIT 1",
        (task_id, entered or 0, seen.audit, task_id, row[1] or 0)).fetchone() is not None


def _current(conn: sqlite3.Connection, task_id: str, seen: _Seen) -> Optional[tuple]:
    """The open cycle (:func:`_open_row`) the card is in at ``seen``, before its event. A row whose review ended with
    nothing recorded (the switch was off, a raw move) is closed here as the board tells it: it would lend its name to a
    later review. A row that goes on gets the reviewer of the card's newest hand-over in review: who was named while the
    card waited outside it holds the review only once the card is back (:func:`record_resume`)."""
    from hermes_cli.kanban_db import _review_cycle_scan

    row = _open_row(conn, task_id)
    if row is None or (row[1] or 0) > seen.event:
        return None
    end = _ended_by_event(conn, task_id, row[1] or 0, seen.event)
    if _entered_again(conn, task_id, row[1] or 0, end[1] if end else seen.event):
        _close(conn, task_id, row, WITHDRAWN, seen, None, raw=True)
        return None
    if end is not None:
        _close(conn, task_id, row, end[0], seen._replace(event=end[1]), None)
        return None
    if _ended_raw(conn, task_id, row, seen):
        _close(conn, task_id, row, WITHDRAWN, seen, None, raw=True)
        return None
    given = conn.execute(f"SELECT payload {_EVENTS} ('review_requested') AND id > ? AND id < ? "
                         "ORDER BY id DESC LIMIT 1", (task_id, row[1] or 0, seen.event)).fetchone()
    swaps = _review_cycle_scan(conn, task_id, seen.event)[0]
    if swaps or given:
        conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ?",
                     (swaps[-1] if swaps else _said(given[0]).get("reviewer"), row[0]))
    return row


def _now(conn: sqlite3.Connection, task_id: str, seen: _Seen) -> Optional[tuple]:
    """:func:`_current`, for a card at rest: one that has left review is in no cycle, also when no writer recorded it."""
    cycle = _current(conn, task_id, seen)
    if cycle is not None and (seen.status in OUT or _blocked(conn, task_id, cycle[1] or 0, seen.event)):
        _close(conn, task_id, cycle, WITHDRAWN, seen, None, raw=True)
        return None
    return cycle


def settle(conn: sqlite3.Connection, task_id: str) -> None:
    """Close the card's open cycle when its review has ended with nothing recorded."""
    if _open_row(conn, task_id):
        _now(conn, task_id, _seen(conn, task_id))


def _parked(conn: sqlite3.Connection, task_id: str, seen: _Seen) -> Optional[int]:
    """The cycle a block took out of review, while the card still waits: nothing else happened to it since."""
    row = conn.execute("SELECT id, close_event, outcome FROM review_cycles WHERE task_id = ? AND closed_at IS NOT NULL "
                       "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if row is None or row[2] != WITHDRAWN or row[1] is None or not _was_review(
            conn, task_id, "old_status NOT IN ('blocked', 'scheduled', 'todo', 'triage') AND id <= ?", seen.audit):
        return None
    since = conn.execute(f"SELECT 1 {_EVENTS} (?, ?, ?, 'review_requested', 'completed') AND id > ? AND id < ? LIMIT 1",
                         (task_id, *BLOCKS, row[1], seen.event)).fetchone()
    return None if since else row[0]


def _hand_over(conn: sqlite3.Connection, task_id: str, reviewer: Optional[str], seen: _Seen, *,
               in_review: bool = True) -> None:
    cycle = _current(conn, task_id, seen)
    if cycle is not None:
        conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ?", (reviewer, cycle[0]))
    elif in_review:   # it began before the switch was on: who built the card is not known here
        _insert(conn, task_id, None, reviewer, seen.event)


@rec.guarded("reviews")
def record_entry(conn: sqlite3.Connection, task_id: str, event_id: int, reviewer: Optional[str], at: int) -> None:
    """The card entered review with no hand-off (:func:`kanban_lifecycle_guards.install_session`): nobody is known to
    have built it. Nothing while a board import copies old events, which it does with the board's triggers dropped."""
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'tasks_review_handoff'").fetchone():
        return
    # A raw entry is judged itself: from blocked, it is another review. A verb's own event (unblocked) is yet to come.
    seen = _seen(conn, task_id)._replace(event=event_id + (not rec.in_verb()))

    def rows() -> None:
        step_now(conn, event_id)   # the scan in ``_current`` reads the steps
        if _current(conn, task_id, seen) is None:
            conn.execute("INSERT INTO review_cycles (task_id, reviewer, opened_at, open_event) VALUES (?, ?, ?, ?)",
                         (task_id, reviewer, at, event_id))
    rec.write(conn, "reviews", rows, in_statement=True)


@rec.guarded("reviews")
def record_exit(conn: sqlite3.Connection, task_id: str, *, in_statement: bool = True) -> None:
    """The card was moved out of review and no verb has recorded it (:func:`kanban_lifecycle_guards.install_session`,
    and after a verb's commit, so in no statement, :func:`kanban_records.journal_at_commit`)."""
    seen, by = _seen(conn, task_id), []

    def open_now() -> bool:
        if _open_row(conn, task_id) is None or seen.status not in OUT:
            return False
        by.append(rec.caller_proof())
        return True

    def rows() -> None:
        cycle = _current(conn, task_id, seen) if by or open_now() else None
        if cycle is not None:
            _close(conn, task_id, cycle, WITHDRAWN, seen, by[0], raw=True)
    rec.write(conn, "reviews", rows, in_statement=in_statement, when=open_now)


def _assignment(conn: sqlite3.Connection, task_id: str, seen: _Seen, in_review: bool) -> None:
    # Keep the assignment even while a block has closed the cycle. Shadow
    # callbacks can arrive late; never stamp a newer cycle or undo a newer choice.
    conn.execute(
        "INSERT INTO review_assignments(task_id, cycle_id, event_id, in_review) "
        "SELECT task_id, id, ?, ? FROM review_cycles WHERE task_id = ? AND COALESCE(open_event, 0) <= ? "
        "ORDER BY id DESC LIMIT 1 ON CONFLICT(task_id) DO UPDATE SET cycle_id=excluded.cycle_id, "
        "event_id=excluded.event_id, in_review=excluded.in_review WHERE excluded.event_id >= review_assignments.event_id",
        (seen.event, in_review, task_id, seen.event),
    )


def assignment_stamp(conn: sqlite3.Connection, task_id: str, before: int = sys.maxsize) -> Optional[int]:
    """Was the card given to its assignee in review: 1, 0, or None when its last cycle has no stamp. A later cycle must
    not inherit an older stamp. When the card was given to somebody after the stamp (the switch was off), the events
    tell: from the newest hand-off, or from the stamp when no hand-off came after it (its own may be gone). Events from
    ``before`` on are not read."""
    from hermes_cli.kanban_db import _review_cycle_scan

    row = conn.execute("SELECT a.in_review, a.event_id FROM review_cycles c LEFT JOIN review_assignments a "
                       "ON a.task_id = c.task_id AND a.cycle_id = c.id WHERE c.task_id = ? ORDER BY c.id DESC LIMIT 1",
                       (task_id,)).fetchone()
    if row is None or row[0] is None:
        return None
    handed = conn.execute(f"SELECT max(kind = 'review_requested') {_EVENTS} ('assigned', 'review_requested') AND id > ? AND id < ? "
                          "AND NOT (json_valid(payload) AND json_extract(payload, '$.source') IS 'lifecycle_entry_repair')",
                          (task_id, row[1], before)).fetchone()[0]
    if handed is None:
        return row[0]
    if handed:
        return int(_review_cycle_scan(conn, task_id, before)[1])
    # A rebuild can stamp the hand-off of a wake: the card is in review then, whoever was named before it.
    woke = conn.execute("SELECT 1 FROM task_events WHERE id = ? AND kind = 'review_requested'", (row[1],)).fetchone()
    return int(_review_cycle_scan(conn, task_id, before, stamp=(row[1], bool(row[0]), bool(row[0] or woke)))[1])


def named_outside(conn: sqlite3.Connection, task_id: str, event: int, payload: Any,
                  waits: tuple[str, ...] = WAITS) -> bool:
    """The ``assigned`` event was made while the review waited outside review. It says which status it was made in; that
    counts more than the order of the events, for the one that took the card out of review may be pruned. Without a
    status (an older version's, or the stamp was off) only the order is left, and a finished card waits for nothing."""
    from hermes_cli.kanban_db import _review_cycle_scan
    from hermes_cli.kanban_event_status import status_after

    status = status_after(payload)
    if status:
        return status in waits
    last = conn.execute(f"SELECT kind {_EVENTS} ('completed', 'reopened', 'descendant_invalidated') AND id < ? "
                        "ORDER BY id DESC LIMIT 1", (task_id, event)).fetchone()
    return not (last and last[0] == "completed") and not _review_cycle_scan(conn, task_id, event + 1)[1]


def is_builder(name: Optional[str]) -> bool:
    from hermes_cli import kanban_db as kb

    return kb.is_worker_assignee(name) and not kb.is_review_hold_assignee(name)


def sendback_target(conn: sqlite3.Connection, task_id: str, assignee: Optional[str]) -> Optional[str]:
    """Who fixes a card sent back while it is in review: the builder an operator named while the review was parked, else
    the implementer of the hand-off. With no stamp, nobody is known to have been named outside review."""
    from hermes_cli import kanban_db as kb

    if (is_builder(assignee) and not kb._review_answer(
            task_id, "assignment", lambda: kb._review_cycle_scan(conn, task_id)[1],
            lambda: assignment_stamp(conn, task_id) != 0)):
        return assignee
    return kb._review_handoff_implementer(conn, task_id)


@rec.guarded("reviews")
def record_review(conn: sqlite3.Connection, task_id: str, implementer: Optional[str], reviewer: Optional[str], *,
                  status: str, run_id: Optional[int]) -> None:
    """The card was handed to ``reviewer``. ``status`` and ``run_id`` are the card's before the hand-off: from review,
    or from a run that was claimed from review, it is a hand-over."""
    from hermes_cli.kanban_db import _retry_status_for_run

    seen = rec.prepare("reviews", lambda: _seen(conn, task_id, "review_requested"))
    if seen is None:
        return

    def rows() -> None:
        opened = _open_row(conn, task_id)
        raw = opened[0] if opened and opened[1] == seen.event else None   # the row this same status write just opened
        parked = _parked(conn, task_id, seen) if status == "blocked" else None
        if parked is not None:
            if raw is not None:
                conn.execute("DELETE FROM review_cycles WHERE id = ?", (raw,))
            _reopen(conn, parked)
        if parked is not None or status == "review" or (
                run_id is not None and _retry_status_for_run(conn, task_id, run_id) == "review"):
            _hand_over(conn, task_id, reviewer, seen)
        elif raw is not None:
            conn.execute("UPDATE review_cycles SET implementer = ?, reviewer = ? WHERE id = ?",
                         (implementer, reviewer, raw))
            _settle(conn, task_id)
        else:
            old = _current(conn, task_id, seen)
            if old is not None:
                _close(conn, task_id, old, WITHDRAWN, seen, None)
            _insert(conn, task_id, implementer, reviewer, seen.event)
        _assignment(conn, task_id, seen, True)
    rec.write(conn, "reviews", rows)


@rec.guarded("reviews")
def record_assigned(conn: sqlite3.Connection, task_id: str, reviewer: Optional[str], *, status: str) -> None:
    """A card in review was given to another reviewer. One that waits outside it (todo, scheduled, blocked) keeps the
    reviewer who held it: :func:`record_resume` names the new one when the card is back."""
    seen = rec.prepare("reviews", lambda: _seen(conn, task_id, "assigned", "review_requested"))
    if seen is None:
        return

    def rows() -> None:
        if status in ("review", "running"):
            _hand_over(conn, task_id, reviewer, seen, in_review=status == "review")
        elif status != "ready":
            _current(conn, task_id, seen)
        _assignment(conn, task_id, seen, status == "review")
    rec.write(conn, "reviews", rows)


@rec.guarded("reviews")
def record_blocked_again(conn: sqlite3.Connection, task_id: str) -> None:
    """A blocked card got another block event and never left its block: its parked cycle now waits from that event, or
    :func:`_parked` would take the event for a later stay outside review."""
    seen = rec.prepare("reviews", lambda: _seen(conn, task_id, *BLOCKS))
    if seen is None:
        return

    def rows() -> None:
        cycle = _current(conn, task_id, seen)
        if cycle is not None:   # the first block wrote no row
            _close(conn, task_id, cycle, WITHDRAWN, seen, None)
            return
        parked = _parked(conn, task_id, seen)
        if parked is not None:
            conn.execute("UPDATE review_cycles SET close_event = ? WHERE id = ?", (seen.event, parked))
    rec.write(conn, "reviews", rows)


def close_ended(conn: sqlite3.Connection, task_id: str) -> None:
    """For the rebuild: an earlier one left the card's last cycle open or parked, and a verb ended that review while
    nothing was recorded."""
    row = conn.execute("SELECT id, open_event, opened_at, close_event, outcome FROM review_cycles WHERE task_id = ? "
                       "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if row is None or row[1] is None or row[4] not in (None, WITHDRAWN):   # with no hand-off, an older end is no end
        return
    end = _ended_by_event(conn, task_id, row[3] or row[1], sys.maxsize)
    if end is not None and (row[4] is None or end[0] == CHANGES_REQUESTED):
        _close(conn, task_id, tuple(row[:3]), end[0], _seen(conn, task_id)._replace(event=end[1]), None)


@rec.guarded("reviews")
def record_end(conn: sqlite3.Connection, task_id: str, outcome: str, *kinds: str, parked: bool = False,
               always: bool = False) -> None:
    """A verb ended the review, if the card was in one, with the newest event of ``kinds``. ``parked``: also one that a
    block has withdrawn and that still waits to go on. Its reviewer stays the one who held it: whoever the card was
    given to since then never did. ``always``: a producer's send-back holds its PR also when the card is in no review;
    its verdict then has no cycle."""
    def read() -> tuple[_Seen, bool]:
        return _seen(conn, task_id, *kinds, moved=True), _was_review(conn, task_id, "id <= ?", sys.maxsize)

    now = rec.prepare("reviews", read)
    if now is None:
        return
    (seen, in_review), by = now, []
    rec.end_named(task_id)

    def ended() -> bool:
        if not (always or in_review) and _open_row(conn, task_id) is None and not (
                parked and _parked(conn, task_id, seen)):
            return False
        by.append(rec.caller_proof())
        return True

    def rows() -> None:
        if not by and not ended():
            return
        cycle = _current(conn, task_id, seen)
        if cycle is None and parked:
            waits = _parked(conn, task_id, seen)
            cycle = conn.execute("SELECT id, open_event, opened_at FROM review_cycles WHERE id = ?", (waits,)).fetchone()
        if cycle is not None:
            _close(conn, task_id, cycle, outcome, seen, by[0])
        elif in_review and not always:   # it began before the switch was on, or another process has closed it
            asked = _newest(conn, task_id, "review_requested") or 0
            _conclude(conn, task_id, None, asked, outcome, seen, by[0])
        elif always:   # the card's last move may be the end of an older review: its record is not about this
            _conclude(conn, task_id, None, seen.event, outcome, seen, by[0])
    rec.write(conn, "reviews", rows, when=ended)


@rec.guarded("reviews")
def record_resume(conn: sqlite3.Connection, task_id: str) -> None:
    """The card goes back to review from a block or a wait: the same cycle, with the card's assignee of now. Call it
    before the status write, so that the entry finds the cycle open."""
    def read() -> tuple[_Seen, Optional[str]]:
        return _seen(conn, task_id), conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]

    now = rec.prepare("reviews", read)
    if now is None:
        return
    seen, reviewer = now
    rec.mark_resumed(task_id)

    def rows() -> None:
        cycle = _current(conn, task_id, seen)
        if cycle is None:
            parked = _parked(conn, task_id, seen)
            if parked is not None:
                _reopen(conn, parked, reviewer)
            return
        conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ?", (reviewer, cycle[0]))
    rec.write(conn, "reviews", rows)


@rec.guarded("reviews")
def record_reopened(conn: sqlite3.Connection, task_id: str, to_status: str, reviewer: Optional[str]) -> None:
    """``reopen_task`` voided a completion: the cycle it closed goes on, or was withdrawn. One that goes on is from then
    on about the work of the builder an operator had named while the review was parked, if he still had the card."""
    def read() -> tuple[_Seen, Optional[int], Optional[int], dict]:
        asked = _newest(conn, task_id, "review_requested")
        row = conn.execute("SELECT payload FROM task_events WHERE id = ?", (asked,)).fetchone()
        return _seen(conn, task_id, "reopened", moved=True), _newest(conn, task_id, "completed"), asked, _said(row[0]) if row else {}

    now = rec.prepare("reviews", read)
    if now is None:
        return
    seen, done, asked, handed = now

    def named() -> Optional[str]:
        if to_status != "review" or asked is None or assignment_stamp(conn, task_id, asked) != 0:
            return None
        row = conn.execute(f"SELECT json_extract(payload, '$.assignee'), id, payload {_EVENTS} ('assigned') AND id < ? "
                           "ORDER BY id DESC LIMIT 1", (task_id, asked)).fetchone()
        if row and row[1] > (done or 0):   # named on the finished card: he built nothing of it
            return None
        about = conn.execute("SELECT event_id FROM review_assignments WHERE task_id = ?", (task_id,)).fetchone()
        if row and row[1] != about[0] and not named_outside(conn, task_id, row[1], row[2]):
            row = None   # an earlier reviewer's: the assignment the stamp is about is gone
        name = row[0] if row else None if reviewer else handed.get("reviewer")   # with nobody named, the card's assignee
        return name if is_builder(name) else None

    def rows() -> None:
        builder, cycle = named(), _current(conn, task_id, seen)
        if cycle is not None:   # the completion was a raw move that no row knows
            if to_status != "review":
                _close(conn, task_id, cycle, WITHDRAWN, seen, None)
            elif builder:
                conn.execute("UPDATE review_cycles SET implementer = ? WHERE id = ?", (builder, cycle[0]))
            return
        row = conn.execute("SELECT id FROM review_cycles WHERE task_id = ? AND close_event = ?", (task_id, done)).fetchone()
        if to_status != "review":
            if row:
                conn.execute("UPDATE review_cycles SET outcome = ? WHERE id = ?", (WITHDRAWN, row[0]))
        elif row:
            _reopen(conn, row[0], reviewer)
            conn.execute("UPDATE review_cycles SET implementer = COALESCE(?, implementer) WHERE id = ?", (builder, row[0]))
        else:   # closed without a review: the reopen's own hand-off event names the implementer it bound
            _insert(conn, task_id, handed.get("implementer"), handed.get("reviewer"), asked)
        if to_status == "review" and reviewer:
            _assignment(conn, task_id, seen, True)
    rec.write(conn, "reviews", rows)


def fill_open_run_roles(conn: sqlite3.Connection, *, apply: bool = False) -> list[int]:
    """Print the rollback list after commit. No claim means no evidence to fill."""
    from hermes_cli import kanban_db as kb

    ids = []
    with kb.write_txn(conn) if apply else contextlib.nullcontext():
        for run, tid in conn.execute("SELECT id,task_id FROM task_runs WHERE ended_at IS NULL AND role IS NULL ORDER BY id"):
            event = kb._latest_event(conn, tid, "claimed", run)
            if event is None:
                continue
            payload = kb._json_or(event["payload"], None)
            if not isinstance(payload, dict):
                kb._log.warning("Skipping unreadable claim run=%s", run)
                continue
            role = "review" if payload.get("source_status") == "review" else "implement"
            if not apply or conn.execute("UPDATE task_runs SET role=? WHERE id=? AND ended_at IS NULL AND role IS NULL",
                                         (role, run)).rowcount:
                ids.append(run)
    print("set" if apply else "would set", len(ids), "run ids:", ids)
    return ids


# --- the diff a send-back judged, before its transaction -------------------------------------------

def _fleet(*texts: str) -> dict:
    from hermes_cli.kanban_open_pr import extract_pr_refs, split_fleet

    return {_key(ref.repo, ref.number): ref for ref in split_fleet(extract_pr_refs(*texts))[0]}


def _named_by(reason: str, own: dict) -> tuple[Any, bool]:
    """``(the one PR of the card's ``own`` that a send-back's reason names, or None; whether it names any PR)``."""
    from hermes_cli.kanban_open_pr import extract_pr_refs
    from hermes_cli.kanban_pr_gate import _QUALIFIED_RE, _URL_RE

    full = {_key(ref.repo, ref.number) for ref in extract_pr_refs(reason)}
    short = _QUALIFIED_RE.sub(" ", _URL_RE.sub(" ", reason))   # a number alone, or with the name of its own repository
    said = [ref for key, ref in own.items() if key in full or re.search(
        rf"(?<![\w.-])(?:PRs?|{re.escape(ref.repo.split('/')[-1])})?#{ref.number}\b|(?<![\w./-])/?pull/{ref.number}\b",
        short, re.IGNORECASE)]
    # A PR of another card is not one of this card's. ``name#12`` does not count: reasons use it for related PRs.
    some = bool(said or full or re.search(r"(?<![\w.-])PRs?\s*#\d+\b|(?<![\w./-])/?pull/\d+\b", short, re.IGNORECASE))
    return (said[0] if len(said) == 1 else None), some


def pr_of_reason(conn: sqlite3.Connection, task_id: str, reason: str, findings: str) -> Any:
    """The card's one own PR that the reason of a send-back opens with, or None. Further down a reason mentions PRs it is
    not about ("land order stays: router first, then hermes-home#12"). A send-back that names more of the card's PRs may
    open with one it approves ("#12 is sound. #11: one fault"): that one counts only when the ``findings`` name it alone."""
    from hermes_cli import kanban_db as kb

    own = _fleet(*kb._card_recorded_pr_refs(conn, task_id))
    opening = re.match(r"(?s).{0,100}(?!\S)", reason.lstrip())   # whole words: half a number is another PR
    first = _named_by(opening[0] if opening else "", own)[0]
    return first if first in (_named_by(f"{reason}\n{findings}", own)[0], _named_by(findings, own)[0]) else None


def _send_back_pr(conn: sqlite3.Connection, task_id: str, record: dict, reason: str) -> Any:
    """The PR a send-back is about, or None when nobody said which: the one its review ``record`` names, else the card's
    own one its reason names, else the only one of the newest hand-back that is still to be landed."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_open_pr import extract_pr_refs, recorded_pr_refs

    if record.get("pr"):
        named = extract_pr_refs(str(record["pr"]))
        return next(iter(_fleet(str(record["pr"])).values()), None) if len(named) == 1 else None
    own = _fleet(*kb._card_recorded_pr_refs(conn, task_id))
    said, some = _named_by(reason, own)
    if some:
        return said
    if rec.record_switch.mode("prs") == "on":   # as the routed reader: the refs include what the card has already landed
        rows = [row for row in prs_for_card(task_id, open_only=False, conn=conn) if row.role == IMPLEMENTS]
        for row in rows:
            if row.end_reason in ("merged", "abandoned") and not any(
                    r.ended_at is None and (r.repo, r.number) == (row.repo, row.number) for r in rows):
                own.pop((row.repo, row.number), None)
    for run in reversed(kb.list_runs(conn, task_id)):
        handed = [own[key] for key in _fleet(*recorded_pr_refs(run.metadata)) if key in own]
        if handed:
            return handed[0] if len(handed) == 1 else None
    return None


def send_back_target(conn: sqlite3.Connection, task_id: str, coverage_text: str, reason: str) -> dict:
    """``pr``, ``head_sha`` and ``base_sha`` of the diff a send-back judged, for its event: what its review record says
    was read. GitHub is asked for a head only when the record gives a short one, which its answer must complete, or when
    there is no record. A head the record says nobody read, and a base nobody recorded, stay unset. With no PR to name,
    the routed head alone. A send-back never fails for it."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_handback_head as hh

    known: dict = {}
    try:
        reader = hh._default_reader()
        record = json.loads(coverage_text) if coverage_text else {}
        if not coverage_text and reader is not None:
            run = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            record = _run_record(conn, task_id, run[0])[0] if run and run[0] else {}
        read = _sha(record.get("head_sha"), _SHORT_SHA) or ""   # whole, short, or "" for none
        unread = bool(record.get("head_sha")) and not read
        ref = _send_back_pr(conn, task_id, record, reason) if reader is not None else None
        if ref is not None and reader is not None:
            known["pr"] = f"{ref.repo}#{ref.number}"
            head = None if unread else _sha(read) or _sha((reader(ref.repo, ref.number) or {}).get("head"), _SHORT_SHA)
            if head and head.startswith(read):
                known["head_sha"] = head
                base = _sha(record.get("base_sha")) if read else None   # a base alone is of no known diff
                if base:
                    known["base_sha"] = base
            return known
    except Exception as exc:  # health: allow BLE001 -- fail-open: the reader side holds a headless send-back; logged
        kb._log.warning("send-back of %s: its PR could not be read (%s: %s)", task_id, type(exc).__name__, exc)
        return known
    routed = None if unread else kb._send_back_routed_head(conn, task_id)
    # Another head than the record's: a later push, or another PR of the card. A reader then takes the record's.
    return {"head_sha": routed} if routed and routed.lower().startswith(read) else {}


# --- pr_verdicts ----------------------------------------------------------------------------------

def _text(value: Any) -> str:
    return re.sub(r"[-\s]+", "_", str(value).strip().lower())


def _sha(value: Any, shape: re.Pattern = _SHA) -> Optional[str]:
    text = str(value or "").strip()
    return text.lower() if shape.fullmatch(text) else None


def _machine(record: dict) -> bool:
    """The record says a machine wrote it. Believed: it only takes authority away."""
    return _text(record.get("operator_kind")) == "machine"


def _pr(record: dict) -> tuple[Optional[str], Optional[int]]:
    """The one PR a record names, or two Nones."""
    from hermes_cli.kanban_open_pr import extract_pr_refs

    refs = extract_pr_refs(str(record.get("pr") or ""))
    return _key(refs[0].repo, refs[0].number) if len(refs) == 1 else (None, None)


def _add(conn: sqlite3.Connection, task_id: str, record: dict, *, verdict: str, head: Optional[str], by: str, proof: str,
         posted: str, pr: tuple, cycle_id: Optional[int], comment_id: Optional[int], event_id: Optional[int] = None,
         grant_id: Optional[str] = None, run_id: Optional[int] = None) -> Optional[int]:
    if _machine(record) and proof in _OPERATOR_PROOFS:
        proof = "machine"
    kind = _KINDS.get(_text(record.get("kind"))) or ("operator" if proof in _OPERATOR_PROOFS else "review")
    read, over = record.get("sendback_read"), record.get("over_sendback")
    horizon = read.get("horizon_event_id") if isinstance(read, dict) else None
    why = over.get("why") if isinstance(over, dict) else None
    return conn.execute(
        "INSERT INTO pr_verdicts (task_id, cycle_id, repo, number, head_sha, base_sha, verdict, kind, by_actor, proof, "
        "read_event, override_why, record, comment_id, event_id, grant_id, run_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, cycle_id, *pr, head, _sha(record.get("base_sha")), verdict, kind, by, proof,
         horizon if type(horizon) is int else None, str(why) if why else None, posted, comment_id, event_id, grant_id,
         run_id, int(time.time()))).lastrowid


@dataclass(frozen=True)
class Said:
    """The verdicts in one comment, and who proved what about its writer."""
    author: str
    proof: str
    records: list[rec.Posted]
    holds: bool   # an operator's words send the card back, whatever records stand beside them
    run_id: Optional[int]
    grant_id: Optional[str]


def _verdict(record: dict) -> str:
    return _VERDICTS.get(_text(record.get("verdict")), "no_verdict")


def read_comment(author: str, body: str, *, run_id: Optional[int], grant_id: Optional[str] = None) -> Optional[Said]:
    """What :func:`record_comment` will store, None for nothing. Call it before the write lock: the proof reads
    ``task_runs`` of every board. ``author`` is the signer, without a grant's marker."""
    def read() -> Optional[Said]:
        if "review_coverage:" not in body and not _PROSE.search(body):
            return None
        by = author.strip()
        proof = rec.comment_proof(by, run_id=run_id, grant_id=grant_id)
        records, words = rec.coverage_lines(body)
        # A record that states no verdict of its own is words too.
        words += [p.text for p in records if not p.record.get("verdict") and not _machine(p.record)]
        leads = bool(records) and any(map(_LEADS.match, words))
        if leads and _machine(records[0].record):
            records, holds = [], True   # a send-back that quotes a machine's records means none of them
        else:
            holds = proof in _OPERATOR_PROOFS and (leads or any(map(_PROSE.search, words)))
        # As the landing gate reads them: a send-back counts wherever it stands, anything else outside code only.
        records = [p for p in records if p.prose or _verdict(p.record) == CHANGES_REQUESTED]
        return Said(by, proof, records, holds, run_id, grant_id) if records or holds else None
    return rec.prepare("reviews", read)


def sent_back(conn: sqlite3.Connection, task_id: str, comment: Optional[Said], *, run_id: int, held_run: Optional[int],
              session_ref: Optional[str], machine: bool = False) -> Optional[Said]:
    """``comment`` (:func:`read_comment` with no run) as the record a send-back posts on the run it closes. That link is
    no proof of its author: the rules are those of the comment's own stamp (:func:`kanban_actors.stamp_comment`).
    ``machine``: automation sent the card back, so what it posts is no operator's word either."""
    def read() -> Optional[Said]:
        from hermes_cli import kanban_actors as actors

        if comment is None:
            return None
        run, proof = actors._send_back_proof(conn, task_id, comment.author, actors.resolve(comment.author), run_id,
                                             held_run, session_ref)
        if proof == "none" or actors._typed_in_chat():
            proof = "unverified"
        elif run is not None:
            proof = "worker_run"
        else:
            proof = "machine" if machine and comment.proof in _OPERATOR_PROOFS else comment.proof
        return replace(comment, run_id=run_id, proof=proof, holds=comment.holds and proof in _OPERATOR_PROOFS)
    return rec.prepare("reviews", read)


@rec.guarded("reviews")
def record_comment(conn: sqlite3.Connection, task_id: str, comment: Optional[Said], comment_id: Optional[int]) -> None:
    """The comment is stored. One that a verb adds while it runs does not end the review: the verb does."""
    if comment is None:
        return
    at_rest = not rec.in_verb()   # a shadow row is written later
    seen = rec.prepare("reviews", lambda: _seen(conn, task_id))
    if seen is None:
        return

    def rows() -> None:
        cycle = (_now if at_rest else _current)(conn, task_id, seen)
        common: dict[str, Any] = {"by": comment.author, "proof": comment.proof, "cycle_id": cycle[0] if cycle else None,
                                  "comment_id": comment_id, "grant_id": comment.grant_id, "run_id": comment.run_id}
        if comment.holds:
            _add(conn, task_id, {}, verdict=CHANGES_REQUESTED, head=None, posted="{}", pr=(None, None), **common)
        held = [_pr(p.record) for p in comment.records if _verdict(p.record) == CHANGES_REQUESTED]
        for posted in comment.records:
            record, verdict = posted.record, _verdict(posted.record)
            pr, head = _pr(record), _sha(record.get("head_sha"))
            if verdict == "approve" and (
                    "pr" in record and pr[1] is None   # a PR nobody can read: it must not permit the card's others
                    or comment.holds or pr in held or held and (None, None) in (pr, *held)):
                head = None   # nor may an approval permit what its own comment holds
            _add(conn, task_id, record, verdict=verdict, head=head, posted=posted.text, pr=pr, **common)
    rec.write(conn, "reviews", rows)
