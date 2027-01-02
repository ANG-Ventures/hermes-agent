"""Hot-path glue for the Phase 2 fallback policy (spec rev12 §4.1-4.3, §4.8).

``agent/fallback_policy.py`` holds the policy; this module adapts it to a live
agent so the shared hot-path files (``chat_completion_helpers``,
``agent_runtime_helpers``, ``gateway/run.py``) only carry one-line calls:

* :func:`pre_failover` / :func:`post_failover` — class-gated quota gate and
  legacy arm, the sticky writer and the mid-turn ``fallback_failed`` return;
* :func:`restore_allowed` — THE one reader of ``_rate_limited_until`` and the
  sticky store for the restore / chain-refresh gates (``probe`` form per site);
* :func:`on_primary_return` — ``record_return`` + the ``recovery`` row fields;
* :func:`note_success` — ``last_primary_call_epoch``/seat and the fallback-side
  write-through;
* :func:`resume_sticky_fallback` / :func:`decide_rebuild_for_agent` — the
  gateway pre-run construction decision;
* config: ``fallback.sticky_policy`` (default true; false purges the table),
  ``model.announce_seat_names`` (default true).

Everything here is best-effort (I3): a store / DB / config failure never
raises into a turn; it degrades to today's behaviour.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, NamedTuple, Optional, Tuple

import hermes_time

from agent import fallback_policy as fp
from agent import fallback_sticky_store as fss
from agent.fallback_sticky_store import StickyKey, StickyState
from agent.route_reasons import failover_phrase

logger = logging.getLogger(__name__)

PRIMARY_NOTE_MIN_INTERVAL_S = 30.0

_purge_lock = threading.Lock()
_purged = False
_note_lock = threading.Lock()
_last_primary_note: Dict[StickyKey, Tuple[float, Optional[str]]] = {}


# ── config ────────────────────────────────────────────────────────────────

def _raw_config() -> Dict[str, Any]:
    try:
        # Same reader as the announce gates (model.announce_*), so one config
        # source (and one test seam) governs the whole route-change path.
        from hermes_cli.config import read_raw_config

        cfg = read_raw_config() or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def sticky_policy_enabled() -> bool:
    """``fallback.sticky_policy`` (default true, §7). The first ``false`` seen by
    this process purges the profile's ``fallback_sticky`` table (rollback,
    §4.2): flipping back must not revive days-old quota rows."""
    global _purged
    fb = _raw_config().get("fallback")
    enabled = True
    if isinstance(fb, dict) and "sticky_policy" in fb:
        enabled = bool(fb.get("sticky_policy"))
    if enabled:
        with _purge_lock:
            _purged = False
        return True
    with _purge_lock:
        if not _purged:
            _purged = True
            try:
                store().purge()
            except Exception:  # noqa: BLE001
                logger.warning("fallback_sticky purge on sticky_policy=false failed",
                               exc_info=True)
    return False


def warm_refusal_arm(key: StickyKey) -> bool:
    """Warm-seat spec §5 P3 A/B: ``fallback.warm_refusal_ab_pct`` (default 50)
    of sessions, hashed on the lineage root (stable across compaction)."""
    fb = _raw_config().get("fallback")
    pct: Any = fp.WARM_REFUSAL_AB_PCT_DEFAULT
    if isinstance(fb, dict) and "warm_refusal_ab_pct" in fb:
        pct = fb.get("warm_refusal_ab_pct")
    return fp.warm_refusal_arm(key.lineage_root, pct)


def local_relay_restart_wait_s() -> float:
    """``fallback.local_relay_restart_wait_s`` (default 20): how long a
    connection error on a loopback relay waits for the port to come back
    before it counts toward the conn-fallback policy. ``0`` disables."""
    from agent.retry_utils import LOCAL_RELAY_RESTART_WAIT_DEFAULT_S

    fb = _raw_config().get("fallback")
    val: Any = LOCAL_RELAY_RESTART_WAIT_DEFAULT_S
    if isinstance(fb, dict) and "local_relay_restart_wait_s" in fb:
        val = fb.get("local_relay_restart_wait_s")
    try:
        return max(float(val), 0.0)
    except (TypeError, ValueError):
        return LOCAL_RELAY_RESTART_WAIT_DEFAULT_S


def relay_drain_wait_s() -> float:
    """``fallback.relay_drain_wait_s`` (default 300, see
    ``retry_utils.RELAY_DRAIN_WAIT_DEFAULT_S``): how long a relay deploy-drain
    503 is waited out on the SAME model before the fallback chain. ``0``
    disables."""
    from agent.retry_utils import RELAY_DRAIN_WAIT_DEFAULT_S

    fb = _raw_config().get("fallback")
    val: Any = RELAY_DRAIN_WAIT_DEFAULT_S
    if isinstance(fb, dict) and "relay_drain_wait_s" in fb:
        val = fb.get("relay_drain_wait_s")
    try:
        return max(float(val), 0.0)
    except (TypeError, ValueError):
        return RELAY_DRAIN_WAIT_DEFAULT_S


def relay_door_wait_s() -> float:
    """``fallback.relay_door_wait_s`` (default 90, see ``retry_utils.RELAY_DOOR_WAIT_DEFAULT_S``):
    how long a lane door 503 (hop front) is waited out on the SAME route. ``0`` disables."""
    from agent.retry_utils import RELAY_DOOR_WAIT_DEFAULT_S

    fb = _raw_config().get("fallback")
    val: Any = RELAY_DOOR_WAIT_DEFAULT_S
    if isinstance(fb, dict) and "relay_door_wait_s" in fb:
        val = fb.get("relay_door_wait_s")
    try:
        return max(float(val), 0.0)
    except (TypeError, ValueError):
        return RELAY_DOOR_WAIT_DEFAULT_S


class RelayWaitClock(NamedTuple):
    """Same-route wait episode: the current refusal kind, when its stretch began, and the
    seconds already spent on each kind in earlier stretches."""

    kind: str
    since: float
    spent: Tuple[Tuple[str, float], ...] = ()


def relay_wait_clock(*, door: bool, clock: Optional[RelayWaitClock],
                     now: float) -> Tuple[RelayWaitClock, float]:
    """``(clock, waited_s)`` for a same-route wait. Each refusal kind (``drain`` / ``door``)
    keeps its own clock for the whole episode: a kind change banks the stretch just ended on
    the old kind and resumes the new kind's clock (zero the first time). ``waited_s`` is the
    new kind's total, so the episode ends by the two budgets combined and each kind gets its
    budget once (a relay deploy is drain refusals, then the door's 503; Prism P2 3e8d206c539a
    t_3fc72d31, eb7c2006a4f3 t_a0adc74a)."""
    new_kind = "door" if door else "drain"
    if clock is None:
        return RelayWaitClock(new_kind, now), 0.0
    spent = dict(clock.spent)
    if clock.kind == new_kind:
        return clock, spent.get(new_kind, 0.0) + (now - clock.since)
    spent[clock.kind] = spent.get(clock.kind, 0.0) + (now - clock.since)
    return RelayWaitClock(new_kind, now, tuple(sorted(spent.items()))), spent.get(new_kind, 0.0)


def relay_same_route_wait(*, door: bool, raw_retry_after: Any, waited_s: float) -> Optional[float]:
    """Seconds to sleep before re-trying the SAME route on a relay deploy drain (``door`` False)
    or a lane door 503 (``door`` True); None when that wait's budget is spent. One mechanism
    (``retry_utils.relay_drain_wait``) for the main loop, the auxiliary client and LCM."""
    from agent.retry_utils import relay_door_poll_s, relay_drain_wait

    if door:
        return relay_drain_wait(raw_retry_after=relay_door_poll_s(raw_retry_after),
                                waited_s=waited_s, max_wait_s=relay_door_wait_s())
    return relay_drain_wait(raw_retry_after=raw_retry_after, waited_s=waited_s,
                            max_wait_s=relay_drain_wait_s())


def announce_seat_names() -> bool:
    model = _raw_config().get("model")
    if isinstance(model, dict) and "announce_seat_names" in model:
        return bool(model.get("announce_seat_names"))
    return True


def store() -> fss.StickyStore:
    return fss.default_store()


# ── identity ──────────────────────────────────────────────────────────────

def primary_route(agent: Any) -> Tuple[str, str]:
    rt = getattr(agent, "_primary_runtime", None)
    if isinstance(rt, dict) and rt.get("provider"):
        return str(rt.get("provider") or ""), str(rt.get("model") or "")
    return str(getattr(agent, "provider", "") or ""), str(getattr(agent, "model", "") or "")


def primary_endpoint(agent: Any) -> Optional[str]:
    """The URL the primary dials, from the ``_primary_runtime`` snapshot (the live route may be the
    fallback). None when the snapshot has none: callers use the registry default."""
    rt = getattr(agent, "_primary_runtime", None)
    if not isinstance(rt, dict):
        return None
    url = rt.get("base_url")
    if rt.get("api_mode") == "anthropic_messages":
        url = rt.get("anthropic_base_url") or url
    return str(url) if url else None


def key_for(agent: Any) -> StickyKey:
    p, m = primary_route(agent)
    return StickyKey.build(fss.lineage_root_for_agent(agent), p, m)


def _fork_with_own_chain(agent: Any) -> bool:
    """A persistence-detached fork that brings its own fallback chain: where it moves to is not where the session
    whose id it shares is, so it leaves that session's episode alone."""
    return getattr(agent, "_persist_disabled", False) is True and bool(getattr(agent, "_fallback_chain", None))


