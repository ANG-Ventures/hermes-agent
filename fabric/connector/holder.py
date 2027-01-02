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

A message the gateway said it could not take, five times over ten minutes or more while it took others
(``ChatOwnership``, ``MAX_OFFERS``), goes to ``connector/holder-<bot_id>.dead.jsonl``, mode 0600: one JSON line with
the event and the error of the tries kept. The holder pages once for it (``scripts/lib/episode_pager.py`` of the
install, when there is one; the same text is logged at ERROR either way), naming the chat and the file, and offers
it no more. Nobody has read it, and nothing says it was. The pages go out one at a time, in the file's order;
``holder-<bot_id>.dead.jsonl.paged`` keeps how many lines were paged for and which file they are of, so a holder
that stopped before a page went out pages at its next start, and a file begun after the last was moved away is
paged for from its first line. A line counts once its newline is written. The file takes ``DEAD_LETTER_MAX_BYTES``: a line that would pass it is not
written, the holder pages once that the file is full, and the message stays held until the file is moved away.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from urllib.parse import urlsplit

from aiohttp import web

from agent.deadline import kill_process_tree
from fabric.connector.buffer import Buffer, Entry
from fabric.connector.core.media import MediaShelf
from fabric.connector.core.server import ConnectorServer
from fabric.connector.discord.inbound import DiscordInbound, InboundEvent, discord_descriptor
from fabric.connector.discord.outbound import DISCORD_OPS, DiscordOutbound
from fabric.connector.ownership import MAX_OFFERS, ChatOwnership
from gateway.relay.holder_switch import Holder, dialled
from gateway.relay.media import file_sha256, media_base_url

logger = logging.getLogger(__name__)

STATUS_PATH = "/fabric/holder"
#: What the dead-letter file may hold. A line that would pass it is not written: its message stays in the buffer.
DEAD_LETTER_MAX_BYTES = 32 * 1024 * 1024
#: How long the pages wait after one the pager did not take.
PAGE_AGAIN_S = 60.0
#: How long one run of the pager may take. One that takes longer is ended.
PAGER_TIMEOUT_S = 60.0
#: Ends a line that a write cut short left with no end. With it the line is not JSON, whatever was written of it.
_CUT_SHORT = b" (cut short)\n"
_DISCORD_EPOCH_MS = 1_420_070_400_000
#: A gateway that dials this often inside ``TWIN_WINDOW_S`` while its earlier link is still open is two gateways
#: with one identity, each taking the link from the other (one gateway on a bad line redials far less often).
TWIN_DIALS, TWIN_WINDOW_S = 8, 60.0
#: The pager scripts this process has said are missing.
_NO_PAGER_SAID: set[str] = set()


class HolderFailed(RuntimeError):
    """The process cannot go on; whoever supervises it starts it again."""


