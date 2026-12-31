"""Opt-in, bounded pre-spawn probes. Only confirmed exhaustion defers work."""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from agent.lane_facts import lane_of
from hermes_cli.kanban_tick_steps import route_memo

_log = logging.getLogger(__name__)

# Providers served by the claude subscription pools. A worker on one of these
# cannot run while ITS pool has no capacity: spawning it is a guaranteed 429
# that still pays for the worker boot and skill/card/repo load (measured
# 2026-09-22: 3,706 rate_limited runs in 7d, 42% lived >2 min).
_RELAY_RE = re.compile(r"^claude-(apr|bpr)$", re.IGNORECASE)
# claude-alr is the apr relay under its a-local name (t_4c1a9bee): same capacity signal.
# t_ee99d1cd: so are its a/d f/s harness faces (hermes-home#2173).
_RELAY_ALIAS = {p: "claude-apr" for p in (
    "claude-alr", "claude-alrs", "claude-alrf", "claude-dalrs", "claude-dalrf")}
# t_9038e9f3: claude-btpr is the bpr relay (:18811) in tui delivery mode, the first
# fallback rung of every claude worker profile. Unmapped, it was never judged on
# any pool: a capped bpr still "admitted" it and the worker died at 429.
_RELAY_ALIAS["claude-btpr"] = "claude-bpr"
# The pins known without a lane record (``lane_of``): a home with no lane-names.json still judges these.
_PINNED_RE = re.compile(r"^claude-(apx|bpx)-(\d+)$", re.IGNORECASE)

# Each family has its OWN relay and its own eligible_count (Argus r1, PR #953:
# gating every family on :18810 asked the apr relay about bpr and pinned-box
# workers, ~80% of the measured storm). apr -> plugins/model-providers/
# claude-apr _DEFAULT_APP_URL; bpr -> claude-bpr _DEFAULT_BPP_URL.
DEFAULT_POOL_HEALTH_URLS: dict[str, str] = {
    "claude-apr": "http://127.0.0.1:18810/health",
    "claude-bpr": "http://127.0.0.1:18811/health",
}
_PINNED_FAMILY_RELAY = {"apx": "claude-apr", "bpx": "claude-bpr"}
# Relay /health lists that name a sub with no quota left. ``capped_transport``
# / ``unreachable`` are deliberately excluded: they are not rate-limit evidence.
_SUB_EXHAUSTED_FIELDS = ("exhausted", "capped_quota")
_PROBE_TIMEOUT_SECONDS = 1  # bounded: probes run inside the dispatch tick
# Box bridge /health bodies measured 8-15 KB (2026-09-24) and grow with their
# diagnostics; a truncated read would parse as garbage and fail open silently.
_MAX_HEALTH_BYTES = 1 << 20
# Box bridge ``usage_limits`` windows whose ``status: rejected`` is a certain
# 429 for every request to that sub until the window resets.
_BOX_LIMIT_WINDOWS = ("five_hour", "seven_day")

# (url, scope) -> "capped" | "ok" | "unreachable". Logged on TRANSITION only: a
# 60s dispatcher logging every held spawn would emit ~1,440 identical lines/day.
_PROBE_STATE: dict[tuple, str] = {}


def _pinned_route(provider: str) -> tuple[str, str] | None:
    """``(relay_family, sub)`` of a lane that serves one subscription seat, else None.

    The lane record names the lanes. Every relay lists the same seats, so a family without a
    relay here (c, d) is judged on the bpr relay. An API-credit pin (claude-elx-N) spends no
    subscription quota: its seat's quota says nothing about it.
    """
    lane = lane_of(provider)
    if lane is not None:
        if lane.seat is None or lane.billing != "subscription":
            return None
        return ("claude-apr" if lane.family == "a" else "claude-bpr"), lane.seat
    m = _PINNED_RE.match(provider)
    if m is None:
        return None
    n = int(m.group(2))
    return _PINNED_FAMILY_RELAY[m.group(1).lower()], ("local" if n == 0 else f"sub-vps-{n}")


