"""One ``auxiliary.<task>.fallback_chain`` entry as a route whose key belongs to its endpoint."""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Providers whose profile picks the endpoint from the key's prefix (``ProviderProfile.runtime_base_url``).
_ENDPOINT_BY_KEY_PREFIX = frozenset({"kimi-coding", "kimi-coding-cn"})


def _provider_own_url(name: str, key: str) -> Optional[str]:
    """Built-in provider *name*'s own endpoint for *key*, or None to leave it to the router."""
    from agent import auxiliary_client as aux

    if name in _ENDPOINT_BY_KEY_PREFIX:
        from hermes_cli.auth import PROVIDER_REGISTRY, provider_env_base_url, resolve_provider_base_url
        pconfig = PROVIDER_REGISTRY[name]
        return resolve_provider_base_url(name, key, pconfig.inference_base_url, provider_env_base_url(pconfig))
    return {"openrouter": aux.OPENROUTER_BASE_URL, "anthropic": aux._ANTHROPIC_DEFAULT_BASE_URL}.get(name)


def own_route_entry(entry: dict[str, Any], label: str) -> Optional[dict[str, Any]]:
    """``entry`` with its own key resolved (inline or ``key_env``), or None when it must be skipped.

    A credential is only sent to the endpoint it was resolved with. A built-in provider given a
    ``base_url`` but no key would send that provider's stored credential to the entry's URL, so the
    entry is skipped with one log line. Keyless ``custom`` and local-server entries send no stored
    provider credential and are kept, as is a ``providers:`` entry, whose key the user configured.
    A keyed OpenRouter or Anthropic entry without a URL gets the provider's own: their resolvers would
    otherwise pair the key with the URL of a pool credential or of the main model. A keyed Kimi entry gets
    the endpoint its own key's prefix selects, not the one the stored key's prefix does.
    """
    from agent import auxiliary_client as aux

    if entry.get("transport") and not entry.get("api_mode"):
        entry = {**entry, "api_mode": entry["transport"]}  # the spelling the retries pass on
    try:
        key = aux._fallback_entry_api_key(entry)
    except Exception:  # health: allow BLE001 -- an unreadable key is no key; the rule below still applies
        logger.debug("%s: api key resolution failed", label, exc_info=True)
        key = None
    provider = str(entry.get("provider") or "").strip().lower()
    base_url = str(entry.get("base_url") or "").strip()
    if key:
        # As the router does: a provider with its own branch (OpenRouter) never reads ``providers:``; for the
        # others an entry there, under the raw or canonical name, supplies its own URL.
        name = aux._normalize_aux_provider(provider)
        named = name not in aux._EXPLICIT_PROVIDER_BRANCHES and (
            aux._named_custom_provider_present(provider) or aux._named_custom_provider_present(name))
        own_url = base_url or (None if named else _provider_own_url(name, key))
        return {**entry, "api_key": key, **({"base_url": own_url} if own_url else {})}
    if (base_url and provider not in aux._LOCAL_SERVER_ALIASES
            and aux._builtin_provider_present(provider)):
        logger.warning(
            "%s (%s) skipped: it sets base_url without a usable api_key/key_env, and %s's own credential "
            "is not sent to another endpoint. Add a key, or remove base_url.", label, provider, provider)
        return None
    return entry
