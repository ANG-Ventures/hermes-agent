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
from typing import Any, Iterable, Optional

from hermes_cli import kanban_records as rec
from hermes_cli.kanban_records_prs import _key

APPROVED, CHANGES_REQUESTED, WITHDRAWN = "approved", "changes_requested", "withdrawn"
BLOCKS = ("blocked", "block_loop_detected", "dependency_wait")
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


# --- review_cycles: inside the caller's transaction, after its events ----------------------------

# The card's own events, newest first. ``+kind``: by the index on kind SQLite reads every event of the board of that kind.
_EVENTS = "FROM task_events WHERE task_id = ? AND kind != 'heartbeat' AND +kind IN "


def _newest(conn: sqlite3.Connection, task_id: str, *kinds: str) -> Optional[int]:
    row = conn.execute(f"SELECT id {_EVENTS} ({', '.join('?' * len(kinds))}) ORDER BY id DESC LIMIT 1",
                       (task_id, *kinds)).fetchone()
    return row[0] if row else None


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


def _current(conn: sqlite3.Connection, task_id: str, event_id: Optional[int]) -> Optional[int]:
    """The open cycle the card is in at ``event_id``. One whose review ended while the switch was off is closed here:
    it would lend its implementer to a later review."""
    row = _open_row(conn, task_id)
    if row is None:
        return None
    end = conn.execute(
        f"SELECT id, kind = 'reopened' AND json_extract(payload, '$.to_status') = 'review' {_EVENTS} "
        "('changes_requested', 'sendback', 'completed', 'reopened') AND id > ? AND id < ? "
        "ORDER BY id DESC LIMIT 1", (task_id, row[1] or 0, event_id or 0)).fetchone()
    if end is None or end[1]:
        return row[0]
    _close(conn, row[0], WITHDRAWN, end[0])
    return None


