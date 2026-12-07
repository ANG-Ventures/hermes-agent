"""Cron deliveries to the fleet #alerts / #logs channels write one sent-lines row (t_ad9ae158).

The alerts round's census (hermes-home ``scripts/channel-noise-census.py``) no longer reads the
gateway bot's Discord messages: they mix the operator session's chat, goal status lines and tool
progress with real sender lines. Senders that post as the gateway bot append one row each to the
sent-lines record instead (contract: ``<fleet root>/scripts/lib/channel_sends.py`` ``record()``;
notify.py does so since hermes-skills#763). Cron deliveries never pass through notify.py, so the
scheduler's delivery choke point appends the same row, with producer ``cron:<job name>``.

The record is on-disk bookkeeping only: what is posted does not change. A thread target is not a
channel line (the census reads the channel, not its threads) and is not recorded. No fleet root
holding the library, or any error: nothing is written and the delivery is unaffected.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_LIB_REL = Path("scripts") / "lib" / "channel_sends.py"


def _fleet_root(home: Path) -> Optional[Path]:
    for cand in (home, *home.parents):
        if (cand / _LIB_REL).is_file():
            return cand
    return None


def record(job: dict, *, platform: str, chat_id, thread_id, text: str, delivered: bool,
           message_id, success: bool, get_home: Callable[[], Path]) -> None:
    """Append one row for a Discord channel delivery; the library ignores any channel but #alerts/#logs.
    Never raises."""
    try:
        if str(platform).lower() != "discord" or thread_id:
            return
        root = _fleet_root(Path(get_home()))
        if root is None:
            return
        spec = importlib.util.spec_from_file_location("_fleet_channel_sends", root / _LIB_REL)
        if spec is None or spec.loader is None:
            return
        lib = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lib)
        name = str(job.get("name") or job.get("id") or "unknown")
        lib.record(root, str(chat_id), "cron:" + name, "info" if success else "error", text,
                   bool(delivered), str(message_id) if message_id else None)
    except Exception as e:  # noqa: BLE001 -- the record never costs a delivery
        logger.warning("Job '%s': channel-sends record failed (delivery unaffected): %r", job.get("id"), e)
