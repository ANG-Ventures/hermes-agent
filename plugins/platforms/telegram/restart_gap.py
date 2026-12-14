"""Cross-restart Telegram update-id gap check (t_93be0363).

The in-process intake sentinel (``TelegramAdapter._observe_intake_update``) resets on every polling
session, so it cannot see ids lost across a gateway restart. Here the last update_id observed per bot
is persisted to ``<hermes home>/telegram_last_update_<bot id>.json`` (atomic write), and the FIRST
update a process sees for that bot is compared against it. If it is more than last + 1, the gap is
written as one WARNING line to the agent log and filed as one agent-inbox item. No Discord post, no
#alerts page. A missing or unreadable state file, or one older than a week (Telegram may restart the id sequence
then), is no baseline: nothing is recorded.

Measured before this (t_b413fe97): every gap in 79 days spanned a cold boot that dropped pending
updates (``drop_pending_on_cold_boot``, off since hermes-agent#962). If this ever records a real gap,
the journal design in t_b413fe97-design.md is the next step.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from pathlib import Path
from typing import Dict, Optional, Set

from utils import atomic_json_write

logger = logging.getLogger(__name__)

INBOX_PRODUCER = "gateway-telegram-restart-gap"
# Bot API getUpdates: with no updates for at least a week, the next update_id is chosen randomly.
SEQUENCE_RESET_SECONDS = 7 * 24 * 60 * 60


def state_path(home: Path, bot_id) -> Path:
    return Path(home) / f"telegram_last_update_{bot_id}.json"


def load_baseline(path: Path) -> Optional[dict]:
    """``{"update_id": int, "at": float|None}`` from disk, or None when missing or corrupt."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("[Telegram] restart gap check: unreadable state %s, no baseline", path)
        return None
    uid = payload.get("update_id") if isinstance(payload, dict) else None
    if not isinstance(uid, int) or isinstance(uid, bool):
        logger.warning("[Telegram] restart gap check: malformed state %s, no baseline", path)
        return None
    at = payload.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        logger.warning("[Telegram] restart gap check: state %s has no valid time, no baseline", path)
        return None
    if time.time() - at > SEQUENCE_RESET_SECONDS:
        # After a week with no updates Telegram may pick the next id at random, up or down:
        # ids on either side of that are not comparable.
        logger.info("[Telegram] restart gap check: state %s is older than a week, no baseline", path)
        return None
    return {"update_id": uid, "at": float(at)}


def _iso(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else "unknown"


def gap_text(bot_id, missing: int, last: int, first: int, last_at: Optional[float], started_at: float) -> str:
    # The fault key is already a stamp token (agent_inbox.stamp_key returns it unchanged).
    return (f"gateway: Telegram bot {bot_id} missed {missing} update(s) across a restart "
            f"(last handled {last} at {_iso(last_at)}, first after restart {first}; restart {_iso(started_at)})\n"
            "The ids between were consumed while no gateway held them and are not recoverable. If this is "
            "real loss, the journal design in t_b413fe97-design.md is the next step.\n"
            f"-# fault=telegram-restart-gap-{bot_id}-{first}\n"
            "-# family=gateway:telegram-restart-gap")


def file_inbox_item(text: str, home: Path) -> Optional[str]:
    """One agent-inbox item (the dead_home_wake pattern). None when no inbox library is reachable."""
    from cron.fork_ext.alerts_audience_gate import _load_lib
    from gateway.delivery_ledger import _inbox_root

    # The home itself or the root above profiles/<name>, never another ancestor.
    root = _inbox_root(Path(home))
    lib = _load_lib(root) if root is not None else None
    if lib is None:
        logger.warning("[Telegram] restart gap: no agent inbox library; item not filed")
        return None
    item = lib.Inbox(lib.inbox_dir(root)).record(INBOX_PRODUCER, "warn", text)
    return item.get("id")


class RestartGapCheck:
    """Per-adapter state. ``observe`` is called for every update at the ingest boundary."""

    def __init__(self, home: Path, *, started_at: Optional[float] = None, file_item=None):
        self.home = Path(home)
        self.started_at = time.time() if started_at is None else started_at
        self._file_item = file_item or (lambda text: file_inbox_item(text, self.home))
        self._checked: Set[str] = set()
        self._last: Dict[str, int] = {}
        self._dirty: Set[str] = set()
        self._flush: Optional[asyncio.Task] = None
        self._inbox_task: Optional[asyncio.Task] = None
        self.records = 0

    def observe(self, bot_id, update_id: int) -> bool:
        """Check the first update of this process per bot, then persist the highest id seen.
        True when a gap was recorded. Never raises."""
        try:
            return self._observe(str(bot_id), int(update_id))
        except Exception:
            logger.warning("[Telegram] restart gap check failed", exc_info=True)
            return False

    def _observe(self, bot: str, update_id: int) -> bool:
        recorded = False
        if bot not in self._checked:
            self._checked.add(bot)
            base = load_baseline(state_path(self.home, bot))
            if base is not None and update_id > base["update_id"] + 1:
                recorded = self._record(bot, base, update_id)
        # Seeded by this process's own first id, not the file: after Telegram restarts its id
        # sequence (a week of silence) the stale high baseline is overwritten, not kept forever.
        last = self._last.get(bot)
        if last is None or update_id > last:
            self._last[bot] = update_id
            self._schedule_persist(bot)
        return recorded

    def _record(self, bot: str, base: dict, first: int) -> bool:
        last = base["update_id"]
        missing = first - last - 1
        logger.warning(
            "[Telegram] restart gap: bot %s missed %d update(s) across a restart "
            "(last handled %d at %s, first after restart %d, restart %s)",
            bot, missing, last, _iso(base["at"]), first, _iso(self.started_at))
        self.records += 1
        text = gap_text(bot, missing, last, first, base["at"], self.started_at)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._file(bot, text)
        else:
            # The inbox write takes a file lock: keep it off the event loop.
            self._inbox_task = loop.create_task(asyncio.to_thread(self._file, bot, text),
                                                name="telegram-restart-gap-inbox")
        return True

    def _file(self, bot: str, text: str) -> None:
        try:
            item = self._file_item(text)
            logger.warning("[Telegram] restart gap: agent inbox item %s for bot %s", item, bot)
        except Exception:
            logger.warning("[Telegram] restart gap: agent inbox item not filed", exc_info=True)

    def _schedule_persist(self, bot: str) -> None:
        self._dirty.add(bot)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._write_dirty()
            return
        if self._flush is None or self._flush.done():
            # One writer coalesces bursts; the fsync stays off the event loop.
            self._flush = loop.create_task(self._flush_dirty(), name="telegram-last-update")

    async def _flush_dirty(self) -> None:
        while self._dirty:
            bot = self._dirty.pop()
            await asyncio.to_thread(self._write, bot, self._last[bot])

    def _write_dirty(self) -> None:
        while self._dirty:
            bot = self._dirty.pop()
            self._write(bot, self._last[bot])

    def _write(self, bot: str, update_id: int) -> None:
        path = state_path(self.home, bot)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json_write(path, {"update_id": update_id, "at": time.time()}, indent=None)
        except Exception:
            logger.warning("[Telegram] restart gap: failed to persist %s", path, exc_info=True)

