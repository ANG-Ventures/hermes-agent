"""Cron deliveries to the fleet #alerts / #logs channels write one sent-lines row (t_ad9ae158).

The alerts round's census (hermes-home ``scripts/channel-noise-census.py``) no longer reads the
gateway bot's Discord messages: they mix the operator session's chat, goal status lines and tool
progress with real sender lines. Senders that post as the gateway bot append one row each to the
sent-lines record instead (contract: ``<fleet root>/scripts/lib/channel_sends.py`` ``record()``;
notify.py does so since hermes-skills#763). Cron deliveries never pass through notify.py, so the
scheduler's delivery choke point appends the same row, with producer ``cron:<job name>``.

The record is on-disk bookkeeping only: what is posted does not change. Only an #alerts / #logs
channel target is recorded, and that is decided before any library is loaded; a thread target is
not a channel line. The library is loaded only from the Hermes home itself or, for a profile home
(``<root>/profiles/<name>``), from that root: never from an arbitrary ancestor directory. No library
there, or any error: nothing is written and the delivery is unaffected.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_LIB_REL = Path("scripts") / "lib" / "channel_sends.py"
# The two fleet channels the census reads (hermes-home scripts/lib/channel_sends.py CHANNELS).
CHANNELS = {"1480528231286181948", "1480525090331561984"}  # #alerts, #logs
DISCORD_SPLIT = 2000  # the Discord plugin's max_message_length (standalone chunking)


def _fleet_root(home: Path) -> Optional[Path]:
    """The home itself, or the root a profile home lives under. Nothing further up is trusted."""
    cands = [home]
    if home.parent.name == "profiles":
        cands.append(home.parent.parent)
    for cand in cands:
        if (cand / _LIB_REL).is_file():
            return cand
    return None


def live_posted_text(adapter, text: str) -> str:
    """The text the live Discord adapter posts for ``text``: its ``send()`` formats, splits at its
    message limit and caps the chunk count (eliding the middle). Chunks joined by newlines."""
    try:
        chunks = adapter.truncate_message(adapter.format_message(text), adapter.MAX_MESSAGE_LENGTH)
        cap = getattr(adapter, "_cap_split_chunks", None)
        return "\n".join(cap(chunks) if cap else chunks)
    except Exception:  # noqa: BLE001 -- a stub/foreign adapter: fall back to the text handed to it
        return text


def standalone_posted_text(text: str) -> str:
    """The text the standalone Discord sender posts: split at 2000, unformatted, uncapped."""
    from gateway.platforms.base import BasePlatformAdapter
    return "\n".join(BasePlatformAdapter.truncate_message(text, DISCORD_SPLIT))


def record(job: dict, *, name: str, platform: str, chat_id, thread_id, text: str, delivered: bool,
           message_id, success: bool, home: Path) -> None:
    """Append one row for an #alerts/#logs channel delivery. Never raises. ``name`` is the job's
    redacted display name (``_cron_display_name``), so the producer carries no raw job name."""
    try:
        if str(platform).lower() != "discord" or thread_id or str(chat_id) not in CHANNELS:
            return
        root = _fleet_root(Path(home))
        if root is None:
            return
        spec = importlib.util.spec_from_file_location("_fleet_channel_sends", root / _LIB_REL)
        lib = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lib)
        lib.record(root, str(chat_id), "cron:" + str(name or "unknown"), "info" if success else "error", text,
                   bool(delivered), str(message_id) if message_id else None)
    except Exception as e:  # noqa: BLE001 -- the record never costs a delivery
        logger.warning("Job '%s': channel-sends record failed (delivery unaffected): %r", job.get("id"), e)
