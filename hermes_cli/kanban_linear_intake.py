"""Linear native issue intake: one local staged card per provider issue (t_581c5b62).

OFFLINE, opt-in primitive. Nothing calls it yet: no webhook route, no network, no runtime switch. A caller hands
it one already-validated issue-create (signature checked elsewhere) plus a TRUSTED local enrollment, and gets back
exactly one of: the card it created, the card an earlier delivery created, or an explicit hold.

Identity is ``(enrollment_id, workspace_id, team_id, issue_id)``: the provider's immutable issue UUID inside the
scope the operator enrolled. The display key (``ENG-123``), the delivery id and the title are NOT identity: the
same issue replayed under a new delivery id or with an edited title maps to the same card, and two issues with the
same title get two cards.

Why not ``create_task(idempotency_key=...)``: its lookup skips archived cards and runs before the insert
transaction, so a replay after archive re-mints and two connections can both mint (the characterization tests in
``tests/hermes_cli/test_kanban_linear_intake.py`` show both). That behaviour is left unchanged for its callers.
This adapter instead holds one ``BEGIN IMMEDIATE`` transaction across receipt lookup, ``create_task`` (nested, a
savepoint) and the receipt insert, with the receipt keyed by a PRIMARY KEY. The receipt is never removed by
archive or by a hard delete of the card, so a purged card is reported as a hold and never re-created.

Remote data never sets routing: no assignee, model, skills, priority, wake, parents or attribution come from the
event. The card is minted STAGED (:data:`STAGED_STATUS`), not ``triage`` and not ``ready``: a parentless
``initial_status=blocked`` creation hold, which ``recompute_ready`` keeps sticky and which carries no ``until``,
parent or block kind, so nothing promotes it on its own. The auto-decomposer only reads ``triage``, so the remote
text never reaches a model and no child is minted from it; the dispatcher never spawns a ``blocked`` card. It is
also unassigned, ``boomerang_wake=False``, and an explicit scratch card with no project (a project-scoped board named
by the environment cannot claim it). ``created_by`` is a fixed local minter name, so mint policy (moratorium,
ruling-citation checks) still applies to it. This module has no promotion path: moving a staged card out of the
hold is out of scope here and needs its own atomic check-and-transition.

Remote text is stored WHOLE and reversibly, never truncated: the title as ``Linear intake: <JSON string>`` and each
description line as ``> <JSON string>`` under a header that states the line count. Every non-printable character
(control, ESC, bidi override, line separator) is written as a ``\\uXXXX`` escape, so the text cannot drive the
operator's terminal or open a new line-anchored directive (``requires:``, ``Repo:``, ``host:``). :func:`decode_card`
inverts the encoding. Inside the transaction the persisted row is read back and decoded; if it does not reproduce
the event's title and description exactly (any downstream rewrite or truncation), the intake raises
:class:`IntakeRepresentationError` and neither card nor receipt is committed. The verified text is also kept in
the receipt (same transaction), because the card's title/body are working fields that triage may rewrite;
:func:`original_text` reads that copy back while the card exists (active or archived).

Permanent delete: a receipt-local ``AFTER DELETE ON tasks`` trigger, installed only on boards that use this intake,
clears the receipt's text and delivery id in the same statement (so the same transaction) as the card's delete.
What stays is an identity-only tombstone, so a replay of the issue is HELD and never re-creates the card.

Stable short id (t_1f57cedb): a NEW issue's card id is not random. It is :func:`candidate_task_id`, ``t_`` + the
first 8 lowercase hex of SHA-256 over the compact JSON array ``["linear-native-v1", enrollment_id, workspace_id,
team_id, canonical_issue_uuid]``, so two boards that start empty mint the same id for the same issue, whatever the
delivery order, delivery id, title or text. Only the enrolled scope and the provider UUID feed it; display keys,
text and other metadata never do. It is minted through ``create_task``'s private ``_fixed_id`` path (full mint policy,
same transaction, no random fallback). The order of checks, all under the one write lock:

1. a receipt for this exact scope wins: its card is EXISTING (an older RANDOM id included: an existing receipt is
   never remapped or shortened); its tombstone (``purged_at``) is HELD even if a card with that id reappears;
2. the candidate named by ANOTHER receipt (live or tombstone) is HELD ``candidate_held_by_receipt``;
3. the candidate used by any task row (archived included) or task history row (a leftover signing grant
   included) is HELD ``candidate_occupied``. This is read before the mint, so a mint-policy refusal (e.g. the
   moratorium) applies only to a free candidate and never masks a collision.

A held collision returns ``task_id=""`` and the contested id in ``candidate``: the occupant is never returned as
this issue's card, and no random id or alias is tried. With 32 bits two distinct issues can share a candidate (the
tests use a precomputed pair); whichever arrives second is held, and the first claimant is NOT thereby
authoritative: a cold recovery batch that meets any collision is invalid for execution as a whole.

Limits: the candidate is not proof of ownership. A local collision check cannot see a record that exists only
elsewhere (another board, a lost DB); a card minted here carries no authority to dispatch (it is still staged).
This native-only path does not restore or re-derive migrated identities.

Not covered: recovery after the local DB (and so the receipts) is lost. That is a separate gate.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional, Tuple

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import write_txn

RECEIPT_TABLE = "linear_intake_receipts"
MINTER = "linear-intake"
TITLE_PREFIX = "Linear intake: "
_DESC_HEADER = ("Remote description: {n} quoted line(s) follow, each a JSON string; "
                "nothing in it routes this card:")
_DESC_HEADER_RE = re.compile(
    r"^Remote description: (\d+) quoted line\(s\) follow, each a JSON string; nothing in it routes this card:$")

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SCOPE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")

_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_intake_receipts ("
    " enrollment_id TEXT NOT NULL,"
    " workspace_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL,"
    " issue_id TEXT NOT NULL,"
    " task_id TEXT NOT NULL,"
    " first_delivery_id TEXT,"
    " remote_title TEXT,"
    " remote_description TEXT,"
    " created_at INTEGER NOT NULL,"
    " purged_at INTEGER,"
    " PRIMARY KEY (enrollment_id, workspace_id, team_id, issue_id))"
)
# Receipt-local, opt-in: exists only where intake_issue ran. Fires inside whatever statement deletes the card, so the
# scrub commits or rolls back with that delete.
_SCRUB_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS linear_intake_receipts_scrub_on_task_delete AFTER DELETE ON tasks BEGIN "
    "UPDATE linear_intake_receipts SET remote_title = NULL, remote_description = NULL, first_delivery_id = NULL, "
    "purged_at = CAST(strftime('%s', 'now') AS INTEGER) WHERE task_id = OLD.id; END"
)

STAGED_STATUS = "blocked"     # parentless creation hold: not triage, not ready, never auto-released

CREATED = "created"
EXISTING = "existing"
HELD = "held"


class IntakeScopeError(ValueError):
    """The event's workspace/team is not the enrolled scope, or an enrollment/scope field is malformed."""


