"""Delivery-side policy for the /goal loop's own chat notices.

Only the judge's routine "↻ Continuing toward goal (n/m): …" line is classified here: it is loop
bookkeeping (the gateway log keeps it) and is posted to chat only when goals.announce_continuations
is on. The agent's own replies are never withheld by the goal loop: an earlier dedupe of repeated
status recaps recorded a reply as delivered before the platform confirmed the send, and could not see
a person's message steered into the goal turn mid-run (busy_input_mode: steer), so it was removed.
"""

from __future__ import annotations

from typing import Any


def is_routine_continuation_notice(decision: Any) -> bool:
    """The judge's plain "↻ Continuing toward goal (n/m): …" line: the loop queued its next turn and
    nothing else changed. Pauses, completions, parks and failures are not routine."""
    return bool(
        isinstance(decision, dict)
        and decision.get("should_continue")
        and decision.get("verdict") == "continue"
        and decision.get("status") == "active"
    )
