"""Linear cold recovery: one identity plan over native and migrated issues together (t_7d8a0353).

Pure function, invented fixtures only: no board, no network, no Linear data. The colliding native pair is the one
precomputed in ``test_kanban_linear_intake_stable_id.py`` (both hash to ``t_35a1a75a`` under the SYN scope).
"""

from __future__ import annotations

import copy
import random

import pytest

from hermes_cli import kanban_linear_identity as lid
from hermes_cli import kanban_linear_intake as li

SYN = li.Enrollment(enrollment_id="sandbox-ui-proof", workspace_id="synthetic", team_id="KAN")
COLLIDE_1 = "00000000-0000-4000-8000-00000000e34a"
COLLIDE_2 = "00000000-0000-4000-8000-00000001fda6"
COLLIDE_ID = "t_35a1a75a"

NATIVE_A = "0f1e2d3c-4b5a-4968-8776-655443322110"
NATIVE_B = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
MIGR_C = "2b3c4d5e-6f70-4a8b-9cad-1e2f3a4b5c6d"
MIGR_D = "3c4d5e6f-7081-4b9c-8dbe-2f3a4b5c6d7e"
LEGACY_C = "t_0badc0de"     # random-era id, unrelated to any candidate
LEGACY_D = "t_feedface"


def _iss(issue_id, origin, enr=SYN):
    return lid.ScopedIssue(enrollment_id=enr.enrollment_id, workspace_id=enr.workspace_id, team_id=enr.team_id,
                           issue_id=issue_id, origin=origin)


def _bind(issue_id, task_id, enr=SYN):
    return lid.MigrationBinding(enrollment_id=enr.enrollment_id, workspace_id=enr.workspace_id,
                                team_id=enr.team_id, issue_id=issue_id, task_id=task_id)


def _mixed():
    issues = [_iss(NATIVE_A, lid.NATIVE), _iss(MIGR_C, lid.MIGRATED), _iss(NATIVE_B, lid.NATIVE),
              _iss(MIGR_D, lid.MIGRATED)]
    bindings = [_bind(MIGR_C, LEGACY_C), _bind(MIGR_D, LEGACY_D)]
    return issues, bindings


def _refused(issues, bindings, enr=SYN, match=None):
    with pytest.raises(lid.IdentityPlanError, match=match):
        lid.plan_identities(enr, issues, bindings)


# ---------------------------------------------------------------------------
# Valid batches
# ---------------------------------------------------------------------------

def test_mixed_batch_maps_native_to_candidate_and_migrated_to_exact_legacy_id():
    issues, bindings = _mixed()
    plan = lid.plan_identities(SYN, issues, bindings)
    assert plan.mapping() == {
        NATIVE_A: li.candidate_task_id(SYN, NATIVE_A),
        NATIVE_B: li.candidate_task_id(SYN, NATIVE_B),
        MIGR_C: LEGACY_C,
        MIGR_D: LEGACY_D,
    }
    assert [e.issue_id for e in plan.entries] == sorted([NATIVE_A, NATIVE_B, MIGR_C, MIGR_D])
    assert {e.issue_id: e.origin for e in plan.entries}[MIGR_C] == lid.MIGRATED


@pytest.mark.parametrize("seed", range(8))
def test_shuffled_mixed_batch_produces_the_identical_plan(seed):
    issues, bindings = _mixed()
    want = lid.plan_identities(SYN, issues, bindings)
    rng = random.Random(seed)
    issues2, bindings2 = list(issues), list(bindings)
    rng.shuffle(issues2)
    rng.shuffle(bindings2)
    got = lid.plan_identities(SYN, tuple(issues2), iter(bindings2))
    assert got == want and got.entries == want.entries
    assert got.mapping()[MIGR_C] == LEGACY_C     # old id preserved, never re-derived


def test_migrated_issue_never_falls_back_to_its_candidate():
    with pytest.raises(lid.IdentityPlanError, match="missing binding"):
        lid.plan_identities(SYN, [_iss(MIGR_C, lid.MIGRATED)], [])


def test_inputs_are_not_mutated():
    issues, bindings = _mixed()
    before = (copy.deepcopy(issues), copy.deepcopy(bindings))
    lid.plan_identities(SYN, issues, bindings)
    assert (issues, bindings) == before
    bad = issues + [_iss(COLLIDE_1, lid.NATIVE)]
    snapshot = copy.deepcopy(bad)
    with pytest.raises(lid.IdentityPlanError):
        lid.plan_identities(SYN, bad, bindings + [_bind(COLLIDE_1, "t_00000001")])
    assert bad == snapshot


