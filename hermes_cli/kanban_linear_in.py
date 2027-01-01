"""Linear IN, prototype slice of design v0.4: a person's Linear text, comments and new issues reach the local board.

OFFLINE, opt-in: nothing imports this on a runtime path and no config key turns it on. The caller passes an explicit
:class:`InEnrollment` and a transport (in tests, a fake); the transport is the only I/O. :func:`poll` reads pages from
the stored cursor; :func:`rebuild` is the same applier from cursor zero (operator S2). Both hold the one EXCLUSIVE
per-board sync lock (:func:`board_sync_lock`, S3). Every delivered issue is checked against the enrollment's workspace
and team BEFORE any lookup or write; an out-of-scope one is skipped and reported (``out_of_scope``). Then, through
merged code paths only:

* text (title, description, priority) of a mirrored card: ``kanban_db.edit_task`` as ``linear:<user id>``. Per issue
  and field, ``linear_in_watermarks`` keeps the Linear ``updatedAt`` last applied; an older-or-equal delivery and a
  field left out (``None``) are untouched. A temp ``BEFORE UPDATE`` trigger inside ``edit_task``'s own transaction
  re-checks pending (aborts) and writes the watermarks; the edit's own capture revision is then acked by CAS.
* no local card (native, or a mirrored card missing locally): ``kanban_linear_intake.intake_issue`` only (staged
  block, unassigned, deterministic id). A native issue (t_4cc00b6b, only with ``intake_creators`` set and the team
  proven dedicated) binds its evidence to the receipt and is promoted to ``triage`` by the validated CAS when its
  creator is listed; a collision, tombstone or unproven scope holds the cursor and is reported.
* comments: ``add_comment`` as ``linear:<user id>`` (no run, session or grant) only when ``(card id, Linear comment
  id)`` is absent from ``linear_in_comments``; that row (``external = 1``) is written by a temp trigger in the
  insert's own transaction, and a permanent trigger deletes a card's rows in the transaction that deletes the card.
  The archive close-decision scan skips ``external`` rows; the review-coverage scan reads only rows of its own run,
  and an imported row has no run. Local comment rows are never updated.
* a local rule's refusal (``ValueError``, as every kanban verb raises) of one card is reported in ``rejected``,
  consumed, and never aborts the others. Any other error consumes nothing: it is reported and holds the cursor.

Workflow drift is a request, never a transition. A matching native state retires only a status hold.
Native incoming blockers are checked at claim, not imported as local edges by this poll.

A PENDING card (a ``card`` row in ``kanban_capture_dirty``) is skipped and reported, watermarks unchanged, and the
stored cursor stops before its page so the next poll re-reads it. With a recovery checkpoint an import leaves its card
pending until our record on the issue is written. What the person saves by then, the flush takes in (:func:`second_import`).

Limits: every verb opens its own ``write_txn`` and refuses an outer one, so a verb call, not a card or page, is the
transaction unit (a crash replays the page; watermarks and the comment map make that a no-op). Priority on the local
scale and the issue -> card mapping (``task_id``) are the transport's job. Rebuild writes the text and comment verbs'
own events (``edited``, ``reprioritized``, ``commented``) on an existing card, never its execution state.
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from hermes_cli.kanban_linear_rebuild import board_sync_lock   # the one per-board sync lock (S3)
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_mask as km
from hermes_cli import kanban_linear_quota as lq
from hermes_cli.kanban_backend_setting import LIVE_PANEL_KEY
from hermes_cli.kanban_comment_archive import CommentsNotMoved

_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_in_state (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " enrollment_id TEXT NOT NULL, cursor TEXT)",
    "CREATE TABLE IF NOT EXISTS linear_in_watermarks (issue_id TEXT NOT NULL, field TEXT NOT NULL,"
    " updated_at TEXT NOT NULL, PRIMARY KEY (issue_id, field))",
    "CREATE TABLE IF NOT EXISTS linear_in_comments (task_id TEXT NOT NULL, comment_id TEXT NOT NULL,"
    " local_id INTEGER NOT NULL, external INTEGER NOT NULL DEFAULT 1 CHECK (external IN (0, 1)),"
    " PRIMARY KEY (task_id, comment_id))",
    # the comment map goes in the same transaction as its card (Prism 48a312a12376)
    "CREATE TRIGGER IF NOT EXISTS linear_in_comments_gc AFTER DELETE ON tasks BEGIN"
    " DELETE FROM linear_in_comments WHERE task_id = OLD.id; END",
)
RELATIONS = "relations"   # a field of linear_in_watermarks: the revision kanban_linear_relations read an issue's relations at
CONFIRMED = "confirmed"   # likewise: the revision at which outbound last read the card's own texts back
WRITTEN = "written"       # likewise: the revision Linear gave our last accepted write of the issue (:func:`mark_written`)
UNDATED = "undated"       # likewise, no revision: "<when first seen> <hash>" of the text :func:`waits_for_date` lets a card wait for
UNRECORDED = "unrecorded"     # likewise: "<since when> <digest>" of the record :func:`await_record` lets a card wait for
WAITS = "linear_text_undated"   # why it is pending then
BEHIND_WITHIN = 300       # seconds after our write in which a read from before it is only late; later it is judged as it is
DATED_WITHIN = 30         # seconds. Linear took up to 1.1 s; one linear-sync may flush a card twice within less (after_verb)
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
    intake: intake.Enrollment   # its workspace_id and team_id are the scope every delivery is checked against
    # kanban.linear.boards.<slug>.intake_creators (Linear user ids), from the board owner's config. None: native
    # intake is off (the transport skips native issues). An issue whose creator is in it is admitted (triage).
    intake_creators: Optional[frozenset] = None
    # Why an unmarked issue cannot be scoped to this board (no explicit ``intake_scope: dedicated-team``, or another
    # board names the same team): every native issue is then held, never minted. None: the team is this board's.
    intake_scope_hold: Optional[str] = None
    # t_b4f6da79: kanban.linear.boards.<slug>.moratorium_intake's pinned creator (kanban_backend_setting.
    # moratorium_intake_creator; None = off). Only that creator's issue, read as a verified human (app False, active
    # True), is minted while the mint moratorium refuses linear-intake; any other issue the moratorium refuses on
    # such a board is reported and consumed, so it never holds the cursor for the rest.
    moratorium_creator: Optional[str] = None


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
    comments: tuple = ()            # RemoteComment, oldest first
    native: bool = False            # an issue a person created in Linear (no record of ours): native intake
    creator: Optional[str] = None   # Linear user id of the issue's creator (native only; None = unknown)
    hold: Optional[str] = None      # native only: the read's evidence is incomplete (why); held, never minted
    state_type: Optional[str] = None   # native only: Linear's workflow state type (None = unknown)
    creator_app: Optional[bool] = None      # native only: Linear User.app, read only on a moratorium_intake board
    creator_active: Optional[bool] = None   # native only: Linear User.active (None = not read or not a bool)
    # native only, t_b4f6da79: the transport's sealed kanban_linear_intake.VerifiedHuman for this read (None = not
    # read, or not proven a person); the only evidence a moratorium_intake board admits. Never restored or built here.
    verified_human: Optional[object] = None
    native_record: bool = False     # already bound by an OUT record: never fall back to generic intake
    status_request: Optional[str] = None
    record_lost: bool = False       # our record names neither status nor priority (LinearTransport._lost_record)
    observed_status: Optional[str] = None
    # t_5ec46d74, only on a ``person_comments`` board (None: any other): kanban_linear_person.CommentChanges of this read.
    comment_changes: Any = None
    comments_only: bool = False     # a further part of the card's comments (t_aa79af1e): it has no field of the card


@dataclass(frozen=True)
class Page:
    issues: tuple
    next_cursor: Optional[str]
    has_more: bool = False
    seen: tuple = ()   # (issue id, updatedAt) of every issue on the page, one not in ``issues`` included


class Transport(Protocol):
    def list_issues(self, cursor: Optional[str]) -> Page: ...


@dataclass
class PollReport:
    pages: int = 0
    cursor: Optional[str] = None
    applied: list = field(default_factory=list)          # (task_id, [fields])
    skipped_pending: list = field(default_factory=list)  # task ids, watermarks unchanged
    intake: list = field(default_factory=list)           # (issue_id, outcome, task_id, reason)
    intake_held: list = field(default_factory=list)      # native: (issue_id, reason, candidate id): cursor held
    intake_staged: list = field(default_factory=list)    # native, created not admitted: (issue_id, task_id, why)
    intake_promotion_held: list = field(default_factory=list)   # native, staged earlier: (issue_id, task_id, why)
    rejected: list = field(default_factory=list)         # (task_id or issue_id, reason)
    out_of_scope: list = field(default_factory=list)     # (task_id or issue_id, workspace_id, team_id): untouched
    comments: list = field(default_factory=list)         # (task_id, comment_id, local comment id)


def goes_by_text(conn, enrollment: dict) -> bool:
    """t_3fe03113: whether a poll asks :func:`text_moved` on this board: it has live panels, or had them. A panel sent
    before the key was removed may hide a person's edit that no poll has read yet."""
    return bool(enrollment.get(LIVE_PANEL_KEY)) or (conn is not None and cap.linear_panels_written(conn))


