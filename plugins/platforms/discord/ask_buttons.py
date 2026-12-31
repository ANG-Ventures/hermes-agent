"""Answer buttons that last: the Discord half of ``clarify(wait=false)``.

Each question is its own message with its choices as one button row: message text always sits above ALL
buttons, so several questions in one message end up as a block of text and then a block of buttons. (Components
V2 can interleave them, but such a message has no ``content``: notifications, search and a reply's quote would lose
the question.) Records saved before that can hold several questions; they still render and take taps.

Nothing waits for the tap: it is turned into an ordinary message from the owner (question quoted, pick
below) and goes through ``handle_message`` like anything he types. Unlike the blocking prompts there is no
live ``View`` behind a button. Each ask is one JSON file under ``<HERMES_HOME>/gateway/asks`` and every connect
registers one ``on_interaction`` listener that looks the tap up there, so a gateway restart loses
nothing and nothing expires. A question answered in words is closed, buttons included: when a turn takes
the owner's reply to its message (``close_replied``), else by the agent (``clarify(close=[...])``). The record itself
lives in ``gateway/ask_store.py``, and so does the record of who tapped (``record_tap``), which is written before the
answer is delivered: an agent acting on the answer at once must find it.

A tap on an irreversible question answers nothing yet: it shows who tapped, and nobody else, the pick with Confirm and
Cancel. The confirm button is an ``ask:`` button too, so it passes every check the first tap passed.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from agent.i18n import t
from gateway import ask_store
from gateway.platforms.base import ConversationStoreUnavailable, SendResult
from gateway.session_identity import replace_source

logger = logging.getLogger(__name__)

# The last part is on Confirm (the id of the question's message) and Cancel ("no") only.
_CUSTOM_ID = re.compile(r"ask:([0-9a-f]{32}):(\d):(\d)(?::(\d+|no))?")
_MESSAGE_LIMIT = 2000
_LABEL_LIMIT = 80
_IN_FLIGHT: set[tuple[str, int]] = set()  # (ask id, question) whose answer is on its way to the session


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
    try:
        if owner != user_id and (adapter._source_session_key(replace_source(source, user_id=owner))
                                 != adapter._source_session_key(source)):
            return None
    except ConversationStoreUnavailable:
        return None  # the question goes out all the same, to be answered in words
    return owner


# ── store ───────────────────────────────────────────────────────────────────────────────────────

def _path(adapter, ask_id: str) -> Path:
    return adapter._asks_dir / f"{ask_id}.json"


def _claim(adapter, ask_id: str, user_id: str, q: int) -> tuple[str, Optional[dict]]:
    """Take question ``q`` for this tap: ``("ok" | "refused" | "answered", record)``. A claim lives in
    memory until the answer is delivered (``_answer``) or given back (``_IN_FLIGHT.discard``)."""
    with ask_store.LOCK:
        record = ask_store.load(_path(adapter, ask_id))
        if record is None:
            return "answered", None
        if user_id != record["user_id"] or user_id != (_configured_owner(adapter) or user_id):
            return "refused", record
        if not ask_store.is_open(record["questions"][q]) or (ask_id, q) in _IN_FLIGHT:
            return "answered", record
        _IN_FLIGHT.add((ask_id, q))
        return "ok", record


def _answer(path: Path, q: int, c: int) -> Optional[dict]:
    """Store a delivered answer and return the record; the file goes with its last open question."""
    with ask_store.LOCK:
        record = ask_store.load(path)
        if record is None:
            return None
        question = record["questions"][q]
        question["answer"] = question["choices"][c]
        ask_store.write_or_drop(path, record)
        _IN_FLIGHT.discard((record["id"], q))
        return record


def _close_replied(adapter, message_id: str, user_id: str) -> Optional[dict]:
    """Close the question whose message ``user_id`` replied to, and return its record."""
    with ask_store.LOCK:
        for path, record in ask_store.records(adapter._asks_dir):
            if record is not None and record.get("message_id") == message_id and record["user_id"] == user_id:
                for question in record["questions"]:
                    question["closed_at"] = time.time()
                ask_store.write_or_drop(path, record)
                return record
    return None


def _save_message(path: Path, channel_id: str, message_id: str) -> None:
    """Note where the question was posted, so that it can be redrawn without a tap."""
    with ask_store.LOCK:
        record = ask_store.load(path)
        if record is not None:  # None: tapped already
            ask_store.write(path, {**record, "channel_id": channel_id, "message_id": message_id})


# ── rendering ───────────────────────────────────────────────────────────────────────────────────

def _content(record: dict) -> str:
    blocks = []
    for question in record["questions"]:
        text = ask_store.card_text(question)
        if question["answer"] is not None:
            text += "\n" + t("gateway.clarify.answered", response=question["answer"])
        elif question.get("closed_at"):
            text += "\n" + t("gateway.clarify.closed")
        blocks.append(text)
    return "\n\n".join(blocks)[:_MESSAGE_LIMIT]


def _lasting_view(buttons: list[dict]):
    from plugins.platforms.discord.adapter import _truncate_discord_component_text, discord

    ui, styles = discord.ui, discord.ButtonStyle  # ty: ignore[missing-attribute]  # None only without discord.py
    view = ui.View(timeout=None)
    for button in buttons:
        view.add_item(ui.Button(**{
            **button, "label": _truncate_discord_component_text(button["label"], _LABEL_LIMIT),
            "style": getattr(styles, button["style"])}))
    # A finished view is sent but never stored by discord.py: taps go to on_interaction only.
    view.stop()
    return view


def _view(record: dict):
    buttons = []
    for q, question in enumerate(record["questions"]):
        number = question["prefix"].replace(".", ":") if len(record["questions"]) > 1 else ""
        for c, choice in enumerate(question["choices"]):
            picked = question["answer"] == choice
            style = "success" if picked else "primary" if c == 0 else "secondary"
            buttons.append({
                "label": f"{number}{ask_store.option_mark(c)}. {choice}", "style": style, "row": q,
                "disabled": not ask_store.is_open(question), "custom_id": f"ask:{record['id']}:{q}:{c}"})
    return _lasting_view(buttons)


async def redraw(adapter, records: list[dict]) -> None:
    """Show the state of ``records`` on the messages they were posted as."""
    for record in records:
        try:
            channel = await adapter._resolve_channel(record["channel_id"])
            await channel.get_partial_message(int(record["message_id"])).edit(content=_content(record), view=_view(record))
        except Exception:  # health: allow BLE001 -- the question is closed already; only its picture is stale
            logger.warning("[%s] ask %s: could not show that it is closed", adapter.name, record["id"], exc_info=True)


def close_replied(adapter, event) -> None:
    """A turn took the owner's reply to a question, typed or by voice: its buttons are done."""
    task = asyncio.create_task(_settle_reply(adapter, str(event.reply_to_message_id), str(event.sender_id() or "")))
    adapter._background_tasks.add(task)
    task.add_done_callback(adapter._background_tasks.discard)


