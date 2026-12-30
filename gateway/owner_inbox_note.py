"""Tell a session which open inbox asks the owner's message may answer (``gateway.owner_inbox.note``).

Asks live in the fleet's approvals ledger. When a message from an owner id (``gateway.owner_reach.owner_ids``) arrives
in a chat that asked something, or in an ask's own forum post, the turn that reads the message also gets a note that
names the open asks. The session decides whether the message answers one and closes it; nothing here closes an ask
(``owner_inbox_fast_close`` closes the plain ones before any turn).

A turn-opening message and a queued follow-up get the note as a sidecar note (``run_turn_prepare``, ``run_turn``). A
message steered into a running turn has no sidecar, so its note is staged on the event and joins the steered text in
``run_busy.steer_with_provenance``. No open ask, any failure or a slow ledger: no note, and the turn proceeds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import Any

from gateway import owner_reach
from gateway.config import Platform

logger = logging.getLogger(__name__)

LOOKUP_CAP_S = 2.0
PROBLEM_CHARS = 80
_STAGED_ATTR = "_owner_inbox_note"
# A problem is an agent's text: it must not close the note's bracket, or a steer's marker, early.
_NO_BRACKETS = str.maketrans("[]", "()")


def from_owner(event: Any) -> bool:
    """A message the owner sent himself: no wake, heartbeat, goal continuation or bot post under his id."""
    source = event.source
    user_id = getattr(source, "user_id", None)
    if not user_id or str(user_id) not in owner_reach.owner_ids(source.platform.value):
        return False
    synthetic = event.internal or event.inherit_channel_pin or getattr(event, "_heartbeat_session_id", None)
    return not (synthetic or source.is_bot)


async def lookup(runner: Any, event: Any) -> str:
    """The note for *event*'s turn, or "". Never raises, and returns within ``LOOKUP_CAP_S``."""
    if not from_owner(event):
        return ""
    try:
        async with asyncio.timeout(LOOKUP_CAP_S):
            async with runner._async_profile_scope_for_source(event.source):
                enabled, redact_pii, profile = await asyncio.to_thread(_settings, event.source.platform)
            return _render(await open_asks(str(event.source.chat_id)), event, redact_pii, profile) if enabled else ""
    except Exception as exc:  # health: allow BLE001 -- the note is optional; the owner's turn must run without it
        logger.debug("owner inbox: no note, the open asks could not be read: %r", exc)
        return ""


def add_to_turn(runner: Any, session_key: str | None, note: str) -> None:
    """Hand the note to the queued follow-up turn that starts now."""
    if note and session_key:
        runner._set_pending_turn_sidecar_notes(session_key, [note])


async def stage(runner: Any, event: Any) -> bool:
    """Look the note up for an *event* about to be steered. True when that awaited: the turn may have ended meanwhile."""
    if not from_owner(event):
        return False
    setattr(event, _STAGED_ATTR, await lookup(runner, event))
    return True


def with_staged_note(text: str, event: Any) -> str:
    note = getattr(event, _STAGED_ATTR, "")
    return f"{text}\n\n{note}" if note else text


def _settings(platform: Any) -> tuple[bool, bool, str]:
    from gateway.run import _load_gateway_config
    from gateway.session import _should_redact_pii
    from utils import is_truthy_value
    from hermes_cli.profiles import get_active_profile_name
    config = _load_gateway_config()
    inbox = (config.get("gateway") or {}).get("owner_inbox") or {}
    redact = is_truthy_value((config.get("privacy") or {}).get("redact_pii"))
    return (is_truthy_value(inbox.get("note"), default=True), _should_redact_pii(platform, redact),
            get_active_profile_name())


async def start_approve(*args: str) -> asyncio.subprocess.Process:
    """The fleet's ``approve.py`` with *args*, its stdout piped."""
    from terminal_backends.local import hermes_subprocess_env
    from hermes_constants import get_default_hermes_root
    script = get_default_hermes_root() / "scripts" / "approvals" / "approve.py"
    return await asyncio.create_subprocess_exec(
        sys.executable, str(script), *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=hermes_subprocess_env())


async def open_asks(chat_id: str) -> list[dict]:
    proc = await start_approve("open-for-chat", "--chat", chat_id, "--json")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=LOOKUP_CAP_S)
    finally:
        if proc.returncode is None:
            proc.kill()  # not awaited: the cap is spent, and the loop reaps it
    if proc.returncode:
        raise RuntimeError(f"approve.py open-for-chat: exit {proc.returncode}")
    answer = json.loads(out)
    return answer["asks"] if isinstance(answer, dict) else answer


def _render(asks: list[dict], event: Any, redact_pii: bool, profile: str) -> str:
    if not asks:
        return ""
    source = event.source
    chat_id = str(source.chat_id)
    names = [f"{ask['id']} ({_problem(ask)})" for ask in asks]
    here = [ask["id"] for ask in asks if forum_post(ask) == chat_id]
    via = "forum" if len(here) == len(asks) else "<forum|chat>" if here else "chat"
    known = event.message_id and not redact_pii
    # Each Telegram bot numbers his messages apart, so approve.py wants the bot's profile there, not the chat.
    place, kind = (profile, "profile") if source.platform is Platform.TELEGRAM else (chat_id, "chat")
    message = f"{source.platform.value}:{place}:{event.message_id}" if known else f"<platform:{kind}:message id>"
    note = (f"Open inbox asks for this chat: {', '.join(names)}. If this message answers one, run approve.py close "
            f"--id <id> --via {via} --source-msg {message} --reading <the option key you read in his words, yes or no "
            "for an approval>, once for each ask it answers; if he asks for more, approve.py "
            "needs-info. If it answers none, do nothing.")
    for ask_id in here:
        note += f" This thread IS ask {ask_id}: his message here is about that ask."
    return f"[{note}]"


def _problem(ask: dict) -> str:
    return " ".join(str(ask.get("problem") or "").split())[:PROBLEM_CHARS].translate(_NO_BRACKETS)


def forum_post(ask: dict) -> str:
    return str(((ask.get("surfaces") or {}).get("forum") or {}).get("post_id") or "")
