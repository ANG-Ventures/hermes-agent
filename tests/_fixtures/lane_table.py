"""The Claude lane table for tests whose temp home has none."""

import json
from pathlib import Path

import pytest

_FROZEN = Path(__file__).parent.parent / "agent" / "fixtures" / "lane_answers.json"


@pytest.fixture
def claude_lane_table():
    """Every home answers ``agent.lane_facts.lane_of`` from the frozen copy of hermes-home's
    lane-names.json. Without a table no Claude name is a lane. Opt a file in with
    ``pytest.mark.usefixtures`` when it only needs the lanes to exist."""
    from agent import lane_facts

    table = json.loads(_FROZEN.read_text(encoding="utf-8"))["table"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lane_facts, "_lane_table", lambda: table)
        yield