async def _settle_reply(adapter, message_id: str, user_id: str) -> None:
    try:
        record = await asyncio.to_thread(_close_replied, adapter, message_id, user_id)
    except OSError:
        logger.exception("[%s] the question in message %s could not be closed by a reply", adapter.name, message_id)
        return
    if record is not None:
        logger.info("[%s] ask %s: closed by a reply", adapter.name, record["id"])
        await redraw(adapter, [record])


async def send(adapter, chat_id: str, question: dict, *, source, session_key: str,
               metadata: Optional[dict[str, Any]]) -> Optional[SendResult]:
    """Post ``question`` with its buttons. None = no buttons here, the caller asks for a typed answer."""
    from plugins.platforms.discord.adapter import _prompt_target_id

    owner = tap_owner(adapter, source) if enabled(adapter) else None
    if owner is None:
        return None
    record = ask_store.new_record([question], user_id=owner, session_key=session_key)
    path = _path(adapter, record["id"])
    await asyncio.to_thread(ask_store.write, path, record)  # before the send: a tap can follow at once
    result = await adapter._send_prompt(
        chat_id, metadata, lambda _channel: ({"content": _content(record), "view": _view(record)}, None),
        fail_log="ask buttons")
    if not result.success:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return None
    try:
        await asyncio.to_thread(_save_message, path, str(_prompt_target_id(chat_id, metadata)), str(result.message_id))
    except OSError:  # it is posted and takes taps; raising would drop the questions after it
        logger.exception("[%s] ask %s: message id not saved, so a reply cannot close it", adapter.name, record["id"])
    logger.info("[%s] ask %s posted: message=%s session=%s", adapter.name, record["id"], result.message_id, session_key)
    return result


