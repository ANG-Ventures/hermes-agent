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


def credential_source(provider: str, requested_provider: str = "") -> str:
    """Whose stored credential a route uses: ``custom:<name>`` for a ``providers:`` entry, else the canonical provider.

    The same answer for a fallback entry's ``provider`` and for an agent on that entry, which holds either the entry's
    spelling or ``custom`` plus ``requested_provider``. As the router does: a provider with its own branch (OpenRouter)
    never reads ``providers:``; for the others an entry there, under the raw or canonical name, wins.
    """
    from agent import auxiliary_client as aux
    from hermes_cli.providers import custom_provider_slug
    from hermes_cli.runtime_provider import _get_named_custom_provider

    raw = str((requested_provider if provider == "custom" else "") or provider or "").strip().lower()
    name = aux._normalize_aux_provider(raw)
    if name in aux._EXPLICIT_PROVIDER_BRANCHES:
        return name
    try:
        entry = _get_named_custom_provider(raw, resolve_credentials=False) or _get_named_custom_provider(
            name, resolve_credentials=False)
    except Exception:  # health: allow BLE001 -- an unreadable config names no entry, as for the router
        logger.debug("providers: entry for %s could not be read", raw, exc_info=True)
        return name
    return custom_provider_slug(str(entry.get("name") or ""), str(entry.get("provider_key") or "")) if entry else name


def stored_env_key(provider: str, requested_provider: str = "") -> str:
    """The key the ``.env`` refresh reads for ``provider``: the first set variable of a registry API-key provider, or
    the ``key_env`` of the named custom provider ``requested_provider``. Empty when there is none."""
    from agent.credential_pool import get_env_prefer_dotenv
    from hermes_cli.auth import PROVIDER_REGISTRY

    pconfig = PROVIDER_REGISTRY.get(provider)
    if pconfig and getattr(pconfig, "auth_type", "") == "api_key":
        # First non-empty env var wins (lazy: later vars are not read).
        return next((k for k in (get_env_prefer_dotenv(v).strip() for v in pconfig.api_key_env_vars or ()) if k), "")
    if provider == "custom":
        from hermes_cli.runtime_provider import _get_named_custom_provider
        key_env = str((_get_named_custom_provider(requested_provider) or {}).get("key_env") or "").strip()
        return get_env_prefer_dotenv(key_env).strip() if key_env else ""
    return ""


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


def is_stored_key(key: str, source: str) -> bool:
    """Whether ``key`` is what the refresh of ``source`` (:func:`credential_source`) reads now."""
    try:
        if source.startswith("custom:"):
            return key == stored_env_key("custom", source)
        return key == (stored_anthropic_key() if source == "anthropic" else stored_env_key(source))
    except Exception:  # health: allow BLE001 -- an unreadable store must not cost the route its working key
        logger.debug("stored key for %s could not be read", source, exc_info=True)
        return False


def note_entry_key(key: Any, source: str) -> None:
    """Remember ``key`` as an entry's own on ``source``, unless it is also what that source's refresh reads now: one
    value that is both keeps following Settings edits and login rotation. Notes of other sources are not touched."""
    if isinstance(key, str) and key:  # a callable is a main runtime's token provider
        (_ENTRY_KEYS.discard if is_stored_key(key, source) else _ENTRY_KEYS.add)(_key_id(key, source))


def is_entry_key(key: Any, provider: str, requested_provider: str = "") -> bool:
    """Whether ``key`` is an entry's own on this route's source, so a refresh from the stored credentials must not
    replace it."""
    return bool(_ENTRY_KEYS) and isinstance(key, str) and bool(key) and (
        _key_id(key, credential_source(provider, requested_provider)) in _ENTRY_KEYS)
