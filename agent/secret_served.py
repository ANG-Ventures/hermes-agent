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
* Each value registers itself, each of its lines and each whitespace-separated token, so a block of backup
  codes is masked code by code. The shape floor (``_ordinary_shape``, t_93a33a06) comes first, for every class
  and for the whole-vault mask: a plain word, a short number, a price, a date, a phone number, an email, a
  plain link or anything under ``MIN_LEN`` chars is never a mask form (owner's ruling: a miss beats masking
  ordinary text). A form under ``_BOUNDED_UNDER`` chars masks only as a token of its own (``_mask``). A
  ``notes`` value registers only its code-shaped tokens (backup codes, PINs): its other tokens are
  words, model numbers, dates, and as tokens they masked them in tool results and sent replies
  (t_0c30bfb4). Every other free-text class is treated the same (``_prose_class``, t_c1db3ed9): ``unknown``
  (a field nobody classed), ``card`` and any class this build does not know. A one-token value of any
  class that passes the floor is masked whole.
* Memory only, per (profile home, list file), bounded at ``_MAX_VALUES_PER_SESSION``. Grow-only: a
  refresh adds what the records hold now and never drops a form already loaded, so a value served
  earlier stays masked after its cache record is refreshed or removed. Fail-keep: an error reading the
  list keeps every loaded form and retries; a bad row or record is skipped, the other rows still load.
* Logs counts only, plus class and shape name of what the floor skipped (debug): never a value or a prefix.
* ``<fleet root>/state/secret-guard-off`` turns it off.

Stored assistant replies and gateway log lines (t_6561e4ed,
``security.redact_served_in_replies_and_logs``, default on) use the same set (a ``notes`` value's word
tokens are left out everywhere since t_0c30bfb4; its code-shaped tokens stay). With the words, 1,973 of
50,610 assistant replies in the 7 days to 2026-12-09 would have changed, without them 0. The log
formatter uses only what is already in memory (a dictionary miss when nothing was served). The session
store loads a session that is not in memory from its ledger (one stat when it has none). What a platform
already showed is never changed: the session store masks what it STORES, the formatter what it LOGS.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import sys
import threading
import time
from collections import Counter
from pathlib import Path

logger = logging.getLogger(__name__)

MASK = "«redacted-served-secret»"
MIN_LEN = 8
_BOUNDED_UNDER = 16  # a shorter form never masks the middle of a longer word, path or id
_PRINTABLE_CLASS = "printable"
_NOTES_CLASS = "notes"  # free text: only its code-shaped tokens are registered (module docstring)
_ALNUM_RUN = re.compile(r"[A-Za-z]+|\d+")
_DIGIT_GROUPS = re.compile(r"\d+(?:-\d+)+")  # 8246-1953: a grouped numeric code
# bcdef-83925, 4f2a-9c1e-77b0: equal-width hex groups of 4+ chars, a recovery code (needs a digit and a letter)
_HEX_GROUPS = re.compile(r"[0-9A-Fa-f]{4,}(?:-[0-9A-Fa-f]{4,})+")
# 2026-12-10[T22:41:00[.123]Z], nothing after it
_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[Tt]\d\d:?\d\d(?::?\d\d(?:\.\d{1,9})?)?(?:[Zz]|[+-]\d\d:?\d\d)?)?"
                   r"|(\d{1,2})-(\d{1,2})-(\d{4})")


def _is_date(t: str) -> bool:
    """A token that can be a calendar date: year 1900-2199, month 1-12, day 1-31 (either order in the
    year-last form). ``8246-19-53`` has a date's widths and is not one (Prism f3464d0550d0)."""
    m = _DATE.fullmatch(t)
    if not m:
        return False
    if m.group(1):
        y, a, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        ok = 1 <= a <= 12 and 1 <= b <= 31
    else:
        a, b, y = int(m.group(4)), int(m.group(5)), int(m.group(6))
        ok = (1 <= a <= 12 and 1 <= b <= 31) or (1 <= a <= 31 and 1 <= b <= 12)
    return ok and 1900 <= y <= 2199


# The shape floor (t_93a33a06): what ordinary text is made of. The first match names the shape in the debug line.
_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d{1,12})"
_CURRENCY = r"(?:USD|EUR|GBP|CAD|AUD|JPY)"
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?"
          r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_ORDINARY = tuple((name, re.compile(rx, re.I)) for name, rx in (
    ("word", r"[^\W\d_]{1,15}"),
    ("number", r"\d{1,8}"),
    ("percent", rf"[-+]?{_AMOUNT}(?:\.\d+)?\s?%"),
    ("money", rf"[-+]?(?:(?:US)?[$€£¥]|{_CURRENCY}\s)\s?{_AMOUNT}(?:\.\d\d?)?(?:\s?{_CURRENCY})?"
              rf"|[-+]?{_AMOUNT}(?:\.\d\d?)?\s?{_CURRENCY}"
              rf"|[-+]?{_AMOUNT}\.\d\d|[-+]?\d{{1,3}}(?:,\d{{3}})+"),
    ("date", r"(?:0?[1-9]|1[0-2])\s?[/-]\s?(?:\d\d|(?:19|20|21)\d\d)"  # month/year: a card expiry
             r"|(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/\d\d"
             rf"|(?:\d{{1,2}}\s)?{_MONTH}\s(?:\d{{1,2}},?\s)?(?:19|20|21)\d\d"),
    # Bare digits need a possible US area code and exchange: another 10-11 digit string (an account number)
    # stays masked. 555-0142 and (805)555 are what is left of a phone number once it is split into tokens.
    ("phone", r"(?:\+?1[\s.-]*)?(?:\(\d{3}\)[\s.-]*|\d{3}[\s.-]+)\d{3}[\s.-]*\d{4}"
              r"|(?:\+?1)?[2-9]\d\d[2-9]\d{6}|\d{3}[-.]\d{4}"
              r"|(?:\+?1[.-]?)?(?:\(\d{3}\)[.-]?|\d{3}[.-])\d{3}"
              r"|\+(?:[\s.()-]*\d){8,15}"),  # any country, only with its +
    ("email", r"[\w.%+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,24}"),
))
_URL = re.compile(r"https?://[^/\s?#@]+((?:[/#][^\s?]*)?)", re.I)  # no login: the host ends at / or #


