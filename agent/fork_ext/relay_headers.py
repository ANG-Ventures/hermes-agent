"""Relay-pool routing headers for fork-owned Claude API proxy lanes."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

from agent.duet_receipt import PROVIDER as DUET_PROVIDER   # one spelling of the claude-duet lane (t_71ff9a79)
from agent.duet_receipt import is_duet_provider, note_shim
from agent.lane_facts import WITHOUT_A_TABLE, ever_pools, lane_of, pool_words, pools
from agent.relay_lanes import SEAT_PIN_RE, _LANE_RE
from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

# t_7a8dead1: CLIProxyAPI answers a model call with ``X-Cpa-Trace-Id: <UTC time>-<login index>-<request id>``;
# the request id (a UUID) is the primary key of the proxy's own usage row (``external_calls.request_id``).
CPA_TRACE_HEADER = "x-cpa-trace-id"
_CPA_TRACE_RE = re.compile(r"[0-9]{14}-[^-\s,]+-([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})")


def cpa_trace_fields(headers) -> dict:
    """The two ledger fields of one call's kept headers: the raw ``X-Cpa-Trace-Id`` and the request id in
    it. Both None without the header; a value of another shape keeps the raw and has no request id."""
    raw = (headers or {}).get(CPA_TRACE_HEADER) or None
    match = _CPA_TRACE_RE.fullmatch(raw) if raw else None
    return {"cpa_trace_id": raw, "cpa_request_id": match.group(1) if match else None}


# The response headers one call's Blackbox row is attributed from; nothing else is kept.
POOL_HEADER_NAMES = (
    "x-pool-served-by",
    "x-pool-route-id",
    "x-pool-unreachable",
    # claude-pool #193: "gave_up" = the relay already retried an empty-content
    # 200 on the same seat AND one other seat (t_9d411670).
    "x-pool-empty-content-retried",
    # t_6eddafcd: the seats the relay's empty-content ladder tried, in order.
    "x-pool-empty-content-attempts",
    # t_9783560a: the ladder rung of each attempt (none / drop_fgts /
    # drop_fgts+rotate), same order as the attempts header. Optional.
    "x-pool-empty-content-perturbations",
    # t_c706fd1e / t_a782a840: upstream request id of each billed empty
    # attempt; feeds fallback_events.request_ids. Optional.
    "x-pool-empty-content-request-ids",
    # t_eaf51086: the conversation's seat binding, sent back as x-hermes-seat-hint (seat_hint.py).
    "x-pool-binding",
    CPA_TRACE_HEADER,
)


def _pool_lane(agent, aux_task=None) -> str:
    """Classify a pool request into the interactive vs background lane (Phase 2,
    spec 2026-07-05 claude-relay-lanes). The relay reserves headroom / de-prioritizes
    background under contention so a burst of background work can't degrade a live
    interactive turn.

      * A top-level (non-delegated, non-cron/headless) main turn → ``interactive``.
      * A subagent (``_delegate_depth > 0``) or a cron/headless run → ``background``.
      * Auxiliary calls (``aux_task`` set): CRITICAL aux (compaction/title/vision on a
        live top-level turn's critical path — the user turn blocks on it) → ``interactive``
        (B1: never damp the compaction a live turn is waiting on); OFF-PATH aux (for a
        subagent/cron principal) → ``background``.
    """
    delegated = int(getattr(agent, "_delegate_depth", 0) or 0) > 0
    noninteractive = _is_noninteractive_principal(agent)
    if aux_task is not None:
        # critical aux (on a live top-level turn's path) stays interactive (B1);
        # off-path aux (subagent/cron/headless principal) is background.
        return "background" if (delegated or noninteractive) else "interactive"
    if delegated or noninteractive:
        return "background"
    return "interactive"


# The messaging platforms that represent a LIVE, human-facing conversation whose turn a
# person is actively waiting on. A request whose source is NOT one of these (cron,
# headless CLI, systemd/docker service, background job) is non-interactive → background.
# This mirrors the codebase idiom `agent.platform or HERMES_SESSION_SOURCE (default cli)`
# used by background_review / conversation_compression, rather than matching the single
# literal "cron" (which false-negatived every headless run to interactive — Greptile #206).
_INTERACTIVE_PLATFORMS = frozenset({
    "discord", "telegram", "slack", "whatsapp", "imessage", "signal", "sms",
    "messenger", "instagram", "matrix", "teams", "line", "wechat", "webhook",
    "tui", "desktop", "web", "api",
    # t_b86e96e1 (Prism P1 31f697d6d5a3): gateway adapters a person chats through that were
    # missing, so their live turns read `background`. Keys as gateway.config.Platform and
    # the bundled plugins/platforms/ name them.
    "api_server", "homeassistant", "mattermost", "whatsapp_cloud", "bluebubbles", "feishu",
    "dingtalk", "wecom", "wecom_callback", "weixin", "qqbot", "yuanbao", "relay",
    "google_chat", "irc", "simplex", "buzz", "photon", "raft", "ntfy",
})

# Sources no person waits on, kept explicit so every gateway platform key is in one of the
# two sets (tests/agent/test_pool_affinity_header.py walks the registry). The lane
# verdict does not read this set: anything outside _INTERACTIVE_PLATFORMS is background.
# "cli" (and gateway Platform.LOCAL, which the turn runner passes as "cli") serves both an
# interactive CLI and headless runs under one key; it stays background as on main.
_NONINTERACTIVE_PLATFORMS = frozenset({
    "cli", "local", "cron", "kanban", "subagent", "background_review", "curator", "gateway",
    "tool", "email", "msgraph_webhook", "a2a",
})


def _is_noninteractive_principal(agent) -> bool:
    """True when the request's PRINCIPAL is not a live human-facing conversation — a
    cron/scheduled run, a headless CLI/service run, or anything whose source isn't a
    known interactive messaging surface. Resolved the same way the rest of the codebase
    resolves the session source: ``agent.platform`` first, else ``HERMES_SESSION_SOURCE``
    (default ``cli`` → non-interactive). Empty/unknown → treat as non-interactive
    (background) so scheduled/headless bursts can NOT claim interactive headroom."""
    src = (getattr(agent, "platform", "") or "").strip().lower()
    if not src:
        src = (os.environ.get("HERMES_SESSION_SOURCE", "") or "").strip().lower()
    if not src:
        return True   # no signal at all → non-interactive (safe: don't grant headroom)
    return src not in _INTERACTIVE_PLATFORMS


def _pool_lane_src(agent, aux_task=None) -> str:
    """Compact classifier-inputs header (x-hermes-lane-src) so the relay logs the raw
    signals (platform, delegate_depth, aux_task) alongside the lane verdict — the lane
    must be validatable against its inputs, not against itself. Routing-only, stripped
    upstream (never egresses)."""
    platform = (getattr(agent, "platform", "") or "").strip().lower()
    # reflect the SAME source the classifier used (platform, else HERMES_SESSION_SOURCE)
    # so the logged inputs actually explain the lane verdict, not a partial view.
    if not platform:
        platform = (os.environ.get("HERMES_SESSION_SOURCE", "") or "").strip().lower() or "-"
    dd = int(getattr(agent, "_delegate_depth", 0) or 0)
    task = aux_task if aux_task is not None else "-"
    return f"platform={platform};delegate_depth={dd};aux_task={task}"


# Which headers a lane gets is its pool's row in hermes-home's lane-names.json (ontology A1 L4), read through
# agent.lane_facts: session_affinity = x-hermes-session, lane_header = x-hermes-lane + x-hermes-lane-src,
# error_class_v2 = x-hermes-accepts. A pool is decided by its own row, whoever shares its relay (claude-bpr
# shares :18811 with claude-btpr and has no lane_header: its lane is the opt-in stamp_bridge_lane). Every other
# name is decided by the relay ORIGIN its request goes to: a pin's record repeats its pool's words, but says
# nothing about where the pin dials. An edited row counts from the next request; the other facts of a lane that
# is already minted (family, face, host, seat, billing) from the next gateway restart.
def _row_lists(provider, capability) -> Optional[bool]:
    """Whether the row of the pool ``provider`` lists ``capability``; None when the name has no row."""
    words = pool_words(provider)
    return None if words is None else capability in words


# t_f2d7a918 (Ace 2026-12-07: alr and alx send the same): a pinned face of those relays
# (claude-alx-N, claude-alxf-N, any future face) dials the SAME relay origin as its pooled
# face, with ``x-hermes-pin-sub`` (hermes-home _pin_factory l_relay_face), and since
# t_7aee352b so does a box pin (claude-apx-N, claude-bpx-N). Membership is therefore the
# request's relay origin, read from the registry entries of the pools whose row lists the
# word; a pin that dials its own box never shares one.
_AFFINITY_ORIGIN_TTL_S = 60.0
# By profile home too: each home's registry gives its lanes their own addresses.
_origins_cache: "dict[tuple[str, frozenset], tuple[float, frozenset[str]]]" = {}

# t_ffb9bf3e (owner: forks on every Claude lane; probe t_e28fcebd; rulings 2026-12-09 18:33): two lanes
# off the affinity relays whose fork reads the parent's cache. claude-apx-N is a direct seat proxy: ONE
# seat, the box, which sends no x-pool-served-by, so the seat is the lane name. claude-elr is the credit
# relay: it names its key ``credit:<persona>``, and a fork child dials the relay's own pinned face for
# that key (``/pin/<persona>/anthropic``, a HARD pin: the relay serves that key or answers 503).
_CREDIT_LANE = "claude-elr"
_CREDIT_SEAT_RE = re.compile(r"^credit:(local|sub-vps-[1-9][0-9]*)$")
_CREDIT_FACE_PATH = "/face/claude-elr/anthropic"
_CREDIT_PIN_PATH_RE = re.compile(r"^(.*)/pin/(local|sub-vps-[1-9][0-9]*)/anthropic$")


class _Shape(NamedTuple):
    """What a lane is, for the rules that follow its shape and not its pool."""
    family: str
    mode: Optional[str]
    host: str
    harness: str
    face: str
    seat: Optional[str]   # None for a pool, and for a spelling that names no seat (claude-apx-07)


def _shape_of(provider) -> Optional[_Shape]:
    """The shape in the lane record, else (no lane table, or ``claude-apx-07``) as the name spells it."""
    facts = lane_of(provider)
    if facts:
        return _Shape(facts.family, facts.mode, facts.host, facts.harness, facts.face, facts.seat)
    m = _LANE_RE.fullmatch(str(provider or "").strip().lower())
    if m is None or (m[4] == "x") != (m[6] is not None):
        return None
    seat = None if m[6] is None or m[6] != str(int(m[6])) else "local" if m[6] == "0" else f"sub-vps-{m[6]}"
    return _Shape(m[1], {"t": "tui"}.get(m[2], m[2]) or None, {"p": "box", "l": "local"}[m[3]],
                  "full" if m[5] == "f" else "slim", "pin" if m[4] == "x" else "pool", seat)


def _plain_box_face(provider, families="ab") -> str:
    """``"pool"`` / ``"pin"`` for a box lane of ``families`` in its default mode and harness (claude-apr,
    claude-bpx-7), else ``""``."""
    s = _shape_of(provider)
    return s.face if s and s.family in families and (s.mode, s.host, s.harness) == (None, "box", "slim") else ""


def names_its_seat(provider) -> bool:
    """A pin whose name alone says which subscription serves it. Not family c (the CLI front names no sub by its
    N), and not a credit pin (a key, not a seat)."""
    facts = lane_of(provider)
    if facts:
        return bool(facts.seat) and facts.billing == "subscription" and facts.family != "c"
    return bool(SEAT_PIN_RE.fullmatch(str(provider or "").strip().lower()))


def fork_seat_lane(provider) -> str:
    """``"apx"`` / ``"elr"`` / ``"btpx"`` for a lane whose fork reads the parent's cache off the affinity relays, else ``""``.

    t_5dc686ba: claude-btpx-N dials box N's bridge direct (one seat, the box; fork by the per-child key), and
    claude-alx-N is the apx rule only while it dials claude-apx-N's own origin."""
    p = str(provider or "").strip().lower()
    if p == _CREDIT_LANE:
        return "elr"
    s = _shape_of(p)
    if not s or not s.seat or s.harness != "slim":
        return ""
    if (s.family, s.mode, s.host) == ("a", None, "local"):
        own = _relay_origins_of(frozenset({p}))
        n = "0" if s.seat == "local" else s.seat.removeprefix("sub-vps-")
        return "apx" if own and own == _relay_origins_of(frozenset({f"claude-apx-{n}"})) else ""
    return {("a", None, "box"): "apx", ("b", "tui", "box"): "btpx"}.get((s.family, s.mode, s.host), "")


def fork_lane_seat_ok(provider, seat) -> bool:
    """A seat a fork may name on ``provider``'s lane: a pool sub key, or ``credit:<persona>`` on claude-elr."""
    from agent.chat_completion_helpers import _POOL_SUB_KEY_RE

    if fork_seat_lane(provider) == "elr":
        return isinstance(seat, str) and bool(_CREDIT_SEAT_RE.fullmatch(seat))
    return isinstance(seat, str) and bool(_POOL_SUB_KEY_RE.fullmatch(seat))


def credit_pin_url(base_url, seat):
    """The credit relay's pinned face for ``seat`` on the relay ``base_url`` dials, or None."""
    m = _CREDIT_SEAT_RE.fullmatch(seat) if isinstance(seat, str) else None
    parts = urlsplit(base_url) if isinstance(base_url, str) else None
    if not m or not parts or not parts.path.rstrip("/").endswith(_CREDIT_FACE_PATH):
        return None
    head = parts.path.rstrip("/")[: -len(_CREDIT_FACE_PATH)]
    return parts._replace(path=f"{head}/pin/{m.group(1)}/anthropic").geturl()


def credit_face_url(base_url):
    """``base_url`` with a credit pin path read back as the pooled face (the cache does not key on the path)."""
    parts = urlsplit(base_url) if isinstance(base_url, str) else None
    m = _CREDIT_PIN_PATH_RE.fullmatch(parts.path.rstrip("/")) if parts else None
    return parts._replace(path=m.group(1) + _CREDIT_FACE_PATH).geturl() if m else base_url


def _provider_base_url(name):
    """Where the lane ``name`` dials: its registry entry, else the entry config.yaml gives that name (a client that
    names its lanes by address registers none: t_fd2e93eb)."""
    from hermes_cli.auth import PROVIDER_REGISTRY

    cfg = PROVIDER_REGISTRY.get(name)
    if cfg is not None:
        return getattr(cfg, "inference_base_url", None)
    from agent.fork_ext.lane_settings import entry_origin
    return entry_origin(name)


def reset_affinity_relay_origins() -> None:
    """Forget the memoized registry origins. Never the admitted lane addresses: see ``_loopback_lane_origins``."""
    _origins_cache.clear()


def _relay_origins_of(names: frozenset) -> frozenset:
    """Origins (scheme://host:port) of the relays the pooled ``names`` dial."""
    import time

    now, key = time.monotonic(), (hermes_home_key(), names)
    cached = _origins_cache.get(key)
    if cached is not None and now - cached[0] < _AFFINITY_ORIGIN_TTL_S:
        return cached[1]
    origins = set()
    for name in sorted(names):
        try:
            url = _provider_base_url(name)
        except Exception:
            url = None
        origin = _relay_origin(url) if isinstance(url, str) and url.strip() else ""
        if origin:
            origins.add(origin)
    out = frozenset(origins)
    _origins_cache[key] = (now, out)
    return out


def _affinity_relay_origins() -> frozenset:
    """Origins (scheme://host:port) of the relays the pooled affinity lanes dial."""
    return _relay_origins_of(pools("session_affinity"))


def _active_origin(agent) -> str:
    """The ACTIVE transport's relay origin: a switch/fallback to an OpenAI-wire route
    replaces base_url + api_mode but leaves the old _anthropic_base_url behind."""
    url = getattr(agent, "base_url", None)
    if getattr(agent, "api_mode", None) == "anthropic_messages":
        url = getattr(agent, "_anthropic_base_url", None) or url
    if not isinstance(url, str) or not url.strip():
        return ""
    return _relay_origin(url)


def _on_affinity_relay(agent) -> bool:
    """True when the request goes to a relay a pooled affinity lane uses (pooled or pinned)."""
    listed = _row_lists(_provider_of(agent), "session_affinity")
    if listed is not None:
        return listed
    origin = _active_origin(agent)
    return bool(origin) and origin in _affinity_relay_origins()


# t_b86e96e1 (Ace 2026-12-08: dlr and dlx send the lane headers too): the dlr relay
# (claude-dtlr / claude-dtlrs / claude-dtlrf, pinned claude-dtlx-N, :18816) and the bpr
# relay's tui face (claude-btpr / claude-bpr-tui, :18811) get x-hermes-lane and
# x-hermes-lane-src by the same relay-origin rule, but NOT x-hermes-session: they speak
# the OpenAI wire, where the session is the body ``user`` key (hermes-sess:<sid>) the
# bridge keys its CLI session on (the relay takes the header over ``user`` when both
# are present). In the table: pools that list lane_header without session_affinity.
def _lane_only_pools() -> frozenset:
    return pools("lane_header") - pools("session_affinity")


def _on_lane_relay(agent) -> bool:
    """True when the request goes to the dlr relay or the bpr tui face (pooled or pinned).
    Origin only, also for the pooled names (Prism P2 bd70d4665718): claude-btpr pointed at
    another base URL gets nothing. The a-family keeps its name fast path as on main."""
    if _row_lists(_provider_of(agent), "lane_header") is False:
        return False
    origin = _active_origin(agent)
    return bool(origin) and origin in _relay_origins_of(_lane_only_pools())


def takes_fork_pin(provider) -> bool:
    """A pool whose relay honours a fork's one-shot ``x-hermes-pin-sub``. Pools only, never the origin rule
    (t_f2d7a918): a pinned face carries its own standing pin, which a fork's must not override."""
    return bool((pool_words(provider) or frozenset()) & {"session_affinity", "lane_header"})


# error_class_v2 = the pool relay speaks the error-class-v2 contract (fallback spec 2026-09-25
# D2 / Phase 1b). A dlr 504 attempt timeout keeps its status under v2 (only a conn-class 429
# becomes 503), so it still classifies pool_stalled -> fallback before the stated class is read.
POOL_ACCEPTS_HEADER = "x-hermes-accepts"
POOL_ACCEPTS_VALUE = "error-class-v2"

# t_8d6b8e30: a claude-pool face with `stream_after_commit` on streams after the
# commit point and stamps `x-relay-streaming: 1` on every response. The notice that
# needs it fires before the current attempt's head exists (the relay sends its head
# at commit), so the last value seen per relay origin (scheme://host:port; one relay
# process per port) answers. Unknown origin = today's assumption (buffering).
RELAY_STREAMING_HEADER = "x-relay-streaming"
_RELAY_STREAMING: dict[str, bool] = {}


def _relay_origin(url) -> str:
    try:
        u = urlsplit(str(url))
        host = (u.hostname or "").lower()
        host = host[:-1] if host.endswith(".") else host   # root dot: same host (t_c503c92a)
        host = "127.0.0.1" if host in ("localhost", "::1") else host
        if host.startswith("::ffff:"):   # ::ffff:127.0.0.1 is 127.0.0.1
            host = str(ipaddress.IPv6Address(host).ipv4_mapped or host)
        port = u.port or (443 if u.scheme == "https" else 80)
        return f"{u.scheme}://{host}:{port}" if host else ""
    except Exception:
        return ""


def note_relay_streaming(response) -> None:
    """Record whether the relay that sent ``response`` (an httpx response carrying
    ``x-pool-*`` headers) streams. Only relay responses count."""
    headers = getattr(response, "headers", None)
    request = getattr(response, "request", None)
    if headers is None or request is None:
        return
    try:
        if (headers.get("x-pool-route-id") is None and headers.get("x-pool-served-by") is None
                and headers.get(RELAY_STREAMING_HEADER) is None):
            return
        origin = _relay_origin(request.url)
        if origin:
            _RELAY_STREAMING[origin] = headers.get(RELAY_STREAMING_HEADER) == "1"
    except Exception:
        return


def relay_streams(base_url) -> bool:
    """True when the relay at ``base_url`` last said it streams."""
    return _RELAY_STREAMING.get(_relay_origin(base_url), False)


def reset_relay_streaming() -> None:
    _RELAY_STREAMING.clear()


# t_9a635fbd: the relay's in-flight stage for this session (claude-pool
# GET /inflight?call=<key>, loopback only). Read by the wall-budget notice so it
# can say WHICH hop is slow (2026-10-28: our uplink, not the provider). Best
# effort: any failure, a non-loopback relay, or a 404 is None.
RELAY_STAGE_TIMEOUT_S = 0.3
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_literal(host) -> bool:
    """``host`` is this machine by its spelling alone, never by a DNS lookup: ``localhost``, 127.0.0.0/8,
    ``::1``, or an IPv4-mapped 127.0.0.0/8. A root dot makes it a NAME: ``localhost.`` skips /etc/hosts, so a DNS
    server would choose the host (glibc), and so would ``127.0.0.1.``."""
    host = str(host or "").lower()
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return (mapped or ip).is_loopback   # Python 3.11: a mapped address is not "loopback" itself


def fetch_relay_stage(base_url, key, *, timeout: float = RELAY_STAGE_TIMEOUT_S,
                      opener=None):
    """``{stage, seat, since_ms, ...}`` for ``key`` on the relay at ``base_url``, else None."""
    if not key or not isinstance(key, str):
        return None
    try:
        import json
        import urllib.parse
        import urllib.request
        u = urlsplit(str(base_url))
        if not _is_loopback_literal(u.hostname) or u.scheme not in ("http", "https"):
            return None
        url = urllib.parse.urlunsplit((u.scheme, u.netloc, "/inflight",
                                       urllib.parse.urlencode({"call": key}), ""))
        from agent.fork_ext.loopback_transport import loopback_opener
        with (opener or loopback_opener().open)(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("stage"), str) else None
    except Exception:
        return None


def on_pool_capability_relay(agent) -> bool:
    """True when the request goes to one of the error-class-v2 pool relays, pooled or pinned.

    t_b1dc9d01: a pinned face (claude-alx-N, claude-dtlx-N) dials the SAME relay origin as its
    pooled face (t_f2d7a918), so it gets the same contract. By name it never did: 12-16 14:41
    claude-alx-26 got a 5h 429 with no x-relay-quota-window, the banner said "account rate
    limit" and the harness slept 600 s of a 4698 s Retry-After. A pin on its own box has its
    own origin and stays out."""
    listed = _row_lists(getattr(agent, "provider", ""), "error_class_v2")
    if listed is not None:
        return listed
    origin = _active_origin(agent)
    return bool(origin) and origin in _relay_origins_of(pools("error_class_v2"))


def pool_capability_lane(provider, base_url=None) -> bool:
    """:func:`on_pool_capability_relay` for a lane NAME with no agent (a ledger row): by name,
    or by the relay origin ``base_url`` (the resolved endpoint, when the caller knows it) dials,
    else the one the registry entry dials (t_4e567af3)."""
    listed = _row_lists(provider, "error_class_v2")
    return _dials(provider, base_url, pools("error_class_v2")) if listed is None else listed


def _dials(provider, base_url, names) -> bool:
    """``base_url``, else the registry entry of ``provider``, dials a relay of the pools ``names``."""
    p = str(provider or "").strip().lower()
    resolved = _relay_origin(base_url) if base_url else ""
    own = frozenset({resolved}) if resolved else _relay_origins_of(frozenset({p})) if p else frozenset()
    return bool(own & _relay_origins_of(names))


def pooled_capability_face(provider) -> bool:
    """By NAME only: a pooled face of an error-class-v2 relay. For checks that reason about the
    POOL's seats (capacity, allowance): a pinned face serves one seat, possibly one the pool
    has disabled, so the pool's answer does not speak for it (t_4e567af3). Everything that is
    about the relay the call dials uses :func:`on_pool_capability_relay` instead."""
    return _row_lists(provider, "error_class_v2") is True


def _pool_capability_headers(agent) -> dict:
    """Per-request capability negotiation for the claude pool relays.

    ``x-hermes-accepts: error-class-v2`` tells a relay running with
    ``error_class_v2=true`` that THIS client handles the v2 error contract:
    ``x-relay-error-class`` / ``relay_error_class`` and a connect failure sent
    as ``503 + conn`` (retried in place, never an immediate fallback). A relay
    without the flag, and every other client, keeps today's bytes. Pool-scoped
    (:func:`on_pool_capability_relay`): never sent to a direct pin
    (claude-bpx-N / claude-apx-N) or any third party; the relay reads it as
    routing-only and never forwards it upstream.
    """
    if not on_pool_capability_relay(agent):
        return {}
    return {POOL_ACCEPTS_HEADER: POOL_ACCEPTS_VALUE}


def merge_pool_capability_headers(agent, api_kwargs):
    """Merge :func:`_pool_capability_headers` into ``api_kwargs['extra_headers']``
    (non-destructive; returns the same dict). Non-dict input is returned as is."""
    cap = _pool_capability_headers(agent)
    if cap and isinstance(api_kwargs, dict):
        eh = dict(api_kwargs.get("extra_headers") or {})
        eh.update(cap)
        api_kwargs["extra_headers"] = eh
    return api_kwargs


# Per-request correlation id (cachehop t_26d3993c). The harness stamps a fresh
# ``x-hermes-call-id: <profile>:<16 hex>`` on every HTTP attempt to a claude-bpx
# bridge lane and records the same value on that attempt's ``turn_api_calls``
# row, so the attributor joins a ledger row to the bridge journal by id
# instead of by timestamp. A bridge lane is a profile with ``owns_transcript`` (for this model);
# the lane's shape (claude-bpr, claude-bpx-N) holds where no profile is registered. The bridge hands the prompt to a
# spawned CLI, so request headers never egress; direct vendors never get it.
#
# The self-hosted GLM serve's admission gate (``spark-glm53``, a named
# ``providers:`` entry, so the runtime provider may read ``custom:spark-glm53``)
# gets the call id too, plus ``x-hermes-session``: the gate takes its admission
# session from that header and joins its usage row to ``turn_api_calls`` by the
# call id (GLM serve spec C3). Both end at our own gate on the LAN.
#
# Any other custom endpoint gets the call id alone, when its ``providers:`` entry
# sets ``send_call_id: true`` (the DeepSeek gate, ``spark-ds41f``; t_50907f82).
CALL_ID_HEADER = "x-hermes-call-id"
SESSION_HEADER = "x-hermes-session"
_SESSION_PROVIDER_RE = re.compile(r"^(?:custom:)?spark-glm53$")
_SESSION_BAD = re.compile(r"[^A-Za-z0-9_.:-]")
CALL_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}:[0-9a-f]{16}$")


