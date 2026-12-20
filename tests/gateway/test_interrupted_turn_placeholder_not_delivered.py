"""An interrupted turn's ``final_response`` is the loop's placeholder ("Operation interrupted: retrying
API call after error (retry 2/3)."), not an answer. Delivered, it is ledgered as the turn's final reply,
and the next boot's obligation sweep clears ``resume_pending`` for a turn that never finished.

2026-12-19: a host reboot cut seven sessions mid provider-retry. Each got that line re-sent as a
"Recovered reply" after boot and none of the seven was resumed.
"""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.conversation_loop import (
    INTERRUPT_PLACEHOLDER_PREFIX, INTERRUPT_WAITING_FOR_MODEL_PREFIX, is_interrupt_placeholder,
)
from gateway.run_turn import GatewayTurnMixin

_REPO = Path(__file__).resolve().parents[2]

# The text each interrupted-wait site in the loop returns (agent/turn_*.py ``interrupt_text=``).
_PLACEHOLDERS = [
    "Operation interrupted: retrying API call after error (retry 2/3).",
    "Operation interrupted: handling API error (APIConnectionError: connection refused).",
    "Operation interrupted during retry (empty response, attempt 1/3).",
    "Operation interrupted: waiting for the provider to recover (cycle 1/4).",
    "Operation interrupted: retrying empty response from model (retry 1/2).",
    f"{INTERRUPT_WAITING_FOR_MODEL_PREFIX}12.0s elapsed).",
    "Operation interrupted.",
]


class _Runner(GatewayTurnMixin):
    def __init__(self, draining=False):
        self._draining = draining
        self.async_session_store = SimpleNamespace(clear_resume_pending=self._noop)

    async def _noop(self, *_a, **_k):
        return None

    async def _clear_restart_failure_count(self, *_a, **_k):
        return None


async def _shape(agent_result, *, draining=False):
    source = SimpleNamespace(chat_id="c1", platform=SimpleNamespace(value="discord"))
    response, _silent, _messages = await _Runner(draining)._hmwa_shape_agent_response(
        agent_result, source, history=[], session_entry=SimpleNamespace(session_id="s"), session_key=None,
        _quick_key=None, run_generation=0, _run_start_session_id="s", _platform_name="discord",
        _msg_start_time=0.0,
    )
    return response


def _interrupted(text, api_calls=14):
    return {"final_response": text, "messages": [], "api_calls": api_calls, "completed": False,
            "interrupted": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _PLACEHOLDERS)
async def test_interrupted_turn_placeholder_is_never_the_reply(text):
    assert await _shape(_interrupted(text)) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("draining", [False, True])
async def test_interrupted_mid_retry_sends_nothing_whether_or_not_the_gateway_is_stopping(draining):
    """The 2026-12-19 shape: drain timed out, the turn was interrupted inside an error-retry backoff."""
    text = "Operation interrupted: retrying API call after error (retry 2/3)."
    assert await _shape(_interrupted(text, api_calls=30), draining=draining) == ""


@pytest.mark.asyncio
async def test_shutdown_interrupted_turn_sends_nothing_even_with_partial_prose():
    """The next boot resumes the turn and owns its reply; a partial sent now would be ledgered as final."""
    assert await _shape(_interrupted("Here is the first half of the ans"), draining=True) == ""


@pytest.mark.asyncio
async def test_shutdown_interrupted_turn_that_never_started_sends_no_retry_hint():
    """api_calls == 0 normally yields the 'interrupted before start' hint; mid-shutdown it must not."""
    assert await _shape(_interrupted("", api_calls=0), draining=True) == ""


@pytest.mark.asyncio
async def test_completed_reply_is_delivered_during_a_drain():
    """A turn that FINISHED inside the drain window still delivers: only interrupted turns are held."""
    result = {"final_response": "All done.", "messages": [], "api_calls": 3, "completed": True}
    assert await _shape(result, draining=True) == "All done."


@pytest.mark.asyncio
async def test_real_reply_that_opens_with_the_placeholder_words_is_delivered():
    """The rule keys on the ``interrupted`` flag, not on the text alone."""
    text = "Operation interrupted is the error you saw; here is why."
    result = {"final_response": text, "messages": [], "api_calls": 3, "completed": True}
    assert await _shape(result) == text


@pytest.mark.asyncio
async def test_user_interrupted_partial_prose_outside_a_drain_is_unchanged():
    text = "Here is the first half of the ans"
    assert await _shape(_interrupted(text), draining=False) == text


def _interrupt_text_literals():
    """Leading literal text of every ``interrupt_text=<str or f-string>`` keyword under agent/."""
    found = []
    for path in sorted((_REPO / "agent").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "interrupt_text":
                    continue
                value = kw.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    found.append((path.name, node.lineno, value.value))
                elif isinstance(value, ast.JoinedStr) and value.values:
                    head = value.values[0]
                    lead = head.value if isinstance(head, ast.Constant) else ""
                    found.append((path.name, node.lineno, str(lead)))
    return found


def test_every_interrupt_text_in_the_loop_carries_the_placeholder_prefix():
    """The gateway recognises the placeholder by its prefix, so a new wait site whose text does not
    start with it would be delivered and ledgered as a reply again."""
    literals = _interrupt_text_literals()
    assert len(literals) >= 5, literals  # the scan itself must keep matching the call sites
    bad = [(name, line, text) for name, line, text in literals
           if not text.startswith(INTERRUPT_PLACEHOLDER_PREFIX)]
    assert not bad, bad
    assert INTERRUPT_WAITING_FOR_MODEL_PREFIX.startswith(INTERRUPT_PLACEHOLDER_PREFIX)
    assert is_interrupt_placeholder("  Operation interrupted.") and not is_interrupt_placeholder("Done.")
    assert not is_interrupt_placeholder(None)
