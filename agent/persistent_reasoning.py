"""Persistent reasoning (GPT-6.3 Astra): an explicit, session-only mode, never an effort level.

Trial scope (operator ruling on t_470c9456, 2026-12-13): the native ChatGPT subscription through the official
Codex App Server ONLY. Every other route is refused at selection and at execution, never clamped or rerouted.

- ``openai-codex`` (ChatGPT sign-in): SUPPORTED, session only. A persistent session's turns run on the official
  Codex App Server (``session_api_mode``); ``model.openai_runtime`` is never read or written, so other sessions
  keep their route. The official contract is ``turn/start.effort = "persistent"`` (codex-rs rust-v0.177.4
  ``app-server-protocol/src/protocol/v2/turn.rs``; the client maps it to the wire and adds the catalog's
  ``persistent_turn_budget``). Before any ``turn/start`` the session proves, on the live client: codex >= 0.177.1
  (``initialize.userAgent``), ``config/read`` shows codex's built-in ``openai`` provider on its default ChatGPT
  endpoints (no ``openai_base_url`` / ``chatgpt_base_url`` / provider override in any layer), ``account/read`` reports a ChatGPT sign-in (an API key would bill the paid API,
  refused), the thread's provider is codex's built-in ``openai`` (ChatGPT auth routes it to
  chatgpt.com/backend-api/codex), and ``model/list`` offers ``persistent`` for the model. Any miss refuses before
  ``turn/start``; nothing falls back. One deadline (``PERSISTENT_REQUEST_TIMEOUT_S``) bounds the whole turn,
  tool calls included.
- Direct Responses (api.openai.com, the openai-elr credit relay, Hermes's own ChatGPT Codex client): REFUSED.
  Not part of this trial: one deadline and clock-item replay across a multi-request tool loop are not built.
- chat/completions routes (``cpa``, every other ``chat_completions`` provider): REFUSED; the body has no
  ``reasoning`` object to carry the mode and cpa 7be22c060b06 has no persistent handling.

The mode lives only in a session's reasoning override as ``{"enabled": True, "persistent": True}``;
config keys, ``--global``, delegation/fork children and background reviews never carry it.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

PERSISTENT = "persistent"
PERSISTENT_DEADLINE = "24h"
#: Models the official guide documents persistent reasoning for (wire slugs; ``-900k`` aliases strip to these).
PERSISTENT_MODELS: frozenset[str] = frozenset({"gpt-6.3-astra"})
#: The single deadline of one persistent App Server turn (tool calls included): the 24h budget plus 15 min for
#: queueing and the step that may finish after the cutoff.
PERSISTENT_REQUEST_TIMEOUT_S = 24 * 3600 + 900
#: Oldest codex app-server proven to accept ``turn/start.effort = "persistent"`` (catalog + capture, t_470c9456).
MIN_CODEX_PERSISTENT_VERSION = (0, 177, 1)
#: codex's built-in provider id; with a ChatGPT sign-in it targets chatgpt.com/backend-api/codex
#: (codex-rs ``model-provider-info/src/lib.rs``).
CODEX_CHATGPT_PROVIDER_ID = "openai"
#: How often a waiting persistent App Server turn refreshes agent liveness (the gateway inactivity
#: watchdog then sees a live turn; the single turn deadline above bounds it instead).
PERSISTENT_WAIT_TICK_S = 60.0
_APP_SERVER_GUIDANCE = ("the trial runs only on the ChatGPT subscription: switch this session with "
                        "`/model gpt-6.3-astra --provider openai-codex`, then `/reasoning persistent` runs its turns "
                        "on the official Codex App Server (session only, no config change)")
_CODEX_PROVIDER = "openai-codex"
#: Refusal texts name the setting and its config layer only, never a URL or a configured value: a relay URL
#: can carry userinfo or a token (Prism 756ffe23241e / 7c887bfdc925).
_ENDPOINT_NOT_OFFICIAL = ("this session's endpoint (its provider base_url) is not the official ChatGPT Codex "
                          "endpoint")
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


def _profile(provider: Any):
    try:
        from providers import get_provider_profile

        return get_provider_profile(str(provider or "").strip().lower())
    except Exception:  # noqa: BLE001
        return None


def _serves_routed_profile() -> bool:
    """True when this task runs for a profile other than the process's own (a HERMES_HOME override or a bound
    secret scope naming another home). Fails closed: an unreadable answer counts as routed."""
    try:
        from agent.secret_scope import _SECRET_SCOPE
        from hermes_constants import get_routing_process_hermes_home, get_hermes_home_override, hermes_home_key

        own = hermes_home_key(get_routing_process_hermes_home())
        bound = _SECRET_SCOPE.get()
        if bound is not None and bound.profile_home and hermes_home_key(bound.profile_home) != own:
            return True
        override = get_hermes_home_override()
        return override is not None and hermes_home_key(override) != own
    except Exception:  # noqa: BLE001
        return True


def is_official_endpoint(base_url: Any) -> bool:
    """True only for the official ChatGPT Codex endpoint (https://chatgpt.com/backend-api/codex). A relay or proxy
    labelled ``openai-codex`` is not: the App Server would ignore it and send the prompt to ChatGPT instead."""
    try:
        from agent.codex_headers import is_official_codex_base_url

        return bool(base_url) and is_official_codex_base_url(str(base_url).strip())
    except Exception:  # noqa: BLE001 - unreadable = unverified = refused
        return False


def session_api_mode(provider: Any, api_mode: Any, reasoning_config: Any, base_url: Any = None) -> Any:
    """The api_mode a session's turn runs on: a persistent ``openai-codex`` session on the official ChatGPT Codex
    endpoint runs on the official Codex App Server; everything else keeps ``api_mode`` (and is refused by
    :func:`route_verdict`). Session scoped: no config is read or written."""
    if is_persistent_config(reasoning_config) and str(provider or "").strip().lower() == _CODEX_PROVIDER \
            and api_mode == "codex_responses" and is_official_endpoint(base_url):
        return "codex_app_server"
    return api_mode


def route_verdict(*, provider: Any, model: Any, api_mode: Any, base_url: Any = None) -> Verdict:
    """Can this exact route carry persistent reasoning? Only the official Codex App Server on openai-codex, with
    the session's resolved endpoint the official ChatGPT Codex one (an unknown endpoint is refused)."""
    wire = _wire_model(model)
    if wire not in PERSISTENT_MODELS:
        return Verdict(False, f"persistent reasoning is GPT-6.3 Astra only; this session's model is "
                              f"`{wire or model or 'unset'}`")
    name = str(provider or "").strip().lower()
    if not api_mode:
        return Verdict(False, f"the route of provider `{provider}` could not be resolved (no api_mode)")
    if api_mode == "codex_app_server":
        if name != _CODEX_PROVIDER:
            return Verdict(False, f"the Codex App Server trial is for provider `{_CODEX_PROVIDER}` (ChatGPT sign-in); "
                                  f"this session's provider is `{provider}`; {_APP_SERVER_GUIDANCE}")
        if not is_official_endpoint(base_url):
            return Verdict(False, f"{_ENDPOINT_NOT_OFFICIAL}; a relay or proxy labelled `{_CODEX_PROVIDER}` is refused, "
                                  "never rerouted to ChatGPT")
        if _serves_routed_profile():
            return Verdict(False, "this session runs for a served profile other than the gateway's launch profile, "
                                  "and the Codex App Server signs in with the launch profile's Codex account "
                                  "(CODEX_HOME); the trial runs only in the launch profile")
        return Verdict(True, "official Codex App Server, turn/start effort=persistent on the ChatGPT subscription "
                             "(this session only); ChatGPT sign-in and catalog support are checked before every turn")
    if api_mode == "codex_responses":
        if name == _CODEX_PROVIDER and not is_official_endpoint(base_url):
            return Verdict(False, f"{_ENDPOINT_NOT_OFFICIAL}; a relay or proxy labelled `{_CODEX_PROVIDER}` is "
                                  f"refused; {_APP_SERVER_GUIDANCE}")
        return Verdict(False, f"provider `{provider}` sends the Responses API directly (API key, credit relay or "
                              f"Hermes's own ChatGPT client), which is not part of this trial; {_APP_SERVER_GUIDANCE}")
    return Verdict(False, f"provider `{provider}` sends {api_mode}, not the Responses API: chat/completions has "
                          f"no reasoning field for it (cpa copies reasoning_effort verbatim); {_APP_SERVER_GUIDANCE}")


def selection_verdict(provider: Any, model: Any, *, api_mode: Any = None, base_url: Any = None) -> Verdict:
    """``route_verdict`` for ``/reasoning persistent``: the route the session's NEXT turn would take with the mode
    on (``session_api_mode``). ``api_mode`` and ``base_url`` are the resolved route's; an unknown api_mode comes
    from the provider profile, an unknown base_url is refused."""
    name = str(provider or "").strip().lower()
    if api_mode is None:
        profile = _profile(name)
        api_mode = getattr(profile, "api_mode", None) if profile is not None else None
    return route_verdict(provider=name, model=model, base_url=base_url,
                         api_mode=session_api_mode(name, api_mode, persistent_config(), base_url))


def agent_verdict(agent: Any) -> Verdict:
    """``route_verdict`` for the live agent's current route (primary or an activated fallback)."""
    return route_verdict(provider=getattr(agent, "provider", None), model=getattr(agent, "model", None),
                         api_mode=getattr(agent, "api_mode", None), base_url=getattr(agent, "base_url", None))


def raise_unless(verdict: Verdict) -> None:
    """Raise :class:`PersistentReasoningUnsupported` for a refused verdict (the message names the way back)."""
    if not verdict.supported:
        raise PersistentReasoningUnsupported(
            f"Persistent reasoning refused: {verdict.reason}. Nothing was sent. "
            "Switch back with `/reasoning medium`.")


def require_supported(agent: Any) -> None:
    """Raise :class:`PersistentReasoningUnsupported` unless the agent's route carries persistent reasoning."""
    raise_unless(agent_verdict(agent))


def _codex_version(user_agent: Any) -> Optional[tuple[int, int, int]]:
    """``(major, minor, patch)`` from ``initialize.userAgent`` (``<originator>/<semver> (...)``), else None."""
    import re

    match = re.search(r"/(\d+)\.(\d+)\.(\d+)", str(user_agent or ""))
    return tuple(int(g) for g in match.groups()) if match else None  # type: ignore[return-value]


#: The ChatGPT base URL codex reports when nothing overrides it (codex 0.177.1 ``config/read``, t_470c9456).
_CODEX_DEFAULT_CHATGPT_BASE_URLS = frozenset({"https://chatgpt.com/backend-api", "https://chatgpt.com/backend-api/"})


def _codex_endpoint_refusal(config_result: Any) -> Optional[str]:
    """Refusal unless codex's EFFECTIVE config (``config/read``: every layer, ``-c`` session flags included)
    keeps the built-in ``openai`` provider on its default ChatGPT endpoints. codex-rs rust-v0.177.4 takes the
    built-in provider's inference URL only from ``openai_base_url`` (``core/src/config/mod.rs``; no environment
    variable feeds it) and the ChatGPT backend from ``chatgpt_base_url``. Unknown = refused."""
    config = config_result.get("config") if isinstance(config_result, dict) else None
    if not isinstance(config, dict):
        return "the Codex App Server did not report its effective config (config/read), so its endpoint is unverified"
    origins = config_result.get("origins") if isinstance(config_result.get("origins"), dict) else {}

    def where(key: str) -> str:
        name = (origins.get(key) or {}).get("name") if isinstance(origins.get(key), dict) else None
        layer = name.get("type") if isinstance(name, dict) else None
        # The layer type only (user, project, sessionFlags, ...): a known word, never the file path or value.
        return f" (layer `{layer}`)" if isinstance(layer, str) and layer.isidentifier() else ""

    openai_base_url = config.get("openai_base_url")
    if openai_base_url:
        return f"codex config sets `openai_base_url`{where('openai_base_url')}, not ChatGPT"
    chatgpt_base_url = config.get("chatgpt_base_url")
    if chatgpt_base_url is not None and str(chatgpt_base_url).strip() not in _CODEX_DEFAULT_CHATGPT_BASE_URLS:
        return f"codex config sets a non-default `chatgpt_base_url`{where('chatgpt_base_url')}"
    provider = config.get("model_provider")
    if provider not in (None, CODEX_CHATGPT_PROVIDER_ID):
        return f"codex config selects another `model_provider`{where('model_provider')}"
    providers = config.get("model_providers")
    if isinstance(providers, dict) and providers.get(CODEX_CHATGPT_PROVIDER_ID):
        return f"codex config overrides `[model_providers.{CODEX_CHATGPT_PROVIDER_ID}]`{where('model_providers')}"
    return None


def app_server_preflight(request: Any, *, init_result: Any, thread_model_provider: Any, model: Any,
                         max_pages: int = 10, cwd: Any = None) -> tuple[Optional[str], dict]:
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
    endpoint = _codex_endpoint_refusal(request("config/read", {"includeLayers": False,
                                                               **({"cwd": str(cwd)} if cwd else {})}))
    if endpoint is not None:
        return f"{endpoint}; the trial runs only on the official ChatGPT endpoint", facts
    account_result = request("account/read", {})
    account = account_result.get("account") if isinstance(account_result, dict) else None
    kind = account.get("type") if isinstance(account, dict) else None
    if kind != "chatgpt":
        what = "not signed in" if account is None else \
            f"signed in with `{kind}`" if kind in ("apiKey", "amazonBedrock") else "not signed in with ChatGPT"
        return (f"Codex is {what}; the persistent subscription trial needs a ChatGPT sign-in (`codex login`). "
                "Refused rather than bill the paid API"), facts
    facts["plan_type"] = account.get("planType")
    if str(thread_model_provider or "") != CODEX_CHATGPT_PROVIDER_ID:
        return (f"the Codex thread uses another model provider, not codex's built-in "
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
    "session_api_mode", "route_verdict", "selection_verdict", "agent_verdict", "raise_unless", "require_supported",
    "display_label", "parse_selection", "MIN_CODEX_PERSISTENT_VERSION", "CODEX_CHATGPT_PROVIDER_ID",
    "PERSISTENT_WAIT_TICK_S", "app_server_preflight", "is_official_endpoint",
]