# ── the tap ─────────────────────────────────────────────────────────────────────────────────────

async def _tell(interaction, text: str, **extra: Any) -> None:
    try:
        await interaction.followup.send(text, ephemeral=True, **extra)
    except Exception as exc:
        logger.info("ask notice not shown: %s", exc)


async def _ask_to_confirm(interaction, record: dict, q: int, c: int) -> None:
    """The second step of an irreversible question, shown to who tapped only."""
    question, mark = record["questions"][q], ask_store.option_mark(c)
    choice = question["choices"][c]
    button = f"ask:{record['id']}:{q}:{c}"
    view = _lasting_view([
        {"label": t("platform.discord.prompt.clarify_confirm", choice=f"{mark}: {choice}"), "style": "danger",
         "custom_id": f"{button}:{interaction.message.id}"},
        {"label": t("platform.discord.slash_confirm.cancel"), "style": "secondary", "custom_id": f"{button}:no"}])
    text = [t("gateway.clarify.problem", number=question["prefix"], question=question["question"]),
            t("gateway.clarify.option_line", index=mark, choice=choice)]
    await _tell(interaction, "\n".join(text), view=view)


async def _drop_confirm(interaction) -> None:
    try:
        await interaction.delete_original_response()
    except Exception:
        logger.info("ask confirm step not removed", exc_info=True)


async def record_tap(asks_dir: Path, interaction, *, ref: str, ask_id: str, number: int, question: str, choice: str,
                     choice_index: int, session_key: str, message_id: Any = None) -> None:
    """Save who tapped. A failed save does not hold the answer back; it only proves nothing afterwards.
    ``message_id``: the question's message, when the button was on another one (Confirm)."""
    tap = ask_store.Tap(
        platform="discord", ref=ref, ask_id=ask_id, question_number=number, question=question, choice=choice,
        choice_index=choice_index, tapped_by=str(interaction.user.id), tapped_at=interaction.created_at.timestamp(),
        interaction_id=str(interaction.id), channel_id=str(interaction.channel_id),
        message_id=str(message_id or interaction.message.id), session_key=session_key)
    try:
        await asyncio.to_thread(ask_store.save_tap, asks_dir, tap)
    except OSError:
        logger.exception("ask %s: who tapped could not be saved", ask_id)
        await void_tap(asks_dir, ref)  # an earlier tap's record must not stand for this one


async def void_tap(asks_dir: Path, ref: str) -> None:
    """Take back ``record_tap``: the answer did not reach the session."""
    try:
        await asyncio.to_thread(ask_store.void_tap, asks_dir, ref)
    except OSError:
        logger.exception("ask %s: the record of an undelivered tap could not be removed", ref)


def _paused_notice(source) -> Optional[str]:
    """The notice the runner would refuse this turn with, read in the home it checks the pause in: the
    routed profile's, for the primary bot and for a secondary bot (``_routed_runtime_home``)."""
    from agent.estop import paused_reply
    from gateway.session_identity import identity_of
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    identity = identity_of(source)
    if identity is None:
        return paused_reply()
    token = set_hermes_home_override(identity.runtime_home)
    try:
        return paused_reply()
    finally:
        reset_hermes_home_override(token)


