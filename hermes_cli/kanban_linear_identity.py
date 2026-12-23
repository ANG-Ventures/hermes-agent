"""Linear cold recovery: one card-id plan for native and migrated issues, resolved together (t_7d8a0353).

PURE and OFFLINE. Nothing calls it yet. It reads no database, no user metadata, no display names and no network,
and it writes nothing. A caller hands it the trusted :class:`~hermes_cli.kanban_linear_intake.Enrollment`, a
batch of scoped issue identities whose origin the caller has ALREADY classified (``native`` or ``migrated``), and
the migration bindings the caller has ALREADY verified independently (same scope + issue UUID -> exact legacy
task id). It is not a verifier: a binding is taken as given, and its truth is the caller's burden.

The result is a deterministic plan, issue UUID -> task id, sorted by issue UUID. It is NOT permission to execute:
staging, minting or promotion are separate gates.

- native: the id is exactly :func:`~hermes_cli.kanban_linear_intake.candidate_task_id`.
- migrated: the id is exactly its one binding's legacy id. There is no fallback to the candidate.

The whole batch is refused (:class:`IdentityPlanError`, no partial plan) on: a malformed enrollment, a foreign
scope (issue or binding), a non-canonical issue UUID (uppercase, whitespace, display key), a malformed legacy task
id, an origin that is not exactly ``native``/``migrated``, a duplicate issue, a missing / extra / duplicate
binding, or ANY task id shared by two issues (native vs native, native vs migrated, migrated vs migrated). The
first claimant of a shared id is not authoritative, so the outcome does not depend on batch order.

Limits: a legacy id must be ``t_`` + 8 lowercase hex (the shape every current minter produces); an older id of
another shape is refused, not accommodated. :func:`recoverable_task_id` is that rule, and the outbound side asks it
before anything of a card is sent (``kanban_linear_out.CARD_ID``). The plan cannot see ids used outside the batch
(another board, the local DB): checking a planned id against a board is the staging step's job.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Tuple

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_intake as li

NATIVE = "native"
MIGRATED = "migrated"
_ORIGINS = (NATIVE, MIGRATED)


class IdentityPlanError(ValueError):
    """The batch does not resolve to one distinct card id per issue. No plan is returned."""


@dataclass(frozen=True)
class ScopedIssue:
    """One issue identity in a scope, with an origin the caller classified."""
    enrollment_id: str
    workspace_id: str
    team_id: str
    issue_id: str
    origin: str


@dataclass(frozen=True)
class MigrationBinding:
    """An independently verified link from a migrated issue to the exact legacy task id it already had."""
    enrollment_id: str
    workspace_id: str
    team_id: str
    issue_id: str
    task_id: str


@dataclass(frozen=True)
class PlanEntry:
    issue_id: str
    origin: str
    task_id: str


@dataclass(frozen=True)
class IdentityPlan:
    """Issue UUID -> task id, sorted by issue UUID. A plan, not an authorization."""
    enrollment: li.Enrollment
    entries: Tuple[PlanEntry, ...]

    def mapping(self) -> Dict[str, str]:
        return {e.issue_id: e.task_id for e in self.entries}


def recoverable_task_id(task_id: Any) -> bool:
    """THE card id rule: only such an id can be bound to a migrated issue, so only such a card may be sent."""
    return isinstance(task_id, str) and kb._FIXED_TASK_ID_RE.fullmatch(task_id) is not None


def _check_enrollment(enrollment: Any) -> None:
    if not isinstance(enrollment, li.Enrollment):
        raise IdentityPlanError("linear identity: enrollment must be an Enrollment")
    for name in ("enrollment_id", "workspace_id", "team_id"):
        value = getattr(enrollment, name)
        if not isinstance(value, str) or not li._SCOPE_RE.fullmatch(value):
            raise IdentityPlanError(f"linear identity: enrollment {name} is missing or malformed")


def _check_scoped(enrollment: li.Enrollment, item: Any, kind: str) -> str:
    if (item.enrollment_id, item.workspace_id, item.team_id) != \
            (enrollment.enrollment_id, enrollment.workspace_id, enrollment.team_id):
        raise IdentityPlanError(f"linear identity: {kind} is outside the enrolled scope; batch refused")
    issue_id = item.issue_id
    if not isinstance(issue_id, str) or not li._UUID_RE.fullmatch(issue_id):
        raise IdentityPlanError(f"linear identity: {kind} issue id is not a canonical lowercase UUID; batch refused")
    return issue_id


def plan_identities(enrollment: li.Enrollment, issues: Iterable[ScopedIssue],
                    bindings: Iterable[MigrationBinding]) -> IdentityPlan:
    """Resolve every issue in the batch to one distinct task id, or raise :class:`IdentityPlanError`."""
    _check_enrollment(enrollment)
    issues, bindings = tuple(issues), tuple(bindings)    # read once; caller's objects are never changed

    origin_of: Dict[str, str] = {}
    for item in issues:
        if not isinstance(item, ScopedIssue):
            raise IdentityPlanError("linear identity: every issue must be a ScopedIssue")
        issue_id = _check_scoped(enrollment, item, "issue")
        if not isinstance(item.origin, str) or item.origin not in _ORIGINS:
            raise IdentityPlanError(f"linear identity: unknown origin {item.origin!r}; batch refused")
        if issue_id in origin_of:
            raise IdentityPlanError(f"linear identity: duplicate issue {issue_id}; batch refused")
        origin_of[issue_id] = item.origin

    legacy_of: Dict[str, str] = {}
    for item in bindings:
        if not isinstance(item, MigrationBinding):
            raise IdentityPlanError("linear identity: every binding must be a MigrationBinding")
        issue_id = _check_scoped(enrollment, item, "binding")
        if not recoverable_task_id(item.task_id):
            raise IdentityPlanError("linear identity: binding task id is not t_ + 8 lowercase hex; batch refused")
        if issue_id in legacy_of:
            raise IdentityPlanError(f"linear identity: duplicate binding for {issue_id}; batch refused")
        if origin_of.get(issue_id) != MIGRATED:
            raise IdentityPlanError(f"linear identity: extra binding for {issue_id} (not a migrated issue in the "
                                    "batch); batch refused")
        legacy_of[issue_id] = item.task_id

    entries = []
    owner: Dict[str, str] = {}
    for issue_id in sorted(origin_of):
        origin = origin_of[issue_id]
        if origin == MIGRATED:
            if issue_id not in legacy_of:
                raise IdentityPlanError(f"linear identity: missing binding for migrated issue {issue_id}; "
                                        "batch refused")
            task_id = legacy_of[issue_id]
        else:
            task_id = li.candidate_task_id(enrollment, issue_id)
        if task_id in owner:
            raise IdentityPlanError(f"linear identity: shared task id {task_id} ({owner[task_id]} and {issue_id}); "
                                    "batch refused")
        owner[task_id] = issue_id
        entries.append(PlanEntry(issue_id, origin, task_id))
    return IdentityPlan(enrollment, tuple(entries))
