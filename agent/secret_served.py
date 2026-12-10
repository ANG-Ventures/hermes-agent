"""Exact-value masking of secrets ``scripts/op-cached-read`` served to this session (t_14d686fc).

Backup codes, security answers and birth dates have no shape a pattern can catch. ``op-cached-read``
(hermes-home, t_07e0f878) runs as a separate process, so it cannot register what it serves in this
process's registry. Instead, for each never-print value it serves inside a session it appends
``{"cache_file", "class", "ts"}`` to ``<fleet root>/state/secret-served/<session>.jsonl``; the value
stays in the op cache record ``<fleet root>/secrets/op-cache/<cache_file>`` (``OP_CACHE_DIR``
overrides; a bound routed-profile scope's ``OP_CACHE_DIR`` is tried first). A row may also carry
``cache_path``, the absolute record path the serving process used; when present it is opened instead. This module
reads that list, loads the named values and masks them exactly.

* One ``stat`` per served-list candidate per call; the list is re-read only when its mtime/size moves.
* Each value registers itself, each of its lines and each whitespace-separated token, all >= 6 chars,
  so a block of backup codes is masked code by code. Shorter fragments are never registered.
* Memory only, per (profile home, list file), bounded at ``_MAX_VALUES_PER_SESSION``. Grow-only: a
  refresh adds what the records hold now and never drops a form already loaded, so a value served
  earlier stays masked after its cache record is refreshed or removed. Fail-keep: an error reading the
  list keeps every loaded form and retries; a bad row or record is skipped, the other rows still load.
* Logs counts only: never a value, a length or a prefix.
* ``<fleet root>/state/secret-guard-off`` turns it off.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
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
# Kinds already logged by this process: each logs once, the counter keeps counting silently.
_LOGGED: set = set()


def _count(kind: str, n: int = 1) -> None:
    WARNINGS[kind] = WARNINGS.get(kind, 0) + n
    if kind in _LOGGED:
        return
    _LOGGED.add(kind)
    # Formatting this record may run the redactor; while it is emitted, served_values() uses only
    # what is cached and never re-reads the ledger (Prism acc9ae1677ba: no log feedback loop).
    prev = getattr(_LOCAL, "busy", False)
    _LOCAL.busy = True
    try:
        # Kind and count only: never a value, a length or a prefix (D4).
        (logger.debug if kind == "list_missing" else logger.warning)(
            "secret-served: %s (count %d, further ones counted silently)", kind, WARNINGS[kind])
    finally:
        _LOCAL.busy = prev


def _fleet_root() -> Path:
    """Same rule as op-cached-read's ``_shared_root``: a profile home's fleet root is two levels up."""
    from hermes_constants import get_hermes_home
    home = Path(get_hermes_home())
    return home.parent.parent if home.parent.name == "profiles" else home


def _session_ids() -> list:
    """The ids op-cached-read may have named the list after (it prefers HERMES_SESSION_KEY), sanitised alike."""
    raw = [os.environ.get("HERMES_SESSION_KEY", ""), os.environ.get("HERMES_SESSION_ID", "")]
    # Never import gateway.session_context from here: the redactor runs mid-turn, and an import would
    # register new loggers during the turn. Use it only when the gateway has already loaded it.
    ctx = sys.modules.get("gateway.session_context")
    if ctx is not None:
        try:
            raw = [ctx.get_session_env("HERMES_SESSION_KEY", ""), ctx.resolve_current_session_id() or ""]
        except Exception:
            pass
    out = []
    for v in raw:
        sid = re.sub(r"[^\w.-]", "_", v)[:80] if v else ""
        if sid and sid not in out:
            out.append(sid)
    return out


def _forms(value: str):
    """The whole value, each line, each whitespace token; only those of MIN_LEN or more chars. Each
    also as it reads inside JSON text when that differs (Prism 9e534fc8d623: ``"`` -> ``\\"``)."""
    seen = set()
    for cand in (value, value.strip(), *value.splitlines(), *(ln.strip() for ln in value.splitlines()), *value.split()):
        if len(cand) < MIN_LEN:
            continue
        for form in (cand, json.dumps(cand)[1:-1], json.dumps(cand, ensure_ascii=False)[1:-1]):
            if form not in seen:
                seen.add(form)
                yield form


def _cache_dirs(root: Path) -> tuple:
    """Where a filename-only row's record may live: the bound profile scope's ``OP_CACHE_DIR`` (a routed
    profile) when it has one, then the launch process's (or the fleet default). Best effort until every
    row carries ``cache_path``."""
    dirs = []
    try:
        from agent.secret_scope import current_secret_scope
        scope = current_secret_scope()
        scoped = scope.get("OP_CACHE_DIR") if scope else None
        if isinstance(scoped, str) and scoped:
            dirs.append(Path(scoped))
    except Exception:
        pass
    launch = Path(os.environ.get("OP_CACHE_DIR") or (root / "secrets" / "op-cache"))
    if launch not in dirs:
        dirs.append(launch)
    return tuple(dirs)


def _record_paths(cache_dirs: tuple, row: dict) -> tuple:
    """The record(s) a served row names: its absolute ``cache_path`` if any, else ``<dir>/cache_file``
    for each candidate directory in order. Empty for a malformed row."""
    path = row.get("cache_path")
    if isinstance(path, str) and path:
        if not os.path.isabs(path) or "\0" in path:
            _count("bad_cache_file")
            return ()
        return (path,)
    name = row.get("cache_file")
    if (not isinstance(name, str) or not name or "/" in name or "\\" in name or "\0" in name
            or name in (".", "..")):
        _count("bad_cache_file")
        return ()
    return tuple(str(d / name) for d in cache_dirs)


def _read_record_value(path, *, quiet: bool = False):
    """The cached value in the record at ``path``, else None. Never raises."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except (OSError, ValueError, TypeError):
        if not quiet:
            _count("record_unreadable")
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_RECORD_BYTES:
            _count("record_unreadable")
            return None
        with os.fdopen(fd, "r", encoding="utf-8-sig") as f:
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


