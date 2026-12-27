"""``review_cycles`` and ``pr_verdicts``: a card's review turns, and the verdicts on its PRs (ontology D1, slice A2;
switch ``records.reviews``).

A cycle opens when an implementer hands the card to review and ends with the send-back, the approval or a withdrawal.
A hand-over from one reviewer to the next stays inside it: ``implementer`` keeps the name it opened with, ``reviewer``
follows. A card that enters review with no hand-off gets a cycle whose ``implementer`` is NULL.

No verb writes a cycle. :func:`follow` reads the card's own events from the last row on, and where the card is now, and
brings the rows up to date. It is called for every event the board API writes (:func:`moved`) and for a status written
without one (:func:`raw_move`), so each way out of review closes the cycle and leaves a verdict in :func:`_write_end`,
the one place that does either. What another process did with the switch off is in the events too, and is made up for.

A verdict is one row for each ``review_coverage:`` line of a comment, for each end of a review (a send-back is
``changes_requested``; an approval or a withdrawal is ``no_verdict``: it never permits), and for an operator's prose
"CHANGES REQUESTED". A row with no ``head_sha`` never permits. ``proof`` says how the writer was proven; a reader that
lets a PR through checks it.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Iterator, Optional

from hermes_cli import kanban_event_status as status_events
from hermes_cli import kanban_records as rec
from hermes_cli import record_switch
from hermes_cli.kanban_records_prs import _key

APPROVED, CHANGES_REQUESTED, WITHDRAWN = "approved", "changes_requested", "withdrawn"
_OUT = ("ready", "done", "archived")                      # a card here is not in review and does not wait to go back
_WAITS = ("blocked", "todo", "scheduled", "triage")
_OPERATOR_PROOFS = ("operator", "grant")
_VERDICTS = {**dict.fromkeys(("approve", "approved"), "approve"),
             **dict.fromkeys(("changes_requested", "request_changes", "changes_needed", "block", "blocked", "reject",
                              "rejected"), CHANGES_REQUESTED)}
_KINDS = {"derived": "derived", "owner": "owner", "auto_revert": "auto_revert", "verifier": "verifier",
          "scoped": "verifier"}   # ``scoped``: what a verifier's own stamps carry
# Anywhere in a comment, negated or quoted too ("No CHANGES REQUESTED here"): the landing gate of today (hermes-home
# scripts/changes_hold.py, CR_RE) holds on the same words, and a row that says less would let a held PR through.
_PROSE = re.compile(r"\b(?:CHANGES[-_ ]REQUESTED|REQUEST[-_ ]CHANGES)\b")
# The gate's operator_identity.SEND_BACK_LINE: over records it takes for quotes, a line that leads with one is the verdict.
_PROSE_LEADS = re.compile(r"^[\s>*_#`~+\-]*(?:(?i:verdict)\s*[:=]\s*[*_`]*\s*)?(?:CHANGES[-_ ](?:REQUESTED|NEEDED)|"
                          r"REQUEST[-_ ]CHANGES|BLOCK(?:ED)?|REJECT(?:ED)?)\b", re.M)
_SHA = re.compile(r"[0-9a-fA-F]{40}")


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
    """Not one of a card that another program took out of review: its row closes at the card's next event."""
    rows = rec.read_everywhere(ReviewCycle, "review_cycles", "WHERE task_id = ? AND closed_at IS NULL AND EXISTS "
                               "(SELECT 1 FROM tasks t WHERE t.id = task_id AND t.status NOT IN "
                               "('blocked', 'ready', 'done', 'archived'))", (task_id,))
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


# --- review_cycles: what the card's events say ---------------------------------------------------

@dataclass(frozen=True)
class _Turn:
    """A ``review_cycles`` row, stored (``id``) or to be stored."""
    id: Optional[int]
    implementer: Optional[str]
    reviewer: Optional[str]
    opened_at: int
    open_event: int
    closed_at: Optional[int] = None
    close_event: Optional[int] = None
    outcome: Optional[str] = None


