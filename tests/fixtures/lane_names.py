"""The ``lane_names`` fixture, for the suites whose lane names must mean something."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import lane_facts

_ANSWERS = Path(__file__).parents[1] / "agent" / "fixtures" / "lane_answers.json"


@pytest.fixture
def lane_names(monkeypatch):
    """The trimmed lane-names.json of tests/agent/fixtures, whatever HERMES_HOME is: hermes-home owns the
    file, so a test home has none and ``lane_of`` would name no lane."""
    table = json.loads(_ANSWERS.read_text(encoding="utf-8"))["table"]
    monkeypatch.setattr(lane_facts, "_lane_table", lambda: table)
    monkeypatch.setattr(lane_facts, "_homes", {})
    monkeypatch.setattr(lane_facts, "_seats", None)
    monkeypatch.setattr(lane_facts, "_seats_stamp", None)
