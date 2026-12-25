"""A scratch card that asks for files and names no place to keep them is created with a warning (t_0aab7067)."""
from __future__ import annotations

import json

from tests.tools.test_kanban_tools import worker_env  # noqa: F401
from tools import kanban_tools
from hermes_cli.kanban_create_warnings import card_output_warning, card_warnings

_TITLE, _BODY = "Build a showpiece website", "Self-contained static site. Report the path of the site folder."


def test_scratch_cards_only():
    assert "does not say where to keep them" in card_output_warning("scratch", _TITLE, _BODY)
    assert card_output_warning("worktree", _TITLE, _BODY) is None
    assert card_output_warning("scratch", "Fix the bug", None) is None
    assert card_warnings(None) == {}


def test_kanban_create_carries_the_warning_and_creates_the_card(request):
    card = {"board": "default", "title": _TITLE, "assignee": "peer", "parents": [request.getfixturevalue("worker_env")]}
    out = json.loads(kanban_tools._handle_create({**card, "body": _BODY}))
    assert out["ok"] is True and "does not say where to keep them" in out["output_warning"]
    out = json.loads(kanban_tools._handle_create({**card, "title": "Count the open cards"}))
    assert out["ok"] is True and "output_warning" not in out
