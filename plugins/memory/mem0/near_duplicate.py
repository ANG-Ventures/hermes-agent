"""When a background-review fact is a repeat of the closest stored one (mem0.json ``dedup_cosine_threshold``,
``review_keep_new_specifics``)."""

from __future__ import annotations

import re
from typing import Any, Mapping

DEFAULT_THRESHOLD = 0.95
_WORD = re.compile(r"[^\s,;:|()\[\]{}<>\"'`=]+")


def specifics(text: str) -> set[str]:
    """What names one thing: each word with a digit or an @, and each absolute path. Case and a minus sign count."""
    words = (w.lstrip("*~#+").rstrip(".!?*") for w in _WORD.findall(text))
    return {w for w in words if "@" in w or w.startswith("/") or any(c.isdigit() for c in w)}


def threshold(config: Mapping[str, Any]) -> float:
    try:
        return float(config.get("dedup_cosine_threshold", DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def is_repeat(fact: str, stored: str, score: float, config: Mapping[str, Any], *, keep_new_specifics: bool) -> bool:
    """Cosine cannot see one new port or id in a long sentence, and a refused reviewer does not come back with it. So a
    changed value is kept too, unlinked when the call names no ``supersedes``: two dated facts beat one stale one."""
    return score >= threshold(config) and not (keep_new_specifics and specifics(fact) - specifics(stored))
