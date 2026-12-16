"""Linear IN, prototype slice of design v0.4: a person's Linear edits and new issues reach the local board.

OFFLINE, opt-in: nothing imports this on a runtime path and no config key turns it on. The caller passes an explicit
:class:`InEnrollment` and a transport (in tests, a fake); the transport is the only I/O. :func:`poll` reads pages from
the stored cursor; :func:`rebuild` is the same applier from cursor zero (operator S2). Both hold the one EXCLUSIVE
per-board sync lock (:func:`board_sync_lock`, S3). Each issue goes through merged code paths only:

* text (title, description, priority) of a mirrored card: ``kanban_db.edit_task`` as ``linear:<user id>``. Per issue
  and field, ``linear_in_watermarks`` keeps the Linear ``updatedAt`` last applied; an older-or-equal delivery and a
  field left out (``None``) are untouched. A temp ``BEFORE UPDATE`` trigger inside ``edit_task``'s own transaction
  re-checks pending (aborts) and writes the watermarks; the edit's own capture revision is then acked by CAS.
* status, poll only: final-state reconcile. If Linear's status differs from the local one's mapping and was not set
  by this app's user, :data:`PERSON_MOVES` names the ONE verb a person may cause; nothing completes, starts, promotes
  or reviews, and a staged intake card never moves. Then at most one put-back of the local status (none if archived).
* no local card (native, or a mirrored card missing locally): ``kanban_linear_intake.intake_issue`` only (staged
  block, unassigned, deterministic id); Done or Canceled in Linear archives the still-staged card.
* comments: ``add_comment`` as ``linear:<user id>`` (no run, session or grant) only when the Linear comment id is
  absent from ``linear_in_comments`` (that row is written by a temp trigger in the insert's own transaction); local
  comment rows are never updated. ``blocks`` parents: ``link_tasks`` only (cycle guard), only when the pair is absent.
* a local rule's refusal (``ValueError``, as every kanban verb raises) of one card is reported in ``rejected``,
  consumed, and never aborts the others. Any other error consumes nothing: it is reported and holds the cursor.

A PENDING card (a ``card`` row in ``kanban_capture_dirty``) is skipped and reported, watermarks unchanged, and the
stored cursor stops before its page so the next poll re-reads it.

Limits: every verb opens its own ``write_txn`` and refuses an outer one, so a verb call, not a card or page, is the
transaction unit (a crash replays the page; watermarks and the comment map make that a no-op). A refused status verb
advances its watermark after the put-back (a crash in between re-sends it once). Priority on the local scale and the
issue -> card mapping (``task_id``, ``parents``) are the transport's job, so after a blank-cache rebuild parent links
naming old ids are refused and reported. Backlog blocks with kind ``needs_input`` (pages on a real board). A
``blocks`` link to a ``ready`` card is refused (``link_tasks`` would demote it). A status verb's capture revision is
not acked, so the card reads pending until OUT confirms. Rebuild writes the text, comment and link verbs' own events
(``edited``, ``reprioritized``, ``commented``, ``linked``) on an existing card, never its execution state.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Iterator, Optional, Protocol

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_intake as intake

_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_in_state (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " enrollment_id TEXT NOT NULL, cursor TEXT)",
    "CREATE TABLE IF NOT EXISTS linear_in_watermarks (issue_id TEXT NOT NULL, field TEXT NOT NULL,"
    " updated_at TEXT NOT NULL, PRIMARY KEY (issue_id, field))",
    "CREATE TABLE IF NOT EXISTS linear_in_comments (comment_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,"
    " local_id INTEGER NOT NULL)",
)
LOCK_SUFFIX = ".linear-sync.lock"   # same lock file as the OUT side and unenrol: one lock per board
#: local status -> the Linear state it shows as
LINEAR_STATE = {"triage": "Backlog", "scheduled": "Backlog", "blocked": "Backlog", "todo": "Todo", "ready": "Todo",
                "running": "In Progress", "review": "In Review", "done": "Done", "archived": "Canceled"}
#: (local status, Linear status) a person may cause -> verb. ``*`` = any local status. Nothing else is honoured.
PERSON_MOVES = {("*", "Canceled"): "archive", ("todo", "Backlog"): "block", ("ready", "Backlog"): "block",
                ("blocked", "Todo"): "unblock"}
_CLOSED = ("Done", "Canceled")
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
class RemoteComment:
    comment_id: str            # Linear's comment id: the only identity
    author: str                # Linear user id
    body: str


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
    comments: tuple = ()            # RemoteComment, oldest first
    parents: tuple = ()             # local card ids that block this one (kind ``blocks``)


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
    rejected: list = field(default_factory=list)         # (task_id or issue_id, reason)
    status: list = field(default_factory=list)           # (task_id, linear_status, outcome)
    putbacks: list = field(default_factory=list)         # (issue_id, state)
    comments: list = field(default_factory=list)         # (task_id, comment_id, local comment id)
    links: list = field(default_factory=list)            # (parent_id, child_id, outcome)


def board_path(conn) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return str(row[2])
    raise LinearInError("linear in: the board connection has no named main file")


@contextlib.contextmanager
def board_sync_lock(path: str) -> Iterator[None]:
    """The board sync lock, always exclusive (operator S3): serializes send, poll, rebuild and unenrol."""
    fd = os.open(os.fspath(path) + LOCK_SUFFIX, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)   # releases the flock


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
    except ValueError as exc:  # a local rule refused the person's text: report, consume (any other error propagates)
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
    """The latest block was made here: its reason names a user and its actor is exactly ``linear:<that user>``."""
    blocks = [e for e in kb.list_events(conn, task_id) if e.kind == "blocked"]
    payload = blocks[-1].payload if blocks else None
    reason = (payload.get("reason") if isinstance(payload, dict) else None) or ""
    head, _, user = reason.partition(_BLOCK_REASON)
    return bool(user) and head == "" and blocks[-1].actor_profile == f"linear:{user}"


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
        except ValueError as exc:   # the verb's own refusal; any other error propagates and the page is held
            outcome = f"{verb_name}:refused:{type(exc).__name__}"
    after = kb.get_task(conn, task.id)
    if after is not None and after.status != "archived" and LINEAR_STATE.get(after.status) != seen \
            and after.status in LINEAR_STATE:
        transport.set_status(it.issue_id, LINEAR_STATE[after.status])
        report.putbacks.append((it.issue_id, LINEAR_STATE[after.status]))
    if not wrote:
        _advance(conn, task.id, iid, ["status"], it.updated_at)
    report.status.append((task.id, seen, outcome))


def _ack_current(conn, enr: InEnrollment, kind: str, key: str) -> None:
    row = conn.execute("SELECT generation FROM kanban_capture_dirty WHERE kind = ? AND key = ?", (kind, key)).fetchone()
    if row:   # the row came from Linear: OUT must not send it back
        cap.ack(conn, [(kind, key, int(row[0]))], namespace=enr.capture_namespace,
                enrollment_id=enr.capture_enrollment_id)


def _add_comment(conn, enr: InEnrollment, tid: str, c: RemoteComment) -> int:
    for v in (tid, c.comment_id):
        if not _ID_RE.match(v):
            raise ValueError(f"linear in: unsafe identifier {v!r}")
    conn.execute(f"CREATE TEMP TRIGGER linear_in_comment_t AFTER INSERT ON main.task_comments WHEN NEW.task_id ="
                 f" '{tid}' BEGIN INSERT INTO linear_in_comments (comment_id, task_id, local_id) VALUES"
                 f" ('{c.comment_id}', NEW.task_id, NEW.id); END")
    try:
        local = kb.add_comment(conn, tid, f"linear:{c.author}", c.body)
    finally:
        conn.execute("DROP TRIGGER IF EXISTS temp.linear_in_comment_t")
    _ack_current(conn, enr, "comment", str(local))
    return local


def _apply_extras(conn, enr: InEnrollment, it: RemoteIssue, tid: str, report: PollReport) -> None:
    """Comments absent locally (by Linear id) and ``blocks`` parent links absent locally."""
    for c in it.comments:
        if conn.execute("SELECT 1 FROM linear_in_comments WHERE comment_id = ?", (c.comment_id,)).fetchone():
            continue
        try:
            report.comments.append((tid, c.comment_id, _add_comment(conn, enr, tid, c)))
        except ValueError as exc:
            report.rejected.append((tid, f"comment_refused:{type(exc).__name__}"))
    for parent in it.parents:
        if parent in kb.parent_ids(conn, tid):
            continue
        outcome = "refused:child_ready" if kb.get_task(conn, tid).status == "ready" else "linked"
        if outcome == "linked":
            try:
                kb.link_tasks(conn, parent, tid, kind="blocks")
                _ack_current(conn, enr, "link", f"{parent}>{tid}")
            except ValueError as exc:
                outcome = f"refused:{str(exc)[:120]}"
        report.links.append((parent, tid, outcome))


def _intake(conn, enr: InEnrollment, it: RemoteIssue, iid: str, report: PollReport) -> None:
    res = intake.intake_issue(conn, enr.intake, intake.IssueCreated(
        workspace_id=it.workspace_id, team_id=it.team_id, issue_id=iid, title=it.title or "",
        description=it.description or ""))
    report.intake.append((iid, res.outcome, res.task_id, res.reason))
    card = kb.get_task(conn, res.task_id) if res.task_id else None
    if card is None:
        return
    if it.status in _CLOSED and _staged_intake(conn, card.id, card.status):
        kb.archive_task(conn, card.id)     # closed in Linear: created archived, never ready
        report.status.append((card.id, it.status, "archive:intake"))
    _apply_extras(conn, enr, it, card.id, report)


def _apply_issue(conn, enr: InEnrollment, transport: Transport, it: RemoteIssue, report: PollReport,
                 rebuild: bool) -> bool:
    """Handle one delivered issue. True = skipped because its card is pending (retry on a later poll)."""
    iid = it.issue_id.strip().lower()
    task = kb.get_task(conn, it.task_id) if it.task_id is not None else None
    if task is None:
        _intake(conn, enr, it, iid, report)
        return False
    try:
        if _pending(conn, task.id):
            raise _Pending()
        _apply_text(conn, enr, it, iid, task, report)
        if not rebuild:
            _reconcile_status(conn, enr, transport, it, iid, kb.get_task(conn, task.id), report)
        elif it.status is not None and LINEAR_STATE.get(task.status) != it.status:
            report.status.append((task.id, it.status, "rebuild_skipped"))
        _apply_extras(conn, enr, it, task.id, report)
    except _Pending:
        if task.id not in report.skipped_pending:
            report.skipped_pending.append(task.id)
        return True
    return False


def _run(conn, enrollment: InEnrollment, transport: Transport, rebuild: bool) -> PollReport:
    report = PollReport()
    with kb.write_txn(conn):
        _setup(conn, enrollment)
        if rebuild:
            conn.execute("UPDATE linear_in_state SET cursor = NULL WHERE singleton = 1")
        cursor = conn.execute("SELECT cursor FROM linear_in_state WHERE singleton = 1").fetchone()[0]
    report.cursor, held = cursor, False
    while True:
        page = transport.list_issues(cursor)
        for it in page.issues:
            try:
                held = _apply_issue(conn, enrollment, transport, it, report, rebuild) or held
            except sqlite3.Error:
                raise          # the board itself failed: stop, the page replays
            except ValueError as exc:   # a local rule refused this card: report it, keep going
                report.rejected.append((it.task_id or it.issue_id, f"refused:{type(exc).__name__}"))
            except Exception as exc:    # unexpected: nothing consumed for this card, hold the cursor, retry later
                report.rejected.append((it.task_id or it.issue_id, f"error:{type(exc).__name__}"))
                held = True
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


def poll(conn, enrollment: InEnrollment, transport: Transport) -> PollReport:
    """Under the board sync lock, read pages from the stored cursor; apply each issue; advance the cursor per page.

    Once a page had a pending card, the stored cursor stays before that page, so a later poll re-reads it."""
    with board_sync_lock(board_path(conn)):
        return _run(conn, enrollment, transport, rebuild=False)


def rebuild(conn, enrollment: InEnrollment, transport: Transport) -> PollReport:
    """The inbound poll from cursor zero under the board sync lock, through the same applier and watermarks.

    Never moves the status of a card that exists locally; a missing card comes back through intake only."""
    with board_sync_lock(board_path(conn)):
        return _run(conn, enrollment, transport, rebuild=True)
