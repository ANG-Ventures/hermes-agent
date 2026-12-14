"""Cyber model providers: selectable by an explicit /model pick only, never by an automatic route.

hermes-home t_2ca37bad adds three providers to the Apollo profile: ``spark-glm53`` (the self-hosted GLM 5.3 gate,
also served as ``glm-5.3-cyber``) and the hosted ``redpill`` (Phala TEE) and ``chutes`` (TEE). A fallback or an
auxiliary ``auto`` route must never send a session's context to one of them: the main-agent fallback chain
(:func:`hermes_cli.fallback_config.get_fallback_chain`) drops them, and every automatic auxiliary candidate
(main-provider step, task ``fallback_chain``, main-agent model fallback, discovery and vision auto) skips them.
An explicit ``auxiliary.<task>.provider`` naming one is not an automatic route and is left to config review.

A route matches by provider id (``redpill`` or ``custom:redpill``) or, for an anonymous ``custom`` route, by its
base URL host (and port, for the LAN gate).
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

CYBER_PROVIDER_IDS = frozenset({"spark-glm53", "redpill", "chutes"})
# host or host:port of each provider's base_url (hermes-home config/harness-context/hermes-agent.yaml)
CYBER_ENDPOINTS = frozenset({"tee.redpill.ai", "llm.chutes.ai", "10.37.10.237:8010"})


def _endpoint(base_url: Any) -> tuple[str, str]:
    raw = str(base_url or "").strip()
    if not raw:
        return "", ""
    try:
        parts = urlsplit(raw if "://" in raw else f"http://{raw}")
        host = (parts.hostname or "").lower()
        return host, f"{host}:{parts.port}" if parts.port else host
    except ValueError:
        return "", ""


def is_cyber_route(provider: Any, base_url: Any = "") -> bool:
    """True when ``provider`` / ``base_url`` reach one of the cyber providers."""
    p = str(provider or "").strip().lower()
    if p.startswith("custom:"):
        p = p[len("custom:"):]
    if p in CYBER_PROVIDER_IDS:
        return True
    host, host_port = _endpoint(base_url)
    return bool(host) and (host in CYBER_ENDPOINTS or host_port in CYBER_ENDPOINTS)


def is_cyber_entry(entry: Any) -> bool:
    """A fallback / chain entry (mapping with ``provider`` and optional ``base_url``) that routes to one."""
    return isinstance(entry, dict) and is_cyber_route(entry.get("provider"), entry.get("base_url"))
