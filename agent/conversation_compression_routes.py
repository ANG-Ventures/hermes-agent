"""Fallback routes a stalled compression summary is retried on (sibling of ``conversation_compression``)."""

from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from typing import Any

# The facade's logger name, so log consumers keep one source.
logger = logging.getLogger("agent.conversation_compression")


# Routes the host already left during this compression. A retry that is refused must not go back to one of them.
_left_routes: ContextVar[tuple[dict[str, Any], ...]] = ContextVar("compression_left_routes", default=())


@contextlib.contextmanager
def leaving_routes(routes: list[dict[str, Any]]):
    token = _left_routes.set(tuple(routes))
    try:
        yield
    finally:
        _left_routes.reset(token)


def was_left(route: dict[str, Any]) -> bool:
    return any(same_destination(route, left) for left in _left_routes.get())


def same_destination(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Same provider, model and endpoint. An entry without ``base_url`` uses its provider's own endpoint, which is
    also what a session on that provider reports, so a missing one does not tell two routes apart."""
    if any(str(one.get(key) or "").strip().lower() != str(other.get(key) or "").strip().lower()
           for key in ("provider", "model")):
        return False
    urls = [str(route.get("base_url") or "").strip().rstrip("/").lower() for route in (one, other)]
    return not all(urls) or urls[0] == urls[1]


def resolve_compression_fallback_routes() -> list[dict]:
    """Task fallback routes in order, or an eligible inherited main route for auto.

    The chain is the user's declared answer to "the configured compression
    route is unhealthy". The auxiliary client applies it from its exception
    handler, so a route that *stalls* — connection open, no tokens, aborted by
    the host's progress-aware timeout — never reaches it (#78981). This
    resolves the same config into explicit ``call_llm`` route arguments the
    stall path can pin onto one retry each.

    Every structurally complete entry is returned, the session's main model
    last. The retries share the primary's pre-commit ceiling, so a longer chain
    does not lengthen the wait. Empty when no entry is usable, which keeps the
    historical continue-without-compression behaviour.
    """
    try:
        from agent.auxiliary_client import (
            _fallback_entry_api_key,
            _get_auxiliary_task_config,
            resolve_task_fallback_chain,
        )

        task_config = _get_auxiliary_task_config("compression")
        # ``{provider: auto}`` resolves to the session's main model (context-
        # local runtime); dropped when absent or equal to the stalled primary.
        chain = resolve_task_fallback_chain("compression")
        # Explicit task routes retain precedence. Auto tasks without one use
        # the same eligibility policy as the auxiliary client's error path.
        has_task_route = any(
            str(entry.get("provider") or "").strip()
            and str(entry.get("model") or "").strip()
            for _i, entry in chain
        )
        inherited = False
        if not has_task_route and str(task_config.get("provider") or "auto").strip().lower() == "auto":
            from agent.auxiliary_client import (
                _fallback_destination_from_entry,
                _select_main_fallback_entry,
            )

            client, model, _provider, entry = _select_main_fallback_entry(
                "compression", reason="summary stalled"
            )
            if entry is not None:
                destination = _fallback_destination_from_entry(entry, client, model)
                chain = [(0, dict(
                    entry, model=model, base_url=destination.base_url,
                    api_mode=destination.api_mode,
                    api_key=_fallback_entry_api_key(entry) or getattr(client, "api_key", None),
                ))]
                inherited = True
    except Exception:
        logger.debug("compression fallback_chain lookup failed", exc_info=True)
        return []

    routes: list[dict] = []
    for index, entry in chain:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip()
        model = str(entry.get("model") or "").strip()
        # Both are required to name a route. _resolve_fallback_entry applies
        # the same rule when the aux client walks this chain itself.
        if not provider or not model:
            continue
        try:
            api_key = _fallback_entry_api_key(entry)
        except Exception:
            logger.debug(
                "compression fallback_chain[%d] api key resolution failed",
                index,
                exc_info=True,
            )
            api_key = None
        from agent.auxiliary_client import SESSION_MODEL_HOP, _coerce_positive_timeout

        timeout = _coerce_positive_timeout(entry.get("timeout"))
        routes.append({
            "label": (
                f"main fallback ({provider})" if inherited
                else f"session model ({provider})" if index == SESSION_MODEL_HOP
                else f"fallback_chain[{index}]({provider})"
            ),
            "provider": provider,
            "model": model,
            "base_url": str(entry.get("base_url") or "").strip() or None,
            "api_key": api_key or None,
            "api_mode": str(
                entry.get("api_mode") or entry.get("transport") or ""
            ).strip() or None,
            "timeout": timeout,
        })
    return routes
