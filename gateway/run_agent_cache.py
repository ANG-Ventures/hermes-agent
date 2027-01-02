"""Agent cache, session model overrides, turn leases, run generations and conversation-scope reset
for GatewayRunner (MRO mixin). ``gateway.run`` internals are imported lazily inside method bodies
(import cycle), so ``patch("gateway.run.X")`` keeps intercepting them at call time."""

from __future__ import annotations

import asyncio
import importlib
import logging
import sqlite3
import threading
import time
from contextlib import nullcontext, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.interrupt_compat import _accepts_keyword
from approval.yolo import clear_gateway_yolo
from gateway.channel_pin import pin_drops
from gateway.config import Platform
from gateway.kanban_wake_freshness import log_steer_dropped
from gateway.platforms.event import next_arrival
from gateway.run_shutdown import _log_suppressed
from gateway.run_turn_setup_guard import (
    DurableCleanupKey, await_bounded_durable_cleanup, cancel_preagent_setup,
    drop_turn_marker_attrs, schedule_durable_cleanup, signal_turn_marker_cancel,
)
from gateway.run_watchers_idle import agent_idle_ttl
from gateway.session import (
    BRANCH_INHERITED_PIN_KEY, SessionSource, branch_pin_routing_matches, branch_thread_context_note,
    build_session_context_prompt,
)
from gateway.session_prompt_pin import PROMPT_PIN_VERSION, sanitize_prompt_pin
from hermes_cli.config import DEFAULT_CONFIG, cfg_get
from hermes_cli.local_runtime.endpoint import LLAMACPP_ALIASES
from hermes_cli.observability.shared_metrics_busy import observe_running_chats
from utils.urls import is_unrouted_base_url


def _default_pool_snapshot() -> str:
    """``queued/threads/max`` of the loop's default executor (where ``asyncio.to_thread`` and
    ``AsyncSessionDB`` calls run); ``-`` when unreadable. A /stop that waits on a saturated pool
    shows a non-zero queue here."""
    try:
        import asyncio
        ex = asyncio.get_running_loop()._default_executor
        if ex is None:
            return "0/0/-"
        return f"{ex._work_queue.qsize()}/{len(ex._threads)}/{ex._max_workers}"
    except Exception:
        return "-"


# How long /stop keeps the event loop waiting for an agent that cannot take the interrupt at once
# (``agent.interrupt_control.interrupt_must_wait``: a compaction commit is in flight).
_STOP_INTERRUPT_WAIT_S = 0.25


class _StopStageClock:
    """Per-stage wall clock for the /stop path, rendered as one ``PHASE=stop_stages`` line."""

    def __init__(self, invoke_timing: Optional[dict] = None) -> None:
        self._start = self._last = time.monotonic()
        self._pool_at_start = _default_pool_snapshot()
        self._stages: list[str] = []
        self._notes: list[str] = []
        # inv_lag: platform invoke (e.g. the Discord slash log line) -> this clock's start, i.e. the
        # generation bump. inv_auth / inv_defer are the platform's own sub-stages inside it.
        timing = invoke_timing if isinstance(invoke_timing, dict) else {}
        at = timing.get("at")
        self._invoke = (
            f"inv_lag={self._start - at:.2f} " if isinstance(at, (int, float)) else "inv_lag=- ")
        self._invoke += " ".join(
            f"inv_{k}={float(timing[k]):.2f}" for k in ("auth", "defer")
            if isinstance(timing.get(k), (int, float)))

    def mark(self, name: str) -> None:
        now = time.monotonic()
        self._stages.append(f"{name}={now - self._last:.2f}")
        self._last = now

    def note(self, text: str) -> None:
        if text:
            self._notes.append(text)

    def render(self) -> str:
        return (f"total={time.monotonic() - self._start:.2f} {' '.join(self._stages)} "
                f"{self._invoke.strip()} {' '.join(self._notes)} "
                f"pool_start={self._pool_at_start} pool_end={_default_pool_snapshot()}")

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.run import GatewayRunner
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import PersistedSessionRouteLookup

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")

_defer_stop_durable_cleanups: ContextVar[Optional[list[tuple[Any, list[bool]]]]] = ContextVar(
    "_defer_stop_durable_cleanups", default=None,
)

# Override fields layered onto runtime kwargs when non-None (partial overrides don't clobber defaults).
_OVERRIDE_APPLY_KEYS = (
    "provider", "requested_provider", "api_key", "base_url", "api_mode", "credential_pool", "capabilities", "max_tokens",
)


def _first_agent(entry: Any) -> Any:
    """Unwrap a cache entry (``(agent, sig, ...)`` tuple or bare agent) to its agent."""
    return entry[0] if isinstance(entry, tuple) and entry else entry


def _tuple_agent(entry: Any) -> Any:
    """Agent of a ``(agent, sig, ...)`` cache tuple; None for any other entry shape."""
    return entry[0] if isinstance(entry, tuple) and entry else None


