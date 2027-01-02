"""One reply as several Discord messages: what landed is remembered, so a retry goes on from the next one."""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Optional

from gateway.platforms._shared import answer_lost, request_never_left, thread_archived
from gateway.platforms.base import SendResult
from plugins.platforms.discord.send_recovery import DiscordSendRecoveryMixin

logger = logging.getLogger(__name__)

# discord.py's request timeout has no text. ``_is_timeout_error`` and the stream consumer look for these words.
_TIMED_OUT = "Discord request timed out"

# 50083: an edit (or a send) in an archived thread. 160005: a send in a locked one, which a message cannot reopen.
_ARCHIVED_CODES = (50083, 160005)
_RECEIPTS_KEPT = 256


def chunk_nonce(send_key: str, index: int) -> str:
    """The Discord nonce of message *index* of the reply *send_key* names: a number of at most 19 digits."""
    return str(int(hashlib.sha256(f"{send_key}:{index}".encode()).hexdigest()[:15], 16))


def _is_archived_thread_error(exc: BaseException) -> bool:
    text = str(exc)
    return getattr(exc, "code", None) in _ARCHIVED_CODES or any(f"error code: {code}" in text for code in _ARCHIVED_CODES)


class DiscordSplitSendMixin(DiscordSendRecoveryMixin):
    """The chunk loop of ``send()`` and its resume, under the ``partial_overflow`` contract of ``_send_with_retry``."""

    name: str
    _client: Any
    _reply_to_mode: str
    _last_self_message_id: dict
    _nonconversational_messages: Any
    _restart_recovery: Any
    _resolve_channel: Any
    _reply_reference_for_send: Any
    _is_reply_reference_rejected: Any
    _mark_channel_dead: Any
    _record_response_async: Any
    _get_parent_channel_id: Any
    _is_forum_parent: Any
    _is_rate_limited_error: Any
    _is_retryable_error: Any
    #: A part of a forum post Discord refuses does not keep the later ones from it: nobody posts that part again. A
    #: holder does, so it sets this to False, and goes past the part itself when it gives it up.
    _goes_past_a_refused_part = True

    def _failed_edit(self, exc: Exception, message_id: str) -> SendResult:
        """An archived thread refuses every edit until someone posts in it: expected, so one line and no traceback."""
        if _is_archived_thread_error(exc):
            logger.info("[%s] Discord message %s not edited: its thread is archived", self.name, message_id)
            return SendResult(success=False, error=str(exc), raw_response={"thread_archived": True})
        logger.error("[%s] Failed to edit Discord message %s: %s", self.name, message_id, exc, exc_info=exc)
        return SendResult(success=False, error=str(exc))

    def _send_retry_is_final(self, result: SendResult) -> bool:
        """The same thread refuses a plain-text copy too."""
        return thread_archived(result)

    async def _archived_thread_receipt(self, channel: Any, target: str, content: str, reply_to: Optional[str],
                                       metadata: Optional[dict[str, Any]]) -> None:
        """A final reply its archived thread refused: say so once in the parent channel, without the reply's text
        (the thread may be private). Status lines get no receipt, and a forum parent takes no plain message."""
        sent = self.__dict__.setdefault("_archived_receipts", {})
        # One receipt per answered message: a retry repeats its anchor, and two replies may share a text.
        anchor = reply_to or (metadata or {}).get("reply_to_message_id")
        key = (target, str(anchor) if anchor else hash(content))
        parent_id = self._get_parent_channel_id(channel) or (metadata or {}).get("parent_chat_id")
        if not (metadata or {}).get("notify") or not parent_id or key in sent:
            return
        try:
            parent = await self._resolve_channel(parent_id)
            if parent is None or self._is_forum_parent(parent):
                logger.warning("[%s] No receipt for the reply refused by archived thread %s: parent %s takes no message",
                               self.name, target, parent_id)
                return
            receipt = await parent.send(content=f"📪 A reply finished in <#{target}>, but that thread is archived and refused it. "
                                                "Reopen the thread and ask there for the reply again.")
            self._nonconversational_messages.mark_many([str(receipt.id)])  # else the history scan stops at it
        except Exception:  # health: allow BLE001 -- the reply's own failure is already typed and recorded
            logger.warning("[%s] Receipt for archived thread %s was not posted in %s", self.name, target, parent_id,
                           exc_info=True)
            return
        while len(sent) >= _RECEIPTS_KEPT:
            sent.pop(next(iter(sent)))
        sent[key] = True

    async def _send_chunks(self, channel: Any, target: str, chunks: list[str], delivered: list[str], *,
                           reply_to: Optional[str], metadata: Optional[dict[str, Any]], content: str,
                           in_post: bool = False, past_refused: bool = False,
                           places: Optional[list[int]] = None) -> SendResult:
        """Send ``chunks`` in order after the messages already ``delivered``. A failure names what is still owed.
        *in_post*: *channel* is a forum post. With *past_refused*, a part Discord refuses for itself is owed and the
        ones after it are sent all the same. *places*: where the chunks stand in the whole reply, when parts after
        them are posted already."""
        prior = len(delivered)
        places, owed_places = places or list(range(prior, prior + len(chunks))), []
        reference = self._reply_reference_for_send(reply_to, channel)
        failure, owed, lost, unknown, archived = None, [], 0, False, False
        send_key = (metadata or {}).get("send_key")  # every try of one reply carries the same
        for position, chunk in enumerate(chunks):
            chunk_reference = reference if self._reply_to_mode == "all" or not delivered else None
            # Discord posts a nonce once (for a few minutes): a try that arrived and was never answered is not
            # posted again by the next try. Without a key discord.py draws one for each call.
            once = {"nonce": chunk_nonce(send_key, places[position])} if send_key else {}
            try:
                try:
                    msg = await channel.send(content=chunk, reference=chunk_reference, **once)
                except Exception as e:
                    if chunk_reference is None or not self._is_reply_reference_rejected(e):
                        raise
                    logger.warning(
                        "[%s] Reply target %s rejected the reply reference; retrying send without reply reference",
                        self.name, reply_to)
                    reference = None
                    msg = await channel.send(content=chunk, reference=None, **once)
            except Exception as e:  # health: allow BLE001 -- every send failure becomes a typed result
                failure = await self._failed_send(e, target)
                # A lost connection is a retry in a plain channel; in a forum post it is no refusal: not to go past,
                # nor to post again. But a holder's ``only_try`` goes on itself: nobody else posts the rest.
                may_be_there = in_post and not (metadata or {}).get("only_try")
                unknown = answer_lost(e) and not failure.retryable and (may_be_there or isinstance(e, TimeoutError))
                lost += answer_lost(e)
                archived = _is_archived_thread_error(e)
                if archived:
                    await self._archived_thread_receipt(channel, target, content, reply_to, metadata)
                if past_refused and not (unknown or archived) and self._refused_for_itself(failure):
                    owed.append(chunk)
                    owed_places.append(places[position])
                    continue
                owed.extend(chunks[position:])
                owed_places.extend(places[position:])
                break
            delivered.append(str(msg.id))
            self._note_posted()
        if failure is not None:
            self._name_owed_chunks(failure, owed, delivered, owed_places, unknown=unknown)
            if delivered and lost == len(owed):  # no part was refused or left out: each may be there
                failure.raw_response = {**(failure.raw_response or {}), "owed_unconfirmed": True}
            if archived:
                failure.raw_response = {**(failure.raw_response or {}), "thread_archived": True}
        self._note_sent(target, delivered, prior, content, metadata)
        return failure or SendResult(
            success=True, message_id=delivered[0] if delivered else None, raw_response={"message_ids": list(delivered)})

    def _refused_for_itself(self, failure: SendResult) -> bool:
        """Discord's no to one message. Not a lost connection, a rate limit or a deleted channel: the next part would
        meet the same, and what is tried again must stay in order."""
        return not (failure.retryable or failure.error_kind == "not_found" or self._is_rate_limited_error(failure.error)
                    or self._is_retryable_error(failure.error))

    async def _failed_send(self, exc: Exception, target: str) -> SendResult:
        from plugins.platforms.discord.adapter import _is_discord_transport_error, _is_unknown_channel_error

        if _is_unknown_channel_error(exc):
            await self._mark_channel_dead(target, exc)
            return SendResult(success=False, error=str(exc), error_kind="not_found")
        logger.error("[%s] Failed to send Discord message: %s", self.name, exc or type(exc).__name__, exc_info=exc)
        if request_never_left(exc) or _is_discord_transport_error(exc):
            # Connection-shaped failure: runtime-retryable marker so the reconnect sweep can replay it.
            self._post_refused = True
            return SendResult(success=False, error="send_path_degraded", retryable=True)
        return SendResult(success=False, error=str(exc))

    @staticmethod
    def _name_owed_chunks(result: SendResult, owed: list[str], delivered: list[str], places: Optional[list[int]], *,
                          unknown: bool) -> None:
        """``undelivered_chunks`` certainly did not arrive. After a timeout the chunk in flight may have, so none is
        named and nothing goes on by itself."""
        raw: dict[str, Any] = {}
        if unknown:
            result.error = _TIMED_OUT
        if delivered:
            raw.update(partial_overflow=True, delivered_chunks=len(delivered), total_chunks=len(delivered) + len(owed),
                       last_message_id=delivered[-1], delivered_message_ids=tuple(delivered))
            if not unknown:
                raw["undelivered_chunks"], raw["owed_places"] = tuple(owed), places
                raw["undelivered_text"] = "\n".join(owed)  # for a redelivery by way of ``send()``
        result.raw_response = raw or None

    def _note_sent(self, target: str, delivered: list[str], prior: int, content: str,
                   metadata: Optional[dict[str, Any]]) -> None:
        """Track what landed for the history backfill (skips the full history scan) and the restart backfill."""
        from plugins.platforms.discord.adapter import (
            _looks_like_nonconversational_history_message, _metadata_marks_nonconversational)

        sent = delivered[prior:]
        if not sent:
            return
        if _metadata_marks_nonconversational(metadata):
            self._nonconversational_messages.mark_many(sent)
            return
        if _looks_like_nonconversational_history_message(content):
            return
        self._last_self_message_id[target] = sent[-1]
        # Drain-window recovery (D-4): a conversational outbound send marks this channel active, so
        # bot-post-only surfaces like #logs/#alerts are covered by the reconnect backfill even when the
        # user's reply arrives after the websocket has closed. Keyed by the effective channel (D-6).
        try:
            self._restart_recovery.mark_channel_active(target)
        except Exception:
            logger.debug("[%s] restart-recovery outbound mark failed", self.name, exc_info=True)

    async def _resume_partial_send(self, chat_id: str, result: SendResult, *, reply_to: Optional[str],
                                   metadata: Optional[dict[str, Any]],
                                   past_refused: bool = False) -> Optional[SendResult]:
        """Send only the chunks still owed; ``None`` when none is known to be missing. *past_refused*: in a forum post,
        also those after one that is refused again."""
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        owed: list[str] = list(raw.get("undelivered_chunks") or ())
        if not owed:
            return None
        delivered: list[str] = list(raw.get("delivered_message_ids") or ())
        post = raw.get("thread_id")  # a reply to a forum goes on in the post it opened
        target = str(post or (metadata or {}).get("thread_id") or chat_id)
        channel = None
        failure = SendResult(success=False, error="send_path_degraded", retryable=True)
        if self._client:
            try:
                channel = await self._resolve_channel(target)
                failure = SendResult(success=False, error=f"Channel {target} not found")
            except TimeoutError:  # only the lookup timed out: nothing was sent, so the next try may go on
                logger.warning("[%s] Channel lookup for the rest of a split send timed out", self.name)
            except Exception as e:  # health: allow BLE001 -- the lookup failed, so nothing more was sent
                failure = await self._failed_send(e, target)
        if channel is None:
            self._name_owed_chunks(failure, owed, delivered, raw.get("owed_places"), unknown=False)
            if post:
                failure.raw_response = {**(failure.raw_response or {}), "thread_id": post}
            return failure
        resumed = await self._send_chunks(
            channel, target, owed, delivered, reply_to=reply_to, metadata=metadata, content=owed[0],
            in_post=bool(post), past_refused=bool(post) and (past_refused or self._goes_past_a_refused_part),
            places=raw.get("owed_places"))
        if post:
            resumed.raw_response = {**(resumed.raw_response or {}), "thread_id": post}
        return await self._record_response_async(
            reply_to, resumed, "", bool(metadata and metadata.get("notify")), metadata)