def _token_part(seg: str) -> bool:
    """A link's path segment that can be a token: 16+ chars of at least two of lower, upper, digit."""
    return len(seg) >= 16 and sum(any(f(c) for c in seg) for f in (str.islower, str.isupper, str.isdigit)) > 1


def _ordinary_shape(cand: str) -> str:
    """The name of the ordinary-text shape ``cand`` has; "" when it has none and may be a mask form. A link
    with a query, a login or a token-like segment has none: it stays masked, whole."""
    text = cand.strip()
    for t in dict.fromkeys((text, text.strip(".,;:()[]{}<>\"'`"))):
        for name, rx in _ORDINARY:
            if rx.fullmatch(t):
                return name
        if _is_date(re.sub(r"[/.]", "-", t[:10]) + t[10:]):  # the date's separators, not its time's
            return "date"
        m = _URL.fullmatch(t)
        if m and not any(map(_token_part, re.split(r"[/#]", m.group(1)))):
            return "url"
    return "short" if len(text) < MIN_LEN else ""


def _log_floor(skipped) -> None:
    """Count what the floor left out; ``skipped``: {(class, shape): n}. Class and shape only, never the value."""
    if skipped:
        _count("shape_floor", sum(skipped.values()))
        logger.debug("secret-served: shape_floor skipped %s",
                     ", ".join(f"{cls or '-'}/{shape}={n}" for (cls, shape), n in sorted(skipped.items())))


def _code_token(tok: str) -> bool:
    """A note token that reads as a code (backup code, PIN), not a word, model number, date or address:
    all digits or hyphen-joined digit groups, or equal-width hex groups of 4+ chars holding a digit and a
    letter, or letters and digits in 3+ runs that mix case, or in 4+ runs
    (Prism 97f116dfe0c6, f3464d0550d0). A date or ISO timestamp is never a code (Prism 1dba6ce8cd3c)."""
    t = tok.strip(".,;:!?()[]{}<>\"'`")
    if _is_date(t):
        return False
    if t.isdigit() or _DIGIT_GROUPS.fullmatch(t):
        return True
    if not (any(c.isdigit() for c in t) and any(c.isalpha() for c in t)):
        return False
    if _HEX_GROUPS.fullmatch(t) and len({len(g) for g in t.split("-")}) == 1:
        return True  # a fixed-width hex recovery code; a host name with a hex tail is not hex throughout (Prism e760bde5920a)
    runs = len(_ALNUM_RUN.findall(t))
    if runs >= 3 and any(c.islower() for c in t) and any(c.isupper() for c in t):
        return True  # k7Qp2xRa; a capitalised word plus digits (Windows11, iPhone16) is a word
    return runs >= 4


def _prose_class(cls: str) -> bool:
    """True when a value of class ``cls`` is free text: its whole value and each line are mask forms, and of
    its whitespace tokens only the code-shaped ones (``_code_token``), as for ``notes`` since t_0c30bfb4.

    Free text is every class that is not one of the vault's token classes (``secret_needles.PAGED`` minus
    ``secret_needles.PROSE``: a password, a key, an OTP, a PIN, an identity or recovery value, whose every
    token is the secret). So ``notes``, ``card``, ``unknown`` (a field nobody classed: a rotation note, a
    status line) and any class this build does not know are free text. Measured 2026-12-23 (t_c1db3ed9): two
    ``unknown`` prose fields served to one session turned 17 ordinary words of 6+ chars, a host name and a
    date into masks in its tool results and stored replies. A one-token value of any class is still masked
    whole: it is its own whole value. ``page-secret`` keeps its own rule (tokens only when it holds a digit).
    """
    if cls == _NOTES_CLASS:
        return True
    if cls == _PAGE_CLASS:
        return False
    from agent import secret_needles as sn
    return cls in sn.PROSE or cls not in sn.PAGED


_SWITCH = "redact_served_in_replies_and_logs"
_MAX_VALUES_PER_SESSION = 4096
_MAX_SESSIONS = 256  # a multi-session gateway keeps at most this many lists in memory
_MAX_LIST_BYTES = 4 * 1024 * 1024
_MAX_RECORD_BYTES = 1024 * 1024

_LOCK = threading.RLock()
_LOCAL = threading.local()
# list path -> {"sig": (mtime_ns, size) | None, "values": tuple[str, ...] longest first,
#              "reply": the subset replies and log lines mask (no notes tokens), longest first}
_SESSIONS: dict = {}
# (fleet root, sanitised session id) -> list paths holding values for that session: its own list and
# the lists of the ids loaded with it (a gateway turn's session key and session id). The only lookup of
# the log formatter and the session store; keyed by root so two fleet roots never share a set.
_SID_INDEX: dict = {}
# Counted warnings (no values): missing/unreadable list or record, refused class, cap hit.
WARNINGS: dict = {}
# Kinds already logged by this process: each logs once, the counter keeps counting silently.
_LOGGED: set = set()


