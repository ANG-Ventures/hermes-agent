"""What started or joined the turn that just ended, for the CLI and TUI goal hooks."""
from __future__ import annotations

from typing import Any

from hermes_cli.goals.manager import is_goal_synthetic_text, last_user_message_content


def turn_was_real_event(history: Any, agent: Any = None) -> bool:
    """True when the turn that just ended was opened by something other than the goal loop, or a message joined
    it (CLI and TUI, which hold a history instead of the gateway's event). ``agent`` ran the turn: a message
    steered into a Codex app-server turn has no row of its own."""
    joined_at = getattr(agent, "_turn_input_joined_at", None)
    if isinstance(joined_at, (int, float)) and joined_at > 0:
        return True
    text = last_user_message_content(history)
    return bool(text) and not is_goal_synthetic_text(text)


def newest_turn_event_at(agent: Any) -> float:
    """When the newest event of the turn ``agent`` just ran arrived: its start, or a later message steered or
    redirected into it (CLI and TUI; the gateway's event carries this). 0.0 = unknown."""
    stamps = (getattr(agent, "_current_turn_timestamp", None), getattr(agent, "_turn_input_joined_at", None))
    return max((at for at in stamps if isinstance(at, (int, float))), default=0.0)
