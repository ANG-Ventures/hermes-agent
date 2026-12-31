"""Answer buttons that last: the Telegram half of ``clarify(wait=false)``.

Each question is its own message with one full-width button per choice under it; the message holds the full text, because
a phone cuts a long button. A tap is found by the question's id in its ``callback_data``, never by a state this process
holds, so it works after a restart. Telegram may send a tap without its message (private topics) or, on an old message,
without the topic it is in: the chat a tap belongs to is therefore saved with the question. Who may tap, the delivery as
an ordinary message and the closing by a reply are ``gateway/ask_taps.py``.

A question marked irreversible gets no buttons: it is answered in words.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from typing import Any, Optional

from agent.i18n import t
from gateway import ask_store, ask_taps
from gateway.platforms.base import ConversationStoreUnavailable, MessageEvent, MessageType, SendResult, unauthorized_action_notice
from plugins.platforms.telegram.callback_answer import TOAST_LIMIT, answer_or_note
from plugins.platforms.telegram.telegram_context import channel_inputs
from plugins.platforms.telegram.telegram_ids import normalize_telegram_chat_id

logger = logging.getLogger(__name__)

MESSAGE_IDS_PER_CHAT = True  # every chat counts its messages from 1
_CALLBACK_DATA = re.compile(r"ask:([0-9a-f]{32}):(\d)")
_CHAT_FIELDS = ("chat_id", "chat_name", "chat_type", "thread_id")


def _html(record: dict) -> str:
    return html.escape(ask_store.settled_text(record["questions"][0]))


def _keyboard(record: dict) -> Any:
    from plugins.platforms.telegram.adapter import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{ask_store.option_mark(c)}. {choice}", callback_data=f"ask:{record['id']}:{c}")]
        for c, choice in enumerate(record["questions"][0]["choices"])])


def _same_session(adapter, source, chat: dict, owner: str) -> bool:
    """Whether a tap would answer the session that asks; a group can be keyed by more than is saved here."""
    try:
        return (adapter._source_session_key(adapter.build_source(**chat, user_id=owner))
                == adapter._source_session_key(source))
    except ConversationStoreUnavailable:
        return False


async def send(adapter, chat_id: str, question: dict, *, source, session_key: str,
               metadata: Optional[dict[str, Any]]) -> Optional[SendResult]:
    """Post ``question`` with its buttons. None = no buttons here, the caller asks for a typed answer."""
    if question["irreversible"] or not ask_taps.enabled(adapter):
        return None
    owner = ask_taps.tap_owner(adapter, source)
    chat = {name: getattr(source, name) for name in _CHAT_FIELDS}
    if owner is None or not _same_session(adapter, source, chat, owner):
        return None
    record = ask_store.new_record([question], user_id=owner, session_key=session_key)
    record["chat"] = chat
    path = ask_taps.record_path(adapter, record["id"])
    await asyncio.to_thread(ask_store.write, path, record)  # before the send: a tap can follow at once
    result = await adapter._send_prompt(
        "ask buttons", chat_id, metadata, lambda: (_html(record), _keyboard(record), None), parse_mode="HTML",
        thread_id=adapter._metadata_thread_id(metadata), reply_to_mode=adapter._reply_to_mode)
    if not result.success:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return None
    try:
        await asyncio.to_thread(ask_taps.save_message, path, str(chat_id), str(result.message_id))
    except OSError:  # it is posted and takes taps; raising would drop the questions after it
        logger.exception("[%s] ask %s: message id not saved, so a reply cannot close it", adapter.name, record["id"])
    logger.info("[%s] ask %s posted: message=%s", adapter.name, record["id"], result.message_id)
    return result


async def redraw(adapter, records: list[dict]) -> None:
    """Show how the questions of ``records`` ended, without their buttons."""
    for record in records:
        try:
            await adapter._bot.edit_message_text(
                chat_id=normalize_telegram_chat_id(record["chat"]["chat_id"]), message_id=int(record["message_id"]),
                text=_html(record), parse_mode="HTML", reply_markup=None)
        except Exception:  # health: allow BLE001 -- the question is settled already; only its picture is stale
            logger.warning("[%s] ask %s: could not show how it ended", adapter.name, record["id"], exc_info=True)


async def _tell(adapter, query, text: str) -> None:
    try:
        await answer_or_note(adapter, query, text[:TOAST_LIMIT])
    except Exception:  # health: allow BLE001 -- a notice that fails must not undo or repeat the answer
        logger.warning("[%s] ask notice not shown", adapter.name, exc_info=True)


async def handle_tap(adapter, query, data: str, _cb: dict[str, Any]) -> None:
    """``ask:<id>:<choice>``: hand the pick to the session that asked."""
    match = _CALLBACK_DATA.fullmatch(data)
    record = await asyncio.to_thread(ask_store.load, ask_taps.record_path(adapter, match[1])) if match else None
    answered = t("platform.telegram.slash_confirm.already_resolved")
    if match is None or record is None:
        await _tell(adapter, query, answered)
        return
    if not ask_taps.enabled(adapter):
        await _tell(adapter, query, t("gateway.clarify.hint_single"))
        return
    ask_id, c, chat, user = match[1], int(match[2]), record["chat"], query.from_user
    topic, skill, channel_prompt = channel_inputs(adapter, str(chat["chat_id"]), chat["chat_type"], chat["thread_id"])
    source = adapter.build_source(**chat, chat_topic=topic, user_id=str(user.id), user_name=user.full_name)
    # The same chat and user rules as a typed message, as they are now, not as they were at the ask.
    refusal = unauthorized_action_notice(adapter.platform)[:TOAST_LIMIT]
    if not await adapter._callback_authorized(query, {**chat, "user_name": user.first_name}, refusal):
        return
    status = "refused" if await adapter.chat_refusal(source) else None
    if status is None:
        status, record = await asyncio.to_thread(ask_taps.claim, adapter, ask_id, str(user.id), 0)
    if status != "ok" or record is None:
        logger.info("[%s] ask %s: tap %s", adapter.name, ask_id, status)
        await _tell(adapter, query, refusal if status == "refused" else answered)
        return
    question = record["questions"][0]
    message_id = str(record.get("message_id") or getattr(query.message, "message_id", None) or "")
    # No ``message_id``: the owner sent no message a later check could look up. The answer still goes under the question.
    event = MessageEvent(text=ask_taps.tap_text(question, c), message_type=MessageType.TEXT, source=source,
                         user_id=source.user_id, user_name=source.user_name, reply_to_message_id=message_id or None,
                         auto_skill=skill, channel_prompt=channel_prompt)
    undelivered = await ask_taps.deliver(adapter, event, record, 0, ask_store.Tap(
        platform="telegram", ref=ask_store.question_ref(record, 0), ask_id=ask_id, question_number=1,
        question=question["question"], choice=question["choices"][c], choice_index=c, tapped_by=str(user.id),
        tapped_at=time.time(),  # Telegram does not say when a button was tapped
        interaction_id=str(query.id), channel_id=str(chat["chat_id"]), message_id=message_id,
        session_key=record["session_key"]))
    if undelivered is not None:
        await _tell(adapter, query, undelivered)
        return
    settled = await asyncio.to_thread(ask_taps.answer, ask_taps.record_path(adapter, ask_id), 0, c)
    await _tell(adapter, query, t("gateway.clarify.answered", response=question["choices"][c]))
    if settled is not None and message_id:
        await redraw(adapter, [{**settled, "message_id": message_id}])
