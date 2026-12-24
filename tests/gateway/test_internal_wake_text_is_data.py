"""Fork: an internal wake (a delegation result, a kanban wake, a steered leftover) reaches the model as written.

It gets no ``[sender]`` label, so it never speaks as the person in a shared chat, and an ``@file:`` in it is a
child's data, never a request to attach the file. Guard for assembly ledger line [04] of parity slice 3.
"""

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.fork_canaries._gateway_turn_rig import GatewayBoot


@pytest.mark.asyncio
@pytest.mark.parametrize("internal", [True, False])
async def test_only_a_persons_message_is_labelled_and_expanded(tmp_path, monkeypatch, internal):
    runner = GatewayBoot(monkeypatch, tmp_path).runner
    runner.config.group_sessions_per_user = False  # one session for the whole group: people get a label
    expanded = []

    async def references(_runner, _event, _source, _key, text):
        expanded.append(text)
        return text, ""

    monkeypatch.setattr("gateway.session_context_refs.authored_reference_context", references)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="u1", user_name="Alice")
    text = "child result: see @file:notes.txt"
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=source, internal=internal)

    prepared = await runner._prepare_inbound_message_text(event=event, source=source, history=[])

    assert prepared == (text if internal else f"[Alice] {text}")
    assert expanded == ([] if internal else [text])