def _refusal(adapter, event) -> Optional[str]:
    """Why the runner would drop this tap, else None. It decides only after the adapter accepted the event, too late
    to keep the question open, so ask first. A drain or a full gateway refuses only a new turn: behind a running one
    the tap waits like any message."""
    notice = _paused_notice(event.source)
    runner = adapter.gateway_runner
    if notice is not None or runner is None:
        return notice
    key = adapter._event_session_key(event)
    draining = (runner._draining or runner._external_drain_active) and not runner._is_session_running(key)
    if runner._mute_drops(event) or draining or runner._active_session_limit_message(key) is not None:
        return t("platform.discord.prompt.clarify_not_delivered")
    return None


async def handle_interaction(adapter, interaction) -> None:
    """``on_interaction`` listener: every interaction arrives here, only ``ask:`` buttons are ours."""
    from plugins.platforms.discord.adapter import _unauthorized

    match = _CUSTOM_ID.fullmatch(str((interaction.data or {}).get("custom_id") or ""))
    if match is None:
        return
    ask_id, q, c, step = match[1], int(match[2]), int(match[3]), match[4]
    try:
        await interaction.response.defer()
    except Exception as exc:
        logger.warning("[%s] ask %s: tap not acknowledged: %s", adapter.name, ask_id, exc)
    if step == "no":
        await _drop_confirm(interaction)
        return
    message = interaction.channel.get_partial_message(int(step)) if step else interaction.message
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
    if question["irreversible"] and step is None:
        _IN_FLIGHT.discard((ask_id, q))  # nothing is answered yet
        await _ask_to_confirm(interaction, record, q, c)
        return
    quoted = " ".join(question["question"].split())
    # The leading quote also keeps a pick such as "/stop" from being read as a command.
    event = adapter._build_slash_event(interaction, f"> {quoted}\n\n{question['choices'][c]}")
    # Admitted above; the runner cannot look a Discord role up itself (as in _discord_message_admission).
    event.source.role_authorized = bool(adapter._allowed_role_ids)
    # This answers its own question only, never a newer prompt the session is waiting on.
    event.allow_gateway_control = False
    try:
        key = adapter._event_session_key(event)
    except ConversationStoreUnavailable:
        key = None  # told below, to who tapped: the question stays open, there is nothing to send again
    logger.info("[%s] ask %s: question %d answered, asked in %s, answer goes to %s",
                adapter.name, ask_id, q + 1, record["session_key"], key)
    undelivered = (t("platform.discord.prompt.clarify_not_delivered") if key is None
                   else _refusal(adapter, event))  # the key above pinned its identity
    if undelivered is None:
        ref = ask_store.question_ref(record, q)
        await record_tap(adapter._asks_dir, interaction, ref=ref, ask_id=ask_id, number=q + 1,
                         question=question["question"], choice=question["choices"][c], choice_index=c,
                         session_key=record["session_key"], message_id=message.id)
        try:
            await adapter.handle_message(event)
            delivered = event._gateway_accepted  # False when refused without raising, e.g. a full queue
        except Exception:
            logger.exception("[%s] ask %s: tap could not be delivered", adapter.name, ask_id)
            delivered = False
        if not delivered:
            await void_tap(adapter._asks_dir, ref)  # before the question can be tapped again
            undelivered = t("platform.discord.prompt.clarify_not_delivered")
    if undelivered is not None:
        logger.info("[%s] ask %s: question %d reopened, answer not delivered", adapter.name, ask_id, q + 1)
        _IN_FLIGHT.discard((ask_id, q))
        await _tell(interaction, undelivered)
        return
    if step:
        await _drop_confirm(interaction)
    record = await asyncio.to_thread(_answer, _path(adapter, ask_id), q, c)
    if record is None:
        return
    try:
        # The bot's own edit, not the interaction's: it works after the interaction token expired.
        await message.edit(content=_content(record), view=_view(record))
    except Exception as exc:
        logger.warning("[%s] ask %s: could not show the pick: %s", adapter.name, ask_id, exc)
