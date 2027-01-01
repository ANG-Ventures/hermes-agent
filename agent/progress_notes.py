"""Claude's progress notes: what the model tells the person watching between tool calls.

Newer Claude models return a note longer than a sentence or two as a ``thinking`` block right before
the tool call, not as text. ``thinking.display: "summarized"`` fills that block and the reasoning
blocks alike, with nothing to tell them apart; ``"updates"`` (beta) fills only the notes. So a note is
posted only from a response whose own request asked for ``"updates"``: on any other response the same
field is reasoning. The gateway sets ``agent.progress_notes`` per turn from ``display.progress_notes``.
"""

from __future__ import annotations

from typing import Any

PROGRESS_NOTES_BETA = "thinking-display-updates-2026-08-18"
# Models that write notes as thinking blocks (every other Claude writes them as text, already shown).
_NOTE_MODELS = (
    "claude-fable-5", "claude-mythos-5-1", "claude-mythos-5-2", "claude-opus-5-5", "claude-opus-5-6",
    "claude-sonnet-5-5", "claude-sonnet-5-6",
)
# The API's stand-in for a note that a length stop cut off; it says nothing to the reader.
_INTERRUPTED_NOTE = "This part of the response was interrupted before it finished."


def request_notes(thinking: dict[str, Any] | None, model: str) -> list[str]:
    """Switch an adaptive ``thinking`` field to notes only, in place; returns the betas it needs."""
    if not thinking or thinking.get("type") != "adaptive":
        return []
    if not any(name in model.lower().replace(".", "-") for name in _NOTE_MODELS):
        return []
    thinking["display"] = "updates"
    return [PROGRESS_NOTES_BETA]


def notes_in(api_kwargs: Any, assistant_message: Any) -> list[str]:
    """The notes of a response, given the request that produced it; none unless it asked for them."""
    thinking = api_kwargs.get("thinking") if isinstance(api_kwargs, dict) else None
    if not isinstance(thinking, dict) or thinking.get("display") != "updates":
        return []
    blocks = getattr(assistant_message, "reasoning_details", None) or ()
    texts = [str(b.get("thinking") or "").strip() for b in blocks if isinstance(b, dict) and b.get("type") == "thinking"]
    return [text for text in texts if text and text != _INTERRUPTED_NOTE]


def post_progress_notes(agent: Any, api_kwargs: Any, assistant_message: Any) -> None:
    """Post each note of a tool-call response through the interim message path."""
    for note in notes_in(api_kwargs, assistant_message):
        agent._emit_progress_note(note)
