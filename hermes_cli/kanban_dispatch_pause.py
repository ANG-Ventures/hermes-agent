"""Dispatcher-only pause: no NEW kanban card is placed while ``<kanban_home()>/state/kanban-dispatch-pause.json`` exists.

``hermes kanban dispatch-pause --reason R [--by WHO]`` writes the marker; ``hermes kanban dispatch-resume`` removes
it. The gateway dispatcher reads it every tick through ``gateway.kanban_watchers_common._kanban_dispatch_allowed``
(the same per-tick gate as the fleet ESTOP), so a pause or a resume applies on the next tick with no restart.

Narrower than ``hermes pause`` (agent/estop.py), on purpose (t_86945556): running workers are left alone, and cron
ticks and new gateway turns are untouched, so a containment pause never stops the watches that produce the signal.
Narrower than ``fleet-work pause <host> --lanes kanban`` too: that is per host and the allocator re-places an
unpinned card elsewhere; this holds the whole board.

The marker body is JSON ``{"by", "reason", "engaged_at"}`` (epoch seconds). A corrupt or empty marker still pauses
(fail safe, e.g. ``touch``); its age then comes from the file mtime. A marker older than ``STALE_AFTER_S`` pages
#alerts ONCE per engagement (a forgotten pause), latched in ``kanban-dispatch-pause.paged``. The page is sent from a
daemon thread, never on the caller's thread: ``check()`` runs on the gateway event loop, so it must cost a stat. A
failed send is retried at most once per ``PAGE_RETRY_S``.

Path root is ``kanban_home()`` (the fleet root, never a profile home), the same root the board lives under.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

MARKER_NAME = "kanban-dispatch-pause.json"
LATCH_NAME = "kanban-dispatch-pause.paged"
STALE_AFTER_S = 24 * 3600
PAGE_RETRY_S = 600
RESUME_CMD = "hermes kanban dispatch-resume"

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_logged_key: Optional[str] = None
_page_inflight = False
_page_last: Optional[tuple] = None          # (engagement key, check time) of the last send started
_page_thread: Optional[threading.Thread] = None


def marker_path() -> Path:
    from hermes_cli import kanban_db as _kb
    return _kb.kanban_home() / "state" / MARKER_NAME


def _latch_path() -> Path:
    return marker_path().with_name(LATCH_NAME)


def is_paused() -> bool:
    """True when the marker exists; fail SAFE (True) on a stat error."""
    try:
        os.stat(marker_path())   # not Path.exists(): from 3.14 it swallows the error and reads as absent
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def get_state() -> Optional[dict]:
    """``{"by", "reason", "engaged_at", "unreadable"}`` or None when not paused. A corrupt body reports by/reason
    None, the file mtime as engaged_at and unreadable True."""
    path = marker_path()
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return {"by": None, "reason": None, "engaged_at": None, "unreadable": True}
    state = {"by": None, "reason": None, "engaged_at": st.st_mtime, "unreadable": True}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return state
    if isinstance(raw, dict):
        state["unreadable"] = False
        state["by"] = raw.get("by") or None
        state["reason"] = raw.get("reason") or None
        at = raw.get("engaged_at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            state["engaged_at"] = float(at)
    return state


def engage(reason: str, by: str, now: Optional[float] = None) -> Path:
    """Write the marker (tmp + rename). Re-engaging replaces who/why/when."""
    path = marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"by": by, "reason": reason, "engaged_at": time.time() if now is None else float(now)}
    tmp = path.with_name(f".{MARKER_NAME}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def disengage() -> bool:
    """Remove the marker (and its page latch). True when a marker was removed."""
    try:
        marker_path().unlink()
        lifted = True
    except FileNotFoundError:
        lifted = False
    try:
        _latch_path().unlink()
    except OSError:
        pass
    return lifted


def _age_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    return f"{seconds // 60}m"


def status_line(now: Optional[float] = None) -> Optional[str]:
    """One-line banner for status output, or None when not paused."""
    state = get_state()
    if state is None:
        return None
    t = time.time() if now is None else float(now)
    at = state.get("engaged_at")
    age = f" {_age_text(t - at)} ago" if isinstance(at, float) else ""
    tail = (f": no new card is placed; running workers, cron and gateway turns continue. "
            f"`{RESUME_CMD}` to lift")
    if state.get("unreadable"):
        return f"⏸️  KANBAN DISPATCH PAUSED{age} (marker unreadable: {marker_path()}; it still holds){tail}"
    by = state.get("by") or "?"
    reason = state.get("reason") or "no reason recorded"
    return f"⏸️  KANBAN DISPATCH PAUSED by {by}{age} ({reason}){tail}"


def _page(body: str) -> bool:
    from hermes_cli import kanban_pause_hold as _kph
    send = _kph._pager()
    if send is None:
        return False
    return bool(send(body))


def _send_stale_page(body: str, latch: Path, key: str) -> None:
    """Thread body: send, latch only on success, always clear the in-flight flag."""
    global _page_inflight
    try:
        if _page(body):
            latch.write_text(key + "\n", encoding="utf-8")
    except Exception:
        _log.warning("kanban dispatch-pause: stale page failed", exc_info=True)
    finally:
        with _lock:
            _page_inflight = False


def _note_stale(state: dict, now: float) -> None:
    """ONE #alerts page per engagement once the marker is older than STALE_AFTER_S; latched after the send.

    Never blocks: the send runs on a daemon thread (one at a time), and a failed send is retried at most once per
    PAGE_RETRY_S for the same engagement."""
    global _page_inflight, _page_last, _page_thread
    at = state.get("engaged_at")
    if not isinstance(at, float) or now - at < STALE_AFTER_S:
        return
    key = f"{at:.3f}"
    latch = _latch_path()
    try:
        if latch.read_text(encoding="utf-8-sig").strip() == key:
            return
    except OSError:
        pass
    body = (f"⏸️ kanban dispatch has been paused {_age_text(now - at)} (by {state.get('by') or '?'}: "
            f"{state.get('reason') or 'no reason recorded'}). No new card is placed until `{RESUME_CMD}`. "
            f"Marker: {marker_path()}")
    with _lock:
        if _page_inflight:
            return
        if _page_last is not None and _page_last[0] == key and now - _page_last[1] < PAGE_RETRY_S:
            return
        _page_inflight = True
        _page_last = (key, now)
    try:
        thread = threading.Thread(target=_send_stale_page, args=(body, latch, key), daemon=True,
                                  name="kanban-dispatch-pause-page")
        thread.start()
        _page_thread = thread
    except Exception:
        with _lock:
            _page_inflight = False
        _log.warning("kanban dispatch-pause: could not start the stale page thread", exc_info=True)


def check(logger: logging.Logger, now: Optional[float] = None) -> bool:
    """Per-tick gate: True while paused. Logs once per engagement and pages once past STALE_AFTER_S. Never raises:
    a stat error on the marker holds (fail safe), an error after it exists still holds."""
    global _logged_key
    try:
        paused = is_paused()
    except Exception:   # the marker path itself does not resolve: the board read fails the same way; fail open
        _log.warning("kanban dispatch-pause: marker path unresolvable; not holding", exc_info=True)
        return False
    if not paused:
        with _lock:
            _logged_key = None
        return False
    try:
        state = get_state() or {}
        t = time.time() if now is None else float(now)
        key = repr(state.get("engaged_at"))
        with _lock:
            first = _logged_key != key
            _logged_key = key
        if first:
            logger.info("kanban dispatch paused by %s (%s): no new card is placed; `%s` to lift (%s)",
                        state.get("by") or "?", state.get("reason") or "no reason", RESUME_CMD, marker_path())
        _note_stale(state, t)
    except Exception:
        _log.warning("kanban dispatch-pause: state read failed; holding dispatch", exc_info=True)
    return True
