"""Which keys are a fallback entry's (or an ``auxiliary`` task block's) own, for the credential refreshes.

A refresh may replace a key only if the key came from the place that refresh reads. ``pair_entry_key`` notes every key
an entry brings itself; the ``.env`` and Anthropic refreshes ask :func:`is_entry_key` about the key in use. Asked by
value, not by a marker on the agent: an agent built from a copied runtime (review fork, child) loses a marker.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

logger = logging.getLogger(__name__)

# (profile home, credential source, sha256 of the key); never the key, never persisted. Its size is the number of distinct entry keys this
# process has resolved per source, and ``set.add`` / ``set.discard`` are atomic, so it needs no lock.
_ENTRY_KEYS: set[tuple[str, str, str]] = set()


def _key_id(key: str, source: str) -> tuple[str, str, str]:
    from hermes_constants import hermes_home_key
    return hermes_home_key(), source, hashlib.sha256(key.encode()).hexdigest()


def _route_entry(provider: str, requested_provider: str) -> dict[str, Any] | None:
    """The ``providers:`` entry a route runs on, found by its spelling as ``resolve_runtime_provider`` finds it."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.runtime_provider import _get_named_custom_provider
    try:
        return _get_named_custom_provider(requested_provider or provider or "", resolve_credentials=False)
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- an unreadable config names no entry
        logger.debug("providers: entry for %s could not be read", requested_provider or provider, exc_info=True)
        return None


def credential_source(provider: str, requested_provider: str = "") -> str:
    """Whose stored credential a route uses: ``custom:<name>`` for a ``providers:`` entry, else the canonical provider.

    The same answer for a fallback entry's ``provider`` and for an agent on that entry, which holds the entry's
    spelling in ``requested_provider``.
    """
    from agent.auxiliary_client import _normalize_aux_provider
    from hermes_cli.providers import custom_provider_slug

    if entry := _route_entry(provider, requested_provider):
        return custom_provider_slug(str(entry.get("name") or ""), str(entry.get("provider_key") or ""))
    return _normalize_aux_provider((requested_provider or provider) if provider == "custom" else provider)


def stored_env_credential(provider: str, requested_provider: str = "") -> tuple[str, dict[str, Any] | None]:
    """What the ``.env`` refresh reads for a route: ``(key, entry)``. The key is the ``key_env`` of the ``providers:``
    entry the route runs on, or with ``entry`` None the first set variable of a registry API-key provider. An entry
    that names no credential of its own runs on the built-in's. The key is empty when nothing is stored."""
    from agent.auxiliary_client import _normalize_aux_provider
    from agent.credential_pool import get_env_prefer_dotenv
    from agent.custom_entry_pool import entry_declares_credential
    from hermes_cli.auth import PROVIDER_REGISTRY

    entry = _route_entry(provider, requested_provider)
    if entry and (provider == "custom" or entry_declares_credential(entry)):
        key_env = str(entry.get("key_env") or "").strip()
        return (get_env_prefer_dotenv(key_env).strip() if key_env else ""), entry
    pconfig = PROVIDER_REGISTRY.get(provider) or PROVIDER_REGISTRY.get(_normalize_aux_provider(provider))
    if pconfig and getattr(pconfig, "auth_type", "") == "api_key":
        # First non-empty env var wins (lazy: later vars are not read).
        return next((k for k in (get_env_prefer_dotenv(v).strip() for v in pconfig.api_key_env_vars or ()) if k), ""), None
    return "", None


def stored_anthropic_key() -> str:
    """The credential ``resolve_anthropic_token`` starts from, in its order, without its side effects.

    It cannot renew a login: the pool rows are a detached snapshot (``anthropic_usage_rows``: no refresh, no write) and
    the Claude Code login is only read. An expired login still answers with its own token: a key equal to it is that login.
    """
    from agent import anthropic_credentials as auth
    from agent.allowance.anthropic import anthropic_usage_rows
    from agent.credential_pool_selection import eligible_pool_entries

    return auth.select_anthropic_fallback(
        lambda: auth._anthropic_pool_token_from_entries(eligible_pool_entries(anthropic_usage_rows()), skip_borrowed=True),
        lambda creds: (creds or {}).get("accessToken"),
    ) or ""


def is_stored_anthropic_key(key: str) -> bool:
    try:
        return key == stored_anthropic_key()
    except Exception:  # health: allow BLE001 -- an unreadable store must not cost the route its working key
        logger.debug("stored Anthropic key could not be read", exc_info=True)
        return False


def _is_stored_key(key: str, provider: str, requested_provider: str) -> bool:
    """Whether ``key`` is what the refresh of this route reads now."""
    if credential_source(provider, requested_provider) == "anthropic":
        return is_stored_anthropic_key(key)
    try:
        return key == stored_env_credential(provider, requested_provider)[0]
    except Exception:  # health: allow BLE001 -- as above
        logger.debug("stored key for %s could not be read", provider, exc_info=True)
        return False


def note_entry_key(key: Any, provider: str, requested_provider: str = "") -> None:
    """Remember ``key`` as an entry's own on this route's source, unless it is also what that source's refresh reads
    now: one value that is both keeps following Settings edits and login rotation. Notes of other sources are not
    touched."""
    if isinstance(key, str) and key:  # a callable is a main runtime's token provider
        stored = _is_stored_key(key, provider, requested_provider)
        (_ENTRY_KEYS.discard if stored else _ENTRY_KEYS.add)(_key_id(key, credential_source(provider, requested_provider)))


def is_entry_key(key: Any, provider: str, requested_provider: str = "") -> bool:
    """Whether ``key`` is an entry's own on this route's source, so a refresh from the stored credentials must not
    replace it."""
    return bool(_ENTRY_KEYS) and isinstance(key, str) and bool(key) and (
        _key_id(key, credential_source(provider, requested_provider)) in _ENTRY_KEYS)