def text_moved(conn, card: str, title: Optional[str], body: Optional[str], local_body: Optional[str]) -> bool:
    """t_3fe03113, asked only where :func:`goes_by_text`, since this app is often the last editor there: ``title`` and
    ``body``, as a poll would import them, are not the texts last confirmed on both sides, so a person changed them. Exact,
    like the send path's collision check (``kanban_linear_out._person_edits``). None: not asked."""
    from hermes_cli import kanban_linear_out as lo
    if title is None:
        return False
    live = lo._text_values({"title": title, "body": body}, local_body, remote=True)
    return any(lo.confirmed_guard(conn, card, f) not in (None, lo.text_hash(v)) for f, v in live.items())


def board_path(conn) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return str(row[2])
    raise LinearInError("linear in: the board connection has no named main file")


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
    """An outbound revision of the card is waiting; never for a card the enrollment excludes (outbound never sends
    nor clears its row, so it would hold every poll's import of that issue forever)."""
    from hermes_cli.kanban_linear_out import included
    return conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'card' AND key = ?",
                        (task_id,)).fetchone() is not None and included(conn, task_id)


def _watermark(conn, iid: str, fld: str) -> str:
    row = conn.execute("SELECT updated_at FROM linear_in_watermarks WHERE issue_id = ? AND field = ?",
                       (iid, fld)).fetchone()
    return row[0] if row else ""