@contextlib.contextmanager
def one_reading():
    """Inside the block this thread looks once at the files that every masking call looks at: the served lists and
    the off switch. Yields what it holds. A value registered while the block runs is not in a list it already holds,
    so a hand-off runs under :func:`on_one_reading`, which looks at the lists again at the end. Anything with a recheck
    deadline (the home files, the whole-vault mask) keeps it: a walk can run for minutes. Only a complete answer is
    kept, one that met an unreadable file is asked for again."""
    outer, _LOCAL.reading = getattr(_LOCAL, "reading", None), {}
    try:
        yield _LOCAL.reading
    finally:
        _LOCAL.reading = outer


def on_one_reading(scrub):
    """``scrub()``, a walk over many strings, on :func:`one_reading`. When a served list it used changed before it
    ended, its strings may hold a value registered meanwhile: it runs again on a fresh reading, and after a second
    change once more asking the lists at every string. ``scrub`` must start from the unmasked strings each time."""
    for _ in range(2):
        with one_reading() as held:
            out = scrub()
        if not _lists_moved(held):
            return out
    return scrub()


def _lists_moved(held: dict) -> bool:
    """Whether a served list differs from its first look in this reading; one that cannot be told counts as moved."""
    try:
        return any(_list_sig(asked[1]) != sig for asked, sig in held.items() if asked[0] == "list")
    except OSError:
        return True


def _list_sig(path) -> tuple[int, int] | None:
    """The signature of a served list, None when there is none."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_mtime_ns, st.st_size)


def reading() -> dict:
    """What this thread's :func:`one_reading` block holds; outside of one a dict nobody keeps."""
    held = getattr(_LOCAL, "reading", None)
    return {} if held is None else held


def guard_off(root) -> bool:
    """Whether ``<fleet root>/state/secret-guard-off`` turns the exact-value masks off. A :func:`one_reading` block
    keeps only a "no": a switch removed while it runs masks again from the next string."""
    held, asked = reading(), ("guard on", str(root))
    if asked in held:
        return False
    if os.path.exists(os.path.join(root, "state", "secret-guard-off")):  # Path.exists can raise before Python 3.14
        return True
    held[asked] = True
    return False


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
        (logger.debug if kind in ("list_missing", "shape_floor") else logger.warning)(
            "secret-served: %s (count %d, further ones counted silently)", kind, WARNINGS[kind])
    finally:
        _LOCAL.busy = prev


def _fleet_root(home=None) -> Path:
    """Same rule as op-cached-read's ``_shared_root``: a profile home's fleet root is two levels up.
    ``home``: that profile home (a log record's emitting profile, a session store's home); current when None."""
    if not home:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
    home = Path(home)
    return home.parent.parent if home.parent.name == "profiles" else home


def _root_key(root) -> str:
    """A fleet root as the index compares it: resolved, so a symlinked home and its target are one root."""
    try:
        return os.path.realpath(str(root))
    except (OSError, ValueError):
        return str(root)


def _raw_session_ids() -> list:
    """The unsanitised ids of the current session (HERMES_SESSION_KEY first, then the session id)."""
    raw = [os.environ.get("HERMES_SESSION_KEY", ""), os.environ.get("HERMES_SESSION_ID", "")]
    # Never import gateway.session_context from here: the redactor runs mid-turn, and an import would
    # register new loggers during the turn. Use it only when the gateway has already loaded it.
    ctx = sys.modules.get("gateway.session_context")
    if ctx is not None:
        try:
            raw = [ctx.get_session_env("HERMES_SESSION_KEY", ""), ctx.resolve_current_session_id() or ""]
        except Exception:
            pass
    return raw


def _sanitise(raw) -> list:
    out = []
    for v in raw:
        sid = re.sub(r"[^\w.-]", "_", v)[:80] if isinstance(v, str) and v else ""
        if sid and sid not in out:
            out.append(sid)
    return out


def _session_ids() -> list:
    """The ids op-cached-read may have named the list after (it prefers HERMES_SESSION_KEY), sanitised alike."""
    return _sanitise(_raw_session_ids())


def log_session_ids() -> tuple:
    """Raw ids the log record factory stamps on a record while some session holds values, so the
    formatter on the listener thread (no session context there) can find that session's set."""
    return tuple(v for v in _raw_session_ids() if v)


def _forms(value: str, tokens: bool = True, notes: bool = False, skipped=None):
    """The whole value, each line, each whitespace token (``tokens``), minus those the shape floor drops
    (``_ordinary_shape``); ``skipped`` collects these as {candidate: shape}.
    Callers pass tokens only for digit-bearing values: prose (a name, a price, button text) never explodes
    into per-word masks for the rest of the session (Ace 2026-12-11 false-positive class).
    ``notes``: only code-shaped tokens (``_code_token``). Each also as it reads inside JSON text when
    that differs (Prism 9e534fc8d623: ``"`` -> ``\\"``)."""
    seen = set()
    # A block of ordinary lines is ordinary too. "short" is no ordinary text: a block of short codes stays a form.
    lines = [_ordinary_shape(ln) for ln in value.splitlines() if ln.strip()]
    block = "block" if all(s and s != "short" for s in lines) else ""
    # An ordinary line is not split: "12.34567 %" would leave "12.34567", which has no shape of its own.
    toks = [t for ln in value.splitlines() if not _ordinary_shape(ln) for t in ln.split()] if tokens else ()
    if notes:
        toks = [t for t in toks if _code_token(t)]
    for cand in (value, value.strip(), *value.splitlines(), *(ln.strip() for ln in value.splitlines()), *toks):
        shape = _ordinary_shape(cand) or (block if cand.strip() == value.strip() else "")
        if shape:
            if skipped is not None and cand.strip():
                skipped[cand.strip()] = shape
            continue
        for form in _written(cand):
            if form not in seen:
                seen.add(form)
                yield form


