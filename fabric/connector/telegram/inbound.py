"""Telegram's inbound side: our Telegram adapter, with its events sent to a session host instead of a local agent.

The adapter keeps everything it does before a turn: polling and its recovery, admission, mention rules, topics,
downloads, joining split texts and albums, and its rules for messages sent while nobody read. Its last step,
``handle_message``, is replaced, and Telegram's offset waits for the session host (``offsets``).

A holder that restarts reads again from the oldest update no host had acknowledged. What a host did acknowledge
after that one comes to it twice, and its relay adapter drops it by message id.

Not carried: group messages the bot was not addressed in, which the native adapter can keep in the session's store
(``observe_unmentioned_group_messages``). The holder has no such store. And without a gateway's pairing list, a tap is
taken only from users the bot's own allowlists name, unless the holder sets ``adapter.set_authorization_check``.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from agent.i18n import t
from fabric.connector.buffer import Buffer
from fabric.connector.core.contract import CONTRACT_VERSION, FrameTooLarge, encode_frame, event_to_wire
from fabric.connector.discord.inbound import InboundEvent
from fabric.connector.ownership import ChatOwnership
from fabric.connector.telegram.offsets import UpdateOffsets
from gateway.config import Platform
from gateway.platforms.base import _thread_metadata_for_source, unauthorized_action_notice
from gateway.platforms.event import MessageEvent, MessageType
from gateway.relay.adapter_discord_interaction import RelayDiscordInteractionMixin
from gateway.relay.descriptor import CapabilityDescriptor

logger = logging.getLogger(__name__)

TOO_LARGE_LINE = "This message is too large to pass on, so it was not read. Send it in smaller parts, or as a file."


def telegram_descriptor(max_message_length: int, supported_ops: Iterable[str]) -> CapabilityDescriptor:
    """What a session host may ask of Telegram. *supported_ops* must not be empty: a host reads an empty list as the
    legacy set (send, edit, typing, follow_up). No draft streaming: Telegram has it in private chats only, and the
    descriptor speaks for every chat."""
    ops = tuple(supported_ops)
    if not ops:
        raise ValueError("name the operations the outbound side implements")
    return CapabilityDescriptor(
        contract_version=CONTRACT_VERSION, platform="telegram", label="Telegram",
        max_message_length=max_message_length, supports_draft_streaming=False, supports_edit=True,
        supports_threads=True, markdown_dialect="markdown_v2", len_unit="utf16", emoji="✈️", supported_ops=ops)


class _Buffer(Buffer):
    """The holder's buffer, telling *acknowledged* which event a session host has taken. It never overflows: Telegram
    hands out no more than a window of updates past the oldest one here."""

    def __init__(self, acknowledged: Callable[[Mapping[str, Any]], None]) -> None:
        super().__init__()
        self._acknowledged = acknowledged

    def ack(self, buffer_id: str) -> bool:
        entry = self.get(buffer_id)
        if entry is not None:
            self._acknowledged(entry.event)
        return super().ack(buffer_id)


class TelegramInbound:
    """Redirects *adapter* (a ``TelegramAdapter`` built from the bot's own platform config) to *ownership*, whose
    buffer it replaces. Build it before ``adapter.connect``. *share_file* is :meth:`ConnectorServer.share_file`."""

    def __init__(self, adapter: Any, share_file: Callable[[str], str], ownership: ChatOwnership) -> None:
        self._adapter, self._share_file, self._ownership = adapter, share_file, ownership
        self.offsets = UpdateOffsets(self._batching)
        ownership.buffer = _Buffer(lambda wire: self.offsets.acknowledged(id(wire)))
        self._native_tap, self._app = adapter._handle_callback_query, None
        adapter.handle_message, adapter._handle_callback_query = self._take, self._on_tap
        adapter._start_webhook_mode = self._refuse_webhook
        adapter._drop_pending_on_cold_boot = False  # what waits at Telegram is what nobody has acknowledged
        # The adapter notes an update as done when it hands it over, and drops it when it comes again. That must not
        # outlive this process: the next holder has to take what was handed over and never acknowledged.
        adapter._update_receipt_dir = Path(tempfile.mkdtemp(prefix="connector-telegram-"))
        self._hold_offset()
        self._follow_updates()

    # -- the offset ---------------------------------------------------------------------------------------------------
    def _batching(self) -> bool:
        """Does the adapter hold input that is in no event of ours yet?"""
        adapter = self._adapter
        replay = adapter._held_inbound_redispatch_task
        return bool(adapter._pending_text_batches or adapter.holds_unadmitted_input()
                    or (replay is not None and not replay.done()))

    def _hold_offset(self) -> None:
        # Beneath the adapter's own instrument, which counts what Telegram gives against what it dispatches.
        instrument = self._adapter._instrument_polling_request
        self._adapter._instrument_polling_request = lambda request: instrument(self.offsets.hold(request))
        # The adapter takes updates that stay queued at Telegram for a dead reader, and starts polling anew. While we
        # keep some there it must not count them; that reading itself goes on is checked apart from this.
        probe = self._adapter._probe_pending_updates

        async def probe_unless_holding(bot: Any, timeout: float) -> bool:
            return await probe(None if self.offsets.holding else bot, timeout)
        self._adapter._probe_pending_updates = probe_unless_holding

    def _follow_updates(self) -> None:
        """Follow each update through the application the adapter connects, where it wires its plugins' handlers."""
        wire = self._adapter._wire_plugin_handlers
        offsets = self.offsets

        def wire_and_follow(app: Any = None) -> None:
            wire(app)
            if app is None or app is self._app:  # called again when a plugin loads later
                return
            self._app = app

            class FollowedApplication(type(app)):
                __slots__ = ()

                async def process_update(self, update: Any) -> None:
                    chat = getattr(update, "effective_chat", None)
                    offsets.begin(update.update_id, str(chat.id) if chat else "")
                    try:
                        await super().process_update(update)
                    except BaseException:
                        offsets.forget(update.update_id)
                        raise
                    offsets.end(update.update_id)

            app.__class__ = FollowedApplication
        self._adapter._wire_plugin_handlers = wire_and_follow

    @staticmethod
    async def _refuse_webhook(*_: Any, **__: Any) -> None:
        raise RuntimeError("the connector reads Telegram by polling: a webhook has no offset to hold back. "
                           "Unset TELEGRAM_WEBHOOK_URL")

    # -- events -------------------------------------------------------------------------------------------------------
    async def _take(self, event: MessageEvent) -> None:
        adapter, source = self._adapter, event.source
        event._gateway_accepted = False
        adapter._accept_update()
        if adapter._drop_unresolved(event):
            return
        key = adapter._event_session_key(event)
        wire = event_to_wire(event, self._share_file)
        try:
            encode_frame({"type": "inbound", "event": wire, "bufferId": "0" * 20})
        except FrameTooLarge as too_large:  # no link can ever carry it
            logger.error("connector: Telegram message %s is dropped: %s", event.message_id, too_large)
            return await self._say_too_large(event)
        self.offsets.hand(id(wire), str(source.chat_id), event.platform_update_id)
        try:
            await self._ownership.take(InboundEvent(key, event, wire))
        except Exception:
            logger.error("connector: Telegram message %s was not handed over", event.message_id)
            raise
        event._gateway_accepted = True

    async def _say_too_large(self, event: MessageEvent) -> None:
        said = await self._adapter.send(event.source.chat_id, TOO_LARGE_LINE, reply_to=event.message_id,
                                        metadata=_thread_metadata_for_source(event.source, event.message_id))
        if not said.success:
            logger.error("connector: the sender of %s was not told: %s", event.message_id, said.error)

    # -- buttons ------------------------------------------------------------------------------------------------------
    async def _on_tap(self, update: Any, context: Any) -> None:
        """A tap on one of our buttons becomes an inbound event with ``prompt_response``; the host that asked checks
        who may answer, and says so in the chat. Every other button is the adapter's own."""
        adapter, query = self._adapter, update.callback_query
        tapped = RelayDiscordInteractionMixin._decode_prompt_token(str(query.data or ""))
        if tapped is None:
            return await self._native_tap(update, context)
        query = adapter._dm_prompt_index.track(query, adapter._bot)  # a tap in a private topic may name no message
        message = query.message
        if message is None:
            return await self._answer_tap(query, t("platform.telegram.slash_confirm.already_resolved"))
        if not await adapter._callback_authorized(
                query, adapter._callback_ctx(query), unauthorized_action_notice(Platform.TELEGRAM)):
            return
        chat, user = message.chat, query.from_user
        source = adapter.build_source(
            chat_id=str(chat.id), chat_name=chat.title or chat.full_name,
            chat_type=adapter._gateway_chat_type(chat, is_forum=False), user_id=str(user.id),
            user_name=user.full_name, thread_id=adapter._effective_message_thread_id(message),
            message_id=str(message.message_id))
        event = MessageEvent(
            text=f"/{tapped[1]}", message_type=MessageType.COMMAND, source=source, raw_message=query,
            message_id=str(query.id), platform_update_id=update.update_id, user_id=source.user_id,
            user_name=source.user_name, prompt_response={
                "prompt_id": tapped[0], "option_id": tapped[1], "prompt_message_id": str(message.message_id)})
        try:
            await adapter.handle_message(event)
        except Exception:  # whatever kept it from the host, the user must hear of it
            logger.exception("connector: tap on %s not delivered", tapped[0])
        await self._answer_tap(
            query, None if event._gateway_accepted else t("platform.discord.prompt.clarify_not_delivered"))

    @staticmethod
    async def _answer_tap(query: Any, text: str | None) -> None:
        try:
            await query.answer(text=text)
        except Exception as exc:  # health: allow BLE001 -- it only stops the button's spinner
            logger.info("connector: tap not answered: %s", exc)