def _session_value(agent):
    sid = getattr(agent, "session_id", None)
    if not isinstance(sid, str):
        return None
    return _SESSION_BAD.sub("_", sid.strip()[:64]) or None


def _lane_of(agent) -> str:
    """The lane a request goes to: ``agent.provider``, except that a named ``providers:``
    entry resolves to provider ``custom`` and keeps its name in ``requested_provider``."""
    provider = getattr(agent, "provider", "")
    provider = provider.strip().lower() if isinstance(provider, str) else ""
    if provider == "custom":
        requested = getattr(agent, "requested_provider", "")
        if isinstance(requested, str) and requested.strip():
            return requested.strip().lower()
    return provider


def _call_id_profile() -> str:
    try:
        from hermes_cli.profiles import get_active_profile_name
        name = str(get_active_profile_name() or "")
    except Exception:
        name = ""
    name = re.sub(r"[^a-z0-9_-]", "-", name.strip().lower())[:32].strip("-")
    return name or "default"


def _entry_wants_call_id(agent) -> bool:
    try:
        from hermes_cli.config_providers import custom_provider_wants_call_id
        return custom_provider_wants_call_id(str(getattr(agent, "base_url", "") or ""))
    except Exception:  # health: allow BLE001 -- a correlation id never stops a request
        logger.debug("send_call_id lookup failed; no call id sent", exc_info=True)
        return False