def _written(cand: str) -> tuple:
    """``cand`` as it reads in plain text and inside JSON text."""
    return cand, json.dumps(cand)[1:-1], json.dumps(cand, ensure_ascii=False)[1:-1]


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


def _load(list_path: Path, cache_dirs: tuple, known: tuple = (), known_reply: tuple = ()):
    """Parse the served list; return ``(values, reply)``: ``known`` plus every registrable form, and
    ``known_reply`` plus the forms replies and log lines mask, each longest first.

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
    reply: dict = dict.fromkeys(known_reply)
    records: dict = {}
    floor: Counter = Counter()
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
            cls = str(row.get("class") or "")
            if cls == _PRINTABLE_CLASS:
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
        # A note's words are never a mask form on any path; its codes are (t_0c30bfb4, Prism 97f116dfe0c6).
        # The same holds for every free-text class (_prose_class, t_c1db3ed9).
        toks = cls != 'page-secret' or any(ch.isdigit() for ch in value)
        prose = _prose_class(cls)
        skipped: dict = {}
        forms = tuple(_forms(value, tokens=toks, notes=prose, skipped=skipped))
        floor.update((cls, shape) for shape in skipped.values())
        for form in forms:
            if len(values) >= _MAX_VALUES_PER_SESSION:
                _count("cap_reached")
                break
            values[form] = None
        for form in forms:
            if form in values:
                reply[form] = None
    _log_floor(floor)
    return (tuple(sorted(values, key=len, reverse=True)), tuple(sorted(reply, key=len, reverse=True)))


def served_values() -> tuple:
    """Every form registered for the current session, longest first (refreshes on a list change)."""
    return _collect("values")


def _collect(kind: str, raw_ids=None, root=None) -> tuple:
    if getattr(_LOCAL, "busy", False):  # a log record emitted while loading: use what is cached
        with _LOCK:
            return tuple(v for s in _SESSIONS.values() for v in s[kind])
    _LOCAL.busy = True
    loaded = []
    try:
        try:
            root = Path(root) if root is not None else _fleet_root()
        except Exception:
            return ()
        sids = _sanitise(raw_ids) if raw_ids else _session_ids()
        if not sids:
            return ()
        cache_dirs = _cache_dirs(root)
        held, asked = reading(), ("served", kind, str(root), tuple(sids), cache_dirs)
        if asked in held:
            return held[asked]
        if guard_off(root):
            return ()
        out: list = []
        complete = True
        for sid in sids:
            path = root / "state" / "secret-served" / f"{sid}.jsonl"
            try:
                sig = _list_sig(path)
            except OSError:
                _count("list_unreadable")
                sig, complete = None, False
            key = str(path)
            held.setdefault(("list", key), sig)  # the first look: an earlier string was masked with that one
            with _LOCK:
                entry = _SESSIONS.get(key)
                if entry is None or entry["sig"] != sig:
                    if sig is None and entry is None:
                        _count("list_missing")
                    known = entry["values"] if entry is not None else ()
                    known_reply = entry["reply"] if entry is not None else ()
                    got = _load(path, cache_dirs, known, known_reply) if sig is not None else (known, known_reply)
                    if got is None:
                        # Fail-keep (Prism 607fa50290f6 / 1b710f846949): keep every form already
                        # loaded and leave the old signature so the next call retries the read.
                        got, sig = (known, known_reply), (entry["sig"] if entry is not None else None)
                        complete = False
                    values, reply = got
                    _SESSIONS.pop(key, None)
                    entry = {"sig": sig, "values": values, "reply": reply}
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
                out.extend(entry[kind])
        _index(str(root), sids)
        values = tuple(sorted(set(out), key=len, reverse=True)) if len(sids) > 1 else tuple(out)
        if complete:
            held[asked] = values
        return values
    finally:
        _LOCAL.busy = False
        for n in loaded:
            logger.debug("secret-served: registered %d value form(s) for this session", n)


def _index(root: str, sids) -> None:
    """Record which lists hold values for each of ``sids`` (ids loaded together: one session), so the
    log formatter and the session store can find the set by a session id alone, in memory. Keyed by the
    resolved root (``_root_key``); the paths stay the ``_SESSIONS`` keys."""
    key = _root_key(root)
    with _LOCK:
        paths = tuple(k for k in (str(Path(root) / "state" / "secret-served" / f"{s}.jsonl") for s in sids)
                      if (_SESSIONS.get(k) or {}).get("values"))
        if not paths:
            return
        for sid in sids:
            _SID_INDEX[(key, sid)] = tuple(dict.fromkeys(_SID_INDEX.get((key, sid), ()) + paths))
        if len(_SID_INDEX) > _MAX_SESSIONS:  # drop ids whose lists were all evicted
            for k in [k for k, ps in _SID_INDEX.items() if not any(p in _SESSIONS for p in ps)]:
                del _SID_INDEX[k]


def served_max_len() -> int:
    """Longest registered form for the current session (0: none)."""
    vals = served_values()
    return len(vals[0]) if vals else 0


def redact_served_values(text: str) -> str:
    """Exact mask of every served value form (``_mask``); returns ``text`` unchanged when none occur."""
    if not isinstance(text, str) or len(text) < MIN_LEN:
        return text
    try:
        values = served_values()
    except Exception:
        _count("load_failed")
        return text
    return _mask(text, values)


_SWITCH_TTL_S = 5.0
_SWITCH_CACHE: dict = {}  # profile home -> (monotonic expiry, on)


def _switch_on(home: str = "") -> bool:
    """``security.redact_served_in_replies_and_logs`` of profile ``home`` (the emitting profile a log
    record carries; the current profile when empty). Default true; an unreadable config keeps it on.
    Re-read at most every few seconds per profile home: a config read costs ~0.6 ms, a log line must not."""
    if not home:
        try:
            from hermes_constants import get_hermes_home
            home = str(get_hermes_home())
        except Exception:
            home = ""
    now = time.monotonic()
    cached = _SWITCH_CACHE.get(home)
    if cached is not None and cached[0] > now:
        return cached[1]
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        token = set_hermes_home_override(home) if home else None
        try:
            value = (load_config_readonly().get("security") or {}).get(_SWITCH)
        finally:
            if token is not None:
                reset_hermes_home_override(token)
    except Exception:
        value = None
    if value is None or isinstance(value, bool):
        on = value is not False
    else:
        on = str(value).strip().lower() in {"1", "true", "yes", "on"}
    _SWITCH_CACHE[home] = (now + _SWITCH_TTL_S, on)
    return on


# Not next to a word character, nor joined to one by - or /. The end of a JSON ``\\n`` or ``\\u00ab`` is not one.
_BEFORE = r"(?:(?<![A-Za-z0-9_])(?<![A-Za-z0-9_][/-])|(?<=\\[nrt])|(?<=\\u[0-9A-Fa-f]{4}))"
_AFTER = r"(?![A-Za-z0-9_]|[/-][A-Za-z0-9_])"


def _mask(text: str, values) -> str:
    """Exact mask of ``values``: a form of ``_BOUNDED_UNDER``+ chars anywhere, a shorter one only on token
    boundaries, so it never blanks the middle of a longer word, path or id."""
    for value in values:
        if value not in text:
            continue
        if len(value) >= _BOUNDED_UNDER:
            text = text.replace(value, MASK)
            continue
        out, n = re.subn(_BEFORE + re.escape(value) + _AFTER, MASK, text)
        if n:
            text = out
    return text


def _reply_set(session_ids, home) -> tuple:
    """Memory only: the reply/log forms served to ``session_ids`` under ``home``'s fleet root."""
    root = _root_key(_fleet_root(home))
    with _LOCK:
        values: dict = {}
        for sid in _sanitise(session_ids):
            for path in _SID_INDEX.get((root, sid), ()):
                entry = _SESSIONS.get(path)
                if entry is not None:
                    values.update(dict.fromkeys(entry["reply"]))
    return tuple(sorted(values, key=len, reverse=True))


