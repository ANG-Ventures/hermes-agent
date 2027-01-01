"""Telegram's outbound side: what a session host asks for (contract section 4), done with our Telegram adapter's calls.

The adapter keeps its own rules: MarkdownV2 and its plain fallback, splitting, topics, flood waits, upload limits.
Added here is what the relay leaves to the connector: uploaded files, buttons whose tap goes back as an event, and
edits that wait for their turn. A host sends an album's images one by one, so each is a message of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import web

from fabric.connector.core.auth import LinkRefused
from fabric.connector.core.media import NotTheFile, file_of
from fabric.connector.core.server import ConnectorServer, Frame, Link
from fabric.connector.telegram.inbound import ID_MARK
from gateway.platforms.base import SendResult
from gateway.relay.media import MEDIA_MAX_BYTES, filename_from_header

logger = logging.getLogger(__name__)

#: The operations :class:`TelegramOutbound` carries out, for ``telegram_descriptor``.
TELEGRAM_OPS = ("send", "edit", "delete", "typing", "send_media", "prompt", "react", "thread_create")

# "send_path_degraded" would make a session host's ledger wait for the *relay* to reconnect, but here the relay is up
# and Telegram is not. The word "network" makes the host retry, then its ledger redeliver on a timer.
_TELEGRAM_DOWN = "the connector's network connection to Telegram is down"
_MEDIA_PATH = "/relay/media/"
_UPLOAD_KEEP_S = 3600.0
#: What a host's stream reads from a result besides success, message_id and error.
_DETAILS = ("partial_overflow", "delivered_chunks", "total_chunks", "last_message_id", "continuation_message_ids",
            "delivery_uncertain", "deferred_upload", "failure_notice_sent")


def _failed(error: str) -> dict[str, Any]:
    return {"success": False, "error": error}


def _answer(result: SendResult) -> dict[str, Any]:
    raw = result.raw_response if isinstance(result.raw_response, dict) else {}
    answer = {name: raw[name] for name in _DETAILS if name in raw}
    if not result.success and any(map(raw.get, ("delivery_uncertain", "partial_overflow", "deferred_upload"))):
        # All or part of it may be in the chat, or the adapter sends the file itself once Telegram's flood wait is
        # over: the same frame must not post it again.
        answer["ambiguous"] = True
    error = _TELEGRAM_DOWN if result.error == "send_path_degraded" else result.error
    return {**answer, "success": result.success, "message_id": result.message_id, "error": error}


def _native_ids(fields: Frame) -> dict[str, Any]:
    """*fields* with Telegram's own message ids: an inbound event may carry a marked one (``inbound._wire_id``)."""
    return {name: value.partition(ID_MARK)[0] if isinstance(value, str) and (
        name == "reply_to" or name.endswith("message_id")) else value for name, value in fields.items()}


