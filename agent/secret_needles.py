"""Needles of the whole-vault mask (t_68a28e58): which op-cache values are never-print secrets.

A port of hermes-home's ``scripts/lib/secret_classes.py`` (field classes) and ``build_needles`` of
``scripts/secret-leak-sweep.py``, so the live mask and the weekly sweep look for the same tokens. It lives
here, in installed code, because loading the sweep script by path ran Python from a path an agent can
write (Prism 7f16f503bbc6). The only thing read from the fleet root is data: the class table
``<root>/config/secret-classes.json``. A missing, unreadable or malformed table keeps the last good one; with
none ever loaded no field is a needle. Keep this file and those two in step; nothing here logs a value.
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
    for line in value.splitlines():
        for tok in line.split():
            if len(tok) >= MIN_LEN:
                yield tok


def _noise(tok: str) -> bool:
    return bool(NOISE.fullmatch(tok.strip(".,;:!?()[]{}<>\"'`")))


def _notes_needle(tok: str, note: str) -> bool:
    if tok == note.strip() and len(tok) > NOTES_WHOLE_MAX:
        return False
    return len(tok) >= NOTES_MIN and bool(re.search(r"\d", tok)) and bool(re.search(r"[A-Za-z]", tok))


def needle_tokens(value: str, cls: str):
    """The tokens of a value of class ``cls`` that count as the value itself (length, noise and notes rules)."""
    for tok in _tokens(value):
        if "\x00" in tok or re.match(r"(?i)https?://", tok):
            continue
        if cls in PROSE and _noise(tok):
            continue
        if cls == "notes" and not _notes_needle(tok, value):
            continue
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
        for tok in needle_tokens(val, cls):
            if tok not in secret or (cls in PAGED and secret[tok] not in PAGED):
                secret[tok] = cls  # a paged class wins over one the mask leaves out (Prism 687883c02f85)
    return {t: c for t, c in secret.items() if t not in printable}, bad
