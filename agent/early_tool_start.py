"""Learn that a tool call STARTED while a buffering relay still holds the reply (t_587d1453).

claude-pool holds a reply that opens with a tool call until the arguments are complete, so it can retry the turn on
another seat. Asked to (``tool-start`` in ``x-hermes-accepts``), it sends one interim ``HTTP/1.1 103`` head when the call
starts: ``x-relay-tool-start: <name>``, or an empty value when it retries and the notice no longer holds. An interim head
is not the answer; h11 reads past it and the SDK never sees it. httpcore offers no hook for one, so the socket read is
observed (never changed) on the thread that is waiting for the head.

``agent.early_tool_callback(name | None)`` is the only consumer: ``None`` withdraws the last name. A surface that does not
set it costs nothing: no token on the wire, no observer.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from agent.stream_diag import api_timed_open

logger = logging.getLogger(__name__)

_ACCEPTS = "x-hermes-accepts"   # present only on requests to a claude-pool relay (agent/fork_ext/relay_headers.py)
_ACCEPT_TOKEN = "tool-start"
_HEADER = b"x-relay-tool-start"
_INTERIM = b"HTTP/1.1 1"
_MAX_HEAD = 8192

_waiting = threading.local()  # .observer: the _HeadObserver of the request this thread is opening


def wanted(agent: Any) -> bool:
    return getattr(agent, "early_tool_callback", None) is not None


def ask(agent: Any, api_kwargs: dict[str, Any]) -> dict[str, Any]:
    """A copy of *api_kwargs* that asks the relay for the notice, when someone listens and it goes to a relay."""
    headers = api_kwargs.get("extra_headers") or {}
    if not wanted(agent) or not headers.get(_ACCEPTS):
        return dict(api_kwargs)
    return {**api_kwargs, "extra_headers": {**headers, _ACCEPTS: f"{headers[_ACCEPTS]}, {_ACCEPT_TOKEN}"}}


def withdraw(agent: Any) -> None:
    """The announced call is not coming (retry, failure): take the notice back. No-op when none is out."""
    if getattr(agent, "_early_tool_shown", False):
        _notify(agent, None)


def _notify(agent: Any, name: str | None) -> None:
    agent._early_tool_shown = name is not None
    callback = getattr(agent, "early_tool_callback", None)
    if callback is None:
        return
    try:
        callback(name)
    except Exception:  # health: allow BLE001 -- a display callback must never break the model call
        logger.debug("early tool callback failed", exc_info=True)


class _HeadObserver:
    """Reads the interim heads off the front of one response; stops at the first byte of anything else."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self._buf = b""
        self._done = False

    def feed(self, data: bytes) -> None:
        if self._done:
            return
        self._buf += data
        while self._buf.startswith(_INTERIM):
            head, sep, rest = self._buf.partition(b"\r\n\r\n")
            if not sep:
                self._done = len(self._buf) > _MAX_HEAD
                return
            self._buf = rest
            self._head(head)
        self._done = not _INTERIM.startswith(self._buf)

    def _head(self, head: bytes) -> None:
        for line in head.split(b"\r\n")[1:]:
            key, _, value = line.partition(b":")
            if key.strip().lower() != _HEADER:
                continue
            name = value.strip().decode("ascii", "replace")
            if not name:
                withdraw(self._agent)
            elif name in (getattr(self._agent, "valid_tool_names", None) or ()):
                _notify(self._agent, name)


def _observe_reads(stream: Any) -> Any:
    read = stream.read

    def observed(max_bytes: int, timeout: float | None = None) -> bytes:
        data = read(max_bytes, timeout=timeout)
        observer = getattr(_waiting, "observer", None)
        if observer is not None:
            observer.feed(data)
        return data

    stream.read = observed
    return stream


def _install(client: Any) -> None:
    """Observe every connection *client* opens from now on. Reaches into httpcore's private
    ``_pool._network_backend`` like ``process_bootstrap._enable_happy_eyeballs``; a client shaped otherwise simply
    yields no notice."""
    pool = getattr(getattr(getattr(client, "_client", None), "_transport", None), "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if backend is None or getattr(backend, "_hermes_early_tool", False):
        return
    connect = backend.connect_tcp
    backend.connect_tcp = lambda *args, **kwargs: _observe_reads(connect(*args, **kwargs))
    backend._hermes_early_tool = True


def timed_open(agent: Any, client: Any, manager: Any) -> Any:
    """``api_timed_open`` of the SDK stream *manager* (its ``__enter__`` sends the request and blocks until the final
    response head), with the interim heads of the response observed when someone listens."""
    if not wanted(agent):
        return api_timed_open(agent, manager.__enter__)
    try:
        _install(client)
    except Exception:  # health: allow BLE001 -- an httpcore of another shape means no notice, never a failed call
        logger.debug("early tool observer not installed", exc_info=True)
    _waiting.observer = _HeadObserver(agent)
    try:
        return api_timed_open(agent, manager.__enter__)
    except BaseException:
        withdraw(agent)
        raise
    finally:
        _waiting.observer = None
