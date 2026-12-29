"""Reads the auxiliary model's reply for ``lcm_expand_query``: the answer text, and whether it is whole."""

from __future__ import annotations

from typing import Any, NamedTuple

from .escalation import _strip_reasoning_blocks

# Thinking counts toward this cap. Measured on claude-sonnet-5-6 (the ``compression`` route) in the
# lcm_expand_query results stored on the fleet, 2026-12-22 to 12-28: at a cap of 3,500 one answer stopped
# mid-line after 357 characters, which fits thinking having used the rest; at 1,200 one came back empty. Summaries on the
# same route ran past 14,154 tokens and streamed about 190 tokens/s, so 16,000 ends in about 85 s, inside the
# 120 s expansion timeout.
DEFAULT_MAX_TOKENS = 16_000


class ExpansionSynthesisError(RuntimeError):
    """The reply holds no usable answer: error-shaped, malformed (no usable choices), refused or schema-failed.
    Caught at the call site and turned into a degraded payload, never propagated as an opaque TypeError."""


class ExpansionAnswer(NamedTuple):
    text: str
    truncated: bool = False

    def notice(self, max_tokens: int) -> dict[str, Any]:
        """Tool-result fields that tell the agent the answer is partial; empty for a whole one."""
        if not self.truncated:
            return {}
        return {
            "truncated": True,
            "truncated_note": (
                f"The model stopped at the max_tokens cap of {max_tokens} (its thinking counts toward the cap), so "
                "the end of the answer is missing; ask again with a higher max_tokens or a narrower prompt."
            ),
        }


def read_expansion_answer(response: Any) -> ExpansionAnswer:
    # call_llm can return an error-shaped or partial object under load/concurrency
    # (e.g. the aux-LLM lane colliding with the foreground gateway's own calls):
    # `.choices` may be missing, empty, or a non-subscriptable sentinel. Guard the
    # access so a malformed response degrades cleanly instead of raising an opaque
    # "'type' object is not subscriptable" that crashes the whole expand call.
    choices = getattr(response, "choices", None)
    first = None
    if choices is not None:
        try:
            first = choices[0]
        except (TypeError, IndexError, KeyError):
            first = None
    if first is None:
        raise ExpansionSynthesisError(
            "expansion synthesis returned no choices "
            f"(response type={type(response).__name__})"
        )
    finish_reason = getattr(first, "finish_reason", None)
    if finish_reason in ("content_filter", "refusal"):
        raise ExpansionSynthesisError(f"the model refused the request (finish_reason={finish_reason})")
    if finish_reason == "schema_enforcement_failed":
        raise ExpansionSynthesisError(f"the model's reply failed (finish_reason={finish_reason})")
    content = getattr(getattr(first, "message", None), "content", None)
    if not isinstance(content, str):
        content = str(content) if content else ""
    return ExpansionAnswer(_strip_reasoning_blocks(content).strip(), finish_reason == "length")
