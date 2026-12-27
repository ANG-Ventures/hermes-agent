"""Masking a credential this host does not hold, from a salted digest of it (docs/secret-masking-by-value.md).

A worker's agent loop on a pool host can print a file of the board's host over ssh, and the values of that file are not
sent there. Its stub sends keyed BLAKE2b digests instead, with a random salt per run that is never written to disk. Only
a value that cannot be guessed from its digest is sent (:func:`digestable`). A text is matched at token boundaries: a
value glued to a letter or digit, a part of one, and an encoded one are not found.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

MIN_CHARS = 24
MIN_DISTINCT = 10
# What a credential is written with. A quote, space, comma, bracket or backslash ends the run a value can lie in.
_RUN_RE = re.compile(r"[A-Za-z0-9_.~+/=:@%-]{" + str(MIN_CHARS) + ",}")
_NOT_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")
# Where a value can begin: not after a letter or digit, unless those end a JSON escape (``\n``, ``\u0022``).
_START_RE = re.compile(r"(?<![A-Za-z0-9])|(?<=\\[nrt])|(?<=\\u[0-9A-Fa-f]{4})")


@dataclass(frozen=True)
class _Digests:
    salt: bytes
    by_size: tuple[tuple[int, frozenset[str]], ...]      # longest first


_BY_HOME: dict[str, _Digests] = {}


def digestable(text: str) -> bool:
    """Whether *text* has the length and variety that make guessing it from a digest impractical."""
    return (_RUN_RE.fullmatch(text) is not None and len(set(text)) >= MIN_DISTINCT
            and any(char.isalpha() for char in text) and any(char.isdigit() for char in text))


def _digest(salt: bytes, text: str) -> str:
    return hashlib.blake2b(text.encode(), key=salt, digest_size=16).hexdigest()


def make_digests(values: Iterable[str]) -> dict:
    """What is sent for *values*: a new salt, and the digests by value length. A weak value is left out."""
    salt = secrets.token_bytes(32)
    sizes: dict[str, list[str]] = {}
    for value in values:
        if digestable(value):
            sizes.setdefault(str(len(value)), []).append(_digest(salt, value))
    return {"salt": salt.hex(), "sizes": sizes}


def hold_digests(home: str, sent: dict) -> None:
    """Mask what *sent* (``make_digests``) stands for, for the home key *home*."""
    sizes = sorted(((int(size), frozenset(digests)) for size, digests in sent["sizes"].items()), reverse=True)
    _BY_HOME[home] = _Digests(bytes.fromhex(sent["salt"]), tuple(sizes))


def redact_digests(home: str, text: str, mask: str) -> str:
    held = _BY_HOME.get(home)
    if held is None or not held.by_size:
        return text
    out, done = [], 0
    for run in _RUN_RE.finditer(text):
        if digestable(run[0]):  # a run without the variety holds no value that has it
            for start, end in _matches(text, run.start(), run.end(), held):
                out += [text[done:start], mask]
                done = end
    return "".join([*out, text[done:]]) if out else text


def _matches(text: str, low: int, high: int, held: _Digests) -> Iterator[tuple[int, int]]:
    ends = {match.start() for match in _NOT_ALNUM_RE.finditer(text, low, high)} | {high}
    for match in _START_RE.finditer(text, low, high):
        start = match.start()
        if start < low:  # inside the value just found
            continue
        for size, digests in held.by_size:
            if start + size in ends and _digest(held.salt, text[start:start + size]) in digests:
                low = start + size
                yield start, low
                break