def redact_served_in_log(text, session_ids, home: str = "") -> str:
    """A formatted log line from the session(s) ``session_ids`` names and profile ``home`` (both stamped
    on the record by the record factory). Memory only: a dictionary miss when no session holds values."""
    if not _SID_INDEX or len(text) < MIN_LEN:
        return text
    values = _reply_set(session_ids, home)
    if not values or not _switch_on(home):
        return text
    return _mask(text, values)


def stored_reply_values(session_id, home) -> tuple:
    """The reply forms the session store masks in an assistant row of ``session_id`` (the store's argument;
    the ids loaded with it, i.e. its gateway session key, come along) under the store's profile ``home``;
    () when none or the switch is off. Unlike the log path, a session not in memory (never loaded in this
    process, or evicted) is loaded from its ledger first: one stat when it has none (Apollo c764b04c635a).
    Ordinary-shaped values are never registered (``_ordinary_shape``)."""
    sids = _sanitise((session_id,))
    if not sids:
        return ()
    root = _fleet_root(home)
    paths, in_memory = (), False
    if _SID_INDEX:  # an empty index needs no realpath: only the ledger stat below
        with _LOCK:
            paths = _SID_INDEX.get((_root_key(root), sids[0]), ())
            in_memory = bool(paths) and all(p in _SESSIONS for p in paths)
    if not in_memory:
        if not paths and not os.path.exists(root / "state" / "secret-served" / f"{sids[0]}.jsonl"):
            return ()
        _collect("reply", [sids[0], *(Path(p).stem for p in paths)], root=root)
    values = _reply_set(sids, home)
    if not values or not _switch_on(str(home or "")):
        return ()
    return values


def mask_text(text, values):
    """``text`` with every one of ``values`` masked; ``text`` itself (same object) when none occurs."""
    return _mask(text, values) if isinstance(text, str) and values else text


_ITEM_TEXT_KEYS = ("text", "content")


def _walk_items(node, values):
    """Mask only string values under the keys ``text`` / ``content``; never a key, never another value
    (``type`` / ``role`` / ``id`` / ``status``). Returns ``node`` itself when nothing changed."""
    if isinstance(node, dict):
        out = None
        for k, v in node.items():
            if k in _ITEM_TEXT_KEYS and isinstance(v, str):
                nv = _mask(v, values)
            elif isinstance(v, (dict, list)):
                nv = _walk_items(v, values)
            else:
                continue
            if nv is not v:
                out = dict(node) if out is None else out
                out[k] = nv
        return node if out is None else out
    if isinstance(node, list):
        out = None
        for i, v in enumerate(node):
            if isinstance(v, (dict, list)):
                nv = _walk_items(v, values)
                if nv is not v:
                    out = list(node) if out is None else out
                    out[i] = nv
        return node if out is None else out
    return node


