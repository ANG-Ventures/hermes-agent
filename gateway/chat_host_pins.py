"""Host pins keyed by destination chat, beside the chat model pins (FAB-X2, spec v1 5.8).

Same shape as ``gateway/chat_model_pins.py``: keyed by chat, so a session reset or a key migration cannot erase
the owner's choice. NULL is an explicit clear: it is remembered, and it stops a lower level (the profile's pin)
from applying to this chat.
"""
from contextlib import closing
from pathlib import Path
import re
import sqlite3

#: A host id, as the fabric contracts spell it (``fabric/contracts/wire.py``, ``_HOST``).
_HOST = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")


def clean_host(value):
    """*value* when it is a host id, else None."""
    return value if isinstance(value, str) and _HOST.fullmatch(value) else None


class ChatHostPins:
    def __init__(self, sessions_dir: Path):
        self.path = Path(sessions_dir) / "chat-host-pins.sqlite3"

    def get(self, namespace: str, platform: str, chat_id: str):
        """``(present, host)``. ``(True, None)`` is a remembered clear; ``(False, None)`` is never set."""
        if not self.path.exists():
            return False, None
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            row = conn.execute(
                "SELECT host FROM chat_host_pins WHERE namespace=? AND platform=? AND chat_id=?",
                (namespace, platform, str(chat_id)),
            ).fetchone()
        if row is None:
            return False, None
        if row[0] is None:
            return True, None
        host = clean_host(row[0])
        if host is None:
            # Never read as "no pin": that would run a pinned chat on another computer.
            raise ValueError("Invalid persisted chat host pin")
        return True, host

    def set(self, namespace: str, platform: str, chat_id: str, host):
        """Pin the chat to *host*; ``None`` records an explicit clear."""
        clean = clean_host(host)
        if host is not None and clean is None:
            raise ValueError("Chat host pin requires a host name")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS chat_host_pins ("
                "namespace TEXT NOT NULL, platform TEXT NOT NULL, chat_id TEXT NOT NULL, "
                "host TEXT, PRIMARY KEY(namespace, platform, chat_id))"
            )
            conn.execute(
                "INSERT INTO chat_host_pins VALUES (?, ?, ?, ?) ON CONFLICT(namespace, platform, chat_id) "
                "DO UPDATE SET host=excluded.host",
                (namespace, platform, str(chat_id), clean),
            )
