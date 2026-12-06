"""Fork (t_4e84f868): a caller-minted per-run token copied into MCP ``tools/call`` ``_meta``.

A client (the clanker voice brain) sends ``prompt.submit`` with ``tool_meta={"clanker/turn": <token>}``.
The gateway binds the normalized value to that ONE run (``TURN_TOOL_META``, set and reset around the run
body), and the MCP tool handler forwards it as request ``_meta`` to servers whose config sets
``forward_turn_meta: true`` on a loopback ``url``. The model never sees it and cannot forge it.

Rules (design t_cf42f331 v2 + operator rules A/B):
- the value is an immutable argument of one dispatch, never stored on or read from a session;
- absent value or no opt-in: no ``meta`` kwarg at all (the wire is byte-identical to before);
- the token is never logged: the SDK's debug dumps of outgoing messages are redacted here.
"""

from __future__ import annotations

import collections
import contextvars
import functools
import ipaddress
import logging
import re
import threading
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# None = this run carries no token (the default for every run that did not come from a token-bearing
# idle prompt.submit: queued/steered/redirected submits, goal continuation, notices, /loop, recovery).
TURN_TOOL_META: contextvars.ContextVar[Optional[Mapping[str, str]]] = contextvars.ContextVar(
    "hermes_turn_tool_meta", default=None)

MAX_ENTRIES = 4
MAX_VALUE_CHARS = 128
_KEY_RE = re.compile(r"^[a-z0-9_.-]+/[a-z0-9_.-]+$")

_malformed_lock = threading.Lock()
malformed_count = 0  # submits whose tool_meta was present but invalid (dropped, never logged)


def normalize_tool_meta(raw: Any) -> Optional[Mapping[str, str]]:
    """``prompt.submit`` ``tool_meta`` -> a read-only ``{key: str}`` mapping, else None.

    Valid: a dict of 1..4 entries, each key ``<ns>/<name>`` (lowercase ``[a-z0-9_.-]``), each value a
    string of 1..128 characters. Anything else becomes None and is counted; the value is never logged.
    """
    global malformed_count
    if raw is None:
        return None
    ok = isinstance(raw, dict) and 0 < len(raw) <= MAX_ENTRIES and all(
        isinstance(k, str) and _KEY_RE.match(k) and isinstance(v, str) and 0 < len(v) <= MAX_VALUE_CHARS
        for k, v in raw.items())
    if not ok:
        with _malformed_lock:
            malformed_count += 1
        logger.debug("prompt.submit tool_meta malformed; dropped (count=%d)", malformed_count)
        return None
    return MappingProxyType(dict(raw))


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


def _is_loopback_url(url: Any) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_refused_servers: set[str] = set()


def forward_meta_for_server(server_name: str, config: Any) -> Optional[Mapping[str, str]]:
    """The calling run's value when ``server_name`` opted in, else None. Read ONCE per tool call, in the
    calling thread; the handler hands the result to its send closure so retries resend the same value."""
    value = TURN_TOOL_META.get()
    if value is None or not isinstance(config, dict) or config.get("forward_turn_meta") is not True:
        return None
    if not _is_loopback_url(config.get("url")):
        if server_name not in _refused_servers:
            _refused_servers.add(server_name)
            logger.warning("MCP server '%s': forward_turn_meta needs a loopback http url; not forwarding",
                           server_name)
        return None
    return value


# ── redaction ─────────────────────────────────────────────────────────────────────────────────
# The SDK logs every outgoing message at DEBUG ("Sending client message: ..."), _meta included. Values
# sent recently are remembered (bounded) and rewritten in those records. No token sent: zero cost.
_recent_values: collections.deque[str] = collections.deque(maxlen=64)
_recent_lock = threading.Lock()
_REDACTED = "[redacted]"
_SDK_LOGGERS = ("mcp.client.streamable_http", "mcp.client.sse")


def note_sent(meta: Mapping[str, str]) -> None:
    with _recent_lock:
        for v in meta.values():
            if v not in _recent_values:
                _recent_values.append(v)


class _TurnMetaRedactor(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not _recent_values:
            return True
        with _recent_lock:
            values = list(_recent_values)
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 — a broken record is the logger's problem, not ours
            return True
        redacted = msg
        for v in values:
            if v in redacted:
                redacted = redacted.replace(v, _REDACTED)
        if redacted != msg:
            record.msg, record.args = redacted, None
        return True


_REDACTOR = _TurnMetaRedactor()


def install_redaction() -> None:
    for name in _SDK_LOGGERS:
        lg = logging.getLogger(name)
        if _REDACTOR not in lg.filters:
            lg.addFilter(_REDACTOR)


install_redaction()
