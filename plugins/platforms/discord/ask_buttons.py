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
the owner's reply to its message, else by the agent (``clarify(close=[...])``). What every platform shares (who may tap,
the claim, the delivery) is ``gateway/ask_taps.py``. The record itself lives in ``gateway/ask_store.py``, and so does the
record of who tapped, which is written before the answer is delivered: an agent acting on it at once must find it.

A tap on an irreversible question answers nothing yet: it shows who tapped, and nobody else, the pick with Confirm and
Cancel. The confirm button is an ``ask:`` button too, so it passes every check the first tap passed.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

from agent.i18n import t
from gateway import ask_store, ask_taps
from gateway.platforms.base import SendResult

logger = logging.getLogger(__name__)

# The last part is on Confirm (the id of the question's message) and Cancel ("no") only.
_CUSTOM_ID = re.compile(r"ask:([0-9a-f]{32}):(\d):(\d)(?::(\d+|no))?")
MESSAGE_IDS_PER_CHAT = False  # a message id names one message on all of Discord
_MESSAGE_LIMIT = 2000
_LABEL_LIMIT = 80


# ── rendering ───────────────────────────────────────────────────────────────────────────────────

def _content(record: dict) -> str:
    return "\n\n".join(ask_store.settled_text(question) for question in record["questions"])[:_MESSAGE_LIMIT]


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


async def send(adapter, chat_id: str, question: dict, *, source, session_key: str,
               metadata: Optional[dict[str, Any]]) -> Optional[SendResult]:
    """Post ``question`` with its buttons. None = no buttons here, the caller asks for a typed answer."""
    from plugins.platforms.discord.adapter import _prompt_target_id

    owner = ask_taps.tap_owner(adapter, source) if ask_taps.enabled(adapter) else None
    if owner is None:
        return None
    record = ask_store.new_record([question], user_id=owner, session_key=session_key)
    path = ask_taps.record_path(adapter, record["id"])
    await asyncio.to_thread(ask_store.write, path, record)  # before the send: a tap can follow at once
    result = await adapter._send_prompt(
        chat_id, metadata, lambda _channel: ({"content": _content(record), "view": _view(record)}, None),
        fail_log="ask buttons")
    if not result.success:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return None
    try:
        await asyncio.to_thread(ask_taps.save_message, path, str(_prompt_target_id(chat_id, metadata)), str(result.message_id))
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


def tap_record(interaction, *, ref: str, ask_id: str, number: int, question: str, choice: str,
               choice_index: int, session_key: str, message_id: Any = None) -> ask_store.Tap:
    """Who tapped. ``message_id``: the question's message, when the button was on another one (Confirm)."""
    return ask_store.Tap(
        platform="discord", ref=ref, ask_id=ask_id, question_number=number, question=question, choice=choice,
        choice_index=choice_index, tapped_by=str(interaction.user.id), tapped_at=interaction.created_at.timestamp(),
        interaction_id=str(interaction.id), channel_id=str(interaction.channel_id),
        message_id=str(message_id or interaction.message.id), session_key=session_key)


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
    if not ask_taps.enabled(adapter):
        await _tell(interaction, t("platform.discord.prompt.clarify_hint_text"))
        return
    # The same channel and user rules as a typed message, as they are now, not as they were at the ask.
    allowed, reason = adapter._evaluate_slash_authorization(interaction)
    status, record = (await asyncio.to_thread(ask_taps.claim, adapter, ask_id, str(interaction.user.id), q)
                      if allowed else ("refused", None))
    if status != "ok" or record is None:
        logger.info("[%s] ask %s: tap by %s %s (%s)", adapter.name, ask_id, interaction.user.id, status, reason)
        await _tell(interaction, _unauthorized() if status == "refused"
                    else t("platform.discord.prompt.clarify_already_answered"))
        return
    question = record["questions"][q]
    if question["irreversible"] and step is None:
        ask_taps.IN_FLIGHT.discard((ask_id, q))  # nothing is answered yet
        await _ask_to_confirm(interaction, record, q, c)
        return
    event = adapter._build_slash_event(interaction, ask_taps.tap_text(question, c))
    # Admitted above; the runner cannot look a Discord role up itself (as in _discord_message_admission).
    event.source.role_authorized = bool(adapter._allowed_role_ids)
    undelivered = await ask_taps.deliver(adapter, event, record, q, tap_record(
        interaction, ref=ask_store.question_ref(record, q), ask_id=ask_id, number=q + 1, question=question["question"],
        choice=question["choices"][c], choice_index=c, session_key=record["session_key"], message_id=message.id))
    if undelivered is not None:
        await _tell(interaction, undelivered)
        return
    if step:
        await _drop_confirm(interaction)
    record = await asyncio.to_thread(ask_taps.answer, ask_taps.record_path(adapter, ask_id), q, c)
    if record is None:
        return
    try:
        # The bot's own edit, not the interaction's: it works after the interaction token expired.
        await message.edit(content=_content(record), view=_view(record))
    except Exception as exc:
        logger.warning("[%s] ask %s: could not show the pick: %s", adapter.name, ask_id, exc)
