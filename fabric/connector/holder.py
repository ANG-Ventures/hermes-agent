"""The holder as a process: one bot's Discord connection, on another computer than the gateway that answers.

It is our Discord adapter behind ``ConnectorServer``. What the adapter admits is written to the holder's own file,
then to the gateway, and forgotten when the gateway has taken it; what the gateway says goes out through the adapter.

The holder reads the same settings as the gateway: a home with a copy of the profile's ``config.yaml`` and a ``.env``
with ``DISCORD_BOT_TOKEN``, the ``DISCORD_*`` and ``GATEWAY_ALLOW*`` lines (who may talk to the bot is decided here,
the gateway does not ask again) and ``GATEWAY_RELAY_SECRET``. It listens where
``platforms.discord.holder.url`` points, on this computer's loopback; the gateway's computer reaches it by an ssh
forward of the same port. In that home it keeps ``connector/holder-<bot_id>.db``: messages of the chats, mode 0600.

After a restart it sends what the gateway had not taken, and reads each recent channel's history for what was sent
while it was down, by the adapter's own restart sweep (``Taken`` is the transcript that sweep asks). It does the same
after a lost Discord connection. What was sent before the holder's very first start was the gateway's to answer.

A message the gateway said five times it could not take (``ChatOwnership``, ``MAX_OFFERS``) goes to
``connector/holder-<bot_id>.dead.jsonl``, mode 0600: one JSON line with the event and the error of each try. The
holder pages once for it (``scripts/lib/episode_pager.py`` of the install, when there is one; the same text is logged
at ERROR either way), naming the chat and the file, and offers it no more. Nobody has read it, and nothing says it was.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from urllib.parse import urlsplit

from aiohttp import web

from fabric.connector.buffer import Buffer, Entry
from fabric.connector.core.media import MediaShelf
from fabric.connector.core.server import ConnectorServer
from fabric.connector.discord.inbound import DiscordInbound, InboundEvent, discord_descriptor
from fabric.connector.discord.outbound import DISCORD_OPS, DiscordOutbound
from fabric.connector.ownership import ChatOwnership
from gateway.relay.holder_switch import Holder

logger = logging.getLogger(__name__)

STATUS_PATH = "/fabric/holder"
_DISCORD_EPOCH_MS = 1_420_070_400_000


class HolderFailed(RuntimeError):
    """The process cannot go on; whoever supervises it starts it again."""


class Taken:
    """The session store the adapter's restart sweep asks "was this message handled?", answered from the buffer."""

    _entries = {"taken": SimpleNamespace(session_id="taken")}

    def __init__(self, buffer: Buffer) -> None:
        self._buffer = buffer

    def _ensure_loaded(self) -> None:
        """All there is, is there."""

    def _generate_session_key(self, _source: Any) -> str:
        return "taken"

    def has_platform_message_id_answerable(self, _session_id: str, message_id: str) -> tuple[bool, bool]:
        sent_at = ((int(message_id) >> 22) + _DISCORD_EPOCH_MS) / 1000  # a Discord id begins with its time
        return True, sent_at < self._buffer.since or self._buffer.has_taken(message_id)

    def knows_platform_message_id_answerable(self, message_id: str, _adapter: object) -> tuple[bool, bool]:
        return self.has_platform_message_id_answerable("", message_id)


class KeptShelf(MediaShelf):
    """The server's shelf on the buffer's file: an id is good as long as an event that names it waits, however long
    the gateway is away and whether or not the holder restarted meanwhile."""

    def __init__(self, buffer: Buffer) -> None:
        super().__init__()
        self._buffer = buffer

    def put(self, path: str | Path) -> str:
        media_id = secrets.token_hex(16)
        self._buffer.note_file(media_id, str(path))
        return media_id

    def get(self, media_id: str) -> Path | None:
        path = self._buffer.file(media_id)
        return Path(path) if path is not None and Path(path).is_file() else None


def adapter_config(discord: Any) -> Any:
    """*discord*, the profile's ``PlatformConfig``, as the holder runs it."""
    extra = {**discord.extra, "missed_message_backfill": {"enabled": False}}  # it looks for the answers of a session
    return replace(discord, enabled=True, disabled_by_relay=False, extra=extra)


