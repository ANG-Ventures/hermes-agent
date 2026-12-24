"""aiohttp middlewares outside every route: the config-outage guard, and owner reach's look at each request.

``ConfigBackendUnavailable`` is a ``SystemExit`` on purpose (config readers must not serve
defaults instead of the selected backend's config). Escaping an aiohttp handler task, a
``SystemExit`` stops the event loop, so a remote-config plane blip during one request took the
whole gateway down. This middleware turns it into that request's 503. It wraps the profile prefix
middleware, because entering a profile scope reads config.
"""

from __future__ import annotations

from aiohttp import web

from gateway.owner_reach import saw_somebody
from hermes_cli.config_backend import ConfigBackendUnavailable


@web.middleware
async def config_unavailable_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except ConfigBackendUnavailable as exc:
        return web.json_response(
            {"error": {"message": str(exc.code), "type": "server_error", "code": "config_backend_unavailable"}},
            status=503)


@web.middleware
async def owner_intake_middleware(request: web.Request, handler):
    """``gateway.owner_reach``: a request that changes something may be the owner's; it names nobody."""
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        saw_somebody("api_server", request.method)
    return await handler(request)
