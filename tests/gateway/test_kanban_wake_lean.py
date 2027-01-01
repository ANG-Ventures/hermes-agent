"""t_443be00d: a lean card-event helper. Its brief holds the verdict rules; ``wake_child.lean`` turns it on per start."""
from __future__ import annotations

import json

import pytest

from agent.subagents.card_event import LEAN
from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_child_route as wcr
from tests.gateway.test_kanban_boomerang_wake_dispatch import _card, _claimed_entry, _worker_close, env  # noqa: F401  (env is a fixture)
from tests.gateway.test_kanban_wake_child_hook_pass import _delegate, _run_entry
from tests.gateway.test_kanban_wake_child_route import _registry  # noqa: F401  (autouse fixture)


def _entry(row, **extra):
    return {"delegation_id": "del-20270101-000000-aaaa", "verdict_nonce": "0123456789abcdef", "task_id": "t_1", "row": row,
            "wake_text": "the event", "pr": "o/r#1", "head": "a" * 40, **extra}


@pytest.mark.parametrize("row", sorted(ah.ALLOWED))
def test_the_lean_brief_says_what_each_allowed_action_means_and_sends_nobody_to_a_table(row):
    goal = ah.lean_goal(_entry(row))
    meanings = [line for line in goal.splitlines() if line.startswith("- `") and "`: " in line]
    assert {line.split("`")[1] for line in meanings} == ah.ALLOWED[row]
    assert "disposition table" not in goal and "\u00a7" not in goal and "spec" not in goal.split("quoted from")[0]


def test_the_rules_every_row_gets_do_not_take_back_what_one_row_is_told():
    """One row's helper has to post comments; only a blocked card's retry needs a measured prerequisite; a
    stopped landing job's line goes back with empty evidence, or the approve gate refuses the PR's next landing."""
    answered = ah.lean_goal(_entry("own_repo_review_all_keys_answered"))
    assert "Post the prism-verdict lines" in answered and "Post the ones the steps below ask for" in answered
    crash, blocked = (ah.lean_goal(_entry(row)) for row in ("crash_first_occurrence", "blocked_assess"))
    assert "prerequisite" not in crash.split("quoted from")[0] and "proves the prerequisite is now satisfied" in blocked
    stopped = ah.lean_goal(_entry("mechanical_wake"))
    [rule] = [line for line in stopped.splitlines() if line.startswith("- `evidence`")]
    assert rule.endswith("unless a step below asks for an empty list.")
    assert '`"evidence": []`' in stopped.split(rule)[1]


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


def _starts(env, mode, *, wake_child, result=None):  # health: allow F811 -- pytest fixture
    """``[(goal, lean mark)]`` of every child one claimed wake starts, and the claim's entry."""
    seen = []

    def delegate(kw):
        seen.append((kw["goal"], LEAN.get()))
        return result(kw) if result else json.dumps({"results": [{"status": "completed", "summary": "no verdict"}]})

    _delegate(env["monkeypatch"], delegate)
    env["monkeypatch"].setattr(wcr, "_delegation_cfg", lambda: {"boomerang": {"wake_child": wake_child}})
    tid = _card(env, body="plain")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    _run_entry(env, entry, mode=mode)
    return seen, entry


def test_the_key_decides_at_each_start_and_only_a_plain_true_turns_it_on(env):  # health: allow F811 -- pytest fixture
    for value, lean in ((True, True), (False, False), ("true", False), (None, False), (True, True)):
        [(goal, mark)], entry = _starts(env, ah.MODE_FRESH, wake_child={"lean": value})
        assert mark is lean
        assert goal == (ah.lean_goal(entry) if lean else ah.build_goal(entry))


def test_a_copy_of_the_chat_is_the_same_with_the_key_on(env):  # health: allow F811 -- pytest fixture
    [(goal, mark)], entry = _starts(env, "fork", wake_child={"lean": True})
    assert (goal, mark) == (ah.build_goal(entry), False)


def test_a_lean_helper_whose_model_fails_hands_the_plain_brief_to_the_copy(env):  # health: allow F811 -- pytest fixture
    """The rerun on the chat's own model is a fork, which must keep the chat's request."""
    failed = lambda kw: json.dumps({"error": "lane down"} if kw.get("provider")
                                   else {"results": [{"status": "completed", "summary": "no verdict"}]})
    seen, entry = _starts(env, "fork", wake_child={"lean": True, "model": "opus"}, result=failed)
    assert seen == [(ah.lean_goal(entry), True), (ah.build_goal(entry), False)]


def test_what_follows_the_plain_brief_stays_and_the_row_rules_come_once():
    entry = _entry("completed", event_id=7)
    token = ah._WAKE_ENTRY.set(entry)
    facts = f"\n\n{ah.wake_facts.HEADING}\nthe card"
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(wcr, "_delegation_cfg", lambda: {"boomerang": {"wake_child": {"lean": True}}})
            lean = ah._lean_brief(ah.build_goal(entry) + facts, ah.MODE_FRESH)
    finally:
        ah._WAKE_ENTRY.reset(token)
    assert lean == ah.lean_goal(entry, row_quotes=False) + facts and "quoted from the skill files" not in lean
