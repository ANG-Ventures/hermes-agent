"""Exact-value masking of secrets ``scripts/op-cached-read`` served to this session (t_14d686fc).

Backup codes, security answers and birth dates have no shape a pattern can catch. ``op-cached-read``
(hermes-home, t_07e0f878) runs as a separate process, so it cannot register what it serves in this
process's registry. Instead, for each never-print value it serves inside a session it appends
``{"cache_file", "class", "ts"}`` to ``<fleet root>/state/secret-served/<session>.jsonl``; the value
stays in the op cache record ``<fleet root>/secrets/op-cache/<cache_file>`` (``OP_CACHE_DIR``
overrides). A row may also carry ``cache_path``, the absolute record path the serving process used
(a routed profile with its own ``OP_CACHE_DIR``); when present it is opened instead. This module
reads that list, loads the named values and masks them exactly.

* One ``stat`` per served-list candidate per call; the list is re-read only when its mtime/size moves.
* Each value registers itself, each of its lines and each whitespace-separated token, all >= 6 chars,
  so a block of backup codes is masked code by code. Shorter fragments are never registered.
* Memory only, per (profile home, list file), bounded at ``_MAX_VALUES_PER_SESSION``. Grow-only: a
  refresh adds what the records hold now and never drops a form already loaded, so a value served
  earlier stays masked after its cache record is refreshed or removed.
* Logs counts only: never a value, a length or a prefix.
* ``<fleet root>/state/secret-guard-off`` turns it off.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

MASK = "«redacted-served-secret»"
MIN_LEN = 6
_PRINTABLE_CLASS = "printable"
_MAX_VALUES_PER_SESSION = 4096
_MAX_SESSIONS = 256  # a multi-session gateway keeps at most this many lists in memory
_MAX_LIST_BYTES = 4 * 1024 * 1024
_MAX_RECORD_BYTES = 1024 * 1024

_LOCK = threading.RLock()
_LOCAL = threading.local()
# list path -> {"sig": (mtime_ns, size) | None, "values": tuple[str, ...] longest first}
_SESSIONS: dict = {}
# Counted warnings (no values): missing/unreadable list or record, refused class, cap hit.
WARNINGS: dict = {}


def _count(kind: str, n: int = 1) -> None:
    WARNINGS[kind] = WARNINGS.get(kind, 0) + n
    # Kind and count only: never a value, a length or a prefix (D4).
    (logger.debug if kind == "list_missing" else logger.warning)(
        "secret-served: %s (count %d)", kind, WARNINGS[kind])


def _fleet_root() -> Path:
    """Same rule as op-cached-read's ``_shared_root``: a profile home's fleet root is two levels up."""
    from hermes_constants import get_hermes_home
    home = Path(get_hermes_home())
    return home.parent.parent if home.parent.name == "profiles" else home


def _session_ids() -> list:
    """The ids op-cached-read may have named the list after (it prefers HERMES_SESSION_KEY), sanitised alike."""
    raw = []
    try:
        from gateway.session_context import get_session_env, resolve_current_session_id
        raw = [get_session_env("HERMES_SESSION_KEY", ""), resolve_current_session_id() or ""]
    except Exception:
        raw = [os.environ.get("HERMES_SESSION_KEY", ""), os.environ.get("HERMES_SESSION_ID", "")]
    out = []
    for v in raw:
        sid = re.sub(r"[^\w.-]", "_", v)[:80] if v else ""
        if sid and sid not in out:
            out.append(sid)
    return out


def _forms(value: str):
    """The whole value, each line, each whitespace token; only those of MIN_LEN or more chars."""
    seen = set()
    for cand in (value, value.strip(), *value.splitlines(), *(ln.strip() for ln in value.splitlines()), *value.split()):
        if len(cand) >= MIN_LEN and cand not in seen:
            seen.add(cand)
            yield cand


def _record_path(cache_dir: Path, row: dict):
    """The record a served row names: its absolute ``cache_path`` if any, else ``cache_dir/cache_file``."""
    path = row.get("cache_path")
    if isinstance(path, str) and path:
        if not os.path.isabs(path):
            _count("bad_cache_file")
            return None
        return Path(path)
    name = row.get("cache_file")
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        _count("bad_cache_file")
        return None
    return cache_dir / name


def _read_record_value(path):
    """The cached value in the record at ``path``, else None."""
    if path is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        _count("record_unreadable")
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_RECORD_BYTES:
            _count("record_unreadable")
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            data = json.loads(f.read())
    except (OSError, ValueError, UnicodeDecodeError):
        _count("record_unreadable")
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    value = data.get("value") if isinstance(data, dict) else None
    if not isinstance(value, str):
        _count("record_no_value")
        return None
    return value


def _load(list_path: Path, cache_dir: Path, known: tuple = ()) -> tuple:
    """Parse the served list; return ``known`` plus every registrable form, longest first."""
    try:
        with open(list_path, "rb") as f:
            raw = f.read(_MAX_LIST_BYTES + 1)
    except OSError:
        _count("list_unreadable")
        return ()
    if len(raw) > _MAX_LIST_BYTES:
        _count("list_too_large")
    values: dict = dict.fromkeys(known)
    records: dict = {}
    for line in raw[:_MAX_LIST_BYTES].decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            _count("list_bad_line")
            continue
        if not isinstance(row, dict):
            _count("list_bad_line")
            continue
        if str(row.get("class") or "") == _PRINTABLE_CLASS:
            continue
        path = _record_path(cache_dir, row)
        if path not in records:
            records[path] = _read_record_value(path)
        value = records[path]
        if value is None:
            continue
        for form in _forms(value):
            if len(values) >= _MAX_VALUES_PER_SESSION:
                _count("cap_reached")
                break
            values[form] = None
    return tuple(sorted(values, key=len, reverse=True))


def served_values() -> tuple:
    """Every form registered for the current session, longest first (refreshes on a list change)."""
    if getattr(_LOCAL, "busy", False):  # a log record emitted while loading: use what is cached
        with _LOCK:
            return tuple(v for s in _SESSIONS.values() for v in s["values"])
    _LOCAL.busy = True
    loaded = []
    try:
        try:
            root = _fleet_root()
        except Exception:
            return ()
        if (root / "state" / "secret-guard-off").exists():
            return ()
        sids = _session_ids()
        if not sids:
            return ()
        cache_dir = Path(os.environ.get("OP_CACHE_DIR") or (root / "secrets" / "op-cache"))
        out: list = []
        for sid in sids:
            path = root / "state" / "secret-served" / f"{sid}.jsonl"
            try:
                st = os.stat(path)
                sig = (st.st_mtime_ns, st.st_size)
            except FileNotFoundError:
                sig = None
            except OSError:
                _count("list_unreadable")
                sig = None
            key = str(path)
            with _LOCK:
                entry = _SESSIONS.get(key)
                if entry is None or entry["sig"] != sig:
                    if sig is None and entry is None:
                        _count("list_missing")
                    known = entry["values"] if entry is not None else ()
                    values = _load(path, cache_dir, known) if sig is not None else known
                    _SESSIONS.pop(key, None)
                    _SESSIONS[key] = entry = {"sig": sig, "values": values}
                    while len(_SESSIONS) > _MAX_SESSIONS:
                        del _SESSIONS[next(iter(_SESSIONS))]
                    if sig is not None:
                        loaded.append(len(values))
                out.extend(entry["values"])
        return tuple(sorted(set(out), key=len, reverse=True)) if len(sids) > 1 else tuple(out)
    finally:
        _LOCAL.busy = False
        for n in loaded:
            logger.debug("secret-served: registered %d value form(s) for this session", n)


def served_max_len() -> int:
    """Longest registered form for the current session (0: none)."""
    vals = served_values()
    return len(vals[0]) if vals else 0


def redact_served_values(text: str) -> str:
    """Exact-substring mask of every served value form; returns ``text`` unchanged when none occur."""
    if not isinstance(text, str) or len(text) < MIN_LEN:
        return text
    try:
        values = served_values()
    except Exception:
        _count("load_failed")
        return text
    for value in values:
        if value in text:
            text = text.replace(value, MASK)
    return text


def clear_served_values() -> None:
    """Drop every cached session list (tests / profile teardown)."""
    with _LOCK:
        _SESSIONS.clear()
