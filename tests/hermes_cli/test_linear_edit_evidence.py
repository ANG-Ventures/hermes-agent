"""Tests for hermes_cli.linear_edit_evidence. Synthetic values only."""

from __future__ import annotations

import itertools

import pytest

from hermes_cli.linear_edit_evidence import (
    ABSENT,
    MAX_DELIVERIES,
    Conflict,
    Delivery,
    Hold,
    LocalEdit,
    NoOp,
    Observation,
    Rejected,
    Scope,
    WriteOutcome,
    decide,
)

S = Scope("ws-1", "issue-1", "description")
ME = "agent"
ATT = "attempt-2"
OLD_ATT = "attempt-1"
OTHER = "person"
A, B, C, D = "text-A", "text-B", "text-C", "text-D"
APPLIED, NOT_APPLIED, UNKNOWN = (
    WriteOutcome.APPLIED,
    WriteOutcome.NOT_APPLIED,
    WriteOutcome.UNKNOWN,
)


def edit(base=A, proposed=B, scope=S):
    return LocalEdit(scope, base, proposed, ME, ATT)


def obs(v, scope=S):
    return Observation(scope, v)


_LINKED = object()


def dv(did, actor, prior, current, scope=S, has_prior=True, attempt=_LINKED):
    """Deliveries by ME default to this attempt; pass attempt= to override."""
    if attempt is _LINKED:
        attempt = ATT if actor == ME else None
    return Delivery(
        scope, did, actor, has_prior, prior if has_prior else ABSENT, current, attempt
    )


def naive_committed(e, o):
    """The rejected rule: 'field equals our text, so our edit committed cleanly'."""
    return o.value == e.proposed


# --- the lost intermediate edit: local A->B crosses foreign A->C, ours lands C->B

FOREIGN_AC = dv("d-1", OTHER, A, C)
OURS_CB = dv("d-2", ME, C, B)


def test_lost_intermediate_edit_is_a_conflict_preserving_both():
    r = decide(edit(), obs(B), [FOREIGN_AC, OURS_CB], APPLIED)
    assert isinstance(r, Conflict)
    assert r.reason == "local_write_overwrote_foreign_text"
    assert r.local == B and r.remote == (C,)


def test_negative_control_naive_equality_reports_clean_commit():
    # Naive equality calls this a clean commit; the helper does not.
    assert naive_committed(edit(), obs(B)) is True
    assert not isinstance(decide(edit(), obs(B), [FOREIGN_AC, OURS_CB], APPLIED), NoOp)


@pytest.mark.parametrize("outcome", [APPLIED, UNKNOWN])
def test_conflict_is_invariant_under_permutation_and_replay(outcome):
    base_set = [FOREIGN_AC, OURS_CB]
    expected = decide(edit(), obs(B), base_set, outcome)
    assert isinstance(expected, Conflict)
    pool = base_set + [FOREIGN_AC, OURS_CB, OURS_CB]  # replays
    for n in range(2, len(pool) + 1):
        for perm in itertools.permutations(pool, n):
            if {d.delivery_id for d in perm} != {"d-1", "d-2"}:
                continue
            assert decide(edit(), obs(B), list(perm), outcome) == expected


def test_conflict_needs_only_our_delivery_when_the_foreign_one_is_late():
    r = decide(edit(), obs(B), [OURS_CB], APPLIED)
    assert isinstance(r, Conflict) and r.remote == (C,)


def test_late_conflict_evidence_is_never_dropped_after_success():
    # Arrival order: success response, nothing yet; then ours; then a late foreign
    # event; then unrelated later events. Once Conflict, every superset stays Conflict.
    later = [dv("d-3", OTHER, B, D), dv("d-4", None, D, A), dv("d-5", OTHER, A, D)]
    assert isinstance(decide(edit(), obs(B), [], APPLIED), Hold)
    seen = [OURS_CB]
    assert isinstance(decide(edit(), obs(B), seen, APPLIED), Conflict)
    for extra in itertools.chain.from_iterable(
        itertools.combinations([FOREIGN_AC] + later, k) for k in range(1, 5)
    ):
        for o in (A, B, C, D, None):
            r = decide(edit(), obs(o), seen + list(extra), APPLIED)
            assert isinstance(r, Conflict), (o, [d.delivery_id for d in extra])
            assert C in r.remote and r.local == B


