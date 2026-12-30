"""A message the agent sends to its own chat mid-turn never changes history the turn already sent (t_eaf51086).

Live case: ``hermes send`` ran inside a terminal call; its mirror row landed between the call and its result
(state.db rows 8288267, 8288280, 8288308). The next turn replayed the call with text the model never wrote, so the
cached prefix and every later signed thinking block were lost.
"""
from __future__ import annotations

import pytest

from gateway.mirror import Mirror, mirror_to_session
from persistence.conversation.messages import ConversationRequest, NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle

SID, TURN = "chat", "pid=0:turn=t1"
CALL = {"id": "call-1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    seed_session(storage_handle(tmp_path / "home"), SID, "discord", user_id="u1")
    with open_persistence(profile_scope()) as opened:
        yield opened


def _replayed(store):
    rows = store.messages.read_conversation(SID, ConversationRequest(repair_alternation=True))
    return [(m["role"], m.get("content") or "", bool(m.get("tool_calls"))) for m in (r.as_openai_message() for r in rows)]


def test_a_send_during_a_tool_call_leaves_the_sent_prefix_unchanged(store):
    def turn_row(role, content, **kw):
        store.messages.append(SID, NewMessage(role=role, content=content, **kw), turn_lease_holder=TURN)

    assert store.coordination.try_acquire_turn_lease(session_id=SID, holder=TURN)
    turn_row("user", "roll it out")
    turn_row("assistant", None, tool_calls=(CALL,))
    assert mirror_to_session("discord", "1", "Heads-up: roll starting", session_id=SID) is Mirror.MIRRORED
    turn_row("tool", "queued", tool_call_id="call-1")
    sent = [("user", "roll it out", False), ("assistant", "", True), ("tool", "queued", False)]
    assert _replayed(store) == sent
    turn_row("assistant", "Started.")
    store.coordination.release_turn_lease(session_id=SID, holder=TURN)

    replayed = _replayed(store)
    assert replayed[:3] == sent
    assert "Heads-up: roll starting" in replayed[-1][1]