def stamp_call_id(agent, api_kwargs):
    """Stamp a FRESH call id into ``api_kwargs['extra_headers']`` for bridge lanes
    and custom endpoints that ask for it.

    Call once per HTTP attempt, before the request is sent; the ledger row for
    that attempt reads it back with :func:`call_id_of`. Returns the id, or None
    when the provider is out of scope (header removed so a reused kwargs dict
    never carries a stale id to another lane)."""
    if not isinstance(api_kwargs, dict):
        return None
    provider = _lane_of(agent)
    try:
        eh = dict(api_kwargs.get("extra_headers") or {})
    except (TypeError, ValueError):
        return None  # unusual extra_headers shape: leave the request exactly as built
    changed = False
    # Session only ON the GLM lane; other lanes' x-hermes-session (claude pool
    # affinity, gemini-bridge claims) is theirs and is left as built.
    if _SESSION_PROVIDER_RE.fullmatch(provider):
        session = _session_value(agent)
        if session:
            eh[SESSION_HEADER] = session
        else:
            eh.pop(SESSION_HEADER, None)
        changed = True
    from agent.message_sanitization import provider_owns_transcript

    if not (_plain_box_face(provider, "b") or _SESSION_PROVIDER_RE.fullmatch(provider)
            or provider_owns_transcript(provider, getattr(agent, "model", None))
            or _entry_wants_call_id(agent)):
        if CALL_ID_HEADER in eh:
            eh.pop(CALL_ID_HEADER)
            changed = True
        if changed:
            api_kwargs["extra_headers"] = eh
        return None
    call_id = f"{_call_id_profile()}:{secrets.token_hex(8)}"
    eh[CALL_ID_HEADER] = call_id
    api_kwargs["extra_headers"] = eh
    return call_id


def call_id_of(api_kwargs):
    """The call id stamped on ``api_kwargs`` (validated), else None."""
    if not isinstance(api_kwargs, dict):
        return None
    eh = api_kwargs.get("extra_headers")
    value = eh.get(CALL_ID_HEADER) if isinstance(eh, dict) else None
    return value if isinstance(value, str) and CALL_ID_RE.fullmatch(value) else None


# S7 D1 correlation id (t_ebbae2c8; plans/subs-ace/S7-token-ledger-spec.md).
# ``route_id`` is THE correlation id between a Blackbox ``turn_api_calls`` row
# and the boundary record (box wirelog, bridge JSONL). The pool relay mints it
# on pooled lanes (32 hex, returned as ``x-pool-route-id`` and forwarded to the
# box as ``x-hermes-route-id``). Where no relay is in the path -- pinned
# ``claude-apx-N`` / ``claude-bpx-N`` main calls and every auxiliary call to a
# fleet lane -- the harness mints ``'h' + 32 hex`` and sends it itself. The
# prefix IS ``route_id_origin`` (none=relay, h=harness, c=cli shim), so every
# recorder derives the origin from the id with one grammar. Loopback hops only:
# the box proxy drops every x-hermes-* header before egress (I1).
ROUTE_ID_HEADER = "x-hermes-route-id"
LANE_SRC_HEADER = "x-hermes-lane-src"
BRIDGE_LANE_HEADER = "x-hermes-lane"


