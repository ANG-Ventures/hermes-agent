"""Fork canary: the lines of card events a helper finished ride on the chat's next turn, once (t_c9994094).

A turn of its own and a queued follow-up each have their own call in upstream-owned code, so a merge can drop one and
leave the other green.

RED: drop ``kanban_wake_carry.peek`` from ``run_turn_prepare`` (opening) or from ``run_turn`` (follow-up).
"""

import pytest

from gateway import kanban_wake_carry as carry
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot
from tests.gateway import test_queued_followup_processing_hooks as followup
from tests.waiting import async_wait_until

LINE = "helper closed t_12345678: merged and live"


@pytest.mark.asyncio
async def test_a_message_that_opens_a_turn(tmp_path, monkeypatch):
    boot = GatewayBoot(monkeypatch, tmp_path)
    notes, model_call = [], boot.runner._run_agent

    async def run_agent(message, **kwargs):
        notes.append(boot.runner._consume_pending_turn_sidecar_notes(kwargs["session_key"]))
        return await model_call(message, **kwargs)

    boot.runner._run_agent = run_agent
    key = boot.runner._session_key_for_source(
        SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1"))
    carry.add(key, "del-1", LINE)
    assert boot.turns == []   # a kept line starts nothing
    await boot.deliver("hello", message_id="m1")
    await async_wait_until(lambda: not carry._read(key).ids, what="the line to be forgotten")
    await boot.deliver("again", message_id="m2")
    assert boot.turns == ["hello", "again"]   # the person's words stay as written
    assert [sum(LINE in note for note in turn) for turn in notes] == [1, 0]


@pytest.mark.asyncio
async def test_a_queued_follow_up(tmp_path, monkeypatch):
    followup._TwoTurnAgent.calls = []
    followup._install_fake_agent(monkeypatch, tmp_path, followup._TwoTurnAgent)
    adapter = followup.HookRecordingAdapter()
    runner = followup._make_runner(adapter)
    seen, consume = [], runner._consume_pending_turn_sidecar_notes
    runner._consume_pending_turn_sidecar_notes = lambda key: seen.append(consume(key)) or seen[-1]
    source = SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1")
    adapter._pending_messages[followup.SESSION_KEY] = MessageEvent(text="next", source=source, message_id="m2")
    carry.add(runner._session_key_for_source(source), "del-1", LINE)
    carry.add(followup.SESSION_KEY, "del-1", LINE)
    await runner._run_agent(message="first", context_prompt="", history=[], source=source, session_id="s",
                            session_key=followup.SESSION_KEY)
    assert followup._TwoTurnAgent.calls == ["first", "next"]
    assert sum(LINE in note for notes in seen for note in notes) == 1
