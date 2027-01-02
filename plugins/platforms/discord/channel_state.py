"""What Discord said about a channel or thread, kept across restarts: which are deleted, and each chat's type.

Snowflakes are never reused, so a 404 10003 id is dead for good, and a thread stays a thread.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Optional

from gateway.platforms.helpers import CoalescingJsonWriter
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


class _ChannelFacts:
    """A persisted bounded ``channel id -> fact`` map (JSON object, newest last). Loop-safe: writes go to a thread."""

    _MAX_TRACKED = 2000
    _PERSIST_INTERVAL_S = 2.0
    _FILENAME: str

    def __init__(self, persist_interval_s: float = _PERSIST_INTERVAL_S):
        # Read here, in the owning profile's scope; the writer thread has none.
        self._path = get_hermes_home() / "gateway" / self._FILENAME
        self._lock = threading.Lock()
        self._facts: dict[str, Any] = self._load()
        self._writer = CoalescingJsonWriter(
            lambda: self._path, self._snapshot, min_interval_s=persist_interval_s,
            name=f"{self._FILENAME.removesuffix('.json')}-writer", indent=None)

    def _load(self) -> dict[str, Any]:
        try:
            return self._parse(json.loads(self._path.read_text(encoding="utf-8-sig")))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.debug("[Discord] Failed to load %s", self._FILENAME, exc_info=True)
            return {}

    def _parse(self, data: Any) -> dict[str, Any]:
        raise NotImplementedError

    def _snapshot(self) -> Any:
        """JSON payload for the writer thread (called off-loop)."""
        with self._lock:
            return dict(self._facts)

    def flush(self) -> None:
        """Synchronous durable write. Blocking: coroutines use ``asyncio.to_thread``."""
        try:
            self._writer.flush()
        except Exception:
            logger.debug("[Discord] Failed to save %s", self._FILENAME, exc_info=True)

    def _record(self, channel_id: Any, fact: Any) -> bool:
        """Keep *fact*; ``True`` when it is news."""
        key = str(channel_id or "").strip()
        if not key:
            return False
        with self._lock:
            if key in self._facts and self._facts[key] == fact:
                return False
            self._facts[key] = fact
            if len(self._facts) > self._MAX_TRACKED:
                self._facts = dict(list(self._facts.items())[-self._MAX_TRACKED:])
        self._writer.schedule()
        return True


class DeadChannels(_ChannelFacts):
    """Negative cache of channel/thread ids that 404'd 10003 (the file is a JSON list).

    A deleted thread stays referenced by session origins, kanban notify subscriptions and cron deliver
    targets. Without this every boot's session-key migration re-fetched it (``get_chat_info``) and every
    notifier retry re-fetched it (``send``), each logging an ERROR + traceback (t_ff4197d3: 448 hits in a
    day for one deleted thread)."""

    _FILENAME = "discord_dead_channels.json"

    def _parse(self, data: Any) -> dict[str, Any]:
        return {str(cid): None for cid in data if str(cid).strip()} if isinstance(data, list) else {}

    def _snapshot(self) -> list[str]:
        return list(super()._snapshot())

    def mark(self, channel_id: Any) -> bool:
        """Record *channel_id* as dead; ``True`` if newly added."""
        return self._record(channel_id, None)

    def __contains__(self, channel_id: Any) -> bool:
        with self._lock:
            return str(channel_id or "").strip() in self._facts


class ChatTypes(_ChannelFacts):
    """Each chat's session type (``dm``, ``group``, ``thread``) as read from its Discord object, so a boot
    looks up only the chats it has not seen."""

    _FILENAME = "discord_chat_types.json"

    def _parse(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        return {cid: kind for cid, kind in data.items() if kind in ("dm", "group", "thread")}

    def record(self, channel_id: Any, kind: str) -> None:
        self._record(channel_id, kind)

    def get(self, channel_id: Any) -> Optional[str]:
        with self._lock:
            return self._facts.get(str(channel_id))