def test_delivery_ids_are_identities_not_a_sequence():
    relabeled = [dv("zzz", OTHER, A, C), dv("aaa", ME, C, B)]
    assert decide(edit(), obs(B), relabeled, APPLIED) == decide(
        edit(), obs(B), [FOREIGN_AC, OURS_CB], APPLIED
    )


# --- clean paths


def test_clean_applied_edit_is_noop_not_a_commit():
    r = decide(edit(), obs(B), [dv("d-1", ME, A, B)], APPLIED)
    assert r == NoOp("local_write_replaced_base")


def test_later_attributed_foreign_edit_after_ours_is_noop():
    r = decide(edit(), obs(C), [dv("d-1", ME, A, B), dv("d-2", OTHER, B, C)], APPLIED)
    assert isinstance(r, NoOp)


def test_observed_differs_without_an_attributed_overwrite_holds():
    r = decide(edit(), obs(C), [dv("d-1", ME, A, B)], APPLIED)
    assert r == Hold(("observed_unexplained",), (B, C))


def test_foreign_value_nobody_accounts_for_holds():
    # ours A->B and foreign A->C: an event is missing (who replaced C?) -> hold.
    r = decide(edit(), obs(B), [dv("d-1", ME, A, B), dv("d-2", OTHER, A, C)], APPLIED)
    assert isinstance(r, Hold) and r.reasons == ("foreign_value_unaccounted",)
    assert C in r.candidates and B in r.candidates


# --- missing evidence holds; silence is not completeness


def test_missing_both_events_holds_with_counterexample():
    # Two histories with identical observable inputs: clean A->B, and A->C->B
    # (C lost by our write). Neither delivery arrived. The helper must hold.
    clean = {"observed": B, "delivered": []}
    lossy = {"observed": B, "delivered": []}
    assert clean == lossy
    r = decide(edit(), obs(B), [], APPLIED)
    assert r == Hold(("local_transition_missing",), (B,))
    assert naive_committed(edit(), obs(B))  # naive would have called it done


@pytest.mark.parametrize("o", [A, B, C])
def test_lost_response_holds(o):
    r = decide(edit(), obs(o), [], UNKNOWN)
    assert isinstance(r, Hold) and r.reasons == ("write_outcome_unknown",)
    assert B in r.candidates


def test_lost_response_resolved_by_our_attributed_delivery():
    assert isinstance(decide(edit(), obs(B), [dv("d-1", ME, A, B)], UNKNOWN), NoOp)
    assert isinstance(decide(edit(), obs(B), [dv("d-1", ME, C, B)], UNKNOWN), Conflict)


def test_identical_text_by_other_actor_holds_when_we_also_wrote():
    # Counterexample with the same observables: foreign A->B, foreign B->C (lost
    # event), ours C->B (no event). C was lost, so A->B by the other actor cannot
    # be credited to us.
    r = decide(edit(), obs(B), [dv("d-1", OTHER, A, B)], APPLIED)
    assert r == Hold(("local_transition_missing",), (B,))
    assert naive_committed(edit(), obs(B))


def test_identical_text_by_other_actor_when_ours_not_applied_is_noop():
    r = decide(edit(), obs(B), [dv("d-1", OTHER, A, B)], NOT_APPLIED)
    assert r == NoOp("local_write_not_applied")


def test_prior_body_absent_is_never_inferred_from_current():
    ours_no_prior = dv("d-1", ME, None, B, has_prior=False)
    r = decide(edit(), obs(B), [ours_no_prior], APPLIED)
    assert r == Hold(("local_prior_absent",), (B,))


def test_ambiguous_actor_holds():
    r = decide(edit(), obs(B), [dv("d-1", None, A, B)], APPLIED)
    assert isinstance(r, Hold) and "ambiguous_actor" in r.reasons


