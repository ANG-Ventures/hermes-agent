"""The marks that say which rows of a transcript belong to a turn of a shared chat, over compactions and merges."""

import copy

import pytest
from hypothesis import given, strategies as st

from session_rules.shared_turns import (
    each_shared_row_marked, mark_rewritten, mark_shared, open_turn, private_rows, shared_mark, without_shared_turns)
from session_rules.turns import record_absorbed_message
from tests.agent.test_micro_compaction import _compressor


def _transcript(turns):
    """One user row, a tool call and its result, and a reply per turn; a turn is whether it is shared."""
    rows = [{"role": "system", "content": "prompt"}]
    for n, shared in enumerate(turns):
        kind = "shared" if shared else "private"
        opener = {"role": "user", "content": f"{kind} ask {n}"}
        open_turn(rows, opener, shared)
        rows += [opener, {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{n}", "function": {"name": kind}}]},
                 {"role": "tool", "tool_call_id": f"c{n}", "content": f"{kind} result {n}"},
                 {"role": "user", "content": f"{kind} nudge {n}"}, {"role": "assistant", "content": f"{kind} reply {n}"}]
    return rows


@given(st.lists(st.booleans(), max_size=6))
def test_exactly_the_shared_turns_are_left_out(turns):
    rows = _transcript(turns)
    kept = without_shared_turns(rows)
    assert kept == [row for row in rows if "shared" not in repr({**row, "display_metadata": None})]
    assert (kept is rows) is (not any(turns))
    if not any(turns):
        assert all(shared_mark(row) is None for row in rows)   # a chat of one person: rows as they always were
    assert without_shared_turns(each_shared_row_marked(rows)[::-1][:-1]) is not None


@given(st.lists(st.booleans(), min_size=1, max_size=6), st.data())
def test_a_compaction_never_makes_a_shared_row_private(turns, data):
    """Any rows may be gone, the marked ones too, and a summary of the gone ones stands somewhere between the rest."""
    rows = _transcript(turns)
    kept = data.draw(st.lists(st.sampled_from(range(1, len(rows))), unique=True).map(sorted))
    after = [rows[0], *(copy.deepcopy(rows[n]) for n in kept)]
    after.insert(data.draw(st.integers(1, len(after))), {"role": "user", "content": "a summary of it all"})
    mark_rewritten(after, private_rows(rows))
    handed = [row["content"] for row in without_shared_turns(after)]
    private = [rows[n]["content"] for n in kept if "shared" not in repr({**rows[n], "display_metadata": None})]
    assert handed == (["prompt", *private] if any(turns) else [row["content"] for row in after])


def test_words_that_were_said_in_both_kinds_of_turn_count_as_shared():
    rows = _transcript([False, True])
    rows[1]["content"] = rows[6]["content"] = "ok"
    after = copy.deepcopy(rows[1:2])
    mark_rewritten(after, private_rows(rows))
    assert without_shared_turns(after) == []


@pytest.mark.parametrize("first, second", [(False, True), (True, False)])
def test_two_messages_folded_into_one_row_are_shared_when_one_is(first, second):
    one, two = {"role": "user", "content": "a"}, {"role": "user", "content": "b"}
    for row, shared in ((one, first), (two, second)):
        if shared:
            mark_shared(row)
    record_absorbed_message(one, two)
    assert shared_mark(one) is True


def test_a_micro_compaction_keeps_the_marks():
    compressor = _compressor(summary="SUMMARY of shared words")
    rows = _transcript([False, True, False, False, False])
    for _pass in range(3):
        rows = compressor._micro_compact(rows)
    text = repr([row["content"] for row in without_shared_turns(rows)])
    assert any("SUMMARY" in str(row["content"]) for row in rows)
    assert "shared" not in text and "private reply 4" in text


