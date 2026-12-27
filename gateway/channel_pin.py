"""What a ``channel_overrides`` entry fixes for its channel: its own ``fallback_providers`` chain and its ``pin``."""

from typing import Any, Optional

from gateway.config import Platform
from hermes_cli.fallback_config import scoped_fallback_chain


def declares_fallback(channel: Any) -> bool:
    """Whether this entry replaces the root fallback chain (``[]``: no fallback)."""
    return isinstance(getattr(channel, "fallback_providers", None), list)


def channel_fallback_chain(channel: Any) -> Any:
    """The chain the entry declares, never the root one; None when it has no usable rung."""
    return scoped_fallback_chain(None, channel.fallback_providers, pinned=True, owner="channel_overrides")


def fallback_chain_for_source(runner: Any, source: Any, session_key: Optional[str] = None) -> Any:
    """The fallback chain of *source*'s turn: its channel's own when declared, else the root chain. A managed
    OAuth session route outranks the channel entirely, so it never looks the channel up. Call it after the
    turn's route was resolved, which loads the session's pick."""
    lookup = getattr(runner, "_channel_override_for", None)
    channel = lookup(source) if lookup is not None and not _on_managed_route(runner, source, session_key) else None
    return channel_fallback_chain(channel) if declares_fallback(channel) else runner._refresh_fallback_model()


def _on_managed_route(runner: Any, source: Any, session_key: Optional[str]) -> bool:
    from gateway.run_turn_prepare import is_managed_pick
    key = runner._resolve_session_key_or_none(source, session_key)
    return bool(key) and is_managed_pick(runner._session_model_override(key))


def is_pinned(channel: Any) -> bool:
    return getattr(channel, "pin", None) is True


def pin_drops(channel: Any, pick: Any) -> bool:
    """Whether the channel's pin makes a turn ignore this saved *pick* (a managed OAuth one still runs)."""
    from gateway.run_turn_prepare import is_managed_pick
    return is_pinned(channel) and not is_managed_pick(pick)


def pick_refusal(runner: Any, source: Any) -> Optional[str]:
    """The one-line refusal of a model pick in a pinned channel, else None. A LOCAL session runs its frozen
    launch policy, which reads no channel model."""
    if source is None or source.platform == Platform.LOCAL:
        return None
    channel = runner._channel_override_for(source)
    if not is_pinned(channel):
        return None
    route = "/".join(p for p in (channel.provider, channel.model) if p) or "the configured default"
    return f"❌ This channel's model is fixed to `{route}` (`channel_overrides` pin); it was not switched."


def ignores_pick(runner: Any, source: Any, session_key: str) -> bool:
    """Whether the session's next turn ignores its saved pick, loaded or not, for the channel's pin."""
    if pick_refusal(runner, source) is None:
        return False
    pick = runner._session_model_override(session_key) or runner._persisted_session_route_identity(session_key).identity
    return pin_drops(runner._channel_override_for(source), pick)


def command_refusal(runner: Any, event: Any) -> Optional[str]:
    """:func:`pick_refusal` for a typed ``/model``; ``/model reset`` only clears a saved pick, so it runs."""
    return None if event.get_command_args().strip().lower() == "reset" else pick_refusal(runner, event.source)