def primary_is_chain_fallback(agent: Any, key: StickyKey) -> bool:
    """True when writing ``key`` would record a FALLBACK route of this session
    as a primary. Two shapes:

    * an active episode on the same lineage (another primary) currently has
      this route as its fallback;
    * the agent is a persistence-detached fork (``_persist_disabled``: review
      / btw forks share the parent's session id but are built on the parent's
      LIVE route). Without a chain of its own it may update an existing row,
      never create one; with one it does neither.

    Measured: lineage 20261031_172840_87d0796c holds primary_provider=claude-dtlr
    rows (2026-11-01 02:14 / 04:33) written by review forks of a parent that
    was on its dtlr fallback. The configured chain alone is not the test: a
    same-provider ``/model`` switch keeps its own route in the chain."""
    if _fork_with_own_chain(agent) or (getattr(agent, "_persist_disabled", False) is True and _state(key) is None):
        return True
    want = (key.primary_provider, key.primary_model)
    try:
        keys = store().keys_for_lineage(key.lineage_root)
    except Exception:  # noqa: BLE001 — I3: unreadable store never blocks a write
        return False
    for other in keys:
        if other == key:
            continue
        st = _state(other)
        if (st is not None and st.active
                and fp._norm_pm(st.fallback_provider, st.fallback_model) == want):
            return True
    return False


