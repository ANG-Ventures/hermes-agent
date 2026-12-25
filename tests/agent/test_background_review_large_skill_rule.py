"""Both review prompts send new detail to references/ once a SKILL.md is large, right after the
preference order the rule overrides."""

import pytest

from agent.background_review import (
    _COMBINED_REVIEW_PROMPT, _LARGE_SKILL_RULE, _MEMORY_REVIEW_PROMPT, _SKILL_REVIEW_PROMPT)


@pytest.mark.parametrize("prompt", [_SKILL_REVIEW_PROMPT, _COMBINED_REVIEW_PROMPT], ids=["skills", "combined"])
def test_large_skill_rule_follows_the_preference_order(prompt):
    assert prompt.count(_LARGE_SKILL_RULE) == 1
    order, rule, read = (prompt.index(s) for s in ("Preference order", _LARGE_SKILL_RULE, "Read-before-write (ENF"))
    assert order < prompt.index("4. CREATE A NEW") < rule < read


def test_rule_names_the_limit_and_the_field_skill_view_returns():
    assert "over 80,000 bytes" in _LARGE_SKILL_RULE
    assert "`skill_md_bytes`" in _LARGE_SKILL_RULE
    assert _LARGE_SKILL_RULE not in _MEMORY_REVIEW_PROMPT