class GatewayAgentCacheMixin:
    """Agent cache, session model overrides, turn leases, run generations and conversation-scope reset for GatewayRunner."""

    @classmethod
    def _extract_cache_busting_config(cls, user_config: dict | None) -> dict:
        """Values that must bust the cached agent, as a flat dict keyed by 'section.key'. ``user_config``
        is the raw file (no DEFAULT_CONFIG merge), so absent keys and non-dict sections take the
        DEFAULT_CONFIG value — what the agent was actually built with — while an explicit ``null`` stays
        None so opting out of a non-None default still rebuilds. Includes the live tool registry
        generation: MCP reloads mutate the registry without touching config.yaml."""
        out: dict[str, Any] = {}
        cfg = user_config if isinstance(user_config, dict) else {}
        for section, key in cls._CACHE_BUSTING_CONFIG_KEYS:
            default = cfg_get(DEFAULT_CONFIG, section, key)
            section_val = cfg.get(section)
            if section == "checkpoints" and isinstance(section_val, bool):
                # Legacy ``checkpoints: true``: a live toggle must still rebuild the cached agent.
                out[f"{section}.{key}"] = section_val if key == "enabled" else default
            else:
                out[f"{section}.{key}"] = cfg_get(cfg, section, key, default=default)
        try:
            from tools.registry import registry
            out["tools.registry_generation"] = getattr(registry, "_generation", None)
        except Exception:
            out["tools.registry_generation"] = None
        for key, value in cls._memory_provider_identity_signature(cfg_get(cfg, "memory", "provider")).items():
            out[f"memory.{key}"] = value
        return out

    # Kept for the process lifetime: loading a provider imports its plugin module, and this runs on every inbound message.
    _MEMORY_IDENTITY_PROVIDER_MEMO: dict[str, Any] = {}

    @classmethod
    def _memory_provider_identity_signature(cls, provider_name: Any) -> dict[str, Any]:
        """The active memory provider's ``identity_signature()``. ``{}`` when there is no provider,
        it fails to load, or the hook raises."""
        if not isinstance(provider_name, str) or not provider_name.strip():
            return {}
        name = provider_name.strip()
        try:
            instance = cls._MEMORY_IDENTITY_PROVIDER_MEMO.get(name)
            if instance is None:
                from plugins.memory import load_memory_provider
                from plugins.plugin_loader import bounded_load_wait
                with bounded_load_wait():  # runs every turn: never stall on another thread's hung import
                    instance = load_memory_provider(name, register_skills=False)
                if instance is None:
                    return {}
                cls._MEMORY_IDENTITY_PROVIDER_MEMO[name] = instance
            signature = instance.identity_signature()
            return dict(signature) if isinstance(signature, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _agent_config_signature(
        model: str, runtime: dict, enabled_toolsets: list, ephemeral_prompt: str,
        cache_keys: dict | None = None, user_id: str | None = None, user_id_alt: str | None = None,
        skip_context_files: bool = False,
    ) -> str:
        """Stable key from agent config: change → cached AIAgent rebuilt; unchanged → reused (frozen
        prompt + schemas for cache hits). ``user_id`` / ``user_id_alt`` participate because Honcho
        freezes them at init; omitting them in shared-thread keys would cross-attribute messages.

        ``user_id`` and ``user_id_alt`` are the runtime user identities carried by the current message's
        gateway source. They participate in the cache key because memory providers freeze them at
        first-message init (the Honcho plugin resolves its user peer from them once). Without them in the signature, a
        shared-thread session_key (one in which ``build_session_key`` intentionally omits the participant
        ID, e.g. ``thread_sessions_per_user=False``) would reuse the cached AIAgent across distinct users,
        causing the second user's messages to be attributed to the first user's resolved Honcho peer. This
        broke #27371's per-user-peer contract in multi-user gateways. Per-user agent rebuilds in shared
        threads trade prompt-cache warmth for correct memory attribution.
        """
        import hashlib, json as _j
        # Fingerprint the FULL credential, not a short prefix: OAuth/JWT-style tokens often share a
        # common prefix (e.g. "eyJhbGci"), so a prefix would give false cache hits across auth switches.
        _api_key = str(runtime.get("api_key", "") or "")
        blob = _j.dumps(
            [
                model,
                hashlib.sha256(_api_key.encode()).hexdigest() if _api_key else "",
                runtime.get("base_url", ""), runtime.get("provider", ""),
                runtime.get("requested_provider", ""), runtime.get("api_mode", ""),
                sorted((runtime.get("capabilities") or {}).items()),
                sorted(enabled_toolsets) if enabled_toolsets else [],
                # reasoning_config excluded — set per-message on the cached agent; no prompt/tool effect.
                ephemeral_prompt or "",
                sorted((cache_keys or {}).items()),
                str(user_id or ""), str(user_id_alt or ""),
                # skip_context_files changes the agent's frozen system prompt (context files in vs out):
                # a toggled edit must rebuild the cached agent, not silently reuse it.
                bool(skip_context_files),
            ],
            sort_keys=True, default=str,
        )
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    def _session_model_override(self, session_key: str) -> Optional[dict]:
        """The /model choice in force for ``session_key``, None without one: the one memory holds (a one-turn
        model, or a pick its pin cannot rebuild), else the chat's pin, ``{model, provider, api_mode}`` read
        now. For showing and comparing; a turn resolves its route in ``_resolve_session_agent_runtime``."""
        return self._held_model_override(session_key) or self._pinned_model_choice(session_key)

    def _held_model_override(self, session_key: str) -> Optional[dict]:
        state = self._peek_session_state(session_key)  # ty: ignore[missing-attribute]  # GatewayRunner mixin
        return state.conversation.model_override if state else None

    def _pinned_model_choice(self, session_key: str) -> Optional[dict]:
        """The chat's pin; None when it has none, or it cannot be read (a turn then fails closed on its own
        read, ``_persisted_session_route_identity``)."""
        store = getattr(self, "session_store", None)
        # The class, not the instance: a mock store must not claim authority over the choice.
        if getattr(type(store), "get_model_override", None) is None:
            return None
        try:
            return store.get_model_override(session_key)  # ty: ignore[missing-union-attribute]  # checked store
        except (sqlite3.Error, OSError, ValueError):
            logger.warning("Chat model pin could not be read")  # the error can carry a path or URL
            return None

    def _session_model_choice(self, session_key: str) -> dict:
        """:meth:`_session_model_override` with its endpoint and credentials, resolved now, for a command that
        works from the route in force. Blank ones when they do not resolve; ``{}`` without a choice. Blocking."""
        held = self._held_model_override(session_key)
        pin = held if held is not None else self._pinned_model_choice(session_key)
        if not pin:
            return {}
        return dict(self._resolve_model_choice(pin, held) or {**pin, "base_url": "", "api_key": ""})

    def _resolve_model_choice(self, pin: dict, held: Optional[dict]) -> Optional[dict]:
        """The route of *pin* now, None when it does not resolve. *held*, the copy in memory, is that route,
        except that one picked on an alias's endpoint follows the alias's config: it keeps what the live
        catalog gave it only while the endpoint is the same."""
        if held is not None and not held.get("alias"):
            return held
        try:
            resolved = self._reresolve_model_override_credentials(pin)
        except Exception:  # health: allow BLE001 -- None stops the turn: a pin never falls back to the default
            logger.debug("Pinned model credentials did not resolve", exc_info=True)
            return None
        if held and resolved and str(resolved["base_url"]).rstrip("/") == str(held.get("base_url")).rstrip("/"):
            return {**held, "api_key": resolved["api_key"]}
        return resolved

    @staticmethod
    def _reresolve_model_override_credentials(identity: dict) -> Optional[dict]:
        """Resolve a pinned model choice's api_key + base_url from provider config
        at each use (P3b/RC-3) — NEVER read from disk.

        ``identity`` is a pin (``PERSISTABLE_MODEL_IDENTITY_KEYS``). Returns a full runtime
        override dict (with re-resolved api_key/base_url) or None when the provider is
        no longer configured, resolution yields no usable credential, or the pick's own
        endpoint cannot be named again. Callers keep the preference persisted and fail
        the turn closed rather than changing route.
        """
        model = (identity or {}).get("model")
        provider = (identity or {}).get("provider")
        if not model or not provider:
            return None
        alias = identity.get("alias")
        from gateway.run import _load_gateway_config
        from hermes_cli.config_providers import get_compatible_custom_providers
        from hermes_cli.model_registry import slot_resolve
        from hermes_cli.model_switch import direct_alias_api_key, direct_alias_for, switch_model
        try:
            cfg = _load_gateway_config() or {}
        except Exception:  # health: allow BLE001 -- moved as it was: built-in providers resolve without a config
            cfg = {}
        user_provs = cfg.get("providers")
        try:
            custom_provs = get_compatible_custom_providers(cfg)
        except Exception:  # health: allow BLE001 -- moved as it was: a malformed entry leaves the raw list
            custom_provs = cfg.get("custom_providers")
        try:
            result = switch_model(
                raw_input=alias or model,
                current_provider=provider,
                current_model=model,
                explicit_provider="" if alias else provider,  # an alias names its own provider
                user_providers=user_provs,
                custom_providers=custom_provs,
                # Credential re-resolution only: NO live /v1/models probe.
                # This runs on the event loop (every /model persist and every
                # lazy rehydrate); the probe is a sync urllib GET with a 5 s
                # timeout that blocked Discord for 10 s on 2026-09-24.
                probe_catalog=False,
            )
        except Exception:  # health: allow BLE001 -- any fault stops the turn (None), never runs another route
            return None
        if result is None or not getattr(result, "api_key", None):
            return None
        if alias and not (
            # By name: switch_model also finds another alias by its model id.
            result.alias_endpoint_applied and result.resolved_via_alias == alias and result.target_provider == provider
            and slot_resolve(result.new_model)[0] == slot_resolve(model)[0]
        ):
            return None  # the alias or its endpoint is gone, or it means another model or provider now
        row = direct_alias_for(alias) if alias else None
        if row and (row.key_blank or ((row.api_key or row.key_env) and not direct_alias_api_key(row))):
            return None  # its own key is gone or blank: another key (``key_env``'s, the provider's) is not used
        return {
            "model": model if alias else getattr(result, "new_model", model),
            "provider": getattr(result, "target_provider", provider),
            "api_key": result.api_key,
            "base_url": getattr(result, "base_url", None),
            "api_mode": getattr(result, "api_mode", identity.get("api_mode")),
            # Every turn builds its route here, so it carries what the pick itself carried.
            "owns_credentials": getattr(result, "alias_endpoint_applied", False),
            "alias": alias or "",
            "request_overrides": dict(getattr(result, "request_overrides", None) or {}),
            "capabilities": dict(getattr(result, "runtime_capabilities", None) or {}),
        }

    def _rehydrate_session_model_override(self, session_key: str) -> None:
        """Lazily restore a persisted /model override after a gateway restart: non-secret parts
        (model/provider/base_url) are written through on /model and read back on first use; api_key
        is never persisted and is re-resolved. No-op when an in-memory override or nothing exists.

        Fork: finds nothing to restore. The choice is the chat's pin, which ``_session_model_override``
        already answers and each turn resolves itself."""
        from gateway.run_turn_prepare import resolve_override_runtime_kwargs
        store = getattr(self, "session_store", None)
        live = self._session_model_override(session_key)
        if live is not None:
            self._refresh_unrouted_override(session_key, live)
            return
        if store is None:
            return
        try:
            persisted = store.get_model_override(session_key)
        except Exception:
            logger.debug("Failed to read persisted session model override", exc_info=True)
            return
        if not persisted:
            return
        override: dict[str, Any] = {k: persisted.get(k) for k in ("model", "provider", "base_url")}
        provider = persisted.get("provider")
        from hermes_cli.runtime_provider import is_foreign_provider_endpoint
        if is_foreign_provider_endpoint(provider, override.get("base_url")):
            override["base_url"] = None  # left over from a switch that kept the previous provider's URL
        if provider:
            # Re-resolve credentials for the persisted provider. On failure (e.g. credentials removed
            # since the switch) keep the credential-less override — _resolve_session_agent_runtime
            # retries the resolution for that provider on each turn (default route + notice meanwhile).
            try:
                runtime = resolve_override_runtime_kwargs(provider, persisted.get("model"), override.get("base_url"))
                for k in ("api_key", "api_mode", "credential_pool", "requested_provider", "max_tokens"):
                    override[k] = runtime.get(k)
                override["request_overrides"] = dict(runtime.get("request_overrides") or {})
                override["capabilities"] = dict(runtime.get("capabilities") or {})
                if not override.get("base_url") or provider.strip().lower() in LLAMACPP_ALIASES:
                    # The managed llama.cpp supervisor owns its live port; a persisted loopback URL from a
                    # boot that fell back to an ephemeral port would strand the session on a dead endpoint.
                    override["base_url"] = runtime.get("base_url")
                from hermes_cli.models import normalize_opencode_base_url, opencode_provider_family
                if opencode_provider_family(provider) is not None and override.get("base_url"):
                    # api_mode was just re-derived from the target model; a relay URL persisted by an older
                    # build for another wire (/v1-stripped) or the other family is healed to match (#96066).
                    override["base_url"] = normalize_opencode_base_url(provider, override.get("api_mode"), override["base_url"])
            except Exception:
                logger.debug(
                    "Credential re-resolution failed for persisted override "
                    "(provider=%s); using credential-less override", provider, exc_info=True,
                )
        self._session_state(session_key).conversation.model_override = override
        logger.info(
            "Rehydrated persisted /model override for session=%s: model=%s provider=%s",
            session_key, override.get("model"), provider or "",
        )

    @staticmethod
    def _refresh_unrouted_override(session_key: str, override: dict) -> None:
        """Resolve an in-memory override again when its lane had no address at switch time (``/model`` during
        an outage keeps the refusal address with a key, so every later turn would reuse it). While the lane
        still has none, the override keeps the refusal address: an empty one lets the SDK use the vendor's."""
        if not is_unrouted_base_url(override.get("base_url")) or not override.get("provider"):
            return
        from gateway.run_turn_prepare import resolve_override_runtime_kwargs
        try:
            runtime = resolve_override_runtime_kwargs(override["provider"], override.get("model"), None)
        except Exception:
            logger.debug("Route of session=%s provider=%s is still unresolvable",
                         session_key, override["provider"], exc_info=True)
            return
        if not runtime.get("base_url") or is_unrouted_base_url(runtime["base_url"]):
            return
        override.update({k: runtime.get(k) for k in (
            "base_url", "api_key", "api_mode", "credential_pool", "requested_provider", "max_tokens")})
        override["request_overrides"] = dict(runtime.get("request_overrides") or {})
        override["capabilities"] = dict(runtime.get("capabilities") or {})
        logger.info("Session /model override re-resolved, its lane has an address again: session=%s provider=%s",
                    session_key, override["provider"])

    def _apply_session_model_override(self, session_key: str, model: str, runtime_kwargs: dict,
                                      override: Optional[dict] = None) -> tuple:
        """Apply /model session overrides (precedence over config.yaml defaults; ``None`` fields skipped
        so partial overrides don't clobber defaults), returning (model, runtime_kwargs). *override*: the
        one this turn already resolved."""
        from gateway.run import _credential_pool_for_provider
        override = override or self._session_model_override(session_key)
        if not override:
            return model, runtime_kwargs
        model = override.get("model", model)
        for key in _OVERRIDE_APPLY_KEYS:
            val = override.get(key)
            if val is not None:
                runtime_kwargs[key] = val
        # request_overrides reflects the switched-to provider; apply whenever the override recorded
        # it (even as None) so switching to a provider without configured overrides clears a stale
        # value left by the default provider's runtime resolution.
        if "request_overrides" in override:
            ro = override.get("request_overrides")
            runtime_kwargs["request_overrides"] = dict(ro) if isinstance(ro, dict) and ro else ro
        if (
            runtime_kwargs.get("api_key")
            and runtime_kwargs.get("credential_pool") is None
            and override.get("provider")
        ):
            runtime_kwargs["credential_pool"] = _credential_pool_for_provider(
                override.get("provider"), model, base_url=override.get("base_url"))
        return model, runtime_kwargs

    def _snapshot_session_model_override(self, session_key: str) -> dict:
        """Capture what memory holds before a one-turn switch; a pinned choice needs no copy, the pin stays."""
        override = self._held_model_override(session_key)
        return {"had_override": override is not None, "override": dict(override) if override is not None else None}

    def _claim_one_turn_restore(self, session_key: str, snapshot: Optional[dict] = None) -> None:
        """Arm the one-shot restore snapshot for ``/model --once`` / ``/moa``. A repeated one-shot
        command before the turn runs keeps the EARLIEST snapshot: the later command's snapshot is
        the first temporary model, not the user's standing override. Pass *snapshot* when the
        caller captured the pre-switch state earlier (``/model --once`` applies its override before
        arming); omit it to snapshot now."""
        conv = self._session_state(session_key).conversation
        if not conv.one_turn_restore:
            conv.one_turn_restore = dict(snapshot) if snapshot is not None else self._snapshot_session_model_override(session_key)

    def _restore_session_model_override(self, session_key: str, snapshot: dict) -> None:
        """Restore the session override captured before a one-turn switch."""
        if not session_key:
            return
        if snapshot.get("had_override"):
            self._session_state(session_key).conversation.model_override = dict(snapshot.get("override") or {})
        elif (state := self._peek_session_state(session_key)) is not None:
            state.conversation.model_override = None
        self._evict_cached_agent(session_key)

    def _is_intentional_model_switch(self, session_key: str, agent: Any, config_model: str) -> bool:
        """True when *agent* running a model other than *config_model* is deliberate: a /model session
        override names that model, or the Nous gateway moved the session off the ``nous/welcome``
        alias that *config_model* still carries (``anon_auth.apply_model_switch``)."""
        override = self._session_model_override(session_key)
        if override is not None:
            from hermes_cli.model_registry import slot_resolve  # /model sol stores the slot
            if slot_resolve(override.get("model"))[0] == agent.model:
                return True
        # Exactly the recorded move (alias -> backing): a later fallback onto some other model is
        # ordinary drift and still evicts.
        return getattr(agent, "_nous_model_switch", None) == (config_model, agent.model)

    def _fallback_baseline_model(self, session_key: str, source: Optional[SessionSource], agent: Any,
                                 *, policy_model: Optional[str] = None) -> str:
        """The model *agent* was built to run, for the post-turn fallback check: what
        ``_resolve_session_agent_runtime`` chose (session /model, then a LOCAL session's frozen launch
        policy model, then channel_overrides on the chat, thread or parent, then the global model),
        canonicalized as ``AIAgent.__init__`` did on the agent's PRIMARY route. The route a fallback
        moved it to would make that fallback look primary."""
        from gateway.run import _resolve_gateway_model
        primary = getattr(agent, "_primary_runtime", None) or {}
        provider = primary.get("provider", getattr(agent, "provider", "")) or ""
        # An override whose provider was unavailable this turn ran on the default route instead.
        override = self._session_model_override(session_key) or {}
        if override and source is not None and pin_drops(self._channel_override_for(source), override):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            override = {}  # a pinned channel's turn never ran the chat's stored pick
        if override.get("model") and override.get("provider") in (None, "", provider):
            model = override["model"]
        elif policy_model:
            model = policy_model
        elif source is not None:
            model = self._resolve_model_for_channel(
                source.platform, str(source.chat_id) if source.chat_id else "",
                thread_id=str(source.thread_id) if getattr(source, "thread_id", None) else None,
                parent_id=str(source.parent_chat_id) if getattr(source, "parent_chat_id", None) else None,
                source=source,
            )
        else:
            model = _resolve_gateway_model()
        # Vendor prefix stripped on native providers, else the cached agent is evicted every turn,
        # destroying prompt caching.
        with suppress(Exception):
            from hermes_cli.model_normalize import _AGGREGATOR_PROVIDERS, normalize_model_for_provider
            if provider and provider not in _AGGREGATOR_PROVIDERS:
                model = normalize_model_for_provider(model, provider)
        # The Nous welcome host runs its one model whatever the chat configured (pin_model_for_route).
        with suppress(Exception):
            from hermes_cli.anon_auth import pin_model_for_route
            model = pin_model_for_route(provider, primary.get("base_url", getattr(agent, "base_url", None)), model)
        return model

    def _persist_active_agents(self, work_count: Optional[int] = None) -> None:
        """Persist the live in-flight agent count to ``gateway_state.json`` at every turn boundary.
        Passes ONLY ``active_agents`` so the read-merge-write keeps lifecycle state (gateway_state=None
        would clobber it). Best-effort: a failed write must never disrupt a turn. The running-turn
        set also feeds the day's peak of chats running at once (in memory, see shared_metrics_busy).

        Fork: the write goes through the ordered off-loop lane (``_dispatch_runtime_status_write``),
        never the event loop: the read-modify-atomic-write, realpath walk and psutil call were the
        MainThread top frame on a live gateway, once per inbound message (2026-09-20)."""
        try:
            self._dispatch_runtime_status_write(
                active_agents=self._active_work_count() if work_count is None else work_count,
                # The live running-session keys (excl. the pending sentinel): the safe-restart watcher
                # waits on ITS session's quiescence, not on the whole fleet going idle.
                active_agent_keys=list(self._snapshot_running_agents().keys()),
            )
            observe_running_chats(key for key, _ in self._running_agent_items())
        except Exception:
            logger.debug("active-agent status publication failed", exc_info=True)

    async def _republish_dropped_work_count(self) -> None:
        """Publish the in-flight count when it fell below the last one written. Cron jobs, delegations,
        compactions, API runs and deferred workers end with no turn boundary after them, so without this
        ``gateway_state.json`` keeps their count until the next turn (25+ min on 2026-12-24). Starts are
        left to the turn boundaries."""
        from gateway.run_shutdown import _active_async_delegation_count
        # Off-thread: a dispatch holds the delegation registry's lock across its durable file write. The
        # other sources are loop-owned maps and in-memory locks, so they are read here.
        publishes = getattr(self, "_work_count_publishes", 0)
        delegations = await asyncio.to_thread(_active_async_delegation_count)
        count = self._active_work_count(delegations)  # ty: ignore[missing-attribute]  # GatewayShutdownMixin
        if publishes != getattr(self, "_work_count_publishes", 0):
            return  # a turn published meanwhile: this read may be older than its count, the next tick compares again
        if count < getattr(self, "_published_work_count", 0):
            self._persist_active_agents(count)

    def _release_running_agent_state(
        self, session_key: str, *, run_generation: Optional[int] = None,
        clear_startup_resume_protection: bool = True,
    ) -> bool:
        """Pop ALL per-running-agent state for ``session_key`` (call at every site that ends a running
        turn); True when cleared. Persistent state (model overrides, voice mode, approvals) is NOT
        touched. With ``run_generation``, only clear if still current — a stale async unwind bumped
        by /stop or /new must not clobber a newer run (returns False).

        This is the single turn-exit chokepoint, so it also owns the boot-resume protection marker
        (``_startup_resume_active``) and the synthetic resume disposition (``_startup_resume_modes``):
        marker-lifetime == turn-lifetime. ``clear_startup_resume_protection=False`` is the ONE
        non-turn-exit caller — the resume wrapper's sentinel pre-claim handback, where the queued
        resume event's re-dispatch (the actual recovery turn) is about to claim the slot and its
        protection must stay armed (AEGIS-RIG 2026-07-11)."""
        if not session_key or (
            run_generation is not None and not self._is_session_run_current(session_key, run_generation)
        ):
            return False
        state = self._peek_session_state(session_key)
        if state is not None:
            if state.turn.lease is not None:
                try:
                    # The slot reads free to the next claim now; the fork's tracked off-loop task does the write.
                    from hermes_cli.active_sessions import mark_release_queued
                    mark_release_queued(state.turn.lease)
                    self._release_active_session_lease(state.turn.lease)
                except Exception:
                    logger.debug("Failed to release active session slot", exc_info=True)
            # One structured reset instead of a drifting pop-list. Turn-lease tokens are deliberately NOT
            # cleared here — _release_turn_lease owns them.
            state.turn.clear()
            retired, state.turn.retired_agents = state.turn.retired_agents, []
            for agent in retired:
                # Evicted mid-turn (a one-turn agent): its turn no longer uses it.
                self._spawn_release_thread(self._release_evicted_agent_soft, (agent,),
                                           f"agent-retire-{str(session_key)[:24]}", inline_fallback=True,
                                           session_key=session_key)
        if clear_startup_resume_protection:
            _sra = getattr(self, "_startup_resume_active", None)
            if _sra is not None:
                with suppress(Exception):
                    _sra.discard(session_key)
            getattr(self, "_startup_resume_modes", {}).pop(session_key, None)
        # The turn-task handle never outlives the slot (busy-gateway-quiescence reaper); idempotent.
        getattr(self, "_running_agent_tasks", {}).pop(session_key, None)
        # Clear a DRAINING-turn marker ONLY when its task is None or done(): /stop releases right after
        # registering the drain (task not done), and popping unconditionally would defeat the /undo
        # guard. A stopped turn's own unwind sees done()==False too, so the entry is pruned on the
        # next /undo·/redo access or the session's next turn exit — a bounded, harmless leak.
        try:
            _draining = getattr(self, "_draining_turns", None)
            if _draining is not None:
                _dt = _draining.get(session_key)
                if _dt is None or _dt.done():
                    _draining.pop(session_key, None)
        except Exception:
            logger.debug("draining-turn clear skipped for %s", session_key, exc_info=True)
        # Turn boundary: a running-agent slot was just released; persist the new (lower) in-flight count
        # so the dashboard readout stays current. Preserves gateway_state (see _persist_active_agents).
        self._persist_active_agents()
        self._start_deferred_setting(session_key)
        if getattr(self, "_draining", False):
            # Another shutdown already owns this bounce: leave submitted SELF intent for the mandatory
            # cross-boot reconciliation; arming here would create a new shutdown task during teardown.
            return True
        try:
            self._arm_deferred_restart_after_release(session_key, generation=run_generation)
        except Exception:
            logger.warning("Deferred SELF restart arm failed for %s", session_key, exc_info=True)
        return True

    def _drop_turn_slot(self, session_key: str, *, run_generation: Optional[int] = None) -> None:
        """Release the running-agent slot and evict the cached instance (/stop, eviction, reaper).
        ``_interrupt_requested`` is cleared only by the turn finalizer, so on a hung/still-draining
        run the flag would survive and silently kill the session's NEXT message (interrupted=True,
        api_calls=0, empty response); the next message rebuilds from history while the old agent
        keeps its flag so a hung drain still dies (#44212). With ``run_generation`` (the post-bump
        value ``_interrupt_running_turn`` returns), the release is generation-guarded: an async
        path awaits between bump and release, so a successor claiming the slot in that window must
        not have its sentinel/lease wiped by the displaced path's tail. Then sweep lease tokens
        from generations OLDER than the current one: a hung evicted turn's finalizer may never run,
        and each such generation would otherwise pin its token (and its ``_SessionLease``) forever.
        Identity-checked + idempotent, so a live successor's token is never affected."""
        self._release_running_agent_state(session_key, run_generation=run_generation)
        self._evict_cached_agent(session_key)
        state = self._peek_session_state(session_key)
        registry = getattr(self, "_turn_leases", None)
        if state is None or registry is None:
            return
        current = int(state.persistent.run_generation or 0)
        tokens = state.turn.lease_tokens
        for gen in [g for g in tokens if int(g) < current]:
            token = tokens.pop(gen)
            try:
                registry.release(token)
            except Exception:
                logger.debug("Failed to release displaced turn lease gen %s for %s", gen, session_key,
                             exc_info=True)

    def _held_turn_lease(self, session_key: str, run_generation: int):
        """Return ``(registry, lease_tokens)`` when ``session_key`` holds a lease token for
        ``run_generation``, else None. Callers ``get``/``pop`` the token from the map themselves."""
        registry = getattr(self, "_turn_leases", None)
        state = self._peek_session_state(session_key) if session_key and registry is not None else None
        tokens = state.turn.lease_tokens if state is not None else None
        if tokens is None or run_generation not in tokens:
            return None
        return registry, tokens

    def _release_turn_lease(self, session_key: str, run_generation: int) -> bool:
        """Release the turn lease acquired by (``session_key``, ``run_generation``). Keyed by (routing
        key, run generation) so a stale unwind pops only ITS token; the registry's identity check
        refuses it if a newer turn holds the lease. Idempotent."""
        registry = getattr(self, "_turn_leases", None)
        state = self._peek_session_state(session_key) if session_key and registry is not None else None
        tokens = state.turn.lease_tokens if state is not None else None
        if tokens is None:
            return False
        token = tokens.pop(run_generation, None)
        if token is None:
            # A stale unwind meeting a NEWER turn's token is the designed no-op. An OLDER generation's
            # token still held while a later turn exits is a leak the registry cannot see: say so.
            for older_gen, older in list(tokens.items()):
                try:
                    if int(older_gen) < int(run_generation) and registry.is_holder(older):
                        logger.warning(
                            "turn lease NOT released for %s gen %s: the held token belongs to older gen %s "
                            "and is still the registry holder on session %s",
                            session_key, run_generation, older_gen, getattr(older, "session_id", None),
                        )
                except Exception:
                    logger.debug("turn lease leak check failed", exc_info=True)
            return False
        try:
            # Deferred while this turn's agent worker thread still runs: a cancelled handler does not
            # stop it (FleetReview #1409).
            return registry.release_when_idle(token)
        except Exception:
            logger.warning("Failed to release turn lease for %s", session_key, exc_info=True)
            return False

    def _rebind_turn_lease(self, session_key: str, run_generation: int, new_session_id: str) -> bool:
        """Follow a mid-turn session_id rotation (compression) with the held turn lease, or an alias
        key resolving the new id could start a concurrent turn the lease never sees. Call at every
        mid-turn reassignment; no-op if no token."""
        held = self._held_turn_lease(session_key, run_generation) if new_session_id else None
        if held is None:
            return False
        registry, tokens = held
        try:
            return registry.rebind(tokens[run_generation], new_session_id)
        except Exception:
            logger.debug("Failed to rebind turn lease", exc_info=True)
            return False

    def _clear_conversation_scope(self, session_key: str, *, reason: str) -> None:
        """THE single conversation-boundary funnel (/new, /resume, suspension replacement,
        compression-exhausted reset). New conversation-scoped dicts go in _CONVERSATION_SCOPED_STATE
        so every boundary picks them up. Turn-scoped state (_running_agents/turn.started_ts, slot leases,
        turn-lease tokens) is owned by _release_running_agent_state and NOT cleared. Idle agent-cache
        eviction is NOT a boundary (a resumed turn rebuilds from these). getattr-guarded.

        Why a funnel: these boundaries used to each carry a hand-copied pop-list of the per-session dicts,
        and the lists drifted every time a new dict was added (#48031, #58403, #10702, #35809 were all
        "boundary X forgot dict Y" bugs — e.g. /new cleared the /model override but not the /model --once
        restore snapshot). Adding a new conversation-scoped dict now means adding its attribute name to
        _CONVERSATION_SCOPED_STATE below; every boundary picks it up automatically.
        """
        from gateway.run import _CONVERSATION_SCOPED_STATE
        if not session_key:
            return
        state = self._peek_session_state(session_key)
        _carry_held = None
        try:  # spec D21; fail open: the boundary clear below must always run
            from gateway import queue_mgmt
            _carry_held = queue_mgmt.before_scope_clear(self, session_key, reason)
        except Exception:
            logger.warning("queue carry skipped for %s (%s)", session_key, reason, exc_info=True)
        if state is not None:
            from gateway.queue_mgmt import AUTO_RESET_REASONS
            # An automatic reset keeps mid-turn settings (no reply target); a person's reset drops them.
            _carry_settings = state.conversation.deferred_settings if reason in AUTO_RESET_REASONS else []
            # A wake's producer never retries (#114456): one behind the head outlives the boundary as the head does.
            from hermes_cli.goals import is_goal_synthetic_event
            _queued = state.conversation.queued_events
            _carry_wakes = [e for e in (_queued if isinstance(_queued, list) else ())
                            if getattr(e, "internal", False) and not is_goal_synthetic_event(e)]
            state.conversation.clear()
            state.conversation.queued_events.extend(_carry_wakes)
            state.conversation.deferred_settings.extend(_carry_settings)
            if _carry_held:
                state.conversation.held_queue.extend(_carry_held)
        # Legacy plain-dict stores still in _CONVERSATION_SCOPED_STATE (not yet folded into
        # SessionState), e.g. _pending_skills_reload_notes. SessionState-backed names resolve to MutableMapping
        # views (not dict), so the isinstance(dict) guard skips them — already handled above.
        for attr in _CONVERSATION_SCOPED_STATE:
            store = getattr(self, attr, None)
            if isinstance(store, dict):
                store.pop(session_key, None)
        self._clear_session_boundary_security_state(session_key)
        logger.debug("Cleared conversation scope for %s (%s)", session_key, reason)

    def _clear_session_boundary_security_state(self, session_key: str) -> None:
        """Clear per-session control state that must not survive a boundary switch."""
        if not session_key:
            return
        pending_skills_reload_notes = getattr(self, "_pending_skills_reload_notes", None)
        if isinstance(pending_skills_reload_notes, dict):
            pending_skills_reload_notes.pop(session_key, None)
        state = self._peek_session_state(session_key)
        if state is not None:
            state.persistent.approvals = None
            state.persistent.update_prompt_pending = False
        for mod, attr, what in (
            ("approval.slash_confirm", "clear", "slash-confirm"), ("approval.gate", "clear_session", "approval"),
        ):
            try:
                clear = getattr(importlib.import_module(mod), attr)
            except Exception:
                continue
            try:
                clear(session_key)
            except Exception as e:
                logger.debug("Failed to clear %s state for session boundary %s: %s", what, session_key, e)
        # The persisted /yolo copy dies with the in-memory one, or the next turn's restore revives it. None, not
        # False: the next conversation follows its launch policy again (seeded once per boundary), and a
        # toggle-less chat stays off.
        store = getattr(self, "session_store", None)
        if store is not None:
            try:
                if not clear_gateway_yolo(session_key, store, next_arrival()):
                    logger.warning("The /yolo of %s may be ON again after a restart: its clear was not stored", session_key)
            except Exception:
                # Never fails the boundary itself, but a surviving ON would come back after a restart.
                logger.warning("Failed to clear persisted yolo for session boundary %s", session_key, exc_info=True)

    def _begin_session_run_generation(self, session_key: str) -> int:
        """Claim a fresh, monotonically increasing run generation token (NEVER reset): a late result
        from a worker /stop or /new invalidated is recognized and dropped."""
        if not session_key:
            return 0
        persistent = self._session_state(session_key).persistent
        # Monotonic by design (#28686): incremented here, NEVER reset.
        persistent.run_generation = int(persistent.run_generation) + 1
        return persistent.run_generation

    def _begin_turn_run_generation(self, session_key: str) -> int:
        """A turn starts: claim its run generation and record it as the last turn started. A stopped turn's
        late leftover is held only while it is still the last turn started (PR-B F2, t_1eb0a176);
        invalidation claims a generation without this record."""
        generation = self._begin_session_run_generation(session_key)
        if session_key:
            self._session_state(session_key).persistent.last_turn_generation = generation
        return generation

    def _invalidate_session_run_generation(self, session_key: str, *, reason: str = "") -> int:
        """Invalidate any in-flight run token for ``session_key``.

        Settles a pending one-shot model override first: the displaced turn's finalizer is
        generation-guarded and would otherwise leave ``/moa`` / ``/model --once`` in force."""
        self._restore_pending_one_turn_model_override(session_key)
        # A popped, unclaimed follow-up goes back to held before the bump makes its turn stale.
        from gateway import queue_mgmt
        queue_mgmt.reclaim_inflight(self, session_key)
        persistent = self._session_state(session_key).persistent
        # Every generation up to the one in flight is now "stopped and draining"; record it BEFORE
        # the bump so the turn-lease stale test (``_is_session_run_invalidated``) can tell this
        # apart from a generation merely superseded by a later inbound (t_d659b247).
        persistent.invalidated_run_generation = max(
            int(persistent.invalidated_run_generation), int(persistent.run_generation),
        )
        generation = self._begin_session_run_generation(session_key)
        if reason:
            logger.info("Invalidated run generation for %s → %d (%s)", session_key, generation, reason)
        return generation

    def _current_session_run_generation(self, session_key: str) -> int:
        """Current run generation for ``session_key`` (0 when the key tracks no run)."""
        state = self._peek_session_state(session_key)
        return int(state.persistent.run_generation) if state is not None else 0

    def _is_session_run_current(self, session_key: str, generation: int) -> bool:
        """Return True when ``generation`` is still current for ``session_key``."""
        if not session_key:
            return True
        return self._current_session_run_generation(session_key) == int(generation)

    def _is_session_run_invalidated(self, session_key: str, generation: int) -> bool:
        """True when ``generation`` was explicitly invalidated (/stop, /new, reset, eviction) for
        ``session_key`` — NOT merely superseded by a later inbound's ``_begin_session_run_generation``.
        The turn-lease registry's stale-holder test (t_d659b247): a superseded holder is a live
        turn still flushing; only an invalidated one is a zombie worth the short wait."""
        if not session_key:
            return False
        state = self._peek_session_state(session_key)
        if state is None:
            return False
        return int(generation) <= int(state.persistent.invalidated_run_generation)

    def _holds_unreleased_turn_lease(self, session_key: str) -> bool:
        """True while ``session_key`` still holds a turn-lease token the registry recognises as the
        current holder — the window between ``_run_agent``'s slot release and ``_handle_message``'s
        lease release (persist + deliver). An inbound in that window must take the busy path, never
        a fresh dispatch (t_d659b247). getattr-guarded: bare ``object.__new__`` runners."""
        if not session_key:
            return False
        registry = getattr(self, "_turn_leases", None)
        state = self._peek_session_state(session_key)
        if registry is None or state is None:
            return False
        try:
            return any(
                not getattr(token, "released", False) and registry.is_holder(token)
                for token in list(state.turn.lease_tokens.values())
            )
        except Exception:
            logger.debug("turn lease hold check failed for %s", session_key, exc_info=True)
            return False

    def _bind_adapter_run_generation(self, adapter: Any, session_key: str, generation: int | None) -> None:
        """Bind a gateway run generation to the adapter's active-session event."""
        if not adapter or not session_key or generation is None:
            return
        with suppress(Exception):
            interrupt_event = getattr(adapter, "_active_sessions", {}).get(session_key)
            if interrupt_event is not None:
                interrupt_event._hermes_run_generation = int(generation)

    def _interrupt_running_turn(
        self, session_key: str, *, interrupt_reason: str, invalidation_reason: str, tool_reason: str | None = None,
        wait_s: float | None = None,
    ) -> int:
        """Sync core shared by /stop, /new and eviction: request a hard interrupt on the in-flight
        agent, invalidate its run generation, and reap the tool processes that turn spawned.
        ``tool_reason`` names a system issuer (eviction); ``None`` keeps the user attribution of /stop and /new.
        ``wait_s`` bounds the wait for an agent that cannot take the interrupt at once: past it the interrupt is
        delivered from its own thread when the agent can take it, and the caller goes on (``None`` waits it out).
        Returns the post-bump generation."""
        from contextvars import copy_context
        from agent.interrupt_control import deliver_off_loop
        from gateway.run import _AGENT_PENDING_SENTINEL, _reap_gateway_turn_processes, request_hard_interrupt
        state = self._peek_session_state(session_key)
        running_agent = state.turn.agent if state else None
        _process_task_id, _process_baseline = "", None
        if running_agent and running_agent is not _AGENT_PENDING_SENTINEL:
            # A raising interrupt implementation must not leave the slot unroutable: the generation
            # bump and release below are the cleanup that matters.
            def _request() -> None:
                with _log_suppressed(logging.WARNING, "Failed to interrupt running agent for %s; continuing",
                                     session_key, exc_info=True):
                    request_hard_interrupt(running_agent, interrupt_reason, tool_reason=tool_reason)

            if wait_s is None:
                _request()
            else:
                deliver_off_loop(running_agent, _request, wait_s=wait_s)
            _process_task_id = getattr(running_agent, "_gateway_turn_process_task_id", "")
            _process_baseline = getattr(running_agent, "_gateway_turn_process_baseline", None)
        # Bump the generation BEFORE scheduling the reap thread and capture the post-bump value:
        # task_id is session-scoped, so a replacement turn spawning before the reap runs bumps it
        # again and the closure sees a stale generation and skips — the replacement's own baseline
        # covers its cleanup, so nothing stays unreaped.
        _generation_at_interrupt = self._invalidate_session_run_generation(session_key, reason=invalidation_reason)
        if _process_task_id and _process_baseline is not None:
            threading.Thread(
                target=copy_context().run,
                args=(_reap_gateway_turn_processes, _process_task_id, _process_baseline),
                kwargs={
                    "source": "gateway_turn_interrupt",
                    "is_still_current": lambda: self._is_session_run_current(session_key, _generation_at_interrupt),
                },
                name=f"gateway-turn-reaper-{_process_task_id[:12]}",
                daemon=True,
            ).start()
        return _generation_at_interrupt

    def _snapshot_stop_durable_targets(
        self, *session_keys: str, running_event: Any = None,
    ) -> list[Any]:
        """Synchronously snapshot durable recovery markers via the store API before awaits."""
        store = getattr(self, "session_store", None)
        if store is None:
            return []
        marker_key = getattr(running_event, "_gateway_active_turn_session_key", None)
        marker_token = getattr(running_event, "_gateway_active_turn_token", None)
        return store.snapshot_stop_targets(
            session_keys, marker_key=marker_key, marker_token=marker_token,
        )

    def _schedule_stop_durable_targets(
        self, targets: list[Any], running_event: Any = None,
    ) -> list[tuple[Any, list[bool]]]:
        """Synchronously register tracked 3-attempt CAS cleanup tasks for *targets*."""
        scheduled: list[tuple[Any, list[bool]]] = []
        for target in targets:
            dedup_key = DurableCleanupKey(
                kind="stop",
                session_key=target.session_key,
                expected_token=target.expected_token,
                stop_target=target,
            )

            async def _clear_one(item: Any = target) -> bool:
                cleared_token, _ = await self.async_session_store.clear_stopped_turn_state(  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                    item.session_key,
                    expected_session_id=item.session_id,
                    expected_token=item.expected_token,
                    clear_resume=item.clear_resume,
                    expected_resume_marked_at=item.expected_resume_marked_at,
                )
                if (
                    cleared_token and item.expected_token and running_event is not None
                    and getattr(running_event, "_gateway_active_turn_token", None) == item.expected_token
                ):
                    drop_turn_marker_attrs(running_event)
                return bool(cleared_token)

            scheduled.append(schedule_durable_cleanup(self, dedup_key, _clear_one, label="stopped turn state"))
        return scheduled

    async def _await_stop_durable_targets(
        self, scheduled: list[tuple[Any, list[bool]]],
    ) -> None:
        """Bounded-await pre-scheduled stop durable cleanup tasks."""
        for task, wedged in scheduled:
            await await_bounded_durable_cleanup(task, wedged)

    async def _interrupt_and_clear_session(
        self, session_key: str, source: SessionSource, *, interrupt_reason: str,
        invalidation_reason: str, release_running_state: bool = True,
        invoke_timing: Optional[dict] = None,
    ) -> None:
        """Interrupt the current run and clear queued session state consistently.

        ``invoke_timing``: the platform's invoke stamps (``{"at": monotonic, "auth": s,
        "defer": s}``) for the ``inv_*`` fields of ``PHASE=stop_stages``."""
        if not session_key:
            return
        _stop_clock = _StopStageClock(invoke_timing)
        # Bind before interrupt/hook work can change the routing owner.
        store = getattr(self, "session_store", None)
        stopped_session_id = getattr(
            getattr(store, "_entries", {}).get(session_key), "session_id", None)
        state = self._peek_session_state(session_key)
        running_agent = state.turn.agent if state else None
        running_event = state.turn.event if state else None
        from gateway.run_plugin_injection import person_input_joined_turn
        person_input_joined_turn(self, session_key)  # /stop, /new: a plugin turn's wait ends at once
        # PR-B (t_1eb0a176): take the agent's unread steer BEFORE the interrupt (the abort path wipes
        # the buffer) and close steering; it is put down in the finally below, with no await between.
        _take_reason = str(invalidation_reason or "")
        _turn_ctx = getattr(getattr(state, "turn", None), "ctx", None) if state is not None else None
        _taken, _from_result = None, False
        _gen_seen = int(state.persistent.run_generation) if state is not None else 0
        from gateway.run import _AGENT_PENDING_SENTINEL as _PENDING
        if (running_agent is not None and running_agent is not _PENDING
                and getattr(_turn_ctx, "source", None) is not None
                and (_take_reason.startswith("stop_command") or _take_reason in ("queue_run", "new_command"))):
            from gateway.run_busy import take_unread_person_steer
            _taken = take_unread_person_steer(running_agent) + (state.persistent.run_generation,)
            _result = (getattr(_turn_ctx, "result_holder", None) or [None])[0]
            _handed_back = _result.get("pending_steer") if isinstance(_result, dict) else None
            if (_taken[0] is None and isinstance(_handed_back, str) and _handed_back.strip()
                    and not getattr(_turn_ctx, "leftover_claimed", True)):
                # F1: the steer the finalizer already handed back to the turn (R), which the turn has not yet
                # reached its stale check with: claimed here exactly once (the turn's check sets the same flag).
                _turn_ctx.leftover_claimed = True
                _result.pop("pending_steer", None)
                _from_result = True
                try:
                    from gateway.run_busy import leftover_steer_display_metadata, leftover_steer_is_internal
                    _taken = (_handed_back, leftover_steer_display_metadata(running_agent, _handed_back),
                              leftover_steer_is_internal(running_agent, _handed_back), _turn_ctx.run_generation)
                except Exception:
                    logger.warning("handed-back steer provenance read failed; kept as a person's", exc_info=True)
                    _taken = (_handed_back, {}, False, _turn_ctx.run_generation)
        try:
            _generation_at_interrupt = self._interrupt_running_turn(
                session_key, interrupt_reason=interrupt_reason, invalidation_reason=invalidation_reason,
                # The turn lease keeps the next message behind the stopped turn, so /stop need not see the
                # interrupt land. /new and /queue run go on to replace the session or its turn: they wait.
                wait_s=_STOP_INTERRUPT_WAIT_S if _take_reason.startswith("stop_command") else None,
            )
            _stop_clock.mark("bump")
            _persistent = self._session_state(session_key).persistent   # every caller is a person's command
            _persistent.person_invalidated_generation = int(_persistent.invalidated_run_generation)
            _reason = str(invalidation_reason or "")
            if release_running_state and state is not None and state.turn.agent is not None:
                # Synchronous, right after the bump: the slot stays held through the awaits below, and
                # a command sent in that window waits for the release instead of being rejected.
                state.turn.stopping = True
            if _reason.startswith("stop_command"):
                self._session_state(session_key).conversation.automatic_turns_paused = True
            if _reason.startswith("stop_command") or _reason == "queue_run":
                # /stop never drops a queued user prompt (spec 2026-10-12 D14). Move every user item out of
                # the slot (a run-next trigger the post-command drain consumes) and the overflow into the
                # held store, which no drain reads. Done BEFORE any await so no drain can run between the
                # generation bump above and the hold. /stop holds internal wakes too; queue_run
                # preserves its explicit release semantics. /new and /reset stay separate.
                try:  # fail open: a queue_mgmt failure must never break /stop
                    from gateway import queue_mgmt
                    _hold_adapter = self._delivery_adapter_for(source)
                    if _hold_adapter is not None:
                        queue_mgmt.hold_user_items(self, session_key, _hold_adapter)
                except Exception:
                    logger.warning("queue hold skipped on /stop for %s", session_key, exc_info=True)
        finally:
            if _taken is not None and _taken[0] and int(state.persistent.run_generation) == _gen_seen:
                # The interrupt raised before the generation bump, so the turn runs on: the steer goes back
                # where it was taken from, once, and the running agent reads it as on ea07 (Prism 24968eb0dc20).
                try:
                    if _from_result:
                        _result["pending_steer"] = _taken[0]
                        _turn_ctx.leftover_claimed = False
                    else:
                        from agent.agent_runtime_helpers import requeue_pending_steer
                        requeue_pending_steer(running_agent, _taken[0])
                        running_agent._open_steer()
                except Exception:
                    logger.error("unread steer of %s not given back on %s", session_key, _take_reason,
                                 exc_info=True)
                _taken = None
            if _taken is not None and _taken[0]:
                _text, _meta, _internal, _gen_before = _taken
                try:
                    from gateway import queue_mgmt
                    if _internal or self._held_steer_is_a_command(_text):
                        logger.info("Discarding the unread steer of %s on %s (internal or a command)",
                                    session_key, _take_reason)
                        log_steer_dropped(_meta, f"unread at {_take_reason}")
                    else:
                        _event = self._leftover_steer_event(_text, _meta, _turn_ctx.source,
                                                            getattr(_turn_ctx, "channel_prompt", None))
                        if _take_reason == "new_command":   # /new and /reset drop it and count it
                            queue_mgmt.note_reset_drop(self, session_key, 1)
                            queue_mgmt.drop_items(self, "reset_drop", session_key, [_event])
                        else:
                            queue_mgmt.hold_leftover_steer(self, session_key, _event, generation=_gen_before)
                except Exception:
                    logger.error("unread steer of %s not put down on %s", session_key, _take_reason,
                                 exc_info=True)
        _stop_clock.mark("hold")
        from gateway.run import _AGENT_PENDING_SENTINEL
        signal_turn_marker_cancel(running_event)
        if running_agent is _AGENT_PENDING_SENTINEL:
            # No agent to interrupt yet: end the setup itself, or the turn keeps its FIFO claim (#138358).
            cancel_preagent_setup(self, session_key)
        # Snapshot durable recovery state and schedule tracked CAS tasks synchronously BEFORE
        # any await: adapter interruption runs immediately (no stall on a wedged writer) while
        # durable cleanup still completes if /stop or /new is cancelled mid-await.
        durable_targets = self._snapshot_stop_durable_targets(session_key, running_event=running_event)
        scheduled_cleanups = (
            self._schedule_stop_durable_targets(durable_targets, running_event) if durable_targets else []
        )
        try:
            # The turn's hard interrupt reaches only its in-turn children. Background delegations were
            # detached at dispatch and belong to the async registry: /stop (and /queue run) end the
            # parent's TURN only, so those units keep running and deliver through the outbox (Ace
            # 2026-11-08, t_8c4608e6; delegate_task action='stop' ends one). A session reset (/new)
            # leaves them no return address, so it still cancels them.
            # That cancel runs off the loop and fails open (#134): it takes a cross-process file lock (5 s
            # timeout), and on 2026-11-08 15:38 a TimeoutError there escaped before the slot release.
            if not (_reason.startswith("stop_command") or _reason == "queue_run"):
                try:
                    from agent.subagents.background import interrupt_for_session
                    await asyncio.to_thread(
                        interrupt_for_session,
                        session_key=session_key, reason=invalidation_reason,
                        parent_session_id=str(getattr(running_agent, "session_id", "") or ""))
                except Exception:
                    logger.warning("async delegation cancel skipped on %s for %s", invalidation_reason, session_key,
                                   exc_info=True)
            _stop_clock.mark("deleg")
            if running_agent and running_agent is not _AGENT_PENDING_SENTINEL:
                # Superseded-turn write gate (agent/session_persistence.py): the displaced turn's late
                # tool results must not land in the transcript the successor turn now owns.
                try:
                    running_agent._persist_superseded = True
                except Exception:
                    logger.debug("persist-superseded flag set skipped for %s", session_key, exc_info=True)
                # Plugins holding a per-turn external resource (an outbound RPC blocked on a tool result
                # the loop will never consume) learn the turn is gone. Fires for /stop and the /new
                # running-agent fast path; the pending-sentinel /stop has no in-flight work, so it stays
                # silent. Dispatch failures are swallowed so a misbehaving plugin cannot break an interrupt.
                try:
                    from hermes_cli.plugins import invoke_hook as _invoke_hook

                    _invoke_hook(
                        "agent_loop_stopped",
                        session_key=session_key,
                        platform=source.platform.value if source.platform else "",
                        reason=interrupt_reason,
                        invalidation_reason=invalidation_reason,
                    )
                except Exception:
                    logger.debug("agent_loop_stopped hook dispatch failed", exc_info=True)
            _stop_clock.mark("hook")
            if str(invalidation_reason or "").startswith("stop_command"):
                # Durable /stop marker: the boot gate must never re-prompt a turn the user ended.
                # The marker is on disk before /stop acks; its sub-stages go on the stage line
                # (t_41843f70) so a slow write names its wait.
                try:
                    _marker = self._mark_user_stopped_staged
                    _binding = {}
                    if stopped_session_id and _accepts_keyword(_marker, "expected_session_id"):
                        _binding["expected_session_id"] = stopped_session_id
                    _stop_clock.note(await _marker(session_key, **_binding))
                except Exception:
                    logger.warning("Failed to persist user_stopped marker for stopped session %s",
                                   session_key, exc_info=True)
            _stop_clock.mark("marker")
            try:
                from approval.clarify_gateway import clear_session as _clear_clarify
                _cancelled = _clear_clarify(session_key)
                if _cancelled:
                    logger.info("Cancelled %d pending clarify prompt(s) for %s on %s",
                                _cancelled, session_key, interrupt_reason)
            except Exception:
                logger.debug("clarify cancel skipped for %s", session_key, exc_info=True)
            adapter = self._delivery_adapter_for(source)
            interrupt_session_activity = getattr(type(adapter), "interrupt_session_activity", None)
            if adapter and callable(interrupt_session_activity):
                metadata = self._thread_metadata_for_source(source)
                if _accepts_keyword(interrupt_session_activity, "metadata"):
                    await adapter.interrupt_session_activity(session_key, source.chat_id, metadata=metadata)
                else:
                    await adapter.interrupt_session_activity(session_key, source.chat_id)
            _stop_clock.mark("adapter")
            if (adapter and _reason.startswith("stop_command")
                    and self._session_state(session_key).persistent.run_generation == _generation_at_interrupt):
                # Catch arrivals during the interrupt awaits; no runnable wake survives /stop.
                from gateway import queue_mgmt
                await queue_mgmt.hold_and_save(self, session_key, adapter)
            elif adapter and not _reason.startswith("stop_command") and hasattr(adapter, "get_pending_message"):
                # Discard a stale human follow-up (the slot held only user text when /stop started doing
                # this, 59575d6a917) — but an internal wake (async-delegation completion, notify+wake)
                # shares the slot now and was claim-settled on admission, so dropping it loses it for
                # good and the session idles until the next user message (#114456). Leave it parked for
                # the adapter's post-command drain; a wake queued behind a discarded human head is
                # promoted out of the overflow FIFO for the same reason. Whether a wake may still run
                # against a session /new just closed is decided where it is processed
                # (_resolve_async_delegation_session fails closed), not here.
                parked = adapter.get_pending_message(session_key)
                _reseated = False
                _is_user_item = parked is not None and not getattr(parked, "internal", False) \
                    and not self._is_goal_continuation_event(parked)
                if _is_user_item and (_reason.startswith("stop_command") or _reason == "queue_run"):
                    # The hold above should have moved it; if it did not (hold failed), never drop it:
                    # put it back so it still runs (spec D5: queued prompts are never dropped by /stop).
                    # Re-seat via the overflow HEAD (not the slot): the wake promotion below may claim the
                    # slot, and a direct slot write here would be overwritten by it.
                    logger.warning("queue item still in slot after /stop hold for %s; re-seating it", session_key)
                    self._session_state(session_key).conversation.queued_events.insert(0, parked)
                    parked = None
                    _reseated = True
                elif _is_user_item:
                    # /new | /reset drop it with the conversation; count it for the reply (spec D21/I8).
                    try:
                        from gateway import queue_mgmt as _qm
                        _qm.note_reset_drop(self, session_key, 1)
                        _qm.drop_items(self, "reset_drop", session_key, [parked])
                    except Exception:
                        logger.warning("reset-drop count skipped for %s", session_key, exc_info=True)
                wake = parked if getattr(parked, "internal", False) else None
                if wake is None:
                    overflow = self._overflow_queue(session_key) or []
                    wake = next((e for e in overflow if getattr(e, "internal", False)), None)
                    if wake is not None:
                        overflow.remove(wake)
                if wake is not None:
                    adapter._pending_messages[session_key] = wake
                elif _reseated and session_key not in adapter._pending_messages:
                    # Hold-failure fallback only: keep slot = item 1 for the re-seated user item.
                    _ov = self._overflow_queue(session_key) or []
                    if _ov:
                        adapter._pending_messages[session_key] = _ov.pop(0)
            # Bounded-await pre-scheduled durable cleanup AFTER stale pending-message discard so
            # a new human follow-up queued while waiting on a stalled SQLite writer is preserved.
            # Multi-run fallback /stop defers this wait until all live fallback keys are interrupted.
            deferred = _defer_stop_durable_cleanups.get()
            if deferred is not None:
                deferred.extend(scheduled_cleanups)
            else:
                await self._await_stop_durable_targets(scheduled_cleanups)
        finally:
            if state is not None:
                state.persistent.pending_command_text = None
            if release_running_state:
                # The stopped turn's task keeps draining after the slot is released; /undo and /redo
                # consult ``_draining_turns`` so they never rewind under a still-writing turn.
                try:
                    _task = getattr(self, "_running_agent_tasks", {}).get(session_key)
                    if _task is not None and not _task.done():
                        draining = getattr(self, "_draining_turns", None)
                        if draining is None:
                            draining = self._draining_turns = {}
                        draining[session_key] = _task
                except Exception:
                    logger.debug("draining-turn capture skipped for %s", session_key, exc_info=True)
                # Guarded release: runs even if /stop or /new itself is cancelled during the awaits
                # above so an invalidated generation's slot is never stranded, while still
                # protecting any successor generation installed concurrently.
                self._drop_turn_slot(session_key, run_generation=_generation_at_interrupt)
        _stop_clock.mark("release")
        logger.info("PHASE=stop_stages key=%s reason=%s %s", session_key, _reason, _stop_clock.render())

    async def _refresh_agent_cache_message_count(self, session_key: str, session_id: Optional[str]) -> None:
        """Re-baseline a cached agent's stored message_count after THIS turn — the coherence guard
        rebuilds on mismatch, so without this every turn would rebuild and destroy prompt caching.
        Only the count is refreshed, only if the same agent is still cached. DB errors leave the
        snapshot as-is (one spare rebuild).

        But the snapshot is taken at agent-BUILD time — before this turn writes its own user + assistant (+
        tool) rows — and the cache entry is never rewritten on a reuse. See #45966.
        """
        from gateway.run import _AGENT_PENDING_SENTINEL
        _cache_lock = getattr(self, "_agent_cache_lock", None)
        _cache = getattr(self, "_agent_cache", None)
        store = self.persistence
        if store is None or not session_id or not _cache_lock or _cache is None:
            return
        try:
            _sess_row = await store.aio.sessions.get(session_id)
            _live = _sess_row.message_count if _sess_row else None
        except Exception:
            return
        if _live is None:
            return
        with _cache_lock:
            cached = _cache.get(session_key)
            # Only re-baseline a live 3-tuple entry; skip pending sentinels, legacy 2-tuples (they opt
            # out of the guard), and entries evicted/rebuilt mid-turn. A snapshot taken for a different
            # session_id (same session_key, different conversation) is a different DB row — leave it.
            if not (isinstance(cached, tuple) and len(cached) > 2 and cached[0] is not _AGENT_PENDING_SENTINEL):
                return
            _snapshot_sid = cached[3] if len(cached) > 3 else None
            if (_snapshot_sid is not None and _snapshot_sid != session_id) or cached[2] == _live:
                return
            # Legacy 3-tuple keeps its 3-element shape for callers indexing ``cached[2]``.
            _cache[session_key] = (cached[0], cached[1], _live) + (() if _snapshot_sid is None else (_snapshot_sid,))

    def _set_pending_turn_sidecar_notes(self, session_key: str, notes: list[str]) -> None:
        """Stage per-turn must-deliver notes for the next agent run (one-shot)."""
        if not session_key or not notes:
            return
        self._session_state(session_key).conversation.sidecar_notes = list(notes)

    def _consume_pending_turn_sidecar_notes(self, session_key: str) -> list[str]:
        state = self._peek_session_state(session_key) if session_key else None
        if state is None:
            return []
        staged, state.conversation.sidecar_notes = state.conversation.sidecar_notes, []
        return list(staged) if isinstance(staged, list) else []

    def _voice_channel_sidecar_note(self, event, source: SessionSource, session_key: str) -> Optional[str]:
        """``[Voice channel now: ...]`` note when VC state changed; ``None`` when unchanged so per-turn
        member/speaking churn can't touch the prompt."""
        if source.platform != Platform.DISCORD:
            return None
        adapter = self._delivery_adapter_for(source)
        guild_id = self._voice_call_guild_for(event, source, adapter)  # ty: ignore[missing-attribute]  # GatewayRunner mixin
        if not (guild_id and adapter and hasattr(adapter, "get_voice_channel_context")):
            return None
        try:
            vc_now = adapter.get_voice_channel_context(guild_id) or ""
        except Exception:
            logger.debug("voice-channel context read failed", exc_info=True)
            return None
        vc_prev = None
        if session_key:
            _vc_state = self._session_state(session_key)
            vc_prev, _vc_state.conversation.vc_last = _vc_state.conversation.vc_last, vc_now
        if vc_now == (vc_prev if vc_prev is not None else ""):
            return None
        return f"[Voice channel now: {vc_now or 'not connected to a voice channel'}]"

    async def _rehydrate_prompt_pins(self, session_key: str, expected_session_id: Optional[str]) -> None:
        """Adopt the durable pin snapshot for an internal turn, per pin this process lacks for
        *session_key*: both after a restart, ``ephemeral_pin`` alone after an agent eviction (/stop,
        /undo, /model, fallback activation, model drift, hygiene), which clears only that pin.

        An internal source has no chat_name/user_name/guild/message_id, so re-rendering from it rewrote
        the session-context block ("#chan" -> chat id) and the next human turn rewrote it back: two
        cold prefix writes per wake on long fallback sessions (t_d38720a8). The durable snapshot
        is the last human turn's render. Human turns never call this, so an evicted agent's next
        human turn still re-renders."""
        state = self._peek_session_state(session_key)
        if (state is not None and state.conversation.ephemeral_pin is not None
                and state.conversation.channel_pin is not None):
            return
        try:
            pin = sanitize_prompt_pin(await self.async_session_store.get_prompt_pin(
                session_key, expected_session_id=expected_session_id))
        except Exception:
            # Cache continuity only: a routing-store fault must not fail the turn.
            logger.debug("Failed to read persisted prompt pin for %s", session_key, exc_info=True)
            return
        if pin is None:
            return
        conversation = self._session_state(session_key).conversation
        # Per pin, read after the await: a pin set meanwhile is newer than the snapshot.
        if conversation.ephemeral_pin is None:
            conversation.ephemeral_pin = (pin["context_key"], pin["context_prompt"], pin["redact_pii"])
        if conversation.channel_pin is None:
            conversation.channel_pin = (pin["channel_prompt"], pin["parent_chat_id"])

    async def _persist_prompt_pins(self, session_key: Optional[str], expected_session_id: Optional[str]) -> None:
        """Persist this conversation's pins before the agent runs; the store no-ops an unchanged
        snapshot and refuses a session that has moved on."""
        state = self._peek_session_state(session_key) if session_key else None
        if state is None:
            return
        ephemeral_pin, channel_pin = state.conversation.ephemeral_pin, state.conversation.channel_pin
        if ephemeral_pin is None or channel_pin is None:
            return
        snapshot = {
            "version": PROMPT_PIN_VERSION, "context_key": ephemeral_pin[0],
            "context_prompt": ephemeral_pin[1], "redact_pii": ephemeral_pin[2],
            "channel_prompt": channel_pin[0], "parent_chat_id": channel_pin[1],
        }
        try:
            await self.async_session_store.set_prompt_pin(
                session_key, snapshot, expected_session_id=expected_session_id)
        except Exception:
            # Durability protects cache continuity; a store outage must not block the user turn.
            logger.debug("Failed to persist prompt pin for %s", session_key, exc_info=True)

    def _pinned_session_context_prompt(
        self, context, redact_pii: bool, session_key: Optional[str], *, internal: bool = False,
    ) -> str:
        """Session-context prompt pinned per session: key hit → pinned bytes reused VERBATIM (immune
        to renderer nondeterminism); key miss → re-render and re-pin (rename, topic edit, /sethome).

        ``internal`` events (kanban wakes, delegation completions, watch notifications) carry a
        source rebuilt from the persisted origin, without chat_name/user_name/message_id. Rendering
        from it re-keyed the pin, and the next human turn re-keyed it back (A→B→A), rewriting
        already-sent system bytes each time. An internal event is never a real metadata change, so
        it reuses an existing pin verbatim (restored by ``_rehydrate_prompt_pins`` after a restart or an eviction); with
        no pin yet it renders and pins as usual. The pin records the ``privacy.redact_pii`` it was
        rendered under: bytes from another privacy policy are never reused, even by an internal
        event. Callers pass ``event.internal or event.inherit_channel_pin`` (synthetic
        goal/heartbeat/resume turns strip ``message_id``) so this pin and ``_pinned_channel_inputs``
        reuse on the same decision."""
        _pin_state = self._peek_session_state(session_key) if session_key else None
        _eph_pin = _pin_state.conversation.ephemeral_pin if _pin_state else None
        if _eph_pin is not None and _eph_pin[2] != redact_pii:
            _eph_pin = None
        # An inherited /branch pin is served verbatim (human AND internal turns) while the parent's
        # bytes still state this thread's own Home Channels / delivery options; the branch note only
        # overrides source/ids/origin. Any routing drift drops it and renders this thread's own
        # context: one cold prefix is the price of never stating a stale home (Prism 89f1a3a47431).
        # The sentinel is re-keyed only once a human turn has persisted its annotated user row
        # (``_commit_inherited_context_pin``).
        if _eph_pin is not None and _eph_pin[0] == BRANCH_INHERITED_PIN_KEY:
            if branch_pin_routing_matches(_eph_pin[1], context, redact_pii=redact_pii):
                return _eph_pin[1]
            _pin_state.conversation.ephemeral_pin = _eph_pin = None
        if internal and _eph_pin is not None:
            return _eph_pin[1]
        _eph_key = self._ephemeral_change_key(context, redact_pii)
        if _eph_pin is not None and _eph_pin[0] == _eph_key:
            return _eph_pin[1]
        text = build_session_context_prompt(context, redact_pii=redact_pii)
        if session_key:
            self._session_state(session_key).conversation.ephemeral_pin = (_eph_key, text, redact_pii)
        return text

    def _inherit_branch_context_pin(self, parent_key: str, child_key: str) -> bool:
        """``/branch`` into a NEW thread: seed the child's pin with the parent's session-context bytes.

        The child replays the parent's whole transcript, and the session-context paragraph sits ahead
        of the tool schemas and that history in the cached prefix. Rendering it fresh from the thread
        source (``thread: <id>``, ``Multi-user thread``) re-wrote everything behind it on the child's
        first turn: 61% prefix hit vs 99% for ``/branch --here`` (t_1908b8bc). The inherited pin is
        adopted once the child's first human turn persists (``_commit_inherited_context_pin``); the
        note moves the thread facts to that turn's user message. Call AFTER the child's agent eviction (eviction
        clears the pin). Returns True when a parent pin was available."""
        state = self._peek_session_state(parent_key) if parent_key else None
        pin = state.conversation.ephemeral_pin if state else None
        if pin is None:
            with suppress(Exception):
                durable = sanitize_prompt_pin(self.session_store.get_prompt_pin(parent_key))
                if durable is not None:
                    pin = (durable["context_key"], durable["context_prompt"], durable["redact_pii"])
        if pin is None or not child_key:
            return False
        self._session_state(child_key).conversation.ephemeral_pin = (
            BRANCH_INHERITED_PIN_KEY, pin[1], pin[2])
        return True

    def _stage_inherited_context_pin(
        self, context, redact_pii: bool, session_key: Optional[str],
    ) -> Optional[str]:
        """The per-turn note carrying the thread's own session facts for a turn that serves an
        inherited ``/branch`` pin (``None`` when the pin is not the sentinel). Read-only on the pin:
        the sentinel is re-keyed by ``_commit_inherited_context_pin`` once the turn that carried the
        note has persisted its transcript, so every turn that serves the parent's bytes before then
        (an aborted or cancelled first turn, an internal wake, a turn whose run failed) stages the
        note again instead of losing it for good (Prism d78579970af8, b6bd0d66ca29, 80879ea93439).
        Called right after the pin is served and BEFORE session hygiene: hygiene's agent eviction
        clears the sentinel, and the captured parent bytes must never go out without their
        correction (Prism eb4a633bdc78)."""
        state = self._peek_session_state(session_key) if session_key else None
        pin = state.conversation.ephemeral_pin if state else None
        if pin is None or pin[0] != BRANCH_INHERITED_PIN_KEY:
            return None
        if pin[2] != redact_pii:
            state.conversation.ephemeral_pin = None  # never reuse bytes from another privacy policy
            return None
        return branch_thread_context_note(context, redact_pii=redact_pii)

    def _commit_inherited_context_pin(self, context, redact_pii: bool, session_key: Optional[str]) -> bool:
        """Re-key an inherited ``/branch`` pin to this session's own render key, keeping the parent's
        bytes. Called only once a human turn that carried the branch note persisted its transcript
        (the note rides that user row's ``api_content``, so later replays keep the correction).
        After adoption the usual pin rules apply: a later real metadata change (rename, /sethome)
        re-renders once. Returns True when a sentinel was adopted; a sentinel evicted mid-turn
        (hygiene, model switch) leaves nothing to adopt and the next turn renders its own context."""
        state = self._peek_session_state(session_key) if session_key else None
        pin = state.conversation.ephemeral_pin if state else None
        if pin is None or pin[0] != BRANCH_INHERITED_PIN_KEY or pin[2] != redact_pii:
            return False
        state.conversation.ephemeral_pin = (self._ephemeral_change_key(context, redact_pii), pin[1], pin[2])
        return True

    def _pinned_channel_inputs(
        self, session_key: Optional[str], channel_prompt: Optional[str], source: SessionSource, *, internal: bool,
    ):
        """``(channel_prompt, source)`` for this turn's agent run.

        The ephemeral system prompt also appends ``channel_prompt`` and the ``channel_overrides``
        prompt (looked up by chat/thread/``parent_chat_id``). Events with no channel inputs of
        their own (internal events, and synthetic goal/heartbeat/resume turns — see
        ``MessageEvent.inherit_channel_pin``) carry ``channel_prompt=None`` and a source without
        ``parent_chat_id``, so they dropped both and toggled the system prompt like the context pin
        did. Human turns record their inputs; turns that ask to reuse the pin get them back
        (``_rehydrate_prompt_pins`` restores both after a restart)."""
        if not session_key:
            return channel_prompt, source
        if not internal:
            self._session_state(session_key).conversation.channel_pin = (channel_prompt, source.parent_chat_id)
            return channel_prompt, source
        state = self._peek_session_state(session_key)
        pin = state.conversation.channel_pin if state else None
        if pin is None:
            return channel_prompt, source
        pinned_prompt, pinned_parent = pin
        if pinned_parent and not source.parent_chat_id:
            from gateway.session_identity import replace_source
            source = replace_source(source, parent_chat_id=pinned_parent)
        return pinned_prompt, source

    @staticmethod
    def _ephemeral_change_key(context, redact_pii: bool) -> str:
        """Hash the exact inputs ``build_session_context_prompt`` renders. Invariant
        (test_prompt_tail_freeze.py): any input whose change alters the rendered bytes MUST appear
        here — omission means a stale pinned prompt; extras only re-render."""
        import hashlib
        src = context.source

        def _s(v) -> str:
            return str(v or "")

        discord_ids: tuple = ()
        discord_tools = ""
        if src.platform == Platform.DISCORD:
            from gateway.session import _discord_tools_loaded
            discord_tools = "1" if _discord_tools_loaded() else "0"
            # message_id is not rendered (value nor presence): it arrives per-turn in the user message.
            discord_ids = (
                _s(src.guild_id), _s(src.parent_chat_id), _s(src.thread_id), _s(src.chat_id),
            )
        # Slack's capability-aware platform note is gated on _slack_tools_loaded() — the gate state must
        # be in the key (same parity contract as the Discord gate above) so a config / MCP-registration
        # flip re-renders once instead of serving a stale pinned note for the rest of the session.
        slack_tools = ""
        if src.platform == Platform.SLACK:
            from gateway.session import _slack_tools_loaded
            slack_tools = "1" if _slack_tools_loaded() else "0"
        try:
            from hermes_constants import display_hermes_home
            home_display = str(display_hermes_home())
        except Exception:
            home_display = ""
        key_tuple = (
            src.platform.value if src.platform else "",
            _s(src.chat_id), _s(src.thread_id), _s(src.chat_type), _s(src.chat_name), _s(src.chat_topic),
            _s(src.user_name), _s(src.user_id), _s(getattr(src, "profile", None)),
            bool(context.shared_multi_user_session), discord_ids, discord_tools, slack_tools,
            tuple(p.value for p in context.connected_platforms),
            tuple(
                (p.value, _s(getattr(hc, "name", "")), _s(getattr(hc, "chat_id", "")))
                for p, hc in context.home_channels.items()
            ),
            bool(redact_pii), home_display,
        )
        return hashlib.sha256(repr(key_tuple).encode("utf-8")).hexdigest()

    def _evict_cached_agent(self, session_key: str, *, commit_memory: bool = False,
                            release_after_turn: bool = False) -> None:
        """Remove a cached agent (/new, /model, ...) and soft-release its LLM client pool (AIAgent
        holds reference cycles; without it RSS grows across /new). Soft = frees clients and child
        subagents but PRESERVES terminal sandbox / browser / bg processes since the session may
        resume; true boundaries call ``_cleanup_agent_resources`` first. Cleanup runs on a daemon
        thread so ``_agent_cache_lock`` never spans slow socket teardown.

        Pops the entry AND soft-releases the evicted agent's LLM client pool so the httpx connection
        (sockets + held buffers) is freed promptly rather than waiting on CPython GC — AIAgent holds
        reference cycles (callbacks, tool state) that delay refcount collection, so a manual release is
        required to keep gateway RSS flat across many /new, /model, undo and reset operations (#29298, same
        leak class as #25315).

        ``release_after_turn``: an agent still mid-turn is released when that turn's running slot
        clears (``_release_running_agent_state``) instead of being left to the garbage collector.
        """
        from gateway.run import _AGENT_PENDING_SENTINEL
        # Prompt-stability state rides the agent-cache lifecycle: a fresh agent must re-render its
        # session-context bytes (the pin) and re-see the current voice-channel state once.
        state = self._peek_session_state(session_key)
        if state is not None:
            state.conversation.ephemeral_pin = None
            state.conversation.vc_last = None
        # Tests build runners with ``_agent_cache_lock = None``; evict lock-free then. With the lock
        # present ``_agent_cache`` is read directly (an initialized runner always has it).
        _lock = getattr(self, "_agent_cache_lock", None)
        evicted = None
        if _lock:
            with _lock:
                evicted = self._agent_cache.pop(session_key, None)
        else:
            _cache = getattr(self, "_agent_cache", None)
            if _cache is not None:
                evicted = _cache.pop(session_key, None)
        agent = _first_agent(evicted)
        # Never tear down an agent that's mid-turn — its client, sandbox and child subagents are in use.
        if agent is None or agent is _AGENT_PENDING_SENTINEL:
            return
        if id(agent) in self._running_agent_ids():
            if release_after_turn and state is not None:
                state.turn.retired_agents.append(agent)
            return
        if commit_memory:
            target, args = self._commit_then_release_soft, (agent, session_key, True)
        else:
            target, args = self._release_evicted_agent_soft, (agent,)
        self._spawn_release_thread(target, args, f"agent-evict-{str(session_key)[:24]}", inline_fallback=True,
                                   session_key=session_key)

    def _evict_cached_agent_at_boundary(self, session_key: str) -> None:
        """Reset and compress end the conversation the provider was tracking, so the old agent's
        transcript is committed (``on_session_end``) before its clients go; a plain evict is not."""
        self._evict_cached_agent(session_key, commit_memory=True)

    def _spawn_release_thread(self, target, args: tuple, name: str, *, inline_fallback: bool,
                              session_key: Optional[str] = None) -> None:
        """Run a release on a daemon thread. ``inline_fallback`` runs it inline (best-effort) when no
        thread can start (interpreter shutdown); otherwise a spawn failure propagates, as on main.
        The thread runs inside the owning profile's scope (see ``_run_release_in_profile_scope``)."""
        import contextvars
        ctx = contextvars.copy_context()
        try:
            threading.Thread(target=ctx.run, args=(self._run_release_in_profile_scope, target, args, session_key),
                             daemon=True, name=name).start()
        except Exception:
            if not inline_fallback:
                raise
            with suppress(Exception):
                ctx.run(self._run_release_in_profile_scope, target, args, session_key)

    def _run_release_in_profile_scope(self, target, args: tuple, session_key: Optional[str]) -> None:
        """Call ``target(*args)`` under the profile that OWNS ``session_key``.

        Threads start with an EMPTY context, so a bare thread would commit end-of-session memory
        (provider ``on_session_end`` reads credentials/home at call time) under the launch profile.
        And the LRU-cap eviction runs inside the REQUESTING turn, whose agent may belong to another
        profile — so "some scope is present" is not enough either. The owner comes from the session
        key: a named profile's home, else the DEFAULT profile (``agent:main:`` keys), which is the
        root Hermes dir even when the gateway was launched under a named profile. A STANDALONE gateway
        (``multiplex_profiles`` off, process flag flipped by touching a second home) serves only its
        launch profile, so its ``agent:main:`` keys are that profile's, as for its turns
        (``_standalone_launch_scope``). The owner's scope is entered unless the current one already is it."""
        from agent.secret_scope import current_secret_scope, is_multiplex_active
        scope = nullcontext()
        if is_multiplex_active():
            from gateway.run import _profile_runtime_scope
            from hermes_constants import (
                get_default_hermes_root, get_hermes_home, get_process_hermes_home, hermes_home_key)
            owner = None
            store = getattr(self, "session_store", None)
            if session_key and store is not None:
                try:
                    owner = store._profile_home_for_key(session_key)
                except Exception:
                    logger.warning("Could not resolve the owning profile for %s; releasing under the default profile",
                                   session_key, exc_info=True)
                else:
                    named_for = getattr(store, "_named_profile_for_key", None)
                    named = named_for(session_key) if owner is None and named_for is not None else None
                    if named:  # a profile whose home is gone: the memory guard refuses its hooks under root
                        logger.warning("Profile %r owning %s has no home; releasing under the default profile, "
                                       "so its end-of-session memory is not saved", named, session_key)
            standalone = owner is None and not getattr(getattr(self, "config", None), "multiplex_profiles", False)
            owner_home = Path(owner) if owner else get_process_hermes_home() if standalone else get_default_hermes_root()
            # No key names no owner: an in-turn caller's own scope is the owner's, never swap it for the default.
            if current_secret_scope() is None or (session_key and hermes_home_key(get_hermes_home()) != hermes_home_key(owner_home)):
                scope = self._standalone_launch_scope() if standalone else _profile_runtime_scope(owner_home)
        with scope:
            target(*args)

    def _commit_memory_before_soft_evict(self, agent: Any, key: str, boundary: bool = False) -> None:
        """Commit the live transcript to memory providers before resource-only eviction. A session
        boundary (reset, compress) also ends the context engine's session; that engine can run without a provider."""
        if agent is None or not hasattr(agent, "commit_memory_session"):
            return
        has_provider = getattr(agent, "_memory_manager", None) is not None
        has_engine = boundary and getattr(agent, "context_compressor", None) is not None
        if not has_provider and not has_engine:
            return
        try:
            messages = getattr(agent, "_session_messages", None)
            agent.commit_memory_session(messages if isinstance(messages, list) else None)
            logger.debug(
                "Committed on_session_end extraction before soft-evicting "
                "session=%s (resource eviction)", key,
            )
        except Exception as _e:
            logger.debug("Pre-evict memory commit failed for %s: %s", key, _e)

    def _commit_then_release_soft(self, agent: Any, key: str, boundary: bool = False) -> None:
        """Commit end-of-session memory (if warranted), then soft-release — on the daemon eviction
        thread. Order matters: commit needs the live memory manager before ``release_clients``."""
        self._commit_memory_before_soft_evict(agent, key, boundary)
        self._release_evicted_agent_soft(agent)

    def _release_evicted_agent_soft(self, agent: Any) -> None:
        """Soft cleanup for cache-evicted agents: unlike _cleanup_agent_resources, the session may
        resume, so terminal sandbox, browser daemon and bg processes outlive the AIAgent instance."""
        if agent is None:
            return
        with suppress(Exception):
            if hasattr(agent, "release_clients"):
                agent.release_clients()
            else:
                # Older agent instance (shouldn't happen in practice) — legacy full-close path.
                self._cleanup_agent_resources(agent)
        # Free conversation history — tens of MB of tool output on heavy 100+-tool-call sessions.
        # release_clients() preserves session tool state for resume, but the message list is rebuilt from
        # persisted session JSON on the next turn, so dropping it here is safe.
        if hasattr(agent, "_session_messages"):
            agent._session_messages = []
        # _db_flush_scan_prefix (run_agent.py, stamped on every successful flush) is a shallow copy
        # sharing every message dict of the flushed transcript, so leaving it pins the multi-MB strings
        # this eviction frees. Pressure-evictable agents have flushed by definition, so it's populated.
        if hasattr(agent, "_db_flush_scan_prefix"):
            agent._db_flush_scan_prefix = None

    def _cached_agent_count(self) -> int:
        """Live entries in the agent cache. Read lock-free by the runtime-status writer thread's
        lcm connections gauge (``len`` of an OrderedDict is atomic under the GIL)."""
        return len(getattr(self, "_agent_cache", None) or ())

    def _agent_cache_bounds(self):
        """Operator-configured agent-cache bounds, resolved once per process (lazily, not in
        ``__init__``, so ``__new__``-constructed test / slash-command runners work too)."""
        from gateway.run import _load_gateway_config
        bounds = getattr(self, "_agent_cache_bounds_cache", None)
        if bounds is None:
            from gateway.agent_cache_pressure import resolve_agent_cache_bounds
            try:
                bounds = resolve_agent_cache_bounds(_load_gateway_config())
            except Exception as _e:
                logger.debug("Agent cache bounds config read failed: %s", _e)
                # Resolve from an empty config rather than bare AgentCacheBounds(): the dataclass default
                # has memory_high_mb=None (pressure pass OFF) but an *absent* section means "auto" — a
                # transient config read failure must not permanently disable the OOM valve.
                bounds = resolve_agent_cache_bounds({})
            self._agent_cache_bounds_cache = bounds
        return bounds

    def _agent_cache_cap(self) -> int:
        """Effective LRU cap — the configured override, else the default."""
        from gateway.run import _AGENT_CACHE_MAX_SIZE
        return self._agent_cache_bounds().max_size or _AGENT_CACHE_MAX_SIZE

    def _sweep_agent_cache_under_pressure(self) -> int:
        """Shed cached transcripts once the gateway heap nears its budget; returns count evicted.

        The LRU cap counts entries and the idle sweep counts seconds; neither knows one cached agent
        pins a full ``_session_messages`` transcript (tens of MB), so RSS climbs until the cgroup
        throttles. Above the anonymous-RSS budget this soft-evicts LRU agents (transcript rebuilt
        from the persisted session next turn). Never touched: agents mid-turn, the most recently
        used sessions, and transcripts not yet on disk.

        A gateway serving many chats can hold every warm transcript for the TTL window.
        Pressure eviction bounds that heap before the cgroup throttles and SIGTERM can
        no longer flush inside systemd's stop timeout (#80764).
        """
        from gateway.run import _AGENT_PENDING_SENTINEL
        from gateway.agent_cache_pressure import (
            plan_pressure_evictions, read_anon_rss_mb, transcript_persistence_caught_up
        )
        bounds = self._agent_cache_bounds()
        _cache = getattr(self, "_agent_cache", None)
        _lock = getattr(self, "_agent_cache_lock", None)
        # Nothing cached — whatever is using the heap, it isn't us, and warning about it every tick
        # would point at the wrong subsystem.
        if not bounds.memory_high_mb or not _cache or _lock is None:
            return 0
        rss_mb = read_anon_rss_mb()
        if rss_mb is None or rss_mb < bounds.memory_high_mb:
            return 0
        running_ids = self._running_agent_ids()

        def _is_live(agent: Any) -> bool:
            return agent is not None and agent is not _AGENT_PENDING_SENTINEL and id(agent) not in running_ids

        def _is_evictable(key: str, agent: Any) -> bool:
            return _is_live(agent) and transcript_persistence_caught_up(agent)

        with _lock:
            ordered = [(key, _first_agent(entry)) for key, entry in _cache.items()]
            plan = plan_pressure_evictions(
                ordered, is_evictable=_is_evictable, max_evictions=bounds.max_evictions_per_pass,
                protect_recent=bounds.protect_recent,
            )
            for key, _ in plan:
                _cache.pop(key, None)
        if not plan:
            _mid_turn = sum(1 for _, a in ordered if a is not None and id(a) in running_ids)
            _unflushed = sum(1 for _, a in ordered if _is_live(a) and not transcript_persistence_caught_up(a))
            logger.warning(
                "Agent cache pressure: anon RSS %dMB over budget %dMB but no "
                "evictable session (%d cached, %d mid-turn, %d blocked on "
                "un-flushed persistence)%s",
                rss_mb, bounds.memory_high_mb, len(ordered), _mid_turn, _unflushed,
                (
                    " — transcripts are not reaching the session DB "
                    "(session persistence disabled or failing?); the memory "
                    "valve cannot shed sessions until they persist."
                    if _unflushed and not _mid_turn
                    else " — memory will keep climbing until those turns finish."
                ),
            )
            return 0
        evicted_count = len(plan)
        logger.warning(
            "Agent cache pressure: anon RSS %dMB over budget %dMB — evicting %d LRU session(s): %s",
            rss_mb, bounds.memory_high_mb, evicted_count, ", ".join(key for key, _ in plan),
        )
        # Every eviction path funnels through _release_agent_off_loop (t_fc4d28db): when the daemon
        # thread cannot start it releases inline, but never from a coroutine's own body.
        self._release_agent_off_loop(self._release_pressure_batch, plan, name="agent-cache-pressure")
        # _release_pressure_batch drains `plan` in place (so the trim runs with no lingering agent
        # refs) — len(plan) is 0 once the daemon thread finishes, hence the pre-captured count.
        return evicted_count

    def _release_pressure_batch(self, plan: list[tuple]) -> None:
        """Release a pressure-evicted batch sequentially on one daemon thread, then ``malloc_trim`` so
        RSS actually falls. The plan is drained (``pop`` + ``del``), not iterated, so no local
        reference pins evicted agents during ``gc.collect`` + trim (else the valve over-evicts)."""
        while plan:
            key, agent = plan.pop(0)  # FIFO — evict LRU-first order preserved
            try:
                # Pressure sweeps run from the unscoped housekeeping watcher: enter each owner's scope.
                self._run_release_in_profile_scope(self._commit_then_release_soft, (agent, key), key)
            except Exception as _e:
                logger.debug("Pressure release failed for %s: %s", key, _e)
            del agent
        with suppress(Exception):
            from hermes_cli.mem_trim import trim_memory
            trim_memory(force=True, reason="agent_cache_pressure")

    def _enforce_agent_cache_cap(self) -> None:
        """Evict oldest cached agents past the LRU cap (requires _agent_cache_lock); cleanup on a
        daemon thread. Mid-turn agents are SKIPPED, so the cache may stay over cap until the next
        insert."""
        _cache = getattr(self, "_agent_cache", None)
        # OrderedDict.popitem(last=False) pops oldest; plain dict lacks the arg so skip enforcement
        # if a test fixture swapped the cache type.
        if _cache is None or not hasattr(_cache, "move_to_end"):
            return
        # Snapshot of agent instances mid-turn, keyed by id() so lookup is O(1) and independent of
        # AIAgent.__eq__ (which MagicMock overrides in tests).
        running_ids = self._running_agent_ids()
        # Walk LRU → MRU; only the first (size - cap) LRU positions are candidates. An active slot is
        # SKIPPED rather than evicting a newer entry — that would penalise a fresh session (no cache
        # history) to protect a long-running one. Cache may stay over cap until the next insert.
        cap = self._agent_cache_cap()
        candidates = [(key, _tuple_agent(_cache.get(key))) for key in list(_cache.keys())[:max(0, len(_cache) - cap)]]
        evict_plan = [(key, agent) for key, agent in candidates if agent is None or id(agent) not in running_ids]
        for key, _ in evict_plan:
            _cache.pop(key, None)
        remaining_over_cap = len(_cache) - cap
        if remaining_over_cap > 0:
            logger.warning(
                "Agent cache over cap (%d > %d); %d excess slot(s) held by "
                "mid-turn agents — will re-check on next insert.",
                len(_cache), cap, remaining_over_cap,
            )
        for key, agent in evict_plan:
            logger.info("Agent cache at cap; evicting LRU session=%s (cache_size=%d)", key, len(_cache))
            if agent is not None and not self._compact_then_release(key, agent):
                # Commit end-of-session memory, then soft-release, both on the daemon thread so the
                # (possibly network-bound) provider call never blocks the held cache lock.
                self._spawn_release_thread(self._commit_then_release_soft, (agent, key), f"agent-cache-evict-{key[:24]}",
                                           inline_fallback=False, session_key=key)

    def _sweep_idle_cached_agents(self) -> int:
        """Evict cached agents idle past their own idle TTL (``stamp_idle_policy``; lock acquired internally;
        cleanup on daemon threads); returns the number evicted. SKIPPED, for a later sweep: agents mid-turn, with
        a compaction queued or running (it needs the live agent), or with rows not yet on disk (the only copy)."""
        from gateway.agent_cache_pressure import transcript_persistence_caught_up
        _cache = getattr(self, "_agent_cache", None)
        _lock = getattr(self, "_agent_cache_lock", None)
        if _cache is None or _lock is None:
            return 0
        now = time.time()
        to_evict: list[tuple] = []
        running_ids = self._running_agent_ids()
        compacting = self.__dict__.get("_cache_expiry_jobs", {})
        with _lock:
            for key, entry in list(_cache.items()):
                agent = _tuple_agent(entry)
                if agent is None or id(agent) in running_ids or key in compacting:
                    continue  # in use — don't tear it down
                last_activity = getattr(agent, "_last_activity_ts", None)
                if last_activity is None or (now - last_activity) <= agent_idle_ttl(agent):
                    continue
                if not transcript_persistence_caught_up(agent):
                    continue
                to_evict.append((key, agent))
            for key, _ in to_evict:
                _cache.pop(key, None)
        for key, agent in to_evict:
            logger.info("Agent cache idle-TTL evict: session=%s (idle=%.0fs)", key, now - getattr(agent, "_last_activity_ts", now))
            if self._compact_then_release(key, agent):
                continue  # step 2 at release: compacted first, released by that job
            self._spawn_release_thread(self._commit_then_release_soft, (agent, key), f"agent-cache-idle-{key[:24]}",
                                       inline_fallback=False, session_key=key)
        return len(to_evict)