def on_fallback(agent: Any) -> bool:
    """True when the live route is a fallback, not the primary."""
    if getattr(agent, "_fallback_activated", False) is not True:
        return False
    cur = fp._norm_pm(getattr(agent, "provider", ""), getattr(agent, "model", ""))
    return cur != fp._norm_pm(*primary_route(agent))


def _state(key: StickyKey) -> Optional[StickyState]:
    try:
        return fss.get(key, store())
    except Exception:  # noqa: BLE001 — StoreUnreadable or anything else (I3)
        return None


# ── eligibility (§4.3 Discovery) ─────────────────────────────────────────

def _eligibility_route(agent: Any):
    """Live ``(provider, model, base_url, sid)`` for the primary's ``/eligibility``
    query, or None when the primary is not a relay lane / has no base_url."""
    provider, model = primary_route(agent)
    if not fp.pool_can(provider, "eligibility"):
        return None
    rt = getattr(agent, "_primary_runtime", None) or {}
    base_url = str(rt.get("base_url") or "")
    if not base_url:
        return None
    return provider, model, base_url, str(getattr(agent, "session_id", "") or "")


def _eligibility_fn(agent: Any):
    """At most one ``/eligibility`` GET per turn, relay lanes only. Non-relay
    primaries get None (warm_seat / fallback_failed fail closed).

    The per-agent cache outlives this call and compression rotates
    ``agent.session_id`` on the same agent, so the route (session / model /
    base_url) is resolved at fetch time and is part of the cache key, never
    captured once when the cache is first built."""
    if _eligibility_route(agent) is None:
        return None

    def _fetch():
        route = _eligibility_route(agent)
        if route is None:
            return None
        provider, model, base_url, sid = route
        if fp.pool_can(provider, "session_affinity"):   # the relay knows the session by our header
            return fp.fetch_eligibility(base_url, model=model, session=sid or None)
        return fp.fetch_eligibility(base_url, model=model,
                                    user=f"hermes-sess:{sid}" if sid else None)

    def _cached():
        turn = getattr(agent, "_current_turn_id", None)
        cache = getattr(agent, "_fallback_turn_eligibility", None)
        if not isinstance(cache, fp.TurnEligibility):
            cache = fp.TurnEligibility(_fetch)
            try:
                agent._fallback_turn_eligibility = cache
            except Exception:  # noqa: BLE001
                pass
        # A rotated session/route within the same turn (mid-turn compression)
        # must not reuse the old session's answer either.
        return cache.get((turn, _eligibility_route(agent)))

    return _cached


def context_rejection_fallback_enabled() -> bool:
    """``fallback.context_rejection_fallback`` (default true): leave a route that refuses a request
    as too large far below its window once one compression did not help (t_8a1c8709)."""
    from hermes_cli.config import load_config
    from hermes_cli.config_schema import FallbackSection

    try:
        return FallbackSection.from_config(load_config()).context_rejection_fallback
    except Exception:  # noqa: BLE001 — an unreadable config keeps the default
        logger.debug("context_rejection_fallback read failed", exc_info=True)
        return True


def primary_refused_context(agent: Any) -> bool:
    """This conversation's pinned route already refused it as too large and compression did not help."""
    from agent import context_ceilings as cc

    return (cc.any_refusals() and cc.refused(fss.lineage_root_for_agent(agent), *primary_route(agent))
            and context_rejection_fallback_enabled())


def leave_refused_primary(agent: Any) -> bool:
    """Start the turn on the fallback when the pinned route is remembered as refusing this conversation:
    a rebuilt agent begins on the pinned route (a cached one is held off it by the restore gate). Silent,
    like a sticky resume: the switch was announced when it happened."""
    if not primary_refused_context(agent):
        return False
    if getattr(agent, "_fallback_activated", False) is True:
        # Held off the pinned route with no expiry: a chain an earlier turn walked to its end is open again.
        if agent._fallback_index >= len(agent._fallback_chain):
            agent._fallback_index = 0
        return False
    agent._sticky_resume_in_progress = True
    try:
        moved = bool(agent._try_activate_fallback())
    finally:
        agent._sticky_resume_in_progress = False
    if not moved:  # nothing else can serve: the pinned route gets the turn, with its chain intact
        agent._fallback_index = 0
    return moved


