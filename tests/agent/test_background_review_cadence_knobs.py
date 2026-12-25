"""The two ``auxiliary.background_review`` cadence knobs, read from a real ``config.yaml``.

- ``quiet_seconds``: an automatic review waits until its OWN session has been turn-free that long.
- ``count_machine_turns: false``: a turn no person asked for does not advance the review counters.

Unset, both keep the shipped behavior: spawn at the turn's end, count every turn.
"""

from __future__ import annotations

import os
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import hermes_yaml as yaml
import pytest

from agent import review_idle_queue as riq
from session_rules.display_kinds import INTERNAL_NOTIFICATION_DISPLAY_KIND as MACHINE

_TOOLS = [
    {"type": "function", "function": {"name": name, "description": name,
                                      "parameters": {"type": "object", "properties": {}}}}
    for name in ("noop", "skill_manage", "memory")
]


def _configure(**block) -> None:
    (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(
        yaml.safe_dump({"auxiliary": {"background_review": block}}), encoding="utf-8")


def _reply(text=None, tool=None):
    calls = [SimpleNamespace(id=f"call_{id(object())}", type="function",
                             function=SimpleNamespace(name=tool, arguments="{}"))] if tool else None
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=text, tool_calls=calls),
        finish_reason="tool_calls" if calls else "stop")], model="test/model", usage=None)


@pytest.fixture
def make_agent(monkeypatch):
    """A real AIAgent on a scripted client whose reviews are recorded instead of forked."""
    from run_agent import AIAgent

    replies: list = []
    client = MagicMock()
    client.chat.completions.create.side_effect = lambda **kw: replies.pop(0)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_TOOLS),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=client),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        def build(*, memory=0, skills=0):
            agent = AIAgent(api_key="k", base_url="https://openrouter.ai/api/v1", model="test/model",
                            quiet_mode=True, skip_context_files=True, skip_memory=True)
            agent._cached_system_prompt = "You are helpful."
            agent._memory_store = object()
            agent._memory_nudge_interval, agent._skill_nudge_interval = memory, skills
            agent.spawned = []
            agent._spawn_background_review_now = lambda **kw: agent.spawned.append(kw)
            return agent

        def turn(agent, history, *, kind=None, script=None):
            replies.extend(script or [_reply("ok")])
            return agent.run_conversation("hi", conversation_history=history,
                                          persist_user_display_kind=kind)["messages"]

        build.turn = turn
        yield build


@pytest.fixture
def queue(monkeypatch):
    """A fresh process queue on a hand-moved clock, with no dispatcher thread."""
    q = riq.ReviewIdleQueue()
    q.t = 1000.0
    q._now = lambda: q.t
    q._ensure_thread = lambda: None
    monkeypatch.setattr(riq, "QUEUE", q)

    def pump():
        while (item := q._pop_dispatchable()) is not None:
            q._dispatch(item)

    q.pump = pump
    return q


# ── quiet_seconds ────────────────────────────────────────────────


@pytest.mark.parametrize("block", [{}, {"quiet_seconds": 0}, {"quiet_seconds": -5}, {"quiet_seconds": "soon"}])
def test_without_a_quiet_wait_the_review_spawns_at_turn_end(make_agent, queue, block):
    _configure(**block)
    agent = make_agent(memory=1)
    make_agent.turn(agent, [])
    assert len(agent.spawned) == 1 and queue.pending_count() == 0


def test_a_new_turn_restarts_the_wait_and_the_review_still_runs(make_agent, queue):
    _configure(quiet_seconds=60)
    agent = make_agent(memory=2)
    history = make_agent.turn(agent, make_agent.turn(agent, []))  # the second turn trips the counter
    queue.t += 59
    queue.pump()
    assert agent.spawned == []
    make_agent.turn(agent, history)  # the message that used to cancel it
    queue.t += 59
    queue.pump()
    assert agent.spawned == []
    queue.t += 1
    queue.pump()
    assert [kw["review_memory"] for kw in agent.spawned] == [True]


def test_another_busy_session_does_not_hold_the_review(make_agent, queue):
    _configure(quiet_seconds=60)
    agent, other = make_agent(memory=1), make_agent()
    make_agent.turn(agent, [])
    queue.note_turn_started(other)
    queue.t += 60
    queue.pump()
    assert len(agent.spawned) == 1


