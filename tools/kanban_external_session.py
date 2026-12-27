"""The board from a session in another coding harness (``hermes_tools_mcp_server --kanban-only <harness>``).

Such a session has no row in state.db, so the board could not say who wrote and refused its creates
(``no home session``). Here it gets an id that names the harness, ``mcp-<harness>-<hex>``. The id is stamped on
every event it writes, which is also how its use is counted. Cards it creates are homed to the operator, so a
session in another harness, or Hermes itself, can close them.

This is about a session that reads and writes the board. A harness that WORKS a card (cc-worker, codex-worker)
is a dispatched worker: it must not route the board, so there this mode offers ``kanban_show`` alone.
"""
from __future__ import annotations

import os
import re
import uuid
from typing import Any, Optional

from hermes_cli import kanban_coordinator
from hermes_cli.config import load_config_readonly
from hermes_cli.kanban_db import OPERATOR_HOME_SESSION
from hermes_cli.kanban_identity import worker_ancestor_profile

HARNESSES = ("claude-code", "codex", "agy", "grok", "pi", "opencode")

BOARD_TOOLS = (
    "kanban_show", "kanban_list", "kanban_create", "kanban_comment", "kanban_complete", "kanban_block",
    "kanban_unblock", "kanban_schedule", "kanban_link", "kanban_request_review", "kanban_request_changes",
    "kanban_heartbeat",
)
WORKER_TOOLS = ("kanban_show",)

OFF_MESSAGE = "the board is switched off for sessions outside Hermes (kanban.external_sessions: false)"

INSTRUCTIONS = (
    "The Hermes kanban board. Name the board: pass board=\"<slug>\" to kanban_create and kanban_list "
    "(the main board is \"default\"); a call with a task id finds its board by itself. A created card is dispatched to "
    "its assignee, a Hermes profile, unless you pass initial_status=\"blocked\" or triage=true."
)

WORKER_INSTRUCTIONS = "The Hermes kanban board, to read only: this session is working a card."

# Set on a dispatched worker, on the harness a worker lane starts, and on every shell of a pool-host worker.
_WORKER_MARKERS = ("HERMES_KANBAN_TASK", "KANBAN_LANE_RUN_UUID", "FLEET_WORKER_SESSION")
_SESSION_ID = re.compile(rf"mcp-({'|'.join(HARNESSES)})-[0-9a-f]{{12}}")


def harness_of(session_id: Optional[str]) -> Optional[str]:
    """The harness an external session id names, or None for any other session."""
    match = _SESSION_ID.fullmatch(session_id or "")
    return match.group(1) if match else None


def in_worker_session() -> bool:
    """Whether this server was started inside a card's run.

    A harness may hand an MCP server a filtered environment (Codex does) and a lane drops the task variable, so
    the parents' environments and the board's record of worker pids are read too.
    """
    if any(os.environ.get(name) for name in _WORKER_MARKERS):
        return True
    import psutil  # health: allow PLC0415 -- not installed on Android, and only this server asks

    for parent in psutil.Process().parents():
        try:
            env = parent.environ()
        except (psutil.Error, OSError):
            continue  # another user's process, or one macOS protects
        if any(env.get(name) for name in _WORKER_MARKERS):
            return True
    return worker_ancestor_profile() is not None


def enabled() -> bool:
    """The kill switch, read on every call so it also stops a session that is already open."""
    return (load_config_readonly().get("kanban") or {}).get("external_sessions", True) is not False


def start(harness: str) -> str:
    """Give this process its session id. An inherited Hermes chat identity is dropped: it is not this session's."""
    for name in [n for n in os.environ if n.startswith("HERMES_SESSION_")]:
        del os.environ[name]
    session_id = f"mcp-{harness}-{uuid.uuid4().hex[:12]}"
    os.environ["HERMES_SESSION_ID"] = session_id
    # Neither id has a state.db row, which is what kanban_create checks a session against.
    kanban_coordinator.vouched_sessions = frozenset({session_id, OPERATOR_HOME_SESSION})
    return session_id


def with_home(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """A create that names no home is homed to the operator; a homed parent still wins."""
    if tool_name != "kanban_create" or args.get("unhomed"):
        return args
    return {**args, "session_id": OPERATOR_HOME_SESSION}
