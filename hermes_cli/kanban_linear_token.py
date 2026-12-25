"""The Linear client-credentials token, cached per board owner (W6 F3)."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Callable, Optional

TOKEN_EARLY = 300.0   # a cached token is used until this many seconds before it expires


class CachedToken:
    """The client-credentials token, minted once per expiry, not once per verb (W6 F3). Kept in the board owner's
    home (``kanban_home()/cache/linear-token/<sha256 of client id + NUL + client secret>.json``, file mode 0600,
    written whole by rename; the secret itself is never written, and a caller holding another secret for the same id
    misses the cache and mints, so a wrong secret fails authentication on its own) and reused until
    :data:`TOKEN_EARLY` seconds before its expiry. A mint without an expiry is not kept.
    :meth:`invalidate` drops it after an auth failure. The token is never logged or printed."""

    def __init__(self, client_id: str, client_secret: str, mint: Callable[[], tuple],
                 now: Callable[[], float] = time.time) -> None:
        self.key = hashlib.sha256(f"{client_id}\0{client_secret}".encode("utf-8")).hexdigest()
        self.mint, self.now = mint, now

    def path(self):
        from hermes_cli.kanban_db import kanban_home
        return kanban_home() / "cache" / "linear-token" / f"{self.key[:32]}.json"

    def _cached(self) -> Optional[str]:
        try:
            path = self.path()
            if path.stat().st_mode & 0o077:
                return None   # readable by others: not trusted, replaced by the next mint
            rec = json.loads(path.read_text(encoding="utf-8-sig"))
            if (rec.get("key") == self.key and isinstance(rec.get("token"), str) and rec["token"]
                    and float(rec["expires_at"]) - TOKEN_EARLY > self.now()):
                return rec["token"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return None

    def __call__(self) -> str:
        token = self._cached()
        if token is not None:
            return token
        token, expires_in = self.mint()
        if expires_in:
            try:
                self._write({"key": self.key, "token": token, "expires_at": self.now() + float(expires_in)})
            except OSError:
                pass   # not cached: the next verb mints again
        return token

    def _write(self, rec: dict) -> None:
        import os
        path = self.path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def invalidate(self, token: Optional[str]) -> None:
        """Drop the cached token when it is ``token`` (the one Linear refused); a newer one another process wrote
        stays."""
        if token is not None and self._cached() == token:
            try:
                self.path().unlink()
            except OSError:
                pass
