"""Resend claimed delivery-ledger rows: one queue per chat, chats side by side.

``ChatResends`` keeps the rows each chat is owed. A chat's *line* is the one task that sends them, oldest first,
so a blocked send holds its own chat only. A new reply waits until its chat's older rows are settled
(``older_replies_first``). A line whose send hangs, or that has run for ``LINE_DEADLINE_SECONDS``, is parked: its
rows go back to ``failed`` for the retry timer and the chat moves on, so those rows may arrive out of order.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Optional

from gateway.config import Platform
from gateway.inbound_reply_context import record_replayed_cron, recording_cron_delivery
from gateway.relay.obligation_replay import (
    record_delivered, relay_refused_before_sending, resolve_obligation_adapter, send_relay_obligation)

logger = logging.getLogger("gateway.run")

# Resends in flight per bot. The key is (platform, profile), so an adapter and its replacement, which share the
# bot's token and its flood limits, share the count. A split reply sends its parts one after another inside its
# one slot, so this caps open requests; the request rate is at most this over the platform's round trip. It is
# also the most replies one crash can show twice.
MAX_CONCURRENT_RESENDS = 2
# For one send, and for a line to start its last one. Longer than one request may take on its own (Telegram gives
# up after 30 s, Matrix after 45 s), with room for a long split reply, so a cut send is one that hangs.
LINE_DEADLINE_SECONDS = 120.0
_UNWIND_SECONDS = 5.0  # how long a cancelled send may take to end
_HELD = "resend held back"  # an ordinary error to the ledger, so the retry timer owns the row

TEARDOWN = "adapter teardown"  # the cancel message of ``BasePlatformAdapter.cancel_background_tasks``

_OWED = "_owed"  # set on a claimed row by ChatResends.add

Bot = tuple[str, str]
Chat = tuple[str, str, str, str]


def chat_key(platform: Any, profile: Optional[str], chat_id: Any, thread_id: Any) -> Chat:
    """A thread or topic is its own conversation: replies in one wait only for each other."""
    return str(getattr(platform, "value", platform)), profile or "default", str(chat_id), str(thread_id or "")


@dataclass(eq=False)
class Owed:
    """One claimed row. ``settled`` is True once it was delivered, False once it went back to the ledger."""
    row: dict
    settled: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    @property
    def key(self) -> Chat:
        return chat_key(self.row["platform"], self.row.get("profile"), self.row["chat_id"], self.row.get("thread_id"))

    def settle(self, delivered: bool) -> None:
        if not self.settled.done():
            self.settled.set_result(delivered)


def chat_resends(runner) -> "ChatResends":
    return runner.__dict__.setdefault("_chat_resends", ChatResends(runner))


async def older_replies_first(runner, key: Chat, obligation_id: str) -> None:
    """Called before a new reply's send. Free when nothing is being resent."""
    resends = getattr(runner, "__dict__", {}).get("_chat_resends")
    if resends is None:
        return
    try:
        await resends.older_first(key)
    except asyncio.CancelledError as cut:
        if TEARDOWN in cut.args:  # never sent, and its sender dies with the old adapter. A user's /stop is not this.
            await runner._release_runtime_claim_quiet(obligation_id, "failed to hold back reply %s", error=_HELD)
            if not resends._closed:
                await runner._arm_flood_timers_quiet()
        raise


async def close_resends(runner) -> None:
    if (resends := runner.__dict__.get("_chat_resends")) is not None:
        await resends.close()


