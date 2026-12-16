"""Linear IN, prototype slice of design v0.4: a person's Linear edits and new issues reach the local board.

OFFLINE, opt-in. Nothing imports this module on a runtime path and no config key turns it on: a caller passes an
explicit :class:`InEnrollment` and a transport object (in tests, a fake). It sends nothing by itself; the transport
is the only I/O.

``poll(conn, enrollment, transport, cursor)`` reads pages of changed issues. For each page ONE local write
transaction records the page and advances the cursor: text edits into ``linear_in_inbox`` (newest ``updated_at``
per issue wins), status changes into ``linear_status_requests`` (keyed by Linear's own change id, ``INSERT OR
IGNORE``), tombstones into ``linear_in_tombstones``. The inbox is then drained, item by item, through the merged
code paths only:

* a mirrored card's title/description/priority through ``kanban_db.edit_task`` under ``event_actor("linear:<user
  id>")`` (its validation and ``edited`` / ``reprioritized`` events fire). Only those three fields are ever passed;
  status, assignee, claim and run columns are never written by this module.
* a native issue (no local card named) through ``kanban_linear_intake.intake_issue`` (blocked, unassigned,
  deterministic id). Later text edits of a native issue are not applied (reported ``native_existing``).

A card that is PENDING (a captured revision Linear has not confirmed: a ``card`` row in ``kanban_capture_dirty``)
is skipped and reported; its inbox row stays, so a later poll applies it. After applying an edit, the card's own
capture revision is acknowledged (CAS) only if the card was not pending before and its five captured columns
still read exactly the applied state, so an inbound edit does not leave the card pending for a value Linear
already holds. A tombstoned issue id is never created or updated: it is recorded, its inbox row dropped, its
open requests refused.

``apply_requests(conn, enrollment, transport)`` runs each open request at most once: it marks the row attempted
(own transaction), runs the matching existing verb (``block_task`` kind ``needs_input``, ``unblock_task``,
``complete_task``) under that verb's rules, stores ``applied`` or ``refused`` with a reason, then puts the local
status back to Linear once per change id (``transport.set_status(issue_id, state, change_id)``; the change id is the
idempotency key).
Done from Review is always refused. A request whose target already equals the local status needs no put-back.

Limits (stated, not hidden):
* ``edit_task``, ``intake_issue`` and the status verbs open their own ``write_txn`` and refuse an outer
  transaction, so they cannot share the page transaction. The page transaction covers recording + cursor; the
  apply step is idempotent per item (edits pass only fields that differ, intake is keyed by its receipt, an inbox
  row is removed only if its ``updated_at`` is unchanged). A crash anywhere replays to the same state.
* The pending check runs just before ``edit_task``'s own transaction, not inside it: a local edit committed in
  that window is overwritten by the person's value (it stays captured, so OUT still sees it).
* A crash between a verb and its outcome row leaves the row ``refused: interrupted_before_outcome``; the verb is
  never re-run. A crash between a put-back and its mark re-sends it with the same change id.
* Priority arrives already on the local scale; mapping Linear's 0-4 is the transport's job.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional, Protocol

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_intake as intake

_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_in_state (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " enrollment_id TEXT NOT NULL, cursor TEXT)",
    "CREATE TABLE IF NOT EXISTS linear_in_inbox (issue_id TEXT PRIMARY KEY, task_id TEXT, workspace_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL, updated_at TEXT NOT NULL, actor TEXT NOT NULL, title TEXT, description TEXT,"
    " priority INTEGER)",
    "CREATE TABLE IF NOT EXISTS linear_in_tombstones (issue_id TEXT PRIMARY KEY, seen_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS linear_status_requests (change_id TEXT PRIMARY KEY, issue_id TEXT NOT NULL,"
    " task_id TEXT, from_state TEXT, to_state TEXT NOT NULL, actor TEXT NOT NULL, seen_at INTEGER NOT NULL,"
    " attempted_at INTEGER, outcome TEXT CHECK (outcome IN ('applied', 'refused')), reason TEXT,"
    " local_status TEXT, putback_at INTEGER)",
)
APPLIED, REFUSED = "applied", "refused"
NO_PUTBACK = 0  # putback_at value: Linear already shows the local status


class LinearInError(RuntimeError):
    """The board is not set up for this enrollment (capture missing or foreign): nothing is read or written."""


@dataclass(frozen=True)
class InEnrollment:
    """Operator-provided, in-process. Never built from Linear data."""
    capture_namespace: str
    capture_enrollment_id: str
    intake: intake.Enrollment


@dataclass(frozen=True)
class StatusChange:
    change_id: str             # Linear's own id for this state change (issue history entry)
    to_state: str              # Linear state name, e.g. "Blocked"
    from_state: Optional[str] = None


@dataclass(frozen=True)
class RemoteIssue:
    issue_id: str
    workspace_id: str
    team_id: str
    updated_at: str            # Linear updatedAt (ISO 8601, one format): orders edits of one issue
    actor: str                 # Linear user id of the person who made the change
    task_id: Optional[str] = None   # local card this issue mirrors; None = a native Linear issue
    title: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[int] = None
    status: Optional[StatusChange] = None
    tombstoned: bool = False


@dataclass(frozen=True)
class Page:
    issues: tuple
    next_cursor: Optional[str]
    has_more: bool = False


class Transport(Protocol):
    def list_issues(self, cursor: Optional[str]) -> Page: ...
    def set_status(self, issue_id: str, state: str, change_id: str) -> None: ...


@dataclass
class PollReport:
    pages: int = 0
    cursor: Optional[str] = None
    applied: list = field(default_factory=list)          # (task_id, [fields])
    skipped_pending: list = field(default_factory=list)  # task ids left in the inbox
    intake: list = field(default_factory=list)           # (issue_id, outcome, task_id, reason)
    rejected: list = field(default_factory=list)         # (task_id, reason) dropped from the inbox
    tombstoned: list = field(default_factory=list)       # issue ids


def _issue_key(issue_id: str) -> str:
    return issue_id.strip().lower()


def _setup(conn, enrollment: InEnrollment) -> None:
    """Fail closed unless the board is capture-enrolled under this enrollment; create the IN tables."""
    try:
        cap._verify(conn, enrollment.capture_namespace, enrollment.capture_enrollment_id)
    except cap.CaptureUnsupported as exc:
        raise LinearInError(f"linear in: {exc}") from None
    for sql in _DDL:
        conn.execute(sql)
    row = conn.execute("SELECT enrollment_id FROM linear_in_state WHERE singleton = 1").fetchone()
    if row is None:
        conn.execute("INSERT INTO linear_in_state (singleton, enrollment_id, cursor) VALUES (1, ?, NULL)",
                     (enrollment.intake.enrollment_id,))
    elif row[0] != enrollment.intake.enrollment_id:
        raise LinearInError(f"linear in: board belongs to enrollment {row[0]}, not {enrollment.intake.enrollment_id}")


def _record_page(conn, enrollment: InEnrollment, page: Page, report: PollReport) -> None:
    """ONE transaction: inbox, requests, tombstones and the cursor advance commit or roll back together."""
    now = int(time.time())
    with kb.write_txn(conn):
        _setup(conn, enrollment)
        for it in page.issues:
            iid = _issue_key(it.issue_id)
            if it.tombstoned:
                conn.execute("INSERT OR IGNORE INTO linear_in_tombstones (issue_id, seen_at) VALUES (?, ?)", (iid, now))
                conn.execute("DELETE FROM linear_in_inbox WHERE issue_id = ?", (iid,))
                conn.execute("UPDATE linear_status_requests SET outcome = 'refused', reason = 'tombstoned', "
                             "putback_at = 0 WHERE issue_id = ? AND outcome IS NULL", (iid,))
                report.tombstoned.append(iid)
                continue
            if conn.execute("SELECT 1 FROM linear_in_tombstones WHERE issue_id = ?", (iid,)).fetchone():
                report.tombstoned.append(iid)
                continue
            conn.execute(
                "INSERT INTO linear_in_inbox (issue_id, task_id, workspace_id, team_id, updated_at, actor, title,"
                " description, priority) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (issue_id) DO UPDATE SET"
                " task_id = excluded.task_id, updated_at = excluded.updated_at, actor = excluded.actor,"
                " title = excluded.title, description = excluded.description, priority = excluded.priority"
                " WHERE excluded.updated_at > linear_in_inbox.updated_at",
                (iid, it.task_id, it.workspace_id, it.team_id, it.updated_at, it.actor, it.title, it.description,
                 it.priority),
            )
            st = it.status
            if st is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO linear_status_requests (change_id, issue_id, task_id, from_state, to_state,"
                    " actor, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (st.change_id, iid, it.task_id, st.from_state, st.to_state, it.actor, now),
                )
        conn.execute("UPDATE linear_in_state SET cursor = ? WHERE singleton = 1", (page.next_cursor,))


def _pending(conn, task_id: str) -> bool:
    return conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'card' AND key = ?",
                        (task_id,)).fetchone() is not None


def _drop_inbox(conn, issue_id: str, updated_at: str) -> None:
    """Remove an applied inbox row only if no newer edit replaced it meanwhile (CAS on ``updated_at``)."""
    with kb.write_txn(conn):
        conn.execute("DELETE FROM linear_in_inbox WHERE issue_id = ? AND updated_at = ?", (issue_id, updated_at))


def _ack_own_revision(conn, enrollment: InEnrollment, task_id: str, expected: dict) -> None:
    """Confirm the capture revision our edit produced, only while the card still reads exactly ``expected``."""
    with kb.write_txn(conn):
        row = conn.execute("SELECT generation FROM kanban_capture_dirty WHERE kind = 'card' AND key = ?",
                           (task_id,)).fetchone()
        task = kb.get_task(conn, task_id)
    if row is None or task is None or any(getattr(task, k) != v for k, v in expected.items()):
        return
    cap.ack(conn, [("card", task_id, int(row[0]))], namespace=enrollment.capture_namespace,
            enrollment_id=enrollment.capture_enrollment_id)


def _apply_inbox(conn, enrollment: InEnrollment, report: PollReport) -> None:
    rows = conn.execute("SELECT issue_id, task_id, workspace_id, team_id, updated_at, actor, title, description,"
                        " priority FROM linear_in_inbox ORDER BY updated_at, issue_id").fetchall()
    for iid, task_id, ws, team, updated_at, actor, title, description, priority in rows:
        if task_id is None:
            res = intake.intake_issue(conn, enrollment.intake, intake.IssueCreated(
                workspace_id=ws, team_id=team, issue_id=iid, title=title or "", description=description or ""))
            report.intake.append((iid, res.outcome, res.task_id, res.reason))
            _drop_inbox(conn, iid, updated_at)
            continue
        task = kb.get_task(conn, task_id)
        if task is None:
            report.rejected.append((task_id, "no_local_card"))
            _drop_inbox(conn, iid, updated_at)
            continue
        if _pending(conn, task_id):
            if task_id not in report.skipped_pending:
                report.skipped_pending.append(task_id)
            continue
        changes = {k: v for k, v in (("title", title), ("body", description), ("priority", priority))
                   if v is not None and getattr(task, k) != v}
        if changes:
            try:
                with kb.event_actor(f"linear:{actor}"):
                    ok = kb.edit_task(conn, task_id, **changes)
            except Exception as exc:  # local validation refused the person's text: report, never retry forever
                report.rejected.append((task_id, f"edit_refused:{type(exc).__name__}"))
                _drop_inbox(conn, iid, updated_at)
                continue
            if not ok:
                report.rejected.append((task_id, "edit_refused"))
                _drop_inbox(conn, iid, updated_at)
                continue
            expected = dict(changes, status=task.status, assignee=task.assignee)
            expected.update({k: getattr(task, k) for k in ("title", "body", "priority") if k not in changes})
            _ack_own_revision(conn, enrollment, task_id, expected)
            report.applied.append((task_id, sorted(changes)))
        _drop_inbox(conn, iid, updated_at)


def poll(conn, enrollment: InEnrollment, transport: Transport, cursor: Optional[str] = None,
         *, max_pages: int = 100) -> PollReport:
    """Read pages from ``cursor`` (default: the stored cursor), record each in one transaction, then apply."""
    report = PollReport()
    with kb.write_txn(conn):
        _setup(conn, enrollment)
        if cursor is None:
            cursor = conn.execute("SELECT cursor FROM linear_in_state WHERE singleton = 1").fetchone()[0]
    _apply_inbox(conn, enrollment, report)  # rows a crash or a pending card left behind
    for _ in range(max_pages):
        page = transport.list_issues(cursor)
        _record_page(conn, enrollment, page, report)
        report.pages += 1
        cursor = page.next_cursor
        _apply_inbox(conn, enrollment, report)
        if not page.has_more:
            break
    report.cursor = cursor
    return report


def _resolve_task(conn, enrollment: InEnrollment, task_id: Optional[str], issue_id: str) -> Optional[str]:
    if task_id:
        return task_id
    row = intake._receipt_row(conn, enrollment.intake, issue_id)
    return row[0] if row is not None and row[3] is None else None


def _run_verb(conn, task_id: str, local: str, to_state: str, from_state: Optional[str], actor: str,
              change_id: str) -> tuple[str, str]:
    target = to_state.strip().lower()
    note = f"Linear status request {change_id} by linear:{actor}"
    if target == "done" and (local == "review" or (from_state or "").strip().lower() == "review"):
        return REFUSED, "review_to_done_needs_local_approval"
    if target == "done":
        verb = lambda: kb.complete_task(conn, task_id, summary=note)  # noqa: E731
    elif target == "blocked":
        verb = lambda: kb.block_task(conn, task_id, reason=note, kind="needs_input")  # noqa: E731
    elif target in ("ready", "todo") and local in ("blocked", "scheduled"):
        verb = lambda: kb.unblock_task(conn, task_id)  # noqa: E731
    else:
        return REFUSED, f"unsupported:{local}->{target}"
    try:
        with kb.event_actor(f"linear:{actor}"):
            ok = verb()
    except Exception as exc:
        return REFUSED, f"verb_error:{type(exc).__name__}"
    return (APPLIED, "verb_ran") if ok else (REFUSED, "verb_refused")


def _state_name(status: str) -> str:
    return status[:1].upper() + status[1:]


def apply_requests(conn, enrollment: InEnrollment, transport: Transport) -> list:
    """Run each open request at most once, store its outcome, put the local status back once per change id.

    Returns ``[(change_id, outcome, reason)]`` for the requests decided by this call."""
    decided = []
    with kb.write_txn(conn):
        _setup(conn, enrollment)
    rows = conn.execute("SELECT change_id, issue_id, task_id, from_state, to_state, actor, attempted_at FROM"
                        " linear_status_requests WHERE outcome IS NULL ORDER BY seen_at, change_id").fetchall()
    for change_id, iid, task_id, from_state, to_state, actor, attempted in rows:
        task_id = _resolve_task(conn, enrollment, task_id, iid)
        task = kb.get_task(conn, task_id) if task_id else None
        putback = None
        if attempted is not None:
            outcome, reason = REFUSED, "interrupted_before_outcome"
        elif conn.execute("SELECT 1 FROM linear_in_tombstones WHERE issue_id = ?", (iid,)).fetchone():
            outcome, reason, putback = REFUSED, "tombstoned", NO_PUTBACK
        elif task is None:
            outcome, reason, putback = REFUSED, "no_local_card", NO_PUTBACK
        elif to_state.strip().lower() == task.status:
            outcome, reason, putback = APPLIED, "already_local_status", NO_PUTBACK
        else:
            with kb.write_txn(conn):
                claimed = conn.execute("UPDATE linear_status_requests SET attempted_at = ?, task_id = ? WHERE"
                                       " change_id = ? AND attempted_at IS NULL AND outcome IS NULL",
                                       (int(time.time()), task_id, change_id)).rowcount
            if not claimed:
                continue  # another applier took it
            outcome, reason = _run_verb(conn, task_id, task.status, to_state, from_state, actor, change_id)
        after = kb.get_task(conn, task_id) if task_id else None
        with kb.write_txn(conn):
            conn.execute("UPDATE linear_status_requests SET outcome = ?, reason = ?, local_status = ?, putback_at = ?"
                         " WHERE change_id = ? AND outcome IS NULL",
                         (outcome, reason, after.status if after else None, putback, change_id))
        decided.append((change_id, outcome, reason))
    for change_id, iid, local in conn.execute(
            "SELECT change_id, issue_id, local_status FROM linear_status_requests WHERE outcome IS NOT NULL"
            " AND putback_at IS NULL AND local_status IS NOT NULL ORDER BY seen_at, change_id").fetchall():
        transport.set_status(iid, _state_name(local), change_id)
        with kb.write_txn(conn):
            conn.execute("UPDATE linear_status_requests SET putback_at = ? WHERE change_id = ? AND putback_at IS NULL",
                         (int(time.time()), change_id))
    return decided
