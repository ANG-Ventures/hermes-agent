"""Where a loopback-only relay lane's base URL is set: its environment variable, or config.yaml.

For ``relay_headers``: the guard asks which entry a name selects, and which lane an address belongs to when a route has
no name; its refusal names the setting to change.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator

from agent.fork_ext import relay_headers as rh

logger = logging.getLogger(__name__)


def _variable_of(lane) -> str:
    from providers import get_provider_profile

    return next((v for v in getattr(get_provider_profile(lane), "env_vars", ()) if v.endswith("_BASE_URL")),
                lane.upper().replace("-", "_") + "_BASE_URL")


def _variable_origin(lane) -> str:
    from agent.secret_scope import UnscopedSecretError, get_secret_str

    try:
        return rh._relay_origin(get_secret_str(_variable_of(lane), ""))
    except UnscopedSecretError:   # no profile bound: there is no variable to read here
        return ""


def _config_endpoints() -> Iterator[tuple[str, str, str]]:
    """``(config key, entry name, origin)`` of every endpoint config.yaml names."""
    from hermes_cli.config import load_config_readonly

    try:
        config = load_config_readonly() or {}
    except Exception:  # health: allow BLE001 -- a config that cannot be read names no lane; the registry still does
        logger.debug("could not read config.yaml for the relay lanes' addresses", exc_info=True)
        return
    keyed, listed, model = config.get("providers"), config.get("custom_providers"), config.get("model")
    blocks = [(f"providers.{key}", key, entry) for key, entry in (keyed.items() if isinstance(keyed, dict) else ())]
    blocks += [("custom_providers", e.get("name"), e) for e in (listed if isinstance(listed, list) else ())
               if isinstance(e, dict)]
    blocks += [("model", model.get("provider"), model)] if isinstance(model, dict) else []
    for path, name, entry in blocks:
        for field in ("base_url", "url", "api") if isinstance(entry, dict) else ():
            if origin := rh._relay_origin(entry.get(field)):
                yield f"{path}.{field} in config.yaml", rh._own_name(name), origin


def entry_named(name) -> tuple[str, str]:
    """``(key, origin)`` of the config.yaml entry a request for ``name`` runs, else ``("", "")``. The resolver's own
    match, so an entry picked by its display name answers with its ``providers:`` key. Reads no credential."""
    from hermes_cli.runtime_provider import _get_named_custom_provider

    try:
        entry = _get_named_custom_provider(name, resolve_credentials=False)
    except Exception:  # health: allow BLE001 -- as in _config_endpoints: the names and the registry still guard
        logger.debug("could not look a provider entry up in config.yaml", exc_info=True)
        return "", ""
    return (entry.get("provider_key") or entry["name"], rh._relay_origin(entry["base_url"])) if entry else ("", "")


def lane_set_to(origin) -> str:
    """The loopback-only lane whose variable or config entry points at ``origin`` right now, else ``""``."""
    for lane in sorted(rh._LOOPBACK_ONLY_LANES):
        if _variable_origin(lane) == origin:
            return lane
    return next((lane for _key, name, at in _config_endpoints() if at == origin and (lane := rh._guarded_lane(name))), "")


def where_set(lane, base_url) -> str:
    """The setting that gave ``lane`` this ``base_url``: its variable or a config key; both when neither is found."""
    var, origin = _variable_of(lane), rh._relay_origin(base_url)
    if origin and _variable_origin(lane) == origin:
        return var
    return next((key for key, name, at in _config_endpoints() if origin and at == origin and rh._guarded_lane(name) == lane),
                f"{var} (or the base_url configured for this provider)")