def _primary_capacity_hold(agent: Any) -> Optional[str]:
    """The refusal reason when the primary's relay states it has no capacity for the
    primary model (every Fable seat's allowance used up, or no seat eligible), else None.

    2026-11-13: a session fell back off claude-dtlr/claude-fable-5-2 after 600 s of
    silence and the next turn "recovered" straight back to it while 23 of 25 seats had
    no Fable allowance left, so every turn looped dtlr -> btpr -> alr -> dtlr."""
    if primary_refused_context(agent):
        return "context: the pinned route refused this conversation as too large"
    provider, model = primary_route(agent)
    rt = getattr(agent, "_primary_runtime", None) or {}
    base_url = str(rt.get("base_url") or "") if isinstance(rt, dict) else ""
    try:
        # Every pool relay face (alr, dtlr, btpr, bpr ...), not only the /eligibility
        # warm-seat lanes: dtlr has no seat signal, so without this its episodes
        # returned on the ``transient`` branch the moment the cooldown passed.
        # Pooled faces only: the hold reads the POOL's seats, a pinned face serves one seat.
        from agent.fork_ext.relay_headers import pooled_capability_face
        if not pooled_capability_face(provider) or not base_url or not model:
            return None
        from agent.fork_ext.relay_capacity import capacity_phrase, exhausted, model_capacity
        cap = model_capacity(base_url, model)
        if not exhausted(cap):
            return None
        return f"relay: no capacity for {model} ({capacity_phrase(cap) or 'no seat eligible'})"
    except Exception:  # noqa: BLE001 — unknown is never a hold
        logger.debug("relay capacity hold check failed", exc_info=True)
        return None


def _bench_fn(agent: Any, key: StickyKey, now: float):
    if not fp.is_direct_pin(key.primary_provider):
        return None
    rt = getattr(agent, "_primary_runtime", None) or {}
    fp_token = fp.token_fingerprint(rt.get("api_key") if isinstance(rt.get("api_key"), str) else None)
    return lambda: fp.direct_pin_benched(store(), key, now, token_fp=fp_token or None)


# ── the one restore reader ────────────────────────────────────────────────

def restore_allowed(agent: Any, *, probe: bool, now: Optional[float] = None) -> fp.Decision:
    """§4.2 "one restore predicate": ``max(sticky.until, _rate_limited_until)``
    plus the §4.3 branches. ``probe=False`` does no network I/O (chain
    refresh); ``probe=True`` adds ``warm_seat`` (turn boundary). The only
    reader of ``_rate_limited_until`` outside its writer."""
    rl_until = getattr(agent, "_rate_limited_until", 0) or 0
    if rl_until > hermes_time.deadline_clock():  # the clock its writers use (fallback_cooldown)
        return fp.Decision(False, None, "cooldown")
    if probe:
        # Whatever ended the primary's last turn (a stall cut, a quota refusal, no
        # sticky episode at all): never return to a model the relay says it cannot serve.
        held = _primary_capacity_hold(agent)
        if held:
            return fp.Decision(False, None, held)
    if not sticky_policy_enabled():
        return fp.Decision(True, None, "sticky_policy off")
    now = time.time() if now is None else now
    key = key_for(agent)
    state = _state(key)
    try:
        return fp.restore_allowed(
            state, now, probe=probe,
            live_session_id=str(getattr(agent, "session_id", "") or "") or None,
            primary_provider=key.primary_provider,
            primary_endpoint=primary_endpoint(agent),
            eligibility=_eligibility_fn(agent) if probe else None,
            direct_pin_benched=_bench_fn(agent, key, now) if probe else None,
            refusal_arm=warm_refusal_arm(key) if probe else False,
        )
    except Exception:  # noqa: BLE001
        logger.debug("restore_allowed failed open", exc_info=True)
        return fp.Decision(True, None, "policy error (fail open)")


def on_primary_return(agent: Any, decision: Optional[fp.Decision],
                      now: Optional[float] = None) -> Dict[str, Any]:
    """After a successful restore: ``record_return`` and the recovery row's
    policy fields (empty dict when no sticky episode was active)."""
    if decision is None or not decision.branch:
        return {}
    try:
        now = time.time() if now is None else now
        key = key_for(agent)
        state = _state(key)
        if state is None or not state.active:
            return {}
        row = fp.recovery_row(state, decision, now,
                              live_session_id=str(getattr(agent, "session_id", "") or "") or None)
        fp.record_return(store(), key, now, decision.branch)
        return row
    except Exception:  # noqa: BLE001
        logger.debug("sticky return bookkeeping failed", exc_info=True)
        return {}


# ── failover ──────────────────────────────────────────────────────────────

class FailoverPlan(NamedTuple):
    cls: str
    window: Optional[str]
    skip_quota_gate: bool
    skip_legacy_arm: bool
    returned: bool = False
    retry_after_s: Optional[float] = None
    stated_reset_s: Optional[float] = None


