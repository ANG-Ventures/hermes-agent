"""Persistent reasoning (GPT-6.3 Astra): an explicit, session-only mode, never an effort level.

Contract (https://developers.openai.com/api/docs/guides/persistent-reasoning, read 2026-12-12):
the Responses request carries ``reasoning.experimental.persistent.deadline = "24h"`` (the only
value), includes the hosted ``{"type": "clock"}`` tool, and leaves ``reasoning.effort`` UNSET
(effort and persistent are mutually exclusive). ``truncation`` is not supported with it.

Routes (evidence in hermes-agent PR for t_470c9456):

- api.openai.com Responses (``openai`` provider, codex_responses): the documented contract. SUPPORTED.
- a relay whose provider profile sets ``persistent_reasoning_passthrough = True`` (it forwards the
  Responses body verbatim to api.openai.com): SUPPORTED, opt-in per profile.
- ChatGPT Codex backend (``openai-codex``): codex-cli 0.177.1, captured against a local fake server,
  does NOT send ``reasoning.experimental``; it sends ``reasoning.effort = "disabled"`` plus a
  developer message carrying the catalog's ``persistent_turn_budget`` text and an absolute
  deadline. That encoding is unverified against the backend from here, so the route is REFUSED.
- chat/completions routes (``cpa``, every other ``chat_completions`` provider): the body has no
  ``reasoning`` object to carry ``experimental``; cpa 7be22c060b06 copies ``reasoning_effort``
  verbatim into ``reasoning.effort`` and has no persistent handling. REFUSED.

The mode lives only in a session's reasoning override as ``{"enabled": True, "persistent": True}``;
config keys, ``--global``, delegation/fork children and background reviews never carry it.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

PERSISTENT = "persistent"
PERSISTENT_DEADLINE = "24h"
#: Models the official guide documents persistent reasoning for (wire slugs; ``-900k`` aliases strip to these).
PERSISTENT_MODELS: frozenset[str] = frozenset({"gpt-6.3-astra"})
#: Client-side bound for one persistent request: the 24h server deadline plus 15 min for queueing and
#: the step that may finish after the cutoff. Replaces the minutes-scale stale/idle watchdogs.
PERSISTENT_REQUEST_TIMEOUT_S = 24 * 3600 + 900

_OPENAI_API_HOST = "api.openai.com"
_PERSISTENT_CONFIG = {"enabled": True, "persistent": True}


class PersistentReasoningUnsupported(ValueError):
    """The session asked for persistent reasoning on a route that cannot carry it (never a silent fallback)."""


class Verdict(NamedTuple):
    supported: bool
    reason: str


def persistent_config() -> dict:
    """The session reasoning override for persistent mode (a fresh dict)."""
    return dict(_PERSISTENT_CONFIG)


def is_persistent_config(reasoning_config: Any) -> bool:
    return isinstance(reasoning_config, dict) and reasoning_config.get("persistent") is True


def strip_for_child(reasoning_config: Any) -> Any:
    """What a delegated child / fork / background review inherits: never persistent (None = its own default)."""
    return None if is_persistent_config(reasoning_config) else reasoning_config


def _wire_model(model: Any) -> str:
    """Slot-resolved, namespace-free, ``-900k``-free model id."""
    raw = str(model or "").strip()
    if not raw:
        return ""
    try:
        from hermes_cli.model_registry import slot_resolve

        raw = str(slot_resolve(raw)[0] or raw)
    except Exception:  # noqa: BLE001 - an unreadable slot view leaves the id as written
        pass
    bare = raw.rsplit("/", 1)[-1].strip().lower()
    try:
        from agent.model_metadata import strip_codex_context_variant_suffix

        bare = strip_codex_context_variant_suffix(bare)
    except Exception:  # noqa: BLE001
        pass
    return bare


def _host(base_url: Any) -> str:
    from utils import base_url_hostname

    return base_url_hostname(str(base_url or "")).lower()


def _profile(provider: Any):
    try:
        from providers import get_provider_profile

        return get_provider_profile(str(provider or "").strip().lower())
    except Exception:  # noqa: BLE001
        return None


def route_verdict(*, provider: Any, model: Any, base_url: Any, api_mode: Any,
                  is_codex_backend: bool = False) -> Verdict:
    """Can this exact route carry persistent reasoning? Fails closed on anything not proven."""
    wire = _wire_model(model)
    if wire not in PERSISTENT_MODELS:
        return Verdict(False, f"persistent reasoning is GPT-6.3 Astra only; this session's model is "
                              f"`{wire or model or 'unset'}`")
    if not api_mode:
        return Verdict(False, f"the route of provider `{provider}` could not be resolved (no api_mode)")
    if api_mode != "codex_responses":
        return Verdict(False, f"provider `{provider}` sends {api_mode}, not the Responses API: chat/completions has "
                              "no reasoning.experimental field (cpa copies reasoning_effort verbatim)")
    if is_codex_backend or str(provider or "").strip().lower() == "openai-codex":
        return Verdict(False, "the ChatGPT Codex backend uses a different, unverified encoding "
                              "(codex-cli 0.177.1 sends reasoning.effort=disabled plus a deadline developer message); "
                              "use the `openai` API provider")
    if _host(base_url) == _OPENAI_API_HOST:
        return Verdict(True, "api.openai.com Responses: reasoning.experimental.persistent.deadline=24h + clock tool")
    profile = _profile(provider)
    if profile is not None and getattr(profile, "persistent_reasoning_passthrough", False) is True:
        return Verdict(True, f"provider `{provider}` declares a verbatim Responses passthrough to api.openai.com")
    return Verdict(False, f"endpoint `{_host(base_url) or base_url or 'unknown'}` is not api.openai.com and provider "
                          f"`{provider}` does not declare persistent_reasoning_passthrough")


def selection_verdict(provider: Any, model: Any, *, base_url: Any = None, api_mode: Any = None) -> Verdict:
    """``route_verdict`` for a slash command that knows only the session's provider/model (base_url/api_mode
    when the surface has them). Unknown pieces come from the provider profile; still fails closed."""
    name = str(provider or "").strip().lower()
    profile = _profile(name)
    if api_mode is None:
        api_mode = getattr(profile, "api_mode", None) if profile is not None else None
        if api_mode is None and name == "openai":
            api_mode = "codex_responses"
    if base_url is None:
        base_url = getattr(profile, "base_url", None) if profile is not None else None
        if not base_url and name == "openai":
            base_url = "https://api.openai.com/v1"
    return route_verdict(provider=name, model=model, base_url=base_url, api_mode=api_mode,
                         is_codex_backend=name == "openai-codex")


def agent_verdict(agent: Any) -> Verdict:
    """``route_verdict`` for the live agent's current route (primary or an activated fallback)."""
    is_codex_backend = False
    if getattr(agent, "api_mode", None) == "codex_responses":
        from agent.codex_responses_adapter import classify_responses_route

        is_codex_backend = bool(classify_responses_route(agent).is_codex_backend)
    return route_verdict(provider=getattr(agent, "provider", None), model=getattr(agent, "model", None),
                         base_url=getattr(agent, "base_url", None), api_mode=getattr(agent, "api_mode", None),
                         is_codex_backend=is_codex_backend)


