"""Offline decision helper: did one local edit of one Linear issue field lose text?

Two writers edit native Linear issue text: this agent and people in Linear. A
Linear update is a plain replace, so a local edit computed from base A that
lands after someone else wrote C silently throws C away (A -> C, then our
C -> B). Reading the field afterwards and seeing B proves nothing: B is also
what a clean A -> B looks like.

This module decides, for ONE field of ONE issue and ONE outstanding local edit,
from evidence the caller has already authenticated and normalized:

* the edit: exact base value and proposed value, the local actor id, and an
  id for this write attempt;
* a durable, fresh observation of the field's current value;
* webhook deliveries for the field (Linear "update" events: ``updatedFrom``
  carries the previous value of each changed field, ``data`` the current one,
  every delivery has a unique id; see https://linear.app/developers/webhooks);
* the separately known outcome of the local write.

It returns exactly one of four results:

* ``NoOp``     nothing to preserve and no action. It is NOT a commit receipt
               and never authorizes a write.
* ``Conflict`` a foreign value is proven to diverge from the base. Preserve the
               local value and every foreign value it carries.
* ``Hold``     the evidence cannot decide. Carries every value it knows so the
               caller can still preserve them.
* ``Rejected`` the input itself is invalid (cross-scope, mismatched duplicate,
               malformed or over the limit).

Rules the code keeps (each has a test):

* Absent (``ABSENT``) and null (``None``) are different values.
* A delivery without the field in ``updatedFrom`` says nothing about the prior
  value; the prior is never inferred from the current text.
* Delivery ids are identities only, never a sequence. No timestamps are taken.
* Silence is not completeness: a missing delivery holds, it never clears.
* Only a delivery the caller has linked to THIS attempt speaks for our write.
  An earlier attempt by the same actor can write the same text, and its late
  delivery would otherwise stand in for ours. An unlinked delivery by the local
  actor holds.
* An unknown base holds: a delivery shows what our write replaced, not whether
  that differed from a base nobody recorded.
* The decision is a function of the delivery SET, so order, replay and late
  arrival cannot change it; proven conflict evidence is never dropped.
* Diagnostics are fixed reason codes; no result repr contains field text.

What it cannot do: prove that Linear delivered every event, or resolve a write
whose outcome is unknown and left no delivery. Those cases hold.

No I/O, no persistence, no runtime wiring.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Sequence, Tuple, Union

__all__ = [
    "ABSENT",
    "MAX_DELIVERIES",
    "Conflict",
    "Delivery",
    "Hold",
    "LocalEdit",
    "NoOp",
    "Observation",
    "Rejected",
    "Scope",
    "WriteOutcome",
    "decide",
]

# Explicit bound on DISTINCT delivery ids: one field of one issue with one
# outstanding edit never needs more. Identical replays do not count, so replay
# cannot change the decision. Over the bound the input is rejected, not truncated.
MAX_DELIVERIES = 64


class _Absent:
    """The value is not known (not read / not carried). Distinct from null."""

    _instance: Optional["_Absent"] = None

    def __new__(cls) -> "_Absent":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ABSENT"

    def __bool__(self) -> bool:
        return False


ABSENT = _Absent()

# A field value: text, null (Linear null, e.g. a cleared description), or ABSENT.
Value = Union[str, None, _Absent]


class WriteOutcome(Enum):
    APPLIED = "applied"  # the provider answered success
    NOT_APPLIED = "not_applied"  # known not applied (refused, or never sent)
    UNKNOWN = "unknown"  # lost response / timeout


@dataclass(frozen=True)
class Scope:
    """One field of one issue in one workspace."""

    workspace: str
    issue: str
    field: str


@dataclass(frozen=True)
class LocalEdit:
    scope: Scope
    base: Value = field(repr=False)
    proposed: Value = field(repr=False)
    local_actor: str = ""
    attempt: str = ""


@dataclass(frozen=True)
class Observation:
    """Durable fresh read of the field. ``value`` ABSENT means not read."""

    scope: Scope
    value: Value = field(repr=False)


@dataclass(frozen=True)
class Delivery:
    """One verified webhook update delivery, reduced to this field.

    ``has_prior`` is whether ``updatedFrom`` carried the field. When it did,
    ``prior`` is that previous value (may be null); when it did not, ``prior``
    must be ABSENT. ``current`` is the value in ``data``. ``actor`` is the
    attributable actor id, or None when it cannot be attributed. ``attempt``
    is the local write attempt the caller has verifiably tied this delivery to,
    or None when it has no such link (always None for foreign actors).
    """

    scope: Scope
    delivery_id: str
    actor: Optional[str]
    has_prior: bool
    prior: Value = field(repr=False)
    current: Value = field(repr=False)
    attempt: Optional[str] = None


@dataclass(frozen=True)
class NoOp:
    reason: str


@dataclass(frozen=True)
class Conflict:
    reason: str
    local: Value = field(repr=False)
    remote: Tuple[Value, ...] = field(repr=False)
    also_unresolved: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Hold:
    reasons: Tuple[str, ...]
    candidates: Tuple[Value, ...] = field(repr=False, default=())


@dataclass(frozen=True)
class Rejected:
    reasons: Tuple[str, ...]


Result = Union[NoOp, Conflict, Hold, Rejected]


def _is_value(v: object) -> bool:
    return v is ABSENT or v is None or isinstance(v, str)


def _sort_key(v: Value) -> Tuple[int, str]:
    return (0, "") if v is None else (1, v)  # type: ignore[return-value]


def _values(vals) -> Tuple[Value, ...]:
    return tuple(sorted({v for v in vals if v is not ABSENT}, key=_sort_key))


def _validate(
    edit, observed, deliveries, outcome
) -> Tuple[Tuple[str, ...], Tuple[Delivery, ...]]:
    errs = set()  # fixed reason codes only, so bounded
    if not isinstance(edit, LocalEdit) or not isinstance(edit.scope, Scope):
        return ("invalid_edit",), ()
    if not isinstance(outcome, WriteOutcome):
        errs.add("invalid_outcome")
    if (
        not (_is_value(edit.base) and _is_value(edit.proposed))
        or edit.proposed is ABSENT
    ):
        errs.add("invalid_edit")
    elif edit.base == edit.proposed:
        errs.add("edit_changes_nothing")
    if not isinstance(edit.local_actor, str) or not edit.local_actor:
        errs.add("invalid_local_actor")
    if not isinstance(edit.attempt, str) or not edit.attempt:
        errs.add("invalid_attempt")
    if not isinstance(observed, Observation) or not _is_value(observed.value):
        errs.add("invalid_observation")
    elif observed.scope != edit.scope:
        errs.add("cross_scope_observation")
    # One pass over the raw input, never copied. Every entry is validated (scope,
    # shape, mismatched duplicate) even past the bound; storage holds at most
    # MAX_DELIVERIES distinct deliveries.
    by_id = {}
    for d in deliveries:
        if (
            not isinstance(d, Delivery)
            or not isinstance(d.delivery_id, str)
            or not d.delivery_id
        ):
            errs.add("invalid_delivery")
            continue
        if d.scope != edit.scope:
            errs.add("cross_scope_delivery")
            continue
        if d.actor is not None and (not isinstance(d.actor, str) or not d.actor):
            errs.add("invalid_delivery")
            continue
        if d.attempt is not None and (
            not isinstance(d.attempt, str)
            or not d.attempt
            or d.actor != edit.local_actor
        ):
            errs.add("invalid_delivery")
            continue
        if not (_is_value(d.prior) and _is_value(d.current)) or d.current is ABSENT:
            errs.add("invalid_delivery")
            continue
        if d.has_prior is True:
            if d.prior is ABSENT or d.prior == d.current:
                errs.add("invalid_delivery")
                continue
        elif d.has_prior is False:
            if d.prior is not ABSENT:
                errs.add("invalid_delivery")
                continue
        else:
            errs.add("invalid_delivery")
            continue
        seen = by_id.get(d.delivery_id)
        if seen is None:
            if len(by_id) >= MAX_DELIVERIES:
                # Distinct overflow: reject. A later copy of an id not stored
                # here cannot be compared, but the input is rejected anyway.
                errs.add("too_many_deliveries")
                continue
            by_id[d.delivery_id] = d
        elif seen != d:
            errs.add("mismatched_duplicate")
    # Errors in a deterministic order; identical replays are already dropped.
    if errs:
        return tuple(sorted(errs)), ()
    return (), tuple(by_id.values())


def decide(
    edit: LocalEdit,
    observed: Observation,
    deliveries: Sequence[Delivery],
    outcome: WriteOutcome,
) -> Result:
    """Decide the outcome of one local edit. Pure; order of ``deliveries`` is irrelevant."""
    errs, ds = _validate(edit, observed, deliveries, outcome)
    if errs:
        return Rejected(errs)

    base, proposed, me = edit.base, edit.proposed, edit.local_actor
    obs = observed.value
    full = [d for d in ds if d.has_prior]
    partial = [d for d in ds if not d.has_prior]

    def this_attempt(d: Delivery) -> bool:
        return d.actor == me and d.attempt == edit.attempt

    ambiguous = [d for d in ds if d.actor is None]
    unlinked = [d for d in ds if d.actor == me and d.attempt is None]
    local = [d for d in full if this_attempt(d)]
    # Attributable transitions by anyone else, including our own earlier attempts.
    foreign = [
        d
        for d in full
        if d.actor is not None and not this_attempt(d) and d not in unlinked
    ]

    # Every value known to have existed, for preservation.
    known = [obs, proposed]
    for d in ds:
        known += [d.prior, d.current]
    foreign_known = _values(v for v in known if v != base and v != proposed)
    candidates = _values(v for v in known if v != base)

    # Our write landing as an attributable transition whose prior was neither the
    # base nor our own text: it overwrote foreign text. Proven, so it wins over
    # any other ambiguity and is never dropped by later evidence.
    ours = [d for d in local if d.current == proposed]
    if outcome is WriteOutcome.NOT_APPLIED and (
        ours or any(this_attempt(d) and d.current == proposed for d in partial)
    ):
        return Rejected(("outcome_contradicts_delivery",))
    # With the base unknown, a prior other than our text is not proof of loss.
    overwritten = [d for d in ours if d.prior != base and base is not ABSENT]
    if overwritten:
        holds = []
        if ambiguous:
            holds.append("ambiguous_actor")
        if unlinked:
            holds.append("local_attempt_unlinked")
        return Conflict(
            "local_write_overwrote_foreign_text",
            proposed,
            foreign_known,
            tuple(holds),
        )

    holds = []
    if base is ABSENT:
        holds.append("base_unknown")
    if obs is ABSENT:
        holds.append("observed_unknown")
    if ambiguous:
        holds.append("ambiguous_actor")
    if unlinked:
        holds.append("local_attempt_unlinked")
    if any(d.current not in (base, proposed) for d in local):
        holds.append("unexplained_local_transition")
    if holds:
        return Hold(tuple(holds), candidates)

    if outcome is WriteOutcome.NOT_APPLIED:
        if obs == base or obs == proposed:
            return NoOp("local_write_not_applied")
        # The field moved under the edit: replacing it now would drop that text.
        return Conflict("stale_base", proposed, foreign_known)

    # APPLIED or UNKNOWN: only our own attributable delivery can say what we replaced.
    if not ours:
        if any(this_attempt(d) and d.current == proposed for d in partial):
            return Hold(("local_prior_absent",), candidates)
        if outcome is WriteOutcome.UNKNOWN:
            return Hold(("write_outcome_unknown",), candidates)
        return Hold(("local_transition_missing",), candidates)

    # Our write replaced exactly the base. Every other foreign value must be
    # accounted for by an attributable foreign overwrite, else something is
    # missing and we cannot tell who replaced it.
    replaced_by_foreign = {d.prior for d in foreign}
    for v in foreign_known:
        if v != obs and v not in replaced_by_foreign:
            return Hold(("foreign_value_unaccounted",), candidates)
    if obs != proposed and proposed not in replaced_by_foreign:
        return Hold(("observed_unexplained",), candidates)
    return NoOp("local_write_replaced_base")