class ChatResends:
    def __init__(self, runner):
        self.runner = runner
        self.owed: dict[Chat, list[Owed]] = {}
        self.lines: dict[Chat, asyncio.Task] = {}
        self._passes: dict[Bot, asyncio.Lock] = {}
        self._pass_tasks: set[asyncio.Task] = set()
        self._refunded: set[str] = set()  # last attempts given back once after a hung send
        self._closed = False

    async def run_pass(self, bot: Bot, claim: Callable[[], Awaitable[int]]) -> int:
        """Run one claiming pass of ``bot`` after the ones before it, so rows join their chats in claim order.
        It is its own task: a cancelled caller (/stop, a retired adapter) takes no other chat's rows with it."""
        async def in_turn() -> int:
            async with self._passes.setdefault(bot, asyncio.Lock()):
                try:
                    async with asyncio.timeout(LINE_DEADLINE_SECONDS):  # a hung store must not hold the next pass
                        return 0 if self._closed else await claim()
                except TimeoutError:
                    logger.warning("a %s redelivery pass hung; its rows wait for the next one", bot[0])
                    return 0
        task = asyncio.create_task(in_turn(), name="resend-pass:{}:{}".format(*bot))
        return await asyncio.shield(self.runner._track_task_in(self._pass_tasks, task))

    def add(self, rows: list[dict]) -> list[Owed]:
        """Own these claimed rows from here on. ``fill`` starts them; so does a new reply in their chat."""
        for row in rows:
            if _OWED not in row:
                row[_OWED] = owed = Owed(row)
                self.owed.setdefault(owed.key, []).append(owed)
        return [row[_OWED] for row in rows]

    def fill(self, bot: Bot) -> None:
        """Start waiting chats of ``bot``, longest waiting first, up to the bound."""
        free = MAX_CONCURRENT_RESENDS - sum(key[:2] == bot for key in self.lines)
        waiting = [key for key in self.owed if key[:2] == bot and key not in self.lines]
        for key in waiting[:max(free, 0)]:
            self._start(key)

    async def older_first(self, key: Chat) -> None:
        """Wait until every row the chat was owed before now is settled. It starts the chat's line even
        with every slot taken: a new reply must not wait for other chats' blocked sends."""
        before = time.time()
        while not self._closed:
            # Asked again after every wait: a running pass may hold rows of this chat that are not queued yet.
            claiming = self._passes.get(key[:2])
            if claiming is not None and claiming.locked():
                with suppress(TimeoutError):
                    async with asyncio.timeout(LINE_DEADLINE_SECONDS), claiming:
                        pass
            older = [o.settled for o in self.owed.get(key, ()) if o.row["created_at"] < before]
            if not older:
                return
            self._start(key)
            await asyncio.wait(older)

    async def close(self) -> None:
        """Gateway stop: end every pass and send, wait for them, and give every unsent row back."""
        self._closed = True
        tasks = [*self._pass_tasks, *self.lines.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_UNWIND_SECONDS)
        for key in list(self.owed):
            await self._park(key)

    def _start(self, key: Chat) -> None:
        if key not in self.lines and not self._closed:
            line = self.lines[key] = asyncio.create_task(self._line(key), name="resend:{}:{}".format(*key[:2]))
            background = getattr(self.runner, "_background_tasks", None)
            if background is not None:  # scale-to-zero reads this set: a gateway that still owes replies is busy
                self.runner._track_task_in(background, line)

    async def _line(self, key: Chat) -> None:
        clock, refused = asyncio.get_running_loop().time, False
        until = clock() + LINE_DEADLINE_SECONDS
        try:
            while rows := self.owed.get(key):
                owed = min(rows, key=lambda o: o.row["created_at"])
                delivered = await self._resend(owed) if clock() < until else None
                if delivered is None:
                    await self._park(key, keep_last_attempts=True)
                    return
                rows.remove(owed)
                owed.settle(delivered)
                refused |= not delivered
                if refused and not rows:
                    refused = False
                    await self.runner._arm_flood_timers_quiet()
            self.owed.pop(key, None)
        except Exception:
            logger.exception("resending to one %s chat failed; its rows go back to the ledger", key[0])
            await self._park(key)
        finally:
            self.lines.pop(key, None)
            if self.owed.get(key):  # kept, or queued while this line was parking
                self._start(key)
            if not self._closed:
                self.fill(key[:2])

    async def _park(self, key: Chat, *, keep_last_attempts: bool = False) -> None:
        """Give the chat's unsettled rows back without spending an attempt (the ledger skips the settled ones)
        and arm their timer. One thread hop, which a cancel cannot cut short. No timer retries a row whose last
        attempt this claim is, so ``keep_last_attempts`` leaves those queued for the chat's next line."""
        from gateway.delivery_ledger import MAX_ATTEMPTS, is_reconnect_only, release_runtime_claim
        parked = self.owed.pop(key, [])
        if keep_last_attempts:
            if kept := [owed for owed in parked if owed.row["attempts"] >= MAX_ATTEMPTS]:
                self.owed[key] = kept
            parked = [owed for owed in parked if owed not in kept]

        def release() -> None:
            for row in (owed.row for owed in parked):
                error = row.get("last_error") or _HELD
                # A reconnect-only error has no timer. It stays only on a last attempt, which timers leave to a boot.
                if is_reconnect_only(error) and row["attempts"] < MAX_ATTEMPTS:
                    error = _HELD
                try:
                    release_runtime_claim(row["obligation_id"], error)
                except Exception:
                    logger.warning("obligation %s: held resend not released", row["obligation_id"], exc_info=True)
        try:
            await asyncio.to_thread(release)
        finally:
            for owed in parked:
                owed.settle(False)
        if not self._closed:
            await self.runner._arm_flood_timers_quiet()

    async def _resend(self, owed: Owed, cut_by=None) -> Optional[bool]:
        """True: delivered. False: not, and the ledger knows why. None: the chat cannot go on now; park it.
        ``cut_by`` is the adapter whose teardown ended the send before this one."""
        from gateway.delivery_ledger import MAX_ATTEMPTS, is_flood_error
        row, runner = owed.row, self.runner
        adapter = await resolve_obligation_adapter(runner, row)
        if adapter is None:
            return False
        if adapter is cut_by:
            raise RuntimeError("the adapter is being torn down")
        relay = getattr(adapter, "platform", None) is Platform.RELAY and row["platform"] != "relay"
        send = asyncio.create_task(self._send(adapter, row, relay), name="resend-send")
        # Only the adapter that sends may cut the send: a replaced one's teardown must not.
        if isinstance(tasks := getattr(adapter, "_background_tasks", None), set):
            runner._track_task_in(tasks, send)
        try:
            await asyncio.wait({send}, timeout=LINE_DEADLINE_SECONDS)
        except asyncio.CancelledError:
            await self._cut(send)
            if _succeeded(send):  # the platform answered as the gateway stopped
                await record_delivered(row["obligation_id"])
            raise
        if not send.done():
            await self._cut(send)
            if not _succeeded(send):
                oid, error = row["obligation_id"], str(row.get("last_error") or "")
                if row["attempts"] < MAX_ATTEMPTS or oid in self._refunded:
                    await self._refused(row, "resend timed out")
                    return False if oid in self._refunded else None
                # It may only have waited for the adapter's own send lock, and a spent last attempt is never sent
                # again: refund it, once. A flood row keeps its timer; any other goes at the next reconnect or boot.
                self._refunded.add(oid)
                await runner._release_runtime_claim_quiet(
                    oid, "failed to refund resend %s", error=error if is_flood_error(error) else "send_path_degraded")
                return False
        if send.cancelled():
            row["needs_marker"] = True  # the platform may have accepted the cut one
            return await self._resend(owed, cut_by=adapter)
        if (failure := send.exception()) is not None:
            logger.warning("obligation %s: redelivery send raised: %s", row["obligation_id"], failure)
        result = None if failure else send.result()
        if relay and result is None and not failure:
            return False  # deferred before sending; the claim's attempt was refunded
        if getattr(result, "success", False):
            await record_delivered(row["obligation_id"])
            logger.info("Redelivered recovered final response to %s:%s (obligation %s, attempt %d)",
                        row["platform"], row["chat_id"], row["obligation_id"], row["attempts"])
            return True
        error = str(getattr(result, "error", "") or "send failed")
        if relay_refused_before_sending(adapter, row, result):
            await runner._release_runtime_claim_quiet(
                row["obligation_id"], "failed to refund unsent relay obligation %s", error=error)
        else:
            await self._refused(row, error, error_kind=getattr(result, "error_kind", None),
                                retry_after=getattr(result, "retry_after", None))
        return False

    async def _send(self, adapter, row: dict, relay: bool) -> Any:
        from gateway.delivery_ledger import RECOVERED_MARKER
        marker = row.get("marker", RECOVERED_MARKER) if row.get("needs_marker") else ""
        content, send_file = marker + row["content"], None
        metadata = {"thread_id": row["thread_id"]} if row.get("thread_id") else None
        if item := (row.get("routing_metadata") or {}).get("attachment"):
            from gateway.platforms.base import _media_failure_text
            from gateway.platforms.base_attachment_ledger import attachment_name, attachment_resend
            send_file = await attachment_resend(self.runner, adapter, row, item, marker)
            content = _media_failure_text("file", attachment_name(item))  # said when the file is gone
        if relay:
            send = send_relay_obligation(self.runner, adapter, row, content, metadata, send_file)
        elif send_file is not None:
            send = send_file(metadata)
        else:
            send = adapter.send(chat_id=row["chat_id"], content=content, metadata=metadata)
        if (row.get("session_key") or "").startswith("cron:"):
            send = recording_cron_delivery(send, partial(record_replayed_cron, row))
        return await send

    @staticmethod
    async def _cut(send: asyncio.Task) -> None:
        send.cancel()
        await asyncio.wait({send}, timeout=_UNWIND_SECONDS)

    @staticmethod
    async def _refused(row: dict, error: str, **typed) -> None:
        from gateway.delivery_ledger import mark_failed
        try:
            await asyncio.to_thread(mark_failed, row["obligation_id"], error, **typed)
        except Exception:
            logger.debug("delivery ledger update failed", exc_info=True)


def _succeeded(send: asyncio.Task) -> bool:
    return (send.done() and not send.cancelled() and send.exception() is None
            and bool(getattr(send.result(), "success", False)))