@dataclass(frozen=True)
class _Event:
    id: Optional[int]   # None: the status was written without an event
    kind: str
    payload: dict
    run_id: Optional[int]
    actor: Optional[str]
    at: int

    @property
    def lands(self) -> Optional[str]:
        """The status the card has after it. An event with no stamp: from its kind."""
        said = status_events.status_after(self.payload) or self.payload.get("to_status") or self.payload.get("status")
        return said or {"gave_up": "blocked", "archived": "archived"}.get(self.kind)

    @property
    def blocks(self) -> bool:
        """Somebody blocked the card; an unblock takes it back to the same turn. A wait for a parent that reopened is
        no block: the review goes on by itself."""
        return self.kind in ("blocked", "block_loop_detected") or self.lands == "blocked" or (
            self.kind == "dependency_wait" and self.payload.get("kind") == "dependency")


_COLS = "id, implementer, reviewer, opened_at, open_event, closed_at, close_event, outcome"
# ``+kind``: by the index on kind SQLite reads every event of the board of that kind.
_EVENTS = ("SELECT id, kind, payload, run_id, actor_profile, created_at FROM task_events "
           f"WHERE task_id = ? AND kind != 'heartbeat' AND +kind IN ({', '.join('?' * len(status_events.STATUS_CHANGING_KINDS))})")
_KIND_ARGS = tuple(sorted(status_events.STATUS_CHANGING_KINDS))


def _event(row: tuple) -> _Event:
    from hermes_cli.kanban_db import _json_dict

    return _Event(row[0], row[1], _json_dict(row[2]), row[3], row[4], row[5])


def _newest(conn: sqlite3.Connection, task_id: str) -> int:
    return conn.execute("SELECT max(id) FROM task_events WHERE task_id = ? AND kind != 'heartbeat'",
                        (task_id,)).fetchone()[0] or 0


