"""A message that arrives after the agent's loop has ended, while its turn still delivers the reply,
interrupts an agent with nothing left to stop. The flag stayed on the cached agent, and the lease
admission of that very message's turn read it as "stop before this turn starts": the person was told
``Stopped before this turn started. Your message was not processed.`` and the message never ran
(seen behind a Discord holder whose start sweep hands over what was typed while it was down).
"""

from __future__ import annotations

import threading

from agent.interrupt_control import InterruptControlMixin
from tests.gateway.test_display_null_turn_wiring import _wire


class _Agent(InterruptControlMixin):
    """The real interrupt state on a stand-in with no model."""

    def __init__(self):
        self._pending_steer = None
        self._steer_closed = True  # as its previous turn's finalizer left it
        self._execution_thread_id = None
        self._interrupt_requested = False
        self._interrupt_message = self._tool_interrupt_reason = None
        self._pending_redirect = None
        self._hard_interrupt_requested = threading.Event()
        self._active_children, self._active_children_lock = [], threading.Lock()
        self.quiet_mode = True


def _next_turn(agent) -> None:
    """Hand the cached *agent* to its next gateway turn, as ``TurnRunner`` does."""
    _wire({}, agent)


def test_an_interrupt_that_missed_the_ended_turn_does_not_stop_the_next_one():
    agent = _Agent()
    agent.interrupt("caseB-2 caseB-3")  # the monitor's signal, after the loop had ended
    assert agent._interrupt_requested is True

    _next_turn(agent)

    assert agent._interrupt_requested is False  # what the lease admission's should_abort reads
    assert agent._interrupt_message is None
    assert agent._steer_closed is False  # the turn still opens to steers, as before


def test_a_stop_left_on_the_agent_is_kept():
    """A person's Stop is not a message that arrived late: it is not cleared here."""
    agent = _Agent()
    agent.hard_interrupt()

    _next_turn(agent)

    assert agent._interrupt_requested is True and agent._hard_interrupt_requested.is_set()


def test_on_codex_the_next_turn_is_started():
    """Codex keeps the interrupt in an event of its session: left set, ``run_turn`` sent no ``turn/start``."""
    from tests.agent.transports.test_codex_app_server_session import FakeClient, make_session

    agent, client = _Agent(), FakeClient()
    agent.api_mode, agent._codex_session = "codex_app_server", make_session(client)
    client.queue_notification("turn/completed", threadId="t", turn={"id": "tu1", "status": "completed", "error": None})
    agent.interrupt("caseB-2 caseB-3")

    _next_turn(agent)

    turn = agent._codex_session.run_turn("caseB-2 caseB-3", turn_timeout=2.0)
    assert not turn.interrupted and "turn/start" in [method for method, _ in client.requests]
