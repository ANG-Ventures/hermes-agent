"""The receipt of a lane we serve ourselves: the DGX Spark serves, a ``providers:`` entry named ``spark-*``.

No account pays for such a call, so there is no seat to name (Apollo's ruling, t_8b61acb4): Blackbox stores
``local:<host>``, the host of the endpoint the call was sent to, and an attempt id the harness mints per upstream
attempt (``relay_headers.stamp_correlation_headers``).
"""
from __future__ import annotations

import re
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
    host = urlsplit(rh._relay_origin(base_url)).hostname
    return f"local:{host}" if host and is_local_endpoint(base_url) else None


def route_seat(agent: Any, route: Optional[dict] = None) -> Optional[str]:
    """:func:`self_served_seat` of a dispatched ``route`` (default: the live one), under the name it is recorded by:
    a ``providers:`` entry runs as ``custom``, and is named only at its own address."""
    from agent.dispatch_route import live_route, recorded_provider

    route = live_route(agent) if route is None else route
    return self_served_seat(recorded_provider(agent, route), route.get("base_url"))