class DeadLetterFull(OSError):
    """The dead-letter file is at its bound: the line was not written."""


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

    def owes_unanswered_notice(self, _message_id: str) -> bool:
        """What the gateway took is the gateway's to answer or to tell."""
        return False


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
        adapter.heartbeat_race_rules = True  # no reply waits on this process's reconnect; its restart costs a link
        self._failed: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.server = ConnectorServer(lambda gateway_id: [secret] if gateway_id == holder.gateway_id else [],
                                      public_url=media_base_url(dialled(holder.url)), forwarded=holder.forwarded)
        self.server.media = KeptShelf(buffer)
        self.server.front(holder.bot_id, discord_descriptor(adapter.MAX_MESSAGE_LENGTH, DISCORD_OPS))
        out = DiscordOutbound(adapter, self.server, chats=buffer)
        # A buffer in memory has no file to write beside: it sets nothing down.
        self._dead = dead_letter_path(buffer.path, holder.bot_id) if buffer.path is not None else None
        self._to_page, self._full_paged = asyncio.Event(), False
        self._full_page: asyncio.Task[None] | None = None
        self._taken_over: list[float] = []  # when a gateway dialled while its earlier link was open
        self._twin_page: asyncio.Task[None] | None = None
        self.server.on_link_replaced = self._on_link_replaced
        self._to_page.set()  # what the holder before this one wrote and did not page for
        if self._dead is not None:
            with contextlib.suppress(FileNotFoundError):
                os.chmod(self._dead, 0o600)  # one that came with another mode holds the users' text all the same
            forget_set_down(buffer, self._dead)
        # No session host shows a grant yet, so no key is known and every chat is the gateway's.
        self.ownership = ChatOwnership(self.server, {}, out.handle, say=self._say, coordinator_up=_always,
                                       home=holder.gateway_id, buffer=buffer,
                                       dead_letter=partial(self._set_down, self._dead) if self._dead else None)
        self._sink = out.answering(self.ownership.take)
        DiscordInbound(adapter, self.server.share_file, self._take)
        adapter.set_session_store(Taken(buffer))
        adapter.set_fatal_error_handler(self._on_fatal_error)
        self.server.app.router.add_get(STATUS_PATH, self._status)

    async def run(self) -> None:
        """Until cancelled. Raises :class:`HolderFailed` when Discord is lost for good."""
        at = urlsplit(self._holder.url)
        await self._name_kept_files()  # before a gateway can be given one of them
        await self.server.start("127.0.0.1", at.port or (443 if at.scheme == "https" else 80))
        pages = asyncio.ensure_future(self._page_set_down(self._dead)) if self._dead is not None else None
        lost = asyncio.ensure_future(_page_until_taken(
            f"file-lost-{self._holder.bot_id}-{int(self._buffer.since)}", self._buffer.lost)) if self._buffer.lost else None
        try:
            if not await self._adapter.connect():
                raise HolderFailed(self._adapter.fatal_error_message or "no connection to Discord")
            self._check_bot()
            logger.info("holder: bot %s connected, waiting for gateway %s on %s", self._holder.bot_id,
                        self._holder.gateway_id, self._holder.url)
            raise HolderFailed(await self._failed)
        finally:
            try:
                await self._adapter.disconnect()
                await self.server.stop()
            finally:
                paging = [task for task in (pages, lost, self._full_page, self._twin_page) if task is not None]
                for task in paging:
                    task.cancel()
                await asyncio.gather(*paging, return_exceptions=True)  # each ends the pager it runs

    async def _name_kept_files(self) -> None:
        """Give each file of a message kept by a holder of an older version the SHA-256 the gateway asks for, of the
        file as this computer has it, and the address the gateway dials now (it shows its bearer to no other). One
        that is gone gets neither, and the gateway refuses it."""
        for entry in self._buffer.unacked(self._buffer.chats()):
            files, moved = [], {}
            for file in entry.event.get("media") or ():
                _, shelf, media_id = file["url"].rpartition("/relay/media/")
                path = self.server.media.get(media_id) if shelf else None
                if path is not None:
                    moved[file["url"]] = url = f"{self.server.public_url}{shelf}{media_id}"
                    sha256 = file.get("sha256") or await asyncio.to_thread(file_sha256, path)
                    file = {**file, "url": url, **({"sha256": sha256} if sha256 else {})}
                files.append(file)
            if files != list(entry.event.get("media") or ()):
                urls = [moved.get(url, url) for url in entry.event.get("media_urls") or ()]
                self._buffer.rewrite(entry, {**entry.event, "media": files, "media_urls": urls})

    def _on_link_replaced(self, older: Any, newer: Any) -> None:
        """Two gateways with one identity swap the link back and forth, and each gets some of the messages:
        said once an hour for as long as it goes on. It was not said at all."""
        now = time.monotonic()
        self._taken_over = [at for at in self._taken_over if at > now - TWIN_WINDOW_S] + [now]
        if len(self._taken_over) < TWIN_DIALS or (self._twin_page is not None and not self._twin_page.done()):
            return
        text = (f"Discord holder, bot {self._holder.bot_id}: gateway {self._holder.gateway_id} dialled "
                f"{len(self._taken_over)} times in {TWIN_WINDOW_S:.0f} s while its earlier link was still open "
                f"(last: {older.name} replaced by {newer.name}). Two gateways are probably running with this one "
                f"identity: each takes the link from the other, and a message goes to either. Stop one of them.")
        logger.error("holder: %s", text)
        self._taken_over = []
        self._twin_page = asyncio.ensure_future(_page_until_taken(
            f"twin-{self._holder.bot_id}-{int(time.time() // 3600)}", text))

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
        # The sweep after a restart reads the channels marked active. The adapter marks a DM only when it sends
        # there, and here the reply goes out only when the gateway has answered: a DM whose first message was
        # still waiting when the holder went down was not read for what came meanwhile.
        # A chat seen for the first time is written down before its message is taken: the batched write is up to
        # 10 s late, and a holder killed inside them came back not knowing the chat (what was typed there
        # meanwhile was lost with no word).
        source, recovery = inbound.wire["source"], self._adapter._restart_recovery
        channel = str(source.get("thread_id") or source["chat_id"])
        known = channel in recovery.recent_channels(float("inf"))
        recovery.mark_channel_active(channel)
        if not known:
            await asyncio.to_thread(recovery.flush)
        await self._sink(inbound)

    async def _say(self, event: Mapping[str, Any], line: str) -> bool:
        source = event["source"]
        thread_id = source.get("thread_id")
        result = await self._adapter.send(source["chat_id"], line,
                                          metadata={"thread_id": thread_id} if thread_id else None)
        if not result.success:
            logger.error("holder: not said in chat %s: %s", source["chat_id"], result.error)
        return bool(result.success)

    def _set_down(self, path: Path, entry: Entry) -> None:
        """Write *entry*, which the gateway could not take, to the dead-letter file *path*; the page for it follows
        (``_page_set_down``). Raises OSError when the line is not written: the entry then stays in the buffer."""
        record = {"at": time.time(), "buffer_id": entry.buffer_id, "chat": entry.chat, "tries": entry.tries,
                  "event": entry.event}
        line = (json.dumps(record) + "\n").encode("utf-8")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600), "ab") as out:
            os.fchmod(out.fileno(), 0o600)  # one that was there already has the mode it came with
            size = os.fstat(out.fileno()).st_size
            if size and os.pread(out.fileno(), 1, size - 1) != b"\n":
                # A write cut short left a line with no end, and its message in the buffer, where the gateway may
                # take it yet: ended bare, a line that lacked only its newline would say nobody read that message.
                line = _CUT_SHORT + line
            if size + len(line) > DEAD_LETTER_MAX_BYTES:
                text = (f"Discord holder, bot {self._holder.bot_id}: the dead-letter file {path} is full "
                        f"({DEAD_LETTER_MAX_BYTES} bytes). A message in chat {entry.chat[2]} that gateway "
                        f"{self._holder.gateway_id} cannot take was not written to it and stays held, as will the "
                        f"next ones, until the file is moved away.")
                if not self._full_paged:  # once: every later failed offer of every such message comes here
                    self._full_paged = True
                    logger.error("holder: %s", text)
                    if self._full_page is None or self._full_page.done():
                        self._full_page = asyncio.ensure_future(_page_until_taken(f"dead-full-{self._holder.bot_id}", text))
                raise DeadLetterFull(f"{path} is full")
            out.write(line)
            out.flush()
            os.fsync(out.fileno())
        self._full_paged = False
        last = entry.tries[-1]["error"] if entry.tries else ""
        logger.error("holder: %s Last error: %s", self._set_down_text(path, record), last[:200])
        self._to_page.set()

    def _set_down_text(self, path: Path, record: Mapping[str, Any]) -> str:
        """What the page says. Not the gateway's error text, which may quote the message: that is in the file
        and in this computer's log."""
        return (f"Discord holder, bot {self._holder.bot_id}: a message in chat {record['chat'][2]} failed "
                f"{len(record['tries'])} times at gateway {self._holder.gateway_id} and is set down. Nobody read "
                f"it. It is the line with buffer_id {record['buffer_id']} in {path}, with the error of each try; "
                f"the chat's later messages go on.")

    async def _page_set_down(self, path: Path) -> None:
        """Page for each line of the dead-letter file *path* not paged for yet, one at a time and in order: also
        for the lines a holder before this one wrote and was stopped before it paged."""
        mark = path.with_name(path.name + ".paged")
        while True:
            await self._to_page.wait()
            self._to_page.clear()
            lines, paged = await asyncio.to_thread(_not_paged, path, mark)
            for line in lines[paged:]:
                try:
                    record = json.loads(line)
                    key, text = f"dead-{self._holder.bot_id}-{record['buffer_id']}", self._set_down_text(path, record)
                except (ValueError, TypeError, KeyError, IndexError):
                    logger.error("holder: line %d of %s is not a dead-letter line: not paged for", paged + 1, path)
                else:
                    if not await _page(key, text):
                        await asyncio.sleep(PAGE_AGAIN_S)
                        self._to_page.set()
                        break
                paged += 1
                await asyncio.to_thread(mark.write_text, f"{paged} {_file_of(lines)}", "utf-8")

    async def _status(self, _request: web.Request) -> web.Response:
        """For the operator on this computer: is Discord connected, is the gateway, and what waits for it."""
        client = self._adapter._client
        return web.json_response({
            "bot_id": self._holder.bot_id, "discord_ready": client is not None and client.is_ready(),
            "gateway_id": self._holder.gateway_id,
            "gateway_connected": self.server.link_for(self._holder.gateway_id) is not None,
            "held": len(self._buffer.unacked(self._buffer.chats()))})