class TelegramOutbound:
    """Serves *server*'s outbound frames with *adapter*. Build it before ``server.start``."""

    def __init__(self, adapter: Any, server: ConnectorServer) -> None:
        self._adapter, self._server = adapter, server
        self._ops: dict[str, Callable[[Frame], Awaitable[dict[str, Any]]]] = {
            "send": self._send, "edit": self._edit, "delete": self._delete, "typing": self._typing,
            "send_media": self._send_media, "prompt": self._prompt, "react": self._react,
            "thread_create": self._thread_create}
        self._uploads = Path(tempfile.mkdtemp(prefix="connector-uploads-"))
        server.outbound = self.handle
        server.app.router.add_post("/relay/media", self._receive_file)

    async def handle(self, _link: Link, frame: Frame) -> dict[str, Any]:
        action = _native_ids(frame["action"])
        if action.get("metadata"):
            action["metadata"] = _native_ids(action["metadata"])
        carry_out = self._ops.get(str(action.get("op")))
        if carry_out is None:
            return _failed(f"unsupported op {action.get('op')}")
        if self._adapter._bot is None:
            return _failed(_TELEGRAM_DOWN)
        return await carry_out(action)

    # -- text ---------------------------------------------------------------------------------------------------------
    async def _send(self, action: Frame) -> dict[str, Any]:
        adapter, chat_id = self._adapter, action["chat_id"]
        where: dict[str, Any] = {"reply_to": action.get("reply_to"), "metadata": action.get("metadata")}
        result = await adapter.send(chat_id, action["content"], **where)
        if not result.success:  # the rest of a split text, when it is certain that it never left
            rest = await adapter._resume_partial_send(chat_id, result, **where)
            # A part whose answer was lost stays in doubt, whatever became of the parts after it.
            if rest is not None and not (result.raw_response or {}).get("delivery_uncertain"):
                result = rest
        return _answer(result)

    async def _edit(self, action: Frame) -> dict[str, Any]:
        # The frame does not say whether this is the last edit. The adapter would cut an oversized preview short and
        # report success; refused, the host sends the text it has not shown yet as a new message.
        adapter, chat_id, content = self._adapter, action["chat_id"], action["content"]
        # It measures the text as it came, and Telegram the formatted one.
        if max(map(adapter.message_len_fn, (content, adapter.format_message(content)))) > adapter.MAX_MESSAGE_LENGTH:
            return _failed("the edit does not fit one Telegram message")
        # For the same reason it waits for the chat's next slot, where the adapter would skip a preview.
        while (wait_s := adapter._chat_outbound_slot_remaining(chat_id)) > 0:
            await asyncio.sleep(wait_s)
        return _answer(await adapter.edit_message(chat_id, action["message_id"], content,
                                                  metadata=action.get("metadata")))

    async def _delete(self, action: Frame) -> dict[str, Any]:
        gone = await self._adapter.delete_message(action["chat_id"], action["message_id"])
        return {"success": True} if gone else _failed("Telegram did not delete the message")

    async def _typing(self, action: Frame) -> dict[str, Any]:
        await self._adapter.send_typing(action["chat_id"], metadata=action.get("metadata"))
        return {"success": True}

    # -- files --------------------------------------------------------------------------------------------------------
    async def _receive_file(self, request: web.Request) -> web.StreamResponse:
        """``POST /relay/media``: a session host's file, kept until Telegram has it."""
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
        for old in self._uploads.iterdir():  # uploads that were never sent
            with contextlib.suppress(FileNotFoundError):  # sent, and removed, since it was listed
                if old.stat().st_mtime < time.time() - _UPLOAD_KEEP_S:
                    shutil.rmtree(old, ignore_errors=True)
        folder = self._uploads / secrets.token_hex(8)  # the file keeps its own name: Telegram shows it
        folder.mkdir()
        (folder / name).write_bytes(data)
        return folder / name

    async def _send_media(self, action: Frame) -> dict[str, Any]:
        adapter, source, kind = self._adapter, action["source_url"], action["media_kind"]
        chat_id, caption = action["chat_id"], action.get("content") or None
        where: dict[str, Any] = {"reply_to": action.get("reply_to"), "metadata": action.get("metadata")}
        _, uploaded, media_id = urlsplit(source).path.rpartition(_MEDIA_PATH)
        if not uploaded:
            if kind != "image":
                return _failed(f"{kind} by public URL is not supported")
            if urlsplit(source).scheme not in {"http", "https"}:  # the library would read it as a file of ours
                return _failed("source_url is neither an uploaded file nor a public URL")
            send = adapter.send_animation if adapter._is_animation_url(source) else adapter.send_image
            return _answer(await send(chat_id, source, caption, **where))
        path = self._server.media.get(media_id)
        if path is None:
            return _failed("the uploaded file is no longer here")
        try:
            file = str(await asyncio.to_thread(file_of, action, path))
        except (NotTheFile, OSError) as refused:
            logger.error("connector: a file for chat %s was not posted: %s", chat_id, refused)
            return _failed(str(refused))
        if kind == "image":
            result = await adapter.send_image_file(chat_id, file, caption, **where)
        elif kind == "video":
            result = await adapter.send_video(chat_id, file, caption, **where)
        elif kind in {"voice", "audio"}:
            result = await adapter.send_voice(chat_id, file, caption, is_voice=kind == "voice", **where)
        else:
            result = await adapter.send_document(chat_id, file, caption, file_name=action.get("filename"), **where)
        if result.success and path.parent.parent == self._uploads:  # else the same frame may come again
            await asyncio.to_thread(shutil.rmtree, path.parent, True)
        return _answer(result)

    # -- buttons, reactions, topics -----------------------------------------------------------------------------------
    async def _prompt(self, action: Frame) -> dict[str, Any]:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        adapter, metadata = self._adapter, action.get("metadata")

        def build() -> tuple[str, Any, None]:
            buttons = [InlineKeyboardButton(option["label"], callback_data=f"hp1:{action['prompt_id']}:{option['id']}")
                       for option in action["options"]]
            rows = [[b] for b in buttons] if action["prompt_kind"] == "clarify" else adapter._rows_of_two(buttons)
            return adapter.format_message(action["content"]), InlineKeyboardMarkup(rows), None

        return _answer(await adapter._send_prompt(
            "relay prompt", action["chat_id"], metadata, build, thread_id=adapter._metadata_thread_id(metadata),
            reply_to_mode=adapter._reply_to_mode))

    async def _react(self, action: Frame) -> dict[str, Any]:
        if not self._adapter._reactions_enabled():
            return _failed("reactions are switched off for this bot")
        emoji = None if action.get("remove") else action["emoji"]  # Telegram sets a message's reactions as a whole
        done = await self._adapter._set_reaction(action["chat_id"], action["message_id"], emoji)
        return {"success": True} if done else _failed("Telegram refused the reaction")

    async def _thread_create(self, action: Frame) -> dict[str, Any]:
        thread_id = await self._adapter.create_handoff_thread(str(action["chat_id"]), action["thread_name"])
        return {"success": True, "thread_id": thread_id} if thread_id else _failed("Telegram created no topic")
