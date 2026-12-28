"""What answers a memory_conclude before the store is asked: a refusal, or an open maintenance window."""

from __future__ import annotations

import json
from typing import Any, Optional

from tools.registry import tool_error

from . import owner_rule


def reply(provider: Any, conclusion: Any) -> Optional[str]:
    """The tool reply, or None when the fact goes on to the store."""
    if not conclusion:
        return None
    if refused := owner_rule.refusal(conclusion):
        return tool_error(refused)
    if provider._backend != "hindsight":
        # Maintenance window (PRD-studio-cutover I2b): refuse + journal for replay. Checked
        # before the breaker and the client so a down store never drops the fact.
        from . import window
        if (held := window.refuse_conclude(provider._user_id, provider._agent_id, conclusion)) is not None:
            return held
    if provider._window_open():
        held_reply = provider._hold("memory_conclude", provider._conclude_payload(conclusion))
        if held_reply is not None:
            return json.dumps(held_reply)
    return None