def _bridge_lane_enabled() -> bool:
    """Opt-in per profile; read at request time so absent config changes no bytes."""
    from hermes_cli.config import load_config_readonly
    return (load_config_readonly().get("agent") or {}).get("bridge_background_lane") is True


def stamp_bridge_lane(agent, api_kwargs):
    """Tag only background bridge legs; never label a human-facing gateway leg."""
    if not isinstance(api_kwargs, dict):
        return
    provider = _provider_of(agent)
    if not _plain_box_face(provider, "b") or not _bridge_lane_enabled():
        return
    eh = dict(api_kwargs.get("extra_headers") or {})
    eh.pop(BRIDGE_LANE_HEADER, None)
    if _pool_lane(agent) == "background":
        eh[BRIDGE_LANE_HEADER] = "background"
    if eh or "extra_headers" in api_kwargs:
        api_kwargs["extra_headers"] = eh
ROUTE_ID_RE = re.compile(r"^[hc]?[0-9a-f]{32}$")
_ROUTE_ID_ORIGINS = {"h": "harness", "c": "cli"}


def stamps_lane_src(provider) -> bool:
    """claude-bpr and the plain box pins get lane-src on every call, whatever they dial (S7 P2a / §10 Q2). It is
    observational at the relay (pick.lane_inputs + counters, never a routing input) and at the box (wirelog
    field). apr already gets it with the affinity headers."""
    return _plain_box_face(provider) == "pin" or bool(_plain_box_face(provider, "b"))


def takes_aux_route_id(provider) -> bool:
    """Fleet-owned loopback lanes an AUXILIARY call may carry the route id to. The pooled relays log it as
    ``client_route_id`` and forward their own id; the pinned boxes and gemini-bridge record it directly.
    Never a third party."""
    return bool(_plain_box_face(provider)) or provider in ("gemini-bridge", "gemini-ultra", "antigravity")


def _registry_relay_origins() -> frozenset:
    """Origins the registry entries of every fleet pool relay face dial (every pool of the lane table,
    and the credit relay): the only origins whose ``x-pool-route-id`` is a receipt."""
    return _relay_origins_of(pools() | {_CREDIT_LANE})


def direct_pinned_face(provider, base_url) -> bool:
    """t_0f6922db: a lane-grammar pinned face (claude-alx-N / alxf-N / dtlx-N / dslx-N / btpx-N) that
    dials its seat's box DIRECTLY, so no relay mints a route id and the harness must (like
    claude-[ab]px-N). Registry authority, never the name alone: the face's own registry entry must
    name an origin, the call must dial exactly that origin, and that origin must not be any fleet
    relay's (a relay pin keeps the relay's own id). Unknown registry entry -> False."""
    p = str(provider or "").strip().lower()
    if not names_its_seat(p):
        return False
    origin = _relay_origin(base_url) if isinstance(base_url, str) and base_url.strip() else ""
    if not origin:
        return False
    own = _relay_origins_of(frozenset({p}))
    return own == frozenset({origin}) and origin not in _registry_relay_origins()


def registry_relay_receipt(provider, origin) -> bool:
    """t_0f6922db: True when ``origin`` (the origin the served request was SENT to) is a fleet pool
    relay per the registry AND is the origin ``provider``'s own registry entry dials. Only then is
    that response's ``x-pool-route-id`` this call's receipt; a same-named header from any other
    origin (external API, forged proxy, misrouted base URL) is not."""
    p = str(provider or "").strip().lower()
    if not p or not isinstance(origin, str) or not origin:
        return False
    return origin in _registry_relay_origins() and origin in _relay_origins_of(frozenset({p}))


def mint_harness_route_id() -> str:
    return "h" + secrets.token_hex(16)


def route_id_origin(route_id):
    """``relay`` | ``harness`` | ``cli`` from the id's prefix; None if invalid."""
    if not isinstance(route_id, str) or not ROUTE_ID_RE.fullmatch(route_id):
        return None
    return _ROUTE_ID_ORIGINS[route_id[0]] if len(route_id) == 33 else "relay"


def _provider_of(agent) -> str:
    provider = getattr(agent, "provider", "")
    return provider.strip().lower() if isinstance(provider, str) else ""


def _direct_face_of(agent, provider) -> bool:
    try:
        url = getattr(agent, "base_url", None)
        if getattr(agent, "api_mode", None) == "anthropic_messages":
            url = getattr(agent, "_anthropic_base_url", None) or url
        return direct_pinned_face(provider, url)
    except Exception:
        return False


def stamp_correlation_headers(agent, api_kwargs):
    """Per HTTP attempt: a FRESH harness route id on pinned claude lanes, and
    the lane-src classifier string on bpr + pinned lanes.

    A pooled call never gets a harness id (the relay mints, and its id wins).
    Out-of-scope providers have both headers removed so a reused kwargs dict
    never carries a stale id or lane-src to another lane (apr keeps the
    lane-src its affinity set stamped). Returns the harness id, else None.
    """
    if not isinstance(api_kwargs, dict):
        return None
    provider = _provider_of(agent)
    try:
        eh = dict(api_kwargs.get("extra_headers") or {})
    except (TypeError, ValueError):
        return None
    route_id = None
    if _plain_box_face(provider) == "pin" or (
            provider and _direct_face_of(agent, provider)):
        route_id = mint_harness_route_id()
        eh[ROUTE_ID_HEADER] = route_id
    else:
        eh.pop(ROUTE_ID_HEADER, None)
    if stamps_lane_src(provider):
        eh[LANE_SRC_HEADER] = _pool_lane_src(agent)
    elif not (_on_affinity_relay(agent) or _on_lane_relay(agent)):
        eh.pop(LANE_SRC_HEADER, None)
    if eh or "extra_headers" in api_kwargs:
        api_kwargs["extra_headers"] = eh
    return route_id


# t_10506713: which fleet relays' ``x-pool-served-by`` / ``x-pool-route-id`` are RECEIPTS. Any other
# origin may send the same header names (an external API, a forged proxy); those are not trusted.
# ``seat``: a claude-pool relay whose row lists seat_receipt (by name, or by the relay origin the call
# dials): the value is a canonical sub key. ``opaque``: a fleet proxy lane (usage_pricing.NOTIONAL_PROXY_PROVIDERS)
# on its registered provider profile's own endpoint: the value is the proxy's own credential token with
# no safe sub-key mapping, kept as a separate raw receipt. ``""``: not a receipt.
RECEIPT_SEAT, RECEIPT_OPAQUE = "seat", "opaque"
OPAQUE_SERVED_BY_RE = re.compile(r"^[0-9a-f]{16}$")


def _profile_origin(name) -> str:
    try:
        from providers import get_provider_profile

        url = str(getattr(get_provider_profile(name), "base_url", "") or "")
    except Exception:
        return ""
    return _relay_origin(url) if url.strip() else ""


# t_9cf2cc83: the API-credit relays (claude-pool credit_lane_relay / openai_credit_relay /
# gemini_credit_relay, shared relay_attempts.py) answer every turn with ``x-pool-route-id`` = 32
# lowercase hex minted per attempt (no h/c prefix: always relay-minted), and on a dispatched attempt
# ``x-pool-served-by`` = ``<role>:<key>``. The role is fixed per relay (credit_roles.CREDIT_ROLES), so a
# seat is valid only on ITS lane: a ``gemini-credit:`` seat on openai-elr is a wrong-role receipt, NULL.
# ``credit``: a receipt from one of these lanes on its REGISTERED endpoint only (exact lane names, no
# ``custom:`` or alias guessing); the value is recorded verbatim as sub_key, as claude-elr always was.
RECEIPT_CREDIT = "credit"
_ELR_KEY = r"[a-z0-9][a-z0-9_-]{0,63}"
_ELR_SEAT_RES = {
    _CREDIT_LANE: _CREDIT_SEAT_RE,
    "claude-epr": _CREDIT_SEAT_RE,   # the same relay: every reply names a key (credit:<persona>), never a seat
    "openai-elr": re.compile(rf"^openai-credit:{_ELR_KEY}$"),
    "gemini-elr": re.compile(rf"^gemini-credit:{_ELR_KEY}$"),
}
ELR_ROUTE_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# t_a744ad4d: the Gemini Bridge (gemini-bridge #113) answers with the claude-pool wire contract: ``x-pool-route-id``
# (its own 32 hex id for the call) and ``x-pool-served-by``, the usage registry key of the Google account it is bound
# to (``gemini``; another account would be ``gemini-<name>``) or ``none``. A ``seat`` receipt only from the endpoint
# the lane registers, on this machine (:func:`_registered_on_this_machine`), and only for such a key.
GEMINI_BRIDGE_LANE = "gemini-bridge"
_GEMINI_SEAT_RE = re.compile(r"^(?:none|gemini(?:-[a-z0-9][a-z0-9-]{0,56})?)$")

# t_8a7e6c81: every lane whose relay each host reaches on its own loopback door (hermes-home fleet/ports.json), while an
# environment variable can move its base URL to any host: OPENAI_ELR_BASE_URL, CLAUDE_DUET_BASE_URL, and the
# ``env_url_var`` of each pooled face in hermes-home's lane-names.json. A PINNED face (claude-apx-N, claude-dtlx-N) is
# not here: it dials the box or relay its registry row names, which may be another machine. Neither is a provider entry
# the user gave a name of its own.
# A list of names on purpose: a table that is edited, refused or missing must never lift this guard from a lane. The
# table only adds to it (_loopback_only_lanes): a new pool gets headers and a receipt by name, so it gets the guard too,
# whatever words its row lists, and keeps it until the process ends: the lane stays registered when its row goes.
_LOOPBACK_ONLY_LANES = frozenset({*WITHOUT_A_TABLE, DUET_PROVIDER, "claude-bhpr", "claude-btprf", *_ELR_SEAT_RES})
# Loopback origins admitted for a lane, so a client built with only the URL still finds the lane when its relay is not on
# the registered port. This is lane identity, not affinity state: nothing clears it, so an admission ends with the
# process. One that outlives its route is harmless: it holds only loopback addresses, is read only for a route with no
# name, and means "dial directly, no redirects".
_loopback_lane_origins: dict[str, str] = {}


def _loopback_only_lanes() -> frozenset:
    return _LOOPBACK_ONLY_LANES | ever_pools()


class LoopbackLaneRefused(ValueError):
    """A loopback-only lane whose base URL is not on this machine. ``ValueError``, not ``AuthError``: a misconfigured
    endpoint, which no resolution fallback should paper over."""


# The name of the route being built or probed, for the code below it that is handed only a URL (the auxiliary HTTP
# client, the context-window probes, ``/models`` listings), and the origin it dials when the caller knows it. Set by
# :func:`naming_route`.
_route_name: ContextVar[tuple[str, str]] = ContextVar("relay_route_name", default=("", ""))