def _queued(queue, **task_cfg):
    agent = SimpleNamespace(session_id="s", spawned=[])
    agent._spawn_background_review_now = lambda **kw: agent.spawned.append(kw)
    task_cfg = {"quiet_seconds": 60, **task_cfg}
    queue.enqueue(agent, "s", {"task_cfg": task_cfg, "review_memory": True, "review_skills": False},
                  quiet_s=60.0)
    return agent


def test_an_aged_out_review_never_starts_inside_a_live_turn(queue):
    agent = _queued(queue, defer_max_age_s=300)
    live = queue.note_turn_started(agent)
    queue.t += 301
    queue.pump()
    assert agent.spawned == []
    queue.note_turn_finished(live)
    queue.pump()
    assert len(agent.spawned) == 1


def test_a_session_id_rotated_by_compaction_still_holds_the_review(queue):
    agent = _queued(queue)
    agent.session_id = "s-after-compaction"
    queue.note_turn_started(agent)
    queue.t += 120
    queue.pump()
    assert agent.spawned == []


def test_two_due_reviews_of_one_session_merge_into_one(queue):
    agent = _queued(queue)
    queue.enqueue(agent, "s", {"task_cfg": {}, "review_memory": False, "review_skills": True}, quiet_s=60.0)
    queue.t += 60
    queue.pump()
    assert [(kw["review_memory"], kw["review_skills"]) for kw in agent.spawned] == [(True, True)]


def test_refine_never_waits_for_quiet(make_agent, queue):
    _configure(quiet_seconds=60)
    agent = make_agent()
    agent._spawn_background_review([{"role": "user", "content": "hi"}], review_memory=True, explicit=True)
    assert len(agent.spawned) == 1 and queue.pending_count() == 0


# ── count_machine_turns ──────────────────────────────────────────


@pytest.mark.parametrize("block, machine_counts", [({}, True), ({"count_machine_turns": False}, False)])
def test_machine_turns_advance_the_counters_only_when_counted(make_agent, block, machine_counts):
    _configure(**block)
    agent = make_agent(memory=100, skills=100)
    tool_turn = lambda: [_reply(tool="noop"), _reply("done")]  # two iterations
    history = make_agent.turn(agent, [], script=tool_turn())
    make_agent.turn(agent, history, kind=MACHINE, script=tool_turn())
    assert (agent._turns_since_memory, agent._iters_since_skill) == ((2, 4) if machine_counts else (1, 2))


def test_a_person_turn_after_a_machine_turn_counts_again(make_agent):
    _configure(count_machine_turns=False)
    agent = make_agent(memory=100, skills=100)
    make_agent.turn(agent, make_agent.turn(agent, [], kind=MACHINE))
    assert (agent._turns_since_memory, agent._iters_since_skill) == (1, 1)


@pytest.mark.parametrize("block, since", [({}, 6), ({"count_machine_turns": False}, 3)])
def test_a_rebuilt_agent_restores_the_counter_from_the_turns_that_count(make_agent, block, since):
    _configure(**block)
    agent = make_agent(memory=100)
    history = [row for kind in (None, MACHINE, MACHINE, None, MACHINE) for row in (
        {"role": "user", "content": "x", **({"display_kind": kind} if kind else {})},
        {"role": "assistant", "content": "y"})]
    make_agent.turn(agent, history)
    assert agent._turns_since_memory == since


@pytest.mark.parametrize("counts, expected", [(True, 3), (False, 0)])
def test_provider_side_tool_iterations_follow_the_same_rule(counts, expected):
    from agent.provider_projection import splice_provider_projection

    agent = SimpleNamespace(provider="acp-agent", _iters_since_skill=0, _turn_counts_for_review=counts)
    splice_provider_projection(agent, types.SimpleNamespace(hermes_provider_tool_iterations=3), [])
    assert agent._iters_since_skill == expected


def test_both_knobs_are_declared_with_the_shipped_behavior():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    block = DEFAULT_CONFIG["auxiliary"]["background_review"]
    assert block["quiet_seconds"] == 0 and block["count_machine_turns"] is True
