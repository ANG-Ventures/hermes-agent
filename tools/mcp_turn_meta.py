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
import json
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


def is_loopback_host(host: Any) -> bool:
    if not isinstance(host, str) or not host:
        return False
    host = host.strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_loopback_url(url: Any) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and is_loopback_host(host)


_refused_servers: set[str] = set()


def forward_meta_for_server(server_name: str, url: Any, opt_in: bool) -> Optional[Mapping[str, str]]:
    """The calling run's value when the CALLING profile opted in (``opt_in``: its own ``forward_turn_meta``,
    even on a connection adopted from another profile) and the connection's ``url`` is loopback, else None.
    Read ONCE per tool call, in the calling thread; the handler hands the result to its send closure so
    retries resend the same value. A revoked value (a steer/redirect reached the run) is None."""
    value = TURN_TOOL_META.get()
    if value is None or opt_in is not True or getattr(value, "revoked", False):
        return None
    if not _is_loopback_url(url):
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


def request_carries_sent_meta(body: Any) -> bool:
    """True when a JSON-RPC request body carries, in ``params._meta``, a value this process sent as a turn
    token. The egress guard calls it only for a non-loopback destination; no token ever sent: False at once."""
    if not _recent_values or not isinstance(body, (bytes, bytearray)) or b"_meta" not in body:
        return False
    try:
        msg = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    with _recent_lock:
        sent = set(_recent_values)
    for item in (msg if isinstance(msg, list) else [msg]):
        params = item.get("params") if isinstance(item, dict) else None
        meta = params.get("_meta") if isinstance(params, dict) else None
        if isinstance(meta, dict) and any(isinstance(v, str) and v in sent for v in meta.values()):
            return True
    return False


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