async def _page_until_taken(key: str, text: str) -> None:
    while not await _page(key, text):
        await asyncio.sleep(PAGE_AGAIN_S)


async def _page(key: str, text: str) -> bool:
    """One page for *key* through the install's episode pager, which sends a key once. False when the pager did
    not take it. No pager here (a holder's computer may have none): the ERROR line of the caller is all there is.
    The pager and what it started are gone when this returns or is cancelled: the next try runs alone."""
    from hermes_constants import get_default_hermes_root

    script = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
    if not script.is_file():
        # Not taken: the line stays unpaged, and is paged for once a pager is here. Said once, not at every try.
        if str(script) not in _NO_PAGER_SAID:
            _NO_PAGER_SAID.add(str(script))
            logger.error("holder: not paged, no %s on this computer: the ERROR line above is all anyone is told "
                         "until there is one", script)
        return False
    pager = None
    try:
        pager = await asyncio.create_subprocess_exec(
            sys.executable, str(script), "page", "--producer", "discord-holder", "--key", key, "--via", "fleet-alert",
            "--subsystem", "discord-holder", "--remind-h", "inf", "--text", text,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)  # detached-spawn: ok — awaited; a timeout or a cancel ends its group below
        code = await asyncio.wait_for(pager.wait(), PAGER_TIMEOUT_S)
    except (OSError, asyncio.TimeoutError) as failed:
        logger.error("holder: not paged for %s: %r", key, failed)
        return False
    finally:
        if pager is not None and pager.returncode is None:
            kill_process_tree(pager.pid)
            with contextlib.suppress(asyncio.TimeoutError):  # killed: what is left is the kernel's to end
                await asyncio.wait_for(pager.wait(), 10)
    if code:
        logger.error("holder: not paged for %s: the pager exited %d", key, code)
    return not code


