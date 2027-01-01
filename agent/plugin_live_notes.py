"""Tell an open chat about a plugin that went live while it runs, once, without breaking its cache.

An install from any surface (the onboarding plugins card, Settings, ``hermes plugins install`` with a
serve backend) makes the plugin's MCP tools and skills usable in this profile's open chats at once
(``hermes_cli.plugins_activation.load_and_go_live``) and queues the notice here, one per plugin key: a
second install or update of the same plugin replaces its notice. The notice rides the next tool result
of the running turn (``agent/tool_executor.py``), after its content: a new row not yet flushed, so no
cached byte moves. When no tool runs again this turn, the next user message carries it instead
(``agent/turn_context.py::_merge_gateway_notes``). Either way it is popped, so it is delivered once.
"""

from __future__ import annotations

import threading
from typing import Any

from agent.tool_dispatch_helpers import _MULTIMODAL_TEXT_SUMMARY_KEY, mask_tool_row_content
from session_rules.turns import flatten_message_text

_QUEUED = "_plugin_live_notes"
_TURN_NOTES = "_running_turn_notes"
_IN_BATCH = "_plugin_notes_in_tool_batch"
# The install RPC thread queues while the agent thread delivers.
_LOCK = threading.Lock()


def _queued(agent: Any) -> dict[str, str]:
    notes = getattr(agent, _QUEUED, None)
    return notes if isinstance(notes, dict) else {}


def queue_plugin_notice(agent: Any, plugin_key: str, note: str) -> None:
    """Queue ``note`` for ``agent``'s next tool result or user turn; it replaces this plugin's older one."""
    with _LOCK:
        notes = {key: text for key, text in _queued(agent).items() if key != plugin_key}
        notes[plugin_key] = note
        setattr(agent, _QUEUED, notes)


def pop_plugin_notices(agent: Any) -> str:
    """Every queued notice, oldest plugin first, and clear the queue."""
    with _LOCK:
        notes = _queued(agent)
        if notes:
            setattr(agent, _QUEUED, {})
    from agent.redact_secret_sources import redact_secret_source_values

    return redact_secret_source_values("\n\n".join(notes.values()))


class TurnNotes:
    """One turn's late notes. What ``put`` is given, from any thread, rides the turn's next tool result. Unlike a
    plugin notice such a note never rides a later user message: memory recalled for one message does not answer
    another. A row that carried one keeps it and is replayed as sent, like the user row with the memory its turn began
    with: taking it out would break the cached prefix. ``ended`` is set when the turn is over; from then on ``put``
    takes nothing."""

    def __init__(self) -> None:
        self.ended = threading.Event()
        self._notes: list[str] = []

    def put(self, note: str) -> bool:
        """Whether the turn took ``note``."""
        with _LOCK:
            if not note or self.ended.is_set():
                return False
            self._notes.append(note)
            return True

    def pop(self) -> str:
        with _LOCK:
            notes, self._notes = self._notes, []
        return "\n\n".join(notes)

    def end(self) -> None:
        with _LOCK:
            self.ended.set()
            self._notes = []


def begin_turn_notes(agent: Any) -> TurnNotes:
    """A new turn's notes; those of the turn before are over."""
    end_turn_notes(agent)
    notes = TurnNotes()
    setattr(agent, _TURN_NOTES, notes)
    return notes


def end_turn_notes(agent: Any) -> None:
    """Every turn exit: drop what no tool result carried and tell the searches still running to stop."""
    held = getattr(agent, _TURN_NOTES, None)
    if isinstance(held, TurnNotes):
        held.end()


def _pop_turn_notes(agent: Any) -> str:
    held = getattr(agent, _TURN_NOTES, None)
    notes = held.pop() if isinstance(held, TurnNotes) else ""
    # Masked when queued too, but a tool that ran since then may have made a value known.
    return mask_tool_row_content("memory", notes) if notes else ""


def attach_to_tool_message(agent: Any, message: dict) -> str:
    """Append every queued notice and turn note to ``message``, the tool result about to be appended and flushed, and
    return them. It goes after the content, so a result wrapped as untrusted data keeps the notice outside
    the wrapper."""
    notes = "\n\n".join(part for part in (pop_plugin_notices(agent), _pop_turn_notes(agent)) if part)
    if not notes:
        return ""
    append_notices(message, notes)
    in_batch = getattr(agent, _IN_BATCH, None)
    in_batch = in_batch if isinstance(in_batch, dict) else {}
    setattr(agent, _IN_BATCH, {**in_batch, message.get("tool_call_id"): notes})
    return notes


def keep_after_turn_budget(agent: Any, batch: list[dict]) -> None:
    """Put a notice back on a batch row whose content the turn budget spilled to a file: the inline
    preview keeps only the head, and the notice sits at the tail. The flushed row already holds it."""
    in_batch = getattr(agent, _IN_BATCH, None)
    if not isinstance(in_batch, dict) or not in_batch:
        return
    setattr(agent, _IN_BATCH, {})
    for message in batch:
        notes = in_batch.get(message.get("tool_call_id"))
        if notes and notes not in flatten_message_text(message.get("content")):
            append_notices(message, notes)


def append_notices(message: dict, notes: str) -> None:
    """Append ``notes`` after ``message``'s content, in the content's own shape, and to the text summary that stands
    for an image row in the store and in later turns."""
    content = message.get("content")
    message.pop("api_content", None)  # replay would send the row without the notice; the flush stamps a new one
    if isinstance(content, list):
        message["content"] = [*content, {"type": "text", "text": notes}]
    else:
        message["content"] = f"{content or ''}\n\n{notes}"
    summary = message.get(_MULTIMODAL_TEXT_SUMMARY_KEY)
    if summary and notes not in summary:  # the turn budget spills the content only: the summary still holds them
        message[_MULTIMODAL_TEXT_SUMMARY_KEY] = f"{summary}\n\n{notes}"
