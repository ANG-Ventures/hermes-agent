"""Persisted user-row display kinds that mark producer bookkeeping rather than human input.

The gateway, the agent and session rules all read these kinds; they live here because every layer
may import session_rules. Standard library only.
"""

from __future__ import annotations

# The persisted user-row kind of a self-injected MessageEvent(internal=True) turn.
INTERNAL_NOTIFICATION_DISPLAY_KIND = "internal_notification"
# Async-result cards the in-process TUI persisted: a producer's internal event naming one (with a
# display_text) persists as that row kind instead of internal_notification.
PRODUCER_NOTICE_DISPLAY_KINDS = frozenset({"process_complete", "async_delegation_complete"})
# A gateway notice handed to a running turn after its tool results (``agent.gateway_notice``). Not a
# machinery kind: the turn it joins may be a person's, and that turn still owes a reply.
GATEWAY_NOTICE_DISPLAY_KIND = "gateway_notice"
# The note a TUI or Desktop backend resumes a crash-cut turn with (``tui_gateway.session_auto_continue``). It opens a turn
# and carries the cut request, so a reader of requests takes it; a reader of authors does not.
AUTO_CONTINUE_DISPLAY_KIND = "auto_continue"
MACHINERY_DISPLAY_KINDS = frozenset({INTERNAL_NOTIFICATION_DISPLAY_KIND, *PRODUCER_NOTICE_DISPLAY_KINDS})