def _own_name(name) -> str:
    """The lane or entry ``name`` spells (``custom:claude-bpr`` is claude-bpr), ``""`` for a label that names none."""
    if not isinstance(name, str):
        return ""
    name = name.strip().lower().removeprefix("custom:").strip().replace(" ", "-")   # as custom_provider_slug spells it
    return "" if name in ("custom", "auto", "main", "local") else name


def _guarded_lane(name) -> str:
    """``name`` as the loopback-only lane it is, through an old alias (claude-bpp) too, else ``""``."""
    lanes = _loopback_only_lanes()
    if not name or name in lanes:
        return name
    from providers import get_provider_profile
    own = getattr(get_provider_profile(name), "name", "")
    if own in lanes:
        return own
    # A spelling only the lane table knows (claude-aprs). A name with the shape of a pool that never had a row
    # (claude-cpr) stays the user's own.
    facts = lane_of(name)
    return facts.name if facts and facts.name in lanes else ""


def _named_route(name) -> tuple[str, str]:
    """``(lane, entry origin)`` of the route ``name`` selects. The lane is ``""`` unless it is loopback-only; the
    origin is ``""`` unless config.yaml has an entry of that name. An entry is its ``providers:`` key, also when it
    was picked by its display ``name``."""
    own = _own_name(name)
    if not own:
        return "", ""
    from agent.fork_ext.lane_settings import entry_named
    key, origin = entry_named(name)
    return _guarded_lane(own) or _guarded_lane(_own_name(key)), origin


def current_route_name() -> str:
    return _route_name.get()[0]


def _scoped_name(base_url) -> str:
    """The surrounding route's name, unless it is a loopback-only lane's and ``base_url`` is another endpoint: a
    context-window lookup for a lane also reads public catalogs (openrouter.ai), which are not the lane. A missing URL
    is no other endpoint: the client would fill in one of its own."""
    name, origin = _route_name.get()
    return "" if origin and base_url and _relay_origin(base_url) != origin and _named_route(name)[0] else name


@contextmanager
def naming_route(provider, requested_provider=None, base_url=None, *, api_key=None):
    """Name the route everything inside belongs to. A bare ``custom`` clears an outer name: it is another route.

    An unnamed route takes ``requested_provider``'s name. When that is a lane and ``base_url`` is known, only a route
    with the lane's address or its key takes it: an unnamed fallback at another vendor still carries the lane's name."""
    name = _own_name(provider)
    if not name and (name := _own_name(requested_provider)) and base_url and _named_route(requested_provider)[0] \
            and _asked_lane(base_url, requested_provider, False, api_key) is None:
        name = ""   # its address may still make it a lane's
    token = _route_name.set((name, _relay_origin(base_url) if base_url else ""))
    try:
        yield
    finally:
        _route_name.reset(token)


def _lane_at(origin) -> str:
    """The loopback-only lane that lives at ``origin``, for a route with no name."""
    if not origin:
        return ""
    if origin in _loopback_lane_origins:
        return _loopback_lane_origins[origin]
    lanes = _loopback_only_lanes()
    if origin in _relay_origins_of(lanes):
        return next((n for n in sorted(lanes) if origin in _relay_origins_of(frozenset({n}))), "")
    from agent.fork_ext.lane_settings import lane_set_to   # the registry holds what the plugins read at import
    return lane_set_to(origin)


def _asked_lane(base_url, requested_provider, just_resolved, api_key) -> Optional[str]:
    """The lane (``""``: none) that ``requested_provider`` makes a route with no name of its own; None when that name
    says nothing about a route at ``base_url``. The rule is :func:`_loopback_lane`'s."""
    origin = _relay_origin(base_url) if base_url else ""
    lane, entry_origin = _named_route(requested_provider)
    if (lane and (just_resolved or not origin)) or (entry_origin and entry_origin == origin):
        return lane
    if lane and api_key:
        from agent.fork_ext.lane_settings import holds_key_of, stores_key_of
        # The pool is a file. At a lane's address on this machine the address answers, so a healthy turn never reads it.
        at_a_relay = _is_loopback_literal(urlsplit(origin).hostname) and _lane_at(origin)
        if holds_key_of(lane, requested_provider, api_key) or (not at_a_relay and stores_key_of(lane, api_key)):
            return lane
    return None


def _loopback_lane(base_url, provider, requested_provider, just_resolved, api_key) -> str:
    """The loopback-only lane this route names; for a route with no name, the one whose endpoint ``base_url`` is.

    A route with a name of its own (a pinned lane, ``codex-studio``, a user's entry) is never judged by its address: a
    lane whose variable points at the same machine must not take it down. ``requested_provider`` is what was asked for
    first, and an unnamed fallback still carries it. So it names an unnamed (``custom``) route only while the route
    dials that entry's own address, when the resolver answered that very request (``just_resolved``), or when the
    route holds that lane's own key: a fallback brings a key of its own."""
    if _own_name(provider):
        return _named_route(provider)[0]
    asked = _asked_lane(base_url, requested_provider, just_resolved, api_key)
    if asked is not None:
        return asked
    if scoped := _scoped_name(base_url):
        return _named_route(scoped)[0]
    return _lane_at(_relay_origin(base_url) if base_url else "")


def require_loopback_lane(base_url, provider=None, requested_provider=None, *, just_resolved=False, api_key=None) -> str:
    """THE guard of the loopback-only lanes. Call it before a client or an ``Authorization`` header is built; the client
    itself comes from ``lane_door``.

    Returns the lane the route belongs to (its client comes from :func:`refuse_redirects` and ignores the
    environment's proxies) or ``""`` for any other route. Raises when the lane's ``base_url`` is not on this
    machine (:class:`LoopbackLaneRefused`), so the caller key and the prompt never leave it."""
    lane = _loopback_lane(base_url, provider, requested_provider, just_resolved, api_key)
    if not lane:
        return ""
    try:
        parts = urlsplit(str(base_url or "").strip())
        scheme, host = parts.scheme, parts.hostname or ""
    except ValueError:
        scheme, host = "", ""
    if scheme in ("http", "https") and _is_loopback_literal(host):
        _loopback_lane_origins[_relay_origin(base_url)] = lane
        return lane
    from agent.fork_ext.lane_settings import where_set
    raise LoopbackLaneRefused(
        f"{lane} serves only a relay on this machine, but its base URL points at {host or 'no readable host'!r}. "
        f"Nothing was sent. Change {where_set(lane, base_url)}: remove it, or set it to a 127.0.0.1 address (an SSH "
        "tunnel to the other machine works). To use that machine directly, add a provider entry under its own name.")


def refuse_redirects(lane, sdk, client):
    """``client`` (httpx) made ``lane``'s own: it connects to this machine only (:mod:`loopback_transport`), and every
    3xx answer is an error, because a redirect target would receive the prompt.

    The error is ``sdk``'s own type; the SDK would wrap any other as a retryable connection error."""
    import httpx

    from agent.anthropic_adapter import _redirect_refused_type
    from agent.fork_ext.loopback_transport import pin_to_loopback

    def refuse(response):
        if 300 <= response.status_code < 400:
            raise _redirect_refused_type(sdk)(
                f"{lane}: the relay on this machine answered HTTP {response.status_code}, a redirect. It was not "
                "followed: this lane talks only to its own relay.", response.request, body=None)

    async def refuse_async(response):
        refuse(response)

    pin_to_loopback(client).follow_redirects = False
    hooks = client.event_hooks
    hook = refuse_async if isinstance(client, httpx.AsyncClient) else refuse
    client.event_hooks = {**hooks, "response": [*hooks["response"], hook]}
    return client


def loopback_openai_http_client(lane, base_url, **kwargs):
    """The keepalive client every OpenAI-wire route uses, dialing ``lane``'s relay directly and refusing redirects."""
    import openai

    from agent.process_bootstrap import build_keepalive_http_client

    client = build_keepalive_http_client(str(base_url), direct=True, **kwargs)  # lane-door: ok -- pinned below
    if client is None:   # never the SDK default client: it honours the environment's proxies
        raise RuntimeError(f"{lane}: could not build a direct HTTP client for its relay")
    return refuse_redirects(lane, openai, client)


def _registered_origin(name) -> str:
    """The origin the registry names for ``name``: its provider profile, else its auth registry entry."""
    origin = _profile_origin(name)
    if origin:
        return origin
    origins = _relay_origins_of(frozenset({name}))
    return next(iter(origins)) if len(origins) == 1 else ""


def names_a_credit_key(provider) -> bool:
    """A credit relay's lane: its replies name the API key that served them, never a seat."""
    return str(provider or "").strip().lower() in _ELR_SEAT_RES


def _registered_on_this_machine(provider, origin) -> bool:
    """``origin`` is ``provider``'s registered relay on this machine. The registered endpoint follows the lane's
    base URL variable, so "dials its registered origin" alone would trust an off-host override."""
    return bool(origin) and origin == _registered_origin(provider) and _is_loopback_literal(urlsplit(origin).hostname)


def _is_unnamed(provider) -> bool:
    """A ``providers:`` entry runs as ``custom``: only its address says which lane it is."""
    return str(provider or "").strip().lower() == "custom"


def credit_seat_ok(provider, seat) -> bool:
    """``seat`` is the role-scoped seat grammar of ``provider``'s own credit relay. An unnamed route has a credit
    receipt only at claude-elr's address (:func:`receipt_relay_class`), so that relay's grammar is its own."""
    rx = _ELR_SEAT_RES.get(_CREDIT_LANE if _is_unnamed(provider) else str(provider or "").strip().lower())
    return bool(rx) and isinstance(seat, str) and bool(rx.fullmatch(seat))


def seat_receipt_ok(provider, seat) -> bool:
    """``seat`` is one a ``seat`` receipt on ``provider``'s lane may name: a Google account's key on gemini-bridge,
    else what a fork may name there (a pool sub key)."""
    if provider == GEMINI_BRIDGE_LANE:
        return isinstance(seat, str) and bool(_GEMINI_SEAT_RE.fullmatch(seat))
    return fork_lane_seat_ok(provider, seat)


def credit_receipt_trusted(provider, base_url=None) -> bool:
    """A credit lane dialing its registered relay endpoint. openai-elr / gemini-elr need BOTH a
    registered endpoint and a matching origin, on this machine. claude-elr keeps its name-based contract only where the
    origin cannot be checked (no base_url, or no registry entry for it here); a known mismatch is untrusted."""
    p = str(provider or "").strip().lower()
    if p not in _ELR_SEAT_RES:
        return False
    origin = _relay_origin(base_url) if isinstance(base_url, str) and base_url.strip() else ""
    if p == _CREDIT_LANE and (not origin or not _registered_origin(p)):
        return True
    return _registered_on_this_machine(p, origin)


