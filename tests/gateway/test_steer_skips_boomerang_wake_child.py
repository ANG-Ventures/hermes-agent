"""An owner steer into a home session never reaches a boomerang-wake child (t_6efc32d0).

2026-12-01 22:33: an owner message steered into the home session was fanned out to every live child,
including the boomerang-wake fork for t_9c1f1ff7 (del-20261201-222644-3abb), which acted on it and
submitted an outside form. A wake child has a fixed goal and returns one verdict; the owner text
belongs to the home agent. Children of the home agent's own delegate_task keep the fan-out (#112095).
"""

import threading

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.kanban_boomerang_wake import build_goal, is_wake_child
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tools import delegate_tool_registry as reg


class _Agent:
    def __init__(self, children=(), subagent_id=None):
        self.payload = None
        self._subagent_id = subagent_id
        self._active_children = list(children)
        self._active_children_lock = threading.Lock()

    def steer(self, text):
        self.payload = text
        return True


def _wake_goal():
    return build_goal({"delegation_id": "del-20261201-222644-3abb", "verdict_nonce": "0123456789abcdef",
                       "task_id": "t_9c1f1ff7", "board": "default", "row": "changes_requested",
                       "wake_text": "card t_9c1f1ff7 changes requested"})


@pytest.fixture
def live_children():
    wake, delegate = _Agent(subagent_id="sa-wake-t6ef"), _Agent(subagent_id="sa-deleg-t6ef")
    reg._register_subagent({"subagent_id": "sa-wake-t6ef", "goal": _wake_goal(), "agent": wake})
    reg._register_subagent({"subagent_id": "sa-deleg-t6ef", "goal": "list the open PRs on hermes-home",
                            "agent": delegate})
    yield wake, delegate
    reg._unregister_subagent("sa-wake-t6ef")
    reg._unregister_subagent("sa-deleg-t6ef")


def _event(text):
    source = SessionSource(platform=Platform.DISCORD, chat_id="c", user_id="u", chat_type="group")
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id="1577573500183650384")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["busy_steer_mode", "priority", "explicit_command"])
async def test_owner_steer_skips_boomerang_wake_child(route, live_children, tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    wake, delegate = live_children
    runner = GatewayRunner(config=GatewayConfig())
    home = _Agent(children=[wake, delegate])
    runner._session_state("key").turn.agent = home
    text = "reopen both disputes at Amex"
    event = _event(f"/steer {text}" if route == "explicit_command" else text)

    if route == "busy_steer_mode":
        outcome = await runner._resolve_busy_steer_or_redirect(event, "key", "steer", home)
        assert outcome.steered is True
    elif route == "priority":
        await runner._hm_busy_steer(event, home, "key")
    else:
        await runner._busy_steer_command(event, "key", event.source)

    assert home.payload and home.payload.endswith(text)
    assert delegate.payload == home.payload       # the home agent's own delegate keeps the fan-out
    assert wake.payload is None                   # the wake child never sees the owner text


def test_is_wake_child_needs_the_registry_record_of_this_agent(live_children):
    wake, delegate = live_children
    assert is_wake_child(wake) is True
    assert is_wake_child(delegate) is False
    # Same subagent id, different object (a stale or rebuilt agent): not this module's live child.
    assert is_wake_child(_Agent(subagent_id="sa-wake-t6ef")) is False
    assert is_wake_child(_Agent()) is False