def _mark_sql(iid: str, fields, at: str) -> str:
    return "".join(f"INSERT INTO linear_in_watermarks (issue_id, field, updated_at) VALUES ('{iid}', '{f}', '{at}')"
                   " ON CONFLICT (issue_id, field) DO UPDATE SET updated_at = excluded.updated_at; " for f in fields)


def _guarded(conn, task_id: str, iid: str, fields, at: str, verb, *, metadata_only: bool = False):
    """Run ``verb`` with a pending re-check + watermark advance inside the verb's own transaction.

    Returns ``(verb result, capture revision before the first card write or None if the card was not written)``.
    Raises :class:`_Pending` when the card turned pending, with nothing written."""
    for v in (task_id, iid, at):
        if not _ID_RE.match(v):
            raise ValueError(f"linear in: unsafe identifier {v!r}")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS linear_in_guard (revision INTEGER)")
    conn.execute("DELETE FROM temp.linear_in_guard")
    from hermes_cli import kanban_linear_out as lo
    # the same predicate as :func:`_pending`: a card the enrollment excludes is never pending (Prism ea0c568515e4)
    excluded = f" AND NOT EXISTS ({lo._EXCLUDED} AND x.card = OLD.id)" if lo._has_excluded(conn) else ""
    refresh = cap._mark("card", "OLD.id") if metadata_only else ""
    conn.execute(
        f"CREATE TEMP TRIGGER linear_in_guard_t BEFORE UPDATE ON main.tasks WHEN OLD.id = '{task_id}' AND NOT EXISTS"
        " (SELECT 1 FROM linear_in_guard) BEGIN SELECT RAISE(ABORT, 'linear_in_pending') WHERE EXISTS (SELECT 1 FROM"
        f" kanban_capture_dirty WHERE kind = 'card' AND key = OLD.id){excluded}; INSERT INTO linear_in_guard SELECT"
        f" revision FROM kanban_capture_meta; {_mark_sql(iid, fields, at)}{refresh}END")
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


def _mark(conn, iid: str, fields, at: str) -> None:
    for f in fields:
        conn.execute("INSERT INTO linear_in_watermarks (issue_id, field, updated_at) VALUES (?, ?, ?) ON CONFLICT"
                     " (issue_id, field) DO UPDATE SET updated_at = excluded.updated_at", (iid, f, at))


def mark_confirmed(conn, iid: str, at: str) -> None:
    """Outbound may confirm a card before the first poll of its board, and by a read older than its last one."""
    conn.execute(next(s for s in _DDL if "linear_in_watermarks" in s))
    _mark(conn, iid, [CONFIRMED], max(at, _watermark(conn, iid, CONFIRMED)))
    conn.execute("DELETE FROM linear_in_watermarks WHERE issue_id = ? AND field = ?", (iid, UNDATED))


def mark_written(conn, iid: str, at: Optional[str]) -> None:
    """t_c1caab00: ``at``, the ``updatedAt`` in Linear's answer to our write: an older read is from before it. In the
    transaction that keeps the receipt of that write."""
    if at:
        conn.execute(next(s for s in _DDL if "linear_in_watermarks" in s))
        _mark(conn, iid, [WRITTEN], at)


def written_at(conn, iid: str) -> str:
    """'' for a receipt from before :func:`mark_written`."""
    try:
        return _watermark(conn, iid, WRITTEN)
    except sqlite3.OperationalError:   # no poll and no dated write yet
        return ""


def await_record(conn, iid: str, record: str, seen: str = "") -> None:
    """t_e67f0ca8: Linear took our write and does not show it, or its ``record``, yet: nothing is sent to the issue until it does.
    ``seen``: ``unread`` while no read-back told so, and then nothing says yet that the issue took all we sent (t_2390def5)."""
    conn.execute(next(s for s in _DDL if "linear_in_watermarks" in s))
    _mark(conn, iid, [UNRECORDED], f"{lq.now()} {record} {seen}")


def awaited_record(conn, iid: str) -> tuple[str, bool, bool]:
    """The record the issue waits for ('': none), whether that is for less than :data:`BEHIND_WITHIN` so far, and whether no
    read-back came yet."""
    try:
        since, record, seen, *_ = [*_watermark(conn, iid, UNRECORDED).split(" "), "", ""]
    except sqlite3.OperationalError:   # no poll and no dated write yet
        return "", False, False
    return record, bool(record) and lq.now() - float(since) < BEHIND_WITHIN, seen == "unread"


def end_wait(conn, iid: str) -> None:
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute("DELETE FROM linear_in_watermarks WHERE issue_id = ? AND field = ?", (iid, UNRECORDED))


