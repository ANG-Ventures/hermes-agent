"""Fork: the voice client's ``cache_scope`` and ``system_context`` params, normalized. Apart from ``server``
because importing that module points the process's stdout at stderr, and the gateway and the CLI read these too.
"""
from typing import Any


def _declared_cache_scope_param(raw) -> str | None:
    """session.create ``cache_scope`` -> ``declared:<value>`` (<=96 printable chars) or None."""
    if not isinstance(raw, str):
        return None
    value = "".join(ch for ch in raw.strip() if ch.isprintable() and not ch.isspace())[:96]
    return f"declared:{value}" if value else None


TURN_SYSTEM_CONTEXT_MAX_CHARS = 2000


def _turn_system_context(raw: Any) -> str:
    """Normalize prompt.submit ``system_context``: a bounded string, else "".

    Non-strings are ignored rather than stringified so a stray object can
    never land in the system prompt.
    """
    if not isinstance(raw, str):
        return ""
    from hermes_cli.input_sanitize import sanitize_user_prompt_text

    return sanitize_user_prompt_text(raw).strip()[:TURN_SYSTEM_CONTEXT_MAX_CHARS]


def _with_turn_system_context(base: str | None, context: str) -> str | None:
    """The ephemeral system prompt for one turn carrying caller metadata.

    prompt.submit ``system_context`` is metadata the MODEL needs (which room
    a voice turn came from) but the user did not say. Putting it in the user
    text makes models mirror it back; the system prompt does not. It is
    appended after the profile's own ephemeral prompt (never replacing it)
    and only for the duration of the turn, so the cached base system prompt
    and the persisted transcript are untouched.

    Prompt caching: the context lands in the system message, so a client must
    keep it byte-stable for the life of a session (the clanker voice client
    binds each warm session to one room, so its value never changes within a
    session). Varying it turn to turn would re-bill the prefix every turn.
    """
    if not context:
        return base
    return f"{base}\n\n{context}" if base else context
