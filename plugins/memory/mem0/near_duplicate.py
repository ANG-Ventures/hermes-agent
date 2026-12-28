"""When a background-review fact is a repeat of the closest stored one (mem0.json ``dedup_cosine_threshold``,
``review_keep_new_specifics``)."""

from __future__ import annotations

import re
from typing import Any, Mapping

DEFAULT_THRESHOLD = 0.95
# What names one thing: an address, a mail address, a compound id with a digit, a long hex id. Every number counts by itself.
_IDENTIFIER = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}|[a-z0-9]+(?:[.\-_][a-z0-9]+)+|\b[0-9a-f]{8,}\b")
_NUMBER = re.compile(r"\d+")


def specifics(text: str) -> set[str]:
    text = text.lower()
    return {t for t in _IDENTIFIER.findall(text) if "@" in t or _NUMBER.search(t)} | set(_NUMBER.findall(text))


def threshold(config: Mapping[str, Any]) -> float:
    try:
        return float(config.get("dedup_cosine_threshold", DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def is_repeat(fact: str, stored: str, score: float, config: Mapping[str, Any], *, keep_new_specifics: bool) -> bool:
    """Cosine cannot see one new port or id in a long sentence, and a refused reviewer does not come back with it."""
    return score >= threshold(config) and not (keep_new_specifics and specifics(fact) - specifics(stored))
