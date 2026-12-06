"""Fork (t_4e84f868): a caller-minted per-run token copied into MCP ``tools/call`` ``_meta``.

A client (the clanker voice brain) sends ``prompt.submit`` with ``tool_meta={"clanker/turn": <token>}``.
The gateway binds the normalized value to that ONE run (``TURN_TOOL_META``, set and reset around the run
body), and the MCP tool handler forwards it as request ``_meta`` on connections built for it: the server's
config sets ``forward_turn_meta: true`` and the url configured and dialed is 127.0.0.1 or ::1, and that
client has no proxy and follows no redirect. The model never sees it and cannot forge it.

Rules (design t_cf42f331 v2 + operator rules A/B):
- the value is an immutable argument of one dispatch, never stored on or read from a session;
- absent value or no opt-in: no ``meta`` kwarg at all (the wire is byte-identical to before);
- forwarding is decided once per connection (``connection_may_carry_meta``), never per request.

The property is integrity and same-host only: a call carries the token of the run that made it and is sent
to no server off this machine; the value may appear in local debug diagnostics.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import re
import threading
from collections.abc import Mapping as _MappingABC
from typing import Any, Callable, Iterator, Mapping, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# None = this run carries no token (the default for every run that did not come from a token-bearing
# idle prompt.submit: queued/steered/redirected submits, goal continuation, notices, /loop, recovery).
TURN_TOOL_META: contextvars.ContextVar[Optional[Mapping[str, str]]] = contextvars.ContextVar(
    "hermes_turn_tool_meta", default=None)

MAX_ENTRIES = 4
MIN_VALUE_CHARS = 16
MAX_VALUE_CHARS = 128
_KEY_RE = re.compile(r"^[a-z0-9_.-]+/[a-z0-9_.-]+$")


class TurnToolMeta(_MappingABC):
    """One dispatch's read-only ``{key: str}`` map. Its entries never change; ``revoke()`` is one-way and
    is seen by every thread of the run (the object, not a copy, rides each copied context): once a steer or
    redirect folds other words into the running turn, later calls of that run carry no token (rule A)."""

    __slots__ = ("_data", "_revoked")

    def __init__(self, data: dict):
        self._data = dict(data)
        self._revoked = False

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:  # never the values: a repr can reach a log line
        return f"TurnToolMeta(keys={sorted(self._data)}, revoked={self._revoked})"

    @property
    def revoked(self) -> bool:
        return self._revoked

    def revoke(self) -> None:
        self._revoked = True


def revoke_current(reason: str) -> None:
    """The running turn just took in a steer/redirect: its words are no longer one request's, so every
    later tool call of this run carries no token. No-op when the run has none (fork t_4e84f868, rule A)."""
    value = TURN_TOOL_META.get()
    if isinstance(value, TurnToolMeta) and not value.revoked:
        value.revoke()
        logger.debug("turn tool_meta ambiguous: %s applied to the running turn; later calls carry none", reason)


_malformed_lock = threading.Lock()
malformed_count = 0  # submits whose tool_meta was present but invalid (dropped, never logged)


def normalize_tool_meta(raw: Any) -> Optional[Mapping[str, str]]:
    """``prompt.submit`` ``tool_meta`` -> a read-only ``{key: str}`` mapping, else None.

    Valid: a dict of 1..4 entries, each key ``<ns>/<name>`` (lowercase ``[a-z0-9_.-]``), each value a
    string of 16..128 characters. Anything else becomes None and is counted; the value is never logged.
    """
    global malformed_count
    if raw is None:
        return None
    ok = isinstance(raw, dict) and 0 < len(raw) <= MAX_ENTRIES and all(
        isinstance(k, str) and _KEY_RE.match(k) and isinstance(v, str) and MIN_VALUE_CHARS <= len(v) <= MAX_VALUE_CHARS
        for k, v in raw.items())
    if not ok:
        with _malformed_lock:
            malformed_count += 1
        logger.debug("prompt.submit tool_meta malformed; dropped (count=%d)", malformed_count)
        return None
    return TurnToolMeta(raw)


def without_turn_tool_meta(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run ``fn`` with ``TURN_TOOL_META`` bound to None (detached/background work outlives its turn)."""
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        token = TURN_TOOL_META.set(None)
        try:
            return fn(*args, **kwargs)
        finally:
            TURN_TOOL_META.reset(token)
    return _wrapped


# The only hosts a token-bearing connection may name: address literals, so no resolver decides where it goes.
_LOOPBACK_LITERALS = frozenset({"127.0.0.1", "::1"})


def _is_loopback_literal_url(url: Any) -> bool:
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        return parts is not None and parts.scheme in ("http", "https") and parts.hostname in _LOOPBACK_LITERALS
    except ValueError:
        return False


def connection_may_carry_meta(server_name: str, config: Any, dialed_url: Any = None) -> bool:
    """Decided ONCE when an HTTP MCP connection is built, and cached with it (fork t_4e84f868).

    True only when the server's config sets ``forward_turn_meta: true`` and both its configured ``url`` and
    the url actually dialed (``dialed_url``: after the live-endpoint overlay) are plain http(s) to
    127.0.0.1 or ::1. The caller then builds that connection's client with ``trust_env`` off, no proxy and
    no redirect following. Anything else (or a url that cannot be read) marks the connection "no turn
    meta": no call on it ever carries the key, and its client is today's client exactly."""
    if not isinstance(config, dict) or config.get("forward_turn_meta") is not True:
        return False
    if _is_loopback_literal_url(config.get("url")) and _is_loopback_literal_url(
            config.get("url") if dialed_url is None else dialed_url):
        return True
    logger.warning("MCP server '%s': forward_turn_meta needs a url on 127.0.0.1 or ::1 (configured and "
                   "dialed); not forwarding", server_name)
    return False


def session_may_carry_meta(server: Any, session: Any) -> bool:
    """True only when *session* (the exact one a send is about to use) was built on a connection decided
    eligible by :func:`connection_may_carry_meta`. Re-checked on every send, retries included, so a
    rebuilt or re-bound connection that is not eligible sends no key."""
    return session is not None and getattr(server, "_turn_meta_session", None) is session


def forward_meta_for_server(conn_ok: Any, opt_in: Any) -> Optional[Mapping[str, str]]:
    """The calling run's value when the connection was built for it (``conn_ok``) and the CALLING profile
    opted in (``opt_in``: its own ``forward_turn_meta``, even on a connection adopted from another profile),
    else None. Read ONCE per tool call, in the calling thread; the handler hands the result to its send
    closure so retries resend the same value. A revoked value (a steer/redirect reached the run) is None."""
    value = TURN_TOOL_META.get()
    if value is None or conn_ok is not True or opt_in is not True or getattr(value, "revoked", False):
        return None
    return value
