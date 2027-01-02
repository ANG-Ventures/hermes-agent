"""Dispatcher-only pause: no NEW kanban card is placed while ``<kanban_home()>/state/kanban-dispatch-pause.json`` exists.

``hermes kanban dispatch-pause --reason R [--by WHO]`` writes the marker; ``hermes kanban dispatch-resume`` removes
it. The gateway dispatcher reads it every tick through ``gateway.kanban_watchers_common._kanban_dispatch_allowed``
(the same per-tick gate as the fleet ESTOP), and the standalone one (``kanban daemon --force``) reads the marker, so a
pause or a resume applies on the next tick with no restart.

Narrower than ``hermes pause`` (agent/estop.py), on purpose (t_86945556): running workers are left alone, and cron
ticks and new gateway turns are untouched, so a containment pause never stops the watches that produce the signal.
Narrower than ``fleet-work pause <host> --lanes kanban`` too: that is per host and the allocator re-places an
unpinned card elsewhere; this holds the whole board. Not the legacy ``state/fleet-pause/kinds.json`` reader either (a
kanban kind row, scope one host or ``all``): it is read per placement decision (``placement.choose`` and the local
start check), so the dispatcher tick still runs and each card is refused at placement; this marker skips the tick.

While paused the WHOLE dispatcher tick is skipped, as under the fleet ESTOP: a crashed worker's expired claim is not
reclaimed either, until resume.

The marker body is JSON ``{"by", "reason", "engaged_at"}`` (epoch seconds). A corrupt or empty marker still pauses
(fail safe, e.g. ``touch``); its age then comes from the file mtime. Any directory entry of that name pauses (a
dangling link too), and only a regular file of at most ``READ_CAP`` bytes is read, without blocking (a FIFO is
unreadable, never waited on). A marker older than ``STALE_AFTER_S`` pages
#alerts ONCE per engagement (a forgotten pause), latched in ``kanban-dispatch-pause.paged`` and, for this
process, in memory (so a latch that cannot be written does not re-page). The page is sent from a
daemon thread, never on the caller's thread: ``check()`` runs on the gateway event loop, so it must cost a stat. A
failed send is retried at most once per ``PAGE_RETRY_S``.

Path root is ``kanban_home()`` (the fleet root, never a profile home), the same root the board lives under.
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import threading
import time
from pathlib import Path
from typing import Optional

MARKER_NAME = "kanban-dispatch-pause.json"
LATCH_NAME = "kanban-dispatch-pause.paged"
STALE_AFTER_S = 24 * 3600
PAGE_RETRY_S = 600
RESUME_CMD = "hermes kanban dispatch-resume"
READ_CAP = 64 * 1024
TRUNCATED_MARK = " [truncated]"

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_logged_key: Optional[str] = None
_page_inflight = False
_page_last: Optional[tuple] = None          # (engagement key, check time) of the last send started
_page_thread: Optional[threading.Thread] = None
_paged_key: Optional[str] = None             # engagement key whose page was sent by this process


def marker_path() -> Path:
    from hermes_cli import kanban_db as _kb
    return _kb.kanban_home() / "state" / MARKER_NAME


def _latch_path() -> Path:
    return marker_path().with_name(LATCH_NAME)


def is_paused() -> bool:
    """True when the marker exists; fail SAFE (True) on a stat error."""
    try:
        os.lstat(marker_path())   # not Path.exists() (3.14 swallows errors); lstat: a dangling link still holds
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _read_small(path: Path) -> bytes:
    """The bytes of a REGULAR file of at most READ_CAP bytes, opened without blocking; raises otherwise."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > READ_CAP:
            raise OSError(f"{path}: not a regular file of at most {READ_CAP} bytes")
        chunks, left = [], READ_CAP
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _utf8_ok(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _utf8_safe(text: str) -> str:
    """``text`` with any lone surrogate written as its ``\\udXXX`` escape, so it encodes as UTF-8."""
    return text if _utf8_ok(text) else text.encode("utf-8", "backslashreplace").decode("utf-8")


def get_state() -> Optional[dict]:
    """``{"by", "reason", "engaged_at", "unreadable"}`` or None when not paused. A corrupt body (or a non-finite
    ``engaged_at``) reports the file mtime as engaged_at and unreadable True."""
    path = marker_path()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return {"by": None, "reason": None, "engaged_at": None, "unreadable": True}
    state = {"by": None, "reason": None, "engaged_at": float(st.st_mtime), "unreadable": True}
    try:
        raw = json.loads(_read_small(path).decode("utf-8-sig"))
    except Exception:   # OSError, ValueError, RecursionError (deep nesting): unreadable, still holds
        return state
    if isinstance(raw, dict):
        at = raw.get("engaged_at")
        numeric = isinstance(at, (int, float)) and not isinstance(at, bool)
        if numeric:
            try:
                at = float(at)   # an integer past float range overflows here
            except OverflowError:
                return state
            if not math.isfinite(at):   # NaN / ±Infinity / 1e400: no age, no page; keep the mtime
                return state
        by, reason = raw.get("by") or None, raw.get("reason") or None
        for field in (by, reason):
            # A non-string (a list, a number) or a lone surrogate: no banner, no page body, and nothing that
            # `kanban stats --json` (ensure_ascii=False) could fail to encode.
            if field is not None and not (isinstance(field, str) and _utf8_ok(field)):
                return state
        state["unreadable"] = False
        state["by"] = by
        state["reason"] = reason
        if numeric:
            state["engaged_at"] = at
    return state


def engage(reason: str, by: str, now: Optional[float] = None) -> Path:
    """Write the marker (tmp + rename). Re-engaging replaces who/why/when.

    The body always reads back readable: a lone surrogate (an undecodable argv byte) is written escaped, and a
    reason or by too long for READ_CAP is cut (the longer one first), ending in TRUNCATED_MARK."""
    path = marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"by": _utf8_safe(by), "reason": _utf8_safe(reason),
            "engaged_at": time.time() if now is None else float(now)}

    def _text() -> str:
        return json.dumps(body, indent=2) + "\n"

    # The field that SERIALIZES longer first (JSON escapes a non-ASCII char to up to 12 bytes), so an over-long
    # `by` never costs a short reason its text, nor an over-long reason the `by` (Prism 2435ed2581a9).
    for field in sorted(("reason", "by"), key=lambda f: -len(json.dumps(body[f]))):
        if len(_text().encode("utf-8")) <= READ_CAP:
            break
        # The longest prefix that fits (a char serializes to 1..12 bytes, so search, do not estimate).
        full, lo, hi = body[field], 0, len(body[field])
        while lo < hi:
            mid = (lo + hi + 1) // 2
            body[field] = full[:mid] + TRUNCATED_MARK
            if len(_text().encode("utf-8")) <= READ_CAP:
                lo = mid
            else:
                hi = mid - 1
        body[field] = full[:lo] + TRUNCATED_MARK
    # Write the very bytes that were sized: write_text would turn each LF into CRLF on Windows and push a body
    # cut to READ_CAP past it (unreadable on read-back).
    data = _text().encode("utf-8")
    tmp = path.with_name(f".{MARKER_NAME}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return path


def disengage() -> bool:
    """Remove the marker (and its page latch). True when a marker was removed.

    A DIRECTORY of the marker's name is removed only when empty; a non-empty one raises OSError (the caller names
    the path), as does any other entry that cannot be removed. The pause then still holds."""
    path = marker_path()
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            os.rmdir(path)
        else:
            path.unlink()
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
    tail = (f": no new card is placed and no expired claim is reclaimed; running workers, cron and gateway turns "
            f"continue. `{RESUME_CMD}` to lift")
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


def _write_latch(latch: Path, key: str) -> None:
    """Write a fresh regular file and rename it over the latch entry. Never opens the existing entry for writing,
    so a symlink's target is not truncated and a FIFO cannot hang the write."""
    tmp = latch.with_name(f".{latch.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        os.replace(tmp, latch)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _send_stale_page(body: str, latch: Path, key: str) -> None:
    """Thread body: send, latch only on success (in memory first: the file write can fail), always clear the
    in-flight flag."""
    global _page_inflight, _paged_key
    try:
        if _page(body):
            with _lock:
                _paged_key = key
            _write_latch(latch, key)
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
    with _lock:
        if _paged_key == key:
            return
    try:
        if _read_small(latch).decode("utf-8-sig").strip() == key:
            return
    except Exception:   # any read error (missing, not a file, not UTF-8): not latched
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
