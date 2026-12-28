"""Telegram's inbound side: our Telegram adapter, with its events sent to a session host instead of a local agent.

The adapter keeps everything it does before a turn: polling and its recovery, admission, mention rules, topics,
downloads, joining split texts and albums, and its rules for messages sent while nobody read. Its last step,
``handle_message``, is replaced, and Telegram's offset waits for the session host (``offsets``).

A holder that restarts reads again from the oldest update no host had acknowledged. What a host did acknowledge
after that one comes to it twice, and its relay adapter drops it by message id. The adapter may join other messages
the second time, and an edit has its message's id, so such an event gets an id of its own (:func:`_wire_id`).

Not carried: group messages the bot was not addressed in, which the native adapter can keep in the session's store
(``observe_unmentioned_group_messages``). The holder has no such store.

A session host takes what comes over the relay as already checked, so who may talk to the bot is decided here, by the
gateway's own rules read from the holder's profile (:class:`_Senders`). Anyone else is dropped without an answer: the
holder gives out no pairing codes.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from typing import Any, Callable, Iterable, Mapping, Optional
from weakref import WeakValueDictionary

from agent.i18n import t
from fabric.connector.buffer import Buffer
from fabric.connector.core.contract import CONTRACT_VERSION, FrameTooLarge, encode_frame, event_to_wire
from fabric.connector.discord.inbound import InboundEvent
from fabric.connector.ownership import ChatOwnership
from fabric.connector.telegram import offsets as offsets_module
from fabric.connector.telegram.offsets import UpdateOffsets
from gateway.authz_mixin import GatewayAuthorizationMixin
from gateway.config import GatewayConfig, Platform
from gateway.pairing import PairingStore
from gateway.platforms.base import _thread_metadata_for_source, unauthorized_action_notice
from gateway.platforms.event import MessageEvent, MessageType
from gateway.relay.adapter_discord_interaction import RelayDiscordInteractionMixin
from gateway.relay.descriptor import CapabilityDescriptor
from gateway.session import SessionSource

logger = logging.getLogger(__name__)

#: Between a Telegram message id and the mark that tells two events with that id apart.
ID_MARK = "~"
#: The waits before a message whose file could not be shared is tried again.
SHARE_AGAIN_S = (0.5, 2.0)
#: The longest flood wait an answer is held for. Its update is kept at Telegram meanwhile, and all after it.
FLOOD_WAIT_MAX_S = 60.0
NOT_SHARED_LINE = "The file in this message could not be passed on, so the message was not read. Please send it again."
TOO_LARGE_LINE = "This message is too large to pass on, so it was not read. Send it in smaller parts, or as a file."
#: For what the adapter's own rules call too old to act on (``pending_command_max_age_seconds`` and its like).
#: An earlier holder may have passed it on: Telegram gives out again all that came after the oldest update still owed.
TOO_LATE_LINE = ("This was sent before I was connected and is too old to act on now. It may already have been carried out: "
                 "check before you send it again.")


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


class _JoinedEvent(MessageEvent):
    """An event that notes which updates it is made of. The adapter joins the parts of a long text, an album, and a
    comment with its file, in different places; each of them calls the kept event's ``absorb_reply_expected``."""

    def absorb_reply_expected(self, other: MessageEvent) -> None:
        mine = _update_ids(self)
        self.__dict__["_connector_updates"] = [*mine, *(i for i in _update_ids(other) if i not in mine)]
        super().absorb_reply_expected(other)


def _update_ids(event: MessageEvent) -> list[int]:
    """The updates *event* was made of, in the order they were joined."""
    joined = event.__dict__.get("_connector_updates")
    return joined or ([event.platform_update_id] if event.platform_update_id is not None else [])


def _wire_id(event: MessageEvent) -> Optional[str]:
    """The id a session host tells repeats by. It names what is in the event: an edit, or several messages joined,
    is not a repeat of the message whose id it carries. ``TelegramOutbound`` takes the mark off again."""
    updates = _update_ids(event)
    if len(updates) < 2 and not event.edit_revision:
        return event.message_id
    mark = hashlib.sha256(repr((updates, event.edit_revision)).encode()).hexdigest()[:12]
    return f"{event.message_id}{ID_MARK}{mark}"


class _Senders(GatewayAuthorizationMixin):
    """The gateway's answer to who may talk to the bot, for a process that has no gateway."""

    def __init__(self, adapter: Any) -> None:
        self.adapters = {Platform.TELEGRAM: adapter}
        self.config = GatewayConfig(platforms={Platform.TELEGRAM: adapter.config})
        self.pairing_store = PairingStore()

    def check(self, user_id: str, chat_type: Optional[str] = None, chat_id: Optional[str] = None, *,
              is_bot: bool = False, thread_id: Optional[str] = None) -> bool:
        """For ``set_authorization_check``: the adapter asks before it downloads anything, and for its buttons."""
        return self._is_user_authorized(SessionSource(
            platform=Platform.TELEGRAM, chat_id=chat_id or "", chat_type=chat_type or "group", user_id=user_id,
            thread_id=thread_id, is_bot=is_bot))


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

    def holds(self, event: Mapping[str, Any]) -> bool:
        return any(entry.event is event for entry in self._entries.values())


