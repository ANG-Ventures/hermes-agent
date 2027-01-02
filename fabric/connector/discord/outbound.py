"""Discord's outbound side: what a session host asks for (contract section 4), done with our Discord adapter's calls.

The adapter keeps its own rules: splitting, reply anchors, forum posts, upload limits, dead channels. Added here is
what the relay leaves to the connector: uploaded files, buttons whose press goes back as an event, private answers to
slash commands, and one message for the images of one album.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from aiohttp import web

from agent.i18n import t
from fabric.connector.buffer import Buffer
from fabric.connector.core.auth import LinkRefused
from fabric.connector.core.media import NotTheFile, file_of
from fabric.connector.core.server import ConnectorServer, Frame, Link
from fabric.connector.discord.inbound import InboundEvent, Sink
from gateway.config import Platform
from gateway.platforms._shared import answer_lost
from gateway.platforms.base import SendResult, _prefix_within_utf16_limit, unauthorized_action_notice
from gateway.platforms.event import MessageType
from gateway.relay.adapter_discord_interaction import RelayDiscordInteractionMixin
from gateway.relay.media import MEDIA_MAX_BYTES, filename_from_header
from gateway.slash_access import _coerce_id_list

logger = logging.getLogger(__name__)

#: The operations :class:`DiscordOutbound` carries out, for ``discord_descriptor``.
DISCORD_OPS = ("send", "edit", "delete", "typing", "follow_up", "send_media", "prompt", "prompt_close", "react",
               "thread_create")

# The adapter's "send_path_degraded" makes a session host's ledger wait for the *relay* to reconnect, but here the
# relay is up and Discord is not. The word "network" makes the host retry, then its ledger redeliver on a timer.
_DISCORD_DOWN = "the connector's network connection to Discord is down"
#: A reply's last edit whose continuation Discord refused: the adapter calls that a success.
_PART_NOT_POSTED = "a continuation of the reply was not posted"
#: An edit the holder does not carry out: its link was replaced by a newer one, or a newer edit of the message
#: is here already. Written into a link that went dark, it would land after the edit that finished the reply.
_LINK_REPLACED = "the edit came on a link that a newer one has replaced"
_EDIT_SUPERSEDED = "a newer edit of the message is already here"
#: Messages whose newest edit is remembered, newest kept.
_EDITS_KEPT = 512
#: A part of a reply that Discord refused is posted again this long after each refusal, then given up.
_PART_AGAIN_S = (1.0, 2.0, 4.0)
INCOMPLETE_LINE = "⚠️ The reply above is incomplete: Discord refused a part of it, and it was not posted."
UNCONFIRMED_LINE = "⚠️ A part of the reply above may be missing: Discord did not confirm that it was posted."
_NOT_OUR_CHAT = "not a chat a message of this bot came from, nor one its config names"
#: "network", as above: the host tries again and then owes the reply. Any other refusal it answers with one
#: plain-text message cut at 3,500 characters, which counts as the reply.
_CHAT_NOT_LOOKED_UP = "not sent: Discord gave no answer, over the network, on whose chat this is"
_MEDIA_PATH = "/relay/media/"
_UPLOAD_KEEP_S = 3600.0
_TYPING_EVERY_S = 5.0  # the adapter's own refresh; a host sends a frame every 2 s
_ALBUM_FILES, _ALBUM_GAP_S = 10, 10.0
_COMMAND_WAIT_S, _COMMANDS_KEPT = 60.0, 256
_LABEL_LIMIT, _TITLE_LIMIT = 80, 256
_BUTTON_STYLES = {"primary": "success", "success": "success", "danger": "danger"}  # else secondary, as natively


@dataclass(frozen=True)
class _Album:
    message_id: str
    files: int
    at: float


@dataclass(frozen=True)
class _Command:
    """A slash command whose private "thinking" reply is open. *answer* ends it: with the text to show there, or
    None when the answer comes in the channel."""

    session_key: str
    interaction: Any
    expired: bool = False  # its token was never usable
    answer: asyncio.Future[Optional[str]] = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def settle(self, text: Optional[str]) -> bool:
        if self.answer.done():
            return False
        self.answer.set_result(text)
        return True


def _failed(error: str) -> dict[str, Any]:
    return {"success": False, "error": error}


#: Replies whose key the holder remembers, newest kept.
_SENT_KEPT = 512


def _answer(result: SendResult) -> dict[str, Any]:
    error = _DISCORD_DOWN if result.error == "send_path_degraded" else result.error
    answer = {"success": result.success, "message_id": result.message_id, "error": error}
    raw = result.raw_response if isinstance(result.raw_response, dict) else {}
    if not result.success and (raw.get("undelivered_chunks") or raw.get("post_unconfirmed")):
        # Some parts of the reply are posted and the rest certainly is not: the host must not count it
        # delivered, and must not send it again as one cut plain-text message under the same key. (After a
        # timeout nothing is known: the host sends the reply again under its key, and the nonces sort it out.)
        answer["partial_overflow"] = True
    if _uncertain(result):
        # Discord never answered for a file: it may be in the chat. The host must not send it again, nor say that
        # it was not delivered. (A reply's text it does send again: the nonces sort that out, and a file has none.)
        answer.update(ambiguous=True, delivery_uncertain=True)
    return answer


def _uncertain(result: SendResult) -> bool:
    raw = result.raw_response
    return not result.success and isinstance(raw, dict) and bool(raw.get("delivery_uncertain"))


def _post_unconfirmed(result: SendResult) -> bool:
    return isinstance(result.raw_response, dict) and bool(result.raw_response.get("post_unconfirmed"))


@dataclass
class _Edits:
    """The edits of one message: one at a time, and none older than the newest that came."""

    newest: int = -1
    one_at_a_time: asyncio.Lock = field(default_factory=asyncio.Lock)


def _target(action: Frame) -> str:
    return str((action.get("metadata") or {}).get("thread_id") or action["chat_id"])


class DiscordOutbound:
    """Serves *server*'s outbound frames with *adapter*. Build it before ``server.start`` and ``adapter.connect``."""

    def __init__(self, adapter: Any, server: ConnectorServer, now: Callable[[], float] = time.monotonic,
                 chats: Optional[Buffer] = None) -> None:
        self._adapter, self._server, self._now = adapter, server, now
        #: Says which chats a message came from (``Buffer.knows_chat``). Without one, none did.
        self._chats = chats if chats is not None else Buffer()
        self._edits: OrderedDict[str, _Edits] = OrderedDict()  # by message id
        self._ops: dict[str, Callable[[Frame], Awaitable[dict[str, Any]]]] = {
            "send": self._send, "edit": self._edit, "delete": self._delete, "typing": self._typing,
            "follow_up": self._follow_up, "send_media": self._send_media, "prompt": self._prompt,
            "prompt_close": self._prompt_close, "react": self._react, "thread_create": self._thread_create}
        self._albums: dict[str, _Album] = {}
        self._commands: OrderedDict[str, _Command] = OrderedDict()  # by interaction id
        self._sent: OrderedDict[str, asyncio.Future[SendResult]] = OrderedDict()  # by send_key
        self._typing_at: dict[str, float] = {}
        self._heard: Any = None
        #: Files waiting to be sent, beside the holder's own file, which names them (``KeptShelf``): the next holder
        #: sends one its gateway had uploaded, and clears what is past its time. In the temp directory each killed
        #: holder left a folder no later one knew.
        kept_in = self._chats.path
        self._uploads = (kept_in.with_name(f"{kept_in.name}.uploads") if kept_in is not None
                         else Path(tempfile.gettempdir()) / f"connector-uploads-{secrets.token_hex(8)}")
        adapter._goes_past_a_refused_part = False  # ``_send_whole`` posts a refused part again, in its place
        receipt = adapter._archived_thread_receipt

        async def receipt_in_our_chat(channel: Any, target: str, content: str, reply_to: Optional[str],
                                      metadata: Optional[dict[str, Any]]) -> None:
            # The adapter says in the parent channel that an archived thread refused a reply: only where the
            # holder may post at all.
            parent_id = adapter._get_parent_channel_id(channel) or (metadata or {}).get("parent_chat_id")
            if parent_id and not await self._is_our_chat(str(parent_id)):
                logger.warning("connector: no receipt in chat %s for the reply archived thread %s refused: %s",
                               parent_id, target, _NOT_OUR_CHAT)
                return
            await receipt(channel, target, content, reply_to, metadata)
        adapter._archived_thread_receipt = receipt_in_our_chat
        server.outbound = self.handle
        server.app.router.add_post("/relay/media", self._receive_file)
        self._listen_for_presses()

    async def handle(self, link: Link, frame: Frame) -> dict[str, Any]:
        action = frame["action"]
        op = str(action.get("op"))
        carry_out = self._ops.get(op)
        if carry_out is None:
            return _failed(f"unsupported op {action.get('op')}")
        if self._adapter._client is None:
            return _failed(_DISCORD_DOWN)
        for chat_id in {str(one) for one in (action.get("chat_id"), (action.get("metadata") or {}).get("thread_id"))
                        if one}:
            ours = await self._is_our_chat(chat_id)
            if ours is None:
                return _failed(_CHAT_NOT_LOOKED_UP)
            if not ours:
                logger.warning("connector: %s to chat %s refused, asked on link %s: %s", op, chat_id, link.name,
                               _NOT_OUR_CHAT)
                return _failed(f"{op}: {_NOT_OUR_CHAT}")
        if op == "edit" and not self._server.is_current(link):
            logger.warning("connector: edit of message %s refused, asked on link %s: %s", action.get("message_id"),
                           link.name, _LINK_REPLACED)
            return _failed(_LINK_REPLACED)
        return await carry_out(action)

    async def _is_our_chat(self, chat_id: str) -> Optional[bool]:
        """Whether the holder may act in *chat_id*: a chat or thread a message of this bot came from, one the
        profile's config names (allowed and free-response channels, the home channel), a thread of such a
        channel, or the DM of a user the config allows. Whoever has the link secret could otherwise post
        wherever the token reaches: other guilds, strangers' DMs. None: Discord could not be asked just now."""
        adapter = self._adapter
        home = getattr(adapter.config, "home_channel", None)
        named = {*adapter._get_allowed_channels(), *adapter._discord_free_response_channels(),
                 *([str(home.chat_id)] if home is not None else [])} - {"*"}
        if self._chats.knows_chat(chat_id) or chat_id in named:
            return True
        try:
            channel = await adapter._resolve_channel(chat_id)
        except Exception as failed:  # health: allow BLE001 -- whatever failed, the chat is not known: nothing is sent
            if isinstance(failed, ValueError) or getattr(failed, "status", None) in (403, 404):
                return False  # no such chat, or not the bot's to see
            logger.warning("connector: chat %s could not be looked up, nothing is sent there: %r", chat_id, failed)
            return None
        parent = getattr(channel, "parent_id", None)
        if parent is not None and (self._chats.knows_chat(str(parent)) or str(parent) in named):
            return True
        recipient = getattr(channel, "recipient", None)
        return recipient is not None and str(recipient.id) in set(adapter._allowed_user_ids) - {"*"}

    # -- text ---------------------------------------------------------------------------------------------------------
    async def _send(self, action: Frame) -> dict[str, Any]:
        metadata, reply_to = action.get("metadata") or {}, action.get("reply_to")
        self._albums.pop(_target(action), None)
        key = str(action.get("send_key") or "")
        if (command := self._commands.get(str(reply_to))) is not None and key not in self._sent:
            reply_to = None  # an interaction id, not a message Discord could quote
            streamed = bool(metadata.get("expect_edits"))
            if command.settle(None if streamed else action["content"]) and not streamed:
                if key:  # the next try of this reply is answered from here, not posted in the channel
                    self._sent[key] = asyncio.get_running_loop().create_future()
                    self._sent[key].set_result(SendResult(success=True))
                return {"success": True}
        if not key:
            # No host sends this again (a cron report), so a part whose connection ended is posted again here. Under a
            # key of its own: Discord then shows a part that had arrived once.
            metadata = {**metadata, "send_key": secrets.token_hex(16), "only_try": True}
            return _answer(await self._send_whole(action, reply_to, metadata))
        # One reply, whatever try of it this is. A try this holder has posted, or is posting, answers the next
        # one: the gateway sends again when it never heard the answer. After a restart of this holder the
        # reply's nonce does the same at Discord, for the few minutes Discord remembers one.
        return await self._once(key, lambda: self._send_whole(action, reply_to, {**metadata, "send_key": key}))

    async def _send_whole(self, action: Frame, reply_to: Any, metadata: dict[str, Any]) -> SendResult:
        """The adapter's send of a reply, delivered only when every part of it is posted. A part Discord refused
        is posted again (``_PART_AGAIN_S``); one that still is not gets ``INCOMPLETE_LINE`` in the chat
        (``UNCONFIRMED_LINE`` when Discord never answered for it), and the
        answer is a failure that names the parts as partly posted. The last try in a forum post goes on past it."""
        adapter, chat_id = self._adapter, action["chat_id"]
        result = await adapter.send(chat_id, action["content"], reply_to=reply_to, metadata=metadata)
        for number, wait in enumerate(_PART_AGAIN_S, 1):
            raw = result.raw_response if isinstance(result.raw_response, dict) else {}
            if result.success or not raw.get("undelivered_chunks"):
                break
            await asyncio.sleep(wait)
            again = await adapter._resume_partial_send(chat_id, result, reply_to=reply_to, metadata=metadata,
                                                       past_refused=number == len(_PART_AGAIN_S))
            if again is None:
                break
            result = again
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        if not result.success and raw.get("undelivered_chunks"):
            logger.error("connector: %d of %d parts of a reply to chat %s were not posted: %s",
                         len(raw["undelivered_chunks"]), raw.get("total_chunks"), _target(action), result.error)
            where = raw.get("thread_id") or metadata.get("thread_id")  # a forum reply is in the thread it opened
            thread = {"thread_id": where} if where else None
            line = UNCONFIRMED_LINE if raw.get("owed_unconfirmed") else INCOMPLETE_LINE
            told = await adapter.send(chat_id, line, metadata=thread)
            if not told.success:
                logger.error("connector: not said in chat %s that the reply is incomplete: %s", _target(action),
                             told.error)
        return result

    async def _once(self, key: str, post: Callable[[], Awaitable[SendResult]]) -> dict[str, Any]:
        """The answer to *post*, made once for *key*: a later try of the same key gets the first one's answer, also
        when that says that the file or the forum post may be there: made again, it would be there twice."""
        posting = self._sent.get(key)
        if posting is None:
            posting = self._sent[key] = asyncio.ensure_future(post())
            while len(self._sent) > _SENT_KEPT:
                self._sent.popitem(last=False)
        try:
            result = await asyncio.shield(posting)
        finally:
            done = posting.done() and not posting.cancelled() and posting.exception() is None
            settled = done and (posting.result().success or _uncertain(posting.result())
                                or _post_unconfirmed(posting.result()))
            if not settled and posting.done() and self._sent.get(key) is posting:
                del self._sent[key]  # not posted: the next try posts
        return _answer(result)

    async def _edit(self, action: Frame) -> dict[str, Any]:
        # A reply's last edit says so (``finalize``): the adapter then posts what does not fit the message as
        # continuations, once for its key: the host makes it again when it never heard the answer. Any other
        # edit it would cut short and report success; refused, the host sends the text it has not shown yet as
        # a new message.
        last = action.get("finalize") is True
        if not last and len(self._adapter.format_message(action["content"])) > self._adapter.MAX_MESSAGE_LENGTH:
            return _failed("the edit does not fit one Discord message")

        seq = action.get("edit_seq") if isinstance(action.get("edit_seq"), int) else None
        edits = self._edits.setdefault(str(action["message_id"]), _Edits())
        self._edits.move_to_end(str(action["message_id"]))
        while len(self._edits) > _EDITS_KEPT:
            self._edits.popitem(last=False)

        async def edit() -> SendResult:
            # Each frame is its own task, and Discord answers them in no order: one edit of a message at a
            # time, and an edit that a newer one overtook while it waited is not made.
            def overtaken() -> Optional[SendResult]:
                if seq is None or seq >= edits.newest:
                    return None
                logger.warning("connector: edit %d of message %s refused: %s (%d)", seq, action["message_id"],
                               _EDIT_SUPERSEDED, edits.newest)
                return SendResult(success=False, message_id=str(action["message_id"]), error=_EDIT_SUPERSEDED)

            if seq is not None:
                edits.newest = max(edits.newest, seq)
            if (refused := overtaken()) is not None:
                return refused
            async with edits.one_at_a_time:
                return overtaken() or await carried_out()

        async def carried_out() -> SendResult:
            metadata = action.get("metadata")
            if last and key:  # the adapter posts the continuations under it, once at Discord too
                metadata = {**(metadata or {}), "send_key": key}
            result = await self._adapter.edit_message(action["chat_id"], action["message_id"], action["content"],
                                                      finalize=last, metadata=metadata)
            raw = result.raw_response
            if last and result.success and isinstance(raw, dict) and raw.get("partial_overflow"):
                # Not all of the reply is shown: the host must not count it delivered. It sends the reply whole.
                return SendResult(success=False, message_id=result.message_id, error=_PART_NOT_POSTED)
            return result
        key = str(action.get("send_key") or "")
        answer = await self._once(key, edit) if last and key else _answer(await edit())
        return {**answer, "partial_overflow": True} if answer.get("error") == _PART_NOT_POSTED else answer

    async def _delete(self, action: Frame) -> dict[str, Any]:
        """Delete a message of the bot's (a host removes the cut beginning of a streamed reply it then posts
        whole). Discord lets a bot that may manage messages delete anyone's: one the bot did not write is
        refused here."""
        try:
            channel = await self._adapter._resolve_channel(_target(action))
            message = await channel.fetch_message(int(action["message_id"]))
            if message.author.id != self._adapter._client.user.id:
                return _failed("delete: not a message of the bot's")
            await message.delete()
        except Exception as exc:  # health: allow BLE001 -- best-effort, as the adapter's own delete: a failure is said
            return _failed(f"delete: {exc}")
        return {"success": True}

    async def _typing(self, action: Frame) -> dict[str, Any]:
        """One POST. The adapter's ``send_typing`` starts a loop that only ``stop_typing`` ends, and no frame says
        stop for Discord."""
        import discord

        client, chat_id = self._adapter._client, str(action["chat_id"])
        if self._typing_at.get(chat_id, float("-inf")) > self._now() - _TYPING_EVERY_S:
            return {"success": True}
        self._typing_at[chat_id] = float("inf")  # one request at a time: discord.py sleeps through a rate limit
        try:
            await client.http.request(discord.http.Route("POST", "/channels/{channel_id}/typing", channel_id=chat_id))
        except Exception as exc:  # health: allow BLE001 -- a typing bubble must not cost anything else
            return _failed(f"typing: {exc}")
        finally:
            self._typing_at[chat_id] = self._now()
        return {"success": True}

    # -- slash commands -----------------------------------------------------------------------------------------------
    def answering(self, sink: Sink) -> Sink:
        """*sink*, with a slash command's answer brought back to the adapter, which shows it to its user only.

        As without a relay, that is the answer a busy session gives at once. A command the host runs as a turn is
        answered in the channel; the host marks a turn's start with a reaction on the event's message id.

        A command Discord let expire before it was deferred has no private reply, so its answer goes to the channel. It
        is named by its interaction id all the same: a host that restarts before it acknowledged the command gets it
        again, and knows it by that id only.
        """
        async def take(inbound: InboundEvent) -> None:
            event = inbound.event
            deferred = event.suppress_public_echo  # the adapter sets it on a slash command it has deferred
            expired = (event.message_type is MessageType.COMMAND and not event.message_id
                       and not event.prompt_response)  # neither a typed command nor a press on a button
            if not (deferred or expired):
                return await sink(inbound)
            interaction = event.raw_message
            command = _Command(inbound.session_key, interaction, expired=not deferred)
            if not deferred:
                command.settle(None)
            inbound.wire["message_id"] = str(interaction.id)  # the host names it in what it sends for this command
            self._commands[str(interaction.id)] = command
            if len(self._commands) > _COMMANDS_KEPT:
                self._commands.popitem(last=False)
            await sink(inbound)
            try:
                event.deferred_reply_text = await asyncio.wait_for(command.answer, _COMMAND_WAIT_S)
            except TimeoutError:
                logger.info("connector: no answer yet to slash command %s; a later one goes to the channel",
                            interaction.id)
        return take

    async def _follow_up(self, action: Frame) -> dict[str, Any]:
        # The session's newest command whose token works. A thread's session is shared, the answer is private to whoever
        # gave the command, and the frame does not say whose it is: any expired command after it must be the same user's.
        given = [c for c in reversed(self._commands.values()) if c.session_key == action["session_key"]]
        command = next((c for c in given if not c.expired), None)
        if command is not None and any(c.interaction.user.id != command.interaction.user.id
                                       for c in given[:given.index(command)]):
            command = None
        if command is None or action["kind"] != "discord.interaction_token":
            return _failed("no such capability for this session")
        if command.settle(action["content"]):
            return {"success": True}
        first = None
        try:
            for part in self._adapter.truncate_message(self._adapter.format_message(action["content"]),
                                                       self._adapter.MAX_MESSAGE_LENGTH):
                sent = await command.interaction.followup.send(part, ephemeral=True, wait=True)
                first = first or str(sent.id)
        except Exception as exc:  # health: allow BLE001 -- an expired token is the usual case; the host decides
            return _failed(f"follow_up: {exc}")
        return {"success": True, "message_id": first}

    # -- files --------------------------------------------------------------------------------------------------------
    async def _receive_file(self, request: web.Request) -> web.StreamResponse:
        """``POST /relay/media``: a session host's file, kept until Discord has it."""
        try:
            self._server.authenticate(request)
        except LinkRefused as refused:
            return web.json_response({"error": str(refused)}, status=401)
        data = bytearray()
        async for chunk in request.content.iter_chunked(1 << 16):
            data += chunk
            if len(data) > MEDIA_MAX_BYTES:
                return web.json_response({"error": "file too large"}, status=413)
        path = await asyncio.to_thread(
            self._store, filename_from_header(request.headers.get("X-Media-Filename")) or "file", bytes(data))
        return web.json_response({"id": self._server.media.put(path), "size": len(data)})

    def _store(self, name: str, data: bytes) -> Path:
        self._uploads.mkdir(mode=0o700, exist_ok=True)
        for old in self._uploads.iterdir():  # uploads that were never sent
            with contextlib.suppress(FileNotFoundError):  # sent, and removed, since it was listed
                if old.stat().st_mtime < time.time() - _UPLOAD_KEEP_S:
                    shutil.rmtree(old, ignore_errors=True)
        folder = self._uploads / secrets.token_hex(8)  # the file keeps its own name: Discord shows it
        folder.mkdir()
        (folder / name).write_bytes(data)
        return folder / name

    async def _send_media(self, action: Frame) -> dict[str, Any]:
        """A file the host names with a key is posted once, whatever try of it this is: the host asks again when it
        never heard the answer. That a try began is noted in the holder's file first: a holder killed before it read
        Discord's answer may have posted the file, so the next one says that it does not know."""
        key = str(action.get("send_key") or "")
        if not key:
            return await self._post_media(action)
        noted = f"media:{key}"

        async def post() -> SendResult:
            if self._chats.has_taken(noted):
                return SendResult(success=False, error="an earlier try of this file had no answer from Discord",
                                  raw_response={"delivery_uncertain": True})
            self._chats.note_taken([noted])
            answer = await self._post_media(action)
            if not answer["success"] and not answer.get("delivery_uncertain"):
                self._chats.forget_taken(noted)  # not posted: the next try posts
            return SendResult(success=answer["success"], message_id=answer.get("message_id"), error=answer.get("error"),
                              raw_response=answer)
        return await self._once(noted, post)

    async def _post_media(self, action: Frame) -> dict[str, Any]:
        source, kind = action["source_url"], action["media_kind"]
        _, uploaded, media_id = urlsplit(source).path.rpartition(_MEDIA_PATH)
        if not uploaded:
            if kind != "image":
                return _failed(f"{kind} by public URL is not supported")
            self._albums.pop(_target(action), None)
            send = self._adapter.send_animation if self._adapter._is_animation_url(source) else self._adapter.send_image
            return _answer(await send(action["chat_id"], source, action.get("content") or None,
                                      metadata=action.get("metadata")))
        path = self._server.media.get(media_id)
        if path is None:
            return _failed("the uploaded file is no longer here")
        try:
            file = await asyncio.to_thread(file_of, action, path)
        except (NotTheFile, OSError) as refused:
            logger.error("connector: a file for chat %s was not posted: %s", _target(action), refused)
            return _failed(str(refused))
        answer = await self._send_file(action, kind, file)
        if answer["success"] and path.parent.parent == self._uploads:  # else the same frame may come again
            await asyncio.to_thread(shutil.rmtree, path.parent, True)
        return answer

    async def _send_file(self, action: Frame, kind: str, path: Path) -> dict[str, Any]:
        adapter, target, caption = self._adapter, _target(action), action.get("content") or None
        album = self._albums.pop(target, None)
        if kind == "image" and album is not None and not caption:
            added = await self._add_to(album, target, path)
            if added:
                self._albums[target] = _Album(album.message_id, album.files + 1, self._now())
                return {"success": True, "message_id": album.message_id}
            if added is None:
                return _answer(SendResult(success=False, error="timed out", raw_response={"delivery_uncertain": True}))
        where: dict[str, Any] = {"metadata": action.get("metadata")}
        if kind == "image":
            result = await adapter.send_image_file(action["chat_id"], str(path), caption, **where)
            if result.success and result.message_id:
                self._albums[target] = _Album(result.message_id, 1, self._now())
        elif kind == "video":
            result = await adapter.send_video(action["chat_id"], str(path), caption, **where)
        elif kind in {"voice", "audio"}:
            result = await adapter.send_voice(action["chat_id"], str(path), caption, is_voice=kind == "voice", **where)
        else:
            result = await adapter.send_document(action["chat_id"], str(path), caption,
                                                 file_name=action.get("filename"), **where)
        return _answer(result)

    async def _add_to(self, album: _Album, target: str, path: Path) -> Optional[bool]:
        """Put *path* into the message of the image before it. None: Discord did not say whether it is there. A host sends an album's images one frame after the
        other; the adapter alone would post them as one message."""
        import discord

        if album.files >= _ALBUM_FILES or self._now() - album.at > _ALBUM_GAP_S:
            return False
        try:
            channel = await self._adapter._resolve_channel(target)
            if await asyncio.to_thread(os.path.getsize, path) > self._adapter._discord_upload_limit_bytes(channel):
                return False  # the adapter's own send says so in the channel
            message = await channel.fetch_message(int(album.message_id))
            try:
                await message.edit(attachments=[*message.attachments, discord.File(str(path), filename=path.name)])
            except Exception as unanswered:  # health: allow BLE001 -- raised again unless the answer was lost
                if not answer_lost(unanswered):
                    raise
                return None
        except Exception as exc:  # health: allow BLE001 -- it then goes out as a message of its own
            logger.warning("connector: image not added to message %s: %s", album.message_id, exc)
            return False
        return True

    # -- buttons ------------------------------------------------------------------------------------------------------
    async def _prompt(self, action: Frame) -> dict[str, Any]:
        import discord

        content, clarify = action["content"], action["prompt_kind"] == "clarify"

        def build(_channel: Any) -> tuple[dict[str, Any], None]:
            view = discord.ui.View(timeout=None)
            for option in action["options"]:
                style = _BUTTON_STYLES.get(option.get("style"), "secondary")
                if clarify and option["id"] != "other":
                    style = "primary"
                view.add_item(discord.ui.Button(
                    label=_prefix_within_utf16_limit(option["label"], _LABEL_LIMIT),
                    style=getattr(discord.ButtonStyle, style),
                    custom_id=f"hp1:{action['prompt_id']}:{option['id']}"))
            # discord.py stores no finished view, so presses reach on_interaction only and survive a restart.
            view.stop()
            if clarify:  # as in the adapter's own card, the question is the heading
                return {"content": content, "view": view}, None
            title = _prefix_within_utf16_limit(self._card_title(action), _TITLE_LIMIT)
            return {"content": content, "embed": discord.Embed(title=title, color=discord.Color.orange()),
                    "view": view}, None

        self._albums.pop(_target(action), None)
        # One card for one prompt id, whatever try of it this is: the host asks again when it never heard the
        # answer, and a second card would leave the first one's buttons dead.
        return await self._once(f"prompt:{action['prompt_id']}", lambda: self._adapter._send_prompt(
            action["chat_id"], action.get("metadata"), build, fail_log="relay prompt"))

    async def _prompt_close(self, action: Frame) -> dict[str, Any]:
        """Switch off the buttons of a question its host says is answered, as the adapter's own card does when
        pressed. The host says so: a press it refused (someone else's question) leaves them on."""
        import discord

        try:
            channel = await self._adapter._resolve_channel(_target(action))
            message = await channel.fetch_message(int(action["message_id"]))
            view = discord.ui.View(timeout=None)
            for row in message.components:
                for button in row.children:
                    view.add_item(discord.ui.Button(label=button.label, style=button.style,
                                                    custom_id=button.custom_id, disabled=True))
            view.stop()
            await message.edit(view=view)
        except Exception as exc:  # health: allow BLE001 -- the host has the answer whatever Discord says here
            return _failed(f"prompt_close: {exc}")
        return {"success": True}

    @staticmethod
    def _card_title(action: Frame) -> str:
        """The adapter's own card titles. A slash confirmation carries its title as a bold first line."""
        if bold := re.match(r"\*\*(.+?)\*\*\n", action["content"]):
            return bold[1]
        return f"⚠️ {t('gateway.exec_approval.header')}"

    def _listen_for_presses(self) -> None:
        """Add our listener to each client the adapter connects, where it wires its plugins' listeners."""
        wire = self._adapter._wire_plugin_handlers

        def wire_and_listen(native: Any = None) -> None:
            wire(native)
            if native is not self._heard:  # called again when a plugin loads later
                self._heard = native
                native.add_listener(self.on_interaction, "on_interaction")
        self._adapter._wire_plugin_handlers = wire_and_listen

    async def on_interaction(self, interaction: Any) -> None:
        """A press on one of our buttons becomes an inbound event with ``prompt_response``; the host that asked
        checks who may answer, and says so in the channel."""
        pressed = RelayDiscordInteractionMixin._decode_prompt_token(
            str((interaction.data or {}).get("custom_id") or ""))
        if pressed is None:
            return
        try:
            await interaction.response.defer()
        except Exception as exc:  # health: allow BLE001 -- the answer still counts when the acknowledgement is late
            logger.warning("connector: press on %s not acknowledged: %s", pressed[0], exc)
        if not self._may_press(interaction):
            return await self._tell(interaction, unauthorized_action_notice(Platform.DISCORD))
        event = self._adapter._build_slash_event(interaction, f"/{pressed[1]}")
        event.prompt_response = {"prompt_id": pressed[0], "option_id": pressed[1],
                                 "prompt_message_id": str(interaction.message.id)}
        try:
            await self._adapter.handle_message(event)
        except Exception:  # health: allow BLE001 -- whatever kept it from the host, the user must hear of it
            logger.exception("connector: press on %s not delivered", pressed[0])
        if not event._gateway_accepted:
            await self._tell(interaction, t("platform.discord.prompt.clarify_not_delivered"))

    def _may_press(self, interaction: Any) -> bool:
        """The adapter's rules for a typed command, and its admins-only switch for approval cards."""
        if not self._adapter._evaluate_slash_authorization(interaction)[0]:
            return False
        extra = self._adapter.config.extra or {}
        if str(extra.get("require_admin_for_exec_approval", False)).strip().lower() not in {"true", "1", "yes"}:
            return True
        buttons = [str(button.custom_id) for row in interaction.message.components for button in row.children]
        is_approval = any(custom_id.endswith(":deny") for custom_id in buttons)
        return not is_approval or str(interaction.user.id) in _coerce_id_list(extra.get("allow_admin_from"))

    @staticmethod
    async def _tell(interaction: Any, text: str) -> None:
        try:
            await interaction.followup.send(text, ephemeral=True)
        except Exception as exc:  # health: allow BLE001 -- a notice only
            logger.info("connector: notice not shown: %s", exc)

    # -- reactions and threads ----------------------------------------------------------------------------------------
    async def _react(self, action: Frame) -> dict[str, Any]:
        adapter, message_id = self._adapter, str(action["message_id"])
        if (command := self._commands.get(message_id)) is not None:
            command.settle(None)  # the host runs it as a turn; an interaction has no message to react to
            return {"success": True}
        if not adapter._reactions_enabled():
            return _failed("reactions are switched off for this bot")
        try:
            channel = await adapter._resolve_channel(action["chat_id"])
            if message_id == str(action["chat_id"]):  # the message a thread was made from is in the parent channel
                channel = adapter._thread_parent_channel(channel)
            message = channel.get_partial_message(int(message_id))
        except Exception as exc:  # health: allow BLE001 -- reactions are cosmetic by contract
            return _failed(f"react: {exc}")
        change = adapter._remove_reaction if action.get("remove") else adapter._add_reaction
        return {"success": True} if await change(message, action["emoji"]) else _failed("Discord refused the reaction")

    async def _thread_create(self, action: Frame) -> dict[str, Any]:
        if action.get("message_id"):
            return _failed("a thread on a message is not supported")  # no session host asks for one
        thread_id = await self._adapter.create_handoff_thread(str(action["chat_id"]), action["thread_name"])
        return {"success": True, "thread_id": thread_id} if thread_id else _failed("Discord created no thread")