def _written(path: Path) -> list[bytes]:
    """The lines of the dead-letter file *path* that were written whole. What follows the last newline is a write
    cut short: its message is still in the buffer, and the next line written ends it as one that is not JSON."""
    return path.read_bytes().split(b"\n")[:-1] if path.exists() else []


def _file_of(lines: list[bytes]) -> str:
    """Which dead-letter file *lines* are of: its first line, which has the time it was written."""
    return hashlib.sha256(lines[0]).hexdigest()


def _not_paged(path: Path, mark: Path) -> tuple[list[bytes], int]:
    """The lines of the dead-letter file *path*, and how many of them *mark* says were paged for."""
    lines = _written(path)
    try:
        count, of = mark.read_text(encoding="utf-8").split()
        paged = int(count)
    except (OSError, ValueError):
        return lines, 0
    # Moved away or cut, and whatever was begun since: what is in it now was not paged for.
    return lines, paged if 0 < paged <= len(lines) and of == _file_of(lines) else 0


def forget_set_down(buffer: Buffer, path: Path) -> None:
    """Forget the entries of *buffer* that the dead-letter file *path* already holds: a holder killed between the
    line and the forgetting must not offer the message again, nor write its line twice. The line must be of this
    very event: a buffer file begun anew gives the same ids to other messages."""
    waiting = {entry.buffer_id: entry for entry in buffer.unacked(buffer.chats()) if len(entry.tries) >= MAX_OFFERS}
    if not waiting or not path.exists():
        return
    for line in _written(path):
        try:
            record = json.loads(line)
            entry = waiting.get(record["buffer_id"])
            same = entry is not None and record["event"] == entry.event and tuple(record["chat"]) == entry.chat
        except (ValueError, TypeError, KeyError):
            continue
        if same:
            logger.warning("holder: message %s is in %s already and is offered no more", entry.buffer_id, path)
            buffer.ack(entry.buffer_id)
            del waiting[entry.buffer_id]


