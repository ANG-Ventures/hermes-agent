"""Fork: the old core name of the Spotify login, forwarded to the ``spotify`` plugin that now owns it.

The fleet's casting scripts (hermes-home ``scripts/media/spotify_*.py``) call
``hermes_cli.auth.resolve_spotify_runtime_credentials`` from the runtime interpreter, where no plugin is
loaded. The login itself did not move: the plugin reads ``providers.spotify`` in ``auth.json`` as core did.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from hermes_cli.auth_constants import AuthError


def _plugin_auth_file() -> Path | None:
    """The installed plugin's auth module: the active home's, else the root home's, whose login a profile inherits."""
    from hermes_constants import get_default_hermes_root, get_hermes_home

    for home in (get_hermes_home(), get_default_hermes_root()):
        path = Path(home) / "plugins" / "spotify" / "spotify_auth.py"
        if path.is_file():
            return path
    return None


def resolve_spotify_runtime_credentials(**kwargs: Any) -> dict[str, Any]:
    """The plugin's ``resolve_runtime_credentials`` (same arguments and result as core's old function)."""
    from hermes_cli.plugins import _get_disabled_plugins

    path = _plugin_auth_file()
    if path is None or "spotify" in _get_disabled_plugins():
        fix = "install spotify" if path is None else "enable spotify"
        raise AuthError(f"Spotify moved out of core into the 'spotify' plugin. Run `hermes plugins {fix}`.",
                        provider="spotify", code="spotify_plugin_missing")
    spec = importlib.util.spec_from_file_location("_hermes_spotify_auth", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.resolve_runtime_credentials(**kwargs)