def mask_stored_items(items, values):
    """The Responses-API ``codex_message_items`` copy of an assistant row, masked field by field (Apollo
    c49fe08a39ad: never the serialised text, which would rewrite protocol fields). A string is parsed,
    walked and dumped with its own separators; one that does not parse is left as is and counted."""
    if not values or not items:
        return items
    if not isinstance(items, str):
        return _walk_items(items, values)
    try:
        parsed = json.loads(items)
    except (ValueError, TypeError):
        _count("stored_items_unparsed")
        return items
    new = _walk_items(parsed, values)
    if new is parsed:
        return items
    for seps in ((", ", ": "), (",", ":")):
        for ascii_only in (True, False):
            if json.dumps(parsed, separators=seps, ensure_ascii=ascii_only) == items:
                return json.dumps(new, separators=seps, ensure_ascii=ascii_only)
    return json.dumps(new)


def redact_served_in_stored(text, session_id: str, home) -> str:
    """An assistant row's text as the session store writes it (``stored_reply_values``)."""
    if not isinstance(text, str) or len(text) < MIN_LEN or not session_id:
        return text
    return mask_text(text, stored_reply_values(session_id, home))


def clear_served_values() -> None:
    """Drop every cached session list (tests / profile teardown)."""
    with _LOCK:
        _SESSIONS.clear()
        _SID_INDEX.clear()
        _LOGGED.clear()
        _SWITCH_CACHE.clear()
        _VAULT.clear()
        _VAULT_DIR_FORMS.clear()
        _STORES.clear()


# ── Whole-vault exact-value mask (t_68a28e58) ────────────────────────────────────────────────────────
# Every never-print value in the op cache, not only the ones served to this session: 14 of 22 secrets
# that reached transcripts in 60 days came from config files and app listings, which the served list
# never sees. The needles are what scripts/secret-leak-sweep.py (hermes-home, t_39c31d66) builds from
# the same cache, ported to agent/secret_needles.py (code is never loaded from the fleet root): lines split into whitespace tokens of 8+ chars, minus its measured
# false-hit guards (ignored field names, tokens of printable values, URLs, prose-shaped tokens of the
# prose classes, short notes tokens). One needle policy for the weekly sweep and this live mask.
# One entry per set of cache directories: a routed profile's scoped OP_CACHE_DIR gets its own.
# Only the classes the sweep pages and masks are used; ``unknown`` (a field nobody classed) is not,
# as in the sweep. The values stay where they are (the op cache records, read as the same user);
# only memory holds the compiled matcher. Loaded at gateway start (``start_vault_refresh``) or on
# first use, then re-read in a background thread once older than ``_VAULT_REFRESH_S``. Grow-only per
# process, like the served sets. Logs counts only. ``state/secret-guard-off`` turns it off.
# Does NOT catch: a value not in the op cache (never read through op-cached-read, or not in
# 1Password at all), anything inside an image, tokens under 8 chars, a value split across outputs
# or re-encoded (base64, URL-encoding).
VAULT_MASK = "«redacted-vault-secret»"
_VAULT_MIN_LEN = 8
_VAULT_REFRESH_S = 300.0
_VAULT_MAX_FORMS = 16384
# (cache dirs) -> {"forms": frozenset, "rx": compiled | None, "max_len": int, "at": monotonic, "busy": bool}
_VAULT: dict = {}
# op-cache dir -> frozenset of every form ever loaded from it: an entry that first reads a dir after another
# entry did still masks a value whose record was removed in between (Prism c467fd71ed9b).
_VAULT_DIR_FORMS: dict = {}


def _vault_needles(root: Path, dirs: tuple) -> dict:
    """{op-cache dir: [needle, ...]} of every needle of a paged class, for each directory in ``dirs`` that
    could be scanned. The needle policy is installed code (agent.secret_needles); only the class table is
    read from the fleet root, as data."""
    from agent import secret_needles as sn
    cfg, ok = sn.load_classes(root)
    if not ok:  # counted, not logged: a pool host has no class table and no cache
        WARNINGS["vault_classes_unreadable"] = WARNINGS.get("vault_classes_unreadable", 0) + 1
    out: dict = {}
    for d in dirs:
        try:
            needles, bad = sn.build_needles(Path(d), cfg)
        except OSError:
            continue  # no cache here (a pool host): nothing to mask
        except Exception:
            _count("vault_build_failed")
            continue
        if bad:
            _count("vault_record_unreadable", bad)
        out[d] = [tok for tok, cls in needles.items() if cls in sn.PAGED]
    return out


def _trie_regex(forms):
    """One alternation of ``forms`` as a prefix trie: at each position the matcher descends one path
    instead of trying every value, and a longer match wins over its own prefix. Built without
    recursion along a chain, so a long value never meets the recursion limit."""
    trie: dict = {}
    for w in forms:
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node[""] = {}

    def emit(node) -> str:
        alts = []
        for ch in sorted(k for k in node if k):
            chain, sub = [ch], node[ch]
            while "" not in sub and len(sub) == 1:  # a single path: emit it as one literal run
                (nxt, sub), = sub.items()
                chain.append(nxt)
            alts.append(re.escape("".join(chain)) + emit(sub))
        if not alts:
            return ""
        body = alts[0] if len(alts) == 1 else "(?:" + "|".join(alts) + ")"
        return "(?:" + body + ")?" if "" in node else body

    return re.compile(emit(trie)) if trie else None


