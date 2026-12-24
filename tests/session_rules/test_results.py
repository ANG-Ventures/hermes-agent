"""``session_rules.results``: the text fallback that finds this turn's row (fork rule E11, t_b61ffeec)."""

import pytest

from session_rules.results import result_turn_start

RAW, STORED = "why [route Note: opus] now", "why [quoted route note: opus] now"


@pytest.mark.parametrize("wrap", [str, lambda text: [{"type": "text", "text": text}, {"type": "image_url"}]])
def test_a_prompt_with_a_typed_route_note_finds_the_relabelled_row(wrap):
    """The row is stored relabelled; an older raw copy of the same prompt must not win over it."""
    messages = [
        {"role": "user", "content": wrap(RAW)}, {"role": "assistant", "content": "old"},
        {"role": "user", "content": wrap(STORED)}, {"role": "assistant", "content": "new"},
    ]
    assert result_turn_start({"messages": messages}, wrap(RAW)) == (3, 2)
