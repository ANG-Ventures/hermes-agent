"""``review_cycles`` and ``pr_verdicts``: a card's review turns, and the verdicts on its PRs (ontology D1, slice A2;
switch ``records.reviews``).

A cycle opens when an implementer hands the card to review and ends with the send-back, the approval or a withdrawal.
A hand-over from one reviewer to the next stays inside it: ``implementer`` keeps the name it opened with, ``reviewer``
follows. A card that enters review with no hand-off gets a cycle whose ``implementer`` is NULL
(:func:`kanban_lifecycle_guards.install_session`).

A verdict is one row for each ``review_coverage:`` line of a comment, for a send-back, and for an operator's prose
"CHANGES REQUESTED". A row with no ``head_sha`` holds and never permits. ``proof`` says how the writer was proven; a
reader that lets a PR through checks it.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from hermes_cli import kanban_records as rec
from hermes_cli import record_switch
from hermes_cli.kanban_records_prs import _key

APPROVED, CHANGES_REQUESTED, WITHDRAWN = "approved", "changes_requested", "withdrawn"
BLOCKS = ("blocked", "block_loop_detected", "dependency_wait", "gave_up")   # gave_up: the failure breaker
_OPERATOR_PROOFS = ("operator", "grant")
_VERDICTS = {**dict.fromkeys(("approve", "approved"), "approve"),
             **dict.fromkeys(("changes_requested", "request_changes", "changes_needed", "block", "blocked", "reject",
                              "rejected"), CHANGES_REQUESTED)}
_KINDS = {"derived": "derived", "owner": "owner", "auto_revert": "auto_revert", "verifier": "verifier",
          "scoped": "verifier"}   # ``scoped``: what a verifier's own stamps carry
# Anywhere in a line, a negated one too ("No CHANGES REQUESTED here"): the landing gate of today (hermes-home
# scripts/changes_hold.py, CR_RE) holds on the same words, and a row that says less would let a held PR through.
_PROSE = re.compile(r"\b(?:CHANGES[-_ ]REQUESTED|REQUEST[-_ ]CHANGES)\b")
_PROSE_LEADS = re.compile(r"[\s>*_#`~+\-]*(?:(?i:verdict)\s*[:=]\s*[*_`]*\s*)?" + _PROSE.pattern)
_INNER_FENCE = re.compile(r"[ \t>*+\-\d.)]+(?:`{3,}|~{3,})")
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


# --- review_cycles: after the caller's events ------------------------------------------------------

# The card's own events, newest first. ``+kind``: by the index on kind SQLite reads every event of the board of that kind.
_EVENTS = "FROM task_events WHERE task_id = ? AND kind != 'heartbeat' AND +kind IN "
_ENDS = {"changes_requested": CHANGES_REQUESTED, "sendback": CHANGES_REQUESTED, "archived": WITHDRAWN}
_WAITS = (*BLOCKS, "scheduled")
_AWAY, _OVER = ("blocked", "todo", "scheduled", "triage"), ("ready", "done", "archived")   # by status_after
# After one of these, what a record of an earlier event says about the card is no longer known to be true.
_MOVES = (*_ENDS, *_WAITS, "completed", "review_requested", "assigned", "claimed", "reopened", "unblocked", "promoted")
_ENDED_FIRST = tuple(kind for kind in _MOVES if kind != "assigned")   # an end stands, whoever gets the card after it


def _newest(conn: sqlite3.Connection, task_id: str, *kinds: str) -> Optional[int]:
    row = conn.execute(f"SELECT id {_EVENTS} ({', '.join('?' * len(kinds))}) ORDER BY id DESC LIMIT 1",
                       (task_id, *kinds)).fetchone()
    return row[0] if row else None


def _horizon(conn: sqlite3.Connection) -> int:
    """The newest event of the board. Under the write lock: no other process has a later one."""
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'task_events'").fetchone()
    return row[0] if row else 0


def _moved(conn: sqlite3.Connection, task_id: str, since: int, kinds: tuple = _MOVES) -> bool:
    return conn.execute(f"SELECT 1 {_EVENTS} ({', '.join('?' * len(kinds))}) AND id > ? LIMIT 1",
                        (task_id, *kinds, since)).fetchone() is not None


def _write(conn: sqlite3.Connection, task_id: str, rows: Callable[[], None], kinds: tuple = _MOVES) -> None:
    """``rows()``, unless another process has moved the card since the caller's write (an event of ``kinds``): a row is
    missing then, not wrong."""
    seen = rec.prepare("reviews", lambda: _horizon(conn))
    if seen is None:
        return

    def fn() -> None:
        if not _moved(conn, task_id, seen, kinds):
            rows()
    rec.write(conn, "reviews", fn)


def _close(conn: sqlite3.Connection, cycle_id: int, outcome: str, event_id: Optional[int]) -> None:
    conn.execute("UPDATE review_cycles SET closed_at = ?, close_event = ?, outcome = ? WHERE id = ?",
                 (int(time.time()), event_id, outcome, cycle_id))


def _reopen(conn: sqlite3.Connection, cycle_id: int, reviewer: Optional[str] = None) -> None:
    conn.execute("UPDATE review_cycles SET closed_at = NULL, close_event = NULL, outcome = NULL, "
                 "reviewer = COALESCE(?, reviewer) WHERE id = ?", (reviewer, cycle_id))


def _insert(conn: sqlite3.Connection, task_id: str, implementer: Optional[str], reviewer: Optional[str],
            event_id: Optional[int]) -> None:
    conn.execute("INSERT INTO review_cycles (task_id, implementer, reviewer, opened_at, open_event) "
                 "VALUES (?, ?, ?, ?, ?)", (task_id, implementer, reviewer, int(time.time()), event_id))


def _open_row(conn: sqlite3.Connection, task_id: str) -> Optional[tuple]:
    """``(id, open_event)`` of the card's open cycle."""
    row = conn.execute("SELECT id, open_event FROM review_cycles WHERE task_id = ? AND closed_at IS NULL",
                       (task_id,)).fetchone()
    return tuple(row) if row else None


