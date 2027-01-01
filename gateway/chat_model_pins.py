"""Credential-free, cross-process model preferences keyed by destination chat.

The only place a chat's /model choice is stored. Separate from transcript routing so
key migrations, resets, and participant isolation cannot erase it. NULL is an explicit
clear tombstone: the copies old routes still carry must never resurrect a cleared pin.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import uuid


class ChatModelPins:
    def __init__(self, sessions_dir: Path):
        self.path = Path(sessions_dir) / "chat-model-pins.sqlite3"

    def get(self, namespace: str, platform: str, chat_id: str):
        if not self.path.exists():
            return False, None
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            row = conn.execute(
                "SELECT identity FROM chat_model_pins WHERE namespace=? AND platform=? AND chat_id=?",
                (namespace, platform, str(chat_id)),
            ).fetchone()
        if row is None:
            return False, None
        if row[0] is None:
            return True, None
        from gateway.session import sanitize_model_override_identity
        identity = sanitize_model_override_identity(json.loads(row[0]))
        if identity is None:
            raise ValueError("Invalid persisted chat model pin")
        return True, identity

    def revision(self, namespace: str, platform: str, chat_id: str) -> str:
        """Names the write that made the present pin, so the same model picked again is told apart; "" when
        there is no pin or an older version wrote it."""
        if not self.path.exists():
            return ""
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            row = conn.execute(
                "SELECT identity FROM chat_model_pins WHERE namespace=? AND platform=? AND chat_id=?",
                (namespace, platform, str(chat_id)),
            ).fetchone()
        return str(json.loads(row[0]).get("revision") or "") if row and row[0] else ""

    def set(self, namespace: str, platform: str, chat_id: str, identity, *, seed=False):
        from gateway.session import sanitize_model_override_identity

        clean = sanitize_model_override_identity(identity)
        if identity is not None and clean is None:
            raise ValueError("Chat model pin requires model and provider")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS chat_model_pins ("
                "namespace TEXT NOT NULL, platform TEXT NOT NULL, chat_id TEXT NOT NULL, "
                "identity TEXT, PRIMARY KEY(namespace, platform, chat_id))"
            )
            sql = (
                "INSERT OR IGNORE INTO chat_model_pins VALUES (?, ?, ?, ?)" if seed else
                "INSERT INTO chat_model_pins VALUES (?, ?, ?, ?) ON CONFLICT(namespace, platform, chat_id) "
                "DO UPDATE SET identity=excluded.identity"
            )
            # In the JSON, not a column: a version without it reads and writes the same table.
            stored = json.dumps({**clean, "revision": uuid.uuid4().hex}) if clean else None
            conn.execute(sql, (namespace, platform, str(chat_id), stored))

    def rename_namespace(self, old: str, new: str) -> None:
        """Move a renamed profile's pins; one already made under the new name stays, and none stays under *old*."""
        if old == new or not self.path.exists():
            return
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute("UPDATE OR IGNORE chat_model_pins SET namespace=? WHERE namespace=?", (new, old))
            conn.execute("DELETE FROM chat_model_pins WHERE namespace=?", (old,))