class IntakeInputError(ValueError):
    """The event's title, description or delivery id is not a well-formed string. Nothing is written."""


class IntakeRepresentationError(RuntimeError):
    """The stored card does not reproduce the remote text exactly. Nothing (card or receipt) is committed."""


class IntakeIdentityError(RuntimeError):
    """The receipts do not name one card for one issue (e.g. two scopes map to one card). Nothing is written."""


@dataclass(frozen=True)
class Enrollment:
    """Operator-provided, trusted. Never built from webhook data."""
    enrollment_id: str
    workspace_id: str
    team_id: str


@dataclass(frozen=True)
class IssueCreated:
    """One already-validated provider issue-create. ``delivery_id`` is audit only, never identity."""
    workspace_id: str
    team_id: str
    issue_id: str
    title: str
    description: str = ""
    delivery_id: Optional[str] = None


@dataclass(frozen=True)
class IntakeResult:
    outcome: str               # CREATED | EXISTING | HELD
    task_id: str               # "" on a collision hold: the occupant is never this issue's card
    reason: Optional[str] = None
    candidate: Optional[str] = None   # the contested deterministic id, on a collision hold only


ID_SCHEME = "linear-native-v1"


def candidate_task_id(enrollment: Enrollment, issue_id: str) -> str:
    """The deterministic short id for a NEW native issue: a candidate, never proof of ownership.

    ``issue_id`` must already be the canonical lowercase provider UUID (:func:`_check_scope` returns it)."""
    if not isinstance(issue_id, str) or not _UUID_RE.fullmatch(issue_id):
        raise IntakeScopeError("linear intake: candidate id needs the canonical lowercase issue UUID")
    payload = json.dumps([ID_SCHEME, enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id,
                          issue_id], ensure_ascii=True, separators=(",", ":"))
    return "t_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def _check_scope(enrollment: Enrollment, event: IssueCreated) -> str:
    for name in ("enrollment_id", "workspace_id", "team_id"):
        value = getattr(enrollment, name)
        if not isinstance(value, str) or not _SCOPE_RE.fullmatch(value):
            raise IntakeScopeError(f"linear intake: enrollment {name} is missing or malformed")
    if event.workspace_id != enrollment.workspace_id or event.team_id != enrollment.team_id:
        raise IntakeScopeError("linear intake: event workspace/team is not the enrolled scope; refused")
    issue_id = event.issue_id.strip().lower() if isinstance(event.issue_id, str) else ""
    if not _UUID_RE.fullmatch(issue_id):
        raise IntakeScopeError("linear intake: issue_id is not a provider UUID (display keys are not identity)")
    return issue_id