def _advance(conn, task_id: str, iid: str, fields, at: str) -> bool:
    """Advance watermarks with no card write, in one transaction that re-checks pending. False = pending."""
    with kb.write_txn(conn):
        if _pending(conn, task_id):
            return False
        _mark(conn, iid, fields, at)
    return True


def _apply_text(conn, enr: InEnrollment, it: RemoteIssue, iid: str, task, report: PollReport, transport: Any = None) -> None:
    given = {k: v for k, v in (("title", it.title), ("body", it.description), ("priority", it.priority))
             if v is not None and it.updated_at > _watermark(conn, iid, k)}
    if not given:
        return
    from hermes_cli import kanban_linear_out as lo, kanban_linear_person as person
    merges = getattr(transport, "person_edits", False)
    if merges:
        taken = person.inbound(conn, transport, it, given)
        if taken is None:
            raise _Pending()
        if taken.keys() != given.keys():
            report.rejected.append((task.id, "person_edit_held"))
        if not taken:
            return
        given = taken
    elif it.description is not None and "body" in given and lo.origin_in_linear(it.description, task.body):
        # H1: a Linear description led by ``origin:`` is an unsupported record: never imported, the card is held
        # (unless an agent release already chose the local text, which the next flush sends over it)
        with kb.write_txn(conn):
            if _pending(conn, task.id):
                raise _Pending()
            if not lo.agent_released(conn, task.id):
                lo.hold_rejected_text(conn, task.id, lo.ORIGIN_LINE)
        report.rejected.append((task.id, lo.ORIGIN_LINE))
        return
    elif (restored := km.imported(conn, task.id, given, task.body)) is not None:
        given = restored
    else:   # t_1e895c38: what the mark hides cannot be put back: nothing is imported
        with kb.write_txn(conn):
            if _pending(conn, task.id):
                raise _Pending()
            lo.hold_rejected_text(conn, task.id, km.CHANGED)
        report.rejected.append((task.id, km.CHANGED))
        return
    # Native priority on the local bucket can still be a move from the bound provider baseline. Schedule a
    # metadata refresh inside the same guarded transaction even if capture sees no changed card fields.
    held = {"title": lo.title_form(task.title), "body": task.body, "priority": task.priority}   # Linear's form of our title is no edit
    changes = {k: v for k, v in given.items() if held[k] != v or (it.native_record and k == "priority")}
    if not changes:
        if not _advance(conn, task.id, iid, given, it.updated_at):
            raise _Pending()
        return
    try:
        metadata_only = it.native_record and all(held[k] == v for k, v in changes.items())
        with kb.event_actor(f"linear:{it.actor}"):
            ok, rev = _guarded(conn, task.id, iid, given, it.updated_at,
                               lambda: kb.edit_task(conn, task.id, **changes), metadata_only=metadata_only)
    except ValueError as exc:  # a local rule refused the person's text: report, consume (any other error propagates)
        if merges and changes.keys() & set(lo.TEXT_FIELDS):   # not asked by ``person.takeable``: the flush holds it and says so
            person.leave_to_flush(conn, task.id)
            raise _Pending() from None
        report.rejected.append((task.id, f"edit_refused:{type(exc).__name__}"))
        _advance(conn, task.id, iid, given, it.updated_at)
        return
    if not ok or rev is None:
        report.rejected.append((task.id, "edit_refused"))
        _advance(conn, task.id, iid, given, it.updated_at)
        return
    # edit_task writes the card once: its capture revision is exactly rev + 1. CAS: a newer local change stays dirty.
    # In the same transaction the imported text becomes OUT's confirmed baseline (else its next send holds falsely).
    # B3: the values Linear gave (passed to edit_task, or equal to the card already), never a re-read of the task: a
    # local write committed after edit_task is not what Linear holds.
    # Native edits retain the dirty generation: live fields alone cannot confirm the recovery attachment.
    from hermes_cli.kanban_linear_out import accept_inbound
    with kb.write_txn(conn):
        from hermes_cli import kanban_linear_checkpoint as cp
        if not it.native_record and not cp._present(conn):
            cap.ack_in_txn(conn, [("card", task.id, rev + 1)], namespace=enr.capture_namespace,
                           enrollment_id=enr.capture_enrollment_id)
        accept_inbound(conn, task.id, given, prior_body=task.body)   # H1: the header the read put on Linear's text
    report.applied.append((task.id, sorted(changes)))


