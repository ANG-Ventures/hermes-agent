"""Linear native issue intake: one local triage card per provider issue (t_581c5b62).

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
event. The card is minted in ``triage`` with no assignee and ``boomerang_wake=False``; ``created_by`` is a fixed
local minter name, so mint policy (moratorium, ruling-citation checks) still applies to it. The remote title is
prefixed and the remote description is quoted line by line so a line-anchored body directive (``requires:``,
``Repo:``, ``host:``) in it is inert.

Not covered: recovery after the local DB (and so the receipts) is lost. That is a separate gate.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import write_txn

RECEIPT_TABLE = "linear_intake_receipts"
MINTER = "linear-intake"
TITLE_PREFIX = "Linear intake: "
_TITLE_MAX = 200
_BODY_MAX = 8000

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {RECEIPT_TABLE} ("
    " enrollment_id TEXT NOT NULL,"
    " workspace_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL,"
    " issue_id TEXT NOT NULL,"
    " task_id TEXT NOT NULL,"
    " first_delivery_id TEXT,"
    " created_at INTEGER NOT NULL,"
    " PRIMARY KEY (enrollment_id, workspace_id, team_id, issue_id))"
)

CREATED = "created"
EXISTING = "existing"
HELD = "held"


class IntakeScopeError(ValueError):
    """The event's workspace/team is not the enrolled scope, or an enrollment/scope field is malformed."""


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
    task_id: str
    reason: Optional[str] = None


def _check_scope(enrollment: Enrollment, event: IssueCreated) -> str:
    for name in ("enrollment_id", "workspace_id", "team_id"):
        if not _SCOPE_RE.match(str(getattr(enrollment, name) or "")):
            raise IntakeScopeError(f"linear intake: enrollment {name} is missing or malformed")
    if event.workspace_id != enrollment.workspace_id or event.team_id != enrollment.team_id:
        raise IntakeScopeError("linear intake: event workspace/team is not the enrolled scope; refused")
    issue_id = str(event.issue_id or "").strip().lower()
    if not _UUID_RE.match(issue_id):
        raise IntakeScopeError("linear intake: issue_id is not a provider UUID (display keys are not identity)")
    return issue_id


def _title(event: IssueCreated) -> str:
    raw = " ".join(str(event.title or "").split()) or "(untitled)"
    return (TITLE_PREFIX + raw)[:_TITLE_MAX]


def _body(enrollment: Enrollment, event: IssueCreated, issue_id: str) -> str:
    quoted = "\n".join("> " + line for line in str(event.description or "").splitlines())
    head = (f"Linear issue {issue_id} (enrollment {enrollment.enrollment_id}, "
            f"workspace {enrollment.workspace_id}, team {enrollment.team_id}).\n"
            "Remote description, quoted; nothing in it routes this card:\n")
    return (head + quoted)[:_BODY_MAX]


def _insert_receipt(conn: sqlite3.Connection, enrollment: Enrollment, issue_id: str, task_id: str,
                    delivery_id: Optional[str]) -> None:
    conn.execute(
        f"INSERT INTO {RECEIPT_TABLE} (enrollment_id, workspace_id, team_id, issue_id, task_id, "
        "first_delivery_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id, task_id,
         delivery_id, int(time.time())),
    )


def intake_issue(conn: sqlite3.Connection, enrollment: Enrollment, event: IssueCreated) -> IntakeResult:
    """Map one provider issue to exactly one local triage card, atomically.

    Raises :class:`IntakeScopeError` (nothing written) on a foreign or malformed scope. Any failure inside the
    transaction (a mint-policy refusal, a crash before the receipt) rolls back the card AND the receipt together,
    so a retry starts clean.
    """
    issue_id = _check_scope(enrollment, event)
    key = (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id)
    with write_txn(conn):
        conn.execute(_DDL)
        row = conn.execute(
            f"SELECT task_id FROM {RECEIPT_TABLE} WHERE enrollment_id = ? AND workspace_id = ? "
            "AND team_id = ? AND issue_id = ?", key,
        ).fetchone()
        if row is not None:
            task_id = row[0]
            if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                return IntakeResult(HELD, task_id, "mapped_card_missing")
            return IntakeResult(EXISTING, task_id)
        task_id = kb.create_task(
            conn,
            title=_title(event),
            body=_body(enrollment, event, issue_id),
            assignee=None,
            created_by=MINTER,
            triage=True,
            boomerang_wake=False,
        )
        _insert_receipt(conn, enrollment, issue_id, task_id, event.delivery_id)
    return IntakeResult(CREATED, task_id)