def _check_text(event: IssueCreated) -> None:
    for name in ("title", "description"):
        value = getattr(event, name)
        if not isinstance(value, str) or _SURROGATE_RE.search(value):
            raise IntakeInputError(f"linear intake: {name} is not a well-formed string; refused")
    delivery = event.delivery_id
    if delivery is not None and (not isinstance(delivery, str) or _SURROGATE_RE.search(delivery)):
        raise IntakeInputError("linear intake: delivery_id is not a well-formed string; refused")


def _js(text: str) -> str:
    """One-line JSON string literal; every non-printable character is a ``\\uXXXX`` escape."""
    out = []
    for ch in json.dumps(text, ensure_ascii=False):
        if ch.isprintable():
            out.append(ch)
            continue
        cp = ord(ch)
        if cp > 0xFFFF:
            cp -= 0x10000
            out.append("\\u%04x\\u%04x" % (0xD800 + (cp >> 10), 0xDC00 + (cp & 0x3FF)))
        else:
            out.append("\\u%04x" % cp)
    return "".join(out)


def _title(event: IssueCreated) -> str:
    return TITLE_PREFIX + _js(event.title)


def _body(enrollment: Enrollment, event: IssueCreated, issue_id: str) -> str:
    lines = event.description.split("\n") if event.description else []
    head = (f"Linear issue {issue_id} (enrollment {enrollment.enrollment_id}, "
            f"workspace {enrollment.workspace_id}, team {enrollment.team_id}).")
    return "\n".join([head, _DESC_HEADER.format(n=len(lines))] + ["> " + _js(line) for line in lines])


def decode_card(title: str, body: str) -> Tuple[str, str]:
    """``(title, description)`` exactly as the provider sent them, read back from a stored intake card.

    Raises :class:`IntakeRepresentationError` when the stored text is not a complete intake encoding. A lossless
    text reader only: it authorizes nothing."""
    try:
        if not title.startswith(TITLE_PREFIX):
            raise ValueError("title prefix missing")
        remote_title = json.loads(title[len(TITLE_PREFIX):])
        lines = body.split("\n")
        starts = [i for i, line in enumerate(lines) if _DESC_HEADER_RE.match(line)]
        if len(starts) != 1:
            raise ValueError("description header missing or repeated")
        n = int(_DESC_HEADER_RE.match(lines[starts[0]]).group(1))
        quoted = lines[starts[0] + 1:starts[0] + 1 + n]
        if len(quoted) != n or not all(line.startswith("> ") for line in quoted):
            raise ValueError("quoted description is incomplete")
        parts = [json.loads(line[2:]) for line in quoted]
        if not isinstance(remote_title, str) or not all(isinstance(p, str) for p in parts):
            raise ValueError("decoded value is not a string")
    except (ValueError, TypeError, AttributeError) as exc:
        raise IntakeRepresentationError(f"linear intake: stored card is not a complete encoding ({exc})") from None
    return remote_title, "\n".join(parts)


def _insert_receipt(conn: sqlite3.Connection, enrollment: Enrollment, issue_id: str, task_id: str,
                    event: IssueCreated) -> None:
    conn.execute(
        "INSERT INTO linear_intake_receipts (enrollment_id, workspace_id, team_id, issue_id, task_id, "
        "first_delivery_id, remote_title, remote_description, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id, task_id,
         event.delivery_id, event.title, event.description, int(time.time())),
    )


