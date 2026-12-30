"""Part 3 of the pre-push lint walk: what it proves is in tests/scripts/prepush_walk.py."""

from tests.scripts.prepush_walk import per_push, walk  # noqa: F401  (walk is the fixture)

PART = 3


@per_push
def test_a_push_that_adds_no_finding_is_not_refused(push, walk):  # noqa: F811
    walk.judge(push)