def _exit_id(payload: dict) -> int:
    return payload.get("review_exit_id") or 0


def _since(conn: sqlite3.Connection, task_id: str, opened: int, before: int) -> tuple[Optional[tuple[int, str]], Optional[str]]:
    """What the card's events up to ``before`` (not included) say of the review opened at event ``opened``: the
    ``(event, outcome)`` that ended it, None while it goes on; and the reviewer it went to, None for no change. Processes with the switch off and connections older than the switch write
    events and no rows, so an open row alone proves nothing.

    A later entry into review is the same review when the card never left it (the same ``review_exit_id``), or left it
    for a reviewer's run or a wait."""
    row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'review_requested' AND id <= ? "
                       "ORDER BY id DESC LIMIT 1", (task_id, opened)).fetchone()
    exit_id, away, done = _exit_id(json.loads(row[0])) if row else 0, "", None
    reviewer = None
    for event, kind, text in conn.execute(
            "SELECT id, kind, payload FROM task_events WHERE task_id = ? AND kind != 'heartbeat' AND id > ? AND id < ? "
            "ORDER BY id", (task_id, opened, before)).fetchall():
        payload = json.loads(text) if text else {}
        after = payload.get("status_after")
        if kind == "reopened" and payload.get("to_status") == "review":
            done, reviewer = None, payload.get("assignee") or reviewer
        elif done:
            continue
        elif kind in _ENDS:
            return (event, _ENDS[kind]), reviewer
        elif kind == "completed":
            replaced = away == "wait" or payload.get("superseded_by") or payload.get("external")
            done = event, WITHDRAWN if replaced else APPROVED
        elif kind == "review_requested":
            if _exit_id(payload) != exit_id and not away:
                return (event, WITHDRAWN), reviewer
            exit_id, away, reviewer = _exit_id(payload), "", payload.get("reviewer") or reviewer
        elif after in _OVER or kind == "claimed" and payload.get("source_status") != "review":
            return (event, WITHDRAWN), reviewer
        elif kind == "claimed":
            away = "run"
        elif kind in _WAITS or after in _AWAY:
            away = "wait"
        if kind == "assigned":
            reviewer = payload.get("assignee") or reviewer
    return done, reviewer