def _save_dates(conn, transport: Any, rev: Any, remote: Optional[dict]) -> tuple:
    """t_608c7a7b: a person saved a title or description that collides with nothing: the card ``rev`` is unsent, but only
    for our record of its last import or for a status, while its title, description and priority are the confirmed ones.
    ``(when remote, its issue, was last changed, the latest such date of what the card has)``; two '' if that is not so, or
    nothing dates what the card has. A send of ours that was taken back here and may have landed counts as unsent text."""
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo, kanban_linear_person as person
    if rev.kind != "card" or not remote or remote.get("ack_issue") or not person.edits(conn, rev, remote):
        return "", ""
    if lo.unsent_fields(conn, rev.key, rev.payload["state"]) != set(lo.GUARDED) or any(
            sent not in (None, confirmed) for confirmed, sent in lo._rows(conn, rev.key).values()):
        return "", ""
    # A save differs from our record there. If it does not, the person took the save back that the board has.
    if not (remote.get("record_stale") or cp.last_proven(conn, rev.key, remote)):
        return "", ""
    iid, at = transport._card_iid(rev.key), getattr(remote, "updated_at", "")   # of the read that has the text
    if not _watermark(conn, iid, CONFIRMED):   # its last confirmation was not dated: the read may be older than that
        return "", ""
    return at, max(_watermark(conn, iid, f) for f in (*lo.TEXT_FIELDS, CONFIRMED))


def saved_again(conn, transport: Any, rev: Any, remote: Optional[dict]) -> str:
    """The date of a save as :func:`_save_dates` says, '' if there is none or the read may only be behind."""
    at, last = _save_dates(conn, transport, rev, remote)
    return at if at > last else ""


def _importable(conn, transport: Any, rev: Any, remote: Optional[dict]) -> Optional[dict]:
    """The title and description of ``remote`` as they go into the card ``rev``. None: they do not, whatever their date."""
    from hermes_cli import kanban_linear_out as lo
    live, state = lo._texts(remote), rev.payload["state"]
    if live is None:
        return None
    if native := getattr(remote, "native", None):   # a person's own issue: the poll does not take each text of it
        from hermes_cli.kanban_linear_transport import _native_egress
        if _native_egress(native.get("title"), native.get("description"), real_text=transport.real_text, large=transport.large):
            return None
    return None if lo.origin_in_linear(live["body"], state["body"]) else km.imported(conn, rev.key, live, state["body"])


def waits_for_date(conn, transport: Any, rev: Any, remote: Optional[dict]) -> bool:
    """t_181c3f2d: ``remote`` has a save as :func:`_save_dates` says under the very date of what the card has. Linear shows a
    new text before its new ``updatedAt`` at times, for about a second. Never imported: the card waits for a later read.
    False, and the card is held, when one :data:`DATED_WITHIN` later still has the same text so. Caller holds the lock."""
    from hermes_cli import kanban_linear_out as lo
    at, last = _save_dates(conn, transport, rev, remote)
    if not at or at != last or _importable(conn, transport, rev, remote) is None:
        return False
    iid, text, now = transport._card_iid(rev.key), lo.text_hash(json.dumps(lo._texts(remote))), int(lq.now())
    first, _, seen = _watermark(conn, iid, UNDATED).partition(" ")
    if seen == text:
        return 0 <= now - int(first) < DATED_WITHIN
    with kb.write_txn(conn):
        _mark(conn, iid, [UNDATED], f"{now} {text}")
    return True


def second_import(conn, transport: Any, rev: Any, remote: Optional[dict]) -> tuple:
    """Before a flush decides on ``rev``: what :func:`saved_again` finds goes into the card. ``(revision, its pre-read,
    decision)``; no decision: the flush goes on, and holds a text that the card cannot take. Who saved it is unknown: only
    the poll reads that. Caller holds the board sync lock."""
    from hermes_cli import kanban_linear_out as lo, kanban_linear_person as person
    at = saved_again(conn, transport, rev, remote)
    if not at:
        return rev, remote, (lo.PENDING, WAITS) if waits_for_date(conn, transport, rev, remote) else None
    given, state = _importable(conn, transport, rev, remote), rev.payload["state"]
    if given is None:
        return rev, remote, None
    changes = {f: v for f, v in given.items() if v != state[f]}
    try:
        if changes and not person._take(conn, rev.key, state, changes, "unknown"):
            return rev, remote, (lo.PENDING, person.MOVED)
    except ValueError:   # a local rule refuses it
        return rev, remote, None
    with kb.write_txn(conn):
        lo.accept_inbound(conn, rev.key, given, prior_body=state["body"])
        _mark(conn, transport._card_iid(rev.key), given, at)
    now = person._revision(conn, rev.key, rev.remote_id)
    if now is None:
        return rev, remote, (lo.PENDING, person.MOVED)
    if refused := lo._refusal(conn, transport, now):   # our record would carry it
        return now, remote, (lo.PENDING, refused)
    try:
        remote = transport.read(now.kind, now.remote_id)   # in a batch the same reply, against the card as it is now
    except Exception:   # health: allow BLE001 -- as every read of a flush: whatever stopped it, the card waits
        return now, remote, (lo.PENDING, "read_failed")
    older = getattr(remote, "updated_at", at) < at   # than the save just taken in: it says nothing of the card
    return now, remote, (lo.PENDING, person.MOVED) if older or later_save(conn, transport, now, remote) else None


