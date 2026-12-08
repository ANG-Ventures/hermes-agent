"""Replay identity of a row whose keys were masked when it was saved (t_1481197e).

Restart reconciliation matches a replayed host message with its stored row by the message's replay identity
(role, content, tool_call_id, tool_calls). A row saved with keys masked no longer holds the raw text, so at write time
the store keeps a digest of the RAW identity in ``messages.replay_digest`` and reconcile compares the replayed message
by that digest. Nothing on the replay side is masked: the digest is a sha256 of text it already has, and only messages
whose (content, tool_calls) lengths match a stored digest are hashed at all. Rows without a digest (saved before this
column existed, or with nothing masked) compare raw, as before.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# The identity content of a row (or a replayed message) matched by digest. Never stored; only compared.
REPLAY_DIGEST_MARK = "[LCM replay digest: "


def replay_digest_value(content: str, tool_calls_identity: str) -> str:
    """``<len(content)>.<len(tool_calls)>:<sha256>`` of a raw replay identity's content and tool_calls."""
    content = content or ""
    tool_calls_identity = tool_calls_identity or ""
    h = hashlib.sha256(content.encode("utf-8", "surrogatepass"))
    h.update(b"\x00")
    h.update(tool_calls_identity.encode("utf-8", "surrogatepass"))
    return f"{len(content)}.{len(tool_calls_identity)}:{h.hexdigest()}"


def digest_identity(role: str, digest: str, tool_call_id: str) -> tuple[str, str, str, str]:
    return (role, REPLAY_DIGEST_MARK + digest + "]", tool_call_id, "")


class ReplayDigestIndex:
    """Every stored replay digest, by store_id; refreshed incrementally (store_ids only grow)."""

    def __init__(self) -> None:
        self.by_store_id: dict[int, str] = {}
        self.values: set[str] = set()
        self.lens: set[tuple[int, int]] = set()
        self.last_store_id = 0
        self.loaded = False

    def add(self, rows: Iterable[tuple[int, str]]) -> None:
        for store_id, digest in rows:
            if not digest:
                continue
            self.by_store_id[int(store_id)] = digest
            self.values.add(digest)
            head = digest.split(":", 1)[0]
            try:
                c_len, t_len = head.split(".", 1)
                self.lens.add((int(c_len), int(t_len)))
            except ValueError:
                pass
            self.last_store_id = max(self.last_store_id, int(store_id))

    def refresh(self, store: Any) -> None:
        reader = getattr(store, "replay_digests_after", None)
        if reader is None:
            self.loaded = True
            return
        try:
            self.add(reader(self.last_store_id))
        except Exception:  # closed store or old schema: keep what is known, read again next time
            logger.debug("LCM replay digest read failed", exc_info=True)
            return
        self.loaded = True

    def digest_for_identity(self, content: Any, tool_calls_identity: str) -> str | None:
        """The stored digest a raw identity matches, or None. Hashes only on a length match."""
        if not self.values or not isinstance(content, str):
            return None
        if (len(content), len(tool_calls_identity or "")) not in self.lens:
            return None
        digest = replay_digest_value(content, tool_calls_identity)
        return digest if digest in self.values else None
