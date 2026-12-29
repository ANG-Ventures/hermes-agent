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

# (profile home, sha256 of the key); never the key, never persisted. Its size is the number of distinct entry keys this
# process has resolved, and ``set.add`` / ``set.discard`` are atomic, so it needs no lock.
_ENTRY_KEYS: set[tuple[str, str]] = set()


def _key_id(key: str) -> tuple[str, str]:
    from hermes_constants import hermes_home_key
    return hermes_home_key(), hashlib.sha256(key.encode()).hexdigest()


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


def is_stored_key(key: str, provider: str, custom_name: str = "") -> bool:
    """Whether ``key`` is what ``provider``'s refresh reads now."""
    try:
        if custom_name:
            return key == stored_env_key("custom", custom_name)
        return key == (stored_anthropic_key() if provider == "anthropic" else stored_env_key(provider))
    except Exception:  # health: allow BLE001 -- an unreadable store must not cost the route its working key
        logger.debug("stored key for %s could not be read", provider, exc_info=True)
        return False


def note_entry_key(key: Any, provider: str, custom_name: str = "") -> None:
    """Remember ``key`` as an entry's own, unless it is also what ``provider``'s refresh reads now: one value that is
    both keeps following Settings edits and login rotation. ``custom_name``: the ``providers:`` entry it belongs to."""
    if isinstance(key, str) and key:  # a callable is a main runtime's token provider
        (_ENTRY_KEYS.discard if is_stored_key(key, provider, custom_name) else _ENTRY_KEYS.add)(_key_id(key))


def is_entry_key(key: Any) -> bool:
    """Whether ``key`` is an entry's own, so a refresh from the stored credentials must not replace it."""
    return isinstance(key, str) and bool(key) and _key_id(key) in _ENTRY_KEYS