def _vault_regex(forms):
    """The whole-vault matcher, with the boundary rule of ``_mask`` for its short forms."""
    long = _trie_regex(f for f in forms if len(f) >= _BOUNDED_UNDER)
    short = _trie_regex(f for f in forms if len(f) < _BOUNDED_UNDER)
    alts = [long.pattern] if long else []
    if short:
        alts.append(f"{_BEFORE}(?:{short.pattern}){_AFTER}")
    return re.compile("|".join(alts)) if alts else None


def _vault_reload(key, root: Path) -> None:
    """Load the needles from the cache dirs ``key`` names (grow-only) and mark it ready. Never raises.
    While it runs, a log line it emits (formatted through the redactor) uses what is loaded."""
    prev = getattr(_LOCAL, "vault_busy", False)
    _LOCAL.vault_busy = True
    try:
        # A form inside a mask's own text would re-mask that mask on every later pass (F3): never a needle.
        skipped: dict = {}
        scanned = {d: {f for tok in toks for f in _forms(tok, tokens=False, skipped=skipped)
                       if len(f) >= _VAULT_MIN_LEN and not any(f in m for m in (VAULT_MASK, MASK))}
                   for d, toks in _vault_needles(root, key).items()}
        with _LOCK:
            for d, forms in scanned.items():  # grow-only per directory, shared by every entry that reads it
                _VAULT_DIR_FORMS[d] = _VAULT_DIR_FORMS.get(d, frozenset()) | forms
            forms = {f: None for d in key for f in _VAULT_DIR_FORMS.get(d, ())}
            entry = _VAULT.get(key) or {}
            old = entry.get("forms") or frozenset()
        merged = set(old) | set(forms)
        if len(merged) > _VAULT_MAX_FORMS:
            _count("vault_cap_reached")
            merged = set(old) | set(list(forms)[:max(0, _VAULT_MAX_FORMS - len(old))])
        rx = entry.get("rx") if merged == set(old) else _vault_regex(merged)
        with _LOCK:
            cur = _VAULT.setdefault(key, {"ready": threading.Event()})
            cur.update(forms=frozenset(merged), rx=rx, max_len=max(map(len, merged), default=0))
        if merged != set(old):
            _log_floor(Counter(("vault", shape) for shape in skipped.values()))
            logger.debug("secret-served: whole-vault mask holds %d value form(s)", len(merged))
    except Exception:
        _count("vault_load_failed")
    finally:
        with _LOCK:
            cur = _VAULT.setdefault(key, {"forms": frozenset(), "rx": None, "max_len": 0, "ready": threading.Event()})
            cur.update(at=time.monotonic(), busy=False)
            cur["ready"].set()
        _LOCAL.vault_busy = prev


_VAULT_FIRST_LOAD_WAIT_S = 10.0


def _vault_key(root: Path) -> tuple:
    """The cache dirs this caller reads (its routed scope's OP_CACHE_DIR first): the entry's key, and what
    a load or a background refresh reads, so a refresh thread never falls back to the launch scope."""
    return tuple(str(d) for d in _cache_dirs(root))


def _vault_entry():
    """The loaded entry for the caller's cache dirs: loaded now on first use (another thread waits for
    that load, bounded), refreshed in the background once stale. None when the guard is off or the root
    cannot be resolved."""
    try:
        root = _fleet_root()
    except Exception:
        return None
    if guard_off(root):
        return None
    key = _vault_key(root)
    first = stale = False
    with _LOCK:
        entry = _VAULT.get(key)
        if entry is None:
            entry = _VAULT[key] = {"forms": frozenset(), "rx": None, "max_len": 0, "at": float("-inf"), "busy": True,
                                   "ready": threading.Event()}
            first = True
        elif not entry.get("busy") and time.monotonic() - entry.get("at", float("-inf")) > _VAULT_REFRESH_S:
            entry["busy"] = stale = True
    if first:
        _vault_reload(key, root)
    elif stale:
        threading.Thread(target=_vault_reload, args=(key, root), name="vault-mask-refresh", daemon=True).start()
    elif not entry["ready"].is_set() and not getattr(_LOCAL, "vault_busy", False):
        entry["ready"].wait(_VAULT_FIRST_LOAD_WAIT_S)
    with _LOCK:
        return _VAULT.get(key)


def start_vault_refresh() -> None:
    """Gateway start: load the launch scope's whole-vault mask now, off the event loop. A routed profile
    with its own OP_CACHE_DIR loads its entry on first use."""
    threading.Thread(target=_vault_entry, name="vault-mask-load", daemon=True).start()


def redact_vault_values(text: str) -> str:
    """Exact mask of every whole-vault form (``_vault_regex``); ``text`` itself (same object) when none occurs."""
    if not isinstance(text, str) or len(text) < _VAULT_MIN_LEN:
        return text
    entry = _vault_entry()
    rx = entry.get("rx") if entry else None
    if rx is None:
        return text
    out, n = rx.subn(VAULT_MASK, text)
    return out if n else text


def vault_max_len() -> int:
    """Longest whole-vault form loaded for the current fleet root (0: none or not loaded yet)."""
    try:
        entry = _VAULT.get(_vault_key(_fleet_root()))
    except Exception:
        return 0
    return int(entry.get("max_len") or 0) if entry else 0


