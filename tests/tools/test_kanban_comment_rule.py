"""The comment rule stays in both places a worker reads before it comments, and no line there asks for an
acknowledgement (t_cf95bcf6)."""
import re

import pytest

from agent.prompt_builder import KANBAN_COMMENT_RULE, KANBAN_GUIDANCE
from tools.kanban_tools_schemas import KANBAN_COMMENT_SCHEMA

TEMPLATES = {"worker brief": KANBAN_GUIDANCE, "kanban_comment": KANBAN_COMMENT_SCHEMA["description"]}
_ASKS_ACK = re.compile(r"\b(?:acknowledge|confirm (?:receipt|that you)|reply (?:ok|ack))\b", re.I)


def asks_for_ack(text: str) -> bool:
    return bool(_ASKS_ACK.search(text.replace(KANBAN_COMMENT_RULE, "")))


@pytest.mark.parametrize("name", TEMPLATES)
def test_template_carries_the_rule_once_and_asks_for_no_ack(name):
    assert TEMPLATES[name].count(KANBAN_COMMENT_RULE) == 1
    assert not asks_for_ack(TEMPLATES[name])


def test_the_check_catches_a_template_that_asks_for_an_ack():
    assert asks_for_ack(KANBAN_COMMENT_RULE + " First comment to acknowledge the card.")
