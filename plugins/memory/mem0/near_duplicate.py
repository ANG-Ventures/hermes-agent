"""When a background-review fact is a repeat of the closest stored one (mem0.json ``dedup_cosine_threshold``,
``review_keep_new_specifics``)."""

from __future__ import annotations

import re
from typing import Any, Mapping

DEFAULT_THRESHOLD = 0.95
_WORD = re.compile(r"[^\s,;:|()\[\]{}<>\"'`=]+")
# An IPv6 or MAC address (or a time), whole: _WORD cuts it at its colons, and its groups in another order looked the same.
# With its zone (%br-lan). The wildcard counts only as [::], since a bare :: is also a separator in prose.
_COLON_RUN = re.compile(r"\[::\]|(?<![\w:])[0-9a-f]*(?::[0-9a-f]*){2,}(?:\.\d+)*(?!\w)(?:%[\w.-]+)?", re.I)
# An absolute path with its colons: one under a directory named after an address is one path.
_COLON_PATH = re.compile(r"(?<![^\s,;:|()\[\]{}<>\"'`=*~#+])/[^\s,;|()\[\]{}<>\"'`=]+")


def specifics(text: str) -> set[str]:
    """What names one thing: each word with a digit or an @, each absolute path and each address. Case and a minus sign count."""
    words = (w.lstrip("*~#+").rstrip(".!?*") for w in _WORD.findall(text))
    runs = {r.rstrip(".:") for r in _COLON_RUN.findall(text)} - {""}
    paths = {p.rstrip(".!?*:") for p in _COLON_PATH.findall(text) if _COLON_RUN.search(p)}
    return runs | paths | {w for w in words if "@" in w or w.startswith("/") or any(c.isdigit() for c in w)}


def threshold(config: Mapping[str, Any]) -> float:
    try:
        return float(config.get("dedup_cosine_threshold", DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def is_repeat(fact: str, stored: str, score: float, config: Mapping[str, Any], *, keep_new_specifics: bool) -> bool:
    """Cosine cannot see one new port or id in a long sentence, and a refused reviewer does not come back with it. So a
    changed value is kept too, unlinked when the call names no ``supersedes``: two dated facts beat one stale one."""
    return score >= threshold(config) and not (keep_new_specifics and specifics(fact) - specifics(stored))