def raise_unless(verdict: Verdict) -> None:
    """Raise :class:`PersistentReasoningUnsupported` for a refused verdict (the message names the way back)."""
    if not verdict.supported:
        raise PersistentReasoningUnsupported(
            f"Persistent reasoning refused: {verdict.reason}. Nothing was sent. "
            "Switch back with `/reasoning medium` (or `/reasoning reset`).")


def require_supported(agent: Any) -> None:
    """Raise :class:`PersistentReasoningUnsupported` unless the agent's route carries persistent reasoning."""
    raise_unless(agent_verdict(agent))


def is_persistent_wire(api_kwargs: Any) -> bool:
    reasoning = api_kwargs.get("reasoning") if isinstance(api_kwargs, dict) else None
    experimental = reasoning.get("experimental") if isinstance(reasoning, dict) else None
    return isinstance(experimental, dict) and isinstance(experimental.get("persistent"), dict)


def apply_wire(kwargs: dict) -> dict:
    """Rewrite Responses kwargs to the persistent contract, in place: ``reasoning.effort`` removed,
    ``reasoning.experimental.persistent.deadline = "24h"``, hosted ``clock`` tool present once,
    ``truncation`` dropped, SDK timeout raised to :data:`PERSISTENT_REQUEST_TIMEOUT_S`."""
    reasoning = {k: v for k, v in dict(kwargs.get("reasoning") or {}).items() if k != "effort"}
    reasoning["experimental"] = {"persistent": {"deadline": PERSISTENT_DEADLINE}}
    kwargs["reasoning"] = reasoning
    tools = [t for t in list(kwargs.get("tools") or []) if not (isinstance(t, dict) and t.get("type") == "clock")]
    kwargs["tools"] = [*tools, {"type": "clock"}]
    kwargs.setdefault("tool_choice", "auto")
    kwargs.pop("truncation", None)
    kwargs["timeout"] = float(PERSISTENT_REQUEST_TIMEOUT_S)
    return kwargs


def display_label() -> str:
    return f"{PERSISTENT} ({PERSISTENT_DEADLINE} deadline, session only)"


def parse_selection(value: Any) -> Optional[str]:
    """``"persistent"`` when the typed /reasoning argument selects the mode, else None."""
    return PERSISTENT if str(value or "").strip().lower() == PERSISTENT else None


__all__ = [
    "PERSISTENT", "PERSISTENT_DEADLINE", "PERSISTENT_MODELS", "PERSISTENT_REQUEST_TIMEOUT_S",
    "PersistentReasoningUnsupported", "Verdict", "persistent_config", "is_persistent_config", "strip_for_child",
    "route_verdict", "selection_verdict", "agent_verdict", "raise_unless", "require_supported", "is_persistent_wire",
    "apply_wire", "display_label", "parse_selection",
]