def test_proven_conflict_survives_ambiguous_actor():
    r = decide(edit(), obs(B), [OURS_CB, dv("d-9", None, B, A)], APPLIED)
    assert isinstance(r, Conflict) and r.also_unresolved == ("ambiguous_actor",)


# --- attempt attribution: an earlier attempt's late delivery is not ours


def test_earlier_attempt_delivery_does_not_stand_in_for_this_one():
    # Attempt 1 wrote A->B; the field went back to A. Attempt 2 (A->B) crosses
    # foreign A->C and replaces C. Only attempt 1's delivery has arrived.
    old = dv("d-old", ME, A, B, attempt=OLD_ATT)
    r = decide(edit(), obs(B), [old], APPLIED)
    assert r == Hold(("local_transition_missing",), (B,))
    unlinked = dv("d-old", ME, A, B, attempt=None)
    r = decide(edit(), obs(B), [unlinked], APPLIED)
    assert isinstance(r, Hold) and r.reasons == ("local_attempt_unlinked",)
    # Once attempt 2's own delivery arrives, the loss is proven.
    r = decide(edit(), obs(B), [old, dv("d-2", ME, C, B)], APPLIED)
    assert isinstance(r, Conflict) and r.remote == (C,)


def test_unlinked_local_delivery_never_clears():
    for o in (A, B):
        for outcome in (APPLIED, UNKNOWN, NOT_APPLIED):
            r = decide(edit(), obs(o), [dv("d-1", ME, A, B, attempt=None)], outcome)
            assert isinstance(r, Hold) and "local_attempt_unlinked" in r.reasons


# --- not applied: stale base


def test_not_applied_stale_base_is_conflict():
    r = decide(edit(), obs(C), [], NOT_APPLIED)
    assert r == Conflict("stale_base", B, (C,))


def test_not_applied_unchanged_is_noop():
    assert decide(edit(), obs(A), [], NOT_APPLIED) == NoOp("local_write_not_applied")


def test_not_applied_contradicted_by_our_delivery_is_rejected():
    r = decide(edit(), obs(B), [dv("d-1", ME, A, B)], NOT_APPLIED)
    assert r == Rejected(("outcome_contradicts_delivery",))


# --- absent vs null


def test_null_is_a_value_and_differs_from_empty_and_absent():
    assert isinstance(
        decide(edit(base=None), obs(B), [dv("d-1", ME, None, B)], APPLIED), NoOp
    )
    r = decide(edit(base=None), obs(B), [dv("d-1", ME, "", B)], APPLIED)
    assert isinstance(r, Conflict) and r.remote == ("",)
    r = decide(edit(base=""), obs(B), [dv("d-1", ME, None, B)], APPLIED)
    assert isinstance(r, Conflict) and r.remote == (None,)


def test_absent_base_or_observation_holds():
    # Our delivery shows we replaced A, but A may have been the real base: hold,
    # keep A, never claim an overwrite.
    r = decide(edit(base=ABSENT), obs(B), [dv("d-1", ME, A, B)], APPLIED)
    assert r == Hold(("base_unknown",), (A, B))
    assert decide(edit(base=ABSENT), obs(B), [], APPLIED).reasons == ("base_unknown",)
    assert decide(edit(), obs(ABSENT), [dv("d-1", ME, A, B)], APPLIED).reasons == (
        "observed_unknown",
    )
    assert decide(edit(), obs(ABSENT), [], NOT_APPLIED).reasons == ("observed_unknown",)


# --- rejection of invalid evidence


def test_cross_scope_is_rejected():
    other_issue = Scope("ws-1", "issue-2", "description")
    other_field = Scope("ws-1", "issue-1", "title")
    assert decide(
        edit(), obs(B), [dv("d-1", ME, A, B, scope=other_issue)], APPLIED
    ) == Rejected(("cross_scope_delivery",))
    assert decide(edit(), obs(B, scope=other_field), [], APPLIED) == Rejected((
        "cross_scope_observation",
    ))