def _load(list_path: Path, cache_dirs: tuple, known: tuple = ()):
    """Parse the served list; return ``known`` plus every registrable form, longest first.

    Fail-keep: None when the list itself cannot be read (the caller keeps ``known`` and retries);
    a bad row or record is skipped and never stops the other rows loading."""
    try:
        with open(list_path, "rb") as f:
            raw = f.read(_MAX_LIST_BYTES + 1)
    except (OSError, ValueError):
        _count("list_unreadable")
        return None
    if len(raw) > _MAX_LIST_BYTES:
        _count("list_too_large")
    values: dict = dict.fromkeys(known)
    records: dict = {}
    for line in raw[:_MAX_LIST_BYTES].decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError, MemoryError):  # Prism 4e4a5be285c5: a bad row, skipped
            _count("list_bad_line")
            continue
        if not isinstance(row, dict):
            _count("list_bad_line")
            continue
        try:
            if str(row.get("class") or "") == _PRINTABLE_CLASS:
                continue
            paths = _record_paths(cache_dirs, row)
            if not paths:
                continue
            if paths not in records:
                value = None
                for i, path in enumerate(paths):
                    # Fallback dirs are tried quietly; only the last miss is counted.
                    value = _read_record_value(path, quiet=i < len(paths) - 1)
                    if value is not None:
                        break
                records[paths] = value
            value = records[paths]
        except Exception:
            _count("row_failed")
            continue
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
        cache_dirs = _cache_dirs(root)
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
                    values = _load(path, cache_dirs, known) if sig is not None else known
                    if values is None:
                        # Fail-keep (Prism 607fa50290f6 / 1b710f846949): keep every form already
                        # loaded and leave the old signature so the next call retries the read.
                        values, sig = known, (entry["sig"] if entry is not None else None)
                    _SESSIONS.pop(key, None)
                    entry = {"sig": sig, "values": values}
                    # Prism d4ca81a1f4d8: a session with no list and no values takes no slot; eviction
                    # drops the oldest value-less entry first and never one of the current session's.
                    if sig is not None or values:
                        _SESSIONS[key] = entry
                        current = {str(root / "state" / "secret-served" / f"{s}.jsonl") for s in sids}
                        while len(_SESSIONS) > _MAX_SESSIONS:
                            others = [k for k in _SESSIONS if k not in current]
                            if not others:
                                break
                            del _SESSIONS[next((k for k in others if not _SESSIONS[k]["values"]), others[0])]
                    if sig is not None and values is not known:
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
        _LOGGED.clear()
