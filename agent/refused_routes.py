"""Addresses that refused the connection during the current turn (t_cfa9ff56).

``turn_recovery`` notes each failing route here. The fallback walk skips a rung on an address that just
refused, and once every rung tried was refused the turn ends with a plain error instead of the
auto-recovery ladder, which would retry the last dead rung for about four more minutes."""

from __future__ import annotations

import errno
from typing import Any
from urllib.parse import urlsplit


def is_connection_refused(error: Any) -> bool:
    """True when the socket was actively refused (ECONNREFUSED anywhere in the cause chain)."""
    seen: set[int] = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        if isinstance(error, ConnectionRefusedError) or getattr(error, "errno", None) == errno.ECONNREFUSED:
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def _address(base_url: Any) -> str:
    """``host:port`` of ``base_url``, or "" when it has none."""
    try:
        parts = urlsplit(str(base_url or ""))
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return ""
    return f"{parts.hostname}:{port}" if parts.hostname and port else ""


def _routes(agent: Any) -> dict[str, list[str]]:
    """This turn's failed addresses -> the providers refused there (empty: it failed another way)."""
    turn = getattr(agent, "_current_turn_id", None)
    state = getattr(agent, "_refused_routes", None)
    if not (isinstance(state, tuple) and state[0] == turn):
        state = agent._refused_routes = (turn, {})
    return state[1]


def note_route_failure(agent: Any, api_error: Any, *, final: bool) -> None:
    """Record the current route's failure. A refusal counts once ``final`` (its same-route retry is
    spent), so one refusal during a relay restart does not write the address off."""
    address = _address(getattr(agent, "base_url", ""))
    if not address:
        return
    routes = _routes(agent)
    if not is_connection_refused(api_error):
        routes[address] = []
    elif final:
        _add(routes.setdefault(address, []), agent.provider)


def _add(providers: list[str], provider: Any) -> None:
    if provider not in providers:
        providers.append(str(provider))


def on_refused_address(agent: Any, provider: str, base_url: Any) -> bool:
    """True when ``base_url`` is an address that refused this turn; ``provider`` is then named with it."""
    providers = _routes(agent).get(_address(base_url))
    if not providers:
        return False
    _add(providers, provider)
    return True


def every_rung_refused(agent: Any, api_error: Any) -> bool:
    """True when a configured fallback chain is spent and every address tried refused the connection."""
    if not getattr(agent, "_fallback_chain", None) or agent._has_pending_fallback() or not is_connection_refused(api_error):
        return False
    routes = _routes(agent)
    return bool(routes) and all(routes.values())


def refused_copy(agent: Any, api_error: Any, summary: str) -> str:
    """Chat copy naming every provider tried when all of them refused, else ""."""
    if not every_rung_refused(agent, api_error):
        return ""
    tried = "; ".join(f"{', '.join(providers)} ({address})" for address, providers in _routes(agent).items())
    return (f"No model provider accepted a connection. Tried: {tried}. Check that they are running, then send "
            f"/retry, or switch models with /model.\n\nProvider said: {summary}")
