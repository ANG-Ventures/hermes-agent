"""Per-session safeguard-refusal breaker (t_fd224746, Apollo rulings 2026-12-10).

An upstream safeguard refusal bills the whole prompt (~400k cache-write tokens, ~4 USD) and the
refused content stays in the session history, so every later message on that session to the same
provider/model is refused again at full price (12-09: one session, 16 refusals in 53 min).

Key: (session, provider, model). The entry holds a fingerprint of the conversation history the
refused turn was sent with. The gateway does not keep a refused turn, so the breaker cannot tell
whether the history or the new message was refused; it keys on the history and bounds the cost
of a false block instead:

* a refusal with an EMPTY history never counts (the refused content can only be the message);
* it arms after two consecutive refusals carrying DIFFERENT current user messages (an identical
  resend of one refused message does not count twice);
* armed, a call whose history still starts with the refused prefix makes NO upstream call and
  the turn returns :data:`NOTICE` (error code :data:`ERROR_CODE`);
* half-open: 30 min after arming exactly ONE turn is let through (every call of that turn); refused = armed for another
  30 min, a validated answer from the same provider/model = cleared;
* a changed history prefix (/compress, /undo, /new) drops the entry; another provider/model has
  its own key; an entry with no refusal for 6 h is dropped;
* it never switches model or falls back by itself; the user may switch with /model (:data:`NOTICE`).

Kill switch: ``fallback.refusal_breaker: false`` (default on); nothing is recorded or checked.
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
HALF_OPEN_S = 30 * 60
ARM_AFTER = 2
ERROR_CODE = "refusal_breaker_open"

NOTICE = (
    "⚠️ This model refused this conversation twice, so your new message was not sent to it "
    "(no charge). Start /new, run /compress, or switch model with /model."
)

_FP_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name")


@dataclass
class _Entry:
    count: int
    prefix_len: int
    digest: str
    last_msg: str
    last_at: float
    armed_at: Optional[float] = None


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
        view = {k: msg.get(k) for k in _FP_FIELDS if msg.get(k) is not None} if isinstance(msg, dict) else msg
        h.update(json.dumps(view, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8"))
        h.update(b"\x1e")
    return h.hexdigest()


def _current_user_message(messages: Optional[Sequence[Any]], history_len: int) -> str:
    """Fingerprint of the last user message the turn added after the history."""
    for msg in reversed(list(messages or [])[history_len:]):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return _digest([msg], 1)
    return ""


_TEXT_PART_TYPES = ("text", "input_text")


def _resend_identity(messages: Optional[Sequence[Any]], history_len: int, user_text: Any) -> str:
    """Clean submitted text plus a digest of the current user message's non-text parts (image,
    file) on the wire, when it has any; with none it is the clean-text digest alone."""
    parts: list = []
    for msg in reversed(list(messages or [])[history_len:]):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, list):
                parts = [p for p in content
                         if not (isinstance(p, dict) and p.get("type") in _TEXT_PART_TYPES)]
            break
    text = {"role": "user", "content": user_text}
    if not parts:
        return _digest([text], 1)
    return _digest([text, {"role": "user", "content": parts}], 2)


def _key(session_id: Any, provider: Any, model: Any) -> Optional[Tuple[str, str, str]]:
    if not session_id:
        return None
    return (str(session_id), str(provider or ""), str(model or ""))


def _starts_with(entry: _Entry, history: Sequence[Any]) -> bool:
    return len(history) >= entry.prefix_len and _digest(history, entry.prefix_len) == entry.digest


def record_refusal(
    session_id: Any, provider: Any, model: Any, history: Optional[Sequence[Any]],
    messages: Optional[Sequence[Any]] = None, user_text: Any = None,
) -> None:
    """Count a ``safeguard_refusal`` for this key (``messages``: the request that was refused).

    ``user_text``: the clean submitted message (the gateway's persist override). When given it is
    the resend identity, so per-turn wire prefixes (Discord message id, send timestamp) do not make
    an identical resend look like a different message."""
    key = _key(session_id, provider, model)
    history = list(history or [])
    if key is None or not history or not enabled():
        return
    if user_text is not None:
        msg = _resend_identity(messages, len(history), user_text)
    else:
        msg = _current_user_message(messages, len(history))
    now = _clock()
    with _lock:
        prev = _entries.get(key)
        if prev is None or now - prev.last_at >= EXPIRY_S or not _starts_with(prev, history):
            _entries[key] = _Entry(1, len(history), _digest(history, len(history)), msg, now)
            return
        prev.last_at = now
        if prev.armed_at is not None:  # the half-open call (or a concurrent one) was refused
            prev.armed_at = now
            return
        if msg == prev.last_msg:  # identical resend of the refused message: not a second count
            return
        prev.count += 1
        prev.prefix_len, prev.digest, prev.last_msg = len(history), _digest(history, len(history)), msg
        if prev.count >= ARM_AFTER:
            prev.armed_at = now


OPEN, PASS, BLOCK = "open", "pass", "block"


def check(session_id: Any, provider: Any, model: Any, history: Optional[Sequence[Any]]) -> str:
    """``BLOCK`` when this call must not go upstream; ``PASS`` when it is the one half-open call
    let through (the caller lets the rest of that TURN through too); else ``OPEN``. Drops an
    entry whose prefix changed or that saw no refusal for 6 h."""
    if not _entries:
        return OPEN
    key = _key(session_id, provider, model)
    if key is None or not enabled():
        return OPEN
    now = _clock()
    with _lock:
        entry = _entries.get(key)
        if entry is None:
            return OPEN
        if now - entry.last_at >= EXPIRY_S or not _starts_with(entry, list(history or [])):
            del _entries[key]
            return OPEN
        if entry.armed_at is None:
            return OPEN
        if now - entry.armed_at >= HALF_OPEN_S:
            entry.armed_at = now  # this turn is the one let through; the next waits 30 min more
            return PASS
        return BLOCK


def blocked(session_id: Any, provider: Any, model: Any, history: Optional[Sequence[Any]]) -> bool:
    """True when this call must not go upstream (:func:`check` is ``BLOCK``)."""
    return check(session_id, provider, model, history) == BLOCK


def note_upstream_answer(session_id: Any, provider: Any, model: Any) -> None:
    """A validated answer from this provider/model: its refusals are no longer consecutive."""
    if not _entries:
        return
    key = _key(session_id, provider, model)
    if key is None:
        return
    with _lock:
        _entries.pop(key, None)


def reset() -> None:
    """Test seam: forget all state."""
    with _lock:
        _entries.clear()