LEGACY_PLAN = FailoverPlan("unclassified", None, False, False)


def _pending(agent: Any) -> Dict[str, Any]:
    p = getattr(agent, "_pending_fallback_error", None)
    return p if isinstance(p, dict) else {}


def failure_class(agent: Any, reason: Any) -> Tuple[str, Optional[str]]:
    """§4.1 class of the failing call (peeked, not consumed) after the
    direct-pin rule (``fp.lane_class``)."""
    from agent import fallback_events as fbe

    cls = fbe.pending_trigger_class(agent)
    if cls is None:
        cls = "refusal" if getattr(reason, "value", reason) == "content_policy_blocked" else "unclassified"
    return fp.lane_class(cls, getattr(agent, "provider", ""), _pending(agent).get("text"))


def pre_failover(agent: Any, reason: Any,
                 error_context: Optional[Dict[str, Any]] = None) -> FailoverPlan:
    """Top of ``try_activate_fallback``. Never raises (legacy plan on error)."""
    try:
        if not sticky_policy_enabled():
            return LEGACY_PLAN
        cls, window = failure_class(agent, reason)
        now = time.time()
        pend = _pending(agent)
        ra = None
        try:
            ra = float((pend.get("headers") or {}).get("retry-after"))
        except (TypeError, ValueError):
            ra = None
        reset = fp.stated_reset_from_context(error_context, now)
        if reset is None:
            reset = fp.parse_stated_reset_s(pend.get("text"), now)
        window = fp.ceiling_window(window, pend.get("headers"))
        if (reset is None and cls == "quota_model" and ra and ra > 0
                and (pend.get("headers") or {}).get("x-relay-error-class") == "quota_model"):
            # t_aa698edc: the relay's quota_model Retry-After IS the model's
            # earliest real reset (claude-pool spec D2); bench until then.
            reset = ra
        # §4.1 plumbing: apply_quota_gate AND the legacy arm block are gated
        # on class; only quota_model / rate_upstream / refusal / unclassified
        # reach their old behaviour.
        skip = fp.skips_quota_gate(cls)
        plan = FailoverPlan(cls, window, skip,
                            fp.skips_legacy_arm(cls, getattr(agent, "provider", "")), False, ra, reset)
        if on_fallback(agent):
            key = key_for(agent)
            state = _state(key)
            # The relay's capacity answer for the primary model is read in one place,
            # _primary_capacity_hold, at each gate that can put a session back on it.
            if state is not None and state.active and not _primary_capacity_hold(agent):
                d = fp.fallback_failed_allowed(
                    state, cls, now, primary_provider=key.primary_provider,
                    eligibility=_eligibility_fn(agent),
                    direct_pin_benched=_bench_fn(agent, key, now))
                if d.allowed:
                    from agent.agent_runtime_helpers import restore_primary_runtime

                    if restore_primary_runtime(agent, _policy_decision=d,
                                               _failed_class=cls):
                        # The fallback's error is spent on this return; it
                        # must not be attributed to a later failover.
                        from agent import fallback_events as fbe

                        fbe.clear_pending(agent)
                        return plan._replace(returned=True)
        return plan
    except Exception:  # noqa: BLE001
        logger.debug("fallback policy pre_failover failed open", exc_info=True)
        return LEGACY_PLAN


def post_failover(agent: Any, plan: FailoverPlan, *, failing: Tuple[Any, Any],
                  fallback: Tuple[Any, Any], fallback_index: Optional[int],
                  cooldown_s: Optional[float] = None) -> Dict[str, Any]:
    """After an entry activated: arm the sticky writer (B1 guard inside
    ``fp.arm_sticky``). Returns the extra failover-row fields."""
    extra = _arm_after_failover(agent, plan, failing=failing, fallback=fallback, fallback_index=fallback_index)
    extra.update(_notice_times(agent, plan, cooldown_s, extra.get("sticky_until_epoch")))
    return extra


def _notice_times(agent: Any, plan: FailoverPlan, cooldown_s: Optional[float],
                  sticky_until: Optional[float]) -> Dict[str, Any]:
    """What the failed call and our own gates say about the return (notice only, not ledger columns).
    ``retry_at`` is the epoch :func:`restore_allowed` waits for: the later of cooldown and sticky."""
    from agent.retry_utils import parse_retry_after_seconds

    out: Dict[str, Any] = {}
    pending = _pending(agent)
    headers = pending.get("headers") or {}
    after = parse_retry_after_seconds(headers.get("retry-after"))
    if after:
        out["retry_after_s"] = after
        # On its own quota classes the relay's Retry-After IS the reset (claude-pool spec D2).
        out["relay_states_reset"] = headers.get("x-relay-error-class") in fp.RELAY_QUOTA_CLASSES
    out["reset_is_retry_hint"] = bool(pending.get("reset_is_retry_hint"))
    if plan.stated_reset_s:
        out["stated_reset_s"] = plan.stated_reset_s
    retry_at = max(time.time() + cooldown_s if cooldown_s else 0.0, sticky_until or 0.0)
    if retry_at:
        out["retry_at"] = retry_at
    return out