class _NoReceipts(set):
    """The bots whose update receipts the adapter has read, and those it has yet to write: none to read or write."""

    def __contains__(self, _bot_id: object) -> bool:
        return True

    def add(self, _bot_id: object) -> None:
        pass


class TelegramInbound:
    """Redirects *adapter* (a ``TelegramAdapter`` built from the bot's own platform config) to *ownership*, whose
    buffer it replaces. Build it before ``adapter.connect``. *share_file* is :meth:`ConnectorServer.share_file`."""

    def __init__(self, adapter: Any, share_file: Callable[[str], str], ownership: ChatOwnership) -> None:
        self._adapter, self._share_file, self._ownership = adapter, share_file, ownership
        self.offsets = UpdateOffsets(self._batching)
        self._handed: dict[int, int] = {}  # by id() of a wire event, which the buffer keeps alive
        self._read_again: dict[int, tuple[str, str]] = {}  # update id -> the live location share it moved
        self._turns: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()  # by session key
        self._buffer = ownership.buffer = _Buffer(lambda wire: self.offsets.acknowledged(self._handed.pop(id(wire))))
        self._senders = _Senders(adapter)
        adapter.set_authorization_check(self._senders.check)
        self._native_tap, self._app = adapter._handle_callback_query, None
        adapter.handle_message, adapter._handle_callback_query = self._take, self._on_tap
        adapter._start_webhook_mode = self._refuse_webhook
        adapter._drop_pending_on_cold_boot = False  # what waits at Telegram is what nobody has acknowledged
        # The adapter notes an update as done when it hands it over, and drops it when it comes again. That must not
        # outlive this process: the next holder has to take what was handed over and never acknowledged. Its other
        # files (flood windows, the bot's own description) stay in the profile home.
        adapter._update_receipts_loaded, adapter._update_receipts_dirty = _NoReceipts(), _NoReceipts()
        self._hold_offset()
        self._answer_skipped()
        self._follow_updates()
        self._follow_joins()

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
        offsets, note_as_old = self.offsets, self._note_as_old

        def wire_and_follow(app: Any = None) -> None:
            wire(app)
            if app is None or app is self._app:  # called again when a plugin loads later
                return
            self._app = app

            class FollowedApplication(type(app)):
                __slots__ = ()

                async def process_update(self, update: Any) -> None:
                    offsets.begin(update.update_id)
                    note_as_old(update.update_id)
                    try:
                        await super().process_update(update)
                    except Exception:  # outside the adapter's claim on the update, whose release would call ``failed``
                        offsets.failed(update.update_id)
                        offsets.end(update.update_id)
                        raise
                    except BaseException:
                        offsets.interrupted(update.update_id)
                        raise
                    offsets.end(update.update_id)

                def _release_claim(self, claim: Any, task: Any = None) -> None:
                    super()._release_claim(claim, task)
                    if not claim.owners and claim.failed and not claim.accepted:
                        offsets.failed(claim.update.update_id)

            app.__class__ = FollowedApplication
        self._adapter._wire_plugin_handlers = wire_and_follow

    def _answer_skipped(self) -> None:
        """The adapter does not act on a command sent before it connected, nor on a message half a day old. Here an
        earlier holder may have read it, so its sender is told."""
        adapter = self._adapter
        skip = adapter._skip_stale_backlog_update

        async def skip_and_say(update: Any) -> bool:
            if not await skip(update):
                return False
            message = adapter._effective_update_message(update)
            if message is not None and adapter._should_process_message(message, is_command=True) \
                    and self._senders._is_user_authorized(adapter._source_from_message_for_auth(message)):
                await self._say(adapter._build_message_event(message, MessageType.TEXT, update_id=update.update_id),
                                TOO_LATE_LINE)
            return True
        adapter._skip_stale_backlog_update = skip_and_say

    def _follow_joins(self) -> None:
        build = self._adapter._build_message_event

        def build_and_follow(*args: Any, **kwargs: Any) -> MessageEvent:
            event = build(*args, **kwargs)
            event.__class__ = _JoinedEvent
            return event
        self._adapter._build_message_event = build_and_follow

    @staticmethod
    async def _refuse_webhook(*_: Any, **__: Any) -> None:
        raise RuntimeError("the connector reads Telegram by polling: a webhook has no offset to hold back. "
                           "Unset TELEGRAM_WEBHOOK_URL")

    # -- events -------------------------------------------------------------------------------------------------------
    async def _take(self, event: MessageEvent) -> None:
        adapter = self._adapter
        event._gateway_accepted = False
        if adapter._drop_unresolved(event):
            return
        if not self._senders._is_user_authorized(event.source):
            logger.warning("connector: Telegram message %s is dropped: user %s may not talk to this bot",
                           event.message_id, event.source.user_id)
            return
        key = adapter._event_session_key(event)
        handed = self.offsets.hand(_update_ids(event))  # before any wait: from here on Telegram keeps it
        wire = None
        try:
            async with self._turns.setdefault(key, asyncio.Lock()):  # what came later waits for what is tried again
                wire = await self._share(event)
                if isinstance(wire, str):
                    await self._say(event, wire)
                    return self.offsets.acknowledged(handed)
                self._handed[id(wire)] = handed
                event._gateway_accepted = await self._hand_over(InboundEvent(key, event, wire))
                if event._gateway_accepted:
                    adapter._accept_update()
        except asyncio.CancelledError:
            if isinstance(wire, dict) and self._has(wire):
                adapter._accept_update()
            else:  # the adapter holds the event, or Telegram gives it again
                self._handed.pop(id(wire), None)
                self.offsets.acknowledged(handed)
                self._forget_position(event)
            raise

    def _forget_position(self, event: MessageEvent) -> None:
        """The adapter noted a live location's position before any host had it, and would drop the same edit when it is
        read again as no news. Noted as infinitely old, the edit passes. Without a note it would not: the adapter
        takes the edit of a share it does not know for one that was passed on before a restart. The note is made
        when the update comes again, by its id: an edit that stops the share can be handled before, and drops what
        is noted now (Prism 80a75ac89692)."""
        share = (str(event.source.chat_id), str(event.message_id))
        if share in self._adapter.__dict__.get("_telegram_live_location_shares", {}):
            for update_id in _update_ids(event):
                self._read_again[update_id] = share

    def _note_as_old(self, update_id: int) -> None:
        share = self._read_again.pop(update_id, None)
        if share is not None:
            self._adapter.__dict__["_telegram_live_location_shares"][share] = (-math.inf, 0.0, 0.0)

    def _has(self, wire: dict[str, Any]) -> bool:
        """Did the buffer get *wire*, which a host may have acknowledged since?"""
        return id(wire) not in self._handed or self._buffer.holds(wire)

    async def _hand_over(self, inbound: InboundEvent) -> bool:
        """Give *inbound* to its chat's owner. It is tried again here and not read from Telegram again: the adapter has
        noted what it says (a live location's last position), and later messages would overtake it."""
        message_id = inbound.event.message_id
        for wait_s in (*offsets_module.FAILED_AGAIN_S, None):
            try:
                await self._ownership.take(inbound)
                return True
            except Exception:  # not raised: the adapter would hold the event as well, and with it every chat's offset
                logger.exception("connector: handing over Telegram message %s failed", message_id)
                if self._has(inbound.wire):
                    return True
            if wait_s is not None:
                await asyncio.sleep(wait_s)
        logger.error("connector: Telegram message %s is given up", message_id)
        self.offsets.acknowledged(self._handed.pop(id(inbound.wire)))
        return False

    async def _share(self, event: MessageEvent) -> dict[str, Any] | str:
        """*event*'s wire form, or what to tell its sender when no host can have it."""
        for wait_s in (*SHARE_AGAIN_S, None):
            try:
                wire = event_to_wire(event, self._share_file)
                wire["message_id"] = _wire_id(event)
                encode_frame({"type": "inbound", "event": wire, "bufferId": "0" * 20})
                return wire
            except FrameTooLarge as too_large:  # no link can ever carry it
                logger.error("connector: Telegram message %s is dropped: %s", event.message_id, too_large)
                return TOO_LARGE_LINE
            except Exception:
                logger.exception("connector: Telegram message %s cannot be shared%s", event.message_id,
                                 "; it is dropped" if wait_s is None else "")
            if wait_s is not None:
                await asyncio.sleep(wait_s)
        return NOT_SHARED_LINE

    async def _say(self, event: MessageEvent, line: str) -> None:
        """Answer *event* in its chat. Not said again when Telegram may have it already."""
        for wait_s in (*offsets_module.FAILED_AGAIN_S, None):
            flood_s = 0.0
            try:
                said = await self._adapter.send(event.source.chat_id, line, reply_to=event.message_id,
                                                metadata=_thread_metadata_for_source(event.source, event.message_id))
                if said.success or self._adapter._send_retry_is_final(said):
                    return
                error, flood_s = said.error, said.retry_after or 0.0
            except Exception as exc:  # health: allow BLE001 -- logged below, once it is given up
                error = exc
            if wait_s is None or flood_s > FLOOD_WAIT_MAX_S:
                break
            await asyncio.sleep(max(wait_s, flood_s))
        logger.error("connector: the sender of Telegram message %s was not told %r: %s", event.message_id, line, error)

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