class DiscordHolder:
    """*adapter* is a ``DiscordAdapter`` that is not connected yet."""

    def __init__(self, adapter: Any, holder: Holder, secret: str, buffer: Buffer) -> None:
        self._adapter, self._holder, self._buffer, self._is_our_bot = adapter, holder, buffer, False
        self._failed: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.server = ConnectorServer(lambda gateway_id: [secret] if gateway_id == holder.gateway_id else [],
                                      public_url=holder.url)
        self.server.media = KeptShelf(buffer)
        self.server.front(holder.bot_id, discord_descriptor(adapter.MAX_MESSAGE_LENGTH, DISCORD_OPS))
        out = DiscordOutbound(adapter, self.server)
        # No session host shows a grant yet, so no key is known and every chat is the gateway's.
        self.ownership = ChatOwnership(self.server, {}, out.handle, say=self._say, coordinator_up=_always,
                                       home=holder.gateway_id, buffer=buffer,
                                       # A buffer in memory has no file to write beside: it sets nothing down.
                                       dead_letter=partial(self._set_down, dead_letter_path(buffer.path, holder.bot_id))
                                       if buffer.path is not None else None)
        self._pages: set[asyncio.Task[None]] = set()
        self._sink = out.answering(self.ownership.take)
        DiscordInbound(adapter, self.server.share_file, self._take)
        adapter.set_session_store(Taken(buffer))
        adapter.set_fatal_error_handler(self._on_fatal_error)
        self.server.app.router.add_get(STATUS_PATH, self._status)

    async def run(self) -> None:
        """Until cancelled. Raises :class:`HolderFailed` when Discord is lost for good."""
        at = urlsplit(self._holder.url)
        await self.server.start("127.0.0.1", at.port or (443 if at.scheme == "https" else 80))
        try:
            if not await self._adapter.connect():
                raise HolderFailed(self._adapter.fatal_error_message or "no connection to Discord")
            self._check_bot()
            logger.info("holder: bot %s connected, waiting for gateway %s on %s", self._holder.bot_id,
                        self._holder.gateway_id, self._holder.url)
            raise HolderFailed(await self._failed)
        finally:
            await self._adapter.disconnect()
            await self.server.stop()

    def _on_fatal_error(self, adapter: Any) -> None:
        if not self._failed.done():
            self._failed.set_result(adapter.fatal_error_message or "the connection to Discord is lost")

    def _check_bot(self) -> None:
        if self._is_our_bot:  # one adapter, one token; its client is gone while a last batch is still handed over
            return
        user_id = str(self._adapter._client.user.id)
        if user_id != self._holder.bot_id:
            raise HolderFailed(f"the token is bot {user_id}'s, platforms.discord.holder.bot_id says "
                               f"{self._holder.bot_id}")
        self._is_our_bot = True

    async def _take(self, inbound: InboundEvent) -> None:
        self._check_bot()  # Discord sends messages before ``connect`` has returned
        await self._sink(inbound)

    async def _say(self, event: Mapping[str, Any], line: str) -> None:
        source = event["source"]
        thread_id = source.get("thread_id")
        result = await self._adapter.send(source["chat_id"], line,
                                          metadata={"thread_id": thread_id} if thread_id else None)
        if not result.success:
            logger.error("holder: not said in chat %s: %s", source["chat_id"], result.error)

    def _set_down(self, path: Path, entry: Entry) -> None:
        """Write *entry*, which the gateway could not take ``MAX_OFFERS`` times, to the dead-letter file *path* and
        page once for it. Raises OSError when the line is not written: the entry then stays in the buffer."""
        line = json.dumps({"at": time.time(), "buffer_id": entry.buffer_id, "chat": entry.chat,
                           "tries": entry.tries, "event": entry.event})
        with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600), "a", encoding="utf-8") as out:
            out.write(line + "\n")
            out.flush()
            os.fsync(out.fileno())
        last = entry.tries[-1]["error"] if entry.tries else ""
        text = (f"Discord holder, bot {self._holder.bot_id}: a message in chat {entry.chat[2]} failed "
                f"{len(entry.tries)} times at gateway {self._holder.gateway_id} and is set down. Nobody read it. "
                f"It is the line with buffer_id {entry.buffer_id} in {path}; the chat's later messages go on. "
                f"Last error: {last[:200]}")
        logger.error("holder: %s", text)
        page = asyncio.ensure_future(_page(f"dead-{self._holder.bot_id}-{entry.buffer_id}", text))
        self._pages.add(page)
        page.add_done_callback(self._pages.discard)

    async def _status(self, _request: web.Request) -> web.Response:
        """For the operator on this computer: is Discord connected, is the gateway, and what waits for it."""
        client = self._adapter._client
        return web.json_response({
            "bot_id": self._holder.bot_id, "discord_ready": client is not None and client.is_ready(),
            "gateway_id": self._holder.gateway_id,
            "gateway_connected": self.server.link_for(self._holder.gateway_id) is not None,
            "held": len(self._buffer.unacked(self._buffer.chats()))})


async def _page(key: str, text: str) -> None:
    """One page for *key* through the install's episode pager, which sends a key once. No pager here (a holder's
    computer may have none): the ERROR line above is all there is."""
    from hermes_constants import get_default_hermes_root

    script = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
    if not script.is_file():
        logger.error("holder: not paged, no %s on this computer", script)
        return
    try:
        pager = await asyncio.create_subprocess_exec(
            sys.executable, str(script), "page", "--producer", "discord-holder", "--key", key, "--via", "fleet-alert",
            "--subsystem", "discord-holder", "--remind-h", "inf", "--text", text,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        code = await asyncio.wait_for(pager.wait(), 60)
    except (OSError, asyncio.TimeoutError) as failed:
        logger.error("holder: not paged for %s: %r", key, failed)
        return
    if code:
        logger.error("holder: not paged for %s: the pager exited %d", key, code)


def dead_letter_path(buffer_file: Path, bot_id: str) -> Path:
    """Where the holder writes what it stops offering: beside the buffer's file."""
    return buffer_file.with_name(f"holder-{bot_id}.dead.jsonl")


async def _always() -> bool:
    return True


def open_buffer(home: Path, bot_id: str) -> Buffer:
    """The holder's file for the bot in *home*. Another bot put in the same home gets a file of its own: it may not
    hand on what was said to the first."""
    path = home / "connector" / f"holder-{bot_id}.db"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Buffer(path=path)