def sticky_away(agent: Any) -> Optional[Dict[str, Any]]:
    """The ``away`` fields (fallback_cause.away_fields) of a session rebuilt on its stored fallback,
    whose agent never saw the failure itself. None without an active episode."""
    state = _state(key_for(agent))
    if state is None or not state.active or not state.cls:
        return None
    why = failover_phrase(state.cls) or fp.BUDGET_CUT_HEAD
    return {"why": why, "cause": why, "reset_at": None, "retry_at": state.until_epoch}


def _arm_after_failover(agent: Any, plan: FailoverPlan, *, failing: Tuple[Any, Any],
                        fallback: Tuple[Any, Any], fallback_index: Optional[int]) -> Dict[str, Any]:
    extra: Dict[str, Any] = {}
    if plan is LEGACY_PLAN or plan.cls not in fp.STICKY_CLASSES:
        return extra
    try:
        key = key_for(agent)
        if not key.lineage_root:
            return extra  # no session identity: nothing to key the episode on
        if primary_is_chain_fallback(agent, key):
            logger.warning("sticky arm skipped: %s/%s is a fallback route of this session, "
                           "not its primary", key.primary_provider, key.primary_model)
            return extra
        from agent import fallback_events as fbe

        pend = _pending(agent)
        state = fp.arm_sticky(
            store(), key, cls=plan.cls, now=time.time(), failing=failing,
            fallback=fallback, fallback_index=fallback_index,
            stated_reset_s=plan.stated_reset_s, retry_after_s=plan.retry_after_s,
            window=plan.window,
            credit_code=fbe.credit_lane_code(pend.get("body"), pend.get("text")))
        if state is not None:
            extra["sticky_until_epoch"] = state.until_epoch
            extra["cooldown_s"] = max(0.0, state.until_epoch - time.time())
        else:
            fp.advance_sticky_fallback(
                store(), key, cls=plan.cls, now=time.time(), failing=failing,
                fallback=fallback, fallback_index=fallback_index)
    except Exception:  # noqa: BLE001
        logger.debug("sticky arm failed (best-effort)", exc_info=True)
    return extra


def same_error_on_failover(agent: Any, *, failing: Tuple[Any, Any], cls: Optional[str] = None,
                           now: Optional[float] = None) -> Dict[str, Any]:
    """Same-error re-failover backoff (t_7f2ced0d). Call on every failover
    BEFORE the ledger row consumes the pending error, with the route that
    FAILED (the agent has already swapped to the fallback). Only a failure of
    the PRIMARY route reads or writes the episode: a fallback-chain walk
    (fallback #1 failing too) must neither clobber it nor count as a repeat.
    When this failover repeats the previous primary failover's route and
    ``err_hash`` within ``SAME_ERR_RETURN_WINDOW_S`` of a primary return,
    return the rider fields for the row, including ``same_err_backoff_s``:
    the caller (``try_activate_fallback``, the one writer of
    ``_rate_limited_until``) benches the primary for that long. Else ``{}``.
    A pin the relay refused for capacity (``cls`` pool_pressure) is never benched here: its
    sticky cooldown (at most 5.5 min: the 5 min ceiling times the 1.1 jitter) alone decides the
    next retry (t_50251747). A box pin that dials its own box is benched like any other primary.
    Never raises."""
    try:
        from agent import fallback_events as fbe

        if not fp.should_arm(failing, primary_route(agent)):
            return {}
        now = time.time() if now is None else now
        pend = _pending(agent)
        # A rejected billed response has no text; its err_hash is the floor
        # shape (site, stop_reason, content_blocks), t_d35beb85.
        h = fbe.pending_err_hash(pend)
        if not h:
            return {}
        headers = pend.get("headers") or {}
        seat = (fbe.relay_hop_seat(headers, pend.get("body"))[1] or fbe.served_by_seat(headers)
                or (pend.get("floor") or {}).get("served_by"))
        ep = fp.same_error_backoff(
            getattr(agent, "_same_err_episode", None), err_hash=h,
            now=now, last_return_ts=getattr(agent, "_last_primary_return_ts", None), seat=seat,
            route=failing)
        agent._same_err_episode = ep
        if ep["backoff_s"] is None or (
                cls == "pool_pressure" and fp.capacity_pin_on_relay(failing[0], primary_endpoint(agent))):
            return {}
        logger.warning(
            "same error as %s on %s/%s (seat %s, err_hash %s, repeat %d): "
            "primary benched %.0f s", time.strftime("%H:%M:%S", time.localtime(ep["prev_ts"])),
            failing[0], failing[1], ep["prev_seat"] or ep["seat"] or "unknown",
            ep["err_hash"], ep["repeats"], ep["backoff_s"])
        return {"same_err_prev_ts": ep["prev_ts"],
                "same_err_prev_seat": ep["prev_seat"] or ep["seat"],
                "same_err_backoff_s": ep["backoff_s"]}
    except Exception:  # noqa: BLE001
        logger.debug("same-error backoff failed open", exc_info=True)
        return {}


