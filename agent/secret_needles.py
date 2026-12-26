"""Needles of the whole-vault mask (t_68a28e58): which op-cache values are never-print secrets.

A port of hermes-home's ``scripts/lib/secret_classes.py`` (field classes) and ``build_needles`` of
``scripts/secret-leak-sweep.py``, so the live mask and the weekly sweep look for the same tokens. It lives
here, in installed code, because loading the sweep script by path ran Python from a path an agent can
write (Prism 7f16f503bbc6). The only thing read from the fleet root is data: the class table
``<root>/config/secret-classes.json``. A missing, unreadable or malformed table keeps the last good one; with
none ever loaded no field is a needle. Keep this file and those two in step; nothing here logs a value.

A value that is a JSON object or array counts by its inner values, never by its keys and punctuation (t_4cf76753):
cut at spaces, ``{"access": "..."}`` made the needle ``{"access":``, which ordinary JSON holds too, and never the
inner secret alone.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

PRINTABLE = "printable"
MIN_LEN = 8
# The classes the sweep lists, pages and masks. ``unknown`` (a field nobody classed) is not one.
PAGED = ("password", "credential", "otp", "notes", "identity", "recovery", "pin", "key", "card")
NOTES_MIN, NOTES_WHOLE_MAX = 12, 64
PROSE = {"notes", "unknown", "card"}
NOISE = re.compile("|".join((
    r"[A-Za-z]+",                                           # a word or a name
    r"[A-Za-z]+(?:[-_][A-Za-z]+)+(?:-\d{1,3})?",            # hyphenated words, host and tool names
    r"[^@\s]+@[^@\s]+",                                     # an email
    r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d+)?(?:/\S*)?",  # a domain or host, maybe a path
    r"[~.]?/?[a-z0-9_.-]+(?:/[a-z0-9_.-]*)+",               # a lower-case file path
    r"\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+Z?)?",                 # an ISO date
    r"\d{1,2}/\d{1,2}/\d{2,4}",                             # a US date
    r"\(?\d{3}\)?[-. ]?\d{3}[-.]\d{4}",                     # a US phone number
    r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}",  # a UUID
)))
_PUNCT = ".,;:!?()[]{}<>\"'`"
_ARMOR = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]+-----")  # a PEM header or footer, no part of the key
# The last word of a JSON key that names a secret though the class table has no name for it: ``db_password``, the
# ``access`` and ``refresh`` of an OAuth file.
_SECRET_KEY = re.compile(r"(?:.* )?(?:pass(?:word|wd|phrase|code)?|pwd|secret|token|credential|(?:api)?key|access|refresh)s?")
# ... and one that only says something about it: token_type, access_token_expires_at, token_endpoint_auth_method.
_ABOUT_KEY = re.compile(r".* (?:type|ur[il]|endpoint|method|name|id|at|in|expiry|expires|version|status|scope)s?")
# authorized_user, user:inference, default_claude_max_20x
_WORDS = re.compile(r"[A-Za-z]+(?:[-_.:/][A-Za-z]+)*(?:[-_.:/]\d{1,3}[a-z]?)?")
# 2026-12-26T12:34:56.789+00:00, and the time alone: "2026-12-26 12:34:56" is cut at its space
_TIME = re.compile(r"(?:\d{4}-\d{2}-\d{2}T)?\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
RECORD = re.compile(r"[0-9a-f]{64}\.json")  # op-cached-read's record name (sha256 of the ref)
MAX_RECORD_BYTES = 1024 * 1024  # secret_served._MAX_RECORD_BYTES: a larger record is skipped and counted


# A missing, unreadable or malformed table (read mid-write too): keep the last good table of that root. With
# none ever loaded, every field is ``unknown``, which the mask leaves out: a failed load never turns
# usernames and emails into needles (operator read of PR 852, F1).
NO_TABLE: dict = {}
_LAST_GOOD: dict = {}
_NAME_LISTS = ("otp_names", "printable_names", "sweep_ignore_names")


def _valid(cfg) -> bool:
    """True when every member the classifier reads has the shape it expects."""
    if not isinstance(cfg, dict):
        return False
    # A member that is present must have its shape: the readers default only an ABSENT key, so an explicit
    # null would raise there and skip the whole cache dir (Prism 5ec982ae2aca).
    if any(cfg.get(k, "") is None for k in ("never_print_names", "label_patterns", "unknown_class", *_NAME_LISTS)):
        return False
    np = cfg.get("never_print_names")
    if np is not None and not (isinstance(np, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                           for k, v in np.items())):
        return False
    for name in _NAME_LISTS:
        v = cfg.get(name)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            return False
    lp = cfg.get("label_patterns")
    if lp is not None and not (isinstance(lp, list) and all(
            isinstance(r, (list, tuple)) and len(r) == 2 and all(isinstance(x, str) for x in r) for r in lp)):
        return False
    uc = cfg.get("unknown_class")
    return uc is None or isinstance(uc, str)


def load_classes(root: Path) -> tuple:
    """(class table under the fleet root, read ok). When missing, unreadable or malformed: the last good
    table of that root, else ``NO_TABLE``."""
    try:
        cfg = json.loads((Path(root) / "config" / "secret-classes.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        cfg = None
    if _valid(cfg):
        _LAST_GOOD[str(root)] = cfg
        return cfg, True
    return _LAST_GOOD.get(str(root), NO_TABLE), False


def _words(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name))
    return " ".join(re.split(r"[\s_\-]+", s.lower())).strip()


def _key(name: str) -> str:
    return _words(name).replace(" ", "")


def classify(field: str, cfg: dict) -> str:
    k = _key(field)
    for name, cls in (cfg.get("never_print_names") or {}).items():
        if k == _key(name):
            return cls
    if k in {_key(x) for x in cfg.get("otp_names", ())}:
        return "otp"
    if k in {_key(x) for x in cfg.get("printable_names", ())}:
        return PRINTABLE
    w = _words(field)
    for pat, cls in cfg.get("label_patterns", ()):
        if re.search(r"(?<![a-z0-9])" + re.escape(_words(pat)), w):
            return cls
    return cfg.get("unknown_class", "unknown")


def ref_class(ref: str, cfg: dict) -> str:
    ref = str(ref)
    if not ref.startswith("op://") or re.search(r"[$`{}*\[\]\\\x00]", ref):
        return "nonliteral"
    path, _, query = ref[len("op://"):].partition("?")
    parts = path.split("/")
    if len(parts) < 3 or not all(parts):
        return "nonliteral"
    if re.search(r"(?:^|&)attribute=t?otp(?:&|$)", query, re.I):
        return "otp"
    return classify(parts[-1], cfg)


def _tokens(value: str):
    for line in _ARMOR.sub("\n", value).splitlines():
        for tok in line.split():
            if len(tok) >= MIN_LEN:
                yield tok


def _noise(tok: str) -> bool:
    return bool(NOISE.fullmatch(tok.strip(_PUNCT)))


def _notes_needle(tok: str, note: str) -> bool:
    if tok == note.strip() and len(tok) > NOTES_WHOLE_MAX:
        return False
    return len(tok) >= NOTES_MIN and bool(re.search(r"\d", tok)) and bool(re.search(r"[A-Za-z]", tok))


def _counts(tok: str, cls: str, value: str) -> bool:
    """The URL, noise and notes rules for one token of ``value``."""
    if "\x00" in tok or re.match(r"(?i)https?://", tok) or (cls in PROSE and _noise(tok)):
        return False
    return cls != "notes" or _notes_needle(tok, value)


class _Number(str):
    """A JSON number, as written."""


def _json(text: str):
    """A JSON object as a tuple of its (key, value) pairs, a repeated key kept; an array as a list; else None."""
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        return json.loads(text, object_pairs_hook=tuple, parse_int=_Number, parse_float=_Number)
    except (ValueError, RecursionError, MemoryError):
        return None


def _key_class(key: str, cfg: dict):
    """The class a JSON key gives its value: its paged class, as a field of that name has; "password" when only its last
    word names a secret; "" when it names none; None under a printable or ignored name, whose value is no secret."""
    cls = classify(key, cfg)
    if cls == PRINTABLE or _key(key) in {_key(x) for x in cfg.get("sweep_ignore_names", ())}:
        return None
    words = _words(key)
    if _ABOUT_KEY.fullmatch(words):
        return ""
    return cls if cls in PAGED else "password" if _SECRET_KEY.fullmatch(words) else ""


def _json_values(doc, cfg: dict, kind: str):
    """(value, the class its key gives it) of every string and number in ``doc``, but those under a printable name. An
    array's items go by the array's key (``kind``: there is none); JSON written inside a string is opened too."""
    stack = [(doc, kind)]  # no recursion: a deeply nested record must not fail the whole load
    while stack:
        node, kind = stack.pop()
        if isinstance(node, tuple):
            stack.extend((v, _key_class(k, cfg)) for k, v in node)
        elif isinstance(node, list):
            stack.extend((v, kind) for v in node)
        elif isinstance(node, str):
            inner = _json(node)
            if inner is not None:
                stack.append((inner, kind))
            elif kind is not None:
                yield node, kind


def _word_like(tok: str) -> bool:
    """Words, a scope, an email, a host, a date or an id, and not a mix of cases and digits as a generated value is."""
    t = tok.strip(_PUNCT)
    if "://" in t or all(re.search(c, t) for c in ("[a-z]", "[A-Z]", r"\d")) or len(re.findall("[a-z][A-Z]", t)) > 2:
        return False  # a URL here may hold a login; the rest looks generated
    return bool(_WORDS.fullmatch(t) or _TIME.fullmatch(t)) or _noise(tok)


def needle_tokens(value: str, cls: str, cfg: dict = NO_TABLE):
    """The tokens of a value of class ``cls`` that count as the value itself (length, noise and notes rules). Of a JSON
    object or array: those of its inner values. Under a key that names a secret (``cfg``: the class table) they count as
    a field of that class does; under any other key a number or a word-like token never does."""
    doc = _json(value)
    if doc is None:
        yield from (tok for tok in _tokens(value) if _counts(tok, cls, value))
        return
    for text, kind in _json_values(doc, cfg, "" if cls in PROSE else cls):
        for tok in _tokens(text):
            if _counts(tok, kind, text) if kind else (
                    _counts(tok, cls, value) and not (isinstance(text, _Number) or _word_like(tok))):
                yield tok


def build_needles(cache_dir: Path, cfg: dict) -> tuple:
    """({token: class} of every never-print cached value, records that could not be read).
    Raises OSError when the cache dir cannot be listed."""
    secret, printable, bad = {}, set(), 0
    ignore = {_key(x) for x in cfg.get("sweep_ignore_names", ())}
    for p in sorted(Path(cache_dir).iterdir()):
        if not RECORD.fullmatch(p.name):
            continue
        try:
            if p.stat().st_size > MAX_RECORD_BYTES:  # never read: a 20 MB record cost a 68 s load (F2)
                bad += 1
                continue
            rec = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            bad += 1
            continue
        if not isinstance(rec, dict):
            bad += 1
            continue
        ref, val = rec.get("ref"), rec.get("value")
        if not isinstance(ref, str) or not isinstance(val, str) or not val:
            continue
        cls = ref_class(ref, cfg)
        field = ref.partition("?")[0].rstrip("/").rpartition("/")[2]
        if cls == PRINTABLE or _key(field) in ignore:
            printable.update(_tokens(val))
            continue
        for tok in needle_tokens(val, cls, cfg):
            if tok not in secret or (cls in PAGED and secret[tok] not in PAGED):
                secret[tok] = cls  # a paged class wins over one the mask leaves out (Prism 687883c02f85)
    return {t: c for t, c in secret.items() if t not in printable}, bad
