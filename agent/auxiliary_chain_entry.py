"""One fallback entry as a route whose key belongs to its endpoint."""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Providers whose profile picks the endpoint from the key's prefix (``ProviderProfile.runtime_base_url``).
_ENDPOINT_BY_KEY_PREFIX = frozenset({"kimi-coding", "kimi-coding-cn"})


class _NoEndpointForKey(Exception):
    """No endpoint is known for this key; the entry is skipped."""


def _is_stored_key(pconfig: Any, key: str) -> bool:
    """*key* is the one the provider's own env variables hold now: the first usable one, as the router reads them."""
    from hermes_cli.auth import has_usable_secret
    from hermes_cli.config import get_env_value_prefer_dotenv

    held = (str(get_env_value_prefer_dotenv(name) or "").strip() for name in pconfig.api_key_env_vars)
    return key == next(filter(has_usable_secret, held), None)


def _provider_own_url(name: str, key: str) -> Optional[str]:
    """Built-in provider *name*'s own endpoint for *key*, or None to leave it to the router."""
    from agent import auxiliary_client as aux

    if name in _ENDPOINT_BY_KEY_PREFIX or name == "zai":
        from hermes_cli.auth import PROVIDER_REGISTRY, provider_env_base_url, resolve_provider_base_url
        pconfig = PROVIDER_REGISTRY[name]
        env_url = provider_env_base_url(pconfig)
        if name == "zai" and not env_url:
            from hermes_cli.auth_zai_kimi import detected_zai_endpoint
            if known := detected_zai_endpoint(key):
                return known
            if _is_stored_key(pconfig, key):
                return None  # the router detects the stored key's own endpoint
            raise _NoEndpointForKey
        return resolve_provider_base_url(name, key, pconfig.inference_base_url, env_url)
    return {"openrouter": aux.OPENROUTER_BASE_URL, "anthropic": aux._ANTHROPIC_DEFAULT_BASE_URL}.get(name)


def _pair(entry: dict[str, Any], key: Any, label: str) -> Optional[dict[str, Any]]:
    """``entry`` carrying ``key`` and the endpoint that key belongs to; None when no endpoint is known for it."""
    from agent import auxiliary_client as aux

    if not key:
        return entry
    base_url = str(entry.get("base_url") or "").strip()
    provider = str(entry.get("provider") or "").strip().lower()
    # As the router does: a provider with its own branch (OpenRouter) never reads ``providers:``; for the
    # others an entry there, under the raw or canonical name, supplies its own URL.
    name = aux._normalize_aux_provider(provider)
    named = name not in aux._EXPLICIT_PROVIDER_BRANCHES and (
        aux._named_custom_provider_present(provider) or aux._named_custom_provider_present(name))
    try:
        # A callable key is a main runtime's token provider, not a key with an endpoint of its own.
        own_url = base_url or (None if named or callable(key) else _provider_own_url(name, key))
    except _NoEndpointForKey:
        logger.warning("%s (%s/%s) skipped: it has its own key and no base_url, and no endpoint is known for that "
                       "key. Fix: add base_url to the entry.", label, provider, entry.get("model") or "default")
        return None
    return {**entry, "api_key": key, **({"base_url": own_url} if own_url else {})}


def pair_entry_key(entry: dict[str, Any], label: str) -> Optional[dict[str, Any]]:
    """``entry`` with its own key resolved (inline or ``key_env``) and that key's endpoint as ``base_url``, or None
    when it must be skipped (logged).

    A credential is only sent to the endpoint it was resolved with, so every path that builds a route from a
    fallback entry reads the key here (lint rule HX020). Left to the routers, a keyed OpenRouter or Anthropic entry
    without a URL gets the URL of a pool credential or of the main model, and a keyed Kimi or Z.AI entry the endpoint
    of the stored key. An entry without a key, or whose provider has one fixed endpoint or a ``providers:`` entry,
    gets no URL added.
    """
    from agent import auxiliary_client as aux

    return _pair(entry, aux._fallback_entry_api_key(entry), label)


# Stands in for a task block's key that must not be sent: no client is built for it. A string on purpose. The key
# normalizer reads any other object as "no key", so a path that missed it would send the stored key instead.
NO_ENDPOINT_KEY = "no-endpoint-known-for-this-key"


def pair_task_key(task: Optional[str], provider: str, model: Optional[str], base_url: Optional[str],
                  key: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``(base_url, api_key)`` of an ``auxiliary.<task>`` block by the rule of :func:`pair_entry_key`; the key is
    :data:`NO_ENDPOINT_KEY` when the block must be skipped.

    Only for the block's OWN key. Stored, pool and main-runtime keys also reach the routers without the URL of their
    row; pairing one of those here would send a relay's key to the provider's public address. ``vision`` is left
    alone: its resolver drops a key that has no URL.
    """
    if not key or task == "vision":
        return base_url, key
    route = pair_entry_key({"provider": provider, "model": model, "base_url": base_url, "api_key": key}, f"auxiliary.{task}")
    return (None, NO_ENDPOINT_KEY) if route is None else (route.get("base_url"), route["api_key"])


def no_endpoint_message(task: Optional[str], provider: str, key: Any) -> str:
    """Why a skipped task block has no client; empty for any other key."""
    if key is not NO_ENDPOINT_KEY:
        return ""
    return (f"auxiliary.{task} has its own key for '{provider}' and no base_url, and no endpoint is known for that key. "
            f"Fix: add base_url, or add a fallback_chain entry on another provider.")


def own_route_entry(entry: dict[str, Any], label: str) -> Optional[dict[str, Any]]:
    """:func:`pair_entry_key` for a summary fallback, which is also skipped when it gives a built-in provider a
    ``base_url`` without a key: that provider's stored credential would go to the entry's URL. Keyless ``custom``
    and local-server entries send no stored provider credential and are kept, as is a ``providers:`` entry, whose
    key the user configured.
    """
    from agent import auxiliary_client as aux

    if entry.get("transport") and not entry.get("api_mode"):
        entry = {**entry, "api_mode": entry["transport"]}  # the spelling the retries pass on
    try:
        key = aux._fallback_entry_api_key(entry)
    except Exception:  # health: allow BLE001 -- an unreadable key is no key; the rule below still applies
        logger.debug("%s: api key resolution failed", label, exc_info=True)
        key = None
    if key:
        return _pair(entry, key, label)
    provider = str(entry.get("provider") or "").strip().lower()
    if (str(entry.get("base_url") or "").strip() and provider not in aux._LOCAL_SERVER_ALIASES
            and aux._builtin_provider_present(provider)):
        logger.warning(
            "%s (%s) skipped: it sets base_url without a usable api_key/key_env, and %s's own credential "
            "is not sent to another endpoint. Add a key, or remove base_url.", label, provider, provider)
        return None
    return entry