def dead_letter_path(buffer_file: Path, bot_id: str) -> Path:
    """Where the holder writes what it stops offering: beside the buffer's file."""
    return buffer_file.with_name(f"holder-{bot_id}.dead.jsonl")


async def _always() -> bool:
    return True


#: The sqlite results that say a file is no database (any more). Every other error leaves the file where it is.
_NO_DATABASE = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def open_buffer(home: Path, bot_id: str) -> Buffer:
    """The holder's file for the bot in *home*. Another bot put in the same home gets a file of its own: it may not
    hand on what was said to the first."""
    path = home / "connector" / f"holder-{bot_id}.db"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    was_empty = path.exists() and path.stat().st_size == 0
    try:
        buffer = Buffer(path=path)
    except sqlite3.DatabaseError as damaged:
        if getattr(damaged, "sqlite_errorcode", sqlite3.SQLITE_CORRUPT) & 0xFF not in _NO_DATABASE:
            raise  # locked, busy, the disk: the file is whole, and what it holds is still owed
        # Not a database any more. The holder used to exit 1 on it at every start, for ever. Set aside, never
        # deleted: what it held may still be read by hand.
        aside = path.with_name(f"{path.name}.damaged-{time.time_ns()}")
        os.replace(path, aside)
        for sidecar in ("-journal", "-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                os.replace(f"{path}{sidecar}", f"{aside}{sidecar}")
        buffer = Buffer(path=path)
        buffer.lost = (f"Discord holder, bot {bot_id}: its file {path} was damaged ({damaged}) and is set aside as "
                       f"{aside}. The messages it held for the gateway are not offered any more, and nobody "
                       f"read them: they are in that file, if it can still be read. The holder goes on with a "
                       f"new file.")
    else:
        if was_empty:
            # sqlite takes an empty file for a new database, with no word.
            buffer.lost = (f"Discord holder, bot {bot_id}: its file {path} was there and empty. If it was cut "
                           f"to nothing, the messages it held for the gateway are gone, and nobody read them.")
    if buffer.lost:
        logger.error("holder: %s", buffer.lost)
    return buffer
