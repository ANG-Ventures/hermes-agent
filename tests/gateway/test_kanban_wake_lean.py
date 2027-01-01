"""t_443be00d: a lean card-event helper. Its brief holds the verdict rules; ``wake_child.lean`` turns it on per start."""
from __future__ import annotations

import pytest

from gateway import kanban_boomerang_wake as ah


def _entry(row, **extra):
    return {"delegation_id": "del-20270101-000000-aaaa", "verdict_nonce": "0123456789abcdef", "task_id": "t_1", "row": row,
            "wake_text": "the event", "pr": "o/r#1", "head": "a" * 40, **extra}


@pytest.mark.parametrize("row", sorted(ah.ALLOWED))
def test_the_lean_brief_says_what_each_allowed_action_means_and_sends_nobody_to_a_table(row):
    goal = ah.lean_goal(_entry(row))
    meanings = [line for line in goal.splitlines() if line.startswith("- `") and "`: " in line]
    assert {line.split("`")[1] for line in meanings} == ah.ALLOWED[row]
    assert "disposition table" not in goal and "\u00a7" not in goal and "spec" not in goal.split("quoted from")[0]


@pytest.mark.parametrize("row", sorted(ah.ALLOWED))
def test_the_lean_brief_keeps_every_line_of_the_plain_one_but_the_opening(row):
    plain, lean = ah.build_goal(_entry(row)), ah.lean_goal(_entry(row))
    assert plain.startswith(ah.GOAL) and lean.startswith(ah.LEAN_GOAL)
    head, rest = plain[len(ah.GOAL):].split("allowed actions: ", 1)
    actions, rest = rest.split("\n", 1)
    assert lean.startswith(f"{ah.LEAN_GOAL}{head}allowed actions: {actions}\n") and lean.endswith(rest)


def test_a_running_lean_helper_is_found_by_its_goal(monkeypatch):
    from agent.subagents import registry

    agent = type("Child", (), {"_subagent_id": "sa-1", "session_id": "s-1"})()
    entry = _entry("completed")
    monkeypatch.setitem(registry._active_subagents, "sa-1", {"subagent_id": "sa-1", "agent": agent, "goal": ah.lean_goal(entry)})
    assert ah.find_live_child(entry["delegation_id"])["session_id"] == "s-1"
    assert ah.is_wake_child(agent)
