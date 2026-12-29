"""Where a loopback-only relay lane's base URL is set: its environment variable, or config.yaml.

For ``relay_headers``: the guard asks which entry a name selects, and which lane an address belongs to when a route has
no name; its refusal names the setting to change.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from urllib.parse import urlsplit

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


def _config_entries() -> Iterator[tuple[str, object, dict]]:
    """``(config path, name as written, entry)`` of every block of config.yaml that names an endpoint."""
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
    yield from (block for block in blocks if isinstance(block[2], dict))


def _config_endpoints() -> Iterator[tuple[str, str, str]]:
    """``(config key, entry name, origin)`` of every endpoint config.yaml names."""
    for path, name, entry in _config_entries():
        for field in ("base_url", "url", "api"):
            if origin := rh._relay_origin(entry.get(field)):
                yield f"{path}.{field} in config.yaml", rh._own_name(name), origin


def entry_origin(name) -> str:
    """The origin of the enabled config.yaml entry whose own key is ``name``, when it is on this machine, else ``""``.
    Another machine is never a relay lane's address: its reply would name an account nobody vouches for."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.config_providers import is_provider_enabled
    from hermes_cli.runtime_provider_custom import _entry_url

    try:
        entries = list(_config_entries())
    except ConfigBackendUnavailable:   # a SystemExit: recording a call never ends a turn
        return ""
    for path, key, entry in entries:
        if path != "model" and rh._own_name(key) == name and is_provider_enabled(entry) and (
                origin := rh._relay_origin(url := _entry_url(entry))):
            # The host as written: an origin has lost the root dot that makes ``localhost.`` a DNS name.
            return origin if rh._is_loopback_literal(urlsplit(url).hostname) else ""
    return ""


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


def _is_key_of(entry, api_key, variables=()) -> bool:
    """``api_key`` (a string, or a ``key_cmd`` token source) is the key config.yaml's ``entry`` names, or the value of one
    of ``variables``. A token source is compared by its command, never minted."""
    from agent.secret_scope import UnscopedSecretError, get_secret_str

    if callable(api_key):
        return bool(entry.get("key_cmd")) and getattr(api_key, "cache_identity", "") == f"cmd:{entry['key_cmd']}"
    keys = {str(entry.get(field) or "").strip() for field in ("api_key", "apiKey", "api")}   # ``api``: the model block's
    for variable in (*variables, *(entry.get(field) for field in ("key_env", "api_key_env", "keyEnv", "apiKeyEnv"))):
        try:
            keys.add(get_secret_str(variable, "").strip() if variable else "")
        except UnscopedSecretError:   # no profile bound: there is no variable to read here
            pass
    return str(api_key).strip() in keys - {"", "no-key-required"}


def holds_key_of(lane, name, api_key) -> bool:
    """``api_key`` is the caller key of ``lane``, or of the config.yaml entry ``name`` that selected it."""
    from providers import get_provider_profile
    from hermes_cli.runtime_provider import _get_named_custom_provider

    try:
        entry = _get_named_custom_provider(name, resolve_credentials=False) or {}
    except Exception:  # health: allow BLE001 -- as in entry_named
        logger.debug("could not look a provider entry up in config.yaml", exc_info=True)
        entry = {}
    return _is_key_of(entry, api_key, [v for v in getattr(get_provider_profile(lane), "env_vars", ())
                                       if not v.endswith("_BASE_URL")])


def stores_key_of(lane, api_key) -> bool:
    """``api_key`` is a key kept for ``lane`` under any of its names: by a config.yaml entry, or by ``hermes auth add``.
    Each entry that bears such a name is read itself: looking the name up again may select another one, or none.
    Reads the store as it is: no seeding, no refresh. True for a store that cannot be read: the key may be the lane's."""
    from hermes_cli.auth import read_credential_pool

    if holds_key_of(lane, lane, api_key) or any(
            _is_key_of(entry, api_key) for _path, name, entry in _config_entries()
            if any(rh._guarded_lane(rh._own_name(n)) == lane for n in (name, entry.get("name"), entry.get("provider_key")))):
        return True
    key = api_key.strip() if isinstance(api_key, str) else ""
    if not key:
        return False
    try:
        pools = read_credential_pool()
    except OSError:   # logged there
        return True
    return any(
        isinstance(row, dict) and str(row.get("access_token") or "").strip() == key and rh._named_route(slot)[0] == lane
        for slot, rows in pools.items() if isinstance(rows, list) for row in rows)


def lane_set_to(origin) -> str:
    """The loopback-only lane whose variable or config entry points at ``origin`` right now, else ``""``."""
    for lane in sorted(rh._loopback_only_lanes()):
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
