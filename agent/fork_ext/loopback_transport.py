"""The sockets of a loopback-only relay lane go to 127.0.0.1 or ::1, whatever a resolver answers.

The guard in ``relay_headers`` admits ``localhost`` by its spelling. The HTTP client would still look that name up, and
/etc/hosts or a DNS server may answer with another machine. Only the address dialed is replaced: the ``Host`` header
and, on https, the server name stay the URL's.
"""
from __future__ import annotations

from typing import Any

import httpcore

_DIAL_FAILED = (httpcore.ConnectError, httpcore.ConnectTimeout)


def _addresses(host: str) -> tuple[str, ...]:
    from agent.fork_ext.relay_headers import _is_loopback_literal

    if host.lower() == "localhost":
        return "127.0.0.1", "::1"
    if _is_loopback_literal(host):
        return (host,)
    raise httpcore.ConnectError(f"a relay lane dials only this machine, not {host!r}")


class _LoopbackBackend(httpcore.NetworkBackend):
    def __init__(self, inner: httpcore.NetworkBackend) -> None:
        self._inner = inner

    def connect_tcp(self, host: str, port: int, *args: Any, **kwargs: Any) -> httpcore.NetworkStream:
        first, *rest = _addresses(host)
        try:
            return self._inner.connect_tcp(first, port, *args, **kwargs)
        except _DIAL_FAILED:
            if not rest:
                raise
        return self._inner.connect_tcp(rest[0], port, *args, **kwargs)

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _AsyncLoopbackBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(self, host: str, port: int, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        first, *rest = _addresses(host)
        try:
            return await self._inner.connect_tcp(first, port, *args, **kwargs)
        except _DIAL_FAILED:
            if not rest:
                raise
        return await self._inner.connect_tcp(rest[0], port, *args, **kwargs)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def pin_to_loopback(client: Any) -> Any:
    """``client`` (httpx) with every connection it opens pinned to this machine.

    Reaches into private ``_transport._pool._network_backend`` (httpcore pinned 1.0.x), unguarded on purpose: with an
    incompatible httpcore the lane gets an error, never a client that asks the resolver."""
    for transport in (client._transport, *client._mounts.values()):
        if transport is None:   # a no_proxy mount: the client's own transport serves it
            continue
        pool = transport._pool
        backend = pool._network_backend
        if isinstance(backend, (_LoopbackBackend, _AsyncLoopbackBackend)):   # the shared pool of an earlier client
            continue
        pinned = _AsyncLoopbackBackend if isinstance(pool, httpcore.AsyncConnectionPool) else _LoopbackBackend
        pool._network_backend = pinned(backend)
    return client
