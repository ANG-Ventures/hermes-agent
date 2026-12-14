"""Who wrote a turn's final text: the model, or the runtime.

A surface that shows or speaks ``final_response`` (``message.complete.final_author``) must not
present a runtime-written failure account, notice, halt line or fallback as the model's answer.
The provenance is carried beside the text, never guessed from it: each site that selects
model-composed text as the answer registers that exact string object for the turn, and the
finalizer asks whether the text it is about to return is one of them. Anything unregistered,
empty, or rewritten by the runtime afterwards is ``"runtime"`` (fail-closed).
"""

from __future__ import annotations

from typing import Any

MODEL = "model"
RUNTIME = "runtime"


def mark_model_authored(agent: Any, text: Any) -> Any:
    """Record ``text`` (this exact object) as model-composed for the current turn; returns it."""
    if isinstance(text, str) and text:
        marks = getattr(agent, "_model_authored_finals", None)
        if not isinstance(marks, list):
            marks = []
            agent._model_authored_finals = marks
        marks.append(text)
    return text


def is_model_authored(agent: Any, text: Any) -> bool:
    """True only when ``text`` is non-empty and is an object a model-selection site registered."""
    marks = getattr(agent, "_model_authored_finals", None)
    return (
        isinstance(text, str) and bool(text) and isinstance(marks, list)
        and any(mark is text for mark in marks)
    )
