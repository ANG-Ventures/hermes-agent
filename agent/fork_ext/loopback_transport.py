"""The sockets of a loopback-only relay lane go to 127.0.0.1 or ::1, whatever a resolver answers.

The guard in ``relay_headers`` admits ``localhost`` by its spelling. The HTTP client would still look that name up, and
/etc/hosts or a DNS server may answer with another machine. Only the address dialed is replaced: the ``Host`` header
and, on https, the server name stay the URL's. One pin per HTTP stack: httpx (``pin_to_loopback``) and urllib
(``loopback_opener``).
"""
from __future__ import annotations

import http.client
import socket
import urllib.request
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


def is_pinned(client: Any) -> bool:
    """Every connection of ``client`` (httpx) is pinned to this machine."""
    transports = [client._transport, *client._mounts.values()] if hasattr(client, "_mounts") else []
    pools = [getattr(t, "_pool", None) for t in transports if t is not None]
    return bool(pools) and all(
        isinstance(getattr(pool, "_network_backend", None), (_LoopbackBackend, _AsyncLoopbackBackend)) for pool in pools)


def _dial(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
    """``socket.create_connection`` to this machine only."""
    host, port = address
    try:
        first, *rest = _addresses(host)
    except httpcore.ConnectError as exc:   # urllib's callers catch OSError
        raise OSError(str(exc)) from exc
    try:
        return socket.create_connection((first, port), *args, **kwargs)
    except OSError:
        if not rest:
            raise
    return socket.create_connection((rest[0], port), *args, **kwargs)


class _LoopbackHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _dial


class _LoopbackHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _dial


class _LoopbackHTTPHandler(urllib.request.HTTPHandler):
    def do_open(self, http_class: Any, req: urllib.request.Request, **kwargs: Any) -> Any:
        return super().do_open(_LoopbackHTTPConnection, req, **kwargs)


class _LoopbackHTTPSHandler(urllib.request.HTTPSHandler):
    def do_open(self, http_class: Any, req: urllib.request.Request, **kwargs: Any) -> Any:
        return super().do_open(_LoopbackHTTPSConnection, req, **kwargs)


def loopback_opener(ssl_context: Any = None) -> urllib.request.OpenerDirector:
    """A urllib opener that connects to this machine only: no proxy, no redirect (a 3xx is an ``HTTPError``)."""
    from hermes_cli.urllib_security import NoRedirectHandler, _resolved_https_context

    context = ssl_context if ssl_context is not None else _resolved_https_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirectHandler(), _LoopbackHTTPHandler(), _LoopbackHTTPSHandler(context=context))
