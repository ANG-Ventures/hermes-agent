"""THE door: every credentialed request that may go to a relay lane gets its client, opener or SDK object here (t_2ec276a6).

A loopback-only relay lane's caller key never leaves this machine. ``relay_headers.require_loopback_lane`` decides whether
a route is such a lane; this module is what a call site uses instead of httpx, urllib or an SDK constructor, so the
decision and the transport cannot come apart. For a lane, what comes back ignores the environment's proxies, follows no
redirect and connects to 127.0.0.1 or ::1 only; a lane whose URL is on another host raises
:class:`~agent.fork_ext.relay_headers.LoopbackLaneRefused` before anything is built. For every other route it is the
ordinary client with the caller's own arguments.

A plugin imports this module, never ``relay_headers`` (it is in ``hermes_cli/data/plugin_api.json``).

Pass ``provider`` when the call site knows the route's name. Code that is handed only a URL is named by the
``naming_route`` its caller opened, else by the address. ``scripts/check_lane_door.py`` fails on a call site in the
provider packages that builds its transport another way.

Kill switch: ``HERMES_LANE_DOOR_LOG_ONLY=1`` in the process environment (off by default, read on every call). A refusal
this module brought is then logged as a warning with the lane and the host, never the key, and the call proceeds as it did
before the module existed: THE LANE'S KEY AND THE PROMPT LEAVE THIS MACHINE. It is for an incident in which the door
refuses calls it should let through. It does not lift the older refusals: a main turn on a lane whose own URL is
elsewhere, and gemini-elr. A lane on this machine keeps its direct client.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from agent.fork_ext import relay_headers as rh
from agent.fork_ext.relay_headers import LoopbackLaneRefused, log_only, require_loopback_lane  # noqa: F401 -- callers' imports


def http_client(url: Any, provider: Any = None, *, async_mode: bool = False, **kwargs: Any) -> Any:
    """``httpx.Client(**kwargs)`` (or the async one) for requests to ``url``."""
    import httpx

    cls = httpx.AsyncClient if async_mode else httpx.Client
    if not rh.require_loopback_lane(url, provider):
        return cls(**kwargs)
    from agent.fork_ext.loopback_transport import pin_to_loopback

    # max_redirects: ``follow_redirects`` is only a default, which a single request may override
    return pin_to_loopback(cls(**{**kwargs, "trust_env": False, "proxy": None, "mounts": None, "transport": None,
                                  "follow_redirects": False, "max_redirects": 0}))


def _send(method: str, url: str, provider: Any, kwargs: dict[str, Any]) -> Any:
    import httpx

    if not rh.require_loopback_lane(url, provider):
        return getattr(httpx, method)(url, **kwargs)
    of_client = {name: kwargs.pop(name) for name in ("timeout", "verify") if name in kwargs}
    kwargs.pop("follow_redirects", None)
    with http_client(url, provider, **of_client) as client:
        return client.request(method.upper(), url, **kwargs)


def get(url: str, provider: Any = None, **kwargs: Any) -> Any:
    """``httpx.get``."""
    return _send("get", url, provider, kwargs)


def post(url: str, provider: Any = None, **kwargs: Any) -> Any:
    """``httpx.post``."""
    return _send("post", url, provider, kwargs)


def urlopen(request: Any, provider: Any = None, *, timeout: float, ssl_context: Any = None) -> Any:
    """``urllib_security.open_credentialed_url``: that opener keeps its own proxy and redirect policy for every other
    endpoint. A lane's request never meets it, nor an opener the application installed."""
    if rh.require_loopback_lane(request.full_url, provider):
        from agent.fork_ext.loopback_transport import loopback_opener

        return loopback_opener(ssl_context).open(request, timeout=timeout)
    from hermes_cli import urllib_security

    tls = {} if ssl_context is None else {"ssl_context": ssl_context}
    return urllib_security.open_credentialed_url(request, timeout=timeout, **tls)


def openai_http_client(url: Any, provider: Any = None, **kwargs: Any) -> Any:
    """The keepalive ``http_client`` an OpenAI-wire SDK client for ``url`` is given; None where the SDK's own default is
    to be used, which a lane never is. ``kwargs`` are ``build_keepalive_http_client``'s."""
    if lane := rh.require_loopback_lane(url, provider):
        try:
            return rh.loopback_openai_http_client(lane, url, **kwargs)
        except (ImportError, AttributeError) as exc:   # a version-skewed install: callers read these as "use the default"
            raise RuntimeError(f"{lane}: could not build a direct HTTP client for its relay") from exc
    from agent.process_bootstrap import build_keepalive_http_client

    return build_keepalive_http_client(str(url or ""), **kwargs)


def sdk_client(sdk_class: Any, /, provider: Any = None, requested_provider: Any = None, **kwargs: Any) -> Any:
    """``sdk_class(**kwargs)``: the one place an OpenAI or Anthropic SDK client is constructed. The last check: a lane's
    client must have been given an HTTP client of this door, whoever built its arguments. A lane without a ``base_url``
    is refused: the SDK would fill in its variable or the vendor's public address."""
    key = kwargs.get("api_key") or kwargs.get("auth_token")
    if lane := rh.require_loopback_lane(kwargs.get("base_url"), provider, requested_provider, api_key=key):
        from agent.fork_ext.loopback_transport import is_pinned

        if not is_pinned(kwargs.get("http_client")) and not rh.refusal_only_logged(
                lane, urlsplit(str(kwargs["base_url"])).hostname, "client not built by the door"):
            raise RuntimeError(f"{lane}: its client was not built for the relay on this machine; nothing was sent")
    return sdk_class(**kwargs)