def test_mismatched_duplicate_rejected_identical_replay_accepted():
    r = decide(edit(), obs(B), [dv("d-1", ME, A, B), dv("d-1", ME, C, B)], APPLIED)
    assert r == Rejected(("mismatched_duplicate",))
    single = decide(edit(), obs(B), [dv("d-1", ME, A, B)], APPLIED)
    assert decide(edit(), obs(B), [dv("d-1", ME, A, B)] * 5, APPLIED) == single


@pytest.mark.parametrize(
    "bad",
    [
        Delivery(S, "d-1", ME, True, ABSENT, B),  # claims prior, carries none
        Delivery(S, "d-1", ME, False, A, B),  # no prior, but carries one
        Delivery(S, "d-1", ME, True, B, B),  # change that changes nothing
        Delivery(S, "d-1", ME, True, A, ABSENT),  # no current value
        Delivery(S, "", ME, True, A, B),  # no id
        Delivery(S, "d-1", "", True, A, B),  # empty actor
        Delivery(S, "d-1", ME, True, 7, B),  # not text/null
        Delivery(S, "d-1", OTHER, True, A, B, ATT),  # foreign actor with our attempt
        Delivery(S, "d-1", ME, True, A, B, ""),  # empty attempt
    ],
)
def test_invalid_delivery_rejected(bad):
    assert decide(edit(), obs(B), [bad], APPLIED) == Rejected(("invalid_delivery",))


def test_invalid_edits_rejected():
    assert (
        "edit_changes_nothing" in decide(edit(proposed=A), obs(A), [], APPLIED).reasons
    )
    assert "invalid_edit" in decide(edit(proposed=ABSENT), obs(A), [], APPLIED).reasons
    assert (
        "invalid_local_actor"
        in decide(LocalEdit(S, A, B, "", ATT), obs(A), [], APPLIED).reasons
    )
    assert (
        "invalid_attempt" in decide(LocalEdit(S, A, B, ME), obs(A), [], APPLIED).reasons
    )


def test_evidence_limit_is_explicit():
    many = [dv(f"d-{i}", OTHER, A, f"v{i}") for i in range(MAX_DELIVERIES + 1)]
    assert decide(edit(), obs(B), many, APPLIED).reasons == ("too_many_deliveries",)


def test_limit_counts_distinct_ids_not_identical_replays():
    # One C->B delivery by our attempt proves the loss; replaying it any number
    # of times must not change the decision.
    one = decide(edit(), obs(B), [OURS_CB], APPLIED)
    assert isinstance(one, Conflict) and one.remote == (C,)
    for n in (MAX_DELIVERIES, MAX_DELIVERIES + 1, 3 * MAX_DELIVERIES):
        assert decide(edit(), obs(B), [OURS_CB] * n, APPLIED) == one
    # A single-pass iterator works too: the input is never copied.
    assert decide(edit(), obs(B), iter([OURS_CB] * 200), APPLIED) == one


def test_mismatched_duplicate_after_many_replays_is_rejected():
    bad = dv("d-2", ME, A, B)  # same id as OURS_CB, different prior
    r = decide(edit(), obs(B), [OURS_CB] * (MAX_DELIVERIES + 1) + [bad], APPLIED)
    assert r == Rejected(("mismatched_duplicate",))


def test_entries_past_the_bound_are_still_validated():
    stray = dv("d-x", OTHER, A, C, scope=Scope("ws-1", "issue-2", "description"))
    r = decide(edit(), obs(B), [OURS_CB] * (MAX_DELIVERIES + 1) + [stray], APPLIED)
    assert r == Rejected(("cross_scope_delivery",))


def test_distinct_overflow_with_replays_and_errors_is_rejected():
    many = [dv(f"d-{i}", OTHER, A, f"v{i}") for i in range(MAX_DELIVERIES)]
    over = dv("d-extra", OTHER, A, D)
    r = decide(edit(), obs(B), many + many + [over, over], APPLIED)
    assert r == Rejected(("too_many_deliveries",))
    stray = dv("d-x", OTHER, A, C, scope=Scope("ws-2", "issue-1", "description"))
    r = decide(edit(), obs(B), many + [over, stray], APPLIED)
    assert r == Rejected(("cross_scope_delivery", "too_many_deliveries"))
    # Exactly the bound of distinct ids is accepted.
    assert not isinstance(decide(edit(), obs(B), many + many, APPLIED), Rejected)


