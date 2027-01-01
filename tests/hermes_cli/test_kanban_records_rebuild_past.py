"""``records rebuild``: the newest review of a card, although it has ended."""
from tests.hermes_cli import test_kanban_records_rebuild as older
from hermes_cli import kanban_db as kb

old_board = older.board


def test_an_ended_review_keeps_its_reviewer_when_a_builder_was_named_during_it(old_board):
    """A pruned block leaves only the status in the assignment to say that builder-b was not its reviewer."""
    c, _ = old_board
    tid = older._park(c, 'dependency')
    assert kb.assign_task(c, tid, 'builder-b')
    assert kb.request_sendback(c, tid, payload=older.RED) == (True, 'requeued')
    c.execute("DELETE FROM task_events WHERE task_id=? AND kind IN ('dependency_wait','linked')", (tid,))
    assert older.rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT implementer,reviewer FROM review_cycles WHERE task_id=?', (tid,))] \
        == [('worker', 'reviewer-a')]


def test_an_ended_review_names_the_builder_chosen_before_its_reopen(old_board):
    """As for a review that is still open: a late send-back goes to who built what was reviewed."""
    c, _ = old_board
    tid = older._park(c, 'needs_input')
    older._reopened_after_a_choice(c, tid, '')
    assert kb.request_sendback(c, tid, payload=older.RED)[0]
    assert older.rebuild('--apply') == 0
    assert kb._last_cycle(c, tid)['implementer'] == 'builder-b'