def later_save(conn, transport: Any, rev: Any, remote: Optional[dict]) -> bool:
    """``remote``, read after a send without a text or after an import, has a person's save that the next flush takes."""
    return bool(saved_again(conn, transport, rev, remote)) or waits_for_date(conn, transport, rev, remote)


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
                 f" '{tid}' BEGIN INSERT INTO linear_in_comments (task_id, comment_id, local_id, external)"
                 f" VALUES (NEW.task_id, '{c.comment_id}', NEW.id, 1); END")
    try:
        local = kb.add_comment(conn, tid, f"linear:{c.author}", c.body)
    finally:
        conn.execute("DROP TRIGGER IF EXISTS temp.linear_in_comment_t")
    _ack_current(conn, enr, "comment", str(local))
    return local


def _apply_comments(conn, enr: InEnrollment, it: RemoteIssue, tid: str, report: PollReport) -> None:
    """Comments whose ``(card, Linear id)`` is absent from the map."""
    for c in it.comments:
        if conn.execute("SELECT 1 FROM linear_in_comments WHERE task_id = ? AND comment_id = ?",
                        (tid, c.comment_id)).fetchone():
            continue
        try:
            report.comments.append((tid, c.comment_id, _add_comment(conn, enr, tid, c)))
        except ValueError as exc:
            report.rejected.append((tid, f"comment_refused:{type(exc).__name__}"))
    if it.comment_changes is not None:
        from hermes_cli import kanban_linear_person as person
        person.note_changes(conn, enr, it, tid, report)


def _intake(conn, enr: InEnrollment, it: RemoteIssue, iid: str, report: PollReport) -> None:
    res = intake.intake_issue(conn, enr.intake, intake.IssueCreated(
        workspace_id=it.workspace_id, team_id=it.team_id, issue_id=iid, title=it.title or "",
        description=it.description or ""))
    report.intake.append((iid, res.outcome, res.task_id, res.reason))
    if res.task_id and kb.get_task(conn, res.task_id) is not None:
        _apply_comments(conn, enr, it, res.task_id, report)


NOT_ADMITTED = "linear intake: creator {who} is not on intake_creators; staged, not admitted"
CREATOR_UNKNOWN = "linear intake: the issue's creator is unknown; staged, not admitted"
NOT_ACTIVE = "linear intake: the issue's workflow state is {kind}; staged, not admitted"
# Linear workflow state types an admitted issue may be in: a completed or canceled one (or an unknown type) is never
# promoted into active triage.
ACTIVE_STATE_TYPES = frozenset({"triage", "backlog", "unstarted", "started"})


def _bind_native(iid: str):
    """The intaken card IS the person's issue: its OUT remote id is the issue id itself (Linear ids are v4, so
    ``linear_id`` keeps it), written in the intake transaction, so the normal flush writes the record onto that
    issue and never creates a second one."""
    def bind(conn, task_id: str) -> None:
        import uuid
        reserved = str(uuid.UUID(iid, version=5))
        if conn.execute("SELECT 1 FROM kanban_linear_out_sent WHERE kind = 'card' AND remote_id IN (?, ?)",
                        (iid, reserved)).fetchone():
            raise intake.IntakeIdentityError(f"linear intake: issue {iid} is already mapped to a card; refused")
        conn.execute("INSERT INTO kanban_linear_out_sent (kind, key, remote_id) VALUES ('card', ?, ?)",
                     (task_id, iid))
    return bind