def note_primary_return(agent: Any, now: Optional[float] = None) -> None:
    """Stamp the wall time of a primary return for :func:`same_error_on_failover`."""
    try:
        agent._last_primary_return_ts = time.time() if now is None else now
    except Exception:  # noqa: BLE001
        pass


# ── success bookkeeping (§4.3 State) ─────────────────────────────────────

def note_success(agent: Any, headers: Optional[Dict[str, str]]) -> None:
    try:
        if not sticky_policy_enabled():
            return
        now = time.time()
        key = key_for(agent)
        if not key.lineage_root or not key.primary_provider:
            return
        if on_fallback(agent):
            if _fork_with_own_chain(agent):
                return
            fp.note_fallback_success(store(), key, now,
                                     str(getattr(agent, "session_id", "") or "") or None,
                                     route=(getattr(agent, "provider", ""),
                                            getattr(agent, "model", "")))
            return
        seat = fp.seat_from_response(getattr(agent, "provider", ""), headers)
        with _note_lock:
            last = _last_primary_note.get(key)
            if last and now - last[0] < PRIMARY_NOTE_MIN_INTERVAL_S and last[1] == seat:
                return
            _last_primary_note[key] = (now, seat)
            if len(_last_primary_note) > fss.MAX_ENTRIES:
                _last_primary_note.pop(next(iter(_last_primary_note)))
        if primary_is_chain_fallback(agent, key):
            return
        fp.note_primary_success(store(), key, now, provider=getattr(agent, "provider", ""),
                                headers=headers)
    except Exception:  # noqa: BLE001
        logger.debug("sticky success note failed (best-effort)", exc_info=True)


def note_compaction(agent: Any) -> None:
    """§4.3: record a completed compaction (in place or rotating) on the
    active sticky episode. Best-effort, never raises."""
    try:
        if not sticky_policy_enabled():
            return
        key = key_for(agent)
        if not key.lineage_root or not key.primary_provider:
            return
        fp.note_compaction(store(), key, time.time())
    except Exception:  # noqa: BLE001
        logger.debug("sticky compaction note failed (best-effort)", exc_info=True)


# ── §4.2 construction-time decision ──────────────────────────────────────

_RESUME_UNTOUCHED = (
    "_rate_limited_until", "_rate_limit_backoff_count", "_last_fallback_event",
    "_last_fallback_announced", "_quota_gate_applied", "_pending_fallback_error",
    "_pending_stream_error_reason", "_quota_gate_skipped_providers",
)


def resume_sticky_fallback(agent: Any, state: StickyState) -> bool:
    """§4.2 state contract: put a rebuilt agent back on the stored fallback.

    Sets the fallback runtime, ``_fallback_index`` and ``_fallback_activated``
    (keeping the construction-time ``_primary_runtime`` snapshot for the later
    restore). Touches no cooldown, backoff counter, quota gate, pending reason,
    ``_last_fallback_event`` / ``_last_fallback_announced`` or ``until``; writes
    one ``sticky_resume`` row and no route-change line or announce.
    """
    rt = getattr(agent, "_primary_runtime", None)
    if not isinstance(rt, dict) or not rt.get("provider"):
        return False
    chain = list(getattr(agent, "_fallback_chain", None) or [])
    if not chain:
        return False
    # A fallback activation always carries a primary failure: an episode with no
    # recorded failure class / time is not evidence the primary failed, so the
    # rebuilt session starts on its primary.
    if not state.cls or state.last_failure_epoch is None:
        logger.warning("sticky resume refused: episode on %s/%s has no recorded primary "
                       "failure (class=%r); starting on primary", rt.get("provider"),
                       rt.get("model"), state.cls)
        return False
    logger.info("sticky resume: primary %s/%s failed (%s) at %s, cooldown until %s; resuming "
                "fallback %s/%s", rt.get("provider"), rt.get("model"), state.cls,
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.last_failure_epoch)),
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.until_epoch or 0)),
                state.fallback_provider, state.fallback_model)
    idx, walked = fp.resume_target_index(chain, state)
    saved = {a: getattr(agent, a, None) for a in _RESUME_UNTOUCHED if hasattr(agent, a)}
    from_p, from_m = getattr(agent, "provider", None), getattr(agent, "model", None)
    agent._fallback_index = idx
    agent._sticky_resume_in_progress = True
    try:
        from agent.chat_completion_helpers import try_activate_fallback

        ok = bool(try_activate_fallback(agent, None))
    except Exception:  # noqa: BLE001
        logger.warning("resume_sticky_fallback activation failed; staying on primary",
                       exc_info=True)
        ok = False
    finally:
        agent._sticky_resume_in_progress = False
        for a in _RESUME_UNTOUCHED:
            if a in saved:
                setattr(agent, a, saved[a])
            elif hasattr(agent, a) and a in ("_last_fallback_event", "_last_fallback_announced"):
                setattr(agent, a, None)
    if not ok:
        agent._fallback_index = 0
        return False
    from agent import fallback_events as fbe

    fbe.record(agent, "sticky_resume", from_provider=from_p, from_model=from_m,
               to_provider=getattr(agent, "provider", None), to_model=getattr(agent, "model", None),
               reason="chain_head" if walked else None, consume=False,
               extra={"sticky_until_epoch": state.until_epoch, "trigger_class": state.cls})
    return True


