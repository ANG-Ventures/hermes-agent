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
ruling-citation checks) still applies to it. Promotion out of the hold is :func:`_promote_in_txn` only (t_4cc00b6b):
a compare-and-set to ``triage`` inside the caller's intake transaction (or :func:`promote_staged`'s own), valid only
while the evidence bound to the receipt at intake (creator, provider revision, exact stored text digest, routing
columns, last event id; ``linear_intake_admission``) still matches the card exactly.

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
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional, Tuple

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


# --- t_b4f6da79 (Ace Q6 A): the provider-verified human and the one-mint grant --------------------------------------
_SEAL = object()   # module-private: only this module's own constructors below hold it


class VerifiedHuman:
    """Provider evidence, read in ONE delivery, that issue ``issue_id``'s creator is Linear user ``user_id`` and a
    person (``User.app`` exactly False, ``User.active`` exactly True). Built only by :func:`_provider_human`, which
    the transport's issue parse calls; an id string, a label or a dict is never one."""
    __slots__ = ("user_id", "issue_id", "_seal")

    def __init__(self, user_id: str, issue_id: str, seal: object) -> None:
        self.user_id, self.issue_id, self._seal = user_id, issue_id, seal


def _provider_human(user_id: object, issue_id: object, app: object, active: object) -> Optional[VerifiedHuman]:
    """The transport's parse of an issue node's ``creator { id app active }``: exact JSON booleans, never truthiness."""
    if (isinstance(user_id, str) and user_id and isinstance(issue_id, str) and issue_id
            and app is False and active is True):
        return VerifiedHuman(user_id, issue_id.strip().lower(), _SEAL)
    return None


def verified_human(human: object, issue_id: str) -> Optional[str]:
    """The user id a sealed :class:`VerifiedHuman` proves for ``issue_id``, else None."""
    if type(human) is VerifiedHuman and human._seal is _SEAL and human.issue_id == issue_id.strip().lower():
        return human.user_id
    return None


# Set only while linear-sync previews mutations on its own disposable copy.
_preview_pair = ContextVar("linear_intake_preview_pair", default=None)


class _NativeGrant:
    """One native intake mint's moratorium pass: bound to its receipt key, candidate id and verified creator. Built
    only inside :func:`intake_issue`'s write transaction and consumed once by ``create_task`` (:func:`_grant_scope`)."""
    __slots__ = ("key", "candidate", "creator", "_seal", "used", "connection")

    def __init__(self, key: tuple, candidate: str, creator: str, seal: object, connection=None) -> None:
        self.connection = connection
        self.key, self.candidate, self.creator, self._seal, self.used = key, candidate, creator, seal, False


def _grant_scope(conn: sqlite3.Connection, grant: object, *, created_by: str, fixed_id: str, assignee: object,
                 initial_status: str, parents: tuple) -> Optional[dict]:
    """Called by ``create_task`` on a moratorium refusal: the scope to record when ``grant`` is this module's sealed,
    unused grant for exactly this mint (MINTER, the candidate id derived from its key, staged, unassigned,
    parentless, inside a write transaction), else None (the refusal stands)."""
    if type(grant) is not _NativeGrant or grant._seal is not _SEAL or grant.used or not conn.in_transaction:
        return None
    if grant.connection is not conn:
        return None
    from hermes_cli import kanban_backend_setting as settings, kanban_linear_out as out
    pair = _preview_pair.get()
    if pair and pair[0] is conn:
        # First preview: only the scratch copy has been enrolled. Verify the
        # real source file against the board that owns that capture.
        from hermes_cli import kanban_db_capture as cap
        capture = cap.enrollment(conn)
        board = pair[2]
        config = settings.linear_enrollment(board, strict=True)
        if (not config or not capture or config["namespace"] != capture.namespace
                or not out._same_file(pair[1], out._board_file(board))):
            return None
        bound = board, config, capture
    else:
        bound = out.linear_settings(conn)
    if not bound:
        return None
    _, config, capture = bound
    key = grant.key
    if (key[:3] != (capture.enrollment_id, config["workspace_id"], config["team_id"])
            or config.get(settings.MORATORIUM_INTAKE_KEY) != grant.creator):
        return None
    if (created_by != MINTER or assignee is not None or initial_status != STAGED_STATUS or parents
            or fixed_id != grant.candidate
            or candidate_task_id(Enrollment(key[0], key[1], key[2]), key[3]) != grant.candidate):
        return None
    grant.used = True
    return {"enrollment_id": key[0], "workspace_id": key[1], "team_id": key[2], "issue_id": key[3],
            "creator": grant.creator}


