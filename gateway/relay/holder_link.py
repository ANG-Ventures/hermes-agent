"""The session host's side of what it and a chat's holder say to each other (fabric spec v2.1, 4.3 and 4.6).

Off unless the profile's ``placement.sessions`` reads ``fabric``: ``holder_link`` then returns None, the relay
adapter has no link, and every frame leaves as it does today.

* **The frame header.** With a link, each outbound action carries ``frame_header``: the session, the epoch of its
  lease and the frame's key (``fabric.contracts.wire``). The holder refuses a frame below the epoch it has seen,
  and sends a keyed frame once.
* **The hold.** ``hold`` shows the holder the grants of the sessions that may work, every few seconds. Its answer
  is what the holder last told this computer; ``word`` gives it to the lease client (``LeaseClient``'s
  ``holder_word``). No answer for 30 s, or a hold the holder refused, reads LOST: the session stops and its lease
  is released (``LeaseClient.stop``, then ``ended`` and ``release``).
* **"Coordinator unreachable" is for a session in a chat only**: one whose hold in force named its chat and was
  accepted. The coordinator asks the holder only before it takes a session that is in a chat; a session in no chat
  it gives to another computer after the 75 s alone, so that one is told NOTHING and stops at 45 s.

What the caller must keep (the lease wiring):

* A hold lists ONLY the sessions for which ``LeaseClient.may_work`` is true. Each hold is the holder hearing this
  computer for that session, so a stopped session that is still shown keeps the holder's quiet time near 0 and its
  chat can never move to another computer.
* A hold names a chat only for a session whose lease was asked for with ``chat: true``; the grant does not carry
  that, so nothing here can check it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from fabric.contracts import wire
from fabric.lease import HolderWord, sleep_counting_clock
from gateway.relay.holder_switch import process_has_holder
from gateway.relay.prompt_resolvers import close_prompt
from gateway.run_turn_final_reconcile import FINISHING_STREAMED_REPLY

HOLD_OP = "fabric_hold"
#: Spec 4.3: a session host that loses the holder link for this long stops and releases its lease.
HOLDER_LOST_S = 30.0

#: Sends one outbound action to the holder and returns its result.
Send = Callable[[dict], Awaitable[dict]]
#: The session, its lease's epoch, the turn's row and the part number an action belongs to; None for an action
#: that is no session's (it then leaves without a header, and a holder that checks refuses it).
FrameOf = Callable[[Mapping[str, Any]], Optional[tuple[str, int, str, int]]]


class HolderLink:
    def __init__(self, send: Send, frame_of: FrameOf, *, clock: Optional[Callable[[], float]] = None) -> None:
        self._send, self._frame_of, self._clock = send, frame_of, clock or sleep_counting_clock()
        self._answered_at = self._clock()
        self._word = HolderWord.NOTHING
        self._held: dict[str, str] = {}  # session id -> "" or why the holder refused its hold
        self._in_chat: frozenset[str] = frozenset()  # sessions whose hold in force named a chat and was accepted

    def header(self, action: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        frame = self._frame_of(action)
        if frame is None:
            return None
        session_id, epoch, message_uid, part = frame
        return {"v": wire.VERSION, "session_id": session_id, "epoch": epoch,
                "key": wire.frame_key(session_id, message_uid, part)}

    async def hold(self, holds: Sequence[Mapping[str, Any]], release: Sequence[Mapping[str, Any]] = ()) -> dict:
        """Show the holder ``{"grant", "chat": {"scope_id", "chat_id"} or None}`` for each session that may work,
        and the grants of sessions whose loop has ended. A failed call changes nothing: the 30 s keep counting."""
        result = await self._send({"op": HOLD_OP, "holds": list(holds), "release": list(release)})
        if result.get("success"):
            self._answered_at, self._held = self._clock(), dict(result.get("held") or {})
            self._in_chat = frozenset(
                hold["grant"]["session_id"] for hold in holds
                if hold.get("chat") is not None and self._held.get(hold["grant"]["session_id"]) == "")
            self._word = (HolderWord.COORDINATOR_UNREACHABLE
                          if result.get("word") == HolderWord.COORDINATOR_UNREACHABLE.value else HolderWord.NOTHING)
        return result

    def word(self, session_id: str) -> HolderWord:
        if self._clock() - self._answered_at >= HOLDER_LOST_S or self._held.get(session_id):
            return HolderWord.LOST
        return self._word if session_id in self._in_chat else HolderWord.NOTHING


logger = logging.getLogger(__name__)

#: The key of the reply being sent (:class:`SendOnce`); None outside one.
_send_key: ContextVar[Optional[str]] = ContextVar("relay_send_key", default=None)


#: For how long a reply whose outcome is not known is tried again under its key. Discord remembers a nonce
#: for "a few minutes"; the holder remembers the key for as long as it runs.
SEND_AGAIN_S = 240.0
UNCONFIRMED_LINE = ("⚠️ I sent a file attachment{name}, and could not confirm that it arrived. "
                    "If it is not in this chat, please ask for it again.")


class SendOnce:
    """For the relay adapter, behind a Discord holder (``platforms.discord.connection: holder``): one reply
    carries one ``send_key`` through its first try, its retries and its plain-text fallback. The holder posts a
    key once, and gives it to Discord as the message's nonce, which Discord posts once: a try that reached
    Discord before the holder went down, and whose answer never came, is not posted a second time by the next
    try (it was: the reply, then the same reply under "Response formatting failed").

    That makes a try whose outcome is not known safe to make again, so it is, for ``SEND_AGAIN_S``, each time
    the link is there: a reply written into a link that had gone dark was never posted and never sent again
    until the gateway's next start. After that time the unknown outcome is returned as before.

    A try that found no link wrote nothing, and is made again the same way, whole: the base sender's plain-text
    fallback cut such a reply at 3,500 characters for good when the link came back while the fallback waited.

    Not covered: a reply the delivery ledger sends again later ("Recovered reply") is another send with a key
    of its own."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        #: chat id -> {the message that holds the cut beginning of a streamed reply: that reply's whole text},
        #: until that reply is sent to the chat whole, in its place (``_cut_beginning_removed``). By message:
        #: two cut replies in one chat are two notes, and each is spent by its own reply only.
        self._cut_beginnings: dict[str, dict[str, str]] = {}
        #: chat id -> the first piece of a streamed reply whose stream ended before the holder said whether it is
        #: posted: its send, to be made again under its key for the message's id.
        self._first_pieces: dict[str, _FirstPiece] = {}

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> Any:
        """The adapter's send. Behind a holder, the first piece of a streamed reply (``expect_edits``) goes under a key
        of its own, and one that got no answer is made again when the link is there: the holder posts it once and
        says its id, and the stream goes on in that message. Without an id the whole reply was posted under it, and
        its opening showed twice."""
        send = self._send_once  # ty: ignore[unresolved-attribute]  # the adapter's one send frame
        if _send_key.get() is not None or not (metadata or {}).get("expect_edits") or not process_has_holder():
            return await send(chat_id, content, reply_to=reply_to, metadata=metadata)
        piece = _FirstPiece(secrets.token_hex(16), content, reply_to, metadata, time.monotonic() + SEND_AGAIN_S)
        self._first_pieces[str(chat_id)] = piece  # the turn can end this call while it waits: then the reply asks
        result = await self._send_piece(chat_id, piece)
        if _outcome_unknown(result):
            result = await self._piece_again(chat_id, piece, result)
        if self._first_pieces.get(str(chat_id)) is piece and not _outcome_unknown(result):
            del self._first_pieces[str(chat_id)]
        return result

    async def _send_piece(self, chat_id: str, piece: "_FirstPiece") -> Any:
        token = _send_key.set(piece.key)
        try:
            return await self._send_once(  # ty: ignore[unresolved-attribute]  # the adapter's
                chat_id, piece.content, reply_to=piece.reply_to, metadata=piece.metadata)
        finally:
            _send_key.reset(token)

    async def _piece_again(self, chat_id: str, piece: "_FirstPiece", result: Any) -> Any:
        """*piece* made again under its key until the holder answers. A try that found no link says nothing of an
        earlier one that was written: its outcome stays unknown, which the stream must not take for "not posted"."""
        while (time.monotonic() < piece.until and await self._link_again(piece.until - time.monotonic())):
            again = await self._send_piece(chat_id, piece)
            if not _outcome_unknown(again) and not _no_link(again):
                return again
            await asyncio.sleep(1.0)  # no answer again, with the link said to be there: no spin
        raw = result.raw_response if isinstance(result.raw_response, Mapping) else {}
        result.raw_response = {**raw, "delivery_uncertain": True}
        return result

    async def _first_piece_of(self, chat_id: Any, content: Any, reply_to: Optional[str]) -> Optional[str]:
        """The id of the message with the first piece of the reply *content*, when its stream ended without one. Both
        answer one message (*reply_to*): another turn's reply that begins alike would remove this one's opening."""
        piece = self._first_pieces.get(str(chat_id))
        if piece is None or not reply_to or piece.reply_to != reply_to or not piece.begins(content):
            return None
        del self._first_pieces[str(chat_id)]
        if time.monotonic() >= piece.until:
            return None
        result = await self._piece_again(str(chat_id), piece, _not_asked())
        return str(result.message_id) if result.success and result.message_id else None

    async def _send_with_retry(self, *args: Any, **kwargs: Any) -> Any:
        send = super()._send_with_retry  # ty: ignore[missing-attribute]  # the adapter's, after this mixin
        if _send_key.get() is not None or not process_has_holder():
            return await send(*args, **kwargs)
        token, until = _send_key.set(secrets.token_hex(16)), time.monotonic() + SEND_AGAIN_S
        try:
            chat_id = args[0] if args else kwargs.get("chat_id")
            content = args[1] if len(args) > 1 else kwargs.get("content")
            reply_to = args[2] if len(args) > 2 else kwargs.get("reply_to")
            cut = (self._cut_beginning_of(chat_id, content)
                   or await self._first_piece_of(chat_id, content, reply_to))
            result = await send(*args, **kwargs)
            unknown = result if _outcome_unknown(result) else None
            if unknown is None and not _no_link(result):
                return await self._cut_beginning_removed(chat_id, cut, result)
            while time.monotonic() < until and await self._link_again(until - time.monotonic()):
                logger.warning("relay: a reply to %s %s; sent again under its key", chat_id,
                               "found no link to the holder" if _no_link(result) else "got no answer from the holder")
                result = await send(*args, **kwargs)
                if result.success:
                    return await self._cut_beginning_removed(chat_id, cut, result)
                if unknown is None and _outcome_unknown(result):
                    unknown = result
                await asyncio.sleep(1.0)  # a refusal at once, with the link said to be there: no spin
            # Not known whether a try arrived: not a plain failure to the ledger. No try written: the last refusal.
            return unknown or result
        finally:
            _send_key.reset(token)

    @property
    def SPLITS_OVERSIZED_FINAL_EDIT(self) -> bool:
        """Behind a holder the gateway's last edit of a reply carries all of it (``edit_message``), so a reply
        whose stream was cut is finished in the message it began."""
        return process_has_holder()

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, finalize: bool = False,
                           metadata: Optional[dict[str, Any]] = None) -> Any:
        """The adapter's edit. Behind a holder, the gateway's edit that finishes a streamed reply
        (``FINISHING_STREAMED_REPLY``; the stream's own edits are not it) says that it is the last, so the
        holder's adapter posts what does not fit the message as continuations instead of refusing it, and one
        that found no link, or got no answer, is made again when the link is there, for ``SEND_AGAIN_S`` (an
        edit shows the same text however often it is made, and the holder posts its continuations once, by the
        edit's key). A link drop used to leave the cut beginning in the chat, and the whole reply was then
        posted beside it. Given up after that time, or answered with only a part of the reply shown (Discord
        refused a continuation), the message is noted: the reply is sent whole next, and the noted message is
        removed when that is posted."""
        edit = self._edit_once  # ty: ignore[unresolved-attribute]  # the adapter's one edit frame
        if not (finalize and FINISHING_STREAMED_REPLY.get()) or not process_has_holder():
            return await edit(chat_id, message_id, content, finalize=finalize, metadata=metadata)
        token, until = _send_key.set(secrets.token_hex(16)), time.monotonic() + SEND_AGAIN_S
        try:
            result = await edit(chat_id, message_id, content, finalize=True, metadata=metadata)
            while (not result.success and (_not_connected(result.error) or _no_answer(result.error))
                   and time.monotonic() < until and await self._link_again(until - time.monotonic())):
                logger.warning("relay: the edit that finishes a reply to %s found no link to the holder; made "
                               "again", chat_id)
                result = await edit(chat_id, message_id, content, finalize=True, metadata=metadata)
                if not result.success:
                    await asyncio.sleep(1.0)  # a refusal at once, with the link said to be there: no spin
        finally:
            _send_key.reset(token)
        if not result.success and (_not_connected(result.error) or _no_answer(result.error) or _part_shown(result)):
            noted = self._cut_beginnings.setdefault(str(chat_id), {})  # the reply is sent whole next
            noted[str(message_id)] = _whole(content)
            while len(noted) > _CUT_BEGINNINGS_KEPT:
                del noted[next(iter(noted))]
        return result

    def _cut_beginning_of(self, chat_id: Any, content: Any) -> Optional[str]:
        """The noted message the reply *content*, now sent to *chat_id*, takes the place of: its note is spent,
        posted or not. Another reply to that chat (another turn's, a notice) is not that reply and takes none."""
        noted, reply = self._cut_beginnings.get(str(chat_id), {}), _whole(content)
        # The whole text, not how it starts: another turn's reply with the same opening removed this one's
        # beginning. The reply sent whole may carry a line more at its end than the edit had: of two noted
        # replies where one begins with the other, the longer is the nearer.
        message_id = max((one for one, whole in noted.items() if whole and reply.startswith(whole)),
                         key=lambda one: len(noted[one]), default=None)
        if message_id is not None:
            del noted[message_id]
            if not noted:
                del self._cut_beginnings[str(chat_id)]
        return message_id

    async def _cut_beginning_removed(self, chat_id: Any, cut: Optional[str], result: Any) -> Any:
        """*result*, of a reply sent to *chat_id*. When it was posted and the chat still shows *cut*, the
        beginning of a streamed reply whose finishing edit was given up (a link down longer than
        ``SEND_AGAIN_S``), that beginning is deleted: the reply just posted is the whole of it. Not posted, the
        beginning stays, and no later reply removes it: it is all the chat shows of that reply."""
        if result.success and cut is not None:
            if not await self.delete_message(str(chat_id), cut):  # ty: ignore[unresolved-attribute]  # the adapter's
                logger.warning("relay: the cut beginning %s of a reply to %s was not removed; the whole reply "
                               "is posted beside it", cut, chat_id)
        return result

    @staticmethod
    def _is_timeout_error(error: Optional[str]) -> bool:
        """Inside a keyed send, a link that went with the frame written, and one that was not there, count as a
        timeout does: the base sender then makes no plain-text fallback of its own, and the reply is tried again
        above, under its key."""
        from gateway.platforms.base import BasePlatformAdapter

        return (_send_key.get() is not None and (_no_answer(error) or _not_connected(error))
                ) or BasePlatformAdapter._is_timeout_error(error)

    async def _again_while_unknown(self, result: Optional[dict], again: Callable[[], Awaitable[Optional[dict]]],
                                   ) -> Optional[dict]:
        """*result*, a holder's answer to an action the holder carries out once for its id. While it says
        the frame was written and no answer came, the action is made *again* each time the link is there,
        for ``SEND_AGAIN_S``. A holder that answers that Discord did not say (``delivery_uncertain``) has answered:
        it will say the same again."""
        until, may_be_posted = time.monotonic() + SEND_AGAIN_S, answer_unknown(result)
        # A later try that found no link says nothing of the first one.
        while (may_be_posted and answer_missing(result) and not (result or {}).get("delivery_uncertain")
               and time.monotonic() < until
               and await self._link_again(until - time.monotonic())):
            result = await again()
            if result is not None and not result.get("success"):
                await asyncio.sleep(1.0)  # no answer again, with the link said to be there: no spin
        return result

    async def _card_asked_once(self, chat_id: str, action: dict) -> Optional[dict]:
        """The answer to the prompt *action*. Behind a holder, a card whose answer was lost with the link is
        asked for again under the same prompt id, which the holder posts once: taken for "no buttons here", the
        question was asked a second time as text, and the card Discord already showed had dead buttons. While the
        answer is still not known: None when no try was written, so no card can be there; else a success marked
        ``ambiguous``. The card may be in the chat: taken down here, its buttons were dead and the turn went on
        unanswered. If it is not there, the prompt ends by its own timeout."""
        behind_holder = process_has_holder()

        def ask() -> Awaitable[Optional[dict]]:
            return self._gated_op(  # ty: ignore[unresolved-attribute]  # the adapter's
                chat_id, action, surface_declines=True, surface_ambiguous=behind_holder)
        result = await ask()
        if behind_holder:
            may_be_there = answer_unknown(result)
            result = await self._again_while_unknown(result, ask)
            if answer_missing(result):
                if not may_be_there:
                    return None
                logger.warning("relay: prompt %s to %s was not confirmed by the holder; it stays open",
                               action.get("prompt_id"), chat_id)
                return {**(result or {}), "success": True, "ambiguous": True}
        return result

    async def _file_posted_once(self, action: dict, send: Callable[[], Awaitable[Optional[dict]]]) -> Optional[dict]:
        """The answer to the ``send_media`` *action* of an uploaded file, which *send* makes. The holder posts it once
        for its key, so it is asked again while its answer is lost. Still unknown: marked ``ambiguous``."""
        action["send_key"] = secrets.token_hex(16)
        result = await send()
        if answer_unknown(result):
            again = await self._again_while_unknown(result, send)
            # Only a success says more than the lost answer did: a holder that restarted may not have the file
            # any more, which does not say that the one before it did not post it.
            return again if again is not None and again.get("success") else {**(result or {}), "ambiguous": True}
        return None if answer_missing(result) else result  # None: there was no link, and nothing was written

    async def _attachment_unconfirmed(self, chat_id: str, action: Mapping[str, Any], answer: Mapping[str, Any],
                                      caption: Optional[str], reply_to: Optional[str],
                                      metadata: Optional[dict[str, Any]]) -> Any:
        """The result of the ``send_media`` *action* whose answer was lost with the link: the file is in the chat, or
        it was lost too and nothing sends it again. Counted as sent, a lost one was told to nobody; said to be not
        delivered, one that is in the chat was. So the chat is told what is known, once there is a link to say it on.
        The result is the relay's for a lost answer, a success marked ``ambiguous``: ``send_message`` and cron read
        the mark only there, and a failure ended a batch at this file and was sent again."""
        from gateway.platforms.base import SendResult

        await self._link_again(SEND_AGAIN_S)
        name = f" ({action['filename']})" if action.get("filename") else ""
        shown = await self.emit_media_warning(  # ty: ignore[unresolved-attribute]  # the adapter's
            chat_id, UNCONFIRMED_LINE.format(name=name), caption=caption, reply_to=reply_to, metadata=metadata,
            shown_metadata=metadata)
        return SendResult(success=True, message_id=shown.message_id, raw_response={
            "failure_notice_sent": bool(shown.success), "ambiguous": True,
            "error": f"attachment not confirmed, it may be in the chat: no answer from the holder ({answer.get('error')})"})

    async def _press_of_a_card_not_minted_here(self, event: Any, prompt_id: str, option_id: str) -> bool:
        """A button of a card this gateway process did not post was pressed: True, the press is spent. Behind a
        holder there is no other gateway: the card is this one's, from before its restart, and the presser is
        told that it expired. The press did nothing and said nothing, and the buttons stayed on."""
        if not process_has_holder():
            logger.debug("relay prompt_response %s (option=%s) belongs to another gateway instance — ignoring",
                         prompt_id, option_id)
            return True
        logger.info("relay prompt_response %s (option=%s) is of this gateway before its restart: expired",
                    prompt_id, option_id)
        await self._notify_prompt_expired(event)  # ty: ignore[unresolved-attribute]  # the adapter's
        close_prompt(self, event, str(getattr(event.source, "chat_id", "") or ""))
        return True

    async def _link_again(self, wait_s: float) -> bool:
        """Whether Discord has a link on this adapter's transport, waiting at most *wait_s* for one."""
        transport = getattr(self, "_transport", None)
        if not hasattr(transport, "wait_platform_ready"):
            return False
        await transport.wait_platform_ready("discord", wait_s)
        return bool(transport.is_platform_ready("discord"))


