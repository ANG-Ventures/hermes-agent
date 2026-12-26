"""Fork canary: the owner's message carries the note about his open inbox asks on every way into a turn (t_ba3a77a3).

A message reaches the model as a turn of its own, as a queued follow-up, or steered/redirected into the running turn.
Each way has its own call in upstream-owned code, so a merge can drop one and leave the others green.

RED: drop ``owner_inbox_note.lookup`` from ``run_turn_prepare`` (opening) or ``run_turn`` (follow-up), or
``with_staged_note`` / one ``stage`` call from ``run_busy`` and ``run_inbound`` (the injected routes).
"""

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot
from tests.gateway import test_queued_followup_processing_hooks as followup
from tests.gateway import test_queued_followup_steer_refs as refs
from tests.gateway._owner_inbox_rig import OWNER, TWO_ASKS, Inbox, message


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    inbox = Inbox(tmp_path, monkeypatch)
    inbox.holds(TWO_ASKS)
    return inbox


@pytest.mark.asyncio
async def test_a_message_that_opens_a_turn(inbox, tmp_path, monkeypatch):
    boot = GatewayBoot(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", OWNER)
    notes, model_call = [], boot.runner._run_agent

    async def run_agent(message, **kwargs):
        notes.extend(boot.runner._consume_pending_turn_sidecar_notes(kwargs["session_key"]))
        return await model_call(message, **kwargs)

    boot.runner._run_agent = run_agent
    source = SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id=OWNER)
    await boot.adapter.handle_message(MessageEvent(
        text="B please", message_type=MessageType.TEXT, message_id="m1", source=source))
    while pending := [t for t in boot.adapter._session_tasks.values() if not t.done()]:
        await pending[0]
    assert boot.turns == ["B please"]  # his words stay as he wrote them
    assert sum("A47" in note and "A52" in note for note in notes) == 1


@pytest.mark.asyncio
async def test_a_queued_follow_up(inbox, tmp_path, monkeypatch):
    followup._TwoTurnAgent.calls = []
    followup._install_fake_agent(monkeypatch, tmp_path, followup._TwoTurnAgent)
    adapter = followup.HookRecordingAdapter()
    runner = followup._make_runner(adapter)
    seen, consume = [], runner._consume_pending_turn_sidecar_notes
    runner._consume_pending_turn_sidecar_notes = lambda key: seen.append(consume(key)) or seen[-1]
    source = SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id=OWNER)
    adapter._pending_messages[followup.SESSION_KEY] = MessageEvent(text="B please", source=source, message_id="m2")
    await runner._run_agent(message="first", context_prompt="", history=[], source=source, session_id="s",
                            session_key=followup.SESSION_KEY)
    assert followup._TwoTurnAgent.calls == ["first", "B please"]
    [note] = [note for notes in seen for note in notes]
    assert "A47" in note and f"telegram:{CHAT}:m2" in note


@pytest.mark.asyncio
async def test_a_queued_message_handed_to_the_turn_by_reference(inbox, tmp_path, monkeypatch):
    runner, adapter = GatewayRunner(config=GatewayConfig()), refs._Adapter()
    runner.adapters = {Platform.DISCORD: adapter}
    agent, event = refs._Agent(), message()
    runner._session_state("key").turn.agent = agent
    adapter._pending_messages["key"] = event
    assert await runner._ref_queued_followup(event, "key", agent) == "referenced"
    assert "B please\n\n[Open inbox asks for this chat: A47" in agent.inject()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["steer", "priority_steer", "steer_command", "redirect", "priority_redirect"])
async def test_a_message_that_joins_the_running_turn(inbox, route):
    class Agent:
        _supports_active_turn_redirect = True

        def __init__(self):
            self.got, self._active_children = [], []

        def steer(self, text):
            self.got.append(text)
            return True

        redirect = steer

    runner, agent, child = GatewayRunner(config=GatewayConfig()), Agent(), Agent()
    agent._active_children = [child] if "steer" in route else []
    runner._session_state("key").turn.agent = agent
    event = message("/steer B please" if route == "steer_command" else "B please")
    if route == "priority_steer":
        await runner._hm_busy_steer(event, agent, "key")
    elif route == "steer_command":
        await runner._busy_steer_command(event, "key", event.source)
    elif route == "priority_redirect":
        await runner._hm_busy_interrupt(event, event.source, agent, "key")
    else:
        await runner._resolve_busy_steer_or_redirect(
            event, "key", "interrupt" if route == "redirect" else "steer", agent)
    [text] = agent.got
    assert "B please\n\n[Open inbox asks for this chat: A47" in text
    assert all("Open inbox asks" not in got for got in child.got) and len(child.got) == ("steer" in route)
