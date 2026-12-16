"""Linear IN, prototype slice of design v0.4: a person's Linear edits and new issues reach the local board.

OFFLINE, opt-in. Nothing imports this module on a runtime path and no config key turns it on: a caller passes an
explicit :class:`InEnrollment` and a transport object (in tests, a fake). The transport is the only I/O.

``poll(conn, enrollment, transport)`` reads pages of changed issues from the stored cursor. Each issue is handled
on its own, through the merged code paths only:

* text (title, description, priority) of a mirrored card goes through ``kanban_db.edit_task`` under
  ``event_actor("linear:<user id>")``. Per issue and field, ``linear_in_watermarks`` keeps the Linear ``updatedAt``
  last applied; a delivery older than or equal to it is skipped for that field, and a field the delivery leaves out
  (``None``) is untouched. The pending re-check, the edit and the watermark advance are ONE transaction: a temporary
  ``BEFORE UPDATE`` trigger on the card fires inside ``edit_task``'s own ``BEGIN IMMEDIATE``, aborts if the card has
  an unconfirmed captured revision, and writes the watermarks. The card's own capture revision is then acknowledged
  by CAS on the exact generation the edit produced, so a later local change stays pending.
* status is reconciled on final state only (no request queue). When Linear's status differs from the one the local
  status maps to, and the last status change was not made by this app's own user, the pair is looked up in
  :data:`PERSON_MOVES`; a listed pair runs that ONE existing verb under its own rules. Nothing from Linear completes,
  approves, starts, promotes or reviews a card, and a card still staged by native intake is never moved. Whether the
  verb ran, refused, or the pair is not listed, Linear is set back to the local status at most once, unless the card
  is archived. The status watermark makes a replayed or late delivery a no-op.
* a native issue (no local card named) goes through ``kanban_linear_intake.intake_issue`` (blocked, unassigned,
  deterministic id). Later edits of a native issue are not applied.
* a tombstoned issue id is recorded in ``linear_in_tombstones`` and never created or updated afterwards.

A card found PENDING (a ``card`` row in ``kanban_capture_dirty``) is skipped and reported, watermarks unchanged. The
stored cursor then stops before that page, so the next poll reads it again (applied items skip by watermark).

Limits (stated, not hidden):
* ``edit_task``, ``intake_issue`` and the status verbs open their own ``write_txn`` and refuse an outer one, so an
  issue, not a page, is the transaction unit; the cursor advances after the page. A crash replays the page.
* A verb that refuses leaves its status watermark to advance after the put-back: a crash in between re-sends the
  same put-back value once on replay.
* Priority arrives already on the local scale; mapping Linear's 0-4 is the transport's job.
* A move to Backlog blocks with kind ``needs_input`` (``block_task`` needs a kind), which pages on a real board.
* A verb's own capture revision is not acknowledged here (it may write the card more than once), so the card reads
  pending until the OUT side confirms it, and later deliveries for it wait.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional, Protocol

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_intake as intake

_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_in_state (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " enrollment_id TEXT NOT NULL, cursor TEXT)",
    "CREATE TABLE IF NOT EXISTS linear_in_watermarks (issue_id TEXT NOT NULL, field TEXT NOT NULL,"
    " updated_at TEXT NOT NULL, PRIMARY KEY (issue_id, field))",
    "CREATE TABLE IF NOT EXISTS linear_in_tombstones (issue_id TEXT PRIMARY KEY, seen_at INTEGER NOT NULL)",
)
#: local status -> the Linear state it shows as
LINEAR_STATE = {"triage": "Backlog", "scheduled": "Backlog", "blocked": "Backlog", "todo": "Todo", "ready": "Todo",
                "running": "In Progress", "review": "In Review", "done": "Done", "archived": "Canceled"}
#: (local status, Linear status) a person may cause -> verb. ``*`` = any local status. Nothing else is honoured.
PERSON_MOVES = {("*", "Canceled"): "archive", ("todo", "Backlog"): "block", ("ready", "Backlog"): "block",
                ("blocked", "Todo"): "unblock"}
_BLOCK_REASON = "moved in Linear by "
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class LinearInError(RuntimeError):
    """The board is not set up for this enrollment (capture missing or foreign): nothing is read or written."""


class _Pending(Exception):
    pass


@dataclass(frozen=True)
class InEnrollment:
    """Operator-provided, in-process. Never built from Linear data."""
    capture_namespace: str
    capture_enrollment_id: str
    intake: intake.Enrollment
    app_user_id: str           # the Linear user this app writes as; its own status changes are ignored here


@dataclass(frozen=True)
class RemoteIssue:
    issue_id: str
    workspace_id: str
    team_id: str
    updated_at: str            # Linear updatedAt (ISO 8601, one format): orders deliveries of one issue
    actor: str                 # Linear user id of the person who made the change
    task_id: Optional[str] = None   # local card this issue mirrors; None = a native Linear issue
    title: Optional[str] = None     # None = not in this delivery: untouched
    description: Optional[str] = None
    priority: Optional[int] = None
    status: Optional[str] = None    # Linear state name, e.g. "Backlog"
    status_by: Optional[str] = None  # Linear user id that last set the status
    tombstoned: bool = False


@dataclass(frozen=True)
class Page:
    issues: tuple
    next_cursor: Optional[str]
    has_more: bool = False


class Transport(Protocol):
    def list_issues(self, cursor: Optional[str]) -> Page: ...
    def set_status(self, issue_id: str, state: str) -> None: ...


@dataclass
class PollReport:
    pages: int = 0
    cursor: Optional[str] = None
    applied: list = field(default_factory=list)          # (task_id, [fields])
    skipped_pending: list = field(default_factory=list)  # task ids, watermarks unchanged
    intake: list = field(default_factory=list)           # (issue_id, outcome, task_id, reason)
    rejected: list = field(default_factory=list)         # (task_id, reason)
    tombstoned: list = field(default_factory=list)       # issue ids
    status: list = field(default_factory=list)           # (task_id, linear_status, outcome)
    putbacks: list = field(default_factory=list)         # (issue_id, state)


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


def _pending(conn, task_id: str) -> bool:
    return conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'card' AND key = ?",
                        (task_id,)).fetchone() is not None


def _watermark(conn, iid: str, fld: str) -> str:
    row = conn.execute("SELECT updated_at FROM linear_in_watermarks WHERE issue_id = ? AND field = ?",
                       (iid, fld)).fetchone()
    return row[0] if row else ""


def _mark_sql(iid: str, fields, at: str) -> str:
    return "".join(f"INSERT INTO linear_in_watermarks (issue_id, field, updated_at) VALUES ('{iid}', '{f}', '{at}')"
                   " ON CONFLICT (issue_id, field) DO UPDATE SET updated_at = excluded.updated_at; " for f in fields)


def _guarded(conn, task_id: str, iid: str, fields, at: str, verb):
    """Run ``verb`` with a pending re-check + watermark advance inside the verb's own transaction.

    Returns ``(verb result, capture revision before the first card write or None if the card was not written)``.
    Raises :class:`_Pending` when the card turned pending, with nothing written."""
    for v in (task_id, iid, at):
        if not _ID_RE.match(v):
            raise ValueError(f"linear in: unsafe identifier {v!r}")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS linear_in_guard (revision INTEGER)")
    conn.execute("DELETE FROM temp.linear_in_guard")
    conn.execute(
        f"CREATE TEMP TRIGGER linear_in_guard_t BEFORE UPDATE ON main.tasks WHEN OLD.id = '{task_id}' AND NOT EXISTS"
        " (SELECT 1 FROM linear_in_guard) BEGIN SELECT RAISE(ABORT, 'linear_in_pending') WHERE EXISTS (SELECT 1 FROM"
        " kanban_capture_dirty WHERE kind = 'card' AND key = OLD.id); INSERT INTO linear_in_guard SELECT revision"
        f" FROM kanban_capture_meta; {_mark_sql(iid, fields, at)}END")
    try:
        try:
            ok = verb()
        except Exception as exc:
            if "linear_in_pending" in str(exc):
                raise _Pending() from None
            raise
        row = conn.execute("SELECT revision FROM temp.linear_in_guard").fetchone()
        return ok, (int(row[0]) if row else None)
    finally:
        conn.execute("DROP TRIGGER IF EXISTS temp.linear_in_guard_t")
        conn.execute("DELETE FROM temp.linear_in_guard")


def _advance(conn, task_id: str, iid: str, fields, at: str) -> bool:
    """Advance watermarks with no card write, in one transaction that re-checks pending. False = pending."""
    with kb.write_txn(conn):
        if _pending(conn, task_id):
            return False
        for f in fields:
            conn.execute("INSERT INTO linear_in_watermarks (issue_id, field, updated_at) VALUES (?, ?, ?) ON CONFLICT"
                         " (issue_id, field) DO UPDATE SET updated_at = excluded.updated_at", (iid, f, at))
    return True


def _apply_text(conn, enr: InEnrollment, it: RemoteIssue, iid: str, task, report: PollReport) -> None:
    given = {k: v for k, v in (("title", it.title), ("body", it.description), ("priority", it.priority))
             if v is not None and it.updated_at > _watermark(conn, iid, k)}
    if not given:
        return
    changes = {k: v for k, v in given.items() if getattr(task, k) != v}
    if not changes:
        if not _advance(conn, task.id, iid, given, it.updated_at):
            raise _Pending()
        return
    try:
        with kb.event_actor(f"linear:{it.actor}"):
            ok, rev = _guarded(conn, task.id, iid, given, it.updated_at,
                               lambda: kb.edit_task(conn, task.id, **changes))
    except _Pending:
        raise
    except Exception as exc:  # local validation refused the person's text: report, do not retry it forever
        report.rejected.append((task.id, f"edit_refused:{type(exc).__name__}"))
        _advance(conn, task.id, iid, given, it.updated_at)
        return
    if not ok or rev is None:
        report.rejected.append((task.id, "edit_refused"))
        _advance(conn, task.id, iid, given, it.updated_at)
        return
    # edit_task writes the card once: its capture revision is exactly rev + 1. CAS: a newer local change stays dirty.
    cap.ack(conn, [("card", task.id, rev + 1)], namespace=enr.capture_namespace,
            enrollment_id=enr.capture_enrollment_id)
    report.applied.append((task.id, sorted(changes)))


def _blocked_by_this_path(conn, task_id: str) -> bool:
    blocks = [e for e in kb.list_events(conn, task_id) if e.kind == "blocked"]
    return bool(blocks and (blocks[-1].actor_profile or "").startswith("linear:")
                and _BLOCK_REASON in str(blocks[-1].payload or ""))


def _staged_intake(conn, task_id: str, status: str) -> bool:
    if status != intake.STAGED_STATUS or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (intake.RECEIPT_TABLE,)).fetchone():
        return False
    return conn.execute("SELECT 1 FROM linear_intake_receipts WHERE task_id = ?", (task_id,)).fetchone() is not None


def _reconcile_status(conn, enr: InEnrollment, transport: Transport, it: RemoteIssue, iid: str, task,
                      report: PollReport) -> None:
    if it.status is None or it.updated_at <= _watermark(conn, iid, "status"):
        return
    local, seen = task.status, it.status
    skip = "app_made" if it.status_by == enr.app_user_id else "equal" if LINEAR_STATE.get(local) == seen else None
    if skip:
        if not _advance(conn, task.id, iid, ["status"], it.updated_at):
            raise _Pending()
        report.status.append((task.id, seen, skip))
        return
    verb_name = PERSON_MOVES.get(("*", seen)) or PERSON_MOVES.get((local, seen))
    if _staged_intake(conn, task.id, local) or (verb_name == "unblock" and not _blocked_by_this_path(conn, task.id)):
        verb_name = None
    outcome, wrote = "not_allowed", False
    if verb_name:
        verb = {"archive": lambda: kb.archive_task(conn, task.id),
                "block": lambda: kb.block_task(conn, task.id, reason=f"{_BLOCK_REASON}{it.actor}",
                                                   kind="needs_input"),
                "unblock": lambda: kb.unblock_task(conn, task.id)}[verb_name]
        try:
            with kb.event_actor(f"linear:{it.actor}"):
                ok, rev = _guarded(conn, task.id, iid, ["status"], it.updated_at, verb)
            outcome, wrote = (f"{verb_name}:ran" if ok else f"{verb_name}:refused"), rev is not None
        except _Pending:
            raise
        except Exception as exc:
            outcome = f"{verb_name}:error:{type(exc).__name__}"
    after = kb.get_task(conn, task.id)
    if after is not None and after.status != "archived" and LINEAR_STATE.get(after.status) != seen \
            and after.status in LINEAR_STATE:
        transport.set_status(it.issue_id, LINEAR_STATE[after.status])
        report.putbacks.append((it.issue_id, LINEAR_STATE[after.status]))
    if not wrote:
        _advance(conn, task.id, iid, ["status"], it.updated_at)
    report.status.append((task.id, seen, outcome))


def _apply_issue(conn, enr: InEnrollment, transport: Transport, it: RemoteIssue, report: PollReport) -> bool:
    """Handle one delivered issue. True = skipped because its card is pending (retry on a later poll)."""
    iid = it.issue_id.strip().lower()
    if it.tombstoned:
        with kb.write_txn(conn):
            conn.execute("INSERT OR IGNORE INTO linear_in_tombstones (issue_id, seen_at) VALUES (?, ?)",
                         (iid, int(time.time())))
        report.tombstoned.append(iid)
        return False
    if conn.execute("SELECT 1 FROM linear_in_tombstones WHERE issue_id = ?", (iid,)).fetchone():
        report.tombstoned.append(iid)
        return False
    if it.task_id is None:
        res = intake.intake_issue(conn, enr.intake, intake.IssueCreated(
            workspace_id=it.workspace_id, team_id=it.team_id, issue_id=iid, title=it.title or "",
            description=it.description or ""))
        report.intake.append((iid, res.outcome, res.task_id, res.reason))
        return False
    task = kb.get_task(conn, it.task_id)
    if task is None:
        report.rejected.append((it.task_id, "no_local_card"))
        return False
    try:
        if _pending(conn, task.id):
            raise _Pending()
        _apply_text(conn, enr, it, iid, task, report)
        _reconcile_status(conn, enr, transport, it, iid, kb.get_task(conn, task.id), report)
    except _Pending:
        if task.id not in report.skipped_pending:
            report.skipped_pending.append(task.id)
        return True
    return False


def poll(conn, enrollment: InEnrollment, transport: Transport) -> PollReport:
    """Read pages from the stored cursor; apply each issue; advance the cursor after each page.

    Once a page had a pending card, the stored cursor stays before that page, so a later poll re-reads it."""
    report = PollReport()
    with kb.write_txn(conn):
        _setup(conn, enrollment)
        cursor = conn.execute("SELECT cursor FROM linear_in_state WHERE singleton = 1").fetchone()[0]
    report.cursor, held = cursor, False
    while True:
        page = transport.list_issues(cursor)
        for it in page.issues:
            held = _apply_issue(conn, enrollment, transport, it, report) or held
        report.pages += 1
        cursor = page.next_cursor
        if not held:
            with kb.write_txn(conn):
                conn.execute("UPDATE linear_in_state SET cursor = ? WHERE singleton = 1 AND cursor IS NOT ?",
                             (cursor, cursor))
            report.cursor = cursor
        if not page.has_more:
            break
    return report