def _intake_native(conn, enr: InEnrollment, it: RemoteIssue, iid: str, report: PollReport) -> bool:
    """Native intake (t_4cc00b6b): an issue a person created in the enrolled team becomes exactly one card (the
    receipt wins over replays, a second process and a restart), always minted staged with its evidence (creator,
    revision, the exact staged record) bound to the receipt in the same transaction. It is promoted to ``triage``
    only by the validated compare-and-set (``kanban_linear_intake._promote_in_txn``) when its creator is on the
    board owner's ``intake_creators``. True = held (no proven scope, a collision, a tombstone, a missing mapped
    card): nothing minted, the cursor stays so the issue is reported again and taken in once the hold clears."""
    from hermes_cli.kanban_linear_transport import linear_id
    if enr.intake_scope_hold:   # an unmarked issue on a team not proven dedicated to this board: never minted
        report.intake_held.append((iid, enr.intake_scope_hold, None))
        return True
    if it.hold in ("attachments_unproven", "revision_unproven"):
        report.intake_held.append((iid, it.hold, None))
        return True
    if not intake._UUID_RE.fullmatch(iid) or linear_id(iid) != iid:
        raise intake.IntakeScopeError("linear intake: issue id is not a v4 provider UUID; refused")
    admitted = enr.intake_creators or frozenset()
    why = None if it.creator in admitted else (NOT_ADMITTED.format(who=it.creator) if it.creator
                                                else CREATOR_UNKNOWN)
    if why is None and it.state_type not in ACTIVE_STATE_TYPES:
        why = NOT_ACTIVE.format(kind=it.state_type or "unknown")
    if enr.moratorium_creator is not None:
        # Only eligible issues can hold the cursor for a text correction.
        refusal = _human_refusal(enr, it, iid) or (why and "state_not_active")
        if refusal:
            report.rejected.append((iid, "human_only:" + refusal))
            return False
    if it.hold:
        report.intake_held.append((iid, it.hold, None))
        return True
    if not isinstance(it.title, str):
        raise intake.IntakeInputError("linear intake: title is not a well-formed string; refused")
    try:
        res = intake.intake_issue(conn, enr.intake, intake.IssueCreated(
            workspace_id=it.workspace_id, team_id=it.team_id, issue_id=iid, title=it.title,
            description=it.description or ""), evidence=intake.Evidence(it.creator, it.updated_at),
            admitted=admitted if why is None else frozenset(), hold_reason=why, bind=_bind_native(iid),
            human=it.verified_human, pinned=enr.moratorium_creator)
    except (kb.MintMoratoriumError, kb.MintBreakerError, kb.MintCapError) as exc:
        # The mint door rolled back both the card and its receipt. Do not consume this delivery.
        report.intake_held.append((iid, {kb.MintMoratoriumError: "mint_moratorium",
                                         kb.MintBreakerError: "mint_breaker",
                                         kb.MintCapError: "mint_cap"}[type(exc)], None))
        return True
    report.intake.append((iid, res.outcome, res.task_id, res.reason))
    if res.outcome == intake.HELD:
        report.intake_held.append((iid, res.reason, res.candidate or res.task_id))
        return True
    if res.outcome == intake.CREATED and why:
        report.intake_staged.append((iid, res.task_id, why))
    if res.outcome == intake.EXISTING and not _pending(conn, res.task_id):   # our record on it was lost
        from hermes_cli import kanban_linear_person as person
        person.leave_to_flush(conn, res.task_id)
    if res.outcome == intake.EXISTING and why is None:
        bound = intake.admission(conn, enr.intake, iid)
        if bound is not None and bound["promoted_at"] is None:
            # staged earlier (creator listed since): promoted only if the bound evidence still holds exactly
            held = ("creator_changed" if bound["creator"] != it.creator else
                    intake.promote_staged(conn, enr.intake, iid, admitted=admitted, revision=it.updated_at))
            if held:
                report.intake_promotion_held.append((iid, res.task_id, held))
    if kb.get_task(conn, res.task_id) is not None:
        _apply_comments(conn, enr, it, res.task_id, report)
    return False


def _human_refusal(enr: InEnrollment, it: RemoteIssue, iid: str) -> Optional[str]:
    """Why a native issue is not the pinned verified human (reported, never a routing input); None = it is."""
    if _verified_human(enr, it, iid):
        return None
    if it.creator is None:
        return "creator_missing"
    if it.creator != enr.moratorium_creator:
        return "creator_not_pinned"
    if it.creator_app is not False:
        return "creator_app" if it.creator_app is True else "creator_app_unproven"
    if it.creator_active is not True:
        return "creator_inactive" if it.creator_active is False else "creator_active_unproven"
    return "creator_unsealed"   # app/active read as a person, but no sealed provider evidence for this issue


def _verified_human(enr: InEnrollment, it: RemoteIssue, iid: str) -> Optional[str]:
    """t_b4f6da79: the pinned creator id when the transport's sealed evidence for THIS issue proves its creator is
    that exact person (``app`` exactly False, ``active`` exactly True), else None. Never from text or metadata."""
    who = intake.verified_human(it.verified_human, iid)
    if (enr.moratorium_creator is not None and enr.intake_scope_hold is None
            and who == enr.moratorium_creator and it.creator == who):
        return who
    return None


def _apply_seen(conn, it: RemoteIssue, task) -> None:
    """What a read of the issue says besides its fields, also of a pending or held card."""
    from hermes_cli import kanban_linear_out as lo
    if it.observed_status and lo.included(conn, task.id):
        if it.status_request:
            lo.status_request(conn, task.id, task.status, it.status_request, it.record_lost)
        elif it.native_record and lo.status_hold(conn, task.id):
            # back on the state the card was taken in with, which is not the local one: reconcile cannot see that
            with kb.write_txn(conn):
                lo.drop_status_hold(conn, task.id)
    if it.comment_changes is not None:
        from hermes_cli import kanban_linear_person as person
        person.put_back(conn, task.id, it.comment_changes.ours)


def _apply_fields(conn, enr: InEnrollment, it: RemoteIssue, iid: str, task, report: PollReport, transport: Any) -> None:
    if _pending(conn, task.id):
        raise _Pending()
    from hermes_cli.kanban_linear_out import included
    if included(conn, task.id):   # P2: an excluded card's fields are the local ones (its edits never go out)
        _apply_text(conn, enr, it, iid, task, report, transport)


def _apply_card(conn, enr: InEnrollment, it: RemoteIssue, iid: str, task, report: PollReport, transport: Any) -> None:
    """The delivered fields and comments of a bound card. :class:`_Pending` when a local edit is still on its way out;
    an issue that only carries comments has nothing that edit could lose."""
    if not it.comments_only:
        _apply_fields(conn, enr, it, iid, task, report, transport)
    _apply_comments(conn, enr, it, task.id, report)   # a person's comment is imported on any card