def pool_route(provider) -> tuple[str, str | None] | None:
    """Which capacity signal serves ``provider``: ``(relay_family, sub)``.

    ``claude-apr``/``claude-bpr`` -> ``(family, None)``: the relay aggregate.
    A pin (``claude-apx-N``, ``claude-bpx-N``, ``claude-alx-N``, ...) spends ONE
    sub, so the relay aggregate says nothing about it -> ``(family a->claude-apr |
    others->claude-bpr, "local" if N == 0 else "sub-vps-N")``; the sub key mirrors
    ``plugins/model-providers/_registry_route.py`` ``registry_key_for`` (INV-5).
    Anything else -> None (not pool-bound).
    """
    if not isinstance(provider, str):
        return None
    p = provider.strip()
    if p.lower() in _RELAY_ALIAS:
        return _RELAY_ALIAS[p.lower()], None
    m = _RELAY_RE.match(p)
    if m:
        return f"claude-{m.group(1).lower()}", None
    return _pinned_route(p)


def pool_key(provider) -> str | None:
    """Circuit identity: the relay family, or the single sub a pinned lane hits.

    ``claude-apx-7`` and ``claude-bpx-7`` share ``sub-vps-7`` -> one key.
    """
    route = pool_route(provider)
    if route is None:
        return None
    return route[1] or route[0]


def configured_pool_health_urls() -> dict[str, str]:
    """``kanban.pool_health_urls`` merged over the per-family defaults.

    A partial map overrides only the families it names; ``""`` disables that
    family's implicit probe. A non-dict value falls back to the defaults.
    """
    from hermes_cli.config import load_config
    urls = dict(DEFAULT_POOL_HEALTH_URLS)
    try:
        value = load_config().get("kanban", {}).get("pool_health_urls")
    except Exception:
        return urls
    if isinstance(value, dict):
        for family, url in value.items():
            if isinstance(family, str) and isinstance(url, str):
                urls[family.strip().lower()] = url.strip()
    return urls


def configured_box_health() -> bool:
    """``kanban.pool_box_health`` (default True): judge pinned one-seat
    lanes on their own sub box's bridge ``/health``. Non-bool -> default."""
    from hermes_cli.config import load_config
    try:
        value = load_config().get("kanban", {}).get("pool_box_health", True)
    except Exception:
        return True
    return value if isinstance(value, bool) else True