def _row_gives_seat_receipt(pool) -> Optional[bool]:
    """Whether the replies of ``pool`` name the seat that served them (``x-pool-served-by``); None when the name
    has no row. In a table older than the word (no row lists it) every pool on subscription seats does: the
    runtime and hermes-home deploy separately, and a missing word must not drop the seat of every call."""
    listed = _row_lists(pool, "seat_receipt")
    if listed is not False or pools("seat_receipt"):
        return listed
    facts = lane_of(pool)
    return bool(facts) and facts.billing == "subscription"


def receipt_relay_class(provider, base_url=None) -> str:
    """``seat`` / ``opaque`` / ``credit`` / ``""`` for a call on ``provider`` dialing ``base_url`` (see above).

    A name with no row and no seat number is judged by ``base_url``. The relay its registry entry names answers only
    when no URL was given (an advisor's call in a composite turn, a caller that kept only the name)."""
    p = str(provider or "").strip().lower()
    if p in _ELR_SEAT_RES:
        return RECEIPT_CREDIT if credit_receipt_trusted(p, base_url) else ""
    if p == GEMINI_BRIDGE_LANE:
        return RECEIPT_SEAT if _registered_on_this_machine(p, _relay_origin(base_url) if base_url else "") else ""
    # A pool: its own row. A pin: a seat number in its name, or it dials the relay of such a pool. A pin only the
    # record can read (claude-alx-s) needs the relay: its name attributes the call, but proves no reply.
    listed = _row_gives_seat_receipt(p)
    if listed is not None:
        return RECEIPT_SEAT if listed else ""
    named = frozenset(pool for pool in pools() if _row_gives_seat_receipt(pool))
    url = str(base_url or "").strip()
    if SEAT_PIN_RE.fullmatch(p) or (not url and _dials(p, None, named)):
        return RECEIPT_SEAT
    # t_71ff9a79: the Duet shim (claude-pool #938) sends the same wire contract; trusted by the
    # rule that already scopes its session headers: the name AND a loopback dial (duet_shim_dial).
    if duet_shim_dial(p, base_url):
        return RECEIPT_SEAT
    origin = _relay_origin(url) if url else ""
    if _is_unnamed(p) and _registered_on_this_machine(_CREDIT_LANE, origin):
        return RECEIPT_CREDIT   # t_fd2e93eb: its replies name a key (credit:<persona>), which is no pool seat
    if origin and origin in _relay_origins_of(named | {_CREDIT_LANE}):
        return RECEIPT_SEAT
    from agent.usage_pricing import proxy_lane

    if origin and proxy_lane(p) and origin == _profile_origin(p.split(":", 1)[-1].strip()):
        return RECEIPT_OPAQUE
    return ""


def messages_call_keeps_receipt(provider, base_url) -> bool:
    """Whether a non-streaming Messages call keeps the reply's receipt headers for its ledger row: a credit lane (the
    key, and elr's fork seat: t_ffb9bf3e), and every route whose receipt is trusted, but a pin's. A pin's row has
    always gone by its name there."""
    if names_a_credit_key(provider):
        return True
    shape = _shape_of(provider)
    return not (shape and shape.face == "pin") and bool(receipt_relay_class(provider, base_url))


def route_id_of(api_kwargs):
    """The harness route id stamped on ``api_kwargs`` (validated), else None."""
    if not isinstance(api_kwargs, dict):
        return None
    eh = api_kwargs.get("extra_headers")
    value = eh.get(ROUTE_ID_HEADER) if isinstance(eh, dict) else None
    return value if isinstance(value, str) and ROUTE_ID_RE.fullmatch(value) else None


def _sent_accounts(authorization) -> dict:
    """``{sign-in lane: account key}`` read from one sent request's ``Authorization`` value; ``{}`` without a bearer."""
    from types import SimpleNamespace

    from agent.chat_completion_helpers import _WIRE_ACCOUNT_KEY_FNS

    scheme, _, token = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        return {}
    sent = SimpleNamespace(api_key=token.strip())
    return {lane: key_of(sent) for lane, key_of in _WIRE_ACCOUNT_KEY_FNS.items()}


class _AuxRoute:
    """One auxiliary call's harness route id and what the WIRE saw.

    ``offered_to`` is the fleet providers whose kwargs were built with the id.
    That is intent, not evidence: an adapter can drop ``extra_headers`` (the
    Anthropic Messages aux adapter did, t_d5f71d8e). ``wire`` is the evidence,
    set from the served HTTP response by :func:`note_aux_http_response`:
    ``(sent, relay_id)`` -- did the request carry our id, and did a pooled
    relay answer with its own ``x-pool-route-id``.
    """

    __slots__ = ("route_id", "offered_to", "wire", "served_by", "origin", "cpa_trace_id", "accounts", "lane")

    def __init__(self):
        self.route_id = mint_harness_route_id()
        self.offered_to = set()
        self.wire = None
        # The pooled relay's x-pool-served-by on the served response (the sub
        # that answered), same last-response-wins rule as ``wire``.
        self.served_by = None
        # t_0f6922db: the origin the served request was SENT to (request URL), same rule.
        self.origin = None
        self.cpa_trace_id = None   # X-Cpa-Trace-Id of the served response, same rule
        self.accounts = {}   # t_ca19ebab: _sent_accounts of the served request, same rule; never the token
        self.lane = ""   # the attempt's provider, resolved while its request is built

    def served_route(self, route_info):
        """``route_info`` plus the origin that answered and, on a direct sign-in lane (Codex, xAI: no relay names a
        seat), the account the served request signed in with."""
        return dict(route_info, receipt_origin=self.origin, wire_sub_key=self.accounts.get(self.lane))

    def _trusted_relay(self, provider):
        p = str(provider or "").strip().lower()
        if p in _ELR_SEAT_RES or p == GEMINI_BRIDGE_LANE:
            return _registered_on_this_machine(p, self.origin)
        return registry_relay_receipt(p, self.origin)

    def id_for(self, provider):
        """The id the served route's boundary record carries, else None.

        Pooled relays (claude-apr / claude-bpr) mint and forward their OWN id,
        so their ``x-pool-route-id`` wins (same rule as the main path,
        chat_completion_helpers). Otherwise the harness id, but only when the
        served request actually carried it. No wire evidence -> None: an id
        that never reached the box cannot be joined, and a wrong join is worse
        than a NULL.
        """
        p = provider.strip().lower() if isinstance(provider, str) else ""
        if not p or not self.wire:
            return None
        sent, relay_id = self.wire
        if p not in self.offered_to:
            # t_0f6922db: a pooled relay we never offered our id to (claude-alr, 4692 aux rows
            # lost) still minted and returned its own: take it, but only from the relay the
            # provider's registry entry dials (registry_relay_receipt), never by name.
            return relay_id if relay_id and self._trusted_relay(p) else None
        if relay_id and (p != GEMINI_BRIDGE_LANE or self._trusted_relay(p)):
            return relay_id
        return self.route_id if sent else None

    def pool_headers(self, provider):
        """``x-pool-served-by`` and ``x-cpa-trace-id``, each only if the served response carried it.

        Evidence only: a relay that served nothing identifiable, or a
        non-relay provider, carries no header and the aux row stays NULL.
        """
        trace = {CPA_TRACE_HEADER: self.cpa_trace_id} if self.cpa_trace_id else {}
        if not self.served_by or not self.origin:
            return trace
        if not (self._trusted_relay(provider) or direct_pinned_face(provider, self.origin)):
            return trace
        return {_POOL_SERVED_BY_HEADER: self.served_by, **trace}


_AUX_ROUTE: "ContextVar[_AuxRoute | None]" = ContextVar("aux_route_id", default=None)
_POOL_ROUTE_ID_HEADER = "x-pool-route-id"
_POOL_SERVED_BY_HEADER = "x-pool-served-by"
_RELAY_ROUTE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@contextmanager
def aux_route_scope():
    """Bind one harness route id to one auxiliary call (every retry/fallback
    attempt inside it builds kwargs under the same id)."""
    route = _AuxRoute()
    token = _AUX_ROUTE.set(route)
    try:
        yield route
    finally:
        _AUX_ROUTE.reset(token)


def aux_route_headers(provider, base_url=None) -> dict:
    """``{x-hermes-route-id: <id>}`` for an aux request to a fleet lane inside
    an :func:`aux_route_scope`, else ``{}``. Never raises.

    Called once per attempt as its kwargs are built, so it also clears the
    previous attempt's wire evidence: a fallback attempt whose client reports
    no response must not inherit the failed attempt's ids.
    """
    try:
        route = _AUX_ROUTE.get()
        if route is None:
            return {}
        route.wire = None
        route.served_by = None
        route.origin = None
        route.cpa_trace_id = None
        route.accounts = {}
        from agent.auxiliary_client import _normalize_aux_provider

        # An alias (``codex``) or ``main``, which names a provider only inside the call's own runtime: resolve it here.
        route.lane = _normalize_aux_provider(provider)
        p = provider.strip().lower() if isinstance(provider, str) else ""
        if not (takes_aux_route_id(p) or direct_pinned_face(p, base_url)):
            return {}
        route.offered_to.add(p)
        return {ROUTE_ID_HEADER: route.route_id}
    except Exception:
        return {}


def note_aux_http_response(response) -> None:
    """Record what the wire saw for the current aux attempt (httpx response).

    Inert outside an :func:`aux_route_scope`. Reads the REQUEST's headers (was
    our id actually sent?) and the response's ``x-pool-route-id`` (a pooled
    relay's own id). The last response in the scope wins: SDK retries and
    fallbacks end on the one that served. Never raises.
    """
    try:
        route = _AUX_ROUTE.get()
        if route is None or response is None:
            return
        request = getattr(response, "request", None)
        req_headers = getattr(request, "headers", None) or {}
        sent = req_headers.get(ROUTE_ID_HEADER) == route.route_id
        relay_id = (getattr(response, "headers", None) or {}).get(_POOL_ROUTE_ID_HEADER)
        if not (isinstance(relay_id, str) and _RELAY_ROUTE_ID_RE.fullmatch(relay_id)):
            relay_id = None
        route.wire = (sent, relay_id)
        route.origin = _relay_origin(getattr(request, "url", None)) if request is not None else None
        route.served_by = (getattr(response, "headers", None) or {}).get(_POOL_SERVED_BY_HEADER) or None
        route.cpa_trace_id = (getattr(response, "headers", None) or {}).get(CPA_TRACE_HEADER) or None
        route.accounts = _sent_accounts(req_headers.get("authorization"))
    except Exception:
        return


