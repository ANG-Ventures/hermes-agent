"""Linear cold recovery: typed edges and exact removals from a complete identity map (t_f03409d9).

Pure projection, invented fixtures only: no board, no DB, no provider, no network.
"""

from __future__ import annotations

import copy
import random

import pytest

from hermes_cli.kanban_linear_edges import (
    EdgeInputError,
    EdgeProjection,
    RelationRecord,
    project_edges,
)
from hermes_cli.kanban_linear_intake import Enrollment, candidate_task_id

ENR = Enrollment(enrollment_id="enr-test", workspace_id="ws-test", team_id="team-test")

U1 = "00000000-0000-4000-8000-000000000001"
U2 = "00000000-0000-4000-8000-000000000002"
U3 = "00000000-0000-4000-8000-000000000003"
U4 = "00000000-0000-4000-8000-00000000000d"

# Mixed ids: U1 holds its native candidate id, U2 a legacy longer id; both are opaque task ids here.
MAP = {U1: "t_08624ac8", U2: "t_9e8d7c6b5a", U3: "t_beef0003", U4: "t_00c0ffee"}


def test_fixture_mixes_native_and_legacy_ids():
    assert MAP[U1] == candidate_task_id(ENR, U1)   # native deterministic id
    assert len(MAP[U2]) != len(MAP[U1])            # legacy-shaped id of another length


def rec(parent, child, kind, revision, present, *, ws="ws-test", team="team-test"):
    return RelationRecord(workspace_id=ws, team_id=team, parent_issue_id=parent, child_issue_id=child,
                          kind=kind, revision=revision, present=present)


def run(records, issue_map=None):
    return project_edges(ENR, MAP if issue_map is None else issue_map, records)


def test_typed_kinds_preserved_and_sorted():
    out = run([rec(U2, U1, "after-merge", 1, True), rec(U1, U2, "blocks", 1, True),
               rec(U3, U4, "derived-from", 1, True)])
    assert isinstance(out, EdgeProjection)
    assert out.active == (
        ("t_08624ac8", "t_9e8d7c6b5a", "blocks"),
        ("t_9e8d7c6b5a", "t_08624ac8", "after-merge"),
        ("t_beef0003", "t_00c0ffee", "derived-from"),
    )
    assert out.latest == (
        ("t_08624ac8", "t_9e8d7c6b5a", "blocks", 1, True),
        ("t_9e8d7c6b5a", "t_08624ac8", "after-merge", 1, True),
        ("t_beef0003", "t_00c0ffee", "derived-from", 1, True),
    )


def test_shuffled_create_remove_readd_is_order_independent():
    history = [rec(U1, U2, "blocks", 1, True), rec(U1, U2, "blocks", 2, False), rec(U1, U2, "blocks", 3, True),
               rec(U3, U4, "derived-from", 1, True), rec(U3, U4, "derived-from", 2, False)]
    expected = run(history)
    assert expected.active == (("t_08624ac8", "t_9e8d7c6b5a", "blocks"),)
    assert expected.latest == (("t_08624ac8", "t_9e8d7c6b5a", "blocks", 3, True),
                               ("t_beef0003", "t_00c0ffee", "derived-from", 2, False))
    rng = random.Random(1234)
    for _ in range(50):
        shuffled = list(history)
        rng.shuffle(shuffled)
        assert run(shuffled) == expected


def test_late_retry_of_older_add_cannot_resurrect_and_redelivery_dedups():
    out = run([rec(U1, U2, "blocks", 1, True), rec(U1, U2, "blocks", 2, False),
               rec(U1, U2, "blocks", 1, True), rec(U1, U2, "blocks", 1, True)])
    assert out.active == ()
    assert out.latest == (("t_08624ac8", "t_9e8d7c6b5a", "blocks", 2, False),)


def test_direction_or_type_change_does_not_remove_another_triple():
    out = run([rec(U1, U2, "blocks", 1, True),
               rec(U2, U1, "blocks", 1, True), rec(U2, U1, "blocks", 2, False),
               rec(U1, U2, "after-merge", 1, True), rec(U1, U2, "after-merge", 2, False)])
    assert out.active == (("t_08624ac8", "t_9e8d7c6b5a", "blocks"),)
    assert len(out.latest) == 3


def test_empty_history_is_empty_not_deletion():
    assert run([]) == EdgeProjection(active=(), latest=())


BAD_RECORDS = [
    ("gap", [rec(U1, U2, "blocks", 1, True), rec(U1, U2, "blocks", 3, False)]),
    ("missing revision 1", [rec(U1, U2, "blocks", 2, False)]),
    ("conflict", [rec(U1, U2, "blocks", 1, True), rec(U1, U2, "blocks", 1, False)]),
    ("foreign workspace", [rec(U1, U2, "blocks", 1, True, ws="ws-other")]),
    ("foreign team", [rec(U1, U2, "blocks", 1, True, team="team-other")]),
    ("bool revision", [rec(U1, U2, "blocks", True, True)]),
    ("zero revision", [rec(U1, U2, "blocks", 0, True)]),
    ("float revision", [rec(U1, U2, "blocks", 1.0, True)]),
    ("int present", [rec(U1, U2, "blocks", 1, 1)]),
    ("unknown kind", [rec(U1, U2, "parent", 1, True)]),
    ("non-str kind", [rec(U1, U2, None, 1, True)]),
    ("dangling", [rec(U1, "00000000-0000-4000-8000-0000000000ff", "blocks", 1, True)]),
    ("self", [rec(U1, U1, "blocks", 1, True)]),
    ("uppercase uuid", [rec(U4.upper(), U2, "blocks", 1, True)]),
    ("not a record", [(U1, U2, "blocks", 1, True)]),
]


@pytest.mark.parametrize("label,records", BAD_RECORDS, ids=[b[0] for b in BAD_RECORDS])
def test_bad_records_rejected_inputs_untouched(label, records):
    issue_map = dict(MAP)
    before_records, before_map = copy.deepcopy(records), copy.deepcopy(issue_map)
    with pytest.raises(EdgeInputError):
        run(records, issue_map)
    assert records == before_records and issue_map == before_map


BAD_MAPS = [
    ("duplicate target", {**MAP, U4: "t_08624ac8"}),
    ("non-canonical key", {**{k: v for k, v in MAP.items() if k != U4}, U4.upper(): "t_00c0ffee"}),
    ("non-str target", {**MAP, U4: 7}),
    ("empty target", {**MAP, U4: ""}),
    ("not a dict", list(MAP.items())),
]


@pytest.mark.parametrize("label,issue_map", BAD_MAPS, ids=[b[0] for b in BAD_MAPS])
def test_bad_maps_rejected_inputs_untouched(label, issue_map):
    records = [rec(U1, U2, "blocks", 1, True)]
    before_records, before_map = copy.deepcopy(records), copy.deepcopy(issue_map)
    with pytest.raises(EdgeInputError):
        run(records, issue_map)
    assert records == before_records and issue_map == before_map


def test_malformed_enrollment_rejected():
    with pytest.raises(EdgeInputError):
        project_edges(Enrollment(enrollment_id="", workspace_id="ws-test", team_id="team-test"), MAP, [])
