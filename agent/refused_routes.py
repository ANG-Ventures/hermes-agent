"""Addresses that refused the connection during the current turn (t_cfa9ff56).

``turn_recovery`` notes each failing route here. The fallback walk skips a rung on an address that just
refused, and once every rung tried was refused the turn ends with a plain error instead of the
auto-recovery ladder, which would retry the last dead rung for about four more minutes."""

from __future__ import annotations

import errno
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from agent.retry_utils import _tcp_listening


def is_connection_refused(error: Any) -> bool:
    """True when the socket was actively refused (ECONNREFUSED anywhere in the cause chain)."""
    seen: set[int] = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        if isinstance(error, ConnectionRefusedError) or getattr(error, "errno", None) == errno.ECONNREFUSED:
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def _host_port(base_url: Any) -> tuple[str, int] | None:
    try:
        parts = urlsplit(str(base_url or ""))
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None
    return (parts.hostname, port) if parts.hostname and port else None


@dataclass
class _Turn:
    """What failed during one turn."""

    turn_id: Any
    # host:port that refused -> the providers refused there
    refused: dict[str, list[str]] = field(default_factory=dict)
    # something failed another way (5xx, timeout, reset): the outage is not refusal-only
    other_failure: bool = False


def _turn(agent: Any) -> _Turn:
    turn_id = getattr(agent, "_current_turn_id", None)
    state = getattr(agent, "_refused_routes", None)
    if not (isinstance(state, _Turn) and state.turn_id == turn_id):
        state = agent._refused_routes = _Turn(turn_id)
    return state


def note_other_failure(agent: Any, api_error: Any) -> None:
    """Remember a failure that is not a refusal. Called for every API error, before any handler can
    retry it (a relay's drain 503 is often followed by refusals while it restarts)."""
    if not is_connection_refused(api_error):
        _turn(agent).other_failure = True


def note_refusal(agent: Any, api_error: Any, *, final: bool) -> None:
    """Record a refusal by the current route once ``final`` (its same-route retry is spent), so one
    refusal during a relay restart does not write the address off."""
    address = _host_port(getattr(agent, "base_url", ""))
    if final and address and is_connection_refused(api_error):
        _add(_turn(agent).refused.setdefault("%s:%d" % address, []), agent.provider)


def _add(providers: list[str], provider: Any) -> None:
    if provider not in providers:
        providers.append(str(provider))


def on_refused_address(agent: Any, provider: str, base_url: Any) -> bool:
    """True when ``base_url`` refused this turn and still has no listener; ``provider`` is then named
    with it. The probe keeps a relay that came back since, or one only a dead proxy refused."""
    address = _host_port(base_url)
    if not address:
        return False
    providers = _turn(agent).refused.get("%s:%d" % address)
    if not providers or _tcp_listening(*address):
        return False
    _add(providers, provider)
    return True


def every_rung_refused(agent: Any, api_error: Any) -> bool:
    """True when a configured fallback chain is spent and every failure this turn was a refusal."""
    if not getattr(agent, "_fallback_chain", None) or agent._has_pending_fallback() or not is_connection_refused(api_error):
        return False
    turn = _turn(agent)
    return bool(turn.refused) and not turn.other_failure


def refused_copy(agent: Any, api_error: Any, summary: str) -> str:
    """Chat copy naming every provider tried when all of them refused, else ""."""
    if not every_rung_refused(agent, api_error):
        return ""
    tried = "; ".join(f"{', '.join(providers)} ({address})" for address, providers in _turn(agent).refused.items())
    return (f"No model provider accepted a connection. Tried: {tried}. Check that they are running, then send "
            f"/retry, or switch models with /model.\n\nProvider said: {summary}")
