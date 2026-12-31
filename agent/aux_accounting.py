"""Ambient session-accounting context for auxiliary LLM calls.

Aux calls (vision, compression, title generation, web_extract, session_search, ...) go
through ``agent.auxiliary_client`` which has no session handle, so their usage was
historically discarded. The agent loop publishes its store, storage interface handle and session id here
(mirroring ``agent.portal_tags``) and the aux client records usage at its single
response-validation chokepoint. ContextVar semantics isolate concurrent agents, propagate
to worker threads via ``tools.context`` and to asyncio tasks automatically.
"""

from __future__ import annotations

import logging
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional

logger = logging.getLogger(__name__)
_capture: ContextVar[Optional[list]] = ContextVar('aux_accounting_capture', default=None)


@contextmanager
def capture_aux_accounting():
    """Collect usage-only events for a request-owned subprocess to return to its caller."""
    events = []
    token = _capture.set(events)
    try:
        yield events
    finally:
        _capture.reset(token)


def _capture_event(kind, response, task, **metadata):
    events = _capture.get()
    if events is None:
        return False
    raw = getattr(response, 'usage', None)
    usage = json.loads(json.dumps(raw, default=lambda value: (
        value.model_dump() if hasattr(value, 'model_dump') else vars(value)
    )))
    events.append(dict(kind=kind, task=task, usage=usage,
                       model=getattr(response, 'model', '') or '',
                       service_tier=getattr(response, 'service_tier', None), **metadata))
    return True


def replay_aux_accounting(events):
    """Record each completed child call exactly once in the caller's ambient contexts."""
    for event in events:
        response = SimpleNamespace(usage=event['usage'], model=event['model'],
                                   service_tier=event.get('service_tier'))
        if event['kind'] == 'usage':
            record_aux_usage(response, event['task'], provider=event['provider'], base_url=event['base_url'])
        elif event['kind'] == 'api_call':
            record_aux_api_call(response, event['task'], event['route_info'],
                                route_id=event['route_id'], pool_headers=event['pool_headers'])

# (session_db, interface handle or None, session_id) for the active agent turn, or None outside one.
_accounting: ContextVar[Optional[tuple]] = ContextVar("aux_accounting_context", default=None)

# MoA advisor/aggregator usage is already folded into conversation_loop's
# update_token_counts delta (tokens AND cost); recording it here would double-count.
_EXCLUDED_TASKS = frozenset({"moa_reference", "moa_aggregator"})


@dataclass(frozen=True)
class ServingCredential:
    """The credential an aux attempt that succeeded authenticated with, bound to the URL it went to.

    ``api_key`` is the client's static key, or None when a credential source (``key_cmd``, Entra ID)
    served it: pricing never mints a token of its own. Accounting-only; never persisted or repr'd.
    """
    base_url: str
    api_key: Optional[str] = field(repr=False)

    @classmethod
    def of(cls, client: Any) -> Optional[ServingCredential]:
        """The *client*'s credential, None without a client, a URL or a readable key."""
        base_url = str(getattr(client, "base_url", "") or "")
        if not base_url:
            return None
        # The SDK parks a token source in ``_api_key_provider`` and writes each minted token to
        # ``.api_key``; wrapper clients (native Anthropic) keep the token source in ``.api_key`` itself.
        api_key = getattr(client, "api_key", None)
        if callable(getattr(client, "__dict__", {}).get("_api_key_provider")) or callable(api_key):
            return cls(base_url, None)
        return cls(base_url, api_key.strip() or None) if isinstance(api_key, str) else None

    def serves(self, base_url: Optional[str]) -> bool:
        return bool(base_url) and self.base_url.rstrip("/") == str(base_url).rstrip("/")


def set_accounting_context(session_db: Any, session_id: Optional[str], *, persistence: Any = None):
    """Publish the active session's accounting handles; returns the token for ``reset_accounting_context``.

    ``None`` handles (no DB / no session id) clear the context. Usage records through the
    writer handle ``persistence`` when it is one beside ``session_db``, else on ``session_db``.
    """
    if session_db is None or not session_id:
        return _accounting.set(None)
    from agent.agent_init_session import writer_interface
    return _accounting.set((session_db, writer_interface(persistence, session_db), session_id))


def reset_accounting_context(token) -> None:
    """Restore the previous accounting context (pair with ``set_...``)."""
    try:
        _accounting.reset(token)
    except Exception:
        _accounting.set(None)