async def anote_aux_http_response(response) -> None:
    """Async httpx event-hook form of :func:`note_aux_http_response`."""
    note_aux_http_response(response)


# Boomerang v2 P1 (spec D-3 / INV-3): the relay serves a request carrying this header
# on the named seat or refuses it, never reroutes (claude_pool_relay ``_PIN_HEADER``).
# Routing-only, stripped by the relay; only ever stamped on a pool-affinity lane.
POOL_PIN_SUB_HEADER = "x-hermes-pin-sub"

# t_99d7ac4a: OpenAI-seat lanes have no seat pin. cliproxyapi (cpa) binds a conversation to one of its
# accounts by the session id (X-Session-ID), and the cache bucket is prompt_cache_key; openai-codex is
# one account. A fork child sends the PARENT's id and cache scope, so it lands on the parent's account
# and reads its cache (probe t_80b9ebeb). 1h = cliproxyapi routing.session-affinity-ttl.
OPENAI_SEAT_PROVIDERS = frozenset({"cpa", "openai-codex", "openai-elr"})   # elr: credit relay; bound 20 min (t_5dc686ba)
OPENAI_SEAT_AFFINITY_TTL_S = 3600


# t_c503c92a (owner 2026-12-21: forks on every provider and model): a DIRECT API key lane (refuseless, redpill,
# chutes, spark-glm53, xai-oauth, ...) has no seat to pin: one key, one endpoint, one model is one lane by
# construction. Not one: any claude-* lane (relays and bridges keep their own rules, dtlx/btp rows stay with their
# cards), the OpenAI-seat and seat lanes above, a fleet relay origin, a loopback endpoint (a local relay we cannot
# see behind), and an aggregator whose upstream pick is not bound to the parent's (openrouter).
_AGGREGATOR_PROVIDERS = frozenset({"openrouter"})
_AGGREGATOR_HOSTS = ("openrouter.ai",)
_DIRECT_API_MODES = frozenset({"chat_completions", "codex_responses", "anthropic_messages"})
#: Warm bound for every direct lane with no measured row below (unmeasured = treated as caching): the
#: shortest warm life measured on a direct lane (redpill with a cache key: warm at 30 s, cold at 60 s, t_c503c92a).
DIRECT_API_WARM_BOUND_S = 30
#: Measured per lane (t_c503c92a idle probes, 2026-12-21), on what a FORK sends (the parent's session id and cache
#: key). A number: the parent's prefix stays warm that long for its fork (refuseless read 4096 of 4.3k cached at 5,
#: 10 and 20 min idle: 20 min less the 5 min margin of _WARM_MARGIN_S in tools/delegate_tool_fork.py; 30 min was not
#: measured). redpill: KEYED sends hit at 5, 15 and 30 s and missed at 60 s, so 30; live fork children read 10176 of
#: ~10.4k cached at ~1 s idle. (Its UNKEYED probes hit at random, 0 at 5 s and 15 s, 4480 at 10 s and 20 s: that is
#: not what a fork sends.) The row is kept explicit, not left to DIRECT_API_WARM_BOUND_S, so it records the
#: measurement. None: a lane measured with no cache read on what the fork sends; the fork runs
#: labelled "no cache on this lane" (owner rule). No lane is measured that way today. A lane's own zero reads never
#: class it "none" (a prompt under the provider's minimum cacheable size reads zero on a caching lane).
DIRECT_LANE_WARM_BOUND_S = {"refuseless": 15 * 60, "redpill": 30}


def _lane_name(agent) -> str:
    """The provider name; a bare ``custom`` runtime is named by its ``requested_provider`` entry. The
    ``custom:<name>`` spelling (runtime_provider keeps it for a named custom endpoint) names lane ``<name>``."""
    name = _provider_of(agent)
    if name == "custom":
        requested = getattr(agent, "requested_provider", None)
        if isinstance(requested, str) and requested.strip():
            name = requested.strip().lower()
    if name.startswith("custom:"):
        name = name[len("custom:"):].strip()
    return name


def on_duet_lane(agent) -> bool:
    """claude-duet by its resolved lane name, so a ``custom`` runtime named by ``requested_provider`` counts too."""
    return is_duet_provider(_lane_name(agent))


def _active_url(agent):
    url = getattr(agent, "base_url", None)
    if getattr(agent, "api_mode", None) == "anthropic_messages":
        url = getattr(agent, "_anthropic_base_url", None) or url
    return url if isinstance(url, str) and url.strip() else None


def direct_api_lane(agent) -> str:
    """The lane name when ``agent`` dials a direct API key provider (no relay seat behind it), else ``""``."""
    import ipaddress

    name = _lane_name(agent)
    if (not name or name.startswith("claude-") or name in OPENAI_SEAT_PROVIDERS or fork_seat_lane(name)
            or name in _AGGREGATOR_PROVIDERS):
        return ""
    if getattr(agent, "api_mode", None) not in _DIRECT_API_MODES or getattr(agent, "acp_command", None):
        return ""
    url = _active_url(agent)
    try:
        parts = urlsplit(url) if url else None
        host = (parts.hostname or "").lower() if parts else ""
        host = host[:-1] if host.endswith(".") else host   # root dot (openrouter.ai., localhost.): same host
        parts.port if parts else None   # an unparsable port raises: fail closed
    except (ValueError, AttributeError):
        return ""
    if not parts or parts.scheme not in ("http", "https") or not host or host in _LOOPBACK_HOSTS:
        return ""
    try:
        if ipaddress.ip_address(host).is_loopback:
            return ""
    except ValueError:
        pass
    if any(host == h or host.endswith("." + h) for h in _AGGREGATOR_HOSTS):
        return ""
    if _on_affinity_relay(agent) or _on_lane_relay(agent):
        return ""
    return name


def direct_warm_bound_s(agent) -> int:
    """The warm bound for ``agent``'s direct lane: its measured row, else :data:`DIRECT_API_WARM_BOUND_S`."""
    bound = DIRECT_LANE_WARM_BOUND_S.get(_lane_name(agent))
    return bound if isinstance(bound, int) else DIRECT_API_WARM_BOUND_S


def direct_lane_cache_class(agent, provider) -> str:
    """From the measured row only: ``"none"`` (measured no cache read), ``"cached"``, else ``"unknown"`` (bounded
    like a caching lane)."""
    lane = _lane_name(agent)
    if lane in DIRECT_LANE_WARM_BOUND_S:
        return "none" if DIRECT_LANE_WARM_BOUND_S[lane] is None else "cached"
    return "unknown"


def _fork_wire_binding(agent):
    """``(parent session id, parent cache scope)`` while a fork child is on its parent's OpenAI-seat
    lane, else None: off that provider NOTHING of the parent's rides a request (F91 property 3)."""
    bound = getattr(agent, "_fork_wire_session_id", None)
    if isinstance(bound, tuple) and len(bound) == 3 and bound[1] and bound[0] == _provider_of(agent):
        return bound[1], bound[2]
    return None


def wire_session_id(agent):
    """The session id this request carries: the parent's for a bound fork child, else the agent's own."""
    bound = _fork_wire_binding(agent)
    return bound[0] if bound else getattr(agent, "session_id", None)


def wire_cache_scope(agent):
    """The parent's cache scope (prompt_cache_key) for a bound fork child, else None (own scope)."""
    bound = _fork_wire_binding(agent)
    return bound[1] if bound else None


def note_main_turn_served_by(agent, provider, headers) -> None:
    """Record the seat that served a successful MAIN-turn call on a pool lane.

    ``agent.last_served_by`` / ``agent.last_served_at`` feed a fork child's
    first-request pin. Non-pool lanes and absent/invalid seats leave both
    fields untouched (the last known seat stays the parent's truth). A pinned relay face
    (t_f2d7a918) records its seat too: fork_eligible's seat_known/warm read it (t_f53b9671),
    while the one-shot pin itself stays pooled-only (consume_first_request_headers).
    """
    if provider in OPENAI_SEAT_PROVIDERS and provider == _provider_of(agent):
        import time   # no seat header on these lanes: the serve time alone feeds fork_eligible's warm (t_99d7ac4a)

        # last_served_on only: a Claude lane's fork_eligible reads last_served_at, which this serve must not touch
        agent.last_served_on = (provider, time.time())   # warm = served on THIS provider (F91)
        return
    if provider == _provider_of(agent) and direct_api_lane(agent):   # t_c503c92a: no seat; warm = this provider+model
        import time

        agent.last_served_on = (provider, time.time(), getattr(agent, "model", None))
        return
    lane = fork_seat_lane(provider) if provider == _provider_of(agent) else ""
    if lane in ("apx", "btpx"):   # t_ffb9bf3e: the seat IS the box (claude-apx-0 = local, claude-apx-N = sub-vps-N),
        shape = _shape_of(provider)   # from the NAME: recorded with no headers too (t_5dc686ba)
        served_by = shape.seat if shape else None
    elif not isinstance(headers, dict) or (
            not lane and not _row_lists(provider, "session_affinity")   # t_39f96e9c: lane relays (dlr, bpr tui) too
            and not (provider == _provider_of(agent) and (_on_affinity_relay(agent) or _on_lane_relay(agent)))):
        return
    else:
        served_by = headers.get(_POOL_SERVED_BY_HEADER)
    if not fork_lane_seat_ok(provider, served_by):
        return
    import time

    agent.last_served_by = served_by
    agent.last_served_at = time.time()


def note_main_turn_cache_split(agent, usage) -> None:
    """Record the 1h/5m split of a main-turn response's cache WRITE (spec §5.1 ``warm``, P0.4).

    apx bills 1h unless the seat is in overage, whatever ttl the request asked for, so a
    fork's warm window comes from this split, not ``_cache_ttl``. A response that wrote
    nothing leaves the last split in place (a pure read keeps the earlier write's ttl)."""
    creation = getattr(usage, "cache_creation", None) if usage is not None else None
    if isinstance(creation, dict):
        one_h, five_m = creation.get("ephemeral_1h_input_tokens"), creation.get("ephemeral_5m_input_tokens")
    else:
        one_h = getattr(creation, "ephemeral_1h_input_tokens", None)
        five_m = getattr(creation, "ephemeral_5m_input_tokens", None)
    one_h = one_h if isinstance(one_h, int) else 0
    five_m = five_m if isinstance(five_m, int) else 0
    if one_h or five_m:
        agent._last_cache_creation_split = {"1h": one_h, "5m": five_m}