def _usage_registry_path() -> Path:
    """The usage registry the claude-apx/bpx provider plugins route through
    (``plugins/model-providers/_registry_route.py`` ``_registry_path``)."""
    override = os.environ.get("HERMES_USAGE_REGISTRY", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".hermes" / "config" / "usage-registry.json"


def box_health_url(sub: str) -> str | None:
    """``<bridge_route_base_url>/health`` of the box serving ``sub``, or None.

    apx-N and bpx-N reach the same subscription (one quota), so both lanes are
    judged on the one bridge that reports that sub's ``usage_limits``.
    """
    try:
        data = json.loads(_usage_registry_path().read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    subs = data.get("subs") if isinstance(data, dict) else None
    for row in subs if isinstance(subs, list) else ():
        if isinstance(row, dict) and row.get("key") == sub:
            base = row.get("bridge_route_base_url")
            if isinstance(base, str) and base.strip().startswith(("http://", "https://")):
                return base.strip().rstrip("/") + "/health"
            return None
    return None


def _epoch(value) -> float | None:
    if type(value) in (int, float):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _box_rejection(data: dict, now: float):
    """``(window, resets_at)`` for a CURRENT ``rejected`` usage window, else None.

    ``usage_limits`` is captured from the box's last upstream response. A held
    box gets no traffic, so a rejection whose ``resets_at`` has passed is
    stale -- treated as admit, or the gate would hold the box forever.
    """
    limits = data.get("usage_limits")
    if not isinstance(limits, dict):
        return None
    for window in _BOX_LIMIT_WINDOWS:
        w = limits.get(window)
        if not isinstance(w, dict) or w.get("status") != "rejected":
            continue
        resets = _epoch(w.get("resets_at"))
        if resets is not None and resets <= now:
            continue
        return window, w.get("resets_at")
    return None


def _note_probe_state(url: str, provider, state: str, detail: str = "", scope=None) -> None:
    if _PROBE_STATE.get((url, scope)) == state:
        return
    _PROBE_STATE[(url, scope)] = state
    if state == "capped":
        _log.warning("kanban provider health: holding %s spawns — %s reports no capacity (%s)",
                     provider, url, detail)
    elif state == "unreachable":
        _log.warning("kanban provider health: %s unreachable for %s (%s) — failing OPEN",
                     url, provider, detail)
    else:
        _log.info("kanban provider health: %s admitting %s spawns again", url, provider)


def model_override(task) -> tuple[str | None, str | None]:
    """The same model/provider pair used for admission and worker argv."""
    if not task.model_override:
        return None, None
    if task.provider_override:
        return task.model_override, task.provider_override
    provider, separator, model = task.model_override.partition("/")
    if separator and model and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", provider):
        return model, provider
    return task.model_override, None


def names_seat(task) -> bool:
    """Whether the task's own route (not its profile's default) names one subscription seat."""
    route = pool_route(model_override(task)[1])
    return route is not None and route[1] is not None


def configured_probes() -> dict:
    from hermes_cli.config import load_config

    try:
        probes = load_config().get("kanban", {}).get("provider_health_probes", {})
        return probes if isinstance(probes, dict) else {}
    except Exception:
        return {}


def configured_min_eligible() -> int:
    from hermes_cli.config import load_config
    try:
        value = int(load_config().get("kanban", {}).get("provider_health_min_eligible", 1))
        return max(1, value)
    except (TypeError, ValueError, AttributeError):
        return 1


def configured_pool_shed() -> list[tuple[int, int]]:
    """``kanban.pool_shed``: ``[{below_eligible: N, max_priority: P}, ...]``.

    While a claude relay pool reports fewer than N eligible subs, a card of
    priority <= P on that pool is routed to the first NON-pool rung of its
    profile's fallback chain (t_9038e9f3; Ace: an exhausted seat means use the
    other vendor's seat, never a top-up, never a worker cap). Shedding only
    re-routes: with no non-pool rung the card is admitted on its own route.
    Returned sorted by threshold; malformed rows are dropped; absent = [] (off).
    """
    from hermes_cli.config import load_config
    try:
        rows = load_config().get("kanban", {}).get("pool_shed") or []
    except Exception:
        return []
    out = []
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            n, prio = row.get("below_eligible"), row.get("max_priority")
            if type(n) is int and type(prio) is int and n > 0:
                out.append((n, prio))
    return sorted(out)


def shed_priority(tiers, eligible) -> int | None:
    """Highest ``max_priority`` among tiers whose threshold ``eligible`` is under; None = no shed."""
    if eligible is None:
        return None
    hit = [prio for n, prio in tiers if eligible < n]
    return max(hit) if hit else None


def configured_pool_spawns_per_eligible() -> int:
    """Per-tick spawns per eligible sub; zero restores unlimited admission."""
    from hermes_cli.config import load_config
    try:
        value = load_config().get("kanban", {}).get("pool_spawns_per_eligible", 2)
        if type(value) is int and value >= 0:
            return value
    except (TypeError, AttributeError):
        pass
    return 2


def pool_budget_eligible(provider, probes: dict, cache: dict, pool_urls: dict,
                         *, box_health: bool = True):
    """Known capacity of the serving pool; None means unknown (fail open).

    Pinned routes spend one subscription, not the relay's aggregate count.
    Only a valid relay probe with a numeric eligible_count budgets pooled
    routes. Explicit provider probes take precedence as in capped_provider.
    """
    route = pool_route(provider)
    if route is None:
        return None
    url = (probes or {}).get(provider)
    # Only a VALID explicit probe bypasses the pinned-route health signals;
    # an empty/malformed one must not skip them (and read as unknown).
    if route[1] is not None and not _valid_url(url):
        relay_url = (pool_urls or {}).get(route[0])
        relay = _fetch(relay_url, cache, provider) if _valid_url(relay_url) else None
        if relay is not None:
            return 1
        if box_health:
            box_url = box_health_url(route[1])
            if box_url is not None and _fetch(box_url, cache, provider) is not None:
                return 1
        return None  # Neither health signal was reachable: fail open.
    if url is None:
        url = (pool_urls or {}).get(route[0])
    if not _valid_url(url):
        return None
    data = _fetch(url, cache, provider)
    if data is None:
        return None
    eligible = data.get("eligible_count")
    if type(eligible) not in (int, float) or not (0 <= eligible < float("inf")):
        return None
    return int(eligible)


def configured_pool_relay_capacity() -> bool:
    """``kanban.pool_relay_capacity`` (default True): cap relay-family admissions
    at the relay's own free turn slots. Non-bool -> default."""
    from hermes_cli.config import load_config
    try:
        value = load_config().get("kanban", {}).get("pool_relay_capacity", True)
    except Exception:
        return True
    return value if isinstance(value, bool) else True


def _num(value) -> bool:
    return type(value) in (int, float) and 0 <= value < float("inf")


# Short-TTL cache of good relay /health reads, shared across ticks (t_bde7653d):
# url -> (monotonic read time, body, relay family). Only readable bodies are
# cached, so an unreadable relay is re-probed every tick. An admission on the
# family drops its entry (forget_relay_health), so a later tick or board never
# reuses a body that predates turns this process just placed.
_RELAY_HEALTH_TTL_S = 5.0
_RELAY_HEALTH_CACHE: dict[str, tuple[float, dict, str]] = {}
_RELAY_UNREADABLE_LOG_EVERY_S = 60.0
_RELAY_UNREADABLE_LOGGED: dict[str, float] = {}


def _relay_health(url: str, cache: dict, provider, family: str):
    now = time.monotonic()
    hit = _RELAY_HEALTH_CACHE.get(url)
    if hit is not None and now - hit[0] < _RELAY_HEALTH_TTL_S:
        cache.setdefault(url, hit[1])
        return hit[1]
    fresh = url not in cache  # False = this tick's body, maybe pre-admission
    data = _fetch(url, cache, provider)
    if data is not None and fresh:
        _RELAY_HEALTH_CACHE[url] = (now, data, family)
    return data


def forget_relay_health(pool) -> None:
    """Drop the TTL-cached /health of relay family ``pool`` after an admission.

    The tick that admitted still counts it in ``admitted_this_tick``; the next
    tick (or another board's tick) re-reads the relay so its ``active_turns``
    includes the new worker instead of a pre-admission body.
    """
    for url in [u for u, hit in _RELAY_HEALTH_CACHE.items() if hit[2] == pool]:
        _RELAY_HEALTH_CACHE.pop(url, None)


def _eligible_seat_capacity(data: dict) -> int | None:
    """Summed turn cap of the relay's ELIGIBLE seats, or None when not published.

    ``max_inflight`` (source ``box_capacity``) sums the box caps of every seat,
    exhausted ones included (live 11-04: 144 = 24 seats x 6 with 4 eligible),
    so it overstates what the relay can actually serve. ``eligible_count`` 0
    is 0 capacity whatever else the body says.
    """
    if data.get("eligible_count") == 0:
        return 0
    keys, seats = data.get("eligible_keys"), data.get("seats")
    if not (isinstance(keys, list) and isinstance(seats, dict)):
        return None
    if not all(isinstance(k, str) for k in keys):
        return None  # malformed key list: no seat figure, never a TypeError
    keys = list(dict.fromkeys(keys))  # a repeated key is one seat, not two
    caps = [seats[k].get("cap") if isinstance(seats.get(k), dict) else None
            for k in keys]
    if not all(_num(c) for c in caps):
        return None
    return sum(int(c) for c in caps)


def relay_free_slots(provider, probes: dict, cache: dict, pool_urls: dict) -> dict | None:
    """Free turn slots on the relay that serves ``provider`` (t_6b917840, t_bde7653d).

    free = min(max_inflight, summed cap of the ELIGIBLE seats) - active_turns;
    a relay-published numeric ``free`` is also capped by the eligible-seat
    figure. Spent seats (exhausted / capped_quota) are never counted as free.
    An unreadable /health adds no ceiling (dispatch falls back to the slot
    count) and logs a WARNING, so a dead relay probe never blocks dispatch
    forever. None = no ceiling: not a relay-family route, probe disabled, an
    unreadable relay, or a relay that answers without the figures.
    """
    route = pool_route(provider)
    if route is None or route[1] is not None:
        return None
    url = (probes or {}).get(provider)
    if url is None:
        url = (pool_urls or {}).get(route[0])
    if not _valid_url(url):
        return None
    data = _relay_health(url, cache, provider, route[0])
    if data is None:
        now = time.monotonic()
        last = _RELAY_UNREADABLE_LOGGED.get(url)
        if last is None or now - last >= _RELAY_UNREADABLE_LOG_EVERY_S:
            _RELAY_UNREADABLE_LOGGED[url] = now
            _log.warning(
                "PHASE=kanban_relay_capacity_unreadable provider=%s url=%s: relay /health "
                "unreadable; relay ceiling OFF, admissions fall back to the slot count",
                provider, url)
        return None
    active = data.get("active_turns")
    seat_cap = _eligible_seat_capacity(data)
    seat_free = seat_cap
    if seat_cap is not None and _num(active):
        seat_free = max(0, seat_cap - int(active))
    if _num(data.get("free")):
        free = int(data["free"])
        out = {"free": free if seat_free is None else min(free, seat_free)}
    else:
        cap = data.get("max_inflight")
        if not (_num(cap) and _num(active)):
            return None if seat_free is None else {"free": seat_free, "seat_cap": seat_cap}
        out = {"free": max(0, int(cap) - int(active)), "max_inflight": int(cap),
               "active_turns": int(active), "eligible": data.get("eligible_count")}
        if seat_free is not None:
            out["free"] = min(out["free"], seat_free)
    if seat_cap is not None:
        out["seat_cap"] = seat_cap
    return out


def effective_provider(task) -> str | None:
    _, provider = model_override(task)
    if provider:
        return provider
    from hermes_cli.config import load_config
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    try:
        from hermes_cli.profiles import resolve_profile_env  # unimportable = unknown provider, not a dead tick
        home = resolve_profile_env(task.assignee)
        token = set_hermes_home_override(home)
        try:
            # Once per profile and dispatcher tick (t_64d384ee). A read that raised is not kept.
            model = route_memo("profile_model_section", home, lambda: load_config().get("model", {}))
            return model.get("provider") if isinstance(model, dict) else None
        finally:
            reset_hermes_home_override(token)
    except (Exception, ConfigBackendUnavailable):  # the latter is a SystemExit: it would end the tick
        return None


def _fetch(url: str, cache: dict, provider):
    """Parsed ``/health`` JSON for ``url`` (once per tick), or None on failure."""
    if url not in cache:
        cache[url] = None
        try:
            with urllib.request.urlopen(url, timeout=_PROBE_TIMEOUT_SECONDS) as response:
                data = json.loads(response.read(_MAX_HEALTH_BYTES))
            cache[url] = data if isinstance(data, dict) else None
            if cache[url] is None:
                _note_probe_state(url, provider, "unreachable", "non-object body")
        except Exception as exc:
            # A failed/unknown probe is not evidence of a capped account.
            _note_probe_state(url, provider, "unreachable", f"{type(exc).__name__}: {exc}")
    return cache[url]


def _reset_at(data: dict):
    reset_at = data.get("reset_at", data.get("soonest_exhausted_reset"))
    return reset_at if type(reset_at) in (int, float, str) else None


def _valid_url(url) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://"))


# Fable-class model families when the relay /health does not state them (a relay older than
# claude-pool t_7aee352b). The relay's ``fable_reserve.fable_class_families`` is the source.
_DEFAULT_FABLE_CLASS_FAMILIES = ("claude-fable", "claude-mythos")


def _is_fable_class(model, data: dict | None) -> bool:
    """Whether ``model`` (a slot or id) is Fable-class by the relay's own list (R2: Mythos too)."""
    reserve = (data or {}).get("fable_reserve")
    fams = reserve.get("fable_class_families") if isinstance(reserve, dict) else None
    if not (isinstance(fams, list) and fams and all(isinstance(f, str) and f for f in fams)):
        fams = _DEFAULT_FABLE_CLASS_FAMILIES
    try:
        from hermes_cli.model_registry import slot_resolve
        resolved = str(slot_resolve(str(model or "").strip())[0] or model or "")
    except Exception:
        resolved = str(model or "")
    return resolved.startswith(tuple(fams))


def _withheld_for_fable(data: dict, sub: str, model) -> bool:
    """Whether the relay's seat table withholds ``sub`` from ``model`` (``fable_enforced_keys``)."""
    keys = data.get("fable_enforced_keys")
    return bool(model) and isinstance(keys, list) and sub in keys and not _is_fable_class(model, data)


# How long :func:`seat_fable_reserved` keeps a relay's seat table. A reservation lasts hours.
_SEAT_TABLE_TTL_S = 60.0
_SEAT_TABLES: dict[str, tuple[float, dict | None]] = {}


def seat_fable_reserved(provider, model) -> bool:
    """Whether ``provider`` is a one-seat lane whose seat answers ``fable_reserved`` for ``model``.

    Read from the family relay's ``/health`` seat table, kept :data:`_SEAT_TABLE_TTL_S`; the seat itself
    is never asked. A pool is never reserved (its relay picks another seat); an unread table is no evidence.
    """
    route = pool_route(provider)
    if route is None or route[1] is None:
        return False
    url = configured_pool_health_urls().get(route[0])
    if not _valid_url(url):
        return False
    now = time.monotonic()
    read_at, data = _SEAT_TABLES.get(url, (None, None))
    if read_at is None or now - read_at >= _SEAT_TABLE_TTL_S:
        data = _fetch(url, {}, provider)
        _SEAT_TABLES[url] = (now, data)
    return data is not None and _withheld_for_fable(data, route[1], model)


def _worker_model(task):
    """The model the worker RUNS for the card's stored pin: resolved through the assignee
    profile's own aliases, as worker startup does (Prism 64500228eca7)."""
    pin = getattr(task, "model_override", None)
    if not pin:
        return None
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.model_policy import assignee_pinned_model

    try:
        return assignee_pinned_model(getattr(task, "assignee", None), pin) or pin
    except ConfigBackendUnavailable:  # a SystemExit: it would end the tick; the flagship gate defers the card
        return pin


def _pinned_sub_capped(provider, sub: str, relay_url, cache: dict, box_health: bool,
                       model=None):
    """Held only on positive evidence that THIS sub is out of quota.

    1. its family relay lists it ``exhausted`` / ``capped_quota``;
    2. else its own box bridge reports a current ``rejected`` usage window.
    The relays track only the subs they pool (live 2026-09-24: 82.8% of
    pinned-lane closes were on subs no relay lists), so (2) is what covers
    most pinned lanes (Argus r2 G2). Every probe failure fails OPEN.

    t_7aee352b R1: a sub the relay withholds for its Fable reservation
    (``fable_enforced_keys``) answers ``fable_reserved`` for a non-Fable
    ``model``; the dispatcher never waits on it (the card moves on).
    """
    data = _fetch(relay_url, cache, provider) if _valid_url(relay_url) else None
    if data is not None:
        if _withheld_for_fable(data, sub, model):
            _note_probe_state(relay_url, provider, "capped",
                              f"{sub} in fable_enforced_keys", scope=sub)
            return {"reason": "fable_reserved", "provider": provider, "sub": sub,
                    "reset_at": None}
        listed = [f for f in _SUB_EXHAUSTED_FIELDS
                  if isinstance(data.get(f), list) and sub in data[f]]
        if listed:
            _note_probe_state(relay_url, provider, "capped",
                              f"{sub} in {'/'.join(listed)}", scope=sub)
            return {"reason": "provider_capped", "provider": provider, "sub": sub,
                    "reset_at": _reset_at(data)}
        _note_probe_state(relay_url, provider, "ok", scope=sub)
    if not box_health:
        return None
    box_url = box_health_url(sub)
    if box_url is None:
        return None
    box = _fetch(box_url, cache, provider)
    if box is None:
        return None
    rejected = _box_rejection(box, time.time())
    if rejected is not None:
        _note_probe_state(box_url, provider, "capped",
                          f"{sub} usage_limits.{rejected[0]} rejected", scope=sub)
        return {"reason": "provider_capped", "provider": provider, "sub": sub,
                "window": rejected[0], "reset_at": rejected[1]}
    _note_probe_state(box_url, provider, "ok", scope=sub)
    return None


def capped_provider(
    task, probes: dict, cache: dict, *, min_eligible: int = 1,
    pool_urls: dict | None = None, box_health: bool = True,
) -> dict | None:
    if not probes and not pool_urls:
        return None
    provider = effective_provider(task)
    url = (probes or {}).get(provider)
    if url is None and pool_urls:
        # No explicit probe: ask the pool that actually SERVES this provider.
        route = pool_route(provider)
        if route is not None:
            if route[1] is not None:
                return _pinned_sub_capped(
                    provider, route[1], pool_urls.get(route[0]), cache, box_health,
                    model=_worker_model(task))
            url = pool_urls.get(route[0])
    if not _valid_url(url):
        return None
    data = _fetch(url, cache, provider)
    if data is None:
        return None
    if (
        (type(data.get("eligible_count")) in (int, float)
         and 0 <= data["eligible_count"] < min_eligible)
        or data.get("status") == "all_capped"
    ):
        _note_probe_state(url, provider, "capped",
                          f"eligible={data.get('eligible_count')} < {min_eligible}")
        return {"reason": "provider_capped", "provider": provider, "reset_at": data.get("reset_at")
                if type(data.get("reset_at")) in (int, float, str) else None}
    _note_probe_state(url, provider, "ok")
    return None


def available_profile_fallback(
    task, probes: dict, cache: dict, *, min_eligible: int = 1,
    pool_urls: dict | None = None, skip_pools=frozenset(), box_health: bool = True,
    budget_available=None, skip_providers=frozenset(), skipped: list | None = None,
    non_pool_only: bool = False,
) -> tuple[str, str] | None:
    """Pick a healthy configured profile rung without changing the task row.

    Each rung is judged on ITS OWN serving pool (``capped_provider``), and a
    rung whose ``pool_key`` is in ``skip_pools`` (an open rate-limit circuit)
    or whose provider is in ``skip_providers`` (credential cooldown) is never
    chosen. When ``skipped`` is a list, every rejected rung is appended to it
    as ``{"provider", "model", "reason"}`` so the caller can say why.
    ``non_pool_only`` (the pool-shed path) skips every claude-pool rung.
    """
    def _skip(provider, model, reason):
        if skipped is not None:
            skipped.append({"provider": provider, "model": model, "reason": reason})

    from hermes_cli.config import load_config
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.profiles import resolve_profile_env
    from hermes_constants import get_hermes_home, set_hermes_home_override, reset_hermes_home_override

    try:
        token = set_hermes_home_override(resolve_profile_env(task.assignee))
        try:
            chain = route_memo("profile_fallback_chain", get_hermes_home(), lambda: get_fallback_chain(load_config()))
        finally:
            reset_hermes_home_override(token)
    except (Exception, ConfigBackendUnavailable):  # the latter is a SystemExit: it would end the tick
        return None
    from types import SimpleNamespace
    for rung in chain:
        provider, model = rung.get("provider"), rung.get("model")
        if not isinstance(provider, str) or not isinstance(model, str) or not provider or not model:
            continue
        if provider == effective_provider(task):
            continue
        if non_pool_only and pool_route(provider) is not None:
            _skip(provider, model, "pool_shed")
            continue
        if skip_pools and pool_key(provider) in skip_pools:
            _skip(provider, model, "rate_limit_circuit")
            continue
        if skip_providers and provider.strip().lower() in skip_providers:
            _skip(provider, model, "credential_cooldown")
            continue
        if budget_available is not None and not budget_available(provider):
            _skip(provider, model, "pool_budget")
            continue
        candidate = SimpleNamespace(
            model_override=model, provider_override=provider, assignee=task.assignee,
        )
        if capped_provider(
            candidate, probes, cache, min_eligible=min_eligible, pool_urls=pool_urls,
            box_health=box_health,
        ) is None:
            return model, provider
        _skip(provider, model, "provider_capped")
    return None