def get_accounting_context() -> Optional[tuple]:
    """Return ``(session_db, session_id)`` for the active turn, or ``None``."""
    ctx = _accounting.get()
    return None if ctx is None else (ctx[0], ctx[-1])


# (agent, turn_id) of the active agent turn, for the Blackbox per-call ledger
# (``turn_api_calls``). Separate from ``_accounting`` because the ledger needs
# the agent's per-turn sequence allocator and must work without a session DB.
_blackbox_turn: ContextVar[Optional[tuple]] = ContextVar(
    "aux_blackbox_turn", default=None
)


def set_blackbox_turn(agent: Any, turn_id: Optional[str]):
    """Publish the turn aux calls are ledgered under. Returns the reset token."""
    if agent is None or not turn_id:
        return _blackbox_turn.set(None)
    return _blackbox_turn.set((agent, str(turn_id)))


def reset_blackbox_turn(token) -> None:
    try:
        _blackbox_turn.reset(token)
    except Exception:
        _blackbox_turn.set(None)


def get_blackbox_turn() -> Optional[tuple]:
    """Return ``(agent, turn_id)`` for the active turn, or ``None``."""
    return _blackbox_turn.get()


def _usage_api_mode(raw: Any, route_api_mode: Optional[str]) -> str:
    """Usage dialect from the usage object itself (aux clients return
    OpenAI-shaped usage even on Anthropic-routed providers)."""
    def _has(key: str) -> bool:
        val = raw.get(key) if isinstance(raw, dict) else getattr(raw, key, None)
        return isinstance(val, (int, float)) and not isinstance(val, bool)

    if _has("prompt_tokens"):
        return "chat_completions"
    if _has("input_tokens"):
        return route_api_mode or "anthropic_messages"
    return route_api_mode or "chat_completions"


def record_aux_api_call(
    response: Any,
    task: Optional[str],
    route_info: Optional[dict] = None,
    route_id: Optional[str] = None,
    pool_headers: Optional[dict] = None,
) -> None:
    """Ledger one successful auxiliary call in Blackbox ``turn_api_calls``.

    One row per completed non-streaming aux call made inside an agent turn:
    the route's provider/model, usage and cache fields, ``attribution =
    'aux:<task>'`` and ``lane_family = 'aux'`` (so main-lane cache and
    reconciliation readers can exclude it). Turn cost/token totals are not
    touched. Strictly best-effort; no-ops outside a turn and for MoA slots
    (their usage is folded into the main loop's totals, ``_EXCLUDED_TASKS``).
    """
    try:
        if response is None or task in _EXCLUDED_TASKS:
            return
        if _capture_event('api_call', response, task, route_info=route_info,
                          route_id=route_id, pool_headers=pool_headers):
            return
        binding = _blackbox_turn.get()
        if binding is None:
            return
        agent, turn_id = binding
        raw = (response.get("usage") if isinstance(response, dict)
               else getattr(response, "usage", None))
        route = route_info if isinstance(route_info, dict) else {}
        provider = str(route.get("provider") or "")
        model = str(route.get("model") or "")
        if not model or model == "default":
            model = str(getattr(response, "model", "") or "") or model
        api_mode = _usage_api_mode(raw, route.get("api_mode"))
        usage = None
        if raw is not None:
            from agent.usage_pricing import normalize_usage

            # normalize_usage reads provider "anthropic" as the Anthropic
            # dialect regardless of api_mode; the shape decides here.
            norm_provider = "" if (api_mode == "chat_completions"
                                   and provider.strip().lower() == "anthropic") else provider
            usage = normalize_usage(raw, provider=norm_provider, api_mode=api_mode)
        from agent.chat_completion_helpers import _emit_aux_api_call_record

        _emit_aux_api_call_record(
            agent, turn_id,
            task=str(task or "unspecified"),
            provider=provider, model=model, usage=usage, api_mode=api_mode,
            route_id=route_id, pool_headers=pool_headers, base_url=route.get("receipt_origin"),
            wire_sub_key=route.get("wire_sub_key"),
        )
    except Exception:
        logger.debug("Aux Blackbox ledger recording failed (non-fatal)", exc_info=True)


def _pricing_api_key(base_url: Optional[str], serving: Optional[ServingCredential]) -> Optional[str]:
    """Key for the pricing lookup of *base_url* (a keyed endpoint's ``/models`` answers 401 without one).

    The serving attempt's credential when it went to *base_url*: its static key, or none for a
    credential source. Otherwise the key the runtime sends to ``model.base_url`` — unless a live
    credential source owns the main endpoint, so no saved key goes beside it. A failed config reload
    must not discard an otherwise available cost estimate.
    """
    if serving is not None and serving.serves(base_url):
        return serving.api_key
    return main_endpoint_pricing_key(base_url)