def close_episodes_for_user_route(lineage_root: str,
                                  now: Optional[float] = None) -> int:
    """An explicit user route (``/model``) wins over an automatic one: close
    EVERY active sticky episode on this lineage, whatever primary it is keyed
    on (a later ``/model`` back to that primary must not resurrect it).
    Returns the number closed. Best-effort, never raises."""
    if not lineage_root:
        return 0
    from agent.context_ceilings import forget_refusals

    forget_refusals(lineage_root)
    closed = 0
    try:
        now = time.time() if now is None else now
        st = store()
        for key in st.keys_for_lineage(lineage_root):
            state = _state(key)
            if state is not None and state.active:
                fp.record_return(st, key, now, fp.USER_ROUTE_BRANCH)
                closed += 1
    except Exception:  # noqa: BLE001
        logger.debug("sticky user-route close failed (best-effort)", exc_info=True)
    return closed


def live_fallback_active(agent: Any) -> bool:
    """Whether a live agent is currently on an automatic fallback route."""
    if agent is None:
        return False
    return bool(getattr(agent, "_provider_fallback_active", False) is True
                or getattr(agent, "_fallback_activated", False) is True)


def decide_rebuild_for_agent(agent: Any, *, user_route: bool = False) -> str:
    """Gateway pre-run site for a FRESH agent, before ``_announce_reinit_recovery``.
    Returns ``primary`` | ``resume`` | ``return`` | ``store_unreadable``.

    ``return`` stashes the recovery-row fields on ``agent._sticky_recovery_row``;
    the re-init announce that runs next folds them into its one ledger row and
    its notice rider (one decision, one notice: G2).

    ``user_route`` (the user just ran ``/model``): close every active episode on
    the lineage and start on the requested primary, never resume."""
    try:
        if user_route:  # before the sticky switch: this memory does not depend on it
            from agent.context_ceilings import forget_refusals

            forget_refusals(fss.lineage_root_for_agent(agent))
        elif leave_refused_primary(agent):
            return "resume"
        if not sticky_policy_enabled():
            return "primary"
        now = time.time()
        key = key_for(agent)
        if not key.lineage_root:
            return "primary"
        if user_route:
            close_episodes_for_user_route(key.lineage_root, now)
            return "primary"
        sid = str(getattr(agent, "session_id", "") or "") or None
        rd = fp.decide_rebuild(store(), key, now, live_session_id=sid,
                               primary_endpoint=primary_endpoint(agent),
                               capacity_hold=lambda: _primary_capacity_hold(agent),
                               eligibility=_eligibility_fn(agent),
                               direct_pin_benched=_bench_fn(agent, key, now),
                               refusal_arm=warm_refusal_arm(key))
        if rd.action == "resume" and rd.state is not None:
            if rd.decision is not None:
                from agent import fallback_events as fbe

                fbe.record_restore_refused(agent, rd.decision.reason, extra={
                    **(rd.decision.warm or {}),
                    "gate_bound_expires_in_s": rd.decision.gate_bound_expires_in_s,
                    "sticky_until_epoch": rd.state.until_epoch,
                    "from_provider": rd.state.fallback_provider,
                    "from_model": rd.state.fallback_model})
            resumed = resume_sticky_fallback(agent, rd.state)
            if resumed and rd.decision is not None:
                # Turn-start restore would repeat this construction-time decision.
                agent._sticky_rebuild_refusal_pending = True
            return "resume" if resumed else "primary"
        if rd.action == "return" and rd.state is not None and rd.decision is not None:
            # rd.state is post-record_return (active=false); the row wants
            # the episode fields, which record_return keeps.
            agent._sticky_recovery_row = fp.recovery_row(rd.state, rd.decision, now,
                                                         live_session_id=sid)
        return rd.action
    except Exception:  # noqa: BLE001
        logger.warning("sticky rebuild decision failed; starting on primary", exc_info=True)
        return "primary"


def flush_unconsumed_recovery_row(agent: Any) -> None:
    """If the re-init announce did not consume the stashed row (no persisted
    identity to compare), still write the one ``recovery`` row."""
    row = getattr(agent, "_sticky_recovery_row", None)
    if not isinstance(row, dict):
        return
    agent._sticky_recovery_row = None
    from agent import fallback_events as fbe

    fbe.record(agent, "recovery", from_provider=row.get("from_provider"),
               from_model=row.get("from_model"), to_provider=row.get("to_provider"),
               to_model=row.get("to_model"), consume=False, extra=row)
