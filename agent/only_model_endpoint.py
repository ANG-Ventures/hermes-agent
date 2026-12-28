"""``HERMES_ONLY_MODEL_ENDPOINT``: the one switch that forbids every real model lane.

A test rig that drives the real agent loop against a fake model sets it to that model's ``host:port``
(several, comma-separated, for a rig that proves a fallback between two fakes). While it is set, a model client for any other address is refused as it is built, before it can open a
connection: the main chain, every fallback, side calls, delegated children, and (it is an environment
variable, so they inherit it) child processes. A rig that only points ``base_url`` at its fake is not
safe: one wrong path makes the primary unusable and the profile's ``fallback_providers`` answer instead,
on a paid lane.

:func:`admit_model_client` is the choke point. Every construction of a model client is written
``admit_model_client(OpenAI(...))``, or goes through ``served_model.install_llm_response_hook``, which
calls it; lint rule HX019 refuses one that does not. Building a client opens no connection, so checking
the finished object covers every way its address was chosen (argument, provider profile, SDK default).

A switch that is set but names no address (empty, no port) refuses everything: a rig whose fake model
failed to start must not reach a real one. In a real worker or gateway the switch would fail every
turn, so those refuse to start with it (:func:`real_start_refusal`) unless ``HERMES_MODEL_TEST_RIG=1``
says the process is itself part of a rig.
"""

from __future__ import annotations

import os
from typing import Any, Optional, TypeVar
from urllib.parse import urlsplit

# Environment variables, not config.yaml: child processes must inherit them and no profile's config may outrank them.
ONLY_MODEL_ENDPOINT_ENV = "HERMES_ONLY_MODEL_ENDPOINT"  # health: allow HX002 -- a test rig's fence, never a setting
MODEL_TEST_RIG_ENV = "HERMES_MODEL_TEST_RIG"  # health: allow HX002 -- the fence's second key, set by the same rig

_DEFAULT_PORTS = {"http": 80, "https": 443}
_Client = TypeVar("_Client")


class ModelEndpointForbidden(RuntimeError):
    """A model client was built for an address ``HERMES_ONLY_MODEL_ENDPOINT`` does not name."""


def _switch() -> Optional[str]:
    return os.environ.get(ONLY_MODEL_ENDPOINT_ENV)


def _address(url: str) -> Optional[tuple[str, int]]:
    """``(host, port)`` of a URL or a bare ``host:port``; None when it names no TCP address."""
    try:
        parts = urlsplit(url if "://" in url else f"//{url}")
        host, port = (parts.hostname or "").rstrip("."), parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return None
    if not host or port is None:
        return None
    return ("127.0.0.1" if host == "localhost" else host), port


def model_endpoint_allowed(url: str) -> bool:
    """Whether the switch lets this process call a model at ``url``; always True when it is unset."""
    only = _switch()
    if only is None:
        return True
    address = _address(url)
    return address is not None and address in [_address(entry.strip()) for entry in only.split(",")]


def require_model_endpoint(url: str, what: str = "model client") -> None:
    """Raise :class:`ModelEndpointForbidden` when the switch forbids calling a model at ``url``."""
    if model_endpoint_allowed(url):
        return
    address = _address(url)  # host and port only: a base URL can carry a credential
    where = f"{address[0]}:{address[1]}" if address else "an address that cannot be checked"
    raise ModelEndpointForbidden(
        f"{ONLY_MODEL_ENDPOINT_ENV}={_switch()!r} forbids this {what}: it calls {where}. The switch is for test rigs "
        f"and allows only the endpoint it names; point the rig's model there, or unset it to use real model lanes.")


def admit_model_client(client: _Client) -> _Client:
    """``client``, unless the switch forbids the address it calls. None (no client built) passes."""
    if client is None or _switch() is None:
        return client
    url: Any = getattr(client, "base_url", None)
    if url is None:  # a boto3 client
        url = getattr(getattr(client, "meta", None), "endpoint_url", None)
    require_model_endpoint(str(url or ""), type(client).__name__)
    return client


def real_start_refusal(role: str) -> Optional[str]:
    """Why ``role`` (a gateway, a kanban worker) must not start in this environment; None when it may."""
    only = _switch()
    if only is None or os.environ.get(MODEL_TEST_RIG_ENV) == "1":
        return None
    return (f"Refusing to start the {role}: {ONLY_MODEL_ENDPOINT_ENV}={only!r} is set, so every call to a real model "
            f"would fail. It is a test-rig switch that leaked into this environment: unset it. "
            f"If this {role} is itself part of a test rig, also set {MODEL_TEST_RIG_ENV}=1.")