# ── The known secret values of this host, the same for every process (t_a8b33652) ────────────────────
# What kanban egress refuses for good. Not the live masks: those hold whatever THIS session was served, usernames and
# short labels included, so the answer changed with the asking process. A value counts here only when the vault's own
# policy (agent.secret_needles) calls it a secret: a paged class and a token of MIN_LEN or more chars, prose noise off.
# ``unknown`` is not a paged class. Asked for every text, so a call stats the table and the store directories only (a
# new or replaced record or list changes its directory); each file (a row appended to a list) once a second.
_PAGE_CLASS = "page-secret"  # a value born on a web page (hermes-home scripts/lib/served_register.py)
_STORES_FILES_S = 1.0
# (fleet root, cache dirs) -> (directory stats, file stats, monotonic, (compiled matcher | None, {form: class}),
#                              {path of every record a served row names: its stat})
_STORES: dict = {}


def _stat_all(paths) -> tuple:
    out = []
    for p in paths:
        with contextlib.suppress(FileNotFoundError):  # absent, or replaced since the listing
            st = os.stat(p)
            out.append((str(p), st.st_mtime_ns, st.st_size, st.st_ino))
    return tuple(sorted(out))


def _record_stat(path: str):
    """What tells one state of a served row's record from the next (None: not there). Not through a link, like the
    read."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_ctime_ns, st.st_size, st.st_ino


def _served_needles(root: Path, dirs: tuple, records: dict, cfg: dict):
    """(token, class) of every value served to any session, by the class of its row. A row whose record is gone has
    no value to look for; a list, a row or a record that is there and cannot be read raises. Each record's stat, taken
    before it is read, goes in ``records``: a row may name one outside every cache directory."""
    from agent import secret_needles as sn
    ledgers, seen = root / "state" / "secret-served", set()
    try:
        names = sorted(os.listdir(ledgers))   # not glob: it reads a directory it may not list as an empty one
    except FileNotFoundError:
        names = []                            # nothing was served on this host yet
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        for line in (ledgers / name).read_bytes().decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            cls = row.get("class")
            if cls not in (*sn.PAGED, _PAGE_CLASS):
                continue
            paths = _record_paths(dirs, row)
            if (cls, paths) in seen:
                continue
            seen.add((cls, paths))
            for p in paths:
                records.setdefault(p, _record_stat(p))
            value = next((v for v in (_read_record_value(p, quiet=True) for p in paths) if v is not None), None)
            if value is None:
                if not paths or any(os.path.lexists(p) for p in paths):
                    raise ValueError("unreadable served record")
                continue
            if cls != _PAGE_CLASS:
                yield from ((tok, cls) for tok in sn.needle_tokens(value, cls, cfg))
                continue
            # The registered value counts whole. Its lines, and its words when it holds a digit (_load), are page text:
            # prose, so a date or a plain word among them is noise (on 2026-12-22 one date refused 4 live comments).
            words = value.split() if any(ch.isdigit() for ch in value) else ()
            parts = {ln.strip() for ln in (*value.splitlines(), *words) if not sn._noise(ln.strip())}
            yield from ((p, cls) for p in sorted({value.strip()} | parts) if len(p) >= sn.MIN_LEN)


def _stores_needles(root: Path, dirs: tuple, records: dict) -> tuple:
    from agent import secret_needles as sn
    cfg, ok = sn.load_classes(root)
    if not ok:  # without the table no field has a class, so nothing would count
        raise ValueError("unreadable class table")
    dirs = tuple(d for d in dirs if d.is_dir())
    if not dirs:
        raise FileNotFoundError("no op cache on this host")
    forms: dict = {}
    for d in dirs:
        needles, bad = sn.build_needles(d, cfg)
        if bad:
            raise ValueError("unreadable op-cache record")
        for tok, cls in needles.items():
            if cls in sn.PAGED:
                forms.update((f, cls) for f in _written(tok) if f not in forms)
    # whole: _forms would split a page's text into its noise lines again
    for tok, cls in _served_needles(root, dirs, records, cfg):
        forms.update((f, cls) for f in _written(tok) if f not in forms)
    return _trie_regex(forms), forms


def known_needles():
    """(compiled matcher | None, {form: class}) of every known secret value of this host; None when that cannot be
    told (guard off, no op cache or class table here, an unreadable record). Never raises."""
    prev = getattr(_LOCAL, "busy", False)
    _LOCAL.busy = True  # a log line emitted while loading uses what is cached
    try:
        root = _fleet_root()
        if (root / "state" / "secret-guard-off").exists():
            return None
        # the fleet cache too, whatever OP_CACHE_DIR the asking process has
        dirs = tuple(dict.fromkeys((*_cache_dirs(root), root / "secrets" / "op-cache")))
        ledgers, key = root / "state" / "secret-served", (str(root), dirs)
        top = _stat_all((root / "config" / "secret-classes.json", ledgers, *dirs))
        with _LOCK:
            held = _STORES.get(key)
        if held is None or held[0] != top or time.monotonic() - held[2] >= _STORES_FILES_S:
            now, files = time.monotonic(), _stat_all(p for d in (ledgers, *dirs) for p in d.glob("*.json*"))
            same = (held is not None and held[0] == top and held[1] == files
                    and all(_record_stat(p) == st for p, st in held[4].items()))
            records = held[4] if same else {}
            held = (top, files, now, held[3] if same else _stores_needles(root, dirs, records), records)
            with _LOCK:
                _STORES[key] = held
        return held[3]
    except Exception:
        _count("stores_unreadable")
        return None
    finally:
        _LOCAL.busy = prev
