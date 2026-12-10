"""Per-session safeguard-refusal breaker (t_fd224746, Apollo ruling 2026-12-10).

An upstream safeguard refusal bills the whole prompt (~400k cache-write tokens, ~4 USD) and the
refused content stays in the session history, so every later message on that session to the same
provider/model is refused again at full price (12-09: one session, 16 refusals in 53 min).

After the SECOND consecutive ``safeguard_refusal`` on the same (session, provider/model, history
prefix), any further call that would send that history prefix to that provider/model makes NO
upstream call; the turn returns :data:`NOTICE` instead. The breaker:

* clears when the history no longer starts with the refused prefix (/compress, /undo, /new),
* never applies to another provider/model (the key carries both), and an upstream answer on any
  model for the session clears it (the refusals are no longer consecutive),
* expires 6 h after the last refusal,
* never switches model and never falls back (2026-10-02 never-switch-model ruling).

Kill switch: ``fallback.refusal_breaker: false`` (default on) — nothing is recorded or checked.
State is in-process memory only; a restart clears it.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

EXPIRY_S = 6 * 3600
ARM_AFTER = 2

NOTICE = (
    "⚠️ This model refused this conversation twice, so this message was not sent to it again "
    "(no charge). Start /new, run /compress, or switch model with /model."
)

_FP_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name")


@dataclass
class _Entry:
    count: int
    prefix_len: int
    digest: str
    last_at: float


_lock = threading.Lock()
_entries: Dict[Tuple[str, str, str], _Entry] = {}
_clock: Callable[[], float] = time.monotonic


def enabled() -> bool:
    """``fallback.refusal_breaker`` (default true)."""
    try:
        from hermes_cli.config import read_raw_config

        cfg = read_raw_config() or {}
        fb = cfg.get("fallback") if isinstance(cfg, dict) else None
        if isinstance(fb, dict) and "refusal_breaker" in fb:
            return bool(fb.get("refusal_breaker"))
    except Exception:  # noqa: BLE001 - config failure keeps the default
        pass
    return True


def _digest(history: Sequence[Any], n: int) -> str:
    h = hashlib.sha256()
    for msg in list(history)[:n]:
        if isinstance(msg, dict):
            view = {k: msg.get(k) for k in _FP_FIELDS if msg.get(k) is not None}
        else:
            view = {"raw": msg}
        h.update(json.dumps(view, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8"))
        h.update(b"\x1e")
    return h.hexdigest()


def _key(session_id: Any, provider: Any, model: Any) -> Optional[Tuple[str, str, str]]:
    if not session_id:
        return None
    return (str(session_id), str(provider or ""), str(model or ""))


def _starts_with(entry: _Entry, history: Sequence[Any]) -> bool:
    return len(history) >= entry.prefix_len and _digest(history, entry.prefix_len) == entry.digest


def record_refusal(session_id: Any, provider: Any, model: Any, history: Optional[Sequence[Any]]) -> int:
    """Count a ``safeguard_refusal`` for this key; returns the consecutive count (0 = off/no key)."""
    key = _key(session_id, provider, model)
    if key is None or not enabled():
        return 0
    history = list(history or [])
    now = _clock()
    with _lock:
        prev = _entries.get(key)
        count = 1
        if prev is not None and now - prev.last_at < EXPIRY_S and _starts_with(prev, history):
            count = prev.count + 1
        _entries[key] = _Entry(count, len(history), _digest(history, len(history)), now)
        return count


def blocked(session_id: Any, provider: Any, model: Any, history: Optional[Sequence[Any]]) -> bool:
    """True when this call must not go upstream. Drops an entry whose prefix changed or expired."""
    if not _entries:
        return False
    key = _key(session_id, provider, model)
    if key is None:
        return False
    with _lock:
        entry = _entries.get(key)
        if entry is None:
            return False
        if _clock() - entry.last_at >= EXPIRY_S or not _starts_with(entry, list(history or [])):
            del _entries[key]
            return False
        if entry.count < ARM_AFTER:
            return False
    return enabled()


def note_upstream_answer(session_id: Any) -> None:
    """An upstream answer on this session: earlier refusals are no longer consecutive."""
    if not _entries or not session_id:
        return
    sid = str(session_id)
    with _lock:
        for key in [k for k in _entries if k[0] == sid]:
            del _entries[key]


def reset() -> None:
    """Test seam: forget all state."""
    with _lock:
        _entries.clear()