def _current(conn: sqlite3.Connection, task_id: str, before: Optional[int]) -> Optional[int]:
    """The open cycle, if the card is still in it at event ``before``. One that its events ended is closed here: it
    would lend its implementer to a later review."""
    row = _open_row(conn, task_id)
    if row is None or row[1] is None or row[1] > (before or 0):
        return None
    end, reviewer = _since(conn, task_id, row[1], before or 0)
    if reviewer:   # as a process that wrote no row handed it on
        conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ? AND reviewer IS NOT ?", (reviewer, row[0], reviewer))
    if end is None:
        return row[0]
    _close(conn, row[0], end[1], end[0])
    return None


def _parked(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """The cycle the card's newest block took out of review."""
    row = conn.execute("SELECT id, close_event, outcome FROM review_cycles WHERE task_id = ? AND closed_at IS NOT NULL "
                       "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    return row[0] if row and row[1] and row[2] == WITHDRAWN and row[1] == _newest(conn, task_id, *BLOCKS) else None


def _hand_over(conn: sqlite3.Connection, task_id: str, reviewer: Optional[str], event_id: Optional[int], *,
               in_review: bool = True) -> None:
    cycle = _current(conn, task_id, event_id)
    if cycle is not None:
        conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ?", (reviewer, cycle))
    elif in_review:   # it began before the switch was on: who built the card is not known here
        _insert(conn, task_id, None, reviewer, event_id)


def _resume(conn: sqlite3.Connection, task_id: str, asked: Optional[int]) -> None:
    """The card is back in review from a block or a wait: the same cycle, with the card's assignee of now."""
    reviewer = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
    cycle = _current(conn, task_id, sys.maxsize)
    if cycle is None:
        cycle = _parked(conn, task_id)
        if cycle is None:
            _insert(conn, task_id, None, reviewer, asked)
            return
        _reopen(conn, cycle)
    conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ?", (reviewer, cycle))


def _after_commit(conn: sqlite3.Connection) -> bool:
    """A function queued now runs once the caller's ``write_txn`` has committed."""
    from hermes_cli.kanban_db_connect import _POST_COMMIT

    entry = _POST_COMMIT.get(id(conn))
    return conn.in_transaction and entry is not None and entry[0] is conn


def _settle(conn: sqlite3.Connection, rows: Callable[[], None]) -> None:
    from hermes_cli.kanban_db_connect import on_commit

    on_commit(conn, lambda: rec._shadow(conn, "reviews", rows))


# Both are called by a trigger, while a status write runs. The verbs of the kernel record their own moves; these two are
# for a status write that says nothing. After the commit the card's events tell the two apart. With the switch ``on``
# they stay outside the board's transaction too: a plain status write is not failed for want of a row.

def record_entry(conn: sqlite3.Connection, task_id: str, event_id: int, reviewer: Optional[str], at: int) -> None:
    """The card entered review with no hand-off: nobody is known to have built it. Nothing while a board import copies
    old events, which it does with the board's triggers dropped."""
    if record_switch.mode("reviews") == "off" or conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE name = 'tasks_review_handoff'").fetchone() is None:
        return
    if not _after_commit(conn):
        rec.write_in_statement(
            conn, "reviews", "review_cycles",
            "INSERT INTO review_cycles (task_id, reviewer, opened_at, open_event) SELECT ?, ?, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM review_cycles WHERE task_id = ? AND closed_at IS NULL)",
            (task_id, reviewer, at, event_id, task_id))
        return

    def rows() -> None:
        event = conn.execute("SELECT json_extract(payload, '$.source') FROM task_events WHERE id = ?", (event_id,)).fetchone()
        if event is None or event[0] != "lifecycle_entry_repair":
            return   # a hand-off adopted it
        if not _moved(conn, task_id, event_id) and _current(conn, task_id, event_id + 1) is None:
            _insert(conn, task_id, None, reviewer, event_id)
    _settle(conn, rows)


def record_exit(conn: sqlite3.Connection, task_id: str, at: int) -> None:
    """The card may have left review for good, or for a block."""
    from hermes_cli import kanban_event_status as kes

    if record_switch.mode("reviews") == "off" or _open_row(conn, task_id) is None:
        return
    if not _after_commit(conn):
        rec.write_in_statement(
            conn, "reviews", "review_cycles",
            "UPDATE review_cycles SET closed_at = ?, outcome = 'withdrawn' WHERE task_id = ? AND closed_at IS NULL",
            (at, task_id))
        return

    def rows() -> None:
        cycle, status = _open_row(conn, task_id), conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        said = conn.execute("SELECT json_extract(payload, '$.status_after'), kind, id FROM task_events WHERE task_id = ? AND "
                            "kind != 'heartbeat' AND payload LIKE '%\"status_after\"%' ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        if cycle is None or status is None or status[0] not in ("blocked", *_OVER):
            return
        told = said is not None and said[0] == status[0]   # a verb of the kernel moved it, and records it itself
        if not told or said[1] == "gave_up":
            _close(conn, cycle[0], WITHDRAWN, said[2] if told else None)
    if kes.enabled():   # else no event says which status it left
        _settle(conn, rows)


def record_review(conn: sqlite3.Connection, task_id: str, implementer: Optional[str], reviewer: Optional[str], *,
                  status: str, run_id: Optional[int]) -> None:
    """The card was handed to ``reviewer``. ``status`` and ``run_id`` are the card's before the hand-off: from review,
    or from a run that was claimed from review, it is a hand-over."""
    def rows() -> None:
        from hermes_cli.kanban_db import _retry_status_for_run

        event = _newest(conn, task_id, "review_requested")
        parked = _parked(conn, task_id) if status == "blocked" else None
        if parked is not None:
            _reopen(conn, parked)
        if parked is not None or status == "review" or (
                run_id is not None and _retry_status_for_run(conn, task_id, run_id) == "review"):
            _hand_over(conn, task_id, reviewer, event)
            return
        cycle = _current(conn, task_id, event)
        if cycle is not None:
            _close(conn, cycle, WITHDRAWN, event)
        _insert(conn, task_id, implementer, reviewer, event)
    _write(conn, task_id, rows)


def record_assigned(conn: sqlite3.Connection, task_id: str, reviewer: Optional[str], *, status: str) -> None:
    """A card in review, or one that waits outside it and comes back (todo, scheduled), was given to another reviewer.
    A block closed the cycle: :func:`record_resume` names the reviewer of that time."""
    def rows() -> None:
        if status != "ready":
            _hand_over(conn, task_id, reviewer, _newest(conn, task_id, "assigned", "review_requested"),
                       in_review=status == "review")
    _write(conn, task_id, rows)


def record_end(conn: sqlite3.Connection, task_id: str, outcome: str, *kinds: str) -> None:
    """The open cycle, if any, ended with the newest event of ``kinds``."""
    def rows() -> None:
        event = _newest(conn, task_id, *kinds)
        cycle = _current(conn, task_id, event)
        if cycle is not None:
            _close(conn, cycle, outcome, event)
    _write(conn, task_id, rows, _ENDED_FIRST)


def record_resume(conn: sqlite3.Connection, task_id: str) -> None:
    """The card went back to review from a block or a wait. Call it after the event that says so."""
    _write(conn, task_id, lambda: _resume(conn, task_id, _newest(conn, task_id, "review_requested")))


def record_reopened(conn: sqlite3.Connection, task_id: str, to_status: str, reviewer: Optional[str]) -> None:
    """``reopen_task`` voided a completion: the cycle it closed goes on, or was withdrawn."""
    def rows() -> None:
        done, event = _newest(conn, task_id, "completed"), _newest(conn, task_id, "reopened")
        _current(conn, task_id, event)
        row = conn.execute("SELECT id FROM review_cycles WHERE task_id = ? AND close_event = ?", (task_id, done)).fetchone()
        if to_status != "review":
            if row:
                conn.execute("UPDATE review_cycles SET outcome = ? WHERE id = ?", (WITHDRAWN, row[0]))
        elif row:
            _reopen(conn, row[0], reviewer)
        else:   # closed without a review: the reopen's own hand-off event names the implementer it bound
            asked = _newest(conn, task_id, "review_requested")
            payload = json.loads(conn.execute("SELECT payload FROM task_events WHERE id = ?", (asked,)).fetchone()[0])
            _insert(conn, task_id, payload.get("implementer"), payload.get("reviewer"), asked)
    _write(conn, task_id, rows)


# --- pr_verdicts ----------------------------------------------------------------------------------

def _text(value: Any) -> str:
    return re.sub(r"[-\s]+", "_", str(value).strip().lower())


def _sha(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text.lower() if _SHA.fullmatch(text) else None


def _machine(record: dict) -> bool:
    """A machine wrote the record, by its own word or by the names in it (hermes-home's rule, where it can be read).
    Believed: it only takes authority away."""
    from hermes_cli.kanban_close_on_guard import _load

    names = getattr(_load("operator_identity"), "is_machine_record", None)
    return _text(record.get("operator_kind")) == "machine" or bool(names and names(record))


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


@dataclass(frozen=True)
class Said:
    """The verdicts in one comment, and who proved what about its writer."""
    author: str
    proof: str
    lines: list[tuple[str, dict]]   # rec.coverage_lines, less an approval that the landing gate does not read
    holds: bool                     # an operator who writes this holds every PR of the card
    run_id: Optional[int]
    grant_id: Optional[str]


def _verdict(record: dict) -> str:
    return _VERDICTS.get(_text(record.get("verdict")), "no_verdict")


def _said(body: str) -> tuple[list[tuple[str, dict]], bool]:
    """:class:`Said`'s ``lines`` and ``holds``. Never more than the landing gate of today lets through (hermes-home
    scripts/review_of_record.py ``parse``, scripts/changes_hold.py ``verdict``):

    * An approval counts only on a bare line. In backticks, a code block or after a fence that is not at the margin it
      is a quotation.
    * A send-back counts wherever it stands, quoted or not. Only the writer's own approval, on a bare line, turns the
      words CHANGES REQUESTED around it into history."""
    every = body.splitlines()
    fence = next((i for i, ln in enumerate(every) if _INNER_FENCE.match(ln)), None)
    approvals = {posted for posted, record in _records(rec.prose_lines("\n".join(every[:fence]))) if _verdict(record) == "approve"}
    lines = [(posted, record) for posted, record in rec.coverage_lines(body)
             if _verdict(record) != "approve" or posted in approvals]
    bare = _records(every)
    if bare and _machine(bare[0][1]) and any(map(_PROSE_LEADS.match, every)):
        return [], True   # a send-back that quotes a machine's records means none of them
    kept, own, quoted = {posted for posted, _record in lines}, set(), set()
    for posted, record in bare:
        if not _machine(record):
            (own if posted in kept else quoted).add(_verdict(record))
    machine = {posted for posted, record in bare if _machine(record)}
    words = any(_PROSE.search(ln) for ln in every if not machine.intersection(p for p, _r in _records([ln])))
    return lines, CHANGES_REQUESTED in quoted or words and not own & {"approve", CHANGES_REQUESTED}


def _records(lines: Iterable[str]) -> list[tuple[str, dict]]:
    """``(JSON as posted, record)`` of the lines that are a bare ``review_coverage:`` record."""
    return [found for ln in lines if ln.strip().startswith("review_coverage:")
            for found in rec.coverage_lines(ln.strip())]


def read_comment(author: str, body: str, *, run_id: Optional[int], grant_id: Optional[str] = None) -> Optional[Said]:
    """What :func:`record_comment` will store, None for nothing. Call it before the write lock: the proof reads
    ``task_runs`` of every board. ``author`` is the signer, without a grant's marker."""
    def read() -> Optional[Said]:
        if "review_coverage:" not in body and not _PROSE.search(body):
            return None
        by, (lines, holds) = author.strip(), _said(body)
        if not lines and not holds:
            return None
        return Said(by, rec.comment_proof(by, run_id=run_id, grant_id=grant_id), lines, holds, run_id, grant_id)
    return rec.prepare("reviews", read)


def _cycle_of(conn: sqlite3.Connection, task_id: str, seen: int) -> Optional[int]:
    """The cycle a verdict written at event ``seen`` belongs to, when the card's events and its status say so. Else
    None: a verdict with no cycle is a gap, one with a wrong cycle is a lie."""
    status = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if status is None or status[0] not in ("review", "running", "todo", "scheduled"):
        return None
    return _current(conn, task_id, seen + 1)


def record_comment(conn: sqlite3.Connection, task_id: str, comment: Optional[Said], comment_id: Optional[int]) -> None:
    """The comment is stored."""
    if comment is None:
        return
    seen = rec.prepare("reviews", lambda: _horizon(conn))
    if seen is None:
        return

    def rows() -> None:
        holds = comment.holds and comment.proof in _OPERATOR_PROOFS
        common: dict[str, Any] = {"by": comment.author, "proof": comment.proof, "cycle_id": _cycle_of(conn, task_id, seen),
                                  "comment_id": comment_id, "grant_id": comment.grant_id, "run_id": comment.run_id}
        said = [(posted, record, _verdict(record), _pr(record)) for posted, record in comment.lines]
        held = {pr for _posted, record, verdict, pr in said if verdict == CHANGES_REQUESTED and not _machine(record)}
        if holds:
            held.add((None, None))
            _add(conn, task_id, {}, verdict=CHANGES_REQUESTED, head=None, posted="{}", pr=(None, None), **common)
        for posted, record, verdict, pr in said:
            head = _sha(record.get("head_sha"))
            if verdict == "approve":
                if held & {pr, (None, None)} or held and pr[1] is None:
                    continue   # a comment that holds a PR does not permit it
                if record.get("pr") and pr[1] is None:
                    head = None   # it names a PR nobody can read: it must not permit the card's others
            _add(conn, task_id, record, verdict=verdict, head=head, posted=posted, pr=pr, **common)
    rec.write(conn, "reviews", rows)


def caller() -> Optional[tuple[str, str]]:
    """``rec.caller_proof()`` for :func:`record_send_back`, before the write lock (:func:`read_comment`)."""
    return rec.prepare("reviews", rec.caller_proof)


def _covered(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> tuple[Optional[str], Optional[int]]:
    """``(record as posted, comment)``: the newest record of the review run, which the send-back was judged on."""
    for comment, body in conn.execute("SELECT id, body FROM task_comments WHERE task_id = ? AND run_id = ? AND body LIKE "
                                      "'%review_coverage:%' ORDER BY id DESC", (task_id, run_id)):
        lines = rec.coverage_lines(body)
        if lines:
            return lines[-1][0], comment
    return None, None


def record_send_back(conn: sqlite3.Connection, task_id: str, *, run_id: Optional[int], routed: tuple, machine: bool,
                     coverage: Optional[str], comment_id: Optional[int], caller: Optional[tuple[str, str]]) -> None:
    """``request_changes``: the cycle ends, and the PR has a ``changes_requested`` verdict. ``coverage`` is the record
    the call posted itself, as comment ``comment_id``; ``routed`` the ``(head, pr)`` it read from GitHub,
    ``caller`` its :func:`caller`."""
    def rows() -> None:
        event = _newest(conn, task_id, "changes_requested")
        cycle = _current(conn, task_id, event)
        if cycle is not None:
            _close(conn, cycle, CHANGES_REQUESTED, event)
        posted, comment = (coverage, comment_id) if coverage else _covered(conn, task_id, run_id)
        record = json.loads(posted) if posted else {}
        pr = _pr(record)
        if pr[1] is None:
            mine = conn.execute("SELECT repo, number FROM card_prs WHERE task_id = ? AND role = 'implements' "
                                "AND ended_at IS NULL", (task_id,)).fetchall()
            pr = tuple(mine[0]) if len(mine) == 1 else _pr({"pr": routed[1]})
        head = _sha(record.get("head_sha"))
        if head is None and pr in (_pr({"pr": routed[1]}), (None, None)):   # never another PR's head
            head = _sha(routed[0])
        who, proof = caller or rec.caller_proof()
        _add(conn, task_id, {**record, "operator_kind": "machine"} if machine else record, verdict=CHANGES_REQUESTED,
             head=head, by=who, proof=proof, posted=posted or "{}", pr=pr, cycle_id=cycle, comment_id=comment,
             event_id=event, run_id=run_id)
    _write(conn, task_id, rows, _ENDED_FIRST)
