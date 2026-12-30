"""The receipt of a lane we serve ourselves: the DGX Spark serves, a ``providers:`` entry named ``spark-*``.

No account pays for such a call, so there is no seat to name (Apollo's ruling, t_8b61acb4): Blackbox stores
``local:<host>``, the host of the endpoint the call was sent to, and an attempt id the harness mints per upstream
attempt (``relay_headers.stamp_correlation_headers``; :class:`AuxAttempts` for an auxiliary call).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from agent.fork_ext import relay_headers as rh

_SELF_SERVED_RE = re.compile(r"(?:custom:)?spark-[a-z0-9][a-z0-9-]*")


def self_served_seat(provider: Any, base_url: Any) -> Optional[str]:
    """``local:<host>`` for a call on a self-served lane that dials ``base_url``, else None. Both must hold: the
    lane's name, and an address on our own network. A name on somebody else's host proves nothing."""
    from agent.model_metadata import is_local_endpoint

    if not isinstance(base_url, str) or not _SELF_SERVED_RE.fullmatch(str(provider or "").strip().lower()):
        return None
    host = urlsplit(rh._relay_origin(base_url)).netloc.rpartition(":")[0]   # an origin always ends in its port
    return f"local:{host}" if host and is_local_endpoint(base_url) else None


def route_seat(agent: Any, route: Optional[dict] = None) -> Optional[str]:
    """:func:`self_served_seat` of a dispatched ``route`` (default: the live one), under the name it is recorded by:
    a ``providers:`` entry runs as ``custom``, and is named only at its own address."""
    from agent.dispatch_route import live_route, recorded_provider

    route = live_route(agent) if route is None else route
    return self_served_seat(recorded_provider(agent, route), route.get("base_url"))


@dataclass
class AuxAttempts:
    """The attempts of one auxiliary request to a self-served lane: where it goes, and the id the last one carried."""

    origin: str
    seat: str
    route_id: Optional[str] = None

    @classmethod
    def of(cls, provider: Any, base_url: Any) -> Optional[AuxAttempts]:
        """None unless ``provider`` names a configured entry and ``base_url`` is that entry's own address: a task can
        send a named entry's call elsewhere and keep the name."""
        from hermes_cli.config_backend import ConfigBackendUnavailable
        from hermes_cli.runtime_provider_custom import dispatched_entry_key

        seat = self_served_seat(provider, base_url)
        try:
            if seat is None or not dispatched_entry_key(provider, base_url, None):
                return None
        except ConfigBackendUnavailable:   # a SystemExit: a label for the ledger never ends a call
            return None
        return cls(rh._relay_origin(base_url), seat)

    def stamp(self, request: Any) -> None:
        """A new id on every request that leaves for the lane (a retry resends the same kwargs), none on another."""
        if rh._relay_origin(request.url) == self.origin:
            self.route_id = request.headers[rh.ROUTE_ID_HEADER] = rh.mint_harness_route_id()
        elif self.route_id and request.headers.get(rh.ROUTE_ID_HEADER) == self.route_id:
            del request.headers[rh.ROUTE_ID_HEADER]   # a redirect off the lane