def _apply_issue(conn, enr: InEnrollment, it: RemoteIssue, report: PollReport, transport: Any = None) -> bool:
    """Handle one delivered issue. True = skipped because its card is pending (retry on a later poll)."""
    if it.workspace_id != enr.intake.workspace_id or it.team_id != enr.intake.team_id:
        # Prism 6a521e0306a0: scope first, before any lookup or write; a mapped card stays untouched
        report.out_of_scope.append((it.task_id or it.issue_id, it.workspace_id, it.team_id))
        return False
    iid = it.issue_id.strip().lower()
    if it.native:
        # only a board whose owner configured intake_creators is handed native issues; any other is untouched
        return _intake_native(conn, enr, it, iid, report) if enr.intake_creators is not None else False
    task = kb.get_task(conn, it.task_id) if it.task_id is not None else None
    if it.native_record:
        if task is None:
            # The record is already bound to the old card. In particular, re-enrolment must not mint a new
            # candidate id after a purge; the read-only rebuild is the recovery path for such records.
            report.intake_held.append((iid, "native_card_missing", it.task_id))
            return True
        if it.hold:
            # Bound native records return before _apply_text. Persist the same refusal
            # before workflow reconciliation can retire a previous status-only hold.
            from hermes_cli import kanban_linear_out as lo
            if getattr(transport, "person_edits", False):
                try:   # a text the board cannot take is held, the other one is not
                    _apply_fields(conn, enr, it, iid, task, report, transport)
                except _Pending:   # its flush judges the texts, or sends what a release let stand over them
                    report.skipped_pending.append(task.id)
                    return True
            else:
                reason = lo.ORIGIN_LINE if it.hold == lo.ORIGIN_LINE_EGRESS else "native_text_rejected"
                with kb.write_txn(conn):
                    lo.hold_rejected_text(conn, task.id, reason)
            report.intake_held.append((iid, it.hold, task.id))
            return True
        if enr.intake_creators is not None and not enr.intake_scope_hold and it.creator in enr.intake_creators:
            bound = intake.admission(conn, enr.intake, iid)
            if bound is not None and bound["task_id"] == task.id and bound["promoted_at"] is None:
                if enr.moratorium_creator is not None and not _verified_human(enr, it, iid):
                    why = "creator_unverified"
                elif bound["creator"] != it.creator:
                    why = "creator_changed"
                elif it.state_type not in ACTIVE_STATE_TYPES:
                    why = NOT_ACTIVE.format(kind=it.state_type or "unknown")
                elif not intake.valid_revision(it.updated_at):
                    why = "revision_unproven"
                else:
                    why = intake.promote_staged(conn, enr.intake, iid, admitted=enr.intake_creators,
                                                revision=it.updated_at)
                if why:
                    report.intake_promotion_held.append((iid, task.id, why))
        if not intake.valid_revision(it.updated_at):
            report.intake_held.append((iid, "revision_unproven", task.id))
            return True
    if task is None:
        if enr.moratorium_creator is not None:
            report.rejected.append((iid, "human_only:unbound_record"))
            return False
        _intake(conn, enr, it, iid, report)
        return False
    _apply_seen(conn, it, task)
    try:
        _apply_card(conn, enr, it, iid, task, report, transport)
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
                held = _apply_issue(conn, enrollment, it, report, transport) or held
            except (sqlite3.Error, CommentsNotMoved):
                raise          # the board itself failed, or the archive of its moved comments: stop, the page replays
            except ValueError as exc:   # a local rule refused this card: report it, keep going
                report.rejected.append((it.task_id or it.issue_id, f"refused:{type(exc).__name__}"))
            except Exception as exc:    # unexpected: nothing consumed for this card, hold the cursor, retry later
                report.rejected.append((it.task_id or it.issue_id, f"error:{type(exc).__name__}"))
                held = True
        report.pages += 1
        cursor = page.next_cursor
        with kb.write_txn(conn):
            # t_51c4e13b: with the cursor step, or a later page that fails would lose that relations are to be read
            conn.executemany("DELETE FROM linear_in_watermarks WHERE issue_id = ? AND updated_at < ? AND field = ?",
                             [(iid, at, RELATIONS) for iid, at in page.seen])
            if not held:
                conn.execute("UPDATE linear_in_state SET cursor = ? WHERE singleton = 1 AND cursor IS NOT ?",
                             (cursor, cursor))
                report.cursor = cursor
        if not page.has_more:
            break
    return report


def poll(conn, enrollment: InEnrollment, transport: Transport) -> PollReport:
    """Under the board sync lock, read pages from the stored cursor; apply each issue; advance the cursor per page.

    Once a page had a pending card, the stored cursor stays before that page, so a later poll re-reads it."""
    from hermes_cli import kanban_linear_person as person
    with board_sync_lock(board_path(conn)):
        report = _run(conn, enrollment, transport, rebuild=False)
        person.take_corrected(conn, transport)
        return report


def rebuild(conn, enrollment: InEnrollment, transport: Transport) -> PollReport:
    """The inbound poll from cursor zero under the board sync lock, through the same applier and watermarks.

    Never moves the status of a card; a missing card comes back through intake only (staged, never ready)."""
    with board_sync_lock(board_path(conn)):
        return _run(conn, enrollment, transport, rebuild=True)
