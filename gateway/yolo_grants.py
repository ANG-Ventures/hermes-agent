"""The owner's own record of each ``/yolo`` ON: one empty file per ON, named in the routing row that has it.

A row alone cannot say that its ON still holds: the OFF after it may be in a save that failed, in a sessions.json that
was deleted since, or in the newer of two copies. So an ON counts only while its file is there, and every OFF and /new
deletes the file. A delete also works on a full disk and while state.db takes nothing. A row's ON from before these
files names none: it has only the older rules (``_off_in_file``) until the next ``/yolo``.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import secrets
from pathlib import Path
from typing import Optional

logger = logging.getLogger("gateway.session")

_NAME = re.compile(r"[0-9a-f]{16}-[0-9a-f]{16}")


def _chat(session_key: str) -> str:
    return hashlib.sha256(session_key.encode("utf-8", "surrogatepass")).hexdigest()[:16]


class YoloGrants:
    def __init__(self, sessions_dir: Path) -> None:
        self.folder = Path(sessions_dir) / ".yolo"

    def give(self, session_key: str) -> str:
        """Record an ON of *session_key*; returns its name. Raises OSError when it cannot be recorded."""
        name = f"{_chat(session_key)}-{secrets.token_hex(8)}"
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / name).touch(mode=0o600, exist_ok=False)
        return name

    def holds(self, name: object) -> bool:
        """Whether the ON called *name* was not taken back. One that cannot be looked up was."""
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            return False
        try:
            return (self.folder / name).is_file()
        except OSError:
            return False

    def revoke(self, session_key: str, *names: Optional[str], keep: Optional[str] = None) -> bool:
        """Take back every ON of *session_key* but *keep*, and *names* (a route that moved has its under an older key).
        True when that alone switches the chat off: there was one, and none is left."""
        found = {name for name in names if name}
        left = False
        try:
            found.update(path.name for path in self.folder.glob(f"{_chat(session_key)}-*"))
        except OSError:
            left = True
        removed = False
        for name in found - {keep}:
            try:
                with contextlib.suppress(FileNotFoundError):
                    (self.folder / name).unlink()
                    removed = True
            except OSError as exc:
                left = True
                logger.warning("gateway.session: could not take back the /yolo of %s: %s", session_key, exc)
        return removed and not left
