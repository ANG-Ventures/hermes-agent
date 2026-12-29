"""Runtime counterpart of hermes-home scripts/lib/model_registry_ids.py."""
from __future__ import annotations

import re
from typing import NamedTuple, Optional

from hermes_cli import model_registry


class UnknownSlot(RuntimeError):
    """No current id for the requested slot."""


class ModelRef(NamedTuple):
    lane: Optional[str]
    kind: str  # slot, id, unknown
    name: str
    window: Optional[str]


_ID_SUFFIX = re.compile(r"(?:-20\d{6}|\([a-z]+\)|\[1m\])$")
_CLAUDE_LANE = re.compile(r"(?:hermes-)?claude-[a-z0-9-]+")
_OTHER_LANES = frozenset(("chutes", "cpa", "gemini-bridge", "openai-codex", "openai-elr", "openrouter", "redpill",
                          "refuseless", "spark-ds41f", "spark-glm53", "xai-oauth", "yunwu"))
_WINDOW = "900k"
# Ids served today whose name carries no digit; any other name without one stays "unknown". gemini-bridge serves
# the first, claude-duet the rest.
_DIGITLESS_IDS = frozenset(("orchestrator-argon", "fable-t", "opus-t", "sonnet-t"))


def _split_lane(text: str, provider: str | None) -> tuple[str | None, str]:
    """Keep vendor prefixes unless the caller names that vendor as its provider."""
    prefix, sep, rest = text.partition("/")
    key = prefix.lower()
    if sep and (key == provider or key in _OTHER_LANES or _CLAUDE_LANE.fullmatch(key)):
        return key, rest
    return None, text


def parse_ref(text, provider=None) -> ModelRef:
    """Parse without resolving a slot. Without a view, preserve unrecognized text verbatim."""
    if not isinstance(text, str) or not (provider is None or isinstance(provider, str)):
        raise ValueError(f"model name and provider must be strings, got {text!r}, {provider!r}")
    name, given = text.strip().lower(), (provider or "").strip().lower() or None
    prefix, name = _split_lane(name, given)
    if prefix and given and prefix != given:
        raise ValueError(f"{text!r} names lane {prefix!r}, but the provider is {given!r}")
    lane = prefix or given
    window = None
    if name.endswith("-" + _WINDOW):
        name, window = name[:-len(_WINDOW) - 1], _WINDOW
    if not all(part.strip() for part in name.split("/")):
        raise ValueError(f"no model name in {text!r}")
    slots = model_registry.slot_view()
    bare = _ID_SUFFIX.sub("", name).rpartition("/")[2]
    if name in slots:
        kind = "slot"
    elif name in _DIGITLESS_IDS or (re.search(r"\d", bare) and bare not in slots):
        kind = "id"
    else:
        kind = "unknown"
        if not slots:
            name = text
    return ModelRef(lane, kind, name, window)


def served_id(ref: ModelRef) -> str:
    """Look up the current target, not the target at parse time."""
    if ref.kind == "id":
        return ref.name
    try:
        return model_registry.slot_view()[ref.name]
    except KeyError:
        raise UnknownSlot(f"unknown slot {ref.name!r}") from None


def _id_on_lane(ref: ModelRef) -> str:
    """served_id without ``ref``'s own lane, which a slot's target may carry (``sol: cpa/gpt-6.2-sol``);
    parse_ref has already taken it off a literal. A vendor or another lane in front stays."""
    mid = served_id(ref)
    return mid.removeprefix(f"{ref.lane}/") if ref.kind == "slot" else mid


def same_served(a: ModelRef, b: ModelRef) -> bool:
    """Compare lane and current id, ignoring the window."""
    if a.lane != b.lane or "unknown" in (a.kind, b.kind):
        return False
    return _id_on_lane(a) == _id_on_lane(b)