class _Story:
    """The review turns of one card, read from its events: from the last stored row on, or, without one, the last review
    only."""

    def __init__(self, conn: sqlite3.Connection, task_id: str):
        self.conn, self.task_id = conn, task_id
        self.turns: list[_Turn] = []          # the ones to store, oldest first; the last may be the stored one
        self.ends: list[tuple[int, _Event, str]] = []   # (index of the turn, what ended it, its outcome)
        self.in_review = self.parked = self.completed = False
        self.given: Optional[str] = None      # who got the card while a block held it
        self.last = 0                         # the newest event read
        row = conn.execute(f"SELECT {_COLS} FROM review_cycles WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                           (task_id,)).fetchone()
        self.stored = _Turn(*row) if row else None
        if self.stored:
            self.turns.append(self.stored)
            after = self._resume_from(self.stored)
        else:
            after = (conn.execute("SELECT max(id) FROM task_events WHERE task_id = ? AND +kind = 'review_requested'",
                                  (task_id,)).fetchone()[0] or 0) - 1
        if after < 0:
            return
        self.last = after
        for row in conn.execute(f"{_EVENTS} AND id > ? ORDER BY id", (task_id, *_KIND_ARGS, after)).fetchall():
            event = _event(tuple(row))
            self._read(event)
            self.last = event.id or after
        self._compare_with_now()

    def _resume_from(self, turn: _Turn) -> int:
        """A turn that is open is read again from its start, a closed one from its end."""
        if turn.closed_at is None:
            self.in_review = True
            self.turns[-1] = replace(turn)
            return turn.open_event or 0
        end = self.conn.execute(f"{_EVENTS} AND id = ?", (self.task_id, *_KIND_ARGS, turn.close_event)).fetchone()
        if end:
            event = _event(tuple(end))
            self.completed = event.kind == "completed"
            self.parked = turn.outcome == WITHDRAWN and event.blocks
        return turn.close_event or 0

    @property
    def turn(self) -> Optional[_Turn]:
        return self.turns[-1] if self.turns else None

    @property
    def open(self) -> bool:
        return bool(self.turns) and self.turns[-1].closed_at is None

    def _open(self, event: _Event, implementer: Optional[str]) -> None:
        assert event.id is not None
        self.turns.append(_Turn(None, implementer, event.payload.get("reviewer"), event.at, event.id))
        self.in_review, self.parked, self.completed = True, False, False

    def _close(self, event: _Event, outcome: str, *, parked: bool = False) -> None:
        self.turns[-1] = replace(self.turns[-1], closed_at=event.at, outcome=outcome,
                                 close_event=event.id or self.last)
        self.ends.append((len(self.turns) - 1, event, outcome))
        self.in_review, self.parked, self.completed = False, parked, event.kind == "completed"

    def _go_on(self, reviewer: Optional[str]) -> None:
        """The same turn, open; ``reviewer`` when the event names one."""
        turn = self.turns[-1]
        self.turns[-1] = replace(turn, closed_at=None, close_event=None, outcome=None,
                                 reviewer=reviewer or self.given or turn.reviewer)
        self.in_review, self.parked, self.completed, self.given = True, False, False, None

    def _read(self, event: _Event) -> None:
        reader = getattr(self, f"_on_{event.kind}", None)
        if reader:
            reader(event)
        else:
            self._landed(event, "blocked" if event.blocks else event.lands)

    def _landed(self, event: _Event, status: Optional[str]) -> None:
        if status == "review":
            if self.open or self.parked:
                self._go_on(None)
        elif status in _OUT:
            if self.open:
                self._close(event, WITHDRAWN)
            self.parked = False
        elif status == "blocked" and self.open:
            self._close(event, WITHDRAWN, parked=True)
        elif status in _WAITS:
            self.in_review = False

    def _on_review_requested(self, event: _Event) -> None:
        said = event.payload
        if said.get("source") == "lifecycle_entry_repair":   # made up by a trigger: the name in it is a guess
            if self._came_back(event):
                self._go_on(said.get("reviewer"))
                return
            if self.open:
                self._close(event, WITHDRAWN)
            self._open(event, None)
        elif self.open or self.parked or (self.completed and said.get("provenance")):   # a reopen names provenance
            self._go_on(None)
            self.turns[-1] = replace(self.turns[-1], reviewer=said.get("reviewer"))
        else:
            self._open(event, said.get("implementer"))

    def _came_back(self, event: _Event) -> bool:
        """The card only waited since it last left review: it is the same turn."""
        left = event.payload.get("review_exit_id")
        return bool(left and self.turns) and self.turns[-1].outcome in (None, WITHDRAWN) and self._only_waited(left)

    def _only_waited(self, left: int) -> bool:
        """By the board's own journal of status writes, which no writer can skip, from the row that took the card out of
        review."""
        path = []
        for (status,) in self.conn.execute(
                "SELECT new_status FROM task_status_audit WHERE task_id = ? AND id >= ? AND old_status IS NOT new_status "
                "ORDER BY id", (self.task_id, left)):
            if status == "review":
                break
            path.append(status)
        if path[:1] == ["running"]:   # a reviewer's run
            del path[0]
        return bool(path) and set(path) <= set(_WAITS)

    def _on_assigned(self, event: _Event) -> None:
        if self.open:
            self.turns[-1] = replace(self.turns[-1], reviewer=event.payload.get("assignee"))
        elif self.parked:
            self.given = event.payload.get("assignee")

    def _on_claimed(self, event: _Event) -> None:
        if event.payload.get("source_status") != "review":
            self._landed(event, "ready")   # somebody works on the card again
        elif self.open:
            self.in_review = True

    def _on_changes_requested(self, event: _Event) -> None:
        if self.open:
            self._close(event, CHANGES_REQUESTED)
        self.parked = False

    def _on_sendback(self, event: _Event) -> None:
        if event.payload.get("delivery") == "requeued":
            self._on_changes_requested(event)

    def _on_completed(self, event: _Event) -> None:
        if self.open:
            replaced = event.payload.get("superseded_by") or event.payload.get("external")
            self._close(event, APPROVED if self.in_review and not replaced else WITHDRAWN)
        self.parked = False

    def _on_reopened(self, event: _Event) -> None:
        if not self.completed:
            self._landed(event, event.payload.get("to_status"))
        elif event.payload.get("to_status") == "review":
            self._go_on(event.payload.get("assignee"))
        else:   # the approval was void
            self.turns[-1] = replace(self.turns[-1], outcome=WITHDRAWN)
            self.completed = False

    def _compare_with_now(self) -> None:
        """A status written without an event."""
        from hermes_cli.kanban_db import _retry_status_for_run

        now = self.conn.execute("SELECT status, current_run_id FROM tasks WHERE id = ?", (self.task_id,)).fetchone()
        if now is None or not self.open:
            return
        status = now[0]
        if status == "running" and _retry_status_for_run(self.conn, self.task_id, now[1]) != "review":
            status = "ready"
        elif status == "todo":   # also where a trigger puts a person's card that was made ready
            left = self.conn.execute("SELECT max(id) FROM task_status_audit WHERE task_id = ? AND old_status = 'review' "
                                     "AND new_status != 'review'", (self.task_id,)).fetchone()[0]
            status = status if left is None or self._only_waited(left) else "ready"
        self._landed(_Event(None, "", {}, None, None, int(time.time())), status)


# --- review_cycles: write ------------------------------------------------------------------------

@dataclass
class _Mine:
    """What this process did to one card in one transaction."""
    events: set[int] = field(default_factory=set)
    raw: bool = False


# Per connection: the open transaction's list of post-commit actions, which is its identity, and its cards.
_MINE: weakref.WeakKeyDictionary[sqlite3.Connection, tuple[Optional[list], dict[str, _Mine]]] = weakref.WeakKeyDictionary()
# Per connection: card -> (head, PR) request_changes read from GitHub, and who calls it.
_ROUTED: weakref.WeakKeyDictionary[sqlite3.Connection, dict[str, tuple]] = weakref.WeakKeyDictionary()


def _transaction(conn: sqlite3.Connection) -> Optional[list]:
    """The post-commit actions of the ``write_txn`` that is open on ``conn``."""
    from hermes_cli.kanban_db_connect import _POST_COMMIT

    entry = _POST_COMMIT.get(id(conn))
    return entry[1] if entry is not None and entry[0] is conn else None


def _mine(conn: sqlite3.Connection, task_id: str) -> _Mine:
    txn, held = _transaction(conn), _MINE.get(conn)
    if held is None or held[0] is not txn or txn is None:
        held = _MINE[conn] = (txn, {})
    return held[1].setdefault(task_id, _Mine())


def moved(conn: sqlite3.Connection, task_id: str, kind: str, event_id: Optional[int]) -> None:
    """``_append_event`` wrote a card's event."""
    if record_switch.mode("reviews") == "off" or kind not in status_events.STATUS_CHANGING_KINDS or event_id is None:
        return
    mine = _mine(conn, task_id)
    mine.events.add(event_id)
    follow(conn, task_id, mine)


def raw_move(conn: sqlite3.Connection, task_id: str) -> None:
    """A trigger saw a status change, or a made-up hand-off (:func:`kanban_lifecycle_guards.install_session`). Raises
    nothing: the board's own statement is running. Inside ``write_txn`` the rows wait for its commit, by when the events
    are there. Outside it nothing runs after the statement, so they are written now, with no savepoint: a statement that
    fails undoes itself."""
    if record_switch.mode("reviews") == "off":
        return

    def now(path: Optional[str]) -> None:
        rec.leave_room(conn, path)
        _write(conn, task_id, _Mine(raw=True))

    try:
        if _transaction(conn) is None:
            rec.attempt(conn, "reviews", now, BaseException)
        else:
            mine = _mine(conn, task_id)
            mine.raw = True
            rec.write_after(conn, "reviews", lambda: _write(conn, task_id, mine),
                            lambda: _anything_new(conn, task_id, mine))
    except BaseException as exc:
        rec.failed("reviews", exc)


def follow(conn: sqlite3.Connection, task_id: str, mine: Optional[_Mine] = None) -> None:
    """Bring the card's rows up to date with its events."""
    known = mine or _Mine()
    rec.write(conn, "reviews", lambda: _write(conn, task_id, known), lambda: _anything_new(conn, task_id, known))


def _story(conn: sqlite3.Connection, task_id: str, mine: _Mine) -> tuple[_Story, list[tuple[int, _Event, str]]]:
    """The card's turns, and the ends that have no verdict yet. Without a stored row a review that was over before is
    history from before the switch: nothing to store."""
    story = _Story(conn, task_id)
    if story.stored is None and not story.open and not any(
            end.id in mine.events or (end.id is None and mine.raw) for _turn, end, _outcome in story.ends):
        story.turns.clear()
        story.ends.clear()
    have = {row[0] for row in conn.execute("SELECT event_id FROM pr_verdicts WHERE task_id = ?", (task_id,))
            } if story.ends else set()
    return story, [end for end in story.ends if end[1].id is None or end[1].id not in have]


def _anything_new(conn: sqlite3.Connection, task_id: str, mine: _Mine) -> bool:
    story, ends = _story(conn, task_id, mine)
    if any(end.id is None or end.id in mine.events for _turn, end, _outcome in ends):
        routed = _ROUTED.setdefault(conn, {})   # who calls, before the write lock: it reads task_runs of every board
        head, pr, who = routed.get(task_id, (None, None, None))
        routed[task_id] = (head, pr, who or rec.caller_proof())
    return bool(ends) or story.turns != ([story.stored] if story.stored else [])


def _write(conn: sqlite3.Connection, task_id: str, mine: _Mine) -> None:
    story, ends = _story(conn, task_id, mine)
    ids = []
    for turn in story.turns:
        values = (turn.implementer, turn.reviewer, turn.opened_at, turn.open_event, turn.closed_at, turn.close_event,
                  turn.outcome)
        if turn.id is None:
            ids.append(conn.execute(
                "INSERT INTO review_cycles (task_id, implementer, reviewer, opened_at, open_event, closed_at, close_event, "
                "outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (task_id, *values)).lastrowid)
        else:
            ids.append(turn.id)
            if turn != story.stored:
                conn.execute("UPDATE review_cycles SET implementer = ?, reviewer = ?, opened_at = ?, open_event = ?, "
                             "closed_at = ?, close_event = ?, outcome = ? WHERE id = ?", (*values, turn.id))
    if ends:
        head, pr, who = _ROUTED.get(conn, {}).pop(task_id, (None, None, None))
        for turn_no, event, outcome in ends:
            own = event.id is None or event.id in mine.events
            _write_end(conn, task_id, ids[turn_no], event, outcome, routed=(head, pr) if own else (None, None),
                       who=(who or rec.caller_proof()) if own else None)


def route(conn: sqlite3.Connection, task_id: str, head: Optional[str], pr: Optional[str]) -> None:
    """``request_changes`` is about to send the card back; it read ``head`` of ``pr`` from GitHub. Before the write
    lock."""
    who = rec.prepare("reviews", rec.caller_proof)
    if who:
        _ROUTED.setdefault(conn, {})[task_id] = (head, pr, who)


# --- pr_verdicts ----------------------------------------------------------------------------------

def _text(value: Any) -> str:
    return re.sub(r"[-\s]+", "_", str(value).strip().lower())


def _sha(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text.lower() if _SHA.fullmatch(text) else None


def _loads(text: str) -> Optional[dict]:
    try:
        record = json.loads(text)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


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
         grant_id: Optional[str] = None, run_id: Optional[int] = None) -> None:
    if _machine(record) and proof in _OPERATOR_PROOFS:
        proof = "machine"
    kind = _KINDS.get(_text(record.get("kind"))) or ("operator" if proof in _OPERATOR_PROOFS else "review")
    read, over = record.get("sendback_read"), record.get("over_sendback")
    horizon = read.get("horizon_event_id") if isinstance(read, dict) else None
    why = over.get("why") if isinstance(over, dict) else None
    conn.execute(
        "INSERT INTO pr_verdicts (task_id, cycle_id, repo, number, head_sha, base_sha, verdict, kind, by_actor, proof, "
        "read_event, override_why, record, comment_id, event_id, grant_id, run_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, cycle_id, *pr, head, _sha(record.get("base_sha")), verdict, kind, by, proof,
         horizon if type(horizon) is int else None, str(why) if why else None, posted, comment_id, event_id, grant_id,
         run_id, int(time.time())))


def _run_coverage(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> tuple[Optional[int], str, dict]:
    """``(comment id, JSON as posted, record)`` of the run's newest coverage comment, when the kernel takes it for a
    review record (``_validate_review_coverage``)."""
    from hermes_cli.kanban_db import _review_coverage_payload, _review_coverage_record_error

    rows = () if run_id is None else conn.execute(
        "SELECT id, body FROM task_comments WHERE task_id = ? AND run_id = ? AND body LIKE '%review_coverage:%' "
        "ORDER BY id DESC", (task_id, run_id)).fetchall()
    for comment_id, body in rows:
        for line in reversed(body.splitlines()):
            posted = _review_coverage_payload(line)
            record = _loads(posted) if posted is not None else None
            if posted is not None and record is not None:
                return (None, "{}", {}) if _review_coverage_record_error(record) else (comment_id, posted, record)
    return None, "{}", {}


def _write_end(conn: sqlite3.Connection, task_id: str, cycle_id: int, event: _Event, outcome: str, *, routed: tuple,
               who: Optional[tuple[str, str]]) -> None:
    """The verdict a review ended with. Its PR and head: from the run's coverage comment, else the PR the send-back was
    routed for, else the one PR the card implements. ``who`` None: another process ended it, seen only in its event."""
    said = event.payload
    comment_id, posted, record = _run_coverage(conn, task_id, event.run_id)
    producer = event.kind == "sendback"
    head, routed_pr = routed
    if producer:
        head, routed_pr = said.get("head"), f"{said.get('repo')}#{said.get('pr')}"
    elif head is None:
        head = said.get("head_sha")
    routed_key, pr = _pr({"pr": routed_pr}), _pr(record)
    if pr[1] is None:
        pr = routed_key
    if pr[1] is None:
        mine = conn.execute("SELECT repo, number FROM card_prs WHERE task_id = ? AND role = 'implements' "
                            "AND ended_at IS NULL", (task_id,)).fetchall()
        pr = tuple(mine[0]) if len(mine) == 1 else pr
    sha = _sha(record.get("head_sha"))
    if sha is None and pr == routed_key:   # never another PR's head
        sha = _sha(head)
    by, proof = who or (event.actor or "unknown", "unverified")
    machine = producer or said.get("operator_kind") == "machine"
    _add(conn, task_id, {**record, "operator_kind": "machine"} if machine else record,
         verdict=CHANGES_REQUESTED if outcome == CHANGES_REQUESTED else "no_verdict", head=sha, by=by, proof=proof,
         posted=posted, pr=pr, cycle_id=cycle_id, comment_id=comment_id, event_id=event.id, run_id=event.run_id)


# --- pr_verdicts: comments ------------------------------------------------------------------------

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_IN_CONTAINER = re.compile(r"[ \t>*+\-\d.)]*(?:`{3,}|~{3,})")


def _outside_code(body: str) -> Iterator[tuple[int, str, bool]]:
    """``(line number, line, exact)`` of the lines outside a code block. A fence in a quote or a list item ends its
    block at the next one. From the first fence on that does not start its line ``exact`` is False: the landing gate
    (hermes-home review_of_record.prose_index) counts no approval from there."""
    fence, nested, exact = "", False, True
    for n, line in enumerate(body.splitlines()):
        m = _FENCE.match(line)
        if fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
            exact = exact and not (m and line[0] == " ")
        elif not nested and m and not (m[1][0] == "`" and "`" in m[2]):
            fence, exact = m[1], exact and line[0] != " "
        elif _FENCE_IN_CONTAINER.match(line):
            exact = False
            nested = nested != (line.count("```") % 2 == 1 or "~~~" in line)
        elif not nested and not line.expandtabs(4).startswith("    "):
            yield n, line, exact


@dataclass(frozen=True)
class Said:
    """The verdicts in one comment, and who proved what about its writer."""
    author: str
    proof: str
    records: list[tuple[str, dict, str, bool]]   # (JSON as posted, record, verdict, may name a head)
    holds: bool                                  # an operator's CHANGES REQUESTED outside its own records
    run_id: Optional[int]
    grant_id: Optional[str]


def _records(body: str) -> tuple[list[tuple[str, dict, str, bool]], str]:
    """The comment's records, and the rest of its text. A record in backticks is an example when it approves."""
    from hermes_cli.kanban_db import _review_coverage_payload

    rest, out = dict(enumerate(body.splitlines())), []
    for n, line, exact in _outside_code(body):
        posted = _review_coverage_payload(line)
        record = _loads(posted) if posted is not None else None
        if posted is None or record is None:
            continue
        verdict = _VERDICTS.get(_text(record.get("verdict")), "no_verdict")
        if verdict == "approve" and line.strip().startswith("`"):
            continue
        out.append((posted, record, verdict, exact))
        if record.get("verdict"):
            del rest[n]
    return out, "\n".join(rest.values())


def _quoted_hold(text: str) -> bool:
    """A send-back in a code block: the gate reads that as one too."""
    from hermes_cli.kanban_db import _review_coverage_payload

    records = (_loads(p) for p in map(_review_coverage_payload, text.splitlines()) if p is not None)
    return any(r and _VERDICTS.get(_text(r.get("verdict"))) == CHANGES_REQUESTED for r in records)


def read_comment(author: str, body: str, *, run_id: Optional[int], grant_id: Optional[str] = None) -> Optional[Said]:
    """What :func:`record_comment` will store, None for nothing. Call it before the write lock: the proof reads
    ``task_runs`` of every board. ``author`` is the signer, without a grant's marker."""
    def read() -> Optional[Said]:
        from hermes_cli.kanban_identity import is_operator_label

        if "review_coverage:" not in body and not _PROSE.search(body):
            return None
        by = author.strip()
        records, rest = _records(body)
        holds = bool(grant_id or is_operator_label(by)) and bool(
            _PROSE.search(rest) or _quoted_hold(rest) or (records and _PROSE_LEADS.search(rest)))
        if not records and not holds:
            return None
        return Said(by, rec.comment_proof(by, run_id=run_id, grant_id=grant_id), records, holds, run_id, grant_id)
    return rec.prepare("reviews", read)


def record_comment(conn: sqlite3.Connection, task_id: str, comment: Optional[Said], comment_id: Optional[int]) -> None:
    """The comment is stored. One comment can hold and approve: the hold is its newest row, and an approval beside it
    names no head."""
    if comment is None:
        return
    at = rec.prepare("reviews", lambda: _newest(conn, task_id))

    def rows() -> None:
        cycle = conn.execute("SELECT id FROM review_cycles WHERE task_id = ? AND open_event <= ? AND (closed_at IS NULL "
                             "OR close_event > ?) ORDER BY id DESC LIMIT 1", (task_id, at, at)).fetchone()
        common: dict[str, Any] = {"by": comment.author, "proof": comment.proof, "cycle_id": cycle[0] if cycle else None,
                                  "comment_id": comment_id, "grant_id": comment.grant_id, "run_id": comment.run_id}
        holding = comment.holds or (bool(comment.records) and comment.records[0][2] == CHANGES_REQUESTED)
        for posted, record, verdict, exact in sorted(comment.records, key=lambda r: r[2] == CHANGES_REQUESTED):
            pr, head = _pr(record), _sha(record.get("head_sha"))
            if verdict == "approve" and (holding or not exact or (record.get("pr") and pr[1] is None)):
                head = None   # ... or it names a PR nobody can read: it must not permit the card's others
            _add(conn, task_id, record, verdict=verdict, head=head, posted=posted, pr=pr, **common)
        if comment.holds:
            _add(conn, task_id, {}, verdict=CHANGES_REQUESTED, head=None, posted="{}", pr=(None, None), **common)
    follow(conn, task_id)   # its own transaction: a card whose turns cannot be read still has its verdicts
    rec.write(conn, "reviews", rows)
