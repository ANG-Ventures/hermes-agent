"""Platform scope rules for configured toolsets."""

from typing import Set


# Toolsets without a restriction entry are available on every platform.
_TOOLSET_PLATFORM_RESTRICTIONS = {"discord": {"discord"}, "discord_admin": {"discord"}}
# session_model switches a messaging chat's route. Its check_fn reads "a gateway runs in this process", which since
# v0.23.0 is also true for the owner's local sessions, so the scope is stated here (they have /model and /reasoning).
_LOCAL_PLATFORMS = {"cli", "tui", "desktop", "acp"}


def toolset_allowed_for_platform(ts_key: str, platform: str) -> bool:
    """Return whether ``ts_key`` is available on ``platform``."""
    if ts_key == "session_model":
        return platform not in _LOCAL_PLATFORMS
    allowed: set[str] | None = _TOOLSET_PLATFORM_RESTRICTIONS.get(ts_key)
    return allowed is None or platform in allowed