#: The end of a stream's piece that the whole reply need not have: a cursor, a fence closed for display.
_PIECE_END = 8


@dataclass(frozen=True)
class _FirstPiece:
    key: str
    content: str
    reply_to: Optional[str]
    metadata: Optional[dict[str, Any]]
    until: float  # the holder and Discord know the key for about as long

    def begins(self, reply: Any) -> bool:
        piece = self.content.strip()
        same = len(os.path.commonprefix([piece, _whole(reply)]))
        # A piece as short as its possible end must be there whole: "OK" does not begin "On it".
        return same > 0 and same >= (len(piece) - _PIECE_END if len(piece) > 3 * _PIECE_END else len(piece))


def _not_asked() -> Any:
    from gateway.platforms.base import SendResult

    return SendResult(success=False, error="not asked")


def _no_answer(error: Optional[str]) -> bool:
    """The transport's words for a frame that was written and never answered. "not connected" is not among
    them: then nothing was written."""
    said = str(error or "").lower()
    return any(words in said for words in ("timed out", "connection lost", "transport closed"))


def answer_unknown(result: Optional[Mapping[str, Any]]) -> bool:
    """A holder's answer that says the frame was written and no answer came: it may have been carried out."""
    return result is not None and not result.get("success") and bool(
        result.get("ambiguous") or _no_answer(result.get("error")))


