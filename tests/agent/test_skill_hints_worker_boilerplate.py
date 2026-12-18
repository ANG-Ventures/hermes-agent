"""The kanban worker boilerplate prompt gets no skill hint (t_548efff2).

Every dispatched worker's first user message is ``work kanban task t_<id>``. Ranked as a
query it matched the same kanban skills on every card, so 1532 of 1535 hint turns on
daedalus-opus carried one constant triple that said nothing about the card. The card text
is not in hand at hint time (the worker reads it with kanban_show later), so the
boilerplate gets no hint. Any other message is ranked exactly as before.
"""

from types import SimpleNamespace

import pytest

import tools.skill_search as ss
from agent.turn_context import _merge_skill_hints
from tests.tools.test_skill_search import (  # noqa: F401  (fixture)
    _ORCHARD_Q, _orchard, _set_config, _use_home, _write_skill, home)


def _corpus(home):
    _orchard(home)
    root = home / "skills"
    _write_skill(root, "kanban", "kanban-task-worker", "Work a kanban task as a worker",
                 body="How a worker works a kanban task: show the task, work it, complete the task.")
    _write_skill(root, "kanban", "kanban-board-sweep", "Sweep the kanban board for stale task cards",
                 body="Audit every kanban task on the board.")
    ss.rank_skills("warm")


def _agent(platform=None):
    return SimpleNamespace(valid_tool_names={"skills_list", "skill_view"}, platform=platform,
                           session_id="s1")


def _hint(text, platform=None):
    msgs = [{"role": "user", "content": text}]
    return _merge_skill_hints(_agent(platform), msgs, 0, text, "")


@pytest.mark.parametrize("text", [
    "work kanban task t_548efff2",
    "work kanban task t_66695b94",
    "  work kanban task t_0123abcd\n",
])
def test_worker_boilerplate_gets_no_hint(home, text):
    _corpus(home)
    _set_config(home, suggestions=True)
    assert _hint(text) == ""
    assert ss.build_skill_hints(text) == ("", [])


def test_kanban_message_with_real_content_still_hinted(home):
    """Only the exact boilerplate is skipped: a person asking about kanban work is ranked."""
    _corpus(home)
    _set_config(home, suggestions=True)
    hint = _hint("work kanban task t_548efff2 and sweep the kanban board for stale task cards")
    assert ss.HINT_HEADER in hint and "- kanban-board-sweep:" in hint


@pytest.mark.parametrize("platform", [None, "cli", "discord", "api_server"])
def test_normal_message_unchanged(home, platform):
    _corpus(home)
    _set_config(home, suggestions=True)
    hint = _hint(_ORCHARD_Q, platform)
    assert ss.HINT_HEADER in hint and "- orchard-ledger:" in hint


def test_suggestions_off_unchanged(home):
    _corpus(home)
    _set_config(home, suggestions=False)
    agent = _agent()
    for text in ("work kanban task t_548efff2", _ORCHARD_Q):
        msgs = [{"role": "user", "content": text}]
        assert _merge_skill_hints(agent, msgs, 0, text, "ctx") == "ctx"
    assert getattr(agent, "_skill_hint_usage", None) is None
