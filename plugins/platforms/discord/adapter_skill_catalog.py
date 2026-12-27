"""The ``/skill`` catalog of the Discord adapter: scanned in the background, one scan at a time."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from agent.daemon_pool import DaemonThreadPoolExecutor

logger = logging.getLogger(__name__)

# One worker for the whole process. A running scan cannot be cancelled, so the scan of a dropped adapter runs on;
# the next one queues behind it instead of competing with it, and a queued scan that is cancelled never starts.
_SCAN_LANE = DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="discord-skill-scan")


class DiscordSkillCatalogMixin:
    name: str
    _disconnecting: bool
    _skill_entries: list[tuple[str, str, str]]
    _skill_lookup: dict[str, tuple[str, str]]
    _skill_group_hidden_count: int
    # True from the registration of ``/skill`` until its first scan ends.
    _skill_catalog_loading: bool = False
    _skill_catalog_task: Optional[asyncio.Task] = None

    def _start_skill_catalog_scan(self) -> None:
        """First fill of the catalog, called on ready. Discord can send ready again; that starts no second scan."""
        running = self._skill_catalog_task is not None and not self._skill_catalog_task.done()
        if self._skill_catalog_loading and not running and not self._disconnecting:
            self._skill_catalog_task = asyncio.create_task(self.refresh_skill_group())

    def _refresh_skill_catalog_state(self) -> None:
        """Re-scan disk and repopulate ``self._skill_entries``/``_skill_lookup`` in place.
        No Discord API calls: autocomplete and handler read these attributes directly."""
        from hermes_cli.commands_platforms import discord_skill_commands_by_category
        reserved = getattr(self, "_skill_group_reserved_names", set())
        categories, uncategorized, hidden = discord_skill_commands_by_category(
            reserved_names=set(reserved),
        )
        entries: list[tuple[str, str, str]] = list(uncategorized)
        for cat_skills in categories.values():
            entries.extend(cat_skills)
        # Stable alphabetical order so autocomplete is predictable across restarts.
        entries.sort(key=lambda t: t[0])
        self._skill_entries = entries
        self._skill_lookup = {n: (d, k) for n, d, k in entries}
        self._skill_group_hidden_count = hidden

    async def refresh_skill_group(self) -> tuple[int, int]:
        """Rescan skills and refresh live ``/skill`` autocomplete; returns ``(new_count, hidden_count)``.
        Called on ready and after ``reload_skills``; no ``tree.sync()`` since autocomplete options are dynamic."""
        try:
            await asyncio.wrap_future(_SCAN_LANE.submit(self._refresh_skill_catalog_state))
        except Exception as exc:
            self._skill_catalog_loading = False
            logger.warning("[%s] Failed to refresh /skill autocomplete: %s", self.name, exc, exc_info=True)
            return (len(getattr(self, "_skill_entries", [])), 0)
        self._skill_catalog_loading = False
        logger.info(
            "[%s] Refreshed /skill autocomplete: %d skill(s) available (%d filtered)", self.name,
            len(self._skill_entries), self._skill_group_hidden_count,
        )
        return (len(self._skill_entries), self._skill_group_hidden_count)
