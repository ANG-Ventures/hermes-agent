"""The typed commands from a Discord holder that this gateway has begun, on disk.

The holder forgets a command when the gateway acknowledges it, just before it acts. With the link down at that moment
nothing is sent, and the next gateway was given the command again and ran it: a ``/restart`` restarted twice. So what
began is written down here first, whatever the link does, and a command given again after that is not run again. A
gateway killed between the two did not run it, and nothing here can tell: the chat is then told (``inbound_admission``).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gateway.relay")

BEGUN_FILE = "discord_holder_commands.json"
#: As long as the holder keeps what it holds (``fabric.connector.buffer.KEEP_S``).
KEEP_S = 7 * 24 * 3600.0
_lock = threading.Lock()
_begun_here: set[str] = set()  # by this process, which knows how each ended


def _path() -> Path:
    from hermes_constants import get_routing_process_hermes_home

    return Path(get_routing_process_hermes_home()) / BEGUN_FILE


def _key(event: Any) -> Optional[str]:
    return f"{event.source.platform.value}:{event.source.chat_id}:{event.message_id}" if event.message_id else None


def _read(path: Path) -> dict[str, float]:
    from utils.files import read_json_or_empty

    kept = read_json_or_empty(path)
    return {key: at for key, at in kept.items() if isinstance(at, (int, float))}


def note_begun(event: Any) -> None:
    """Blocking. *event* is about to act. On an error it runs all the same, as before there was this file."""
    from utils.files import atomic_json_write

    if (key := _key(event)) is None:
        return
    with _lock:
        _begun_here.add(key)
        now = time.time()
        begun = {one: at for one, at in _read(_path()).items() if at > now - KEEP_S}
        begun[key] = now
        try:
            atomic_json_write(_path(), begun, indent=None, fsync_dir=True)
        except OSError as failed:
            logger.error("relay: not written that command %s began: a gateway that is stopped before the holder "
                         "hears of it runs it again: %s", event.message_id, failed)


def has_begun(event: Any) -> bool:
    """Blocking. Whether this gateway, or the one before it in this home, began *event* already."""
    key = _key(event)
    if key is None or key not in _read(_path()):
        return False
    logger.warning("relay: command %s in chat %s began before the holder heard of it: not run again",
                   event.message_id, event.source.chat_id)
    return True


def begun_here(event: Any) -> bool:
    """Whether this very process began *event*."""
    return _key(event) in _begun_here
