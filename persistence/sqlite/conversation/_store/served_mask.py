"""Masking of served secrets in the assistant rows a transcript write stores (``agent/secret_served.py``)."""

from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages_sql import logger

_SERVED_MASK_FAULTS = [0]  # t_6561e4ed: served-value masking faults (row written unmasked)
_READ = threading.local()


def _values(served, holder: StoreHolder, session_id: str) -> tuple:
    return served.stored_reply_values(session_id, os.path.dirname(os.path.abspath(str(holder.db_path))))


@contextmanager
def served_values_read(holder: StoreHolder, session_id: Optional[str]) -> Iterator[None]:
    """Read *session_id*'s served values now; :func:`_mask_served_secrets` uses them in this block. The read takes a
    lock that every log line of the process also takes, and may load a file: inside a write, all other writers wait for
    it too (t_985f22c7). The rows' text exists before the block, so a value served during it cannot come from there.
    A read that fails is not kept: the masking then reads for itself and counts the fault."""
    served = sys.modules.get("agent.secret_served")
    held = None
    if session_id and served is not None:
        try:
            held = (holder, session_id, _values(served, holder, session_id))
        except Exception:  # health: allow BLE001 S110 -- see above
            pass
    before, _READ.held = getattr(_READ, "held", None), held
    try:
        yield
    finally:
        _READ.held = before


def _mask_served_secrets(holder: StoreHolder, session_id: str, msg: dict[str, Any]) -> None:
    """t_6561e4ed: an assistant row never STORES a value scripts/op-cached-read served to its session
    (``agent/secret_served.py``, switch ``security.redact_served_in_replies_and_logs``). Masks content,
    api_content and the string fields of the Responses-API ``codex_message_items`` copy in place, so the
    dict and the row stay identical for the identity/digest checks. What a platform already showed
    is not changed. Never fails a write: any fault leaves the row unmasked and is counted (logged once).
    Read from ``sys.modules``: the store imports nothing from the agent, and a process that never loaded
    the module served nothing."""
    served = sys.modules.get("agent.secret_served")
    if served is None:
        return
    try:
        held = getattr(_READ, "held", None)
        values = held[2] if held and held[0] is holder and held[1] == session_id else _values(served, holder, session_id)
        if not values:
            return
        updates = {}
        for key in ("content", "api_content"):
            value = msg.get(key)
            masked = served.mask_text(value, values)
            if masked is not value:
                updates[key] = masked
        items = msg.get("codex_message_items")
        masked = served.mask_stored_items(items, values)
        if masked is not items:
            updates["codex_message_items"] = masked
    except Exception:  # health: allow BLE001 -- masking never fails a transcript write
        _SERVED_MASK_FAULTS[0] += 1
        if _SERVED_MASK_FAULTS[0] == 1:
            logger.warning("secret-served: masking an assistant row failed; written unmasked "
                           "(further faults counted silently)")
        return
    msg.update(updates)
