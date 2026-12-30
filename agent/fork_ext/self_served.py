"""The receipt of a lane we serve ourselves: the DGX Spark serves, a ``providers:`` entry named ``spark-*``.

No account pays for such a call, so there is no seat to name (Apollo's ruling, t_8b61acb4): Blackbox stores
``local:<host>`` and an attempt id the harness mints. One path only gets them: a main-lane call on the entry whose id
left in exactly one HTTP request, to the entry's own address. The address is read from that request, never from the
agent. A delegated child, an auxiliary call or a resend records neither, as before.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

from agent.fork_ext import relay_headers as rh

_LANE_RE = re.compile(r"spark-[a-z0-9][a-z0-9-]*")
_KEPT = 4096   # attempts still to be recorded; a row is written as its attempt ends


@dataclass
class _Attempt:
    """One id: the address of the entry it was minted for, and every URL a request carried it to."""

    base_url: str
    sent_to: list[str] = field(default_factory=list)

    def seat(self) -> Optional[str]:
        from agent.model_metadata import is_local_endpoint

        if len(self.sent_to) != 1:   # never sent, or sent again under the same id
            return None
        sent, own = self.sent_to[0], self.base_url
        if (rh._relay_origin(sent) != rh._relay_origin(own)
                or not urlsplit(sent).path.startswith(urlsplit(own).path.rstrip("/") + "/")):
            return None
        host = urlsplit(sent).hostname
        return f"local:{host}" if host and is_local_endpoint(sent) else None


_attempts: dict[str, _Attempt] = {}
_lock = threading.Lock()


def mint(agent: Any) -> Optional[str]:
    """A new attempt id for a main-lane call on a self-served entry, else None. ``billing_provider`` is the entry's
    own key, there only when the route was requested by the entry's name and dials its address."""
    from agent.dispatch_route import live_route

    if getattr(agent, "provider", None) != "custom" or getattr(agent, "_delegate_depth", 0):
        return None
    route = live_route(agent)
    if not _LANE_RE.fullmatch(route.get("billing_provider") or ""):
        return None
    route_id = rh.mint_harness_route_id()
    with _lock:
        _attempts[route_id] = _Attempt(route["base_url"])
        while len(_attempts) > _KEPT:
            del _attempts[next(iter(_attempts))]
    return route_id


def note_request(request: Any) -> None:
    """httpx request hook: where a request carrying one of our ids goes. It also runs for a resend and a redirect."""
    attempt = _attempts.get(request.headers.get(rh.ROUTE_ID_HEADER))
    if attempt is not None:
        attempt.sent_to.append(str(request.url))


def seat_of(route_id: Any) -> Optional[str]:
    """``local:<host>`` of the one request that carried ``route_id``, else None."""
    attempt = _attempts.get(route_id)
    return attempt.seat() if attempt else None


def unproven(route_id: str) -> bool:
    """``route_id`` is one of ours, and what was sent does not prove its address: the row must not name it."""
    return route_id in _attempts and seat_of(route_id) is None