def intake_issue(conn: sqlite3.Connection, enrollment: Enrollment, event: IssueCreated, *,
                 evidence: Optional["Evidence"] = None, admitted: Optional[frozenset] = None,
                 hold_reason: Optional[str] = None,
                 bind: Optional[Callable[[sqlite3.Connection, str], None]] = None,
                 human: Optional["VerifiedHuman"] = None, pinned: Optional[str] = None) -> IntakeResult:
    """Map one provider issue to exactly one local staged card, atomically.

    Raises :class:`IntakeScopeError` / :class:`IntakeInputError` (nothing written) on a foreign or malformed scope
    or malformed text, :class:`IntakeRepresentationError` when the stored card would not hold the text whole, and
    :class:`IntakeIdentityError` when the receipts do not name one card for one issue. A new issue's card gets
    :func:`candidate_task_id`; an occupied candidate is a HELD result with ``task_id=""`` (see the module docstring).
    Any failure inside the transaction (a mint-policy refusal, a crash before the receipt, a lossy store) rolls
    back the card AND the receipt together, so a retry starts clean.

    Native intake on an enrolled board (t_4cc00b6b), all in the SAME transaction as the receipt and only for a NEW
    card (an EXISTING or HELD result changes nothing): ``hold_reason`` records why the card stays staged as a
    ``blocked`` event (its visible block reason); ``bind(conn, task_id)`` writes the caller's own mapping rows
    (raising rolls back the card and the receipt too); ``evidence`` binds the staged record (see :class:`Evidence`)
    to the receipt; then, when ``evidence.creator`` is in ``admitted`` (the board owner's list, never remote data),
    the card is promoted to ``triage`` by :func:`_promote_in_txn`, which validates that bound evidence. The card is
    always minted staged first; promotion is never a raw ready flip.

    ``human`` / ``pinned`` (t_b4f6da79): ``human`` is the sealed :class:`VerifiedHuman` the transport built from this
    delivery's provider read; ``pinned`` the board's ``moratorium_intake`` creator. Only when the seal holds, the
    human is ``pinned``, ``evidence.creator`` and in ``admitted``, names this issue, and there is no ``hold_reason``,
    this mint carries a single-use :class:`_NativeGrant` that ``create_task`` checks against this exact staged,
    unassigned, parentless candidate before it passes a moratorium refusing :data:`MINTER` (``moratorium_scoped``
    on the card, same transaction). A string, a dict or an unsealed object is ignored.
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
        who = verified_human(human, issue_id)
        grant = (_NativeGrant(key, candidate, who, _SEAL, conn)
                 if (who is not None and who == pinned and not hold_reason and evidence is not None
                     and evidence.creator == who and who in (admitted or ())) else None)
        try:
            task_id = kb.create_task(
                conn,
                title=_title(event),
                body=_body(enrollment, event, issue_id),
                assignee=None,
                created_by=MINTER,
                no_worker=grant is not None,  # scoped human intake waits for explicit operator routing
                initial_status=STAGED_STATUS,
                boomerang_wake=False,
                workspace_kind="scratch",
                project_id="",
                _fixed_id=kb._FixedTaskId(candidate),
                _native_intake_grant=grant,
            )
        except kb.FixedTaskIdOccupiedError as exc:
            return IntakeResult(HELD, "", f"candidate_occupied:{exc.where}", candidate)
        finally:
            if grant is not None:
                grant.connection = None  # revoke even if create_task did not need the exception
        if task_id != candidate:
            raise IntakeIdentityError(f"linear intake: minted {task_id}, expected {candidate}; refused")
        stored = kb.get_task(conn, task_id)
        if stored is None or decode_card(stored.title or "", stored.body or "") != (event.title, event.description):
            raise IntakeRepresentationError(
                "linear intake: the stored card does not reproduce the issue text exactly; refused, nothing kept")
        _insert_receipt(conn, enrollment, issue_id, task_id, event)
        if hold_reason:   # the visible block reason; the creation hold's source stays sticky
            kb._append_event(conn, task_id, "blocked", {"reason": hold_reason, "source": "linear_admission"})
        if bind is not None:
            bind(conn, task_id)
        if evidence is not None:
            _bind_evidence(conn, key, task_id, evidence)   # after every write of the mint: the exact staged record
            if evidence.creator is not None and evidence.creator in (admitted or ()):
                why = _promote_in_txn(conn, key, admitted, evidence.revision)
                if why is not None:   # never expected on a fresh mint: the card stays staged, saying why
                    kb._append_event(conn, task_id, "blocked",
                                     {"reason": f"linear intake: promotion held: {why}", "source": "linear_admission"})
    return IntakeResult(CREATED, task_id)


# --- t_4cc00b6b: bound evidence and validated promotion (the boundary t_a548a74f measured) --------------------------
ADMISSION_TABLE = "linear_intake_admission"
_ADMISSION_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_intake_admission (enrollment_id TEXT NOT NULL, workspace_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL, issue_id TEXT NOT NULL, task_id TEXT NOT NULL, creator TEXT, revision TEXT NOT NULL,"
    " text_digest TEXT NOT NULL, routing TEXT NOT NULL, last_event_id INTEGER NOT NULL, promoted_at INTEGER,"
    " PRIMARY KEY (enrollment_id, workspace_id, team_id, issue_id))"
)
# Every column that routes or places a card: any change since the staged record was bound holds the promotion.
ROUTING_FIELDS = ("assignee", "priority", "skills", "model_override", "provider_override", "reasoning_effort",
                  "workspace_kind", "workspace_path", "workspace_of", "project_id", "tenant", "session_id",
                  "boomerang_wake", "block_kind", "goal_mode", "goal_max_turns", "max_runtime_seconds",
                  "max_retries", "brain", "pin_sub_reason", "no_worker", "completion_contract", "asap")
PROMOTED_EVENT = "linear_intake_promoted"


@dataclass(frozen=True)
class Evidence:
    """What admitted the staged record, bound to its receipt: the issue's creator (Linear user id, None = unknown)
    and the provider revision (``updatedAt``) whose text the card holds. Creator alone is not authority for the
    current text: a later promotion must see this same revision."""
    creator: Optional[str]
    revision: str


def _digest(task) -> str:
    """sha256 over the exact stored (title, body), system decorations (an ``origin:`` line) included."""
    return hashlib.sha256(json.dumps([task.title, task.body], ensure_ascii=False).encode("utf-8")).hexdigest()


def _routing(task) -> str:
    return json.dumps({f: getattr(task, f, None) for f in ROUTING_FIELDS}, sort_keys=True, default=str)


def _last_event(conn: sqlite3.Connection, task_id: str) -> int:
    return max((int(e.id) for e in kb.list_events(conn, task_id)), default=0)


def valid_revision(revision: object) -> bool:
    if not isinstance(revision, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", revision):
        return False
    try:
        datetime.fromisoformat(revision[:-1] + "+00:00")
    except ValueError:
        return False
    return True


def _bind_evidence(conn: sqlite3.Connection, key: tuple, task_id: str, evidence: Evidence) -> None:
    if not valid_revision(evidence.revision):
        raise IntakeInputError("linear intake: evidence revision is missing or malformed; refused")
    task = kb.get_task(conn, task_id)
    conn.execute(_ADMISSION_DDL)
    conn.execute(
        "INSERT INTO linear_intake_admission (enrollment_id, workspace_id, team_id, issue_id, task_id, creator,"
        " revision, text_digest, routing, last_event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (*key, task_id, evidence.creator, evidence.revision, _digest(task), _routing(task),
         _last_event(conn, task_id)))


def _promote_in_txn(conn: sqlite3.Connection, key: tuple, admitted: Optional[frozenset],
                    revision: Optional[str]) -> Optional[str]:
    """Inside the caller's write transaction: validate the whole staged record against the evidence bound at intake
    and, only if every check holds, move it ``blocked`` -> ``triage`` by compare-and-set. None = promoted (or
    already promoted); else the hold reason, nothing written. Checks: the receipt is live and names this card, the
    bound creator is admitted NOW, the delivered revision is the bound one, the card is still the staged,
    unassigned, parentless record (exact text digest, every routing column, no event since)."""
    row = conn.execute(
        "SELECT task_id, creator, revision, text_digest, routing, last_event_id, promoted_at FROM"
        " linear_intake_admission WHERE enrollment_id = ? AND workspace_id = ? AND team_id = ? AND issue_id = ?",
        key).fetchone() if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_intake_admission'").fetchone() else None
    if row is None:
        return "evidence_missing"
    task_id, creator, bound_rev, digest, routing, last_event, promoted_at = row
    receipt = conn.execute(
        "SELECT task_id, purged_at FROM linear_intake_receipts WHERE enrollment_id = ? AND workspace_id = ? AND"
        " team_id = ? AND issue_id = ?", key).fetchone()
    if receipt is None or receipt[0] != task_id or receipt[1] is not None:
        return "receipt_not_live"
    task = kb.get_task(conn, task_id)
    if task is None:
        return "card_missing"
    if promoted_at is not None:
        return None if task.status != STAGED_STATUS else "promotion_undone"
    if creator is None or creator not in (admitted or ()):
        return "creator_not_admitted"
    if revision != bound_rev:
        return "revision_changed"
    if task.status != STAGED_STATUS:
        return f"not_staged:{task.status}"
    if _digest(task) != digest:
        return "text_changed"
    if _routing(task) != routing:
        return "routing_changed"
    if kb.parent_ids(conn, task_id):
        return "parent_linked"
    if _last_event(conn, task_id) != last_event:
        return "events_since_staged"
    cur = conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ? AND status = 'blocked' AND assignee IS NULL",
                       (task_id,))
    if cur.rowcount != 1:
        return "cas_lost"
    kb._append_event(conn, task_id, PROMOTED_EVENT, {"creator": creator, "revision": bound_rev})
    conn.execute("UPDATE linear_intake_admission SET promoted_at = ? WHERE enrollment_id = ? AND workspace_id = ?"
                 " AND team_id = ? AND issue_id = ?", (int(time.time()), *key))
    return None


def promote_staged(conn: sqlite3.Connection, enrollment: Enrollment, issue_id: str, *,
                   admitted: Optional[frozenset], revision: Optional[str]) -> Optional[str]:
    """:func:`_promote_in_txn` in its own outermost write transaction (a staged card delivered again after its
    intake). None = promoted or already promoted; else the hold reason."""
    key = (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id.strip().lower())
    with write_txn(conn):
        return _promote_in_txn(conn, key, admitted, revision)


def admission(conn: sqlite3.Connection, enrollment: Enrollment, issue_id: str) -> Optional[dict]:
    """The bound evidence row of an issue (read only), or None."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_intake_admission'"
                        ).fetchone():
        return None
    row = conn.execute(
        "SELECT task_id, creator, revision, promoted_at FROM linear_intake_admission WHERE enrollment_id = ? AND"
        " workspace_id = ? AND team_id = ? AND issue_id = ?",
        (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id, issue_id.strip().lower())).fetchone()
    return None if row is None else dict(zip(("task_id", "creator", "revision", "promoted_at"), row))
