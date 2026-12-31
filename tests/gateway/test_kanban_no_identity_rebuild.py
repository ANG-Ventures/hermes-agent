"""Wake delivery must not depend on the existence of the old file mirror."""
from gateway import kanban_boomerang_wake as bw, kanban_wake_queue as queue
from tests.gateway.test_kanban_boomerang_rows import entry
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401


def test_outcomes_without_mirror(request):
    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    for event in (1, 2):
        claim = entry(board, event)
        assert state.claim(claim["key"], claim)
    state.update_claim(claim["key"], state="terminal", outcome="approve")
    state.path.unlink(missing_ok=True)
    assert queue.claim_outcomes(None, board.tid, [1, 2, 3]) == {1: None, 2: "approve"}


def test_budgets_survive_without_mirror(request):
    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    first = dict(entry(board), row="blocked_assess")
    assert state.claim(first["key"], first)
    assert state.bump_retry(board.tid) == 1
    state.path.unlink(missing_ok=True)
    restarted = bw.BoomerangWakeState()
    second = dict(entry(board, 2), row="blocked_assess")
    assert restarted.claim(second["key"], second)
    assert (restarted.retries(board.tid), second["blocked_budget_exhausted"]) == (1, True)