def note_fork_first_response(agent, headers, usage) -> None:
    """Log ``boomerang.fork served_by=<seat> read_share=<r>`` once, on a fork child's FIRST
    successful response (the observable docs/boomerang-v2/README.md §5 and smoke step 3 read).

    ``read_share`` = cache_read / (uncached input + cache_read + cache_write) of that response."""
    if not getattr(agent, "_boomerang_fork_log_pending", False):
        return
    agent._boomerang_fork_log_pending = False
    seat = (headers or {}).get(_POOL_SERVED_BY_HEADER) if isinstance(headers, dict) else None
    from agent.usage_pricing import CanonicalUsage, normalize_usage   # t_5dc686ba: Responses/Chat usage too
    if not isinstance(usage, CanonicalUsage):
        usage = normalize_usage(usage, provider=getattr(agent, "provider", None), api_mode=getattr(agent, "api_mode", None))
    read, write, fresh = usage.cache_read_tokens, usage.cache_write_tokens, usage.input_tokens
    total = read + write + fresh
    share = f"{read / total:.4f}" if total else "n/a"

    # t_c503c92a: a direct lane with no prompt cache has nothing to miss; the line says so instead of a cold read.
    note = ' lane_cache=none ("no cache on this lane")' if getattr(agent, "_fork_lane_cache", None) == "none" else ""
    logging.getLogger("tools.delegate_tool").info(
        "boomerang.fork served_by=%s read_share=%s prefix_tokens=%d child_session=%s%s",
        seat or "unknown", share, total, getattr(agent, "session_id", None), note)


def consume_first_request_headers(agent) -> dict:
    """The first-call headers (fork seat pin) for EVERY attempt of ``agent``'s first call.

    t_855481e7: a retry of that call keeps the pin (it used to be popped on the first
    attempt, so a retry after a 503 went out unpinned to another seat). Cleared by
    :func:`note_first_request_served`, or here on a non-pool lane, so a later turn can never
    carry it; returned only on a pool-affinity lane (INV-8).
    """
    agent._fork_pin_sent = False
    pending = getattr(agent, "_first_request_extra_headers", None)
    if not pending:
        return {}
    if fork_seat_lane(getattr(agent, "provider", "")) == "elr":
        agent._fork_pin_sent = True   # t_ffb9bf3e: the pin rides the URL path (credit_pin_url), no header
        return {}
    if not takes_fork_pin(getattr(agent, "provider", "")):
        agent._first_request_extra_headers = None
        return {}
    agent._fork_pin_sent = bool(pending.get(POOL_PIN_SUB_HEADER))
    return dict(pending)


def note_first_request_served(agent) -> None:
    """The turn loop accepted a response: the first-call pin is spent and a fork child may fall back as any child.
    The first acceptance is provisional until the next one: an empty reply the loop rejects re-arms it."""
    first = not getattr(agent, "_fork_first_served", False)
    agent._fork_first_provisional = (getattr(agent, "_first_request_extra_headers", None),) if first else None
    agent._first_request_extra_headers = None
    agent._fork_first_served = True


def rearm_first_request(agent) -> None:
    """The loop rejected the reply it took as the first served one (empty): the pin and the fork guard return."""
    held = getattr(agent, "_fork_first_provisional", None)
    if held is not None:
        agent._first_request_extra_headers, agent._fork_first_served, agent._fork_first_provisional = held[0], False, None


# t_98d2b1cd: the claude-duet shim (claude-pool duet_bridge) keys one Duet room per conversation on the session id,
# and after a compaction on the session it was compacted from, so the conversation continues in its own room instead
# of opening a new one (about 0.08 USD a step against 1.1 to 2.1 USD for a room). Loopback only (127.0.0.1:18824).
DUET_PARENT_HEADER = "x-hermes-session-parent"
DUET_TURN_HEADER = "x-hermes-turn"   # whose cost a call left open is, when it is known late (t_249ff479)
_DUET_FORK_TAGS = {"side_question": "side_question"}   # forks that share the parent's id and set no bridge suffix


def duet_shim_dial(name, url) -> bool:
    """Lane ``name`` is claude-duet AND ``url`` dials a loopback host: the Duet shim on this machine.

    The one rule for both what is SENT to the shim (session ids, :func:`_on_duet_shim`) and what is TRUSTED
    from it (its ``x-pool-served-by`` / ``x-pool-route-id`` receipt, :func:`receipt_relay_class`), so the two
    cannot drift apart. Another name, an off-host URL or no URL at all is False."""
    if str(name or "").strip().lower() != DUET_PROVIDER or not isinstance(url, str) or not url.strip():
        return False
    try:
        return _is_loopback_literal(urlsplit(url).hostname)
    except ValueError:
        return False


def _on_duet_shim(agent) -> bool:
    """claude-duet by its resolved name (a ``custom`` runtime named by ``requested_provider`` too) AND dialing a
    loopback shim: the session ids never leave the host (Prism 77854dd3e7c3)."""
    return on_duet_lane(agent) and duet_shim_dial(DUET_PROVIDER, _active_url(agent))


def _compression_parent_of(agent, sid):
    """The session ``sid`` was compacted FROM, read once per id from the session store, for an agent that did not
    perform the rotation itself (gateway /compress rotates on a temporary agent; a restart; Prism 07f86da7ce7b).
    Only a compression edge counts: the parent ended with reason ``compression`` and the child is not a /branch,
    /new or delegate child. Anything unreadable is no parent."""
    cached = getattr(agent, "_duet_parent_lookup", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == sid:
        return cached[1]
    parent = None
    db = getattr(agent, "_session_db", None)
    try:
        row = db.get_session(sid) if db is not None else None
        pid = row.get("parent_session_id") if isinstance(row, dict) else None
        if isinstance(pid, str) and pid and pid != sid and not (row.get("_branched_from") or row.get("_reset_from")):
            cfg = row.get("model_config")
            if isinstance(cfg, str) and cfg:
                import json
                cfg = json.loads(cfg)
            if not (isinstance(cfg, dict) and cfg.get("_delegate_from")):
                prow = db.get_session(pid)
                if isinstance(prow, dict) and prow.get("end_reason") == "compression":
                    parent = pid
    except Exception:   # noqa: BLE001 - a routing header never breaks a turn
        parent = None
    agent._duet_parent_lookup = (sid, parent)
    return parent


def _duet_session_headers(agent) -> dict:
    """``x-hermes-session`` (and ``x-hermes-session-parent`` on the child of a compaction) for claude-duet.

    A fork that shares its parent's session id never shares its room: the background review's ``-review`` suffix
    (``_bridge_route_suffix``, as for claude-bpx), a delegate fork's own suffix, a /btw side question's tag. The parent
    is sent only while the agent is still the child the compaction minted (``_compaction_parent`` = (child, parent)),
    so a /new or a resumed other session never names it."""
    sid = getattr(agent, "session_id", None)
    if not isinstance(sid, str) or not sid:
        return {}
    suffix = getattr(agent, "_bridge_route_suffix", None) or _DUET_FORK_TAGS.get(
        getattr(agent, "_memory_write_origin", None))
    tag = f"-{suffix}" if isinstance(suffix, str) and suffix else ""
    out = {"x-hermes-session": sid + tag}
    link = getattr(agent, "_compaction_parent", None)
    if isinstance(link, tuple) and len(link) == 2 and link[0] == sid:
        parent = link[1]
    else:
        parent = _compression_parent_of(agent, sid)
    if isinstance(parent, str) and parent and parent != sid:
        out[DUET_PARENT_HEADER] = parent + tag
    turn = getattr(agent, "_current_turn_id", None)
    if isinstance(turn, str) and turn:
        out[DUET_TURN_HEADER] = turn
        note_shim(_active_url(agent))
    return out


def _pool_affinity_headers(agent, aux_task=None) -> dict:
    """Return the routing-only headers for the claude relay POOL: the x-hermes-session
    affinity id AND the x-hermes-lane / x-hermes-lane-src lane classification.

    The pool uses the session id to pin a conversation to one subscription for
    prompt-cache preservation, and the lane to reserve headroom for interactive turns
    under contention (reset-weighted router + lanes, spec 2026-07-05). All are:
      * PER-REQUEST — read off the live ``agent`` at call-build time, so the session id
        rotates correctly when compaction mints a child id (NOT a static default_header,
        NOT the HERMES_SESSION_ID ContextVar which could go stale across the httpx
        worker-thread boundary → cross-conversation key bleed).
      * POOL-SCOPED — only stamped for ``claude-apr`` (the api-proxy pool, api_mode
        ``anthropic_messages``; the legacy ``claude-app`` alias was retired 2026-07-08) and its
        a-family faces, plus any pinned face dialing one of their relays (t_f2d7a918,
        :func:`_on_affinity_relay`); the dlr relay and the bpr tui face get the lane pair
        only (t_b86e96e1, :func:`_on_lane_relay`). None is ever sent to a direct Anthropic endpoint
        or any third party. The relay strips them before dispatching upstream (routing
        metadata on a loopback hop, no egress, no telemetry — satisfies the
        no-outbound-attribution rubric).

    SCOPE NOTE (Greptile #205): ``claude-bpr`` (the bridge pool, formerly ``claude-bpp``) resolves to api_mode
    ``chat_completions`` — a DIFFERENT branch of ``build_api_kwargs`` — and is a
    secondary failover surface with its own separate daemon that agents rarely route
    to as primary. It is deliberately OUT of scope here so this helper only claims what
    the anthropic_messages wiring actually stamps. Wiring the bpp path is a documented
    follow-up, not a silent gap.

    ``aux_task`` (when this is called from the auxiliary-client path) drives the lane
    criticality split; a main turn passes ``aux_task=None``.
    """
    if _on_duet_shim(agent):
        return _duet_session_headers(agent)   # session only: the duet shim has no lanes (t_98d2b1cd)
    if _on_affinity_relay(agent):
        sid = getattr(agent, "session_id", None)
        out = {}
        if sid and isinstance(sid, str):
            out["x-hermes-session"] = sid
    elif _on_lane_relay(agent):
        out = {}   # lane only: no x-hermes-session (t_b86e96e1, see _lane_only_pools)
    else:
        return {}
    listed = _row_lists(_provider_of(agent), "lane_header")
    if listed or (listed is None and _active_origin(agent) in _relay_origins_of(pools("lane_header"))):
        out["x-hermes-lane"] = _pool_lane(agent, aux_task)
        out["x-hermes-lane-src"] = _pool_lane_src(agent, aux_task)
    return out
