"""Which chat a control-socket request (``wake``, ``note``) is for."""
from __future__ import annotations

from typing import Any, NamedTuple


class AddressRefused(ValueError):
    """The request names no chat this gateway can reach; ``str()`` is the caller's reason."""


class ControlAddress(NamedTuple):
    platform: Any
    adapter: Any
    sub: dict       # the origin fields ``GatewayRunner._build_wake_source`` reads
    profile: str    # "" when the request names none


def control_address(runner: Any, params: dict) -> ControlAddress:
    """``params``: platform, chat_id, chat_type, text (required); thread_id, user_id, user_id_alt, scope_id, profile;
    transport_profile, when the bot in that chat belongs to another profile than the one that runs its turns."""
    from gateway.config import Platform
    from gateway.wake import adapter_supports_push

    platform_str = str(params.get("platform") or "").strip().lower()
    chat_id = str(params.get("chat_id") or "").strip()
    chat_type = str(params.get("chat_type") or "").strip()
    profile = str(params.get("profile") or "").strip()
    if not platform_str or not chat_id or not str(params.get("text") or "").strip():
        raise AddressRefused("platform, chat_id and text are required")
    if not chat_type:
        # A guessed chat_type keys a different session shape (DM vs
        # group) and wakes a phantom; the caller must know it.
        raise AddressRefused("chat_type is required")
    try:
        platform = Platform(platform_str)
    except ValueError:
        raise AddressRefused(f"unknown platform {platform_str!r}") from None
    bot = str(params.get("transport_profile") or "").strip() or profile
    adapter = runner._kanban_route_adapter(platform_str, None if bot in ("", "default") else bot)
    if adapter is None:
        raise AddressRefused(f"no connected {platform_str} adapter for profile {bot or 'default'}")
    if not adapter_supports_push(adapter):
        raise AddressRefused(f"{platform_str} adapter cannot push a wake turn")
    sub = {"chat_id": chat_id, "chat_type": chat_type,
           **{name: str(params.get(name) or "").strip() for name in ("thread_id", "user_id", "user_id_alt", "scope_id")}}
    return ControlAddress(platform, adapter, sub, profile)


def with_workspace(runner: Any, adapter: Any, sub: dict) -> dict:
    """*sub* with the Slack workspace that only the adapter knows, in row mode. The contention gate and the lookup both
    take it from here: a profile route on the workspace then gives both the same profile."""
    from gateway.kanban_home_link import wake_mode
    from gateway.kanban_watchers_notifier import _wake_scope_id

    if wake_mode(runner)[0] != "on":
        return sub
    return {**sub, "scope_id": sub["scope_id"] or _wake_scope_id(adapter, sub)}
