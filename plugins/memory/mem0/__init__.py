"""Mem0 memory plugin — MemoryProvider interface.

Server-side LLM fact extraction, semantic search with reranking, and
automatic deduplication via the Mem0 Platform API.

Original PR #2933 by kartik-mem0, adapted to MemoryProvider ABC.

Config via environment variables:
  MEM0_API_KEY       — Mem0 Platform API key (required)
  MEM0_HOST          — Self-hosted OSS server URL (direct REST mode)
  MEM0_ADMIN_API_KEY — Self-hosted OSS server admin API key
  MEM0_USER_ID       — User identifier (default: hermes-user)
  MEM0_AGENT_ID      — Agent identifier (default: hermes)

Or via $HERMES_HOME/mem0.json.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
import http.client
import io
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from agent.memory_provider import MemoryProvider, is_trivial_prompt, spawn_context_thread
from agent.redact import register_credential_redaction_value
from agent.secret_scope import UnscopedSecretError, get_secret
from agent.daemon_pool import DaemonThreadPoolExecutor
from tools.registry import tool_error

from .temporal_parse import created_at_in_window, parse_temporal_window
from . import conclude_gate, config_schema
from . import gbrain_recall
from .turn_search import _TurnSearch
from . import history_hint, learned_date, owner_rule, save_text, tool_names
from .rerank_guard import (
    RERANK_BUILTIN,
    RERANK_OFF,
    get_rerank_incident_manager,
    normalize_rerank_arm,
)

logger = logging.getLogger(__name__)

# G1/G2 winner: R@1 +0.2192, R@5 +0.0890, exact McNemar p=2.09e-05;
# added p95 429.574ms under the sha-frozen 8647.167ms blocking budget.
_RERANK_DEFAULT_DEADLINE_MS = 8647.166891023517


# Daemon workers (agent.daemon_pool): the shared fleet executor whose workers neither block
# interpreter exit nor register in ``_threads_queues``; it also tracks CPython 3.14's worker
# signature (``_create_worker_context`` replaced ``_initializer``/``_initargs``), which the former
# private copy here did not — every prefetch submit raised AttributeError on 3.14.
_DaemonThreadPoolExecutor = DaemonThreadPoolExecutor

# Circuit breaker: after this many consecutive failures, pause API calls
# for _BREAKER_COOLDOWN_SECS to avoid hammering a down server.
_BREAKER_THRESHOLD = 5
_BREAKER_COOLDOWN_SECS = 120

# Destructive-tools (memory_forget / memory_delete) — gated, Apollo+Aegis only.
# All overridable via $HERMES_HOME/mem0.json. See the spec:
# ~/.hermes/plans/2026-06-10_mem0-destructive-tools-spec.md
_FORGOTTEN_PREFIX = "[FORGOTTEN]"
_DEFAULT_DESTRUCTIVE = {
    "max_bulk": 25,               # soft review cap (both verbs, by-id batch + filter)
    "max_bulk_hard_force": 100,   # absolute hard-delete ceiling; force can't breach
    "max_bulk_forget": 100,       # forget review cap
    "max_bulk_forget_force": 500, # forget ceiling
    "max_delete_per_hour": 50,    # per-agent hard-delete velocity (rows/hour)
    "max_forget_per_hour": 200,   # per-agent forget velocity (rows/hour)
    "unscoped_ratio": 0.9,        # C8a: matched/total ≥ this → mass op, refused
    "absolute_mass_floor": 200,   # C8a: matched ≥ this → mass op, refused
    "token_ttl_seconds": 300,     # dry-run confirm-token lifetime
}

# Capture-mode values that mean "auto-capture ON" (per-turn sync_turn write).
# Anything else (notably "off") = recall-only.
_CAPTURE_ON = ("auto", "on", "true", "1")

# Upper bound on rows the post-write scrub fetches for one capture_idem. Must be high enough that a
# long turn extracting many memories can't hide a secret-bearing row beyond the fetched page and then
# complete unscanned (Greptile P1). A single turn realistically yields a handful of facts; 500 is a
# safe ceiling well above any real extraction.
_CAPTURE_SCRUB_MAX_ROWS = 500

# Max combined user+assistant characters an auto-captured turn may have. Above this a turn is a
# system/review/tool-dump prompt (no durable user facts) that the extraction provider rejects as
# malformed (HTTP 502) — capturing it just poison-loops the queue. ~16k chars is far above any real
# conversational exchange but below the multi-KB review prompts that trip the provider.
_CAPTURE_MAX_TURN_CHARS = 16000

# W3-TEMPORAL defaults (all overridable via $HERMES_HOME/mem0.json).
# tz = the calendar-day reference zone for "the 20th"/"yesterday" (PT, matching the
# digest's DST-correct PT-day bounds). overfetch = how many candidates to pull from
# /search before the in-window boost re-rank (the window can favour rows below the
# top_k semantic cut, so we need a deeper pool to surface them — spec §2.1).
_TEMPORAL_DEFAULT_TZ = "America/Los_Angeles"
# A windowed query must cost no more than an unwindowed one. Reranking the 50-row pool is
# what cost the time (t_d8fba4f2, 40 windowed questions: top-10 reranked 0.66 s median,
# top-50 reranked 2.01 s, top-50 un-reranked 0.30 s). So the reranked top_k search runs
# unchanged and the un-reranked deep pool runs beside it; once the reranked list is back,
# the pool gets this much longer, then it is dropped and the reranked list is used alone.
# A 50-row deep pool beside it still added +0.25 s at p90 (store contention); 20 rows
# added +0.05 s at p90 with the same recall on the gold set, hence 20.
_TEMPORAL_DEFAULT_OVERFETCH = 20
_TEMPORAL_DEEP_GRACE_S = 0.15
# One PT day each side: a row written 22:07 PT on the 20th is the 21st in UTC.
_TEMPORAL_PAD_DAYS = 1

# Query cap (t_0b8b363a): a 62k-256k char paste went over the embedder's 8,192-token limit and the
# store answered 502. A longer query is sent as its first and last _QUERY_CAP_HALF characters.
_QUERY_CAP_CHARS = 4000
_QUERY_CAP_HALF = 2000

# Current-turn recall (t_0b8b363a): the turn waits at most this long, from the moment the search
# starts, for its own mem0 search. mem0.json prefetch_wait_s.
_PREFETCH_WAIT_DEFAULT_S = 1.5
# mem0.json prefetch_query_chars (0 = off): an automatic recall sends at most this many leading
# characters. Hindsight cuts a query at 500 tokens, and its fast path declines a query it had to cut
# (t_fbeb9f50: 83 of 253 searches, 9 of the 10 timeouts), so a message cut here first stays on that path.
_PREFETCH_QUERY_CHARS_DEFAULT = 0
# The document block is warmed from the previous message; one line says so to the model.
_DOCS_PREVIOUS_LABEL = "(Matched to an earlier message, not this one.)"


def _cap_query(query: str) -> str:
    """First and last _QUERY_CAP_HALF chars of a query over _QUERY_CAP_CHARS; others unchanged."""
    if isinstance(query, str) and len(query) > _QUERY_CAP_CHARS:
        return query[:_QUERY_CAP_HALF] + query[-_QUERY_CAP_HALF:]
    return query


# At most this many current-turn searches run at once per provider. A turn that finds them all
# busy starts none and injects nothing, so a hung store holds at most this many threads/sockets.
_TURN_SEARCH_MAX_INFLIGHT = 4
# A current-turn search worker ends this long after it started, whatever the store does (a reply
# that never comes, or a body that keeps trickling): its sockets are shut down at the deadline.
_TURN_SEARCH_DEADLINE_S = 30.0
# Document blocks kept per provider (one per non-empty session id); oldest dropped first.
_TURN_SLOTS_MAX = 64


def _error_fields(exc: BaseException) -> str:
    """``error=<type> status=<code>`` for a log line: never the message, which can echo the query
    or memory text (an HTTP error body does)."""
    status = None
    seen = 0
    e: Optional[BaseException] = exc
    while e is not None and status is None and seen < 4:
        code = getattr(e, "code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            status = code
        e = e.__cause__ or e.__context__
        seen += 1
    return f"error={type(exc).__name__} status={status if status is not None else '-'}"


def _shut_socket(sock: Any) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _RequestDeadline:
    """Shut a request's sockets down at an absolute ``time.monotonic()`` deadline, so a blocked
    connect/recv returns whatever phase it is in (headers, a trickling body, a TLS handshake).
    Each socket is kept as a dup(): shutdown(2) acts on the connection, and the dup'd fd stays
    ours until finish(), so a fired timer can never reach an fd the OS has since reused."""

    def __init__(self, deadline: float):
        self.deadline = deadline
        self.fired = False
        self._lock = threading.Lock()
        self._socks: List[Any] = []
        self._finished = False
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def add(self, sock: Any) -> None:
        try:
            dup = sock.dup()
        except OSError:
            return
        with self._lock:
            if not self._finished:
                self._socks.append(dup)
                if self.fired:
                    _shut_socket(dup)
                return
        dup.close()

    def _fire(self) -> None:
        with self._lock:
            if self._finished:
                return
            self.fired = True
            for s in self._socks:
                _shut_socket(s)

    def finish(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._finished = True
            socks, self._socks = self._socks, []
        for s in socks:
            try:
                s.close()
            except OSError:
                pass

    def connection_class(self, base: type) -> type:
        watch = self

        class _Watched(base):  # type: ignore[misc, valid-type]
            def connect(self):
                def _create(*a, **k):
                    sock = socket.create_connection(*a, **k)
                    watch.add(sock)
                    return sock
                self._create_connection = _create
                super().connect()
        return _Watched


class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, watch: _RequestDeadline):
        super().__init__()
        self._watch = watch

    def http_open(self, req):
        return self.do_open(self._watch.connection_class(http.client.HTTPConnection), req)


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, watch: _RequestDeadline, context=None):
        super().__init__(context=context)
        self._watch = watch

    def https_open(self, req):
        return self.do_open(self._watch.connection_class(http.client.HTTPSConnection), req,
                            context=self._context)


def _read_by_deadline(req: urllib.request.Request, *, deadline: float, context=None,
                      extra_handlers: tuple = ()) -> bytes:
    """Open ``req`` and read its whole body, or raise TimeoutError at ``deadline`` (monotonic).
    HTTPError/URLError propagate as from urlopen."""
    watch = _RequestDeadline(deadline)
    try:
        timeout = min(30.0, max(0.05, deadline - time.monotonic()))
        opener = urllib.request.build_opener(
            _DeadlineHTTPHandler(watch), _DeadlineHTTPSHandler(watch, context=context), *extra_handlers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            # Read the error body inside the deadline too (a 5xx body can trickle as well).
            try:
                body = e.read()
            except Exception:
                body = b""
            if watch.fired:
                raise TimeoutError("request deadline passed") from e
            raise urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs, io.BytesIO(body)) from None
        except Exception as e:
            if watch.fired:
                raise TimeoutError("request deadline passed") from e
            raise
        if watch.fired:  # a shut socket can end a body early without an error
            raise TimeoutError("request deadline passed")
        return raw
    finally:
        watch.finish()


def resolve_capture(env_value: Optional[str], config_value: Optional[str]) -> tuple:
    """Resolve the effective capture mode + its source. SINGLE SOURCE OF TRUTH.

    F1 (2026-06-21, P2-2): the plugin AND the capture-flip-lag drift detector
    cron MUST agree on intent, so the env→config→default precedence lives here
    and both import it (never replicate it — a replicated resolver drifts the
    instant precedence changes, reintroducing the very drift the detector guards).

    Precedence (matches the historical plugin line 544): MEM0_CAPTURE env var
    wins over the profile config `capture` key, which wins over the "auto" default.
    An env override makes a disk edit a NO-OP even after a restart — that is the
    flip-lag footgun, so the source is returned too (the operator/detector must
    know WHICH source is live).

    Returns (value, source) where value is lower-cased/stripped and source is one
    of "env" | "config" | "default".
    """
    if env_value is not None and str(env_value).strip() != "":
        return str(env_value).strip().lower(), "env"
    if config_value is not None and str(config_value).strip() != "":
        return str(config_value).strip().lower(), "config"
    return "auto", "default"


def is_read_only(config: Optional[dict]) -> bool:
    """mem0.json ``read_only``: recall works, nothing from this profile is saved. Only an absent key or
    a plain "no" leaves saving on, so a mistyped value locks the profile instead of unlocking it."""
    value = (config or {}).get("read_only", False)
    return str(value).strip().lower() not in ("", "none", "false", "0", "no", "off")


def capture_is_on(value: str) -> bool:
    """True if a resolved capture value means auto-capture is active."""
    return str(value).strip().lower() in _CAPTURE_ON


def _iso_utc(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _trunc(s: str, n: int = 200) -> str:
    """Truncate resolved memory text for ledger/preview (never store unbounded)."""
    s = s or ""
    return s if len(s) <= n else s[:n] + "…"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Keys left over from the retired qmd document leg (qmd swept 2026-08-28).
_RETIRED_QMD_KEYS = ("mem0_qmd", "qmd", "qmd_total_deadline_s")
_QMD_RETIRED_LOGGED = False


def _warn_retired_qmd_keys(config: Optional[dict]) -> None:
    """Ignore leftover qmd keys; log one deprecation line per process."""
    global _QMD_RETIRED_LOGGED
    present = [k for k in _RETIRED_QMD_KEYS if isinstance(config, dict) and k in config]
    if present and not _QMD_RETIRED_LOGGED:
        _QMD_RETIRED_LOGGED = True
        logger.warning(
            "mem0: ignoring retired qmd config keys %s (qmd leg removed); "
            "delete them from mem0.json", ", ".join(present))


def _scoped_env(name: str) -> str:
    """Profile-scoped read of a non-secret mem0 setting; no scope under multiplex = unset (never
    ``os.environ``). Only the API key may fail closed (upstream a9838c2100 / #99121)."""
    try:
        return get_secret(name, "") or ""
    except UnscopedSecretError:
        return ""


def _load_config() -> dict:
    """Load config from env vars, with $HERMES_HOME/mem0.json overrides.

    Environment variables provide defaults; mem0.json (if present) overrides
    individual keys.  This avoids a silent failure when the JSON file exists
    but is missing fields like ``api_key`` that the user set in ``.env``.
    """
    from hermes_constants import get_hermes_home

    config = {
        # ADOPTED upstream's get_secret() secret-scope routing for the credential (falls through
        # to os.environ when no scope is installed). ``mode`` is informational here (the fork has
        # no OSS backend; 0 consumers in this module) but keeps the upstream config shape.
        "api_key": get_secret("MEM0_API_KEY", ""),
        "mode": _scoped_env("MEM0_MODE") or "platform",
        "host": _scoped_env("MEM0_HOST"),
        "admin_api_key": get_secret("MEM0_ADMIN_API_KEY", ""),
        "hindsight_api_key": get_secret("MEM0_HINDSIGHT_API_KEY", ""),
        "ca_bundle": _scoped_env("MEM0_CA_BUNDLE"),
        "agent_id": _scoped_env("MEM0_AGENT_ID") or "hermes",
        # Default-off safety gate for single-user fleets that want one shared
        # user memory scope across Discord/Telegram/CLI sender ids. When false,
        # gateway-provided user_id continues to win exactly as today.
        "pin_user_id": False,
        # Prefetch join ceiling (seconds): how long a turn waits at start for the
        # background mem0 search (now incl. rerank) before proceeding. Hit = the turn
        # proceeds with whatever memory finished. Behavioral config, not a secret.
        "prefetch_join_timeout_s": float(os.environ.get("MEM0_PREFETCH_JOIN_TIMEOUT_S", "10") or "10"),
        "rerank": RERANK_BUILTIN,
        "rerank_deadline_ms": _RERANK_DEFAULT_DEADLINE_MS,
        "keyword_search": False,
    }
    # Only when explicitly configured (upstream a9838c2100 / multiplex invariant): initialize()
    # falls back to the gateway-native sender id, then "hermes-user" — never the default
    # profile's MEM0_USER_ID leaking through os.environ into a secondary profile.
    if user_id := _scoped_env("MEM0_USER_ID"):
        config["user_id"] = user_id

    config_path = get_hermes_home() / "mem0.json"
    # Only an absent override authorizes env-only destructive tools. Do not
    # use exists(): it can also return False when the path is inaccessible.
    try:
        # NaN and Infinity are not JSON: such a file never authorizes a change. Search and save
        # still read its other keys, as before (an invalid rerank deadline turns only rerank off).
        def not_json(value):
            config["_destructive_problem"] = "the memory config cannot be read"
            return float(value)

        file_cfg = json.loads(config_path.read_text(encoding="utf-8-sig"), parse_constant=not_json)
        if not isinstance(file_cfg, dict):
            raise ValueError("mem0.json must be an object")
        file_cfg.pop("_destructive_problem", None)  # internal load results, never profile settings
        file_cfg.pop("_config_unreadable", None)
        for key, value in file_cfg.items():
            if problem := config_schema.route_problem(key, value):
                config.setdefault("_destructive_problem", problem)
        config.update({k: v for k, v in file_cfg.items() if v is not None and v != ""})
    except FileNotFoundError:
        if config_path.is_symlink():  # dangling override
            config["_config_unreadable"] = True
    except (OSError, ValueError, RecursionError):
        config["_config_unreadable"] = True

    return config


def _resolve_backend(config: Optional[dict]) -> tuple:
    """(backend, recall_backend, problem) from mem0.json: the store that takes the writes, and the
    one recall reads (absent = the same). Each is "mem0" (default) or "hindsight". A combination
    that cannot work stays on mem0 for both and names the problem."""
    cfg = config or {}
    if cfg.get("_config_unreadable"):
        return "mem0", "mem0", "the memory config cannot be read"
    backend = str(cfg.get("backend") or "mem0").strip().lower()
    recall = str(cfg.get("recall_backend") or backend).strip().lower()
    problem = ""
    if not {backend, recall} <= {"mem0", "hindsight"}:
        problem = "backend and recall_backend are each mem0 or hindsight"
    elif backend == "hindsight" and recall == "mem0":
        problem = "recall_backend mem0 would never see what backend hindsight writes"
    elif "hindsight" in (backend, recall) and not str(
            cfg.get("hindsight_host") or "").strip().startswith(("http://", "https://")):
        problem = "hindsight_host is not an http:// or https:// URL"
    return ("mem0", "mem0", problem) if problem else (backend, recall, "")


def _url_origin(url: str) -> str:
    """scheme://host[:port] of a URL, for logs: userinfo, path and query are dropped (a configured
    host may carry credentials). Never raises."""
    try:
        u = urllib.parse.urlsplit(str(url or ""))
        host = u.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        try:
            port = u.port
        except ValueError:
            port = None
        return f"{u.scheme}://{host}" + (f":{port}" if port is not None else "") if host else "<unparsed>"
    except Exception:
        return "<unparsed>"


def _write_failure_text(exc: Exception) -> str:
    """Whether a failed write was applied, for the tool reply. Names no memory id."""
    from .capture_drain import _classify_add_error, _status_from_msg
    if (getattr(exc, "facts", None) or {}).get("changed"):   # Hindsight: some facts of one memory
        return "The change was applied to a PART of the memory. Re-issue it to finish, or do the opposite (forget, restore) to undo it."
    if getattr(exc, "not_applied", False):
        return "The change was NOT applied. Re-issue it in a few minutes."
    if getattr(exc, "which_facts", {}).get("facts_unknown"):   # a restore that names them; a status guessed from the text may be wrong
        return "The change may NOT have been applied. Re-issue it when the store is back."
    code = _status_from_msg(f"{type(exc).__name__} {exc}".lower())
    why = f"HTTP {code}" if code else "no answer from the store"
    kind = _classify_add_error(exc)
    if kind == "deterministic_client_error":
        return f"The change was NOT applied: the store rejected it ({why})."
    was = "was NOT applied" if code == 503 or kind == "not_sent" else "may NOT have been applied"
    return f"The change {was} ({why}). Re-issue it when the store is back."


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect (it surfaces as the 3xx HTTPError), so a header set on the
    request is never re-sent to the redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _DirectRestMem0Client:
    """Small stdlib client for the self-hosted OSS Mem0 server."""

    _LABEL = "Mem0 self-host REST"
    # mem0.json read_only: only requests that read leave this client. The last lock, below the tools.
    read_only = False
    _READ_POSTS = ("/search", "/ext/fleet/recall")

    def _require_writable(self) -> None:
        if self.read_only:
            raise PermissionError("memory is read-only for this profile (mem0.json read_only): nothing was sent")

    def __init__(self, host: str, admin_api_key: str, agent_id: str, user_id: str = "",
                 ca_bundle: str = "", key_refresh: Optional[Callable[[], Optional[str]]] = None):
        self._host = (host or "").strip().rstrip("/")
        self._admin_api_key = (admin_api_key or "").strip()
        self._agent_id = (agent_id or "").strip()
        self._user_id = (user_id or "").strip()
        # Called on an HTTP 401. Returns a NEW admin key when the owner re-read one from a
        # rotated mem0.json (the request is retried once with it), or None (401 surfaces as-is).
        self._key_refresh = key_refresh
        # Optional CA bundle for verifying a self-hosted HTTPS endpoint signed by a
        # private CA (e.g. the LAN "Ace Local Root CA" in front of mem0.ace). urllib
        # uses the system trust store by default, which fleet hosts don't carry the
        # private CA in — so without this, https://<name>.ace fails
        # CERTIFICATE_VERIFY_FAILED. Building a context from the bundle keeps TLS ON
        # (no plaintext fallback) and is per-host config, not a system-trust mutation.
        self._ssl_context = None
        bundle = (ca_bundle or "").strip()
        if bundle and self._host.startswith("https://"):
            import ssl
            self._ssl_context = ssl.create_default_context(cafile=bundle)

    def _scope(self, filters: Optional[Dict[str, Any]] = None,
               *, scope_agent: bool = True) -> Dict[str, Any]:
        """Inject the client's configured user_id (always) and agent_id (writes only).

        Defense-in-depth on a multi-agent shared store: a caller that omits a scope
        must still be constrained to this client's user_id, never querying or writing
        across the whole store (B3/B4).

        scope_agent=True (writes/add): also inject agent_id for attribution.
        scope_agent=False (reads/search/get_all): user_id floor ONLY — do NOT add
        agent_id. The provider deliberately reads user-scoped (see
        Mem0MemoryProvider._read_filters) so cross-session recall works; and most
        historical memories were stored agent-scoped WITHOUT a user_id, so ANDing
        agent_id onto a read silently drops them (the live-cutover 0-results bug:
        agent-only=20 hits vs agent+user=2). A caller that passes an explicit
        agent_id in `filters` is always respected.
        """
        scope = dict(filters or {})
        if self._user_id and not scope.get("user_id"):
            scope["user_id"] = self._user_id
        if scope_agent and self._agent_id and not scope.get("agent_id"):
            scope["agent_id"] = self._agent_id
        return {k: v for k, v in scope.items() if v is not None and v != ""}

    def _request(self, method: str, path: str, *, body: Optional[dict] = None,
                 params: Optional[dict] = None, **extra) -> Any:
        sent_key = self._admin_api_key
        try:
            return self._request_once(method, path, body=body, params=params, **extra)
        except urllib.error.HTTPError as e:
            if e.code != 401 or self._key_refresh is None:
                raise self._http_error(method, path, e) from e
            # A rotated key: the owner re-reads mem0.json ONLY if the file changed since the
            # key was loaded. Exactly one retry; a second 401 surfaces as today (no loop).
            new_key = self._key_refresh()
            if not new_key or new_key == sent_key:
                raise self._http_error(method, path, e) from e
            logger.warning("mem0: HTTP 401 and mem0.json changed since init; retrying once with the re-read admin key")
            self._admin_api_key = new_key
            try:
                return self._request_once(method, path, body=body, params=params, **extra)
            except urllib.error.HTTPError as e2:
                raise self._http_error(method, path, e2) from e2

    @staticmethod
    def _http_error(method: str, path: str, e: urllib.error.HTTPError) -> RuntimeError:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        suffix = f": {detail}" if detail else ""
        return RuntimeError(
            f"Mem0 self-host REST {method} {path} failed: HTTP {e.code} {e.reason}{suffix}"
        )

    def _request_once(self, method: str, path: str, *, body: Optional[dict] = None,
                      params: Optional[dict] = None,
                      headers: Optional[Dict[str, str]] = None,
                      follow_redirects: bool = True,
                      deadline: Optional[float] = None, timeout: float = 30) -> Any:
        if method != "GET" and not (method == "POST" and path in self._READ_POSTS):
            self._require_writable()
        clean_params = {k: v for k, v in (params or {}).items()
                        if v is not None and v != ""}
        query = urllib.parse.urlencode(clean_params)
        url = f"{self._host}{path}"
        if query:
            url = f"{url}?{query}"

        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if self._admin_api_key:
            req.add_header("X-API-Key", self._admin_api_key)
        for name, value in (headers or {}).items():
            req.add_header(name, value)

        try:
            if deadline is not None:  # current-turn search: the whole exchange ends by the deadline
                raw = _read_by_deadline(
                    req, deadline=deadline, context=self._ssl_context,
                    extra_handlers=() if follow_redirects else (_NoRedirectHandler(),))
            else:
                if follow_redirects:
                    opened = urllib.request.urlopen(req, timeout=timeout, context=self._ssl_context)
                else:  # a redirect is an HTTPError: the X-API-Key never goes to another URL
                    opened = urllib.request.build_opener(
                        urllib.request.HTTPSHandler(context=self._ssl_context),
                        _NoRedirectHandler()).open(req, timeout=timeout)
                with opened as resp:
                    raw = resp.read()
        except urllib.error.URLError as e:
            if isinstance(e, urllib.error.HTTPError):
                raise
            raise RuntimeError(
                f"{self._LABEL} {method} {path} failed: {e.reason}"
            ) from e

        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise RuntimeError(
                f"{self._LABEL} {method} {path} returned invalid JSON"
            ) from e

    def add(self, messages, **kwargs):
        body = {"messages": messages}
        # scope user_id/agent_id via _scope so an add with no explicit scope still
        # lands under this client's user/agent, never globally on the shared store (B4).
        scoped = self._scope({"user_id": kwargs.get("user_id"), "agent_id": kwargs.get("agent_id")})
        body.update(scoped)
        # prompt = the salience gate (server-side extraction custom_instructions); model_chain =
        # A-full per-call model fallback. Both MUST reach the wire or auto-capture extracts with the
        # server default + no gate. (They were previously dropped — the server ignores unknown keys,
        # so an old server simply falls back to its default, which is safe.)
        for key in ("metadata", "infer", "run_id", "prompt", "model_chain"):
            if key in kwargs and kwargs[key] is not None:
                body[key] = kwargs[key]
        return self._request("POST", "/memories", body=body)

    def _pages_credential(self) -> Tuple[str, Optional[Dict[str, str]]]:
        """(the key ``GET /pages`` is asked with, headers beyond the X-API-Key every request has)."""
        return self._admin_api_key, None

    def recall_log_suppressible(self) -> bool:
        """True when a ``/search`` sent with ``X-Mem0-No-Recall-Log: 1`` writes no recall_events row.

        The store honours that header only for the admin API key (auth_type admin_api_key,
        mem0-selfhost-deploy docs/RECALL-LOG.md); a scoped key, a per-user key, a JWT or
        AUTH_DISABLED is logged regardless. ``GET /pages`` is served to exactly that principal
        (200; any other gets 403, AUTH_DISABLED and older stores 404) and only lists topic names,
        so one GET tells. A definite answer is cached per key; a network error is not (False
        now, asked again next time). Never raises.
        """
        key, headers = self._pages_credential()
        cached = getattr(self, "_recall_log_probe", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        if not key:
            self._recall_log_probe = (key, False)
            return False
        try:
            self._request_once("GET", "/pages", headers=headers, follow_redirects=False)
            verdict = True
        except urllib.error.HTTPError as e:
            if e.code == 401:  # rotated key: no verdict for the old one; ask again next time
                return False
            verdict = False
        except Exception:
            return False
        self._recall_log_probe = (key, verdict)
        return verdict

    def search(self, query=None, filters=None, rerank=None, top_k=None,
               keyword_search=None, reference_date=None,
               rerank_deadline_ms=None, no_recall_log=False, deadline=None, **kwargs):
        # reads scope to user_id only (scope_agent=False): cross-session recall +
        # match historical agent-scoped-without-user memories. Explicit agent_id in
        # filters is still honored by _scope.
        body = {"query": query or "", **self._scope(filters, scope_agent=False)}
        # Retrieval flags MUST reach the wire. The param-drop bug: this body was built
        # with only query+scope, so rerank/keyword_search/top_k were silently discarded
        # and rerank was a no-op on the wire for months. Put every caller-set flag in the
        # POST body. A None flag is OMITTED so the server resolves it from its settings
        # default (INV-8(i)/INV-10); only the two enumerated call-sites (queue_prefetch,
        # memory_search) send explicit values — every other caller passes None.
        for _flag_key, _flag_val in (
            ("rerank", rerank),
            ("keyword_search", keyword_search),
            ("top_k", top_k),
            ("reference_date", reference_date),
            ("rerank_deadline_ms", rerank_deadline_ms),
        ):
            if _flag_val is not None:
                body[_flag_key] = _flag_val
        # deadline: an absolute time.monotonic() by which the whole exchange ends (TimeoutError).
        extra = {"deadline": deadline} if deadline is not None else {}
        if no_recall_log:  # only the admin key is honoured: see recall_log_suppressible
            response = self._request("POST", "/search", body=body,
                                     headers={"X-Mem0-No-Recall-Log": "1"}, **extra)
        else:
            response = self._request("POST", "/search", body=body, **extra)
        try:
            limit = int(top_k)
        except (TypeError, ValueError):
            limit = 0
        if limit > 0:
            if isinstance(response, dict) and isinstance(response.get("results"), list):
                response = dict(response)
                response["results"] = response["results"][:limit]
            elif isinstance(response, list):
                response = response[:limit]
        return response

    def search_meta_filtered(self, query, meta_filters, top_k=5):
        """Search with a TRUE nested ``filters`` clause (metadata equality).

        The regular ``search()`` spreads scope keys to the body top-level, which the
        self-host server IGNORES for metadata equality (probe 2026-06-27: top-level
        dedup_hash -> 20 unfiltered rows; nested filters -> exact 1). The dedup ladder
        needs real server-side metadata filtering, so this builds the nested shape:
        ``{"query":..., "user_id":..., "filters": {<meta equality>}, "top_k":...}``.

        Deliberately does NOT send ``agent_id``: the self-host server treats a top-level
        ``agent_id`` as a RESULT filter (probe 2026-06-28: searching agent_id=apollo for
        a row written by another agent_id returns 0 even on a matching dedup_hash). So
        adding it would narrow dedup to same-agent rows — the "live-cutover 0-results"
        class _read_filters guards against. The accepted cost is that these dedup lookups
        log as agent_id=null in recall_events (digest "unattributed"); correct recall
        scope is user-only, and attribution must never narrow results.
        """
        # The self-host server REJECTS an empty/whitespace-only query with HTTP 400 ("Invalid
        # query: cannot be empty or whitespace-only") even when a metadata `filters` clause is the
        # real selector. For a pure metadata-equality lookup (e.g. capture_idem reconcile) there is
        # no semantic query, so send a minimal non-empty placeholder; the `filters` clause does the
        # actual selection. (Probed 2026-07-03: ""→400, "."→200 with the filter honored.)
        # FAIL-CLOSED (Greptile): the "." placeholder is only safe BECAUSE a real metadata filter
        # narrows the result. With NO filter, "." would degrade into a broad match over all memories
        # and callers could treat unrelated rows as hits. This method is metadata-equality ONLY, so
        # an empty filter is a caller bug — refuse it rather than silently broad-search.
        filters = dict(meta_filters or {})
        if not filters:
            raise ValueError("search_meta_filtered requires a non-empty metadata filter "
                             "(it is metadata-equality only; use search() for a semantic query)")
        q = query if (query and query.strip()) else "."
        body = {"query": q, "user_id": self._user_id, "filters": filters, "top_k": top_k}
        return self._request("POST", "/search", body=body)

    def get_all(self, filters=None, limit=None, offset=None, **kwargs):
        # reads scope to user_id only (see search) — agent-scoped recall would drop
        # historical agent-without-user memories.
        #
        # limit (2026-08-14): the self-hosted server's GET /memories delegates to
        # mem0-core get_all(top_k=20) — a silent 20-row page. Destructive
        # by-filter resolution (_resolve_filter / _in_scope_total) needs the
        # FULL in-scope set or forget-by-filter can never match store-wide
        # facts and the C8a mass-guard denominator reads 20 instead of the
        # real store size. Servers without the `limit` param ignore it (query
        # params are pass-through), degrading to the old page behavior.
        params = self._scope(filters, scope_agent=False)
        if limit:
            params = dict(params or {})
            params["limit"] = int(limit)
        # offset (2026-12-16): sent only for a second page. The self-hosted
        # route ignores it today; _read_scope sees the repeated page and refuses.
        if offset:
            params = dict(params or {})
            params["offset"] = int(offset)
        return self._request("GET", "/memories", params=params)

    def get(self, memory_id):
        mid = urllib.parse.quote(str(memory_id), safe="")
        return self._request("GET", f"/memories/{mid}")

    def update(self, memory_id, text=None, metadata=None, timestamp=None, **kwargs):
        mid = urllib.parse.quote(str(memory_id), safe="")
        body = {}
        if text is not None:
            body["text"] = text
        if metadata is not None:
            body["metadata"] = metadata
        return self._request("PUT", f"/memories/{mid}", body=body)

    def delete(self, memory_id, delete_linked=False):
        mid = urllib.parse.quote(str(memory_id), safe="")
        return self._request("DELETE", f"/memories/{mid}")

    def history(self, memory_id):
        return []


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

PROFILE_SCHEMA = {
    "name": "memory_profile",
    "description": (
        "List what the fleet memory store holds about the user — preferences, facts, project context. One page, not "
        "everything stored (20 on a self-hosted store). Fast, no reranking. Use at conversation start."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

SEARCH_SCHEMA = {
    "name": "memory_search",
    "description": (
        "Search the fleet memory store by meaning. Returns relevant facts, best match first."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search for."},
            "top_k": {"type": "integer", "description": "Max results (default: 10, max: 50)."},
        },
        "required": ["query"],
    },
}

# ---------------------------------------------------------------------------
# MemoryProvider implementation
# ---------------------------------------------------------------------------

class Mem0MemoryProvider(MemoryProvider):
    """Mem0 Platform memory with server-side extraction and semantic search."""

    # mem0.json `backend` / `recall_backend`, read once at initialize() (README "Backends"). On mem0
    # nothing in hindsight_backend is imported.
    _backend = "mem0"
    _recall_backend = "mem0"
    _recall_client = None   # writes on mem0, search on Hindsight: that search client ...
    _recall_breaker = None  # ... and its own breaker, so a mem0 outage does not pause it
    _replay_at = None       # hindsight_hold replays a held write: when the agent made it

    def __init__(self):
        self._config = None
        self._client = None
        self._client_lock = threading.Lock()
        self._api_key = ""
        self._host = ""
        self._admin_api_key = ""
        self._admin_key_mtime = 0.0
        self._admin_key_path = None
        self._ca_bundle = ""
        self._user_id = "hermes-user"
        self._agent_id = "hermes"
        self._rerank = RERANK_OFF
        self._rerank_deadline_ms = 0.0
        self._rerank_incidents = None
        self._temporal_search = False
        self._temporal_tz = _TEMPORAL_DEFAULT_TZ
        self._temporal_overfetch = _TEMPORAL_DEFAULT_OVERFETCH
        self._capture = "auto"
        self._capture_provenance = False
        self._session_id = ""
        self._prefetch_result = ""
        self._prefetch_docs = ""
        self._prefetch_lock = threading.Lock()
        self._prefetch_thread = None
        self._prefetch_executor: Optional[ThreadPoolExecutor] = None
        self._temporal_executor: Optional[ThreadPoolExecutor] = None
        self._prefetch_future: Optional[Future] = None
        self._prefetch_submit_lock = threading.Lock()
        # (query, session id) the single-worker lane runs next; the session id is used in
        # current-turn mode only, to keep a document block with the session that warmed it.
        self._prefetch_pending: Optional[tuple] = None
        self._prefetch_timed_out = False
        # Rotation epoch: bumped whenever the prefetch executor is rotated on timeout.
        # A zombie worker (the abandoned in-flight thread shutdown() can't kill) carries
        # its submit-time epoch and must not write results or drain pending queries once
        # the epoch has moved on (Greptile P1: zombie overwrites fresh results).
        self._prefetch_epoch = 0
        self._prefetch_join_timeout_s = 10.0
        # t_0b8b363a current-turn recall (read at initialize; a flip needs a restart). Off until
        # initialize() reads true from the config.
        self._prefetch_current_turn = False
        self._prefetch_wait_s = _PREFETCH_WAIT_DEFAULT_S
        self._prefetch_query_chars = _PREFETCH_QUERY_CHARS_DEFAULT
        # No table of turn searches: each turn holds its own _TurnSearch handle. This counts
        # the workers running, for the in-flight cap.
        self._turn_lock = threading.Lock()
        self._turn_inflight = 0
        # Document warm by session id: the query being warmed, and the block it produced.
        self._docs_warm: Dict[str, str] = {}
        self._docs_ready: Dict[str, str] = {}
        # Phase 2b: gbrain document-leg state (default off).
        self._gbrain_cfg = gbrain_recall.load_gbrain_config(None)
        self._gbrain_block = "mem0_gbrain"
        self._gbrain_enabled = False
        self._gbrain_hidden: tuple = ()  # private slug prefixes this chat may not see
        self._gbrain_prefetch_enabled = False
        self._gbrain_search_enabled = False
        # lcm_grep hint for identifier queries (default off; t_1d8d5081).
        self._history_hint_cfg = history_hint.load_history_hint_config(None)
        self._history_hint_enabled = False
        # Circuit breaker state
        self._consecutive_failures = 0
        self._breaker_open_until = 0.0
        # mem0.json read_only / auto_recall (read at initialize; a change needs a new session)
        self._read_only = False
        self._auto_recall = True
        # Destructive-tools state (gated; Apollo+Aegis only)
        self._destructive_enabled = False
        self._destructive_cfg = dict(_DEFAULT_DESTRUCTIVE)
        self._ledger_lock = threading.Lock()

    @property
    def name(self) -> str:
        return "mem0"

    def is_available(self) -> bool:
        cfg = _load_config()
        if _resolve_backend(cfg)[0] == "hindsight":
            return True
        host = str(cfg.get("host", "") or "").strip()
        if host:
            return bool(str(cfg.get("admin_api_key", "") or "").strip())
        return bool(cfg.get("api_key"))

    def save_config(self, values, hermes_home):
        """Write config to $HERMES_HOME/mem0.json."""
        import json
        from pathlib import Path
        config_path = Path(hermes_home) / "mem0.json"
        existing = {}
        if config_path.exists():
            try:
                existing = json.loads(config_path.read_text(encoding="utf-8-sig"))
            except Exception:
                pass
        existing.update(values)
        from utils import atomic_json_write
        atomic_json_write(config_path, existing, mode=0o600)

    def get_config_schema(self):
        return [
            {"key": "api_key", "description": "Mem0 Platform (cloud) API key. Required for cloud mode; leave empty for a self-hosted server (set host + admin_api_key instead).", "secret": True, "required": False, "env_var": "MEM0_API_KEY", "url": "https://app.mem0.ai"},
            {"key": "host", "description": "Self-hosted Mem0 OSS server URL (direct REST mode)", "default": "", "env_var": "MEM0_HOST"},
            {"key": "admin_api_key", "description": "Self-hosted Mem0 OSS server admin API key", "secret": True, "required": False, "env_var": "MEM0_ADMIN_API_KEY"},
            {"key": "ca_bundle", "description": "Path to a CA bundle PEM for verifying a self-hosted HTTPS endpoint signed by a private CA (e.g. mem0.ace). Empty = system trust store.", "default": "", "env_var": "MEM0_CA_BUNDLE"},
            {"key": "user_id", "description": "User identifier", "default": "hermes-user"},
            {"key": "agent_id", "description": "Agent identifier", "default": "hermes"},
            {"key": "rerank", "description": "Recall rerank arm", "default": "builtin", "choices": ["off", "builtin"]},
            {"key": "rerank_deadline_ms", "description": "Single end-to-end local rerank deadline and rolling-p95 budget in milliseconds", "default": str(_RERANK_DEFAULT_DEADLINE_MS)},
            {"key": "capture", "description": "Per-turn auto-capture mode (auto=capture every turn; off=recall-only, no per-turn writes)", "default": "auto", "choices": ["auto", "off"], "env_var": "MEM0_CAPTURE"},
            {"key": "destructive_tools_enabled", "description": "Expose memory_forget/memory_delete (Apollo+Aegis ONLY — fail-closed; default off)", "default": "false", "choices": ["true", "false"], "env_var": "MEM0_DESTRUCTIVE_TOOLS"},
        ]

    def _get_client(self):
        """Thread-safe client accessor with lazy initialization."""
        with self._client_lock:
            if self._client is not None:
                return self._client
            if self._backend == "hindsight":
                from .hindsight_backend import HindsightClient
                self._client = HindsightClient(self._config, user_id=self._user_id, agent_id=self._agent_id,
                                               key_file=self._admin_key_path)
                return self._client
            if self._host:
                self._client = _DirectRestMem0Client(
                    self._host, self._admin_api_key, self._agent_id, self._user_id,
                    ca_bundle=self._ca_bundle, key_refresh=self._reread_admin_key_if_rotated,
                )
                self._client.read_only = self._read_only
                return self._client
            try:
                from mem0 import MemoryClient
                # Bound the SDK's httpx pool. The mem0 SDK builds httpx.Client with
                # no limits + no keepalive expiry, so idle keepalive sockets the edge
                # half-closes rot into CLOSE_WAIT and leak fds in a long-lived gateway
                # (the incident in HANDOFF-fd-leak-client-pool.md). A bounded client
                # with keepalive_expiry actively reaps idle conns. The SDK's client=
                # path sets base_url + auth on the client we pass (mem0/client/main.py
                # v2.0.4). Self-hosted mode uses _DirectRestMem0Client (stdlib urllib,
                # per-call close — leak-proof) so this only guards the cloud fallback.
                try:
                    import httpx
                    bounded = httpx.Client(
                        timeout=300,
                        limits=httpx.Limits(
                            max_connections=10,
                            max_keepalive_connections=5,
                            keepalive_expiry=30.0,
                        ),
                    )
                    self._client = MemoryClient(api_key=self._api_key, client=bounded)
                except (ImportError, TypeError):
                    # httpx absent, or a future SDK that no longer accepts client=:
                    # fall back to the default client (latent leak returns — pin/verify
                    # the SDK client= contract on upgrade, per the handoff).
                    self._client = MemoryClient(api_key=self._api_key)
                return self._client
            except ImportError:
                raise RuntimeError("mem0 package not installed. Run: pip install mem0ai")

    def _get_recall_client(self):
        """The client memory_search and the automatic recall read through."""
        return self._recall_client or self._get_client()

    def _recall_side(self):
        """Whose breaker those two use."""
        return self._recall_breaker or self

    def _reread_admin_key_if_rotated(self) -> Optional[str]:
        """401 hook for the self-host client: re-stat mem0.json and, ONLY if its mtime moved since
        the admin key was loaded, re-read the key once. Returns the new key (the client retries the
        same call with it) or None (the 401 surfaces as-is). The host is constant by design, so the
        key is the one cached value a rotation changes. A rotation rewrites every file on disk but a
        live gateway kept the init-time key until restart (measured 2026-10-11, t_b8e2170c)."""
        cfg_path = self._admin_key_path
        if cfg_path is None:
            return None
        try:
            mtime = cfg_path.stat().st_mtime
            if mtime == self._admin_key_mtime:
                # Unchanged file: no re-read. Hand back the provider's current key so a thread that
                # raced a sibling's successful re-read still picks up the rotated key (the client
                # skips the retry when it equals the key it just sent).
                return self._admin_api_key or None
            self._admin_key_mtime = mtime
            file_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            new_key = str(file_cfg.get("admin_api_key") or "").strip()
            file_host = str(file_cfg.get("host") or "").strip().rstrip("/")
        except Exception:
            return None
        if not new_key or new_key == self._admin_api_key:
            return None
        if file_host != self._host:
            # The file now names a different server: its key belongs to THAT host. Never send
            # it to the endpoint this provider is still bound to; the 401 surfaces as-is.
            logger.warning("mem0: mem0.json host changed (%s -> %s); not re-reading the admin key "
                           "for the live endpoint, restart to switch hosts",
                           _url_origin(self._host), _url_origin(file_host))
            return None
        self._admin_api_key = new_key
        register_credential_redaction_value("mem0.admin_api_key", new_key)
        return new_key

    def _admin_key_file_mtime(self) -> float:
        """mtime of the pinned mem0.json at the moment the admin key was loaded (0.0 = no file)."""
        try:
            return self._admin_key_path.stat().st_mtime
        except (OSError, AttributeError):
            return 0.0

    def _is_breaker_open(self) -> bool:
        """Return True if the circuit breaker is tripped (too many failures).

        After the cooldown the breaker is HALF-OPEN: calls go through, and the failure count stays
        at the threshold, so ONE more failure re-opens it for a full cooldown. Only a success closes
        it. (It used to reset the count to 0 here, so a still-dead store took THRESHOLD more real
        requests -- 5 x up to 30 s of a blocked tool call each -- before it re-opened.)"""
        if self._consecutive_failures < _BREAKER_THRESHOLD:
            return False
        return time.monotonic() < self._breaker_open_until

    def _record_success(self):
        if self._consecutive_failures >= _BREAKER_THRESHOLD:
            logger.warning("Mem0 circuit breaker closed: the store answered again.")
        self._consecutive_failures = 0

    def _read_failure_text(self, what: str, exc: Exception) -> str:
        """Tool error for a failed READ. A store the client cannot reach (refused, timeout, DNS,
        5xx) is said to be DOWN in so many words, so the model tells the user memory is unavailable
        instead of answering as if nothing was stored. A 4xx is a request problem, not an outage."""
        from .capture_drain import _classify_add_error
        if _classify_add_error(exc) == "deterministic_client_error":
            return f"{what}: {exc}"
        return (f"{what}: mem0 memory store is DOWN or unreachable ({exc}). This is NOT an empty "
                f"result: tell the user memory is unavailable right now.")

    def _record_failure(self):
        self._consecutive_failures += 1
        if self._consecutive_failures >= _BREAKER_THRESHOLD:
            was_open = time.monotonic() < self._breaker_open_until
            self._breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN_SECS
            if not was_open:
                logger.warning(
                    "Mem0 circuit breaker tripped after %d consecutive failures. "
                    "Pausing API calls for %ds.",
                    self._consecutive_failures, _BREAKER_COOLDOWN_SECS,
                )

    @staticmethod
    def _truthy(value: Any) -> bool:
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    # Exact-token query detector (W2-RERANK gate). The cross-encoder reranker is a
    # SEMANTIC relevance model — on exact-identifier lookups (IP / port / email /
    # long hex / dotted-or-hyphenated ID) it DEMOTES the exact-match row that RRF +
    # the exact-token arm already rank #1 (measured on the clone TEST split: ip 10→3,
    # email 2→0). So when a query is dominated by an exact token, force rerank OFF and
    # let RRF own it. Mirrors the server's `_EXACT_TOKEN_RE` shape so the gate matches
    # the arm that wins these queries.
    _EXACT_TOKEN_RE = re.compile(
        r"\b(?:\d{1,3}\.){3}\d{1,3}\b"                 # IPv4
        r"|\bport\s+\d{2,5}\b"                          # "port 8443"
        r"|\b[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}\b" # email
        r"|\b[0-9a-f]{8,}\b"                            # long hex (commit/firmware/id)
        r"|\b[a-z0-9]+(?:[.\-_][a-z0-9]+){2,}\b",       # dotted/hyphen/underscore compound id
        re.I,
    )

    @classmethod
    def _is_exact_token_query(cls, query: Optional[str]) -> bool:
        """True when the query is an exact-identifier lookup → rerank should stay OFF
        (RRF + the exact-token arm already nail these; the cross-encoder regresses them)."""
        if not query:
            return False
        return bool(cls._EXACT_TOKEN_RE.search(query))

    def _rerank_killed(self) -> bool:
        """Runtime kill-switch for rerank, the correctness canary's auto-revert surface
        (INV-8). Read FRESH from mem0.json each call (NOT cached at init) so the canary
        can flip `retrieval_kill.rerank: true` and have the live plugin honor it on the
        very next turn — no gateway restart. Targeted read (just the one key) rather than
        a full _load_config() env-default reconstruction, because this is on the per-turn
        hot path (queue_prefetch + every memory_search). Fail-open: a missing file / read /
        parse error never forces rerank off and never crashes recall."""
        return "rerank" in self._killed_legs("retrieval_kill")

    def _killed_legs(self, block: str) -> set:
        try:
            from hermes_constants import get_hermes_home
            cfg_path = get_hermes_home() / "mem0.json"
            kill = (json.loads(cfg_path.read_text(encoding="utf-8-sig")).get(block) or {})
            return {leg for leg, on in kill.items() if self._truthy(on)}
        except Exception:
            return set()

    def _hindsight_switches(self) -> Dict[str, bool]:
        """Search arguments for the legs mem0.json `hindsight_kill` turns off, read fresh like
        `retrieval_kill`. A block of its own: the canary sets `retrieval_kill` from mem0's results."""
        if self._recall_backend != "hindsight":
            return {}
        return {f"{leg}_off": True for leg in self._killed_legs("hindsight_kill") & {"rerank", "keyword"}}

    # -- Prefetch relevance floor (INV-1..7; spec 2026-07-06 prefetch-relevance-floor v0.6) --
    #
    # The mem0 /search score is RRF-fused + reranked → saturates ~1.0 for ANY query, so it
    # CANNOT gate relevance. A live benchmark (§0) ALSO proved client-side cosine can't
    # separate vague-ack junk (0.32-0.46) from on-topic memories (0.41-0.51) — they overlap.
    # So the fix is GATE A, query-specificity: a pure-acknowledgment turn ("yes please","ok")
    # has ZERO content tokens after stripping a filler wordlist → inject NOTHING (there
    # is no recall intent for a memory to be relevant to). This is what kills the bug.
    # It fails OPEN on any error and stamps a greppable outcome. (A second step, a low cosine floor,
    # was deleted in t_5f3780d2: it removed 0 of 1,253 labelled memories and 0 of 970 live.)

    _PREFETCH_FLOOR_DEFAULT_MIN_CONTENT = 1  # Gate A fallback; PINNED at 1 (INV-7 — a 1-content-token command must pass)

    # -- L2 rerank-score gate (spec 2026-07-07) --------------------------------------------
    # The mem0 /search response already returns a per-row `rerank_score` (the cross-encoder's
    # raw logit) SEPARATE from the RRF-fused `score`. Unlike `score` (saturates ~1.0) and the
    # client cosine (flat 0.40-0.46 on this store), rerank_score SEPARATES on-topic (+2..+5)
    # from off-topic junk (-6..-11) — measured live 2026-07-07. This gate drops any candidate
    # below `min_rerank`. Default threshold 0.0 (keep only what the reranker rates positively).
    # Config-gated (default OFF), fails OPEN (a missing rerank_score → keep all), exact-token
    # queries bypass (rerank unreliable for IP/email/port).
    _PREFETCH_RERANK_DEFAULT_MIN = 0.0
    # Specificity-tiered relaxation (2026-08-19): live near-miss triage showed the single
    # floor conflates two classes. Terse/context-dependent turns ("Yes do both") produce
    # borderline candidates at rr −0.1..−0.5 that are correctly trimmed, but SPECIFIC
    # queries (a named torrent, "claude-bpx or claude-bpr?") had directly-relevant
    # memories trimmed at rr −0.12..−0.20 — genuine misses. Measured separation over the
    # 08-16..08-19 window: genuine misses sat at −0.12..−0.20 while several vague-turn
    # near-misses also reached −0.12..−0.15, so score alone cannot split them — QUERY
    # SPECIFICITY does. A query counting ≥ `specific_min_content_tokens` Gate-A content
    # tokens (default 3) uses `min_rerank_specific` (default −0.35, recovering all
    # observed genuine misses with margin); below that, the strict `min_rerank` holds.
    # Fail-open direction matches Gate A: an uncountable query reads as substantive
    # (999 tokens → relaxed floor = more recall; an error never blanks recall).
    _PREFETCH_RERANK_DEFAULT_MIN_SPECIFIC = -0.35
    _PREFETCH_RERANK_DEFAULT_SPECIFIC_TOKENS = 3

    # Pure acknowledgment / politeness / filler tokens ONLY (INV-7: never a domain verb/noun,
    # never a ≤2-char filter — "ac","tv","ip" are real content). A message that reduces to
    # zero non-wordlist tokens carries no recall intent.
    _PREFETCH_ACK_WORDLIST = frozenset({
        "yes", "yeah", "yep", "yup", "ya", "yah", "yes'm", "aye",
        "no", "nope", "nah",
        "ok", "okay", "k", "kk", "okey", "okie",
        "sure", "surely", "fine", "alright", "aight", "right", "correct",
        "please", "pls", "plz", "thanks", "thank", "thx", "ty", "cheers",
        "you", "u", "do", "it", "that", "this", "the", "a", "an",
        "go", "ahead", "proceed", "continue", "carry", "on",
        "sounds", "sound", "good", "great", "perfect", "nice", "cool", "sweet",
        "awesome", "excellent", "lovely", "brilliant", "wonderful",
        "done", "got", "gotcha", "roger", "copy", "noted", "understood",
        "and", "then", "also", "too", "let", "lets", "let's", "us",
        "to", "for", "of", "is", "are", "am", "be", "can", "could", "would",
        "should", "will", "i", "my", "me", "we", "our", "your",
        "bet", "word", "facts", "true", "indeed", "absolutely",
        "definitely", "certainly", "totally", "exactly", "yea",
        "hmm", "hm", "mhm", "mmhm", "uh", "um", "oh", "ah", "ha", "haha", "lol",
        "so", "well", "just", "now", "here", "there", "yet", "still",
        # Bare status-ping tokens (2026-08-08): "status?" was the fleet's #1 recurring
        # L2 near-miss (rr_max -0.18, flagged daily) — a pure context-dependent ping with
        # no recall intent. Gating it at Gate A stops the wasted search + the standing
        # digest ⚠️. INV-7 holds: none of these is a domain noun in isolation — a real
        # query ("status of the NAS", "eta on the backup") always carries another token.
        "status", "progress", "eta", "news", "update", "updates",
        "how", "hows", "how's", "going", "coming", "along", "any", "anything",
        "what", "whats", "what's", "where", "up", "at",
    })

    def _prefetch_floor_cfg(self) -> dict:
        """Fresh read of the ``prefetch_relevance_floor`` block from mem0.json each call
        (canary pattern, like _rerank_killed) so enable/threshold flips take effect on the
        next turn with no gateway restart. Fail-safe: a missing file / read / PARSE error
        (incl. a mid-write truncated mem0.json) → {} → floor stays ENABLED at the default
        token count (the safer behavior), never crashes recall."""
        try:
            from hermes_constants import get_hermes_home
            cfg_path = get_hermes_home() / "mem0.json"
            blk = json.loads(cfg_path.read_text(encoding="utf-8-sig")).get("prefetch_relevance_floor")
            return blk if isinstance(blk, dict) else {}
        except Exception:
            return {}

    def _prefetch_floor_enabled(self) -> bool:
        """Default-ON, fail-safe-ON (INV-3): unset/garbage → enabled."""
        cfg = self._prefetch_floor_cfg()
        if "enabled" not in cfg:
            return True
        return self._truthy(cfg.get("enabled"))

    def _prefetch_min_content_tokens(self) -> int:
        """Gate A threshold (default 1). A garbage value falls to the default."""
        cfg = self._prefetch_floor_cfg()
        try:
            v = int(cfg.get("min_content_tokens", self._PREFETCH_FLOOR_DEFAULT_MIN_CONTENT))
            return v if v >= 1 else self._PREFETCH_FLOOR_DEFAULT_MIN_CONTENT
        except (TypeError, ValueError):
            return self._PREFETCH_FLOOR_DEFAULT_MIN_CONTENT

    @classmethod
    def _content_token_count(cls, text) -> int:
        """Count tokens NOT in the acknowledgment wordlist (Gate A). No min-length filter
        (INV-7: 'ac','tv','ip' are real content). A non-string / empty / error input → a high
        count (fail-open: treat the turn as substantive so we never wrongly blank recall on a
        parsing hiccup or a missing turn string)."""
        try:
            if not isinstance(text, str) or not text.strip():
                return 999  # fail-open: no usable turn string → treat as substantive
            toks = re.findall(r"[a-z0-9']+", text.lower())
            return sum(1 for t in toks if t not in cls._PREFETCH_ACK_WORDLIST)
        except Exception:
            return 999  # fail-open: treat as substantive, never gate on an error

    @staticmethod
    def _prefetch_query_hash(text) -> str:
        """Short non-reversible hash of the gated query for FIELD AUDIT (INV-6/RC pass-4):
        lets us tell WHICH query was over-gated without logging its content."""
        try:
            import hashlib
            return hashlib.sha256((text or "").encode("utf-8", "ignore")).hexdigest()[:10]
        except Exception:
            return "-"

    @staticmethod
    def _prefetch_query_text(text) -> str:
        """Full query text for telemetry lines, flattened to one line (newlines/whitespace
        collapsed so the digest's line-oriented parsers keep working). Owner ruling 2026-08-06:
        this is a single-user local system — near-miss triage was undecidable from the hash
        alone, so the query content is logged in full. The hash stays alongside for dedup."""
        try:
            return " ".join(str(text or "").split()) or "-"
        except Exception:
            return "-"

    def _prefetch_specificity_gated(self, query) -> bool:
        """GATE A (INV-7): True → this turn is pure acknowledgment/filler, inject nothing.
        Wrapped fail-open: any error → NOT gated (treat as substantive)."""
        try:
            if not self._prefetch_floor_enabled():
                return False
            return self._content_token_count(query) < self._prefetch_min_content_tokens()
        except Exception:
            return False

    # -- L2 rerank-score gate (spec 2026-07-07) ------------------------------------------------
    def _prefetch_cfg_block(self, key: str) -> dict:
        """Fresh read of a named config block from mem0.json each call (canary pattern), so
        enable/threshold flips take effect on the next turn with no restart. Fail-safe: a
        missing file / read / parse error → {} (the layer falls back to its default = OFF)."""
        try:
            from hermes_constants import get_hermes_home
            cfg_path = get_hermes_home() / "mem0.json"
            blk = json.loads(cfg_path.read_text(encoding="utf-8-sig")).get(key)
            return blk if isinstance(blk, dict) else {}
        except Exception:
            return {}

    def _rerank_gate_enabled(self) -> bool:
        """Default-OFF (unlike Gate A which is default-on): the rerank gate ships inert
        and is enabled by data. Read fresh each call (canary pattern) so a flip takes effect on
        the next turn with no restart."""
        cfg = self._prefetch_cfg_block("prefetch_rerank_gate")
        return self._truthy(cfg.get("enabled", False))

    def _rerank_gate_min(self) -> float:
        """Threshold; default 0.0 (keep only what the cross-encoder rates positively). A garbage
        value falls back to the default."""
        cfg = self._prefetch_cfg_block("prefetch_rerank_gate")
        try:
            return float(cfg.get("min_rerank", self._PREFETCH_RERANK_DEFAULT_MIN))
        except (TypeError, ValueError):
            return self._PREFETCH_RERANK_DEFAULT_MIN

    def _rerank_gate_min_specific(self) -> float:
        """Relaxed threshold for SPECIFIC queries (default −0.35). Clamped to never sit ABOVE
        the strict floor — a config typo must not make specific queries stricter than vague
        ones (that inverts the design)."""
        cfg = self._prefetch_cfg_block("prefetch_rerank_gate")
        try:
            v = float(cfg.get("min_rerank_specific", self._PREFETCH_RERANK_DEFAULT_MIN_SPECIFIC))
        except (TypeError, ValueError):
            v = self._PREFETCH_RERANK_DEFAULT_MIN_SPECIFIC
        return min(v, self._rerank_gate_min())

    def _rerank_specific_tokens(self) -> int:
        """Content-token count (Gate-A tokenizer) at/above which a query is 'specific'.
        Default 3; floor 1 (0/negative would mark pure-filler turns specific)."""
        cfg = self._prefetch_cfg_block("prefetch_rerank_gate")
        try:
            v = int(cfg.get("specific_min_content_tokens",
                            self._PREFETCH_RERANK_DEFAULT_SPECIFIC_TOKENS))
            return v if v >= 1 else self._PREFETCH_RERANK_DEFAULT_SPECIFIC_TOKENS
        except (TypeError, ValueError):
            return self._PREFETCH_RERANK_DEFAULT_SPECIFIC_TOKENS

    def _rerank_effective_floor(self, query):
        """Resolve (floor, tier) for this query. tier ∈ {strict, specific}. A specific query
        (enough Gate-A content tokens to carry real recall intent) gets the relaxed floor;
        anything else keeps the strict one. _content_token_count fails open to 999 →
        an uncountable query lands in the RELAXED tier (more recall, matching Gate A's
        treat-as-substantive-on-error direction)."""
        try:
            if self._content_token_count(query) >= self._rerank_specific_tokens():
                return self._rerank_gate_min_specific(), "specific"
        except Exception:
            return self._rerank_gate_min_specific(), "specific"
        return self._rerank_gate_min(), "strict"

    def _apply_rerank_gate(self, query, results):
        """Drop candidates whose server-provided `rerank_score` is below `min_rerank`. Returns
        (kept, outcome). ALWAYS fails OPEN (returns full `results`) when disabled, on an
        exact-token query (rerank unreliable there), or if ANY row lacks a numeric rerank_score
        (rerank was off / server variant) — only ever removes a proven-low-rerank candidate,
        never loses one to a missing field."""
        try:
            if not self._rerank_gate_enabled():
                return results, "rr_disabled"
            if not results:
                return results, "rr_disabled"
            if self._is_exact_token_query(query):
                return results, "rr_bypass_exact"
            scores = []
            for r in results:
                rs = r.get("rerank_score") if isinstance(r, dict) else None
                if not isinstance(rs, (int, float)):
                    # missing/non-numeric on any row → can't trust the gate → fail open
                    logger.info("mem0.prefetch_rerank outcome=failed_open reason=no_score of=%d",
                                len(results))
                    return results, "rr_failed_open"
                scores.append(float(rs))
            floor, tier = self._rerank_effective_floor(query)
            kept = [r for r, s in zip(results, scores) if s >= floor]
            ordered = sorted(scores, reverse=True)
            logger.info(
                "mem0.prefetch_rerank outcome=kept_%d_of_%d min=%.2f tier=%s "
                "rr_max=%.2f rr_min=%.2f rr=%s q=%s qtext=%s",
                len(kept), len(results), floor, tier, ordered[0], ordered[-1],
                ",".join(f"{s:.2f}" for s in ordered),
                self._prefetch_query_hash(query),
                self._prefetch_query_text(query),
            )
            return kept, f"rr_kept_{len(kept)}_of_{len(results)}"
        except Exception as e:
            logger.info("mem0.prefetch_rerank outcome=failed_open reason=exc:%s of=%d",
                        type(e).__name__, len(results) if results else 0)
            return results, "rr_failed_open"

    # -- L3 dynamic top-k by rerank gap (spec 2026-07-07) --------------------------------------
    def _rerank_gap_cfg(self):
        cfg = self._prefetch_cfg_block("prefetch_rerank_gap")
        enabled = self._truthy(cfg.get("enabled", False))
        try:
            gap = float(cfg.get("max_gap", 6.0))
        except (TypeError, ValueError):
            gap = 6.0
        # A negative gap would make `(top - s) <= gap` unmatchable and silently
        # clear every L2 survivor — a config typo must not fail closed. Clamp.
        if gap < 0:
            gap = 6.0
        return enabled, gap

    def _apply_rerank_gap(self, query, results):
        """Even above the rerank threshold, drop the long tail: keep only candidates within
        `max_gap` of the TOP rerank_score. Prevents a '1 great + 4 mediocre' turn from injecting
        all 5. Runs AFTER L2. Default-OFF, fails OPEN, needs numeric rerank_scores (else keep)."""
        try:
            enabled, gap = self._rerank_gap_cfg()
            if not enabled or not results or self._is_exact_token_query(query):
                return results, "gap_disabled"
            scores = []
            for r in results:
                rs = r.get("rerank_score") if isinstance(r, dict) else None
                if not isinstance(rs, (int, float)):
                    return results, "gap_failed_open"
                scores.append(float(rs))
            top = max(scores)
            kept = [r for r, s in zip(results, scores) if (top - s) <= gap]
            logger.info("mem0.prefetch_gap outcome=kept_%d_of_%d gap=%.1f top=%.2f q=%s qtext=%s",
                        len(kept), len(results), gap, top, self._prefetch_query_hash(query),
                        self._prefetch_query_text(query))
            return kept, f"gap_kept_{len(kept)}_of_{len(results)}"
        except Exception as e:
            logger.info("mem0.prefetch_gap outcome=failed_open reason=exc:%s of=%d",
                        type(e).__name__, len(results) if results else 0)
            return results, "gap_failed_open"



    @staticmethod
    def _resolve_orig_lane(kwargs: Dict[str, Any]) -> str:
        """Best-effort lane/source label for pin-window provenance.

        Gateway sessions pass platform (discord/telegram/etc.). CLI/cron/subagent
        paths may not have a raw sender id, so lane is required for reversible
        provenance of pin-on writes where orig_sender_id is absent.
        """
        for key in ("platform", "source", "agent_context"):
            value = str(kwargs.get(key) or "").strip()
            if value:
                return value
        return "unknown"

    def initialize(self, session_id: str, **kwargs) -> None:
        # Pin the file the key is loaded from, under the caller-bound profile scope of THIS
        # initialize(): a 401 re-read must come from the same profile's mem0.json, never from
        # whatever home a later call (prefetch thread, another profile's turn) resolves to.
        # Stat BEFORE the read: a rotation landing between the two would otherwise be
        # snapshotted as already-seen and the 401 re-read would skip it.
        from hermes_constants import get_hermes_home
        self._admin_key_path = get_hermes_home() / "mem0.json"
        self._admin_key_mtime = self._admin_key_file_mtime()
        self._config = _load_config()
        self._read_only = is_read_only(self._config)
        self._auto_recall = self._truthy(self._config.get("auto_recall", True))
        self._api_key = self._config.get("api_key", "")
        self._host = str(self._config.get("host", "") or "").strip().rstrip("/")
        self._admin_api_key = str(self._config.get("admin_api_key", "") or "").strip()
        if self._admin_api_key:
            # The admin key has no vendor prefix, so the shape-based redactor misses it in a
            # ``cat mem0.json`` / ``docker inspect`` / read_file result and it lands verbatim in
            # state.db and blackbox (t_9627c5fd). Register the exact value for this profile, in the
            # non-evictable credential slot: vault fills must not push it out after init.
            register_credential_redaction_value("mem0.admin_api_key", self._admin_api_key)
        self._ca_bundle = str(self._config.get("ca_bundle", "") or "").strip()
        self._pin_user_id = self._truthy(self._config.get("pin_user_id", False))
        try:
            self._prefetch_join_timeout_s = float(self._config.get("prefetch_join_timeout_s", 10.0) or 10.0)
        except (TypeError, ValueError):
            self._prefetch_join_timeout_s = 10.0
        # t_6149c231: true searches THIS turn's message; absent or false (the default, so a deploy
        # changes nothing until the operator switches a profile on) keeps the previous-message lookup.
        self._prefetch_current_turn = self._truthy(self._config.get("prefetch_on_current_turn", False))
        try:
            _wait = float(self._config.get("prefetch_wait_s", _PREFETCH_WAIT_DEFAULT_S))
            self._prefetch_wait_s = _wait if math.isfinite(_wait) and _wait > 0 else _PREFETCH_WAIT_DEFAULT_S
        except (TypeError, ValueError):
            self._prefetch_wait_s = _PREFETCH_WAIT_DEFAULT_S
        try:
            self._prefetch_query_chars = max(0, int(self._config.get("prefetch_query_chars", 0)))
        except (TypeError, ValueError, OverflowError):
            self._prefetch_query_chars = _PREFETCH_QUERY_CHARS_DEFAULT
        with self._prefetch_lock:
            self._docs_warm.clear()
            self._docs_ready.clear()
        raw_gateway_user_id = kwargs.get("user_id")
        configured_user_id = str(self._config.get("user_id") or "").strip()
        if self._pin_user_id:
            # Fail closed: pin mode exists to prevent platform-id fragmentation, so
            # silently falling back to the gateway sender id would defeat the gate.
            if not configured_user_id:
                raise RuntimeError("mem0 pin_user_id=true but no canonical user_id is configured")
            self._user_id = configured_user_id
            self._orig_sender_id = raw_gateway_user_id
            self._orig_lane = self._resolve_orig_lane(kwargs)
        else:
            # Existing behavior: gateway-provided user_id wins; config/env is only
            # a fallback for CLI/single-user sessions.
            self._user_id = raw_gateway_user_id or configured_user_id or "hermes-user"
            self._orig_sender_id = None
            self._orig_lane = None
        self._agent_id = self._config.get("agent_id", "hermes")
        self._backend, self._recall_backend, problem = _resolve_backend(self._config)
        self._recall_client = self._recall_breaker = None
        if problem:
            logger.error("mem0: configured backend ignored, staying on mem0: %s", problem)
        if self._recall_backend == "hindsight":
            from . import hindsight_backend
            if hs_key := str(self._config.get("hindsight_api_key") or "").strip():
                register_credential_redaction_value("mem0.hindsight_api_key", hs_key)
            logger.info("mem0: backend=%s recall_backend=%s for this process (pid %s)",
                        self._backend, self._recall_backend, os.getpid())
            if self._backend == "hindsight":
                # Host and bank: the capture queue file is shared by every profile of this machine,
                # and each queued row is keyed by and leased for this value.
                self._host = hindsight_backend.target(self._config, self._user_id)
                try:
                    from .readdress import held_for_mem0
                    rows, entries = held_for_mem0()
                    if rows or entries:
                        logger.error("mem0: %d queued saves and %d window-journal entries are still addressed to mem0 "
                                     "and will NEVER be stored from this backend: run "
                                     "python -m plugins.memory.mem0.readdress", rows, entries)
                except Exception as e:
                    logger.warning("mem0: could not check for saves still held for mem0: %s", e)
                try:
                    from . import hindsight_hold
                    if (n := len(hindsight_hold.held())) and not hindsight_hold.active():
                        logger.error("mem0: %d writes are still held from a Hindsight maintenance window that has "
                                     "expired: run python -m plugins.memory.mem0.window close --store hindsight", n)
                except Exception as e:
                    logger.warning("mem0: could not check for writes held for Hindsight: %s", e)
            else:
                self._recall_client = hindsight_backend.RecallClient(
                    self._config, user_id=self._user_id, agent_id=self._agent_id,
                    mem0_client=self._get_client, turn_wait_s=self._prefetch_wait_s, key_file=self._admin_key_path)
                self._recall_breaker = hindsight_backend.RecallBreaker()
        # G9: only the two shipped arms survive config loading. Legacy booleans and
        # retired external-provider enums become OFF before lazy client construction.
        self._rerank = normalize_rerank_arm(self._config.get("rerank", RERANK_OFF))
        try:
            deadline_ms = float(self._config.get("rerank_deadline_ms", 0) or 0)
            self._rerank_deadline_ms = (
                deadline_ms
                if math.isfinite(deadline_ms)
                and 0 < deadline_ms <= _RERANK_DEFAULT_DEADLINE_MS
                else 0.0
            )
        except (TypeError, ValueError):
            self._rerank_deadline_ms = 0.0
        if self._rerank == RERANK_BUILTIN and not str(self._config.get("host") or "").strip():
            # This arm is the self-hosted, container-local cross-encoder. Never send
            # its private deadline/metadata contract to the unrelated mem0 cloud API.
            self._rerank = RERANK_OFF
            logger.warning("mem0 builtin rerank disabled: self-hosted host is required")
        elif self._rerank == RERANK_BUILTIN and self._rerank_deadline_ms <= 0:
            self._rerank = RERANK_OFF
            logger.error(
                "mem0 rerank disabled: rerank_deadline_ms must be finite, positive, "
                "and no greater than the frozen budget"
            )
        elif self._rerank == RERANK_BUILTIN:
            try:
                from hermes_constants import get_hermes_home
                self._rerank_incidents = get_rerank_incident_manager(
                    state_path=get_hermes_home() / "state" / "mem0-rerank-alert.json",
                    latency_budget_ms=self._rerank_deadline_ms,
                    failure_threshold=3,
                )
            except Exception as e:
                # An enabled arm without its deadline/detector is a fake-green mode.
                # Fail closed before any client can be constructed.
                self._rerank = RERANK_OFF
                self._rerank_incidents = None
                logger.error("mem0 rerank disabled: incident detector failed to initialize: %s", e)
        if self._recall_backend == "hindsight":
            # Hindsight reranks inside the recall and returns no `_rerank` block: the mem0 incident
            # detector would report every recall as a rerank failure.
            self._rerank_incidents = None
        # keyword_search: hybrid BM25+semantic toggle. Resolved here at init (config/env
        # floor) and threaded to the client search call at BOTH enumerated call-sites so
        # setting `keyword_search: true` in mem0.json actually reaches the wire (the
        # param-drop fix listed it but initialize never read it -> it was a silent no-op).
        # None/unset -> omitted from the body so the server resolves its own default
        # (INV-8(i)).
        self._keyword_search = self._config.get("keyword_search", None)
        # The qmd document leg is retired (daemon swept 2026-08-28). Leftover qmd
        # keys in mem0.json are ignored; say so once per process.
        _warn_retired_qmd_keys(self._config)
        # Phase 2b: gbrain document leg for the document lanes (prefetch +
        # memory_search `docs`). Read from the `mem0_gbrain` (fallback `gbrain`) block.
        # Default OFF (deploy is inert); when disabled every gate is False and the
        # reply is byte-identical to a mem0-only reply.
        self._gbrain_block, gb_raw = gbrain_recall.gbrain_block(self._config)
        self._gbrain_cfg = gbrain_recall.load_gbrain_config(gb_raw)
        (self._gbrain_enabled, self._gbrain_prefetch_enabled, self._gbrain_search_enabled,
         self._gbrain_hidden) = gbrain_recall.leg_state(
            self._gbrain_block, gb_raw, self._gbrain_cfg, self._truthy,
            kwargs.get("chat_id"), kwargs.get("thread_id"))
        # `mem0_history_hint` block (default OFF): an identifier-shaped memory_search query gets an
        # additive `history_hint` key pointing the model at lcm_grep. Off -> byte-identical reply.
        self._history_hint_cfg = history_hint.load_history_hint_config(
            self._config.get("mem0_history_hint")
        )
        self._history_hint_enabled = self._truthy(self._history_hint_cfg.get("enabled", False))
        # t_0bfb2615: the match='any' sentence only when lcm_grep advertises `match` (same switch).
        self._history_hint_match_any = self._history_hint_enabled and history_hint.lcm_grep_match_any_advertised()
        # W3-TEMPORAL (tau_m created_at window) — plugin-side, config-gated, reversible
        # (INV-4). Off by default so deploy is inert until the flag flips. When on,
        # memory_search detects a temporal expression, resolves it to a created_at
        # [start,end) UTC window (DST-correct PT-day bounds), over-fetches, and
        # boosts in-window candidates to the top (recency as a BOOST, never a hard
        # filter — the best in-window match is never dropped, spec 2.1). This
        # changes only WHICH rows rank, not the injected payload size/prefix (INV-3).
        self._temporal_search = self._truthy(self._config.get("temporal_search", False))
        # capture_provenance (default OFF, inert on deploy): stamp source_session_id and
        # source_turn_at (+ source_turn_at_defaulted) on every auto-captured fact, and
        # source_session_id on memory_conclude writes. Metadata only (the server refuses
        # add(timestamp=...)). See _turn_provenance.
        self._capture_provenance = self._truthy(self._config.get("capture_provenance", False))
        self._session_id = str(session_id or "")
        self._temporal_tz = str(
            self._config.get("temporal_tz", _TEMPORAL_DEFAULT_TZ) or _TEMPORAL_DEFAULT_TZ
        ).strip()
        try:
            self._temporal_overfetch = max(
                1, int(self._config.get("temporal_overfetch", _TEMPORAL_DEFAULT_OVERFETCH))
            )
        except (ValueError, TypeError):
            self._temporal_overfetch = _TEMPORAL_DEFAULT_OVERFETCH
        # Capture mode: "auto" (default) syncs every completed turn to Mem0 for
        # server-side extraction. "off"/"manual" keeps recall (prefetch + search)
        # and explicit memory_conclude writes, but skips per-turn auto-capture —
        # used for latency-sensitive / high-traffic agents (e.g. voice agents)
        # where we want shared recall without paying a write on every turn.
        # Resolution + the env>config>default precedence live in the shared
        # resolve_capture() (P2-2) so the flip-lag drift cron resolves intent
        # IDENTICALLY (import, never replicate).
        self._capture, self._capture_source = resolve_capture(
            os.environ.get("MEM0_CAPTURE"),
            self._config.get("capture"),
        )
        if self._read_only:
            self._capture, self._capture_source = "off", "read_only"
            logger.info("mem0: read_only: no save tools and no capture for this process (pid %s)", os.getpid())
        # F1-L1: make the in-effect capture state an explicit, timestamped,
        # greppable fact in agent.log (turns the silent flip-lag — disk says off
        # but the running process still captures — into something verifiable by
        # pid). "verify it took" = grep this line for the CURRENT pid (P2-6).
        logger.info(
            "mem0: capture=%s (source=%s); auto-capture %s for this process (pid %s)",
            self._capture, self._capture_source,
            "ON" if capture_is_on(self._capture) else "OFF", os.getpid(),
        )

        # Destructive tools gate (C1, fail-closed): only enabled when the
        # profile's mem0.json sets destructive_tools_enabled true (Apollo+Aegis).
        # Env override MEM0_DESTRUCTIVE_TOOLS for tests/ops.
        flag = os.environ.get("MEM0_DESTRUCTIVE_TOOLS")
        if flag is None:
            flag = self._config.get("destructive_tools_enabled", False)
        self._destructive_enabled = not self._read_only and self._truthy(flag)
        # Imported IDs can exist in both stores. Read fallback must not authorize a mem0 mutation.
        if self._config.get("_config_unreadable") or (
                problem and str(self._config.get("backend", "mem0")).strip().lower() == "hindsight"):
            self._config.setdefault("_destructive_problem", problem)
        if self._config.get("_destructive_problem"):
            self._destructive_enabled = False
        # Per-key config overrides (all caps/limits tunable via mem0.json)
        self._destructive_cfg = dict(_DEFAULT_DESTRUCTIVE)
        for k in self._destructive_cfg:
            if k in self._config and self._config[k] is not None:
                try:
                    self._destructive_cfg[k] = type(self._destructive_cfg[k])(self._config[k])
                except (ValueError, TypeError, OverflowError):
                    pass
        # Startup orphan-recovery: the capture drain worker (and its lease-reaper) runs INSIDE a
        # daemon thread that dies with the process on a gateway restart. If rows were `inflight`
        # (leased) at that moment they're orphaned — and the reaper that would reclaim them is only
        # reachable via _get_capture_pipeline(), which is otherwise called ONLY from sync_turn. So on
        # an idle gateway (no new turns) the orphans can sit until traffic happens to wake the worker.
        # Warm the pipeline HERE at session init when capture is on, so a fresh gateway starts the
        # worker+reaper immediately and recovers orphaned leases without waiting for a turn.
        # Degrade-safe (INV-3): _get_capture_pipeline() already swallows all construction/start
        # errors internally (returns None), so this guard exists ONLY to keep a raise from
        # capture_is_on() (a cheap flag read) from ever breaking session initialization.
        # Queued foreground concludes drain even with capture off, so a capture-off profile also
        # warms the pipeline when a queue file exists (it may hold concludes from a prior outage).
        try:
            from .capture_pipeline import default_queue_path
            if capture_is_on(self._capture) or os.path.exists(default_queue_path()):
                self._get_capture_pipeline()
        except Exception as e:
            logger.debug("mem0 capture: startup pipeline warm-up skipped (non-fatal): %s", e)

    def _read_filters(self) -> Dict[str, Any]:
        """Filters for search/get_all — scoped to user only for cross-session recall."""
        return {"user_id": self._user_id}

    def _write_filters(self, write_kind: str = "auto") -> Dict[str, Any]:
        """Filters for add — scoped to user + agent for attribution.

        When pin_user_id is enabled, new writes also carry audit-only provenance
        so rows written during the pin window can be restored to their platform
        bucket if the feature is rolled back. Historical backfill MUST NOT stamp
        these keys; it rewrites only user_id and is guarded by payload hashes.

        write_kind (F1, 2026-06-21): provenance of HOW this row was written —
        "auto" (per-turn sync_turn extraction, infer=True) vs "deliberate"
        (memory_conclude / seeders / backfills; infer=False, which only mem0 honours). Stamped on EVERY write
        regardless of pin_user_id, so the capture-flip-lag drift detector can
        count auto-writes exactly. Rows WITHOUT this key are legacy/pre-deploy =
        unknown, NEVER inferred as auto (absence-of-stamp != auto).
        """
        filters: Dict[str, Any] = {"user_id": self._user_id, "agent_id": self._agent_id}
        metadata: Dict[str, Any] = {"write_kind": write_kind}
        if getattr(self, "_pin_user_id", False):
            metadata["orig_lane"] = getattr(self, "_orig_lane", "unknown") or "unknown"
            orig_sender = getattr(self, "_orig_sender_id", None)
            if orig_sender is not None and str(orig_sender) != "":
                metadata["orig_sender_id"] = str(orig_sender)
        filters["metadata"] = metadata
        return filters

    def _dedup_candidate_k(self) -> int:
        """How many retrieval candidates to cosine-check (config-overridable)."""
        try:
            return int(self._config.get("dedup_candidate_k", 5))
        except (TypeError, ValueError, AttributeError):
            return 5

    def _dedup_embed(self, texts):
        """Embed texts with the SAME model the store uses (text-embedding-3-small, 1536d).

        Returns a list of vectors aligned to ``texts``, or None on any failure (the
        caller fails-open to WRITE). Posts to the fleet embeddings door when the profile sets
        both OPENAI_ELR_BASE_URL and OPENAI_ELR_KEY, else to api.openai.com. A door failure is
        never retried direct: that would move the spend back onto the shared OpenAI key.
        """
        import urllib.request as _u
        # Profile-scoped (multiplex: never the launch profile's key); no key -> caller's fallback.
        try:
            door = (get_secret("OPENAI_ELR_BASE_URL", "") or "").strip().rstrip("/").removesuffix("/v1")
            door_key = (get_secret("OPENAI_ELR_KEY", "") or "").strip()
            key = get_secret("OPENAI_API_KEY", "") or ""
        except UnscopedSecretError:
            door = door_key = key = ""
        via_door = bool(door and door_key)
        url = "https://api.openai.com/v1/embeddings"
        if via_door:
            url, key = f"{door}/c/dedup/v1/embeddings", door_key
        else:
            key = key or (self._config.get("openai_api_key", "") if self._config else "")
        if not key or not texts:
            return None
        model = (self._config.get("dedup_embed_model") if self._config else None) or "text-embedding-3-small"
        body = json.dumps({"model": model, "input": list(texts)}).encode("utf-8")
        try:
            req = _u.Request(url, data=body, method="POST",
                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
            with _u.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return [d["embedding"] for d in data.get("data", [])]
        except Exception as e:
            if via_door:  # type and status only: an invalid-header error's text quotes the key
                logger.warning("mem0: embeddings door failed (%s %s); duplicate check compared text only",
                               type(e).__name__, getattr(e, "code", ""))
            return None

    @staticmethod
    def _dedup_cos(a, b) -> float:
        import math
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        return dot / (na * nb) if na and nb else 0.0

    # -- Background-review write ladder (memory_remember; tools/mem0_remember_tool.py) --------------
    # The reviewer is unattended, so every write goes through: exact-hash skip -> similarity skip
    # (cosine >= dedup_cosine_threshold against what search returns) -> write. A fact that CHANGES a
    # stored one is written only with ``supersedes`` naming the stored text, so recall shows both and
    # the newer row says what it replaces; nothing is overwritten or deleted. With
    # ``supersedes_retires`` (backend hindsight) the stored fact is forgotten instead. Cosine cannot tell a
    # paraphrase from a value flip (2026-06-27 calibration: both land 0.6-0.99), which is why a
    # near-match is returned to the reviewer to decide rather than guessed at here.

    def _bgr_threshold(self) -> float:
        try:
            return float((self._config or {}).get("dedup_cosine_threshold", 0.95))
        except (TypeError, ValueError):
            return 0.95

    def _bgr_dated_status(self, fact: str) -> bool:
        from .dated_status import is_dated_status
        return self._truthy((self._config or {}).get("review_refuse_dated_status", False)) and is_dated_status(fact)

    @staticmethod
    def _bgr_norm_hash(text: str) -> str:
        import hashlib
        # Case is kept: paths, hostnames and ids are case-sensitive pointers.
        return hashlib.md5(" ".join((text or "").split()).encode("utf-8")).hexdigest()

    def _bgr_nearest(self, client, fact: str):
        """``(text, cosine)`` of the closest stored fact search returns, or ``(None, 0.0)``. Falls
        back to normalized-text equality when embeddings are unavailable."""
        rows = self._drop_forgotten(self._unwrap_results(
            client.search(query=fact, filters=self._read_filters(), top_k=self._dedup_candidate_k(),
                          **({"shown": 0} if self._recall_backend == "hindsight" else {}))))
        texts = [r.get("memory") for r in rows if isinstance(r, dict) and r.get("memory")]
        if not texts:
            return None, 0.0
        vecs = self._dedup_embed([fact] + texts)
        if not vecs or len(vecs) != len(texts) + 1:
            norm = " ".join(fact.split())
            same = next((t for t in texts if " ".join(t.split()) == norm), None)
            return (same, 1.0) if same else (texts[0], 0.0)
        scored = [(t, self._dedup_cos(vecs[0], v)) for t, v in zip(texts, vecs[1:])]
        return max(scored, key=lambda tv: tv[1])

    def _bgr_ledger(self, record: Dict[str, Any]) -> None:
        """One row per reviewer write attempt in ``<home>/state/background-review-mem0.jsonl``."""
        try:
            from agent.redact import redact_sensitive_text
            from hermes_cli.profiles import get_active_profile_name
            path = self._hermes_home() / "state" / "background-review-mem0.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {"ts": time.time(), "profile": get_active_profile_name(), **record}
            for key in ("fact", "supersedes", "matched"):
                if row.get(key):
                    row[key] = redact_sensitive_text(str(row[key]), force=True)[:200]
            with self._ledger_lock, open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.warning("background-review mem0 ledger write failed: %s", e)

    def remember(self, fact: str, *, supersedes: str = "") -> Dict[str, Any]:
        """Write one reviewer fact through the ladder; returns ``{"result", "verdict", ...}``."""
        supersedes = owner_rule.unlabelled(supersedes or "")
        if self._read_only:
            return {"error": "Memory is read-only for this profile. Nothing was stored.", "verdict": "refused"}
        if not str((self._config or {}).get("user_id") or "").strip():
            return {"error": "memory_remember needs a configured mem0 user_id (pin_user_id or MEM0_USER_ID); "
                             "refusing to write into a default bucket.", "verdict": "refused"}
        if self._is_breaker_open() and not self._window_open():
            return {"error": "Mem0 temporarily unavailable. The change was NOT applied. Re-issue it when the "
                             "store is back.", "verdict": "error"}
        from .capture_scrub import scan as _secret_scan
        if (hits := _secret_scan(fact) + _secret_scan(supersedes or "")):
            # Deterministic boundary BEFORE any search/embed/add: the model's "never the secret"
            # instruction is not one. The ledger gets the verdict, never the text.
            self._bgr_ledger({"fact": "[withheld: secret-shaped]", "verdict": "refused_secret",
                              "patterns": sorted(set(hits))})
            return {"error": "Refused: the fact looks like it contains a secret ("
                             + ", ".join(sorted(set(hits))) + "). Store a pointer, never the secret.",
                    "verdict": "refused_secret"}
        # A replayed fact has no reviewer to reword it: it is stored.
        if self._replay_at is None and self._bgr_dated_status(fact):
            self._bgr_ledger({"fact": fact, "verdict": "refused_status", "supersedes": supersedes or None})
            return {"error": "Refused: this is a dated status line, stale within days. Nothing was stored. If part of "
                             "it is still true in a month (a rule, path, command, id or cause), call again with only "
                             "that part, worded as a lasting fact."
                             + (" The older fact named in supersedes is still stored." if supersedes else ""),
                    "verdict": "refused_status"}
        if self._replay_at is None and (refused := owner_rule.refusal(fact)):
            self._bgr_ledger({"fact": fact, "verdict": "refused_uncited", "supersedes": supersedes or None})
            return {"error": refused, "verdict": "refused_uncited"}
        if (held := self._hold("memory_remember", {"fact": fact, "supersedes": supersedes})) is not None:
            held["verdict"] = "error" if "error" in held else "held"
            self._bgr_ledger({"fact": fact, "verdict": held["verdict"], "supersedes": supersedes or None})
            return held
        out: Dict[str, Any]
        try:
            client = self._get_client()
            norm_hash = self._bgr_norm_hash(fact)
            retires = bool(supersedes) and self._supersedes_retires()
            old, why = client.find_superseded(supersedes) if retires else ([], "")
            # A replayed correction may be stored already (its hide failed, or the process died): only the hide is left.
            again = retires and self._replay_at is not None
            hit = [] if supersedes and not again else self._drop_forgotten(self._unwrap_results(
                client.search_meta_filtered(fact, {"dedup_hash": norm_hash}, top_k=5)))
            if again:  # the old fact itself, when the correction repeats its text, is no replacement for it
                hit = [h for h in hit if h["id"] not in {f["document_id"] for f in old}]
            if hit:
                out = {"result": "Already stored (exact match); nothing written.", "verdict": "deduped_exact"}
                from .hindsight_backend import NOT_FOUND
                if again and why != NOT_FOUND:  # not found = hidden by the earlier run
                    out.update(self._retire_superseded(client, old, why, hit))
            else:
                matched, score = self._bgr_nearest(client, fact)
                # A replayed fact has no reviewer to ask "is yours a correction?": it is stored.
                if not supersedes and matched and score >= self._bgr_threshold() and self._replay_at is None:
                    out = {"result": "A near-identical fact is already stored; nothing written. If yours changes "
                                     "or corrects it, call again with supersedes=<the stored text>. If yours adds "
                                     "something it lacks, call again with only that part.",
                           "verdict": "deduped_similar", "matched": matched, "score": round(score, 3)}
                else:
                    filters = self._write_filters(write_kind="deliberate")
                    meta = filters["metadata"]
                    meta.update(write_origin="background_review", dedup_hash=norm_hash, **owner_rule.metadata(fact))
                    if self._replay_at is not None:
                        meta["source_turn_at"] = _iso_utc(self._replay_at)
                    content = fact
                    # As in _forget_ids, a replay is not counted against the hourly cap.
                    if old and self._replay_at is None and (
                            self._velocity_count("forget") >= self._destructive_cfg["max_forget_per_hour"]):
                        old, why = [], "the hourly forget limit is reached"
                    if supersedes:
                        meta["supersedes"] = supersedes[:500]
                    if supersedes and not old:  # else the old value would live on as a fact of the new one
                        content = f'{fact} (Supersedes: "{supersedes[:300]}")'
                    # Waiting: the old fact goes only once the new one can be found.
                    saved = client.add([{"role": "user", "content": content}], **filters, infer=False,
                                       **({"wait": True} if old else {}))
                    out = {"result": "Fact stored.", "verdict": "stored_supersedes" if supersedes else "stored"}
                    if retires:
                        out.update(self._retire_superseded(client, old, why, saved["results"]))
                    if matched:
                        out.update(matched=matched, score=round(score, 3))
            self._record_success()
        except Exception as e:
            self._record_failure()
            out = {"error": f"Failed to remember: {e}. {_write_failure_text(e)}", "verdict": "error"}
        self._bgr_ledger({"fact": fact, "verdict": out["verdict"], "supersedes": supersedes or None,
                          "matched": out.get("matched"), "score": out.get("score"),
                          **{k: out[k] for k in ("retired", "not_retired") if k in out}})
        return out

    def _supersedes_retires(self) -> bool:
        return self._backend == "hindsight" and self._truthy((self._config or {}).get("supersedes_retires", False))

    def _retire_superseded(self, client, old: list, why: str, saved: list) -> Dict[str, Any]:
        """Forget what a stored correction replaces; the reply's fields. The correction is stored by
        now, so a failure here is reported and never raised."""
        if old and not saved:
            why = "no fact could be extracted from the new one"
        elif old:
            entry = {"op": "forget", "mode": "supersedes", "id": old[0]["document_id"], "by": saved[0]["id"]}
            try:
                self._ledger_append({**entry, "outcome": "pending"})
                if n := client.retire(old, saved[0]["id"]):
                    self._ledger_append({**entry, "rows": 1, "facts": n, "outcome": "ok"})
                    return {"result": "Fact stored. The fact it replaces is forgotten (memory_forget restores it).",
                            "retired": {"id": entry["id"], "facts": n}}
                why = "it was already gone"
            except Exception as e:
                why = f"hiding it failed: {str(e)[:120]}"
            self._ledger_append({**entry, "outcome": "fail", "error": why})
        return {"result": f"Fact stored. Nothing was retired: {why}.", "not_retired": why}

    # -- Durable queue for foreground memory_conclude (store unreachable) ----------------------------

    def _queue_conclude(self, conclusion: str, reason: str) -> Optional[str]:
        """Queue a conclude the store could not take. Returns the tool reply, or None when the
        fact could not be queued (the caller then returns the original error)."""
        pipe = self._get_capture_pipeline()
        if pipe is None:
            return None
        from .capture_queue import conclude_idem_key
        payload = self._conclude_payload(conclusion)
        key = conclude_idem_key(payload["user_id"], payload["agent_id"], conclusion, self._host)
        try:
            pipe.enqueue_conclude(key, payload)
        except Exception as e:
            logger.warning("memory_conclude could not be queued (fact NOT stored): %s", e)
            return None
        logger.warning("memory_conclude queued for retry (store unreachable: %s)", reason[:200])
        return json.dumps({"result": "queued (store unreachable); will land when mem0 is back",
                           "queued": True})

    def _conclude_payload(self, conclusion: str) -> Dict[str, Any]:
        """A conclude that lands later (_land_queued_conclude)."""
        filters = self._write_filters(write_kind="deliberate")
        metadata = dict(filters["metadata"])
        metadata["dedup_hash"] = self._bgr_norm_hash(conclusion)
        self._conclude_metadata(metadata, conclusion)
        if self._backend == "hindsight":  # it ranks by date: the day it was said, not the day it lands
            metadata["source_turn_at"] = _iso_utc(time.time())
        return {"text": conclusion, "user_id": filters["user_id"],
                "agent_id": filters["agent_id"], "metadata": metadata, "host": self._host,
                "queued_at": time.time()}

    # -- Hindsight maintenance window (hindsight_hold.py) -------------------------------------------

    def _window_open(self) -> bool:
        if self._backend != "hindsight" or self._replay_at is not None:
            return False
        from . import hindsight_hold
        return hindsight_hold.active()

    def _hold(self, tool: str, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The reply when an open Hindsight window took this write, None when it must go to the store."""
        if not self._window_open():
            return None
        from . import hindsight_hold
        return hindsight_hold.hold({
            "tool": tool, "args": args, "home": str(self._hermes_home()), "target": self._host,
            "user_id": self._user_id, "agent_id": self._agent_id,
            "lane": getattr(self, "_orig_lane", None), "sender": getattr(self, "_orig_sender_id", None)})

    def _check_queued_host(self, payload: Dict[str, Any]) -> None:
        # The queue file is per machine, shared by every profile on it. Leasing is scoped to this
        # host, so this only trips on a row whose target column disagrees with its payload; it
        # stays as the last guard: a row for another mem0 never lands here (raise = stays pending).
        host = payload.get("host")
        if host and host != self._host:
            raise RuntimeError(f"queued conclude targets another mem0 host ({host})")

    def _queued_conclude_landed(self, payload: Dict[str, Any]) -> bool:
        """True if the queued fact is already live (same dedup_hash, not forgotten). Raises on a
        lookup failure so the drain retries instead of writing a possible duplicate."""
        self._check_queued_host(payload)
        dedup_hash = (payload.get("metadata") or {}).get("dedup_hash")
        if not dedup_hash:
            return False
        hits = self._unwrap_results(self._get_client().search_meta_filtered(
            payload.get("text", ""), {"dedup_hash": dedup_hash}, top_k=1))
        return bool(self._drop_forgotten(hits))

    def _land_queued_conclude(self, payload: Dict[str, Any]) -> None:
        """The direct POST for a queued conclude: no gate. infer=false keeps mem0 from extracting; Hindsight extracts."""
        self._check_queued_host(payload)
        self._get_client().add(
            [{"role": "user", "content": payload["text"]}],
            user_id=payload.get("user_id"), agent_id=payload.get("agent_id"),
            metadata=dict(payload.get("metadata") or {}), infer=False)
        self._record_success()

    @staticmethod
    def _unwrap_results(response: Any) -> list:
        """Normalize Mem0 API response — v2 wraps results in {"results": [...]}."""
        if isinstance(response, dict):
            return response.get("results", [])
        if isinstance(response, list):
            return response
        return []

    def _observe_rerank_response(self, response: Any, *, requested: bool) -> None:
        """Feed real server metadata into the always-on incident detector."""
        if not requested or self._rerank_incidents is None:
            return
        metadata = response.get("_rerank") if isinstance(response, dict) else None
        if not isinstance(metadata, dict):
            metadata = {
                "status": "failure",
                "failure_class": "missing_metadata",
                "effective_arm": RERANK_OFF,
            }
        self._rerank_incidents.observe(metadata)

    @staticmethod
    def _is_forgotten(m: Any) -> bool:
        """True if a memory carries the forget tombstone (metadata flag or text sentinel)."""
        if not isinstance(m, dict):
            return False
        meta = m.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("forgotten") is True:
            return True
        text = m.get("memory") or ""
        return isinstance(text, str) and text.lstrip().startswith(_FORGOTTEN_PREFIX)

    @classmethod
    def _drop_forgotten(cls, memories: list) -> list:
        """C9 single choke point: strip forgotten memories from any read result.

        Every read surface (search, profile, prefetch) MUST route through this so a
        soft-forgotten memory genuinely stops influencing the agent. Authoritative
        client-side filter (get_all has no server-side metadata exclude).
        """
        return [m for m in (memories or []) if not cls._is_forgotten(m)]

    @staticmethod
    def _apply_temporal_boost(results: list, window) -> list:
        """W3-TEMPORAL: stable-partition results so in-window candidates rank first.

        Recency is a BOOST, not a hard filter (spec §2.1): rows whose created_at
        falls in the [start,end) UTC window move ahead of out-of-window rows, but
        every row is retained and relative order WITHIN each group is preserved
        (Python's sort is stable) — so the best in-window match is never dropped,
        and an out-of-window semantic hit still surfaces if nothing in-window beats
        it. Rows missing/unparseable created_at sort as out-of-window (never
        promoted on a bad timestamp).
        """
        if not results:
            return results
        return sorted(
            results,
            key=lambda r: 0 if created_at_in_window(r.get("created_at"), window) else 1,
        )

    @staticmethod
    def _merge_temporal(ranked: list, deep: list, window) -> list:
        """Windowed order without reranking the deep pool (t_d8fba4f2).

        ``ranked`` is the reranked top_k list, exactly what the search returns with the
        feature off; ``deep`` is the un-reranked over-fetched pool. Order: in-window rows of
        ``ranked`` (reranked order), then in-window rows only ``deep`` found (its order),
        then the out-of-window rows of ``ranked``. With no in-window row anywhere the
        result is ``ranked`` unchanged.
        """
        def key(r):
            return r.get("id") or r.get("memory")

        seen = {key(r) for r in ranked}
        inside = [r for r in ranked if created_at_in_window(r.get("created_at"), window)]
        extra = [r for r in deep
                 if key(r) not in seen and created_at_in_window(r.get("created_at"), window)]
        outside = [r for r in ranked if not created_at_in_window(r.get("created_at"), window)]
        return inside + extra + outside

    def _temporal_deep_leg(self, client, query: str, deep_k: int):
        """The un-reranked deep fetch, sent unlogged and forgotten-filtered; [] when the store would log it."""
        if not client.recall_log_suppressible():
            return []
        return self._drop_forgotten(self._unwrap_results(client.search(
            query=query, filters=self._read_filters(), rerank=False,
            keyword_search=self._keyword_search, top_k=deep_k,
            no_recall_log=True)))

    def _temporal_pool(self) -> ThreadPoolExecutor:
        with self._client_lock:
            if self._temporal_executor is None:
                self._temporal_executor = _DaemonThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="mem0-temporal")
            return self._temporal_executor

    def system_prompt_block(self) -> str:
        return save_text.prompt_block(self._user_id, read_only=self._read_only, capturing=self._captures_turns())

    def _gbrain_pointers(self, query: str, *, limit: int, deadline_s: float, with_text: bool = True) -> list:
        """Run the read-only gbrain document leg (Phase 2b). Returns
        [{file,title,score,line,docid}] pointers, and is
        degraded-safe — ANY failure (serve down, auth broken, deadline hit) -> []
        so a down gbrain never breaks a turn and never falls back to blocking.
        Pages under a `private_slug_prefixes` prefix this chat is not listed for are dropped here."""
        if not self._gbrain_enabled:
            return []
        cfg = self._gbrain_cfg
        try:
            url, creds_path = gbrain_recall.endpoint(
                cfg, getattr(self, "_gbrain_block", "mem0_gbrain"))
        except gbrain_recall.MissingConfigKey as e:  # no default endpoint: leg stays off
            if not getattr(self, "_gbrain_missing_key_logged", False):
                self._gbrain_missing_key_logged = True
                logger.error("gbrain document leg off: %s", e)
            return []
        text_chars = gbrain_recall.text_budget(cfg) if with_text else 0
        try:
            rows = gbrain_recall.gbrain_search(
                query,
                limit=int(limit) + (gbrain_recall.HIDDEN_EXTRA_ROWS if self._gbrain_hidden else 0),
                min_score=float(cfg.get("min_score", 0.5)),
                deadline_s=float(deadline_s),
                url=url,
                creds_path=creds_path,
                with_text=text_chars > 0,
            )
            rows = gbrain_recall.visible(rows, self._gbrain_hidden, int(limit)) if self._gbrain_hidden else rows
            return gbrain_recall.fill_passages(rows, text_chars) if text_chars else rows
        except Exception as e:  # belt-and-suspenders; gbrain_search already swallows
            logger.debug("gbrain prefetch leg failed: %s", e)
            return []

    def _retire_prefetch_executor(self, future: Future) -> None:
        idle_executor = None
        with self._prefetch_submit_lock:
            if self._prefetch_future is future:
                idle_executor = self._prefetch_executor
                self._prefetch_executor = None
        if idle_executor is not None:
            # Future callbacks run on the worker itself. A non-waiting shutdown
            # queues the sentinel and lets that worker exit after the callback.
            idle_executor.shutdown(wait=False, cancel_futures=False)

    def _prefetch_executor_for_submit(self) -> ThreadPoolExecutor:
        if self._prefetch_executor is None:
            self._prefetch_executor = _DaemonThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="mem0-prefetch",
            )
        return self._prefetch_executor

    def on_turn_start(self, turn_number: int, message: str, **kwargs) -> Optional[_TurnSearch]:
        """Current-turn mode: start this turn's mem0 search now and return its handle. The caller
        keeps the handle and passes the same object to prefetch(turn_handle=...); nothing else can
        reach the search. ``session_id`` is read here once, for the document block only.
        Legacy mode returns None (prefetch() then serves the previous-message lookup)."""
        if not self._prefetch_current_turn or not self._auto_recall:
            return None
        sid = str(kwargs.get("session_id") or "")
        query = self._current_turn_query(message)
        wait_s = self._prefetch_wait_s
        if not query:
            # build_turn_context() makes no prefetch call for a trivial turn: log it here.
            handle = _TurnSearch(self, sid, "", wait_s, status="gated", reason="trivial")
            handle.consumed = True
            self._log_turn_wait(handle, "gated")
            return handle
        if self._prefetch_specificity_gated(_cap_query(query)):
            # Gate A: no /search for a pure acknowledgment, so no slot either.
            handle = _TurnSearch(self, sid, query, wait_s, status="gated", reason="specificity")
        elif self._recall_side()._is_breaker_open():
            handle = _TurnSearch(self, sid, query, wait_s, status="breaker_open")
        else:
            with self._turn_lock:
                admitted = self._turn_inflight < _TURN_SEARCH_MAX_INFLIGHT
                if admitted:
                    self._turn_inflight += 1
            handle = _TurnSearch(self, sid, query, wait_s, status="started" if admitted else "busy")
            if admitted:
                try:
                    spawn_context_thread(self._run_turn_search, name="mem0-turn-search",
                                         args=(handle,)).start()
                except Exception as e:  # no worker: the turn reads an error, not a wait
                    with self._turn_lock:
                        self._turn_inflight -= 1
                    handle.error = e
                    handle.done.set()
        if handle.status != "started":
            self._log_turn_wait(handle, handle.status)
        # Note text matched to an earlier message would answer the wrong question, so with text on
        # the documents are searched for this message, inside the wait the turn already has.
        cfg = self._gbrain_cfg
        if (self._gbrain_prefetch_enabled and gbrain_recall.text_budget(cfg) and handle.status != "busy"
                and gbrain_recall.is_lookup_intent(query, int(cfg.get("intent_min_tokens", 1)))):
            handle.docs = gbrain_recall.TurnDocs(lambda: self._gbrain_pointers(
                _cap_query(query), limit=int(cfg.get("prefetch_limit", 3)),
                deadline_s=min(wait_s, float(cfg.get("total_deadline_s", 4.0)))), spawn_context_thread)
        return handle

    def _log_turn_wait(self, handle: "_TurnSearch", outcome: str, waited_s: float = 0.0,
                       extra: str = "") -> None:
        """The one mem0.prefetch_wait line of a current-turn handle: hash and length, never text."""
        reason = f" reason={handle.reason}" if handle.reason else ""
        logger.info(
            "mem0.prefetch_wait outcome=%s%s waited_ms=%d elapsed_ms=%d budget_ms=%d inflight=%d q=%s qlen=%d%s",
            outcome, reason, int(waited_s * 1000), int((time.monotonic() - handle.started) * 1000),
            int(self._prefetch_wait_s * 1000), self._turn_inflight,
            self._prefetch_query_hash(handle.query), len(handle.query), extra,
        )

    @staticmethod
    def _current_turn_query(message: Any) -> str:
        """The query prefetch_all() will pass for this message: the same trivial gate the turn
        uses, then the manager's harness/skill stripping. "" = this turn makes no search."""
        if not isinstance(message, str) or is_trivial_prompt(message):
            return ""
        from agent.memory_manager import MemoryManager
        return MemoryManager._strip_skill_scaffolding(message) or ""

    def _run_turn_search(self, job: "_TurnSearch") -> None:
        """Worker: fill the handle, release its in-flight slot. No breaker state is changed here.
        The store exchange ends by started + _TURN_SEARCH_DEADLINE_S whatever the store does."""
        def _answered(late: str = "") -> None:
            job.answered, job.late = True, late
        try:
            job.result = self._mem0_prefetch_leg(
                job.query, on_answer=_answered,
                deadline=job.started + _TURN_SEARCH_DEADLINE_S, answer_by=job.deadline, log_qtext=False)
        except Exception as e:
            job.error = e
            logger.debug("mem0 turn search failed: %s", _error_fields(e))
        finally:
            with self._turn_lock:
                self._turn_inflight -= 1
            job.done.set()

    def _consume_turn_handle(self, handle: "_TurnSearch", query: str, session_id: Any = "") -> str:
        """Serve the turn that holds ``handle``, once. Wait for its own search up to its deadline,
        never past it; a ready result is used whenever it finished. Timeout, error or a search that
        never ran: no mem0 block. Only this wait moves the breaker. The document block is the one
        warmed for the handle's own non-empty session id, injected only when the consuming call's
        ``session_id`` is that same id (a rotated or emptied id gets none); a busy turn gets none."""
        with self._turn_lock:
            if handle.consumed:
                return ""
            handle.consumed = True
        if handle.status == "busy":
            return ""
        mem0_text = ""
        if handle.status == "started":
            if handle.query != query:
                self._log_turn_wait(handle, "mismatch")
            else:
                t0 = time.monotonic()
                finished = handle.done.wait(timeout=max(0.0, handle.deadline - t0))
                waited = time.monotonic() - t0
                if not finished:
                    # Same as a join timeout: a store that never answers trips the breaker.
                    self._recall_side()._record_failure()
                    self._log_turn_wait(handle, "timeout", waited)
                elif handle.error is not None:
                    self._recall_side()._record_failure()
                    self._log_turn_wait(handle, "error", waited, " " + _error_fields(handle.error))
                else:
                    mem0_text = handle.result or ""
                    if handle.answered:
                        self._recall_side()._record_success()
                    self._log_turn_wait(handle, "ok", waited, f" late={handle.late}" if handle.late else "")
        mem0_block = f"## Mem0 Memory\n{mem0_text}" if mem0_text else ""
        if handle.docs is not None:
            own = handle.query == query and handle.session_id and session_id == handle.session_id
            return gbrain_recall.join_blocks(mem0_block, handle.docs.block(handle.deadline) if own else "")
        docs_block = ""
        if handle.session_id:
            with self._prefetch_lock:
                docs_block = self._docs_ready.pop(handle.session_id, "")
            if session_id != handle.session_id:
                docs_block = ""   # the id rotated or emptied before consume: never inject it into another session
        if docs_block:
            head, _, rest = docs_block.partition("\n")
            docs_block = f"{head}\n{_DOCS_PREVIOUS_LABEL}" + (f"\n{rest}" if rest else "")
        return gbrain_recall.join_blocks(mem0_block, docs_block)

    def prefetch(self, query: str, *, session_id: str = "", turn_handle: Any = None) -> str:
        if not self._auto_recall:
            return ""
        if self._prefetch_current_turn:
            # Only the handle this provider gave the caller at on_turn_start; no handle, no block.
            if not isinstance(turn_handle, _TurnSearch) or turn_handle.provider is not self:
                return ""
            return self._consume_turn_handle(turn_handle, query, session_id)
        future = self._prefetch_future
        # Breaker open: queue_prefetch submitted nothing new, so the only in-flight future is the
        # one already stuck on the dead store. Joining it again would charge every turn the full
        # budget for a result that cannot arrive.
        if future and not future.done() and not self._recall_side()._is_breaker_open():
            try:
                future.result(timeout=self._prefetch_join_timeout_s)
            except FutureTimeoutError:
                with self._prefetch_submit_lock:
                    if self._prefetch_future is future:
                        self._prefetch_timed_out = True
                # A store that accepts the connection and never answers (wedged, or packets
                # dropped after SYN) used to cost EVERY turn the full join budget and never trip
                # the breaker: the worker was still inside its 30 s urlopen when the next turn
                # rotated it away. A join timeout is a failure for the breaker's purposes.
                self._recall_side()._record_failure()
            except Exception as e:
                logger.debug("Mem0 prefetch worker failed: %s", e)
        with self._prefetch_lock:
            result = self._prefetch_result
            docs_block = self._prefetch_docs
            self._prefetch_result = ""
            self._prefetch_docs = ""
        # mem0 block is rendered EXACTLY as before (byte-identical when docs off, INV-6/AC1);
        # the document block is strictly additive and only joined when present (INV-3a/m2).
        mem0_block = f"## Mem0 Memory\n{result}" if result else ""
        return gbrain_recall.join_blocks(mem0_block, docs_block)

    def _mem0_prefetch_leg(self, query: str, *, on_answer: Optional[Callable[[str], None]] = None,
                           deadline: Optional[float] = None, answer_by: Optional[float] = None,
                           log_qtext: bool = True) -> str:
        """The mem0 half of a prefetch: Gate A, one /search, L2, L3. Returns the memory
        lines to inject ("" = inject nothing). A store error raises; the caller records it.
        ``on_answer`` replaces the breaker reset when the store answered (current-turn jobs); it gets the
        store's ``late`` mark. ``answer_by``: when the turn stops waiting, told to Hindsight only.
        ``deadline`` (current-turn jobs): the absolute time.monotonic() by which the self-host
        /search exchange ends; ``log_qtext=False`` logs the query's length instead of its text on
        the success line."""
        query = _cap_query(query)
        # GATE A (specificity, PRIMARY — spec v0.6): a pure-acknowledgment turn
        # ("yes please","ok do it") carries no recall intent, so inject NOTHING and
        # SKIP the /search round-trip entirely. This is the actual fix for the
        # "yes please → random memory" bug (a live benchmark proved cosine alone
        # can't separate the junk from on-topic; query specificity can). Fail-open:
        # _prefetch_specificity_gated swallows any error → not gated.
        if self._prefetch_specificity_gated(query):
            logger.info("mem0.prefetch_floor outcome=gated_specificity n_content=0 q=%s qtext=%s",
                        self._prefetch_query_hash(query),
                        self._prefetch_query_text(query))
            # No request was made, so this is NOT evidence the store is up: never touch
            # the breaker here (an ack turn used to reset the failure count, and in the
            # half-open state it would have closed the breaker without a probe).
            return ""   # inject nothing (D-4)
        client = self._get_recall_client()
        # INV-8(ii) PREFETCH profile (the every-turn hot path). Ace's call
        # (2026-06-24): rerank RIDES prefetch too (the cross-encoder's +40
        # semantic / +11 temporal win is worth it), bounded by the prefetch
        # join ceiling (now 10s, config prefetch_join_timeout_s). Two gates keep
        # it honest: (1) exact-token queries skip rerank — the cross-encoder
        # REGRESSES IP/email/port that RRF already nails; (2) a runtime kill-flag
        # (mem0.json retrieval_kill.rerank) the correctness canary can flip to
        # auto-revert without a redeploy (INV-8 control surface). An EXPLICIT flag
        # — one of exactly two enumerated call-sites that send retrieval flags.
        _pf_rerank = (
            self._rerank == RERANK_BUILTIN
            and not self._is_exact_token_query(query)
            and not self._rerank_killed()
        )
        _bound = {"deadline": deadline} if deadline is not None and isinstance(
            client, _DirectRestMem0Client) else {}
        if answer_by is not None and self._recall_backend == "hindsight":
            _bound["answer_by"] = answer_by
        response = client.search(
            query=query[:self._prefetch_query_chars or None], filters=self._read_filters(), rerank=_pf_rerank,
            rerank_deadline_ms=self._rerank_deadline_ms if _pf_rerank else None,
            keyword_search=self._keyword_search, top_k=5, **self._hindsight_switches(), **_bound)
        self._observe_rerank_response(response, requested=_pf_rerank)
        results = self._drop_forgotten(self._unwrap_results(response))
        # `floor_outcome` is kept for the daily digest, whose pattern needs the field:
        # "no_results" = the SEARCH itself came back empty, "not_run" = it returned rows
        # (whatever L2/L3 then dropped).
        _floor_outcome = "no_results" if not results else "not_run"
        _injected = 0
        # L2 RERANK GATE (PRIMARY, spec 2026-07-07): the cross-encoder's per-row
        # rerank_score SEPARATES on-topic (+2..+5) from off-topic junk (-6..-11)
        # where the RRF score (saturates ~1.0) and cosine (flat) cannot. Runs FIRST
        # (cheapest — no embed, just reads the score already in the response) and
        # drops sub-threshold candidates. Default-OFF (config-gated); fails OPEN.
        _rr_outcome = "rr_disabled"
        if results:
            results, _rr_outcome = self._apply_rerank_gate(query, results)
        # L3 GAP (dynamic top-k): trim the long tail beyond `max_gap` of the top
        # rerank_score. Runs after L2, config-gated (default OFF), fails OPEN.
        _gap_outcome = "gap_disabled"
        if results:
            results, _gap_outcome = self._apply_rerank_gap(query, results)
        # L2 may drain ALL candidates (empty results); make "inject nothing"
        # EXPLICIT like Gate A does — never rely on _prefetch_result being pre-cleared
        # by a preceding prefetch() (a double queue_prefetch could otherwise leave a
        # prior query's stale block; Greptile #212 P2).
        lines = learned_date.lines(results, self._config, self._temporal_tz)
        text = "\n".join(f"- {l}" for l in lines)
        _injected = len(lines)
        # Final "what recall actually injected this turn" line — fires on EVERY
        # substantive turn (past Gate A). `injected` is the number of memory lines
        # placed in front of the model. To judge WHY a turn injected nothing, read
        # `rr_outcome` and the `mem0.prefetch_rerank` line's scores.
        # Query text logged in full (qtext=); memory ROW text is not. Top-level recall row.
        if log_qtext:
            logger.info(
                "mem0.prefetch injected=%d floor_outcome=%s rr_outcome=%s gap_outcome=%s rerank=%s exact=%s q=%s qtext=%s",
                _injected, _floor_outcome, _rr_outcome, _gap_outcome, _pf_rerank,
                self._is_exact_token_query(query),
                self._prefetch_query_hash(query),
                self._prefetch_query_text(query),
            )
        else:  # current-turn: the line carries the query's hash and length, never its text
            logger.info(
                "mem0.prefetch injected=%d floor_outcome=%s rr_outcome=%s gap_outcome=%s rerank=%s exact=%s q=%s qlen=%d",
                _injected, _floor_outcome, _rr_outcome, _gap_outcome, _pf_rerank,
                self._is_exact_token_query(query),
                self._prefetch_query_hash(query), len(query),
            )
        if on_answer:
            on_answer(str(response.get("late") or "") if isinstance(response, dict) else "")
        else:
            self._recall_side()._record_success()
        return text

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        if not self._auto_recall or self._recall_side()._is_breaker_open():
            return
        # Current-turn mode: the mem0 search runs at turn start (on_turn_start); the end of the
        # turn only warms the document leg from this message, for the next turn to use unwaited.
        current = self._prefetch_current_turn
        if current:
            if not self._gbrain_prefetch_enabled or gbrain_recall.text_budget(self._gbrain_cfg):
                return  # off, or searched at turn start (text_chars)
            sid = str(session_id or "")
            if not sid:  # a document block is kept for a named session only, never for ''/None
                return
            with self._prefetch_lock:
                self._docs_warm.pop(sid, None)
                self._docs_warm[sid] = query
                self._docs_ready.pop(sid, None)
                while len(self._docs_warm) > _TURN_SLOTS_MAX:
                    _old = next(iter(self._docs_warm))
                    del self._docs_warm[_old]
                    self._docs_ready.pop(_old, None)

        def _run_once(run_query: str, epoch: int, run_sid: str):
            t_start = time.monotonic()
            if not current:
                try:
                    text = self._mem0_prefetch_leg(run_query)
                    # INV-3a: commit the mem0 block FIRST — it is never dropped because the
                    # document leg is slow. The document leg is strictly additive and runs after.
                    with self._prefetch_lock:
                        if epoch == self._prefetch_epoch:
                            self._prefetch_result = text
                except Exception as e:
                    self._recall_side()._record_failure()
                    if self._backend == "hindsight":
                        logger.warning("hindsight recall failed, nothing injected: %s", _error_fields(e))
                    logger.debug("Mem0 prefetch failed: %s", e)

            # Phase 2b: gbrain document leg (flag-gated). INV-4a/INV-7: the mem0 leg
            # has its OWN budget; skipped when mem0 overran it, and the deadline is
            # min(own deadline, join-ceiling remainder), so the two legs combined can
            # never blow prefetch_join_timeout_s. Intent-gated. Degraded-safe end to end.
            try:
                if self._gbrain_prefetch_enabled:
                    gb_budget = float(self._gbrain_cfg.get("mem0_budget_s", 6.0))
                    gb_elapsed = time.monotonic() - t_start
                    gb_deadline = float(self._gbrain_cfg.get("total_deadline_s", 4.0))
                    gb_remaining = float(self._prefetch_join_timeout_s) - gb_elapsed - 0.25
                    gb_eff_deadline = min(gb_deadline, gb_remaining)
                    if (
                        gb_elapsed <= gb_budget
                        and gb_eff_deadline >= 0.5
                        and gbrain_recall.is_lookup_intent(
                            run_query, int(self._gbrain_cfg.get("intent_min_tokens", 1))
                        )
                    ):
                        gb_hits = self._gbrain_pointers(
                            run_query,
                            limit=int(self._gbrain_cfg.get("prefetch_limit", 3)),
                            deadline_s=gb_eff_deadline, with_text=False,  # block may reach another session
                        )
                        gb_block = gbrain_recall.render_gbrain_block(gb_hits)
                        if gb_block:
                            with self._prefetch_lock:
                                if epoch != self._prefetch_epoch:
                                    pass
                                elif not current:
                                    self._prefetch_docs = gb_block
                                elif self._docs_warm.get(run_sid) == run_query:
                                    # Kept for the session that warmed it, never another one.
                                    self._docs_ready[run_sid] = gb_block
            except Exception as e:
                logger.debug("gbrain prefetch leg failed: %s", e)

        def _run_latest(first_query: str, epoch: int, first_sid: str):
            run_query, run_sid = first_query, first_sid
            while True:
                _run_once(run_query, epoch, run_sid)
                with self._prefetch_submit_lock:
                    if epoch != self._prefetch_epoch or self._prefetch_pending is None:
                        return
                    run_query, run_sid = self._prefetch_pending
                    self._prefetch_pending = None

        submitted_future = None
        with self._prefetch_submit_lock:
            future = self._prefetch_future
            if future and not future.done():
                if self._prefetch_timed_out:
                    if self._prefetch_executor is not None:
                        self._prefetch_executor.shutdown(wait=False, cancel_futures=True)
                    self._prefetch_executor = None
                    self._prefetch_future = None
                    self._prefetch_pending = None
                    self._prefetch_timed_out = False
                    # Invalidate the abandoned worker: it may still be running inside a
                    # stuck network call and must not write results or drain pending
                    # queries once we hand the lane to a fresh executor.
                    self._prefetch_epoch += 1
                else:
                    # Do not let the single-worker executor queue unbounded stale
                    # prefetches. Keep only the latest request; the worker drains it
                    # after the in-flight call completes.
                    self._prefetch_pending = (query, str(session_id or ""))
                    return
            self._prefetch_pending = None
            self._prefetch_timed_out = False
            self._prefetch_thread = None
            submitted_future = self._prefetch_executor_for_submit().submit(
                _run_latest, query, self._prefetch_epoch, str(session_id or "")
            )
            self._prefetch_future = submitted_future
        submitted_future.add_done_callback(self._retire_prefetch_executor)

    def _live_capture(self) -> str:
        """Re-resolve the capture flag from the LIVE source (env > mem0.json `capture` > default),
        so a flip is honored WITHOUT a provider restart and WITHOUT lag (fixes the flip-lag footgun).

        Cache invalidation is by mem0.json MTIME + the env var, not a time window: the hot path only
        does a cheap stat(), and re-reads/parses the file only when it actually changed. So an
        operator's auto<->off flip is picked up on the very next capture decision — no rollback lag
        (Greptile P1) — while steady-state calls stay cheap. On any error, falls back to the
        init-time self._capture. Also updates self._capture so interlock + logs stay consistent."""
        try:
            from hermes_constants import get_hermes_home
            cfg_path = get_hermes_home() / "mem0.json"
            try:
                mtime = cfg_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            env_val = os.environ.get("MEM0_CAPTURE")
            sig = (mtime, env_val)
            if sig == getattr(self, "_live_capture_sig", None) and getattr(self, "_live_capture_val", None) is not None:
                return self._live_capture_val
            cfg_capture = None
            if mtime and cfg_path.exists():
                cfg_capture = json.loads(cfg_path.read_text(encoding="utf-8-sig")).get("capture")
            value, source = resolve_capture(env_val, cfg_capture)
            self._live_capture_val = value
            self._live_capture_sig = sig
            # keep the frozen fields in sync so the interlock / logs reflect the live decision
            self._capture, self._capture_source = value, source
            return value
        except Exception:
            return self._capture

    def _captures_turns(self) -> bool:
        """Whether sync_turn queues a turn now; the prompt block and memory_conclude's description say the same."""
        if self._read_only or not capture_is_on(self._live_capture()):
            return False
        return self._capture_router_config_error() is None  # router enabled but unconfigured: queues nothing

    def _build_capture_router(self):
        """Build the Arm-B two-pass capture router from the `mem0_capture_router` sub-block of
        mem0.json, or return None if the flag is absent/off (default OFF -> byte-identical to today).
        Degrade-safe: any import/construction error -> None (router disabled, drain worker unchanged).

        The router runs ADDITIVELY on top of the unchanged mem0 write path and NEVER writes to mem0;
        it stages world/event facts to disk while `staging_mode` is true (default). No new env var:
        the flag + all knobs live in mem0.json; the bridge secrets come from 1Password via `op read`
        exactly as the codex-/gemini-bridge launchers resolve them."""
        try:
            from . import capture_router
        except ImportError:  # flat import (unit tests with PYTHONPATH=<dir>)
            try:
                import capture_router  # type: ignore
            except Exception:
                return None
        if self._capture_router_config_error() is not None:
            return None  # already logged once; this profile queues no turns (sync_turn)
        try:
            return capture_router.build_router_from_config(self._config or {})
        except Exception as e:
            logger.warning("mem0 capture-router build failed (router disabled): %s", e)
            return None

    def _capture_router_config_error(self):
        """The MissingConfigKey of an ENABLED but unconfigured `mem0_capture_router` block, or None.
        Checked once per loaded config; the one ERROR naming block and key is logged here.

        Such a profile queues NO turns (sync_turn returns first): the capture queue is shared by
        every profile on the host, and a drain owned by another profile would route this one's
        turns with that profile's router and inbox. A missing key turns the feature off for the
        profile that lacks it, completely. Never raises."""
        cfg = self._config or {}
        cached = getattr(self, "_router_cfg_err", None)
        if cached is not None and cached[0] is cfg:
            return cached[1]
        err = None
        try:
            try:
                from . import capture_router
            except ImportError:
                import capture_router  # type: ignore
            err = capture_router.router_config_error(cfg)
        except Exception as e:
            logger.debug("mem0 capture-router config check failed: %s", e)
        if err is not None:
            logger.error("capture-router disabled, this profile queues no turns: %s", err)
        self._router_cfg_err = (cfg, err)
        return err

    def _get_capture_pipeline(self):
        """Lazy-build the A-lite capture pipeline (queue + drain worker + gate-version guard +
        cross-process bgr interlock). Composed, not inlined — see capture_pipeline.py. Built once,
        degrade-safe: on any construction error, returns None and capture stays off (INV-3).
        None for a read_only profile: the queue file is shared, so its drain would send other profiles' saves."""
        if self._read_only:
            return None
        pipe = getattr(self, "_capture_pipeline", None)
        if pipe is not None:
            # If capture was OFF at build time (worker not started) and has since been flipped ON,
            # an idle agent may have inherited un-drained rows that never got a start signal
            # (Greptile P1). Re-check on every access so a live enable activates the drain+reaper.
            try:
                pipe.maybe_start_pending()
            except Exception:
                pass
            return pipe
        try:
            from . import capture_pipeline, capture_scrub

            def _add(messages, kwargs) -> int:
                # Returns the number of memories the server extracted+wrote for this turn, so the
                # drainer knows whether to EXPECT rows in the post-write scrub read. FAIL-CLOSED
                # (Greptile P1): if the response shape is anything we can't confidently parse as an
                # explicit empty result, return 1 (assume >=1 written) so the scrub REQUIRES rows —
                # an unknown success shape must never let an empty read be read as "nothing written".
                resp = self._get_client().add(messages, **kwargs)
                self._record_success()
                try:
                    if isinstance(resp, dict) and "results" in resp:
                        return len(resp["results"] or [])
                    if isinstance(resp, list):
                        return len(resp)
                except Exception:
                    pass
                return 1   # unknown/opaque success shape -> assume a write happened (require_rows)

            def _recall_idem(key: str) -> int:
                # NOTE: must RAISE on transient failure (do NOT swallow to 0). The drain worker
                # treats an idem-check error as "unknown" and requeues fail-closed, so a transient
                # search fault never causes a duplicate re-add (Greptile P1).
                resp = self._get_client().search_meta_filtered(
                    "", {"capture_idem": key}, top_k=_CAPTURE_SCRUB_MAX_ROWS)
                rows = self._unwrap_results(resp)
                return len(rows)

            def _get_written(key: str):
                # Must RAISE on transient failure: the drainer's post-write scrub fails CLOSED
                # (requeues) if it cannot read the rows it just wrote, so a secret is never left
                # recallable behind a completed queue row (Greptile P1). Fetch a HIGH ceiling of
                # rows for the idem key — NOT one page.
                # COMPLETENESS GUARD (Greptile P1): if the result HITS the cap, we cannot prove we
                # saw every row (mem0 may have extracted more, or the backend may cap top_k). Rather
                # than scan a partial set and complete the item — leaving a possible secret beyond
                # the window — RAISE, which routes into the fail-closed scrub-requeue. In practice a
                # single turn yields a handful of facts, so this never trips; it just makes "assumed
                # complete" impossible.
                resp = self._get_client().search_meta_filtered(
                    "", {"capture_idem": key}, top_k=_CAPTURE_SCRUB_MAX_ROWS)
                rows = self._unwrap_results(resp)
                if len(rows) >= _CAPTURE_SCRUB_MAX_ROWS:
                    raise RuntimeError(
                        f"capture scrub read hit the {_CAPTURE_SCRUB_MAX_ROWS}-row cap for "
                        f"capture_idem={key!r}; cannot prove the page is complete — failing closed")
                return [{"id": r.get("id", ""), "memory": r.get("memory", "")}
                        for r in rows]

            def _forget(mid: str):
                # Must RAISE on failure (Greptile P1): the drain worker's scrub fails CLOSED and
                # requeues if a forget of a secret-bearing memory doesn't land. Swallowing here would
                # let the row be marked done with the secret still recallable.
                self._get_client().update(mid, text=f"{_FORGOTTEN_PREFIX} [secret-scrubbed]",
                                          metadata={"forgotten": True, "capture_scrubbed": True})

            pipe = capture_pipeline.CapturePipeline(
                # LIVE capture source (Greptile P1 — flip-lag footgun): resolve the capture flag at
                # DECISION TIME from the same precedence resolver, not the value frozen at init, so a
                # live capture flip (off<->on) is honored without a provider restart.
                capture_on_fn=lambda: capture_is_on(self._live_capture()),
                add_fn=_add,
                recall_idem_fn=_recall_idem,
                scrub_fn=lambda facts: capture_scrub.filter_facts(facts),
                forget_fn=_forget,
                get_written_fn=_get_written,
                write_filters=self._write_filters(write_kind="auto"),
                breaker_open_fn=self._is_breaker_open,
                alert_fn=lambda m: logger.warning("MEM0-CAPTURE-ALERT %s", m),
                # Arm-B two-pass capture router (Phase 2.5), flag-gated via mem0.json
                # `mem0_capture_router.enabled` (default OFF). None => byte-identical to today.
                router=self._build_capture_router(),
                conclude_add_fn=self._land_queued_conclude,
                conclude_exists_fn=self._queued_conclude_landed,
                target=self._host,
                # Done-row retention (capture_retention.py), mem0.json `capture_retention`;
                # absent or enabled=false (the default) => done rows are kept as today.
                retention=self._config.get("capture_retention"),
                # mem0 keeps its one row at a time whatever the key says.
                drain_workers=(self._config.get("capture_drain_workers")
                               if self._backend == "hindsight" else None),
            )
            self._capture_pipeline = pipe
            return pipe
        except Exception as e:
            logger.warning("mem0 capture pipeline unavailable (capture disabled): %s", e)
            self._capture_pipeline = None
            return None


    def on_session_switch(self, new_session_id: str, **kwargs) -> None:
        """Keep the session a memory_conclude write is tagged with current (capture_provenance)."""
        if new_session_id:
            self._session_id = str(new_session_id)

    def _turn_provenance(self, session_id: str, turn_user_at: Any) -> Optional[Dict[str, Any]]:
        """source_* metadata for one auto-captured turn, or None while capture_provenance is off.

        source_turn_at is when this turn's own user message arrived (ISO-8601 UTC); when that time is
        missing or cannot be converted it is sync time and source_turn_at_defaulted is True. Never raises:
        provenance must not drop, delay or fail a capture (sync_turn enqueues without it on any error)."""
        if not self._capture_provenance and self._backend != "hindsight":
            return None  # (Hindsight ranks by date, so a turn sent there is always dated)
        from datetime import datetime, timezone
        at = None
        if isinstance(turn_user_at, (int, float)) and not isinstance(turn_user_at, bool):
            try:
                if math.isfinite(turn_user_at) and turn_user_at > 0:
                    at = datetime.fromtimestamp(float(turn_user_at), tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                at = None  # e.g. a millisecond epoch past datetime's range
        prov: Dict[str, Any] = {}
        if at is None:
            prov["source_turn_at"] = datetime.fromtimestamp(time.time(), tz=timezone.utc).isoformat()
            prov["source_turn_at_defaulted"] = True
        else:
            prov["source_turn_at"] = at
        sid = session_id or self._session_id
        if sid:
            prov["source_session_id"] = str(sid)
        return prov

    def _conclude_metadata(self, metadata: Dict[str, Any], conclusion: str) -> Dict[str, Any]:
        """memory_conclude writes gain source_session_id, when the switch is on and it is known, and the message an
        owner rule cites."""
        metadata.update(owner_rule.metadata(conclusion))
        if self._capture_provenance and self._session_id:
            metadata["source_session_id"] = self._session_id
        return metadata

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "",
                  turn_user_at: Optional[float] = None) -> None:
        """Enqueue the completed turn for durable, salience-gated, server-side auto-capture.

        A-lite: the ONLY synchronous step is a tiny durable enqueue (INV-3, never blocks the turn);
        the background drain worker does the slow server-side extraction (mem0 runs the salience gate
        as custom_instructions) + retry + secret-scrub. Capture only fires when capture_is_on AND the
        certified gate version matches (D-11). Degrade-safe: any failure leaves the turn untouched.
        Reads the LIVE capture flag (self._live_capture) so an off->on/on->off flip takes effect
        without a restart (flip-lag footgun).
        """
        if not self._captures_turns():
            return
        # SIZE CAP (Greptile P1: don't drop a user fact just because the ASSISTANT side is large).
        # The poison case the provider rejects (HTTP 502 "provider rejected as malformed") is a giant
        # *input* — a pasted multi-KB review/system/tool-dump prompt with no durable user facts. That
        # lives in user_content. A normal turn with a small user fact ("my DNS is AdGuard") but a huge
        # assistant/tool response is legitimate and MUST still be captured. So:
        #   - if the USER side alone exceeds the cap -> skip (true poison prompt, can't succeed), else
        #   - keep the turn but TRUNCATE the assistant side to the remaining budget, preserving the
        #     user fact while staying under the provider's malformed-payload ceiling.
        user_content = user_content or ""
        assistant_content = assistant_content or ""
        if len(user_content) > _CAPTURE_MAX_TURN_CHARS:
            logger.debug("mem0 sync_turn: user content exceeds capture size cap (%d chars) — skipped",
                         len(user_content))
            return
        budget = _CAPTURE_MAX_TURN_CHARS - len(user_content)
        if len(assistant_content) > budget:
            logger.debug("mem0 sync_turn: assistant content truncated %d->%d chars to fit size cap "
                         "(user fact preserved)", len(assistant_content), budget)
            assistant_content = assistant_content[:budget]
        pipe = self._get_capture_pipeline()
        if pipe is None:
            return
        try:
            # a stable per-turn ordinal so the idempotency key is deterministic across retries
            self._capture_turn_ordinal = getattr(self, "_capture_turn_ordinal", 0) + 1
            try:
                provenance = self._turn_provenance(session_id, turn_user_at)
            except Exception as e:  # provenance never costs a capture: enqueue exactly as without it
                logger.debug("mem0 capture provenance skipped: %s", e)
                provenance = None
            if provenance is None:
                pipe.enqueue_turn(user_content, assistant_content,
                                  session_id=session_id or "default",
                                  turn_ordinal=self._capture_turn_ordinal)
            else:
                if session_id:
                    self._session_id = session_id
                pipe.enqueue_turn(user_content, assistant_content,
                                  session_id=session_id or "default",
                                  turn_ordinal=self._capture_turn_ordinal,
                                  provenance=provenance)
        except Exception as e:
            logger.warning("mem0 sync_turn enqueue failed (turn not captured): %s", e)

    def capture_stats(self) -> Dict[str, Any]:
        """Observability for the daily digest: certified?, gate version, queue depth, drain counters."""
        pipe = getattr(self, "_capture_pipeline", None)
        if pipe is None:
            return {"capture": self._capture, "pipeline": "not-built"}
        try:
            return {"capture": self._capture, **pipe.stats()}
        except Exception as e:
            return {"capture": self._capture, "error": str(e)[:120]}

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        if self._read_only:
            return [PROFILE_SCHEMA, SEARCH_SCHEMA]
        schemas = [PROFILE_SCHEMA, SEARCH_SCHEMA, save_text.conclude_schema(self._captures_turns())]
        if self._destructive_enabled:
            schemas += save_text.destructive_schemas(self._curates(), atomic=self._atomic_delete())
        return schemas

    def handle_tool_call(self, tool_name: str, args: dict, **kwargs) -> str:
        tool_name = tool_names.current_name(tool_name)
        if tool_name in ("memory_forget", "memory_delete") and (why := (self._config or {}).get("_destructive_problem")):
            return tool_error(f"not applied: {why}")
        # Not offered, but still routable (the manager indexes the tools before initialize() too).
        if self._read_only and tool_name not in ("memory_profile", "memory_search"):
            return tool_error(f"{tool_name}: memory is read-only for this profile. Nothing was changed.")
        if tool_name == "memory_conclude" and (reply := conclude_gate.reply(self, args.get("conclusion"))):
            return reply

        side = self._recall_side() if tool_name == "memory_search" else self
        if side._is_breaker_open() and not (tool_name in ("memory_forget", "memory_delete") and self._window_open()) and not (
                tool_name in ("memory_forget", "memory_delete") and self._save_waits(args)):
            if tool_name == "memory_conclude" and args.get("conclusion"):
                queued = self._queue_conclude(args["conclusion"], "circuit breaker open")
                if queued is not None:
                    return queued
            left = max(0, int(side._breaker_open_until - time.monotonic()))
            return tool_error(
                f"mem0 memory store is DOWN ({self._host or 'mem0 cloud'}: {side._consecutive_failures} "
                f"consecutive failures; not retried for {left}s). This is NOT an empty result: "
                f"memories exist but cannot be read now. Tell the user memory is unavailable; "
                f"do not answer as if nothing was stored."
                + ("" if tool_name in ("memory_search", "memory_profile") else
                   " The change was NOT applied. Re-issue it when the store is back."))

        try:
            client = self._get_recall_client() if tool_name == "memory_search" else self._get_client()
        except Exception as e:
            return tool_error(str(e))

        if tool_name == "memory_profile":  # health: allow HX011 -- the ladder is older; the rename only changed its strings (t_746c188c)
            try:
                memories = self._drop_forgotten(
                    self._unwrap_results(client.get_all(filters=self._read_filters())))
                self._record_success()
                if not memories:
                    return json.dumps({"result": "No memories stored yet."})
                lines = [owner_rule.line(m, self._config) for m in memories if m.get("memory")]
                return json.dumps({"result": "\n".join(lines), "count": len(lines)})
            except Exception as e:
                self._record_failure()
                return tool_error(self._read_failure_text("Failed to fetch profile", e))

        elif tool_name == "memory_search":
            query = args.get("query", "")
            if not query:
                return tool_error("Missing required parameter: query")
            # Over the embedder's limit the store answers 502: send the head and tail only.
            query = _cap_query(query)
            # INV-8(ii) deliberate precision path: the normalized configured arm is
            # authoritative and reversible; do not inherit the server default or accept
            # per-call overrides. This is the second enumerated flag-passing call site.
            rerank = self._rerank == RERANK_BUILTIN
            # W2-RERANK gate: an exact-identifier lookup (IP/port/email/long-id) skips
            # rerank — the cross-encoder demotes the exact match RRF already ranks #1.
            # The configured arm is authoritative; the model cannot override it per call.
            if rerank and self._is_exact_token_query(query):
                rerank = False
            if rerank and self._rerank_killed():
                rerank = False
            top_k = min(int(args.get("top_k", 10)), 50)
            # W3-TEMPORAL: if the query carries a temporal expression and the feature
            # is on, resolve it to a created_at [start,end) UTC window and over-fetch a
            # deeper candidate pool so the in-window boost can surface a correctly-dated
            # row that sits below the top_k semantic cut. No window / feature off → the
            # fetch is byte-identical to before (fetch_k == top_k). This is NOT a third
            # flag-passing call-site (INV-8): it only varies top_k, an already-enumerated
            # flag on this call-site.
            window = None
            if self._temporal_search:
                try:
                    window = parse_temporal_window(
                        query, tz_name=self._temporal_tz, pad_days=_TEMPORAL_PAD_DAYS)
                except Exception as e:  # never let a parse bug break recall
                    logger.debug("Mem0 temporal parse failed (%s); ignoring window", e)
                    window = None
            # Reranked: never rerank the deep pool (that tripled latency). The reranked
            # top_k search is unchanged and an un-reranked deep fetch runs beside it.
            deep_k = max(top_k, self._temporal_overfetch) if window else top_k
            native: Dict[str, Any] = {}
            if self._recall_backend == "hindsight":  # ranks by the window itself: no deep pool, no boost
                deep_k, native = top_k, {"temporal_window": window, **self._hindsight_switches()}
            # One question = one recall_events row set: the deep leg is sent with
            # X-Mem0-No-Recall-Log, and runs only when the store is known to honour it for
            # this key (admin key). Otherwise it is skipped and the reranked search stands
            # alone (the feature degrades to the single search, never a double-logged one).
            deep = None
            if (window is not None and rerank and deep_k > top_k
                    and callable(getattr(client, "recall_log_suppressible", None))):
                try:
                    deep = self._temporal_pool().submit(
                        self._temporal_deep_leg, client, query, deep_k)
                except Exception as e:
                    logger.debug("Mem0 temporal deep fetch not started (%s)", e)
            fetch_k = top_k if rerank else deep_k  # un-reranked: one deep fetch is cheap
            try:
                response = client.search(
                    query=query, filters=self._read_filters(), rerank=rerank,
                    rerank_deadline_ms=self._rerank_deadline_ms if rerank else None,
                    keyword_search=self._keyword_search, top_k=fetch_k, **native)
                self._observe_rerank_response(response, requested=rerank)
                results = self._drop_forgotten(self._unwrap_results(response))
                side._record_success()
                if deep is not None:
                    try:
                        pool = deep.result(timeout=_TEMPORAL_DEEP_GRACE_S)
                    except Exception as e:  # late or failed: the reranked list stands alone
                        logger.debug("Mem0 temporal deep fetch dropped (%s)", type(e).__name__)
                        pool = []
                    results = self._merge_temporal(results, pool, window)
                elif window is not None and not native:
                    results = self._apply_temporal_boost(results, window)
                results = results[:top_k]
                # INV-7/AC4: explicit search fans out to the gbrain document leg
                # regardless of the intent gate (the user chose to search). Additive
                # `docs` key only; off or empty -> no `docs` key, byte-identical reply.
                docs = self._gbrain_pointers(
                    query,
                    limit=int(self._gbrain_cfg.get("search_limit", 5)),
                    deadline_s=float(self._gbrain_cfg.get("total_deadline_s", 4.0)),
                ) if self._gbrain_search_enabled else []
                # t_1d8d5081: additive `history_hint` key only; off or no identifier -> no key.
                hint = history_hint.history_hint(history_hint.identifier_terms(
                    query, self._EXACT_TOKEN_RE, int(self._history_hint_cfg.get("max_terms", 6))),
                    match_any=getattr(self, "_history_hint_match_any", False),
                ) if self._history_hint_enabled else ""
                if not results:
                    if docs or hint:
                        out = {"result": "No relevant memories found."}
                        if docs:
                            out["docs"] = docs
                        if hint:
                            out["history_hint"] = hint
                        return json.dumps(out)
                    return json.dumps({"result": "No relevant memories found."})
                items = [self._search_item(r) for r in results]
                out = {"results": items, "count": len(items)}
                if docs:
                    out["docs"] = docs
                if hint:
                    out["history_hint"] = hint
                return json.dumps(out)
            except Exception as e:
                side._record_failure()
                return tool_error(self._read_failure_text("Search failed", e))

        elif tool_name == "memory_conclude":
            conclusion = args.get("conclusion", "")
            if not conclusion:
                return tool_error("Missing required parameter: conclusion")
            try:
                filters = self._write_filters(write_kind="deliberate")
                filters["metadata"]["dedup_hash"] = self._bgr_norm_hash(conclusion)
                self._conclude_metadata(filters["metadata"], conclusion)
                client.add([{"role": "user", "content": conclusion}], **filters, infer=False)
                self._record_success()
                return json.dumps({"result": "Fact stored."})
            except Exception as e:
                self._record_failure()
                # Connection-level failure (refused/timeout/5xx): the store is unreachable, not
                # refusing this fact. Queue it durably instead of losing it. A 4xx is a
                # deterministic rejection and still errors (a retry can never succeed).
                from .capture_drain import _classify_add_error
                if _classify_add_error(e) != "deterministic_client_error":
                    queued = self._queue_conclude(conclusion, str(e))
                    if queued is not None:
                        return queued
                return tool_error(f"Failed to store: {e}. {_write_failure_text(e)}")

        elif tool_name in ("memory_forget", "memory_delete"):
            # C1 fail-closed: if the gate is off these tools were never registered,
            # so reaching here means "unknown tool" (never a silent enabled-looking no-op).
            if not self._destructive_enabled:
                return tool_error(f"Unknown tool: {tool_name}")
            if self._recall_client and (
                    only := [i for i in self._collect_ids(args) if self._recall_client.not_in_mem0(i)]):
                return tool_error(f"{tool_name}: {', '.join(only)} came from Hindsight and has no mem0 id, so it "
                                  "cannot be changed here. Nothing was changed. Tell the user.")
            if self._atomic_delete():
                from . import atomic_batch
                return json.dumps(atomic_batch.change(self, client, tool_name, args))
            try:
                if tool_name == "memory_forget":
                    return self._handle_forget(client, args)
                return self._handle_delete(client, args)
            except Exception as e:
                self._record_failure()
                return tool_error(f"{tool_name} failed: {e}. {_write_failure_text(e)}", **getattr(e, "which_facts", {}))

        return tool_error(f"Unknown tool: {tool_name}")

    def _atomic_delete(self) -> bool:
        return self._backend == "hindsight" and (self._config or {}).get("hindsight_atomic_delete") is True

    def _curates(self) -> bool:
        return self._backend == "hindsight" and (self._config or {}).get("hindsight_curate") is True

    def _save_waits(self, args: dict) -> bool:
        """A forget or delete by id has something to do here though the store is down: a save of that memory waits."""
        if self._backend != "hindsight" or self._atomic_delete() or not self._destructive_enabled or args.get("restore"):
            return False
        try:
            client = self._get_client()
            return any(client.save_waits(str(i)) for i in self._collect_ids(args))
        except Exception as e:
            logger.debug("mem0: the queue could not be read: %s", e)
            return False

    def _search_item(self, r: dict) -> dict:
        """One memory_search result. A row that lists its facts one by one (Hindsight, ``hindsight_curate``)
        is shown by its best fact, whose id names that fact alone; the others that matched follow."""
        shown = r.get("facts") or [{"id": self._mem_id(r), "memory": r.get("memory", "")}]
        best, *others = (owner_rule.noted(f, r.get("metadata"), self._config) for f in shown)
        return {**best, "score": r.get("score", 0), **({"document_id": self._mem_id(r)} if r.get("facts") else {}),
                **learned_date.field(r, self._config, self._temporal_tz), **({"same_document": others} if others else {})}

    @staticmethod
    def _part_of(m: dict) -> dict:
        """For the ledger: the document a single fact belongs to."""
        return {"document_id": m["document_id"]} if m.get("document_id") else {}

    def _gone(self, op: str, mode: str, mid: str, e: Exception) -> Optional[dict]:
        """The result row, and the ledger's, of an id that vanished between the read and the change."""
        if not getattr(e, "gone", False):
            return None
        self._ledger_append({"op": op, "mode": mode, "id": mid, "rows": 0, "outcome": "not_found"})
        return {"id": mid, "outcome": "not_found", "error": str(e)}

    def _delete_limits(self, client) -> dict:
        """The argument that bounds one tool call's deletes; only Hindsight's client waits for anything."""
        return {"limits": client.delete_limits()} if self._backend == "hindsight" else {}

    def _also_done(self, answer: Any) -> dict:
        """What Hindsight's delete of one fact did besides, or left undone, for the reply and the ledger: waiting writes
        of its document that were dropped, a vector that could not be made, edges left in the graph (None: not known)."""
        said = answer if self._backend == "hindsight" and isinstance(answer, dict) else {}
        return {**{k: said[k] for k in ("queued_save_dropped", "queued_dropped", "graph_edges_held", "graph_skipped") if said.get(k)},
                **({"reembedded": False} if said.get("reembedded") is False else {}),
                **({"graph_edges_removed": None} if said.get("graph_edges_removed", 0) is None else {})}

    # -----------------------------------------------------------------------
    # Destructive tools (memory_forget / memory_delete) — gated, Apollo+Aegis only.
    # Spec: ~/.hermes/plans/2026-06-10_mem0-destructive-tools-spec.md
    # -----------------------------------------------------------------------

    def _hermes_home(self):
        from hermes_constants import get_hermes_home
        return get_hermes_home()

    def _ledger_path(self):
        return self._hermes_home() / "mem0-destructive-ledger.jsonl"

    def _mint_store_path(self):
        return self._hermes_home() / "mem0-mint-store.json"

    # --- C4 ledger: append-only, 0o600, write-before-act ---------------------

    def _ledger_append(self, record: dict, stop: Optional[Callable[[], bool]] = None, *, before_write=None) -> None:
        """Append one JSONL record (never mutate a prior line) and fsync.

        Caller appends a `pending` record (fsync'd) BEFORE the irreversible op,
        then a terminal `ok`/`fail` record after. Two rows, never a rewrite.
        ``stop`` bounds the waits for the locks (TimeoutError), never the write itself.
        """
        record = {"ts": time.time(), "agent_id": self._agent_id, **record}
        from .capture_queue import append_ledger, poll_lock
        if stop is None:
            self._ledger_lock.acquire()
        else:
            poll_lock(lambda: self._ledger_lock.acquire(blocking=False), stop)
        try:
            append_ledger(self._ledger_path(), record, stop, before_write=before_write)
        finally:
            self._ledger_lock.release()

    def _velocity_count(self, op: str, *, strict=False) -> int:
        """Count sent attempts (legacy: completed rows) in the trailing hour from the
        DURABLE ledger (not process memory — a restart can't reset the guard)."""
        n = 0
        if self._window_open():
            from . import hindsight_hold
            n = hindsight_hold.held_ids(f"memory_{op}", self._agent_id)
        path = self._ledger_path()
        if not path.exists():
            return n
        cutoff = time.time() - 3600.0
        malformed = 0
        try:
            # A crash can split even a UTF-8 character. Decode one record at a time.
            with open(path, "rb") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line.decode("utf-8-sig"))
                        if not isinstance(rec, dict):
                            raise ValueError("expected a ledger record")
                        rows = rec.get("rows", 1)
                        if type(rows) is not int or rows < 0:
                            raise ValueError("invalid ledger count")
                        if (rec.get("budget", rec.get("op")) == op and rec.get("outcome") in ("sent", "ok", "partial")
                                and rec.get("agent_id") == self._agent_id and float(rec.get("ts", 0)) >= cutoff):
                            n += rows
                    except (ValueError, TypeError, OverflowError, RecursionError):
                        malformed += 1
        except OSError:
            if strict:
                raise
            return n
        if malformed and malformed != getattr(self, "_ledger_warned", 0):
            logger.warning("mem0: skipped %d malformed destructive ledger records", malformed)
            self._ledger_warned = malformed
        return n

    # --- C3 confirm-token mint-store: random, single-use, TTL, set-hash ------

    @staticmethod
    def _set_hash(op: str, ids, versions: Optional[dict] = None) -> str:
        """What a token is good for: this operation on these memories, as they were shown. ``versions``: id -> anything
        that changes when the memory is written anew under the same id."""
        import hashlib
        joined = json.dumps([op, *sorted([str(i), str((versions or {}).get(i, ""))] for i in ids)])
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()

    def _load_mint_store(self) -> dict:
        path = self._mint_store_path()
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError):
            return {}

    def _save_mint_store(self, store: dict) -> None:
        path = self._mint_store_path()
        ttl = self._destructive_cfg["token_ttl_seconds"]
        now = time.time()
        pruned = {t: r for t, r in store.items()
                  if not r.get("consumed") and (now - r.get("issued_at", 0)) < ttl}
        tmp = str(path) + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(pruned).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, str(path))
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass

    @contextmanager
    def _mint_lock(self):
        # The token file is shared by separate provider instances and processes.
        from .capture_queue import lock_file
        sidecar = f"{self._mint_store_path()}.lock"
        with open(sidecar, "a+b") as lock:
            if self._atomic_delete():
                from . import hindsight_backend as hs
                until = time.monotonic() + hs._DELETE_WAIT_S
                lock_file(lock, lambda: hs.is_interrupted() or time.monotonic() >= until)
            else:
                lock_file(lock)
            yield

    def _mint_token(self, op: str, ids, versions: Optional[dict] = None) -> str:
        import secrets
        token = secrets.token_urlsafe(32)
        with self._mint_lock():
            store = self._load_mint_store()
            store[token] = {"set_hash": self._set_hash(op, ids, versions),
                            "issued_at": time.time(), "consumed": False}
            self._save_mint_store(store)
        return token

    def _consume_token(self, token: str, op: str, ids, versions: Optional[dict] = None):
        """Validate exist+unexpired+unconsumed+set-hash, then mark consumed.

        Returns (ok: bool, reason: str). Single-use: success marks consumed.
        """
        if not token:
            return False, "no confirm_token supplied"
        ttl = self._destructive_cfg["token_ttl_seconds"]
        with self._mint_lock():
            store = self._load_mint_store()
            rec = store.get(token)
            if not rec:
                return False, "no valid dry-run token (not minted / expired / already used)"
            if rec.get("consumed"):
                return False, "token already used"
            if (time.time() - rec.get("issued_at", 0)) >= ttl:
                return False, "token expired — re-run the dry-run"
            if rec.get("set_hash") != self._set_hash(op, ids, versions):
                return False, ("matched set or one of its memories changed since dry-run (TOCTOU), or the token is another "
                               "operation's — re-run the dry-run")
            rec["consumed"] = True
            store[token] = rec
            self._save_mint_store(store)
        return True, "ok"

    # --- scope + filter resolution (C7) -------------------------------------

    # Page size for the destructive by-filter scope read. The server's default
    # GET /memories page is 20 rows (see get_all); the self-hosted route caps
    # `limit` at 100k and (2026-12-16) has no offset or cursor, so a store
    # larger than one page cannot be read whole there and the read refuses.
    _DESTRUCTIVE_LIST_LIMIT = 100_000
    # Pages before the read gives up (bounds memory on a client that pages).
    _DESTRUCTIVE_MAX_PAGES = 20

    class ScopeTruncated(Exception):
        """The in-scope store could not be read whole; .rows = rows read."""

        def __init__(self, rows: int):
            super().__init__(rows)
            self.rows = rows

    class FilterRefused(ValueError):
        """The store cannot apply this filter as one text; the message says why."""

    def _read_scope(self, client) -> list:
        """The FULL configured user-wide scope, or raise ScopeTruncated.

        A page shorter than the requested limit ends the read. A full page asks
        for the next one by offset; a page that brings no new id means the
        server ignored the offset (the self-hosted route does), so the store is
        larger than one page and the read refuses instead of reporting a
        truncated set as the whole store.
        """
        page = self._DESTRUCTIVE_LIST_LIMIT
        if self._backend == "hindsight":  # its list route caps a page at 1,000: the client pages
            rows, complete = client.list_scope(page)
            if not complete:
                raise self.ScopeTruncated(len(rows))
            return rows
        rows, seen = [], set()
        for _ in range(self._DESTRUCTIVE_MAX_PAGES):
            kw = {"filters": self._read_filters(), "limit": page}
            if rows:
                kw["offset"] = len(rows)
            batch = self._unwrap_results(client.get_all(**kw))
            new = [m for m in batch
                   if self._mem_id(m) is None or self._mem_id(m) not in seen]
            if rows and not new and batch:
                raise self.ScopeTruncated(len(rows))
            rows.extend(new)
            seen.update(self._mem_id(m) for m in new)
            if len(batch) < page:
                return rows
        raise self.ScopeTruncated(len(rows))

    def _resolve_filter(self, client, filter_arg: str, allm=None) -> list:
        """Resolve a filter to an in-scope memory list (C7 scope-lock).

        The filter is ALWAYS constrained to the configured user_id; a caller can
        never reach another tenant's store. We read the full in-scope set
        (_read_scope, raises ScopeTruncated) and apply a best-effort substring
        match for a NL/text filter (the catastrophe floor C8a is the real guard,
        so over-matching is safe — it just refuses).
        An empty/whitespace filter matches the WHOLE in-scope set (→ C8a refuses).
        """
        if allm is None:
            allm = self._read_scope(client)
        f = (filter_arg or "").strip().lower()
        if not f or f in ("*", "all", "everything"):
            return list(allm)
        return [m for m in allm if f in str(m.get("memory", "")).lower()]

    def _match(self, client, filter_arg: str) -> tuple:
        """(the matching memories, how many match, how many there are). A store that can apply the filter
        itself (Hindsight with ``hindsight_curate``) names single facts, up to the mass floor: more are
        refused anyway. Otherwise the whole store is read; that raises ScopeTruncated."""
        select = getattr(client, "select", None)
        text = filter_arg or ""   # as written: a space at its end is a word's end
        got = select("" if text.strip().lower() in ("", "*", "all", "everything") else text,
                     int(self._destructive_cfg["absolute_mass_floor"])) if select else None
        if got is not None:
            return [{"id": i, "version": got["versions"][i]} for i in got["ids"]], got["count"], got["total"]
        if self._atomic_delete():
            raise self.FilterRefused("not applied: no filter selection from the store")
        allm = self._read_scope(client)
        matches = self._resolve_filter(client, filter_arg, allm)
        return matches, sum(1 for m in matches if self._mem_id(m)), len(allm)

    def _in_scope_total(self, client) -> int:
        """C8a denominator: ALWAYS the full configured user-wide scope count."""
        return len(self._read_scope(client))

    def _mass_check(self, matched: int, total: int):
        """C8a: refuse (no token) if matched is a mass fraction of the store.
        Returns (is_mass: bool, reason: str)."""
        ratio = self._destructive_cfg["unscoped_ratio"]
        floor = self._destructive_cfg["absolute_mass_floor"]
        if matched >= floor:
            return True, (f"refused: {matched} memories ≥ absolute mass floor ({floor}). "
                          "Whole-store/mass deletion is an operator-CLI action, not an agent tool.")
        if total > 0 and (matched / total) >= ratio:
            return True, (f"refused: {matched}/{total} ({matched/total:.0%}) ≥ mass ratio "
                          f"({ratio:.0%}). Mass deletion is an operator-CLI action, not an agent tool.")
        return False, ""

    @staticmethod
    def _mem_id(m: dict):
        return m.get("id") or m.get("memory_id")

    def _read_before(self, client, mid: str):
        """C2: get(mid) before any destroy. Returns (mem_dict | None). Raises when the store did not
        say: an outage reported as "not found" is a change lost without a word."""
        from .capture_drain import _status_from_msg
        try:
            m = client.get(mid)
            return m if isinstance(m, dict) and m else None
        except Exception as e:
            if "not found" in str(e).lower() or _status_from_msg(str(e).lower()) in (400, 404, 422):
                return None
            raise

    @staticmethod
    def _failed_ids(results: list, failure: Optional[Exception]) -> dict:
        """The top-level ``error`` of a by-id reply in which an id failed."""
        if failure is None:
            return {}
        n = sum(1 for r in results if r["outcome"] in ("fail", "skipped", "partial"))
        if part := sum(1 for r in results if r["outcome"] == "partial"):
            return {"error": f"{n} of {len(results)} ids failed, {part} of them in part: their results say which facts are hidden."}
        return {"error": f"{n} of {len(results)} ids failed. {_write_failure_text(failure)}"}

    def _was(self, text: str, key: str = "was") -> dict:
        """The stored text for a tool reply or the ledger. On hindsight, none: a row there is a whole
        document, and a copy outside the store would outlive its deletion."""
        return {} if self._backend == "hindsight" else {key: _trunc(text)}

    # --- forget handler ------------------------------------------------------

    def _handle_forget(self, client, args: dict) -> str:
        # restore (un-forget) path (C5)
        if args.get("restore"):
            return self._forget_restore(client, args.get("memory_id"))

        ids = self._collect_ids(args)
        if ids:
            forced = {"force": True} if self._replay_at is not None and args.get("force") else {}   # held only when it was used
            return self._forget_ids(client, ids, args.get("reason", ""), forced, args.get("versions") if self._replay_at is not None else None)
        if args.get("filter") is not None:
            return self._bulk("forget", client, args)
        return tool_error("memory_forget needs memory_id, memory_ids, filter, or restore.")

    def _forget_ids(self, client, ids: list, reason: str, forced: Optional[dict] = None, versions: Optional[dict] = None) -> str:
        """``forced``: {"force": True} when that lifted a by-filter forget's soft cap, for the ledger. ``versions``: of the
        memories as a by-filter preview showed them, kept with a forget that a window holds."""
        forced = forced or {}
        # velocity guard (C8d)
        used = 0 if self._replay_at is not None else self._velocity_count("forget")  # counted when it was held
        cap = self._destructive_cfg["max_forget_per_hour"]
        if used + len(ids) > cap:
            return tool_error(f"forget velocity exceeded: {used}/{cap} in the last hour; "
                              f"cooldown. (requested {len(ids)} more)")
        if self._replay_at is not None and versions and (changed := client.changed(versions)):
            return tool_error(f"refused (HTTP 409): {len(changed)} of {len(ids)} memories changed since this forget was confirmed. "
                              "Nothing was forgotten.")
        keep = {"memory_ids": ids, "reason": reason, **({"versions": versions} if versions else {}), **forced}
        if (held := self._hold("memory_forget", keep)) is not None:
            return json.dumps(held)
        results, failure = [], None
        for mid in ids:
            waited, m = {}, None
            try:
                # Hindsight: a save of it that still waits would bring it to life later. Dropped before the store is asked: in
                # an outage the change below fails, and the save would land first when the store is back.
                if self._backend == "hindsight" and client.save_waits(mid):
                    self._ledger_append({"op": "forget", "mode": "id", "id": mid, "queued_save": True, "outcome": "pending"})
                    waited = {"queued_save_dropped": True} if client.drop_waiting_save(mid) else {}
                m = self._read_before(client, mid)
                hidden = "not_found" if not m else "already_forgotten" if self._is_forgotten(m) else ""
                m = m or {}
                if hidden and not waited and not (
                        self._backend == "hindsight" and client.has_queued(m.get("document_id") or mid)):
                    results.append({"id": mid, "outcome": hidden})
                    continue
                original = m.get("memory", "")
                meta = dict(m.get("metadata") or {})
                safe_reason = (reason or "superseded").replace("\n", " ")[:120]
                meta.update({"forgotten": True, "forgotten_at": time.time(),
                             "forgotten_by": self._agent_id, "original_text": original})
                self._ledger_append({"op": "forget", "mode": "id", "id": mid, **self._part_of(m),
                                     **self._was(original), **forced, "outcome": "pending"})
                done = client.update(mid, text=f"{_FORGOTTEN_PREFIX} {safe_reason}", metadata=meta)
                said = ({**{k: done[k] for k in ("facts", "queued_save_dropped") if k in (done or {})}, **waited}
                        if self._backend == "hindsight" else {})
                if said.get("facts") == 0 and "queued_save_dropped" not in said:
                    self._ledger_append({"op": "forget", "mode": "id", "id": mid, "rows": 0, "outcome": "noop"})
                    results.append({"id": mid, "outcome": "nothing_changed",
                                    "note": "no live fact to hide: already superseded"})
                    continue
                self._ledger_append({"op": "forget", "mode": "id", "id": mid,
                                     "rows": 1, **said, "outcome": "ok"})
                results.append({"id": mid, "outcome": "forgotten", **self._was(original), **said,
                                **({"note": "no live fact to hide; a save that was still waiting is dropped, and a restore "
                                            "does not bring that back"} if said.get("facts") == 0 else {})})
            except Exception as e:
                why, facts = str(e)[:120], getattr(e, "facts", None) or {}
                lost = "queued save dropped; " if waited or getattr(e, "queued_save_dropped", False) else ""
                if lost:   # that is a change: it is said, and it counts
                    waited = {"queued_save_dropped": True}
                which = {name: facts[k] for name, k in (("facts_hidden", "changed"), ("facts_not_hidden", "unchanged"),
                                                        ("facts_unknown", "unknown")) if facts.get(k)}
                if facts.get("changed"):
                    failure = e
                    total = sum(map(len, facts.values()))
                    why = (f"{lost}only PARTLY forgotten: {len(facts['changed'])} of {total} facts are hidden. Re-issue the same "
                           f"forget to hide the rest, or restore=true with this id to bring back what is hidden: {why}")
                    self._ledger_append({"op": "forget", "mode": "id", "id": mid, "rows": 1, **waited, **which,
                                         "outcome": "partial", "error": why})
                    results.append({"id": mid, "outcome": "partial", "error": why, **waited, **which})
                    continue
                if waited:
                    self._ledger_append({"op": "forget", "mode": "id", "id": mid, "rows": 1, **waited, "outcome": "ok"})
                    why = (f"{lost}whether the stored copy was forgotten is NOT KNOWN, re-issue: {why}" if facts.get("unknown")
                           else f"{lost}the stored copy was NOT forgotten, re-issue: {why}")
                if row := self._gone("forget", "id", mid, e):
                    results.append({**row, "error": why, **waited})
                    continue
                failure = e
                self._ledger_append({"op": "forget", "mode": "id", "id": mid,
                                     "outcome": "fail", "error": why, **which})
                results.append({"id": mid, "outcome": "fail", "error": why, **waited, **which})
        if failure is None or self._backend != "hindsight":
            self._record_success()
        return json.dumps({"tool": "memory_forget", "results": results, **self._failed_ids(results, failure),
                           "forgotten": sum(1 for r in results if r["outcome"] == "forgotten")})

    @staticmethod
    def _restored(done: Any) -> dict:
        """For the reply and the ledger: the facts that the restore of a whole document brought back (``hindsight_curate``)."""
        ids = done.get("facts_restored") if isinstance(done, dict) else None
        return {"facts_restored": ids} if ids else {}

    def _restore(self, client, mid, **change) -> Any:
        """The change itself. One that stops halfway names its facts too: the same call again names only the rest."""
        try:
            return client.update(mid, **change)
        except Exception as e:
            facts = getattr(e, "facts", None) or {}
            if self._curates() and (facts.get("changed") or facts.get("unknown")):
                e.which_facts = {name: facts[k] for name, k in (("facts_restored", "changed"), ("facts_not_restored", "unchanged"),
                                                                ("facts_unknown", "unknown")) if facts.get(k)}
                self._ledger_append({"op": "restore", "mode": "id", "id": mid, "rows": int(bool(facts.get("changed"))), **e.which_facts,
                                     "outcome": "partial" if facts.get("changed") else "fail", "error": str(e)[:120]})
            raise

    def _forget_restore(self, client, mid) -> str:
        if not mid:
            return tool_error("restore needs a memory_id.")
        if (held := self._hold("memory_forget", {"memory_id": mid, "restore": True})) is not None:
            return json.dumps(held)
        m = self._read_before(client, mid)
        if not m:
            return json.dumps({"tool": "memory_forget", "result": "not found, nothing restored", "id": mid})
        meta = dict(m.get("metadata") or {})
        if not self._is_forgotten(m):
            # A correction may have hidden one fact of a document whose other facts are live.
            done = self._restore(client, mid, metadata={"forgotten": False}) if self._backend == "hindsight" else {}
            if not done.get("facts"):
                return json.dumps({"tool": "memory_forget", "result": "not forgotten — no-op", "id": mid})
            named = self._restored(done)
            self._ledger_append({"op": "restore", "mode": "id", "id": mid, "rows": 1, "facts": done["facts"], **named, "outcome": "ok"})
            self._record_success()
            return json.dumps({"tool": "memory_forget", "result": "restored", "id": mid, "facts": done["facts"], **named})
        original = meta.get("original_text")
        if not original:
            # fall back to history()
            try:
                hist = client.history(mid)
                hist = hist if isinstance(hist, list) else self._unwrap_results(hist)
                for h in hist or []:
                    cand = h.get("old_memory") or h.get("memory")
                    if cand and not str(cand).lstrip().startswith(_FORGOTTEN_PREFIX):
                        original = cand
                        break
            except Exception:
                pass
        if not original:
            return tool_error(f"cannot restore {mid}: no original_text in metadata or history.")
        meta.update({"forgotten": False, "restored_at": time.time(), "restored_by": self._agent_id})
        meta.pop("original_text", None)
        named = self._restored(self._restore(client, mid, text=original, metadata=meta))
        self._ledger_append({"op": "restore", "mode": "id", "id": mid, "rows": 1, **named, "outcome": "ok"})
        self._record_success()
        return json.dumps({"tool": "memory_forget", "result": "restored", "id": mid, **named,
                           **self._was(original, "text")})

    # --- delete handler ------------------------------------------------------

    def _drop_unread(self, client, mid: str) -> bool:
        """The store did not say whether it has this memory (an outage). A deliberate save of it that waits here is dropped, as a
        forget does: it would land first when the store is back."""
        if self._backend != "hindsight" or not client.save_waits(mid):
            return False
        from .hindsight_backend import is_interrupted
        if is_interrupted():   # the caller was already told that the call is cancelled
            return False
        entry = {"op": "delete", "mode": "id", "id": mid, "queued_save_dropped": True}
        self._ledger_append({**entry, "outcome": "pending"})
        if dropped := client.drop_waiting_save(mid):
            self._ledger_append({**entry, "rows": 1, "outcome": "ok"})
        return dropped

    def _asks_anyway(self, client, mid: str) -> bool:
        """A memory that is not stored may still be on its way, in this machine's queue or in the store's own; only the delete
        with ``hindsight_curate`` looks into that one."""
        return self._backend == "hindsight" and not str(mid).startswith("fact:") and (self._curates() or client.has_queued(mid))

    def _handle_delete(self, client, args: dict) -> str:
        ids = self._collect_ids(args)
        if ids:
            return self._delete_ids(client, ids, bool(args.get("delete_linked", False)),
                                    force=bool(args.get("force", False)), token=args.get("confirm_token"),
                                    held=args if self._replay_at is not None else None)
        if args.get("filter") is not None:
            return self._bulk("delete", client, args)
        return tool_error("memory_delete needs memory_id, memory_ids, or filter.")

    def _delete_ids(self, client, ids: list, delete_linked: bool, force: bool = False, token=None,
                    held: Optional[dict] = None) -> str:
        """``held``: the arguments of a held delete that is replayed: ``versions`` its ids had when it was confirmed, and
        ``linked_to``, which of them delete_linked had added."""
        confirmed = (held or {}).get("versions") or {}
        # D3: when delete_linked, count the full superseded chain. The mem0 clients do not
        # expose it (and their stores did not delete it); Hindsight's does, with hindsight_curate.
        ids, linked_to, note, about = self._with_linked(client, ids) if delete_linked else (
            ids, (held or {}).get("linked_to") or {}, {}, {})
        used = 0 if self._replay_at is not None else self._velocity_count("delete")  # counted when it was held
        cap = self._destructive_cfg["max_delete_per_hour"]
        if used + len(ids) > cap:
            return tool_error(f"delete velocity exceeded: {used}/{cap} in the last hour; "
                              f"cooldown. (requested {len(ids)} more"
                              + (f", {len(linked_to)} of them linked" if linked_to else "") + ")")
        # by-id batch also honors the soft review cap / hard ceiling
        over = self._cap_check("delete", len(ids), force=force and self._curates(), can_force=self._curates())
        # a replay has the flag only when it was used
        used_force = not over and (self._replay_at is not None and force or self._cap_check("delete", len(ids), force=False))
        forced = {"force": True} if used_force else {}
        versions = {i: a["version"] for i, a in about.items() if a.get("version")}
        # more than the caller named: shown first, as by filter
        if held is None and linked_to and not token and not self._cap_check("delete", len(ids), force=True):
            return json.dumps({
                "tool": "memory_delete", "dry_run": True, "count": len(ids), **note, "note": " ".join(filter(None, (
                    over, note.get("note")))), "preview": [
                    {"id": i, **{k: about[i][k] for k in ("saved", "live") if k in about.get(i, {})},
                     **({"linked_to": linked_to[i]} if i in linked_to else {})} for i in ids],
                "confirm_token": self._mint_token("delete", ids, versions),
                "hint": "IRREVERSIBLE, and nothing is deleted yet. `saved` is when a memory was last stored or restored: a linked "
                        "one that is live is left alone when you confirm; one that is newer than the one you gave may still be true. Re-call "
                        "with the same arguments and confirm_token to delete them, or without delete_linked to delete only the ids you gave."})
        if over:
            return tool_error(over)
        if held is None and linked_to or (token and "linked" in note):   # a chain that has gone since the dry-run is a changed one too
            ok, why = self._consume_token(token, "delete", ids, versions)
            if not ok:
                return tool_error(why)
            confirmed = versions
        if held and confirmed and (changed := client.changed(confirmed)):   # 4xx: the replay sets it aside, asking again is no use
            return tool_error(f"refused (HTTP 409): {len(changed)} of {len(ids)} memories changed since this delete was confirmed. "
                              "Nothing was deleted.")
        # held as what was confirmed: the replay must not look for a chain again, and find another one or stop to show it
        if self._window_open():
            versions = confirmed or self._versions_now(client, ids)
            keep = {"memory_ids": ids, **({"versions": versions} if versions else {}), **({"linked_to": linked_to} if linked_to else {})}
            if (answer := self._hold("memory_delete", {**keep, **forced})) is not None:
                return json.dumps({**note, **answer})
        results, failure, stored = [], None, None
        limits = self._delete_limits(client)
        for mid in ids:
            stored = None   # not known
            try:
                m = self._read_before(client, mid)
                stored, m = bool(m), m or {}
                # confirmed in one version, and that is gone: a save that waits is not what was confirmed
                if not stored and (confirmed.get(mid) or not self._asks_anyway(client, mid)):
                    results.append({"id": mid, "outcome": "not_found"})
                    continue
                original = m.get("memory", "")
                self._ledger_append({"op": "delete", "mode": "id", "id": mid, **self._part_of(m),
                                     **self._was(original), "delete_linked": delete_linked,
                                     **({"linked_to": linked_to[mid]} if mid in linked_to else {}), **forced,
                                     "outcome": "pending"})
                answer = client.delete(mid, delete_linked=delete_linked, **self._terms(mid, confirmed, linked_to), **limits)
                if not stored and not answer:   # nothing of it was anywhere
                    self._ledger_append({"op": "delete", "mode": "id", "id": mid, "rows": 0, "outcome": "not_found"})
                    results.append({"id": mid, "outcome": "not_found"})
                    continue
                said = self._also_done(answer)
                if not stored and answer.get("deleted") != "document":
                    said["note"] = "it was not stored yet: the save that was still waiting is dropped"
                self._ledger_append({"op": "delete", "mode": "id", "id": mid,
                                     "rows": 1, **said, "outcome": "ok"})
                results.append({"id": mid, "outcome": "deleted", **self._was(original), **said,
                                **({"linked_to": linked_to[mid]} if mid in linked_to else {})})
            except Exception as e:
                if row := self._gone("delete", "id", mid, e):
                    results.append(row)
                    continue
                if getattr(e, "kept", False):   # a linked one that is live: the rest of the chain goes on
                    kept = {"id": mid, "linked_to": linked_to[mid], "outcome": "kept_live"}
                    self._ledger_append({"op": "delete", "mode": "id", **kept, "rows": 0})
                    results.append({**kept, "note": str(e)})
                    continue
                failure = e
                # abort-on-first-error for irreversible delete (ladder the rest)
                lost, why = {"queued_save_dropped": True} if getattr(e, "queued_save_dropped", False) else {}, str(e)[:getattr(e, "shown", 120)]
                if lost:   # a change, so it counts against the hourly cap
                    self._ledger_append({"op": "delete", "mode": "id", "id": mid, **lost, "rows": 1, "outcome": "ok"})
                # not for a linked or a confirmed one: the save that waits may not be what was shown
                if stored is None and mid not in linked_to and not confirmed.get(mid) and self._drop_unread(client, mid):
                    lost = {"queued_save_dropped": True}
                    why = f"queued save dropped; a stored copy, if there is one, was NOT deleted, re-issue: {why}"
                self._ledger_append({"op": "delete", "mode": "id", "id": mid, **lost,
                                     "outcome": "fail", "error": why})
                results.append({"id": mid, "outcome": "fail", "error": why, **lost})
                remaining = ids[ids.index(mid) + 1:]
                for r in remaining:
                    results.append({"id": r, "outcome": "skipped"})
                break
        if failure is None or stored is not None or self._backend != "hindsight":   # else the store did not answer
            self._record_success()
        return json.dumps({"tool": "memory_delete",
                           "results": results, **self._failed_ids(results, failure),
                           "deleted": sum(1 for r in results if r["outcome"] == "deleted"),
                           **note, **({"linked_deleted": sum(1 for r in results if r["outcome"] == "deleted"
                                                             and r["id"] in linked_to),
                                      "linked_kept": sum(1 for r in results if r["outcome"] == "kept_live")}
                                     if "linked" in note or linked_to else {}),
                           "irreversible": True})

    @staticmethod
    def _terms(mid: str, confirmed: dict, linked_to: dict) -> dict:
        """What the store checks in the delete itself (only Hindsight with ``hindsight_curate`` gives versions and links)."""
        return {**({"version": confirmed[mid]} if confirmed.get(mid) else {}), **({"linked": True} if mid in linked_to else {})}

    def _versions_now(self, client, ids: list) -> dict:
        """For a delete by id that a window holds, as far as the store answers: its replay takes these memories as they are now.
        None for one that a change held earlier names: that one will have changed it by then."""
        from . import hindsight_hold
        out: dict = {}
        if self._curates():
            earlier = hindsight_hold.held_names()
            try:
                for mid in ids:
                    if mid not in earlier and (now := client.version(mid, timeout=10.0)):
                        out[mid] = now
            except Exception as e:
                logger.warning("mem0: a held delete has no version for %d of its ids: %s", len(ids) - len(out), type(e).__name__)
        return out

    @staticmethod
    def _with_linked(client, ids: list, *, deadline=None) -> tuple:
        """(every id to delete, {linked id: the given id it belongs to}, what the reply says about them, {id: when it
        was saved, whether it is live, its version}). A
        chain is deleted from its oldest end and the given id last: after a failure the rest is still linked,
        so the same call finishes it."""
        lookup = getattr(client, "linked", None)
        options = {"deadline": deadline} if deadline is not None else {}
        chains = [(mid, lookup(mid, **options) if lookup else None) for mid in ids]
        if any(chain is None for _, chain in chains):
            ours = isinstance(client, _DirectRestMem0Client)   # the hosted client's SDK passes the flag on to its server
            return ids, {}, {"note": "delete_linked is not available on this store: only the given ids are deleted"} if ours else {}, {}
        out, linked_to, about = {}, {}, {}
        for mid, chain in chains:
            told = chain.get("about", {})
            about.update(told)
            about[mid] = told.get(mid) or told.get(mid.lower(), {})   # the store writes a fact's id in lower case
            for i in chain["ids"]:
                if i not in ids and i not in out:
                    linked_to[i] = mid
                    out[i] = None
            out[mid] = None
        note = {"linked": len(linked_to)}
        if left := sum(c.get("ambiguous", 0) + c.get("unattributed", 0) for _, c in chains):
            note["note"] = (f"{left} more link(s) could not be attributed to exactly one memory and were left alone. For a "
                            "fact: id, the links of its document_id belong to the whole turn.")
        if others := sum(c.get("other_agents", 0) for _, c in chains):
            note["note"] = " ".join(filter(None, (note.get("note"), f"{others} linked memory(ies) of another agent were left "
                                                                    "alone, and what those replaced too.")))
        if untagged := sum(c.get("untagged", 0) for _, c in chains):
            note["note"] = " ".join(filter(None, (note.get("note"), f"{untagged} linked memory(ies) with no agent tag (untagged) "
                                                                    "were left alone, and what those replaced too.")))
        return list(out), linked_to, note, about

    # --- shared bulk by-filter path (C3 dry-run/token + C8 floor/cap) --------

    def _collect_ids(self, args: dict) -> list:
        ids = []
        if args.get("memory_id"):
            ids.append(args["memory_id"])
        if args.get("memory_ids"):
            ids.extend([i for i in args["memory_ids"] if i])
        # de-dupe, preserve order
        seen, out = set(), []
        for i in ids:
            if i not in seen:
                seen.add(i)
                out.append(i)
        return out

    def _cap_check(self, op: str, count: int, force: bool, can_force: bool = True) -> str:
        """Return an error string if count breaches caps for op, else ''. C8b/C8c. ``can_force``: whether
        ``force`` would lift this one (on a delete by id it does with ``hindsight_curate`` only)."""
        if self._replay_at is not None:  # checked when it was held
            return ""
        if op == "delete":
            soft = self._destructive_cfg["max_bulk"]
            hard = self._destructive_cfg["max_bulk_hard_force"]
            if count > hard:
                return (f"refused: {count} hard-deletes exceeds the absolute ceiling ({hard}); "
                        "force cannot breach it. Split into smaller ops or use memory_forget.")
            if count > soft and not force and not can_force:
                return (f"{count} hard-deletes exceeds the soft review cap ({soft}), and force does not lift it for a delete by id "
                        f"here. Split into calls of at most {soft} ids, or prefer memory_forget (reversible).")
            if count > soft and not force:
                return (f"{count} hard-deletes exceeds the soft review cap ({soft}). "
                        "Re-run with force=true to proceed (still ≤ {} ceiling), or prefer "
                        "memory_forget (reversible).".format(hard))
        else:  # forget
            soft = self._destructive_cfg["max_bulk_forget"]
            hard = self._destructive_cfg["max_bulk_forget_force"]
            if count > hard:
                return f"refused: {count} forgets exceeds the ceiling ({hard})."
            if count > soft and not force:
                return (f"{count} forgets exceeds the soft review cap ({soft}). "
                        "Re-run with force=true to proceed.")
        return ""

    def _bulk(self, op: str, client, args: dict, *, atomic_until=None) -> str:
        token = args.get("confirm_token")
        force = bool(args.get("force", False))
        try:
            matches, count, total = self._match(client, args.get("filter", ""))
        except self.FilterRefused as e:
            return tool_error(str(e))
        except self.ScopeTruncated as e:
            msg = (f"refused: the in-scope store read was truncated at {e.rows} rows, so a "
                   "by-filter match and the mass-guard total would be wrong. Find the "
                   f"memory with memory_search and call memory_{op} with its memory_id.")
            if op == "delete":
                msg += (" memory_search hides forgotten memories: take an already-forgotten "
                        "memory's id from the forget ledger (mem0-destructive-ledger.jsonl) "
                        "or an operator lookup, then call memory_delete with that memory_id.")
            return tool_error(msg)
        ids = [self._mem_id(m) for m in matches if self._mem_id(m)]

        # C8a catastrophe floor — refuse with NO token, for BOTH verbs.
        is_mass, why = self._mass_check(count, total)
        if is_mass:
            return tool_error(why)
        if count > len(ids):  # a raised absolute_mass_floor lets more through than the store names at once
            return tool_error(f"refused: {count} memories match and the store names {len(ids)} at a time. "
                              "Use a narrower filter.")

        if not token and not ids:
            return json.dumps({"tool": f"memory_{op}", "dry_run": True, "count": 0,
                               "total_in_scope": total,
                               "result": "No memory matched the filter; nothing to do."})

        # Dry-run: no token supplied → preview + mint token, delete nothing.
        # Where the store gave no version, a row's text is it: the token keeps a hash only.
        versions = {self._mem_id(m): m.get("version") or m.get("memory", "") for m in matches}
        scope = op
        if atomic_until is not None:
            if (type(count) is not int or type(total) is not int or not 0 <= count <= total
                    or count != len(ids) or len(versions) != count
                    or not all(isinstance(i, str) and i.startswith("fact:") and isinstance(v, str) and v
                               for i, v in versions.items())):
                return tool_error("not applied: incomplete filter selection")
            scope = json.dumps([client._target, self._agent_id, "filter", op])
        if not token:
            cap_note = self._cap_check(op, len(ids), force=False)
            preview = [{"id": self._mem_id(m), **self._was(m.get("memory", ""), "memory")}
                       for m in matches[:25]]
            minted = self._mint_token(scope, ids, versions) if ids else None
            resp = {
                "tool": f"memory_{op}", "dry_run": True, "count": len(ids),
                "total_in_scope": total, "preview": preview, "confirm_token": minted,
                "note": cap_note,
            }
            if op == "delete":
                resp["hint"] = ("IRREVERSIBLE. For bulk cleanup of 'no longer true' memories, "
                                "prefer memory_forget (reversible). Re-call with confirm_token to execute.")
            else:
                resp["hint"] = "Re-call with confirm_token to execute the forget."
            return json.dumps(resp)

        # Execute path: validate token (exist+unexpired+unconsumed+set-hash).
        ok, reason = self._consume_token(token, scope, ids, versions)
        if not ok:
            return tool_error(reason)
        # Re-check mass + cap at execute time (defence in depth).
        is_mass, why = self._mass_check(count, total)
        if is_mass:
            return tool_error(why)
        cap_err = self._cap_check(op, len(ids), force=force)
        if cap_err:
            return tool_error(cap_err)
        # velocity
        used = self._velocity_count(op, strict=True) if atomic_until is not None else self._velocity_count(op)
        vcap = self._destructive_cfg["max_delete_per_hour" if op == "delete" else "max_forget_per_hour"]
        if used + len(ids) > vcap:
            return tool_error(f"{op} velocity exceeded: {used}/{vcap} in the last hour; cooldown.")

        forced = {"force": True} if self._cap_check(op, len(ids), force=False) else {}   # it was needed
        shown = {self._mem_id(m): m["version"] for m in matches if m.get("version")}
        if atomic_until is not None:
            from . import atomic_batch
            return json.dumps(atomic_batch.run(self, client, f"memory_{op}", args, ids, shown, atomic_until,
                                               forced=bool(forced)))
        if op == "forget":
            return self._forget_ids(client, ids, args.get("reason", "bulk forget"), forced, shown)
        return self._delete_ids_bulk(client, ids, shown, forced)

    def _delete_ids_bulk(self, client, ids: list, versions: dict, forced: dict) -> str:
        """Bulk hard-delete after token+cap+floor already validated.
        Caps already enforced by caller; here we just laddered-execute.
        ``versions``: as the store named them, {} when it did not; ``forced``: for the ledger."""
        if (held := self._hold("memory_delete", {"memory_ids": ids, **({"versions": versions} if versions else {}), **forced})) is not None:
            return json.dumps(held)
        results, failure = [], None
        limits = self._delete_limits(client)
        for mid in ids:
            try:
                m = self._read_before(client, mid)
                if not m:
                    results.append({"id": mid, "outcome": "not_found"})
                    continue
                original = m.get("memory", "")
                self._ledger_append({"op": "delete", "mode": "filter", "id": mid, **self._part_of(m),
                                     **self._was(original), **forced, "outcome": "pending"})
                said = self._also_done(client.delete(mid, **self._terms(mid, versions, {}), **limits))
                self._ledger_append({"op": "delete", "mode": "filter", "id": mid,
                                     "rows": 1, **said, "outcome": "ok"})
                results.append({"id": mid, "outcome": "deleted", **self._was(original), **said})
            except Exception as e:
                if row := self._gone("delete", "filter", mid, e):
                    results.append(row)
                    continue
                failure = e
                lost = {"queued_save_dropped": True} if getattr(e, "queued_save_dropped", False) else {}
                self._ledger_append({"op": "delete", "mode": "filter", "id": mid, **lost,
                                     "outcome": "fail", "error": str(e)[:getattr(e, "shown", 120)]})
                results.append({"id": mid, "outcome": "fail", "error": str(e)[:getattr(e, "shown", 120)], **lost})
                for r in ids[ids.index(mid) + 1:]:
                    results.append({"id": r, "outcome": "skipped"})
                break
        self._record_success()
        return json.dumps({"tool": "memory_delete", "mode": "filter", "results": results, **self._failed_ids(results, failure),
                           "deleted": sum(1 for r in results if r["outcome"] == "deleted"),
                           "irreversible": True})

    def shutdown(self) -> None:
        capture_pipeline = getattr(self, "_capture_pipeline", None)
        if capture_pipeline is not None:
            try:
                capture_pipeline.stop()
            except Exception as e:
                logger.debug("Mem0 capture pipeline failed during shutdown: %s", e)
        future = self._prefetch_future
        if future and not future.done():
            try:
                future.result(timeout=5.0)
            except FutureTimeoutError:
                pass
            except Exception as e:
                logger.debug("Mem0 background worker failed during shutdown: %s", e)
        if self._prefetch_executor is not None:
            self._prefetch_executor.shutdown(wait=False, cancel_futures=True)
        self._prefetch_executor = None
        if self._temporal_executor is not None:
            self._temporal_executor.shutdown(wait=False, cancel_futures=True)
        self._temporal_executor = None
        self._prefetch_future = None
        self._prefetch_thread = None
        with self._client_lock:
            self._client = None


def register(ctx) -> None:
    """Register Mem0 as a memory provider plugin."""
    ctx.register_memory_provider(Mem0MemoryProvider())
