"""Answer buttons that last: the Discord half of ``clarify(wait=false)``.

The question message carries one button row per question. Nothing waits for the tap: it is turned
into an ordinary message from the owner (question quoted, pick below) and goes through
``handle_message`` like anything he types. Unlike the blocking prompts there is no live ``View``
behind a button. Each ask is one JSON file under ``<HERMES_HOME>/gateway/asks`` and every connect
registers one ``on_interaction`` listener that looks the tap up there, so a gateway restart loses
nothing and nothing expires. A file is removed once all its questions are answered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from agent.i18n import t
from gateway.platforms.base import SendResult
from gateway.session_identity import replace_source
from utils import atomic_json_write

logger = logging.getLogger(__name__)

_CUSTOM_ID = re.compile(r"ask:([0-9a-f]{32}):(\d):(\d)")
_MESSAGE_LIMIT = 2000
_LABEL_LIMIT = 80
_LOCK = threading.Lock()  # read-modify-write of a record; taps on one message can race
_IN_FLIGHT: Set[Tuple[str, int]] = set()  # (ask id, question) whose answer is on its way to the session


def enabled(adapter) -> bool:
    """Kill switch ``discord.ask_buttons`` (default on)."""
    return str((adapter.config.extra or {}).get("ask_buttons", True)).strip().lower() not in {"false", "0", "no", "off"}


def _configured_owner(adapter) -> str:
    return str((adapter.config.extra or {}).get("ask_owner_id") or "").strip()


def tap_owner(adapter, source) -> Optional[str]:
    """The one user id whose tap counts, or None when this ask must be typed.

    ``discord.ask_owner_id`` when set, else the person this turn answers. None when there is no such
    person (cron or another bot started the turn), when somebody other than the configured owner is
    talking, or when the owner's own messages in this chat would open a different session.
    """
    configured = _configured_owner(adapter)
    user_id = str(source.user_id or "")
    person = user_id if user_id.isdigit() and not source.is_bot else ""
    owner = configured or person
    if not owner or (person and person != owner):
        return None
    if owner != user_id and (adapter._source_session_key(replace_source(source, user_id=owner))
                             != adapter._source_session_key(source)):
        return None
    return owner


# ── store ───────────────────────────────────────────────────────────────────────────────────────

def _path(adapter, ask_id: str) -> Path:
    return adapter._asks_dir / f"{ask_id}.json"


def _load(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None


def _claim(adapter, ask_id: str, user_id: str, q: int) -> Tuple[str, Optional[dict]]:
    """Take question ``q`` for this tap: ``("ok" | "refused" | "answered", record)``. A claim lives in
    memory until the answer is delivered (``_answer``) or given back (``_IN_FLIGHT.discard``)."""
    with _LOCK:
        record = _load(_path(adapter, ask_id))
        if record is None:
            return "answered", None
        if user_id != record["user_id"] or user_id != (_configured_owner(adapter) or user_id):
            return "refused", record
        if record["questions"][q]["answer"] is not None or (ask_id, q) in _IN_FLIGHT:
            return "answered", record
        _IN_FLIGHT.add((ask_id, q))
        return "ok", record


def _answer(path: Path, q: int, c: int) -> Optional[dict]:
    """Store a delivered answer and return the record; the file goes with its last open question."""
    with _LOCK:
        record = _load(path)
        if record is None:
            return None
        question = record["questions"][q]
        question["answer"] = question["choices"][c]
        if all(item["answer"] is not None for item in record["questions"]):
            path.unlink(missing_ok=True)
        else:
            atomic_json_write(path, record)
        _IN_FLIGHT.discard((record["id"], q))
        return record


# ── rendering ───────────────────────────────────────────────────────────────────────────────────

def _content(record: dict) -> str:
    blocks = []
    for question in record["questions"]:
        text = t("gateway.clarify.question", question=f"{question['prefix']}{question['question']}")
        if question["answer"] is not None:
            text += "\n" + t("gateway.clarify.answered", response=question["answer"])
        blocks.append(text)
    return "\n\n".join(blocks)[:_MESSAGE_LIMIT]


def _view(record: dict):
    from plugins.platforms.discord.adapter import _truncate_discord_component_text, discord

    view = discord.ui.View(timeout=None)
    for q, question in enumerate(record["questions"]):
        for c, choice in enumerate(question["choices"]):
            picked = question["answer"] == choice
            style = "success" if picked else "primary" if c == 0 else "secondary"
            view.add_item(discord.ui.Button(
                label=_truncate_discord_component_text(f"{question['prefix'].replace('.', ':')}{choice}", _LABEL_LIMIT),
                style=getattr(discord.ButtonStyle, style), row=q, disabled=question["answer"] is not None,
                custom_id=f"ask:{record['id']}:{q}:{c}"))
    # A finished view is sent but never stored by discord.py: taps go to on_interaction only.
    view.stop()
    return view


async def send(adapter, chat_id: str, questions: List[dict], *, source, session_key: str,
               metadata: Optional[Dict[str, Any]]) -> Optional[SendResult]:
    """Post ``questions`` with buttons. None = no buttons here, the caller asks for a typed answer."""
    owner = tap_owner(adapter, source) if enabled(adapter) else None
    if owner is None:
        return None
    record = {
        "id": uuid.uuid4().hex, "user_id": owner, "session_key": session_key,
        "questions": [{**q, "answer": None} for q in questions]}
    path = _path(adapter, record["id"])
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(atomic_json_write, path, record)  # before the send: a tap can follow at once
    result = await adapter._send_prompt(
        chat_id, metadata, lambda _channel: ({"content": _content(record), "view": _view(record)}, None),
        fail_log="ask buttons")
    if not result.success:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return None
    logger.info("[%s] ask %s posted: message=%s session=%s", adapter.name, record["id"], result.message_id, session_key)
    return result


# ── the tap ─────────────────────────────────────────────────────────────────────────────────────

async def _tell(interaction, text: str) -> None:
    try:
        await interaction.followup.send(text, ephemeral=True)
    except Exception as exc:  # noqa: BLE001 - an expired token only costs the private notice
        logger.info("ask notice not shown: %s", exc)


def _paused_notice(adapter, source) -> Optional[str]:
    """The notice the runner would refuse this turn with, read in the home it checks the pause in: the
    routed profile's for the primary bot (``_make_default_profile_message_handler``), the bot owner's
    for a secondary bot, routed or not (``_make_profile_message_handler``)."""
    from agent.estop import paused_reply
    from gateway.session_identity import identity_of
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    identity = identity_of(source)
    if identity is None:
        return paused_reply()
    token = set_hermes_home_override(
        identity.authorization_home if adapter._owner_profile else identity.runtime_home)
    try:
        return paused_reply()
    finally:
        reset_hermes_home_override(token)


async def handle_interaction(adapter, interaction) -> None:
    """``on_interaction`` listener: every interaction arrives here, only ``ask:`` buttons are ours."""
    from plugins.platforms.discord.adapter import _unauthorized

    match = _CUSTOM_ID.fullmatch(str((interaction.data or {}).get("custom_id") or ""))
    if match is None:
        return
    ask_id, q, c = match[1], int(match[2]), int(match[3])
    try:
        await interaction.response.defer()
    except Exception as exc:  # noqa: BLE001 - the answer counts even when Discord's 3 s ack was missed
        logger.warning("[%s] ask %s: tap not acknowledged: %s", adapter.name, ask_id, exc)
    if not enabled(adapter):
        await _tell(interaction, t("platform.discord.prompt.clarify_hint_text"))
        return
    # The same channel and user rules as a typed message, as they are now, not as they were at the ask.
    allowed, reason = adapter._evaluate_slash_authorization(interaction)
    status, record = (await asyncio.to_thread(_claim, adapter, ask_id, str(interaction.user.id), q)
                      if allowed else ("refused", None))
    if status != "ok" or record is None:
        logger.info("[%s] ask %s: tap by %s %s (%s)", adapter.name, ask_id, interaction.user.id, status, reason)
        await _tell(interaction, _unauthorized() if status == "refused"
                    else t("platform.discord.prompt.clarify_already_answered"))
        return
    question = record["questions"][q]
    quoted = " ".join(question["question"].split())
    # The leading quote also keeps a pick such as "/stop" from being read as a command.
    event = adapter._build_slash_event(interaction, f"> {quoted}\n\n{question['choices'][c]}")
    # Admitted above; the runner cannot look a Discord role up itself (as in _discord_message_admission).
    event.source.role_authorized = bool(adapter._allowed_role_ids)
    # This answers its own question only, never a newer prompt the session is waiting on.
    event.allow_gateway_control = False
    logger.info("[%s] ask %s: question %d answered, asked in %s, answer goes to %s",
                adapter.name, ask_id, q + 1, record["session_key"], adapter._event_session_key(event))
    # While paused the runner refuses a new turn only after the adapter accepted it: ask first.
    undelivered = _paused_notice(adapter, event.source)  # the key above pinned its identity
    if undelivered is None:
        try:
            await adapter.handle_message(event)
            delivered = event._gateway_accepted  # False when refused without raising, e.g. a full queue
        except Exception:
            logger.exception("[%s] ask %s: tap could not be delivered", adapter.name, ask_id)
            delivered = False
        if not delivered:
            undelivered = t("platform.discord.prompt.clarify_not_delivered")
    if undelivered is not None:
        logger.info("[%s] ask %s: question %d reopened, answer not delivered", adapter.name, ask_id, q + 1)
        _IN_FLIGHT.discard((ask_id, q))
        await _tell(interaction, undelivered)
        return
    record = await asyncio.to_thread(_answer, _path(adapter, ask_id), q, c)
    if record is None:
        return
    try:
        # The bot's own edit, not the interaction's: it works after the interaction token expired.
        await interaction.message.edit(content=_content(record), view=_view(record))
    except Exception as exc:  # noqa: BLE001 - message deleted; the stored answer still blocks a second tap
        logger.warning("[%s] ask %s: could not show the pick: %s", adapter.name, ask_id, exc)