# ---------------------------------------------------------------------------
# Shared task ids: the whole batch is refused, in either order
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("first,second", [(COLLIDE_1, COLLIDE_2), (COLLIDE_2, COLLIDE_1)])
def test_native_native_candidate_collision_refused_in_either_order(first, second):
    assert li.candidate_task_id(SYN, first) == li.candidate_task_id(SYN, second) == COLLIDE_ID
    issues = [_iss(NATIVE_A, lid.NATIVE), _iss(first, lid.NATIVE), _iss(second, lid.NATIVE)]
    _refused(issues, [], match="shared task id")


@pytest.mark.parametrize("native_first", [True, False])
def test_legacy_id_equal_to_a_native_candidate_refused_in_either_order(native_first):
    native = _iss(NATIVE_A, lid.NATIVE)
    migrated = _iss(MIGR_C, lid.MIGRATED)
    issues = [native, migrated] if native_first else [migrated, native]
    _refused(issues, [_bind(MIGR_C, li.candidate_task_id(SYN, NATIVE_A))], match="shared task id")


def test_two_migrated_issues_bound_to_one_legacy_id_refused():
    issues = [_iss(MIGR_C, lid.MIGRATED), _iss(MIGR_D, lid.MIGRATED)]
    _refused(issues, [_bind(MIGR_C, LEGACY_C), _bind(MIGR_D, LEGACY_C)], match="shared task id")


# ---------------------------------------------------------------------------
# Malformed, foreign, missing, extra, duplicate
# ---------------------------------------------------------------------------

OTHER = li.Enrollment(enrollment_id="sandbox-ui-proof", workspace_id="synthetic", team_id="OTHER")


@pytest.mark.parametrize("issues,bindings", [
    ([_iss(NATIVE_A, "native", enr=OTHER)], []),
    ([_iss(MIGR_C, "migrated")], [_bind(MIGR_C, LEGACY_C, enr=OTHER)]),
    ([_iss(NATIVE_A, "native", enr=li.Enrollment("enr-x", "synthetic", "KAN"))], []),
])
def test_foreign_scope_refused(issues, bindings):
    _refused(issues, bindings, match="scope")


@pytest.mark.parametrize("bad_issue", [NATIVE_A.upper(), " " + NATIVE_A, "KAN-123", "", None])
def test_malformed_issue_id_refused(bad_issue):
    _refused([_iss(NATIVE_B, lid.NATIVE), _iss(bad_issue, lid.NATIVE)], [], match="issue")


@pytest.mark.parametrize("bad_task", ["t_0BADC0DE", "t_0badc0d", "t_0badc0de0", "0badc0de", "", None])
def test_malformed_legacy_task_id_refused(bad_task):
    _refused([_iss(MIGR_C, lid.MIGRATED)], [_bind(MIGR_C, bad_task)], match="task id")


@pytest.mark.parametrize("origin", ["", "Native", "imported", None, 1])
def test_unknown_origin_refused(origin):
    _refused([_iss(NATIVE_A, origin)], [], match="origin")


def test_extra_binding_for_native_issue_refused():
    _refused([_iss(NATIVE_A, lid.NATIVE)], [_bind(NATIVE_A, LEGACY_C)], match="extra binding")


def test_extra_binding_for_issue_not_in_batch_refused():
    _refused([_iss(MIGR_C, lid.MIGRATED)], [_bind(MIGR_C, LEGACY_C), _bind(MIGR_D, LEGACY_D)],
             match="extra binding")


def test_duplicate_binding_refused_even_when_identical():
    _refused([_iss(MIGR_C, lid.MIGRATED)], [_bind(MIGR_C, LEGACY_C), _bind(MIGR_C, LEGACY_C)],
             match="duplicate binding")


@pytest.mark.parametrize("origins", [(lid.NATIVE, lid.NATIVE), (lid.NATIVE, lid.MIGRATED)])
def test_duplicate_issue_refused(origins):
    _refused([_iss(MIGR_C, origins[0]), _iss(MIGR_C, origins[1])], [_bind(MIGR_C, LEGACY_C)],
             match="duplicate issue")


def test_wrong_element_types_refused():
    _refused([{"issue_id": NATIVE_A, "origin": "native"}], [], match="ScopedIssue")
    _refused([_iss(MIGR_C, lid.MIGRATED)], [(MIGR_C, LEGACY_C)], match="MigrationBinding")


def test_malformed_enrollment_refused():
    bad = li.Enrollment(enrollment_id="", workspace_id="synthetic", team_id="KAN")
    _refused([_iss(NATIVE_A, lid.NATIVE, enr=bad)], [], enr=bad, match="enrollment")