def test_diagnostics_carry_no_payload():
    secret = "SECRET-PAYLOAD-xyz"
    e = edit(base=secret + "0", proposed=secret + "1")
    results = [
        decide(
            e, obs(secret + "1"), [dv("d-1", ME, secret + "2", secret + "1")], APPLIED
        ),
        decide(e, obs(secret + "1"), [], APPLIED),
        decide(e, obs(secret + "3"), [], NOT_APPLIED),
        decide(
            e, obs(secret + "1"), [dv("d-1", ME, secret + "0", secret + "1")], APPLIED
        ),
        decide(e, obs(secret + "1"), [dv("d-1", ME, ABSENT, secret)], APPLIED),
    ]
    kinds = {type(r) for r in results}
    assert kinds == {Conflict, Hold, NoOp, Rejected}
    for r in results:
        assert secret not in repr(r) and secret not in str(r)
    assert secret not in repr(e) and secret not in repr(dv("d-1", ME, secret, B))


# --- bounded exhaustive model check over small histories


# Optional prefix: an earlier local attempt wrote B and someone restored A, so
# the edit's base is A again. Its delivery is linked to the old attempt, or
# carries no attempt link at all.
_PREFIXES = (
    (),
    ((ME, B, OLD_ATT), (OTHER, A, None)),
    ((ME, B, None), (OTHER, A, None)),
)


def _histories():
    """Histories ending at base A, then up to 2 foreign writes and at most one
    write of B by this attempt.

    Yields (writes, local_applied). Each write is (actor, new, attempt). A write
    that does not change the value emits no delivery (Linear sends changed
    fields only).
    """
    values = (A, B, C, D)
    for prefix in _PREFIXES:
        for nf in range(3):
            for fvals in itertools.product(values, repeat=nf):
                fw = [(OTHER, v, None) for v in fvals]
                yield list(prefix) + fw, False
                for pos in range(nf + 1):
                    yield list(prefix) + fw[:pos] + [(ME, B, ATT)] + fw[pos:], True


def _replay(writes):
    cur, ds, local_prior = A, [], None
    for i, (actor, new, attempt) in enumerate(writes):
        if attempt == ATT:
            local_prior = cur
        if new != cur:
            ds.append(dv(f"w{i}", actor, cur, new, attempt=attempt))
        cur = new
    return cur, ds, local_prior


def test_model_check_soundness_and_order_independence():
    counts = {NoOp: 0, Conflict: 0, Hold: 0}
    for writes, applied in _histories():
        final, ds, local_prior = _replay(writes)
        lost = applied and local_prior not in (A, B)
        outcomes = [APPLIED if applied else NOT_APPLIED, UNKNOWN]
        for mask in itertools.product((True, False), repeat=len(ds)):
            got = [d for d, keep in zip(ds, mask) if keep]
            for outcome in outcomes:
                r = decide(edit(), obs(final), got, outcome)
                assert not isinstance(r, Rejected), (writes, mask, outcome, r)
                counts[type(r)] += 1
                if isinstance(r, NoOp):
                    assert not lost, (writes, mask, outcome)
                    if not applied:
                        assert final in (A, B)
                if (
                    isinstance(r, Conflict)
                    and r.reason == "local_write_overwrote_foreign_text"
                ):
                    assert lost and local_prior in r.remote
                if isinstance(r, Conflict) and r.reason == "stale_base":
                    assert final not in (A, B) and final in r.remote
                if lost and any(d.attempt == ATT for d in got):
                    assert isinstance(r, Conflict)
                seen_vals = {final} | {v for d in got for v in (d.prior, d.current)}
                if lost and isinstance(r, Hold) and local_prior in seen_vals:
                    # A lost value the evidence carries is always handed back.
                    assert local_prior in r.candidates
                for perm in itertools.permutations(got):
                    assert decide(edit(), obs(final), list(perm), outcome) == r
    # The helper is not trivially holding everything.
    assert counts[NoOp] > 0 and counts[Conflict] > 0 and counts[Hold] > 0
