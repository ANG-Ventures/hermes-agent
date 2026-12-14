"""Persistent reasoning (GPT-6.3 Astra): an explicit, session-only mode, never an effort level.

Contract (https://developers.openai.com/api/docs/guides/persistent-reasoning, read 2026-12-12):
the Responses request carries ``reasoning.experimental.persistent.deadline = "24h"`` (the only
value), includes the hosted ``{"type": "clock"}`` tool, and leaves ``reasoning.effort`` UNSET
(effort and persistent are mutually exclusive). ``truncation`` is not supported with it.

Routes (evidence in hermes-agent PR for t_470c9456):

- api.openai.com Responses (``openai`` provider, codex_responses): the documented contract. SUPPORTED.
- a relay whose provider profile sets ``persistent_reasoning_passthrough = True`` (it forwards the
  Responses body verbatim to api.openai.com): SUPPORTED, opt-in per profile.
- ChatGPT subscription through the official Codex App Server (``openai-codex`` with ``api_mode ==
  "codex_app_server"``, i.e. ``/codex-runtime on``): SUPPORTED, gated per turn. The official
  contract is ``turn/start.effort = "persistent"`` (codex-rs rust-v0.177.4
  ``app-server-protocol/src/protocol/v2/turn.rs``; the client itself maps it to the wire and adds the
  catalog's ``persistent_turn_budget``). Before any ``turn/start`` the session proves, on the live
  client: the app-server is codex >= 0.177.1 (``initialize.userAgent``), ``account/read`` reports a
  ChatGPT sign-in (an API key would bill the paid API, refused), the thread's provider is codex's
  built-in ``openai`` (ChatGPT auth routes it to chatgpt.com/backend-api/codex), and ``model/list``
  offers ``persistent`` for the model. Any miss refuses before ``turn/start``; nothing falls back.
- ChatGPT Codex backend over Hermes's own Responses client (``openai-codex``, ``codex_responses``):
  the client would have to imitate codex's prompt encoding (codex-cli 0.177.1 sends
  ``reasoning.effort = "disabled"`` plus a deadline developer message). REFUSED; the refusal names
  ``/codex-runtime on``.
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
#: Oldest codex app-server proven to accept ``turn/start.effort = "persistent"`` (catalog + capture, t_470c9456).
MIN_CODEX_PERSISTENT_VERSION = (0, 177, 1)
#: codex's built-in provider id; with a ChatGPT sign-in it targets chatgpt.com/backend-api/codex
#: (codex-rs ``model-provider-info/src/lib.rs``).
CODEX_CHATGPT_PROVIDER_ID = "openai"
#: How often a waiting persistent App Server turn refreshes agent liveness (the gateway inactivity
#: watchdog then sees a live turn; the single turn deadline above bounds it instead).
PERSISTENT_WAIT_TICK_S = 60.0
_APP_SERVER_GUIDANCE = ("for the ChatGPT subscription use provider `openai-codex` with `/codex-runtime on` "
                        "(official Codex App Server); for the API use provider `openai`")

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
    name = str(provider or "").strip().lower()
    if not api_mode:
        return Verdict(False, f"the route of provider `{provider}` could not be resolved (no api_mode)")
    if api_mode == "codex_app_server":
        if name != "openai-codex":
            return Verdict(False, f"the Codex App Server trial is for provider `openai-codex` (ChatGPT sign-in); "
                                  f"this session's provider is `{provider}`")
        return Verdict(True, "official Codex App Server, turn/start effort=persistent on the ChatGPT subscription; "
                             "ChatGPT sign-in and catalog support are checked before every turn")
    if api_mode != "codex_responses":
        return Verdict(False, f"provider `{provider}` sends {api_mode}, not the Responses API: chat/completions has "
                              f"no reasoning.experimental field (cpa copies reasoning_effort verbatim); "
                              f"{_APP_SERVER_GUIDANCE}")
    if is_codex_backend or name == "openai-codex":
        return Verdict(False, "Hermes's own ChatGPT Codex client would have to imitate codex's private encoding "
                              "(codex-cli 0.177.1 sends reasoning.effort=disabled plus a deadline developer message); "
                              "run `/codex-runtime on` so the official Codex App Server sends it")
    if _host(base_url) == _OPENAI_API_HOST:
        return Verdict(True, "api.openai.com Responses: reasoning.experimental.persistent.deadline=24h + clock tool")
    profile = _profile(provider)
    if profile is not None and getattr(profile, "persistent_reasoning_passthrough", False) is True:
        return Verdict(True, f"provider `{provider}` declares a verbatim Responses passthrough to api.openai.com")
    return Verdict(False, f"endpoint `{_host(base_url) or base_url or 'unknown'}` is not api.openai.com and provider "
                          f"`{provider}` does not declare persistent_reasoning_passthrough")


def selection_verdict(provider: Any, model: Any, *, base_url: Any = None, api_mode: Any = None,
                      runtime: Any = None) -> Verdict:
    """``route_verdict`` for a slash command that knows only the session's provider/model (base_url/api_mode
    when the surface has them). Unknown pieces come from the provider profile; still fails closed.
    ``runtime`` is ``model.openai_runtime``: ``codex_app_server`` puts an ``openai-codex`` session on the App Server."""
    name = str(provider or "").strip().lower()
    if name == "openai-codex" and str(runtime or "").strip().lower() == "codex_app_server":
        api_mode = "codex_app_server"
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


def _codex_version(user_agent: Any) -> Optional[tuple[int, int, int]]:
    """``(major, minor, patch)`` from ``initialize.userAgent`` (``<originator>/<semver> (...)``), else None."""
    import re

    match = re.search(r"/(\d+)\.(\d+)\.(\d+)", str(user_agent or ""))
    return tuple(int(g) for g in match.groups()) if match else None  # type: ignore[return-value]


def app_server_preflight(request: Any, *, init_result: Any, thread_model_provider: Any, model: Any,
                         max_pages: int = 10) -> tuple[Optional[str], dict]:
    """Prove a Codex App Server can run a persistent turn on the ChatGPT subscription, BEFORE ``turn/start``.

    ``request(method, params)`` is the live JSON-RPC client. Returns ``(refusal, facts)``: ``refusal`` is a
    reason string (the caller sends nothing further) or None; ``facts`` carries what was read
    (``default_effort`` of the model, for the switch back). Every unknown answer refuses."""
    facts: dict = {}
    version = _codex_version((init_result or {}).get("userAgent") if isinstance(init_result, dict) else None)
    if version is None or version < MIN_CODEX_PERSISTENT_VERSION:
        have = ".".join(map(str, version)) if version else "unknown"
        need = ".".join(map(str, MIN_CODEX_PERSISTENT_VERSION))
        return f"the Codex App Server is {have}; persistent needs codex >= {need} (update the codex CLI)", facts
    account_result = request("account/read", {})
    account = account_result.get("account") if isinstance(account_result, dict) else None
    kind = account.get("type") if isinstance(account, dict) else None
    if kind != "chatgpt":
        what = "not signed in" if account is None else f"signed in with `{kind}`"
        return (f"Codex is {what}; the persistent subscription trial needs a ChatGPT sign-in (`codex login`). "
                "Refused rather than bill the paid API"), facts
    facts["plan_type"] = account.get("planType")
    if str(thread_model_provider or "") != CODEX_CHATGPT_PROVIDER_ID:
        return (f"the Codex thread uses model provider `{thread_model_provider or 'unknown'}`, not codex's built-in "
                f"`{CODEX_CHATGPT_PROVIDER_ID}` (ChatGPT backend)"), facts
    wire = _wire_model(model)
    entry, cursor = None, None
    for _ in range(max_pages):
        page = request("model/list", {"includeHidden": True, **({"cursor": cursor} if cursor else {})})
        for candidate in (page.get("data") or []) if isinstance(page, dict) else []:
            if isinstance(candidate, dict) and wire in {str(candidate.get("model") or ""), str(candidate.get("id") or "")}:
                entry = candidate
                break
        cursor = page.get("nextCursor") if isinstance(page, dict) else None
        if entry is not None or not cursor:
            break
    if entry is None:
        return f"the signed-in ChatGPT catalog (model/list) does not list `{wire}`", facts
    efforts = {str((opt or {}).get("reasoningEffort") or "") for opt in entry.get("supportedReasoningEfforts") or []
               if isinstance(opt, dict)}
    if PERSISTENT not in efforts:
        return (f"the signed-in ChatGPT catalog does not offer `persistent` for `{wire}` "
                f"(offers: {', '.join(sorted(e for e in efforts if e)) or 'none'})"), facts
    facts["default_effort"] = entry.get("defaultReasoningEffort")
    return None, facts


def display_label() -> str:
    return f"{PERSISTENT} ({PERSISTENT_DEADLINE} deadline, session only)"


def parse_selection(value: Any) -> Optional[str]:
    """``"persistent"`` when the typed /reasoning argument selects the mode, else None."""
    return PERSISTENT if str(value or "").strip().lower() == PERSISTENT else None


__all__ = [
    "PERSISTENT", "PERSISTENT_DEADLINE", "PERSISTENT_MODELS", "PERSISTENT_REQUEST_TIMEOUT_S",
    "PersistentReasoningUnsupported", "Verdict", "persistent_config", "is_persistent_config", "strip_for_child",
    "route_verdict", "selection_verdict", "agent_verdict", "raise_unless", "require_supported", "is_persistent_wire",
    "apply_wire", "display_label", "parse_selection", "MIN_CODEX_PERSISTENT_VERSION", "CODEX_CHATGPT_PROVIDER_ID",
    "PERSISTENT_WAIT_TICK_S", "app_server_preflight",
]