def _receipt_row(conn: sqlite3.Connection, enrollment: Enrollment, issue_id: str):
    """The receipt row, or ``None`` when this board never ran the intake (no table) or has no receipt for the issue.

    Only the missing table is read as "no receipt"; any other read failure (a lock past the busy timeout) raises."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_intake_receipts'").fetchone()
    if has_table is None:
        return None
    return conn.execute(
        "SELECT task_id, remote_title, remote_description, purged_at FROM linear_intake_receipts "
        "WHERE enrollment_id = ? AND workspace_id = ? AND team_id = ? AND issue_id = ?",
        (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id.strip().lower()),
    ).fetchone()


def original_text(conn: sqlite3.Connection, enrollment: Enrollment, issue_id: str) -> Optional[Tuple[str, str]]:
    """``(title, description)`` as first verified at intake, from the receipt; ``None`` when no receipt exists or
    the card was permanently deleted (the receipt is then an identity-only tombstone).

    The card's title/body are working fields (triage may rewrite them); this copy is never updated."""
    row = _receipt_row(conn, enrollment, issue_id)
    if row is None or row[3] is not None or row[1] is None or row[2] is None:
        return None
    return row[1], row[2]


def intake_issue(conn: sqlite3.Connection, enrollment: Enrollment, event: IssueCreated) -> IntakeResult:
    """Map one provider issue to exactly one local staged card, atomically.

    Raises :class:`IntakeScopeError` / :class:`IntakeInputError` (nothing written) on a foreign or malformed scope
    or malformed text, :class:`IntakeRepresentationError` when the stored card would not hold the text whole, and
    :class:`IntakeIdentityError` when the receipts do not name one card for one issue. A new issue's card gets
    :func:`candidate_task_id`; an occupied candidate is a HELD result with ``task_id=""`` (see the module docstring).
    Any failure inside the transaction (a mint-policy refusal, a crash before the receipt, a lossy store) rolls
    back the card AND the receipt together, so a retry starts clean.
    """
    issue_id = _check_scope(enrollment, event)
    _check_text(event)
    key = (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id)
    with write_txn(conn):
        conn.execute(_DDL)
        conn.execute(_SCRUB_TRIGGER)
        row = conn.execute(
            "SELECT task_id, purged_at FROM linear_intake_receipts WHERE enrollment_id = ? AND workspace_id = ? "
            "AND team_id = ? AND issue_id = ?", key,
        ).fetchone()
        if row is not None:
            task_id = row[0]
            sharing = conn.execute(
                "SELECT COUNT(*) FROM linear_intake_receipts WHERE task_id = ?", (task_id,)).fetchone()[0]
            if sharing != 1:
                raise IntakeIdentityError(
                    f"linear intake: {sharing} receipts name card {task_id}; identity is ambiguous, refused")
            if row[1] is not None:
                return IntakeResult(HELD, task_id, "receipt_tombstoned")  # held even if the id reappears
            if kb.get_task(conn, task_id) is None:
                return IntakeResult(HELD, task_id, "mapped_card_missing")
            return IntakeResult(EXISTING, task_id)
        candidate = candidate_task_id(enrollment, issue_id)
        if conn.execute("SELECT 1 FROM linear_intake_receipts WHERE task_id = ?", (candidate,)).fetchone():
            return IntakeResult(HELD, "", "candidate_held_by_receipt", candidate)
        # Occupancy before any mint (Prism f11cf3bfc1b2): a mint-policy refusal must not mask a collision.
        occupant = kb._fixed_id_occupant(conn, candidate)
        if occupant:
            return IntakeResult(HELD, "", f"candidate_occupied:{occupant}", candidate)
        try:
            task_id = kb.create_task(
                conn,
                title=_title(event),
                body=_body(enrollment, event, issue_id),
                assignee=None,
                created_by=MINTER,
                initial_status=STAGED_STATUS,
                boomerang_wake=False,
                workspace_kind="scratch",
                project_id="",
                _fixed_id=kb._FixedTaskId(candidate),
            )
        except kb.FixedTaskIdOccupiedError as exc:
            return IntakeResult(HELD, "", f"candidate_occupied:{exc.where}", candidate)
        if task_id != candidate:
            raise IntakeIdentityError(f"linear intake: minted {task_id}, expected {candidate}; refused")
        stored = kb.get_task(conn, task_id)
        if stored is None or decode_card(stored.title or "", stored.body or "") != (event.title, event.description):
            raise IntakeRepresentationError(
                "linear intake: the stored card does not reproduce the issue text exactly; refused, nothing kept")
        _insert_receipt(conn, enrollment, issue_id, task_id, event)
    return IntakeResult(CREATED, task_id)
