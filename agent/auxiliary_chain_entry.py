"""One ``auxiliary.<task>.fallback_chain`` entry as a route whose key belongs to its endpoint."""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def own_route_entry(entry: dict[str, Any], label: str) -> Optional[dict[str, Any]]:
    """``entry`` with its own key resolved (inline or ``key_env``), or None when it must be skipped.

    A credential is only sent to the endpoint it was resolved with. A built-in provider given a
    ``base_url`` but no key would send that provider's stored credential to the entry's URL, so the
    entry is skipped with one log line. Keyless ``custom`` and local-server entries send no stored
    provider credential and are kept, as is a ``providers:`` entry, whose key the user configured.
    """
    from agent import auxiliary_client as aux

    try:
        key = aux._fallback_entry_api_key(entry)
    except Exception:  # health: allow BLE001 -- an unreadable key is no key; the rule below still applies
        logger.debug("%s: api key resolution failed", label, exc_info=True)
        key = None
    if key:
        return {**entry, "api_key": key}
    provider = str(entry.get("provider") or "").strip().lower()
    if (str(entry.get("base_url") or "").strip() and provider not in aux._LOCAL_SERVER_ALIASES
            and aux._builtin_provider_present(provider)):
        logger.warning(
            "%s (%s) skipped: it sets base_url without a usable api_key/key_env, and %s's own credential "
            "is not sent to another endpoint. Add a key, or remove base_url.", label, provider, provider)
        return None
    return entry
