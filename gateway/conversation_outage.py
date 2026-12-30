"""What a person and the operator see while ``records.conversation_address: on`` cannot name a chat's conversation.

``build_session_key`` then raises ``ConversationStoreUnavailable``: a guessed key would open a second conversation for the
chat. The operator is paged at the raise (``turn_error_pager.page_store_outage``), one page for the outage whatever
caller met it. Here is the other half, the message:

* One a person sent has been confirmed to the platform and never comes again: :func:`ingress_key` tells them, in the
  chat, to send it again (HTTP ingress answers 503 instead).
* One a producer made (a wake, a loop tick, a replayed follow-up) is raised back to it: it keeps the message and retries.

A failure after the message was admitted ends its turn with the turn's own error notice.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from gateway.parked_route_refusal import refuse_unnamed_chat
from hermes_cli.conversations import ConversationStoreUnavailable


def _has_a_producer(event: Any) -> bool:
    return bool(event.internal or getattr(event, "_hermes_startup_restore_replay", False)
                or getattr(event, "_admission_check", None) or (event.metadata or {}).get("gateway_session_key"))


def ingress_key(adapter: Any, event: Any, derive: Callable[[Any], str]) -> Optional[str]:
    """``derive(event)``, the key *event* goes on under; None when there is none now and its sender was told."""
    try:
        return derive(event)
    except ConversationStoreUnavailable:
        if _has_a_producer(event):
            raise
        refuse_unnamed_chat(adapter, event)
        return None


def tell_sender(adapter: Any, event: Any, error: Exception) -> None:
    """An inline command or answer failed with *error* and its caller only logs that."""
    if isinstance(error, ConversationStoreUnavailable) and not _has_a_producer(event):
        refuse_unnamed_chat(adapter, event)