def _parked(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """The cycle the card's newest block took out of review."""
    row = conn.execute("SELECT id, close_event, outcome FROM review_cycles WHERE task_id = ? AND closed_at IS NOT NULL "
                       "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    return row[0] if row and row[2] == WITHDRAWN and row[1] == _newest(conn, task_id, *BLOCKS) else None


def _hand_over(conn: sqlite3.Connection, task_id: str, reviewer: Optional[str], event_id: Optional[int], *,
               in_review: bool = True) -> None:
    cycle = _current(conn, task_id, event_id)
    if cycle is not None:
        conn.execute("UPDATE review_cycles SET reviewer = ? WHERE id = ?", (reviewer, cycle))
    elif in_review:   # it began before the switch was on: who built the card is not known here
        _insert(conn, task_id, None, reviewer, event_id)


def record_entry(conn: sqlite3.Connection, task_id: str, event_id: int, reviewer: Optional[str], at: int) -> None:
    """The card entered review with no hand-off (:func:`kanban_lifecycle_guards.install_session`): nobody is known to
    have built it. Nothing while a board import copies old events, which it does with the board's triggers dropped."""
    rec.write(conn, "reviews", lambda: conn.execute(
        "INSERT INTO review_cycles (task_id, reviewer, opened_at, open_event) SELECT ?, ?, ?, ? "
        "WHERE EXISTS (SELECT 1 FROM main.sqlite_master WHERE name = 'tasks_review_handoff') "
        "AND NOT EXISTS (SELECT 1 FROM review_cycles WHERE task_id = ? AND closed_at IS NULL)",
        (task_id, reviewer, at, event_id, task_id)), in_statement=True)


def record_review(conn: sqlite3.Connection, task_id: str, implementer: Optional[str], reviewer: Optional[str], *,
                  status: str, run_id: Optional[int]) -> None:
    """The card was handed to ``reviewer``. ``status`` and ``run_id`` are the card's before the hand-off: from review,
    or from a run that was claimed from review, it is a hand-over."""
    def rows() -> None:
        from hermes_cli.kanban_db import _retry_status_for_run

        event = _newest(conn, task_id, "review_requested")
        opened = _open_row(conn, task_id)
        raw = opened[0] if opened and opened[1] == event else None   # the row this same status write just opened
        parked = _parked(conn, task_id) if status == "blocked" else None
        if parked is not None:
            if raw is not None:
                conn.execute("DELETE FROM review_cycles WHERE id = ?", (raw,))
            _reopen(conn, parked)
        if parked is not None or status == "review" or (
                run_id is not None and _retry_status_for_run(conn, task_id, run_id) == "review"):
            _hand_over(conn, task_id, reviewer, event)
        elif raw is not None:
            conn.execute("UPDATE review_cycles SET implementer = ?, reviewer = ? WHERE id = ?",
                         (implementer, reviewer, raw))
        else:
            if opened:
                _close(conn, opened[0], WITHDRAWN, event)
            _insert(conn, task_id, implementer, reviewer, event)
    rec.write(conn, "reviews", rows)


def record_assigned(conn: sqlite3.Connection, task_id: str, reviewer: Optional[str], *, status: str) -> None:
    """A card in review, or one that waits outside it and comes back (todo, scheduled), was given to another reviewer.
    A block closed the cycle: :func:`record_resume` names the reviewer of that time."""
    def rows() -> None:
        if status != "ready":
            _hand_over(conn, task_id, reviewer, _newest(conn, task_id, "assigned", "review_requested"),
                       in_review=status == "review")
    rec.write(conn, "reviews", rows)


def record_end(conn: sqlite3.Connection, task_id: str, outcome: str, *kinds: str) -> None:
    """The open cycle, if any, ended with the newest event of ``kinds``."""
    def rows() -> None:
        event = _newest(conn, task_id, *kinds)
        cycle = _current(conn, task_id, event)
        if cycle is not None:
            _close(conn, cycle, outcome, event)
    rec.write(conn, "reviews", rows)


def record_resume(conn: sqlite3.Connection, task_id: str) -> None:
    """The card goes back to review from a block or a wait: the same cycle, with the card's assignee of now. Call it
    before the status write, so that the entry finds the cycle open."""
    def rows() -> None:
        cycle = _current(conn, task_id, sys.maxsize)
        if cycle is None:
            cycle = _parked(conn, task_id)
            if cycle is None:
                return
            _reopen(conn, cycle)
        conn.execute("UPDATE review_cycles SET reviewer = (SELECT assignee FROM tasks WHERE id = task_id) WHERE id = ?",
                     (cycle,))
    rec.write(conn, "reviews", rows)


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
    rec.write(conn, "reviews", rows)


# --- pr_verdicts ----------------------------------------------------------------------------------

def _text(value: Any) -> str:
    return re.sub(r"[-\s]+", "_", str(value).strip().lower())


def _sha(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text.lower() if _SHA.fullmatch(text) else None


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


@dataclass(frozen=True)
class Said:
    """The verdicts in one comment, and who proved what about its writer."""
    author: str
    proof: str
    lines: list[tuple[str, dict]]   # rec.coverage_lines
    prose: list[str]                # lines that say CHANGES REQUESTED
    run_id: Optional[int]
    grant_id: Optional[str]


def read_comment(author: str, body: str, *, run_id: Optional[int], grant_id: Optional[str] = None) -> Optional[Said]:
    """What :func:`record_comment` will store, None for nothing. Call it before the write lock: the proof reads
    ``task_runs`` of every board. ``author`` is the signer, without a grant's marker."""
    def read() -> Optional[Said]:
        if "review_coverage:" not in body and not _PROSE.search(body):
            return None
        lines, by = rec.coverage_lines(body), author.strip()
        prose = [ln for ln in rec.prose_lines(body)
                 if _PROSE.search(ln) and not ln.lstrip().startswith(("review_coverage:", "`review_coverage:"))]
        if not lines and not prose:
            return None
        return Said(by, rec.comment_proof(by, run_id=run_id, grant_id=grant_id), lines, prose, run_id, grant_id)
    return rec.prepare("reviews", read)


def record_comment(conn: sqlite3.Connection, task_id: str, comment: Optional[Said], comment_id: Optional[int]) -> None:
    """The comment is stored."""
    if comment is None:
        return

    def rows() -> None:
        lines, prose, proof = comment.lines, comment.prose, comment.proof
        cycle = _open_row(conn, task_id)
        common: dict[str, Any] = {"by": comment.author, "proof": proof, "cycle_id": cycle[0] if cycle else None,
                                  "comment_id": comment_id, "grant_id": comment.grant_id, "run_id": comment.run_id}
        said = [_VERDICTS.get(_text(record.get("verdict")), "no_verdict") for _posted, record in lines]
        if prose and proof in _OPERATOR_PROOFS:
            # An operator who sends back while quoting a machine's records means none of them. A prose send-back beside
            # the operator's own verdict adds nothing to it.
            quoting = bool(lines) and _machine(lines[0][1]) and any(map(_PROSE_LEADS.match, prose))
            if quoting or set(said) <= {"no_verdict"}:
                _add(conn, task_id, {}, verdict=CHANGES_REQUESTED, head=None, posted="{}", pr=(None, None), **common)
            if quoting:
                return
        for (posted, record), verdict in zip(lines, said):
            pr, head = _pr(record), _sha(record.get("head_sha"))
            if verdict == "approve" and record.get("pr") and pr[1] is None:
                head = None   # it names a PR nobody can read: it must not permit the card's others
            _add(conn, task_id, record, verdict=verdict, head=head, posted=posted, pr=pr, **common)
    rec.write(conn, "reviews", rows)


def caller() -> Optional[tuple[str, str]]:
    """``rec.caller_proof()`` for :func:`record_send_back`, before the write lock (:func:`read_comment`)."""
    return rec.prepare("reviews", rec.caller_proof)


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
        record = json.loads(coverage) if coverage else {}
        pr = _pr(record)
        if pr[1] is None:
            mine = conn.execute("SELECT repo, number FROM card_prs WHERE task_id = ? AND role = 'implements' "
                                "AND ended_at IS NULL", (task_id,)).fetchall()
            pr = tuple(mine[0]) if len(mine) == 1 else pr
        head = _sha(record.get("head_sha"))
        if head is None and pr in (_pr({"pr": routed[1]}), (None, None)):   # never another PR's head
            head = _sha(routed[0])
        who, proof = caller or rec.caller_proof()
        _add(conn, task_id, {**record, "operator_kind": "machine"} if machine else record, verdict=CHANGES_REQUESTED,
             head=head, by=who, proof=proof, posted=coverage or "{}", pr=pr, cycle_id=cycle, comment_id=comment_id,
             event_id=event, run_id=run_id)
    rec.write(conn, "reviews", rows)