def main_endpoint_pricing_key(base_url: Optional[str]) -> Optional[str]:
    """The key Hermes' own pricing lookup sends to *base_url*'s ``/models``, or None to send none.

    A key only when *base_url* is the configured main endpoint (``model.base_url``), so no saved key
    reaches another host; None when a live credential source (``key_cmd``, Entra ID) owns that
    endpoint, and None when config cannot be read (a down config backend included). Published for
    plugins that price a main-endpoint call themselves, such as an observability exporter.
    """
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        from agent.auxiliary_client import _runtime_main_value
        from hermes_cli.config import load_config
        from hermes_cli.runtime_provider_custom import main_endpoint_key_for
        if callable(_runtime_main_value("api_key")):
            return None
        return main_endpoint_key_for(load_config().get("model"), base_url or "") or None
    except (Exception, ConfigBackendUnavailable):  # the backend's outage is a SystemExit
        logger.debug("Aux pricing credential lookup failed; estimating without a key", exc_info=True)
        return None


def record_aux_usage(
    response: Any, task: Optional[str], *, provider: Optional[str] = None,
    base_url: Optional[str] = None, serving: Optional[ServingCredential] = None,
) -> None:
    """Record an auxiliary response's token usage against the ambient session.

    Strictly best-effort (accounting must never break an aux call). No-ops outside an
    agent turn, for main-loop-accounted tasks (``_EXCLUDED_TASKS``), or without usage.
    The model is read from ``response.model`` (accurate after aux provider fallback);
    *provider*/*base_url* reflect the originally-resolved route. *serving* is the credential
    that served the call, for the pricing lookup only.
    """
    try:
        if not task or task in _EXCLUDED_TASKS:
            return
        if _capture_event('usage', response, task, provider=provider, base_url=base_url):
            return
        ctx = _accounting.get()
        if ctx is None:
            return
        session_db, store, session_id = ctx
        raw_usage = getattr(response, "usage", None)
        if raw_usage is None:
            return

        from agent.usage_pricing import (
            USAGE_UNKNOWN_FIELDS, estimate_usage_cost, normalize_usage, with_served_service_tier,
        )

        usage = with_served_service_tier(normalize_usage(raw_usage, provider=provider), response)
        unknown_flags = {
            key: bool(getattr(usage, key, False)) for key in USAGE_UNKNOWN_FIELDS
        }
        if not (
            usage.input_tokens or usage.output_tokens
            or usage.cache_read_tokens or usage.cache_write_tokens
            or usage.reasoning_tokens
            # UNKNOWN != 0: an all-zero canonical usage that carries a
            # discriminator is an UNMEASURED call, not an empty one. Returning
            # early here would drop the only evidence the aux ledger has that
            # its totals are incomplete.
            or any(unknown_flags.values())
        ):
            return
        model = str(getattr(response, "model", "") or "") or "unknown"
        estimated_cost = None
        try:
            cost = estimate_usage_cost(model, usage, provider=provider, base_url=base_url,
                                       api_key=_pricing_api_key(base_url, serving))
            if cost.amount_usd is not None:
                estimated_cost = float(cost.amount_usd)
        except Exception:
            logger.debug("Aux usage cost estimation failed", exc_info=True)
        # Inside a Relay-driven tool callback the thread runs Relay's loop; a worker store refuses
        # synchronous RPC there (#139029).
        from agent.runtime_session_store import call_off_event_loop
        if store is not None:
            from persistence.conversation.usage import TokenCounts
            call_off_event_loop(
                store.usage.record_auxiliary_usage,
                session_id, task, model=model, billing_provider=provider, billing_base_url=base_url,
                tokens=TokenCounts(
                    input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
                    reasoning_tokens=usage.reasoning_tokens,
                ),
                estimated_cost_usd=estimated_cost, **unknown_flags,
            )
            return
        call_off_event_loop(
            session_db.record_auxiliary_usage,
            session_id, task, model=model, billing_provider=provider, billing_base_url=base_url,
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
            reasoning_tokens=usage.reasoning_tokens, estimated_cost_usd=estimated_cost,
            **unknown_flags,
        )
    except Exception:
        logger.debug("Aux usage recording failed (non-fatal)", exc_info=True)