def answer_missing(result: Optional[Mapping[str, Any]]) -> bool:
    """No answer from the holder: ``answer_unknown``, or there was no link to write the frame to."""
    return answer_unknown(result) or (result is not None and _not_connected(result.get("error")))


def may_ask_again(action: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """A card, or a file with a key, that got no answer: the holder carries each out once, so it is asked again."""
    return (action.get("op") == "prompt" or "send_key" in action) and answer_missing(result)


def part_posted(result: Mapping[str, Any]) -> dict[str, Any]:
    """What a send's result carries beside *result*'s own fields: *result* itself when it is a holder's "some
    parts are posted, the rest is not". Without it the reply was sent again as one plain-text message cut at
    3,500 characters, and counted as delivered."""
    return {"raw_response": result} if result.get("partial_overflow") else {}


def _not_connected(error: Optional[str]) -> bool:
    """The transport's words for a send with no link: nothing was written."""
    return "relay transport not connected" in str(error or "").lower()


def _part_shown(result: Any) -> bool:
    """The holder's answer to a last edit that shows only a part of the reply."""
    raw = getattr(result, "raw_response", None)
    return isinstance(raw, Mapping) and bool(raw.get("partial_overflow"))


#: Cut beginnings noted for one chat, oldest dropped first.
_CUT_BEGINNINGS_KEPT = 8


def _whole(content: Any) -> str:
    """A reply's text: what ties the whole reply being sent to the cut beginning noted for it."""
    return str(content or "").strip()


def _no_link(result: Any) -> bool:
    return not result.success and _not_connected(result.error)


def _outcome_unknown(result: Any) -> bool:
    """A send that failed with its frame written and no answer heard: it may have been posted."""
    raw = getattr(result, "raw_response", None)
    return not result.success and ((isinstance(raw, Mapping) and bool(raw.get("ambiguous"))) or _no_answer(result.error))


_edits_made = [0]


def _edit_seq() -> int:
    """A number for the next edit this gateway makes: higher than every one before it, of this process and of
    the one before (it starts at the clock, in microseconds)."""
    _edits_made[0] = max(_edits_made[0] + 1, time.time_ns() // 1000)
    return _edits_made[0]


def framed(adapter: Any, action: dict) -> dict:
    """*action* as *adapter* sends it: itself, with the reply's ``send_key`` on a ``send`` of one, ``finalize``
    and its key on the ``edit`` that finishes a streamed reply (:class:`SendOnce`), ``edit_seq`` on every edit
    behind a holder (the holder carries out no edit older than the newest it has for that message: an edit
    written into a link that went dark arrives when the link is back, after the edit that finished the reply),
    and with the frame header when the adapter has a holder link."""
    key, op = _send_key.get(), action.get("op")
    behind_holder = process_has_holder()
    finishing = FINISHING_STREAMED_REPLY.get() and op == "edit" and behind_holder
    if op == "edit" and behind_holder:
        action = {**action, "edit_seq": _edit_seq()}
    if key is not None and (op == "send" or finishing):
        action = {**action, "send_key": key}
    if finishing:
        action = {**action, "finalize": True}
    link = getattr(adapter, "holder_link", None)
    header = link.header(action) if link is not None else None
    return action if header is None else {**action, "frame_header": header}


def holder_link(profile_config: Any, send: Send, frame_of: FrameOf, **options: Any) -> Optional[HolderLink]:
    """The link for a profile whose ``placement.sessions`` reads ``fabric``; None for any other value. The caller
    sets it as the relay adapter's ``holder_link``."""
    if wire.read_switch("placement.sessions", profile_config) != "fabric":
        return None
    return HolderLink(send, frame_of, **options)
