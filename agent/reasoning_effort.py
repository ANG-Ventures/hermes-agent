"""Canonical reasoning-effort vocabulary and wire clamping.

Hermes' internal effort ladder (``VALID_REASONING_EFFORTS`` plus ``none``) is wider than any
single provider wire accepts; hand-rolled per-transport maps leaked new levels (``ultra``) to
wires that 400 and inverted the ladder (unknown → weak default). Single source of truth:
:data:`EFFORT_LADDER` (low→high), :func:`clamp_effort` (verbatim if supported, else the
nearest WEAKER level; only when nothing weaker exists the weakest supported), and named
wire-vocabulary constants so call sites declare data. Rules: wire shape stays local, only the
vocabulary math lives here; unset stays unset (never invent an effort); when a provider
rejects a level fix its declared set, never a predicate.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

#: Matches ``k3`` as a delimited token (``k3``, ``k3-256k``, ``kimi-k3-cot``), never K2-era names (``kimi-k2.6``).
# From #76427 by @ruizanthony.
_KIMI_K3_SLUG_RE = re.compile(r"(?:^|[^a-z0-9])k3(?:[^a-z0-9]|$)")

# Canonical low→high ordering for nearest-level clamping. Includes "none" so an explicit
# disable can be clamped when a provider publishes it as a level. ``ultra`` (the Codex product
# tier) and ``persistent`` (long-running GPT-6.3 Astra mode) are Hermes-internal: no standard
# fixed-effort wire set accepts them verbatim, so every declared fixed-effort set stops at ``max``.
EFFORT_LADDER: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")

#: Widest OpenAI-compatible wire vocabulary (OpenRouter, Nous Portal).
OPENAI_COMPAT_WIRE_EFFORTS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

#: OpenAI/Codex Responses per model generation (live-verified): ``minimal`` is rejected by
#: both (clamps to low); ``max`` is gpt-5.6 / gpt-6-tier only (legacy = 5.5 and older).
CODEX_GPT56_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
CODEX_LEGACY_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh")
# GPT-6 Astra is account-gated and its Responses API accepts no disable/minimal
# wire level; callers normalize those requests to ``low`` at the transport boundary.
CODEX_ASTRA_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
#: One entry per Astra wire slug; the ``-900k`` picker alias is derived. gpt-6.2-astra: measured
#: 2026-11-18 on the codex backend and api.openai.com (t_eb830c20). gpt-6.3-astra: served on all 3 codex
#: accounts 2026-12-11 (t_59e177d9).
ASTRA_BASE_IDS: tuple[str, ...] = ("gpt-6-astra", "gpt-6.2-astra", "gpt-6.3-astra")
ASTRA_MODEL_IDS: frozenset[str] = frozenset(base + alias for base in ASTRA_BASE_IDS for alias in ("", "-900k"))
GPT62_MODEL_IDS: frozenset[str] = frozenset({"gpt-6.2-astra", "gpt-6.2-sol"})
GPT63_ASTRA_MODEL_IDS: frozenset[str] = frozenset({"gpt-6.3-astra"})
#: GPT-6 Sol/Terra/Luna (the 5.6 successors; ``-pro``/``-900k``/dated snapshots share the prefix).
GPT6_TIER_PREFIXES: tuple[str, ...] = ("gpt-6-sol", "gpt-6-luna", "gpt-6.1-terra")  # 6.1-terra: none + max both live 2026-11-06
#: GPT-6.1 Sol takes Astra's ``low..max`` ladder (``none`` 400s, live 2026-09-29) without Astra's
#: account gating, so it stays in the static catalogs.
#: GPT-6.2 Sol/Astra: codex catalog effort ladder low..ultra, default low, no ``none`` (2026-11-17).
#: GPT-6.3 Astra: low..ultra plus ``persistent``, default medium, no ``none`` (2026-12-11). ``persistent`` is not
#: in VALID_REASONING_EFFORTS / EFFORT_LADDER, so it is not offered here.
NO_DISABLE_TIER_PREFIXES: tuple[str, ...] = ("gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra")
DAYBREAK_MODEL_IDS: frozenset[str] = frozenset(
    {"gpt-daybreak-blue-latest", "gpt-daybreak-blue-latest-900k"}
)

#: Backward-compat alias (pre-#68365-verification name); fork tests import it.
CODEX_RESPONSES_EFFORTS: tuple[str, ...] = CODEX_GPT56_EFFORTS

#: xAI Responses — Grok 4.6+ accepts xhigh; older Grok tops out at high.
XAI_GROK46_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
XAI_LEGACY_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
#: Grok ids that ACCEPT ``reasoning.effort`` (verified live against /v1/responses). Other Grok models still reason
#: natively but 400 on the parameter, so they get no ``reasoning`` key. grok-4.5 and later REJECT "none". A new Grok
#: needs no entry here: its registry row (``family: grok``) makes it capable (:func:`grok_supports_reasoning_effort`).
_GROK_EFFORT_CAPABLE_PREFIXES: tuple[str, ...] = (
    "grok-3-mini", "grok-4.20-multi-agent", "grok-4.3", "grok-4.5", "grok-4.6",
)
#: Exact, not a prefix: ``grok-4.7-build*`` are other products, not verified to take the dial.
_GROK_EFFORT_CAPABLE_IDS: frozenset[str] = frozenset({"grok-4.7"})
#: The one built-in Grok whose wire accepts ``none`` (verified live with the table above).
_GROK_NONE_CAPABLE_PREFIX = "grok-4.3"
#: ``xhigh`` rounds up to ``max`` where the row lists ``max`` and not ``xhigh`` (no effect on the built-in ladders).
XAI_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Actual Computer relays (SGLang/vLLM).
ACTUAL_RELAY_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "max")

#: Moonshot/Kimi K3 (server default high) vs K2-era models. K3 quirks: ``high`` is K3's
#: positional middle AND server default, so ``medium`` rounds to it rather than down to
#: ``low``; ``xhigh`` rounds up to ``max`` (K3's top tier).
KIMI_K3_EFFORTS: tuple[str, ...] = ("low", "high", "max")
KIMI_K2_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
KIMI_K3_OVERRIDES: dict[str, str] = {"medium": "high", "xhigh": "max"}

#: OpenCode "Ox Alpha" (x-preview-f-free): thinking cannot be disabled and the wire accepts
#: exactly low/high/max (medium/none/xhigh 400); xhigh rounds up.
OX_ALPHA_EFFORTS: tuple[str, ...] = ("low", "high", "max")
OX_ALPHA_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Tencent TokenHub / Nebius Token Factory / Upstage Solar: plain three-level knobs.
TOKENHUB_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
NEBIUS_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
SOLAR_EFFORTS: tuple[str, ...] = ("low", "medium", "high")

#: GLM-5.2 native knob: exactly ``high`` (its minimum thinking level) and ``max``; GLM-5.3
#: widens it to a graded scale (live-verified, monotonic). ``xhigh`` requests the top tier.
GLM52_EFFORTS: tuple[str, ...] = ("high", "max")
GLM52_OVERRIDES: dict[str, str] = {"xhigh": "max"}
# : GLM-5.3 widens the knob to a graded low/medium/high/max scale — verified : live on
# api.z.ai/api/coding/paas/v4 (issue #91789, 2026-08-21): every : level accepted with monotonic
# reasoning-token scaling (low=4, medium=11, : high=98, max=125 on the probe prompt).
GLM53_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "max")
GLM53_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: DeepSeek V4 OpenAI-compat endpoint; ``xhigh`` requests the top tier.
DEEPSEEK_V4_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "max")
DEEPSEEK_V4_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Ollama Cloud /v1/chat/completions: rejects ``minimal`` with HTTP 400.
OLLAMA_CLOUD_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "max")
OLLAMA_CLOUD_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Meta Model API (Muse): rejects ``none``.
META_AI_EFFORTS: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh")

#: Gemini 4 (``gemini-4-argon``) ``thinkingLevel``: thinking cannot be disabled, ``minimal`` and
#: ``thinkingBudget`` 400 (live on Vertex global, 2026-10-13).
GEMINI4_THINKING_LEVELS: tuple[str, ...] = ("low", "medium", "high")
#: Gemini 4+ models that accept the ``xhigh`` level (Argon and Carbon answer 400 to it), on AI Studio and Vertex.
GEMINI4_XHIGH_MODELS: tuple[str, ...] = ("gemini-4-hydrogen", "gemini-4-neon", "gemini-helium", "gemini-4-helium")


def gemini_top_thinking_level(model: Optional[str], reasoning_config: object, thinking_config: dict) -> dict:
    """``thinking_config`` with ``xhigh`` for the efforts above ``high`` on the models that take it (the shared
    Gemini 4+ mapping stops at ``high``). The gemini and vertex profiles both apply it before shaping the wire."""
    name = bare_gemini_model_id(model).lower()
    effort = str(reasoning_config.get("effort") or "").strip().lower() if isinstance(reasoning_config, dict) else ""
    above_high = effort in EFFORT_LADDER and EFFORT_LADDER.index(effort) >= EFFORT_LADDER.index("xhigh")
    if name.startswith(GEMINI4_XHIGH_MODELS) and above_high and thinking_config.get("thinkingLevel") == "high":
        return {**thinking_config, "thinkingLevel": "xhigh"}
    return thinking_config


def bare_gemini_model_id(model: Optional[str]) -> str:
    """Strip Gemini's own provider prefix from an aggregator-style model id. The native Gemini client puts
    this id in the request URL, so thinking rules keyed on the model must see the same one. Import-light
    (no HTTP stack), for provider plugins that load before the app's HTTP client."""
    name = (model or "").strip()
    for prefix in ("google/", "gemini/"):
        if name.lower().startswith(prefix):
            return name[len(prefix):].strip() or name
    return name


def gemini_thinking_config(model: Optional[str], reasoning_config: object) -> Optional[dict]:
    """Native Gemini ``thinkingConfig`` (camelCase) for a Hermes reasoning config, or ``None`` when the model
    takes no such field or no reasoning config is set. Published for provider plugins on the native Gemini
    wire: the shared effort mapping plus the ``xhigh`` lift, keyed on :func:`bare_gemini_model_id` (the id
    the native client sends); the caller picks the request format."""
    from agent.gemini_model_family import build_gemini_thinking_config

    bare = bare_gemini_model_id(model)
    raw = build_gemini_thinking_config(bare, reasoning_config if isinstance(reasoning_config, dict) else None)
    return gemini_top_thinking_level(bare, reasoning_config, raw) if raw else None


def is_astra_model(model: Optional[str]) -> bool:
    """An ``ASTRA_BASE_IDS`` slug or its Hermes-side ``-900k`` picker alias, with or without a ``vendor/``
    prefix. The single home for the slug set: picker gating, effort vocabulary and the request sanitizer
    all key off it, so a new Astra is one edit to ``ASTRA_BASE_IDS``, or a ``family: astra`` row in the
    model facts view (``config/model-meta.json``) with no runtime edit at all. The row is read only for an
    id the built-in tables do not know (:func:`_builtin_knows_family`): it adds a model, never changes one.
    A slot name resolves first (``astra`` answers as the id the slot points at)."""
    bare = _slot_bare(model)
    if bare in ASTRA_MODEL_IDS:
        return True
    return bool(bare) and _registry_read("registry_family", bare) == "astra" and not _builtin_knows_family(bare)


def _builtin_knows_family(bare: str) -> bool:
    """The built-in tables already decide ``bare``'s effort family: a GPT-5.6 / GPT-6 tier prefix (the family
    rule keys on those prefixes, not on table keys), or a built-in id per the one answer,
    :func:`agent.model_identity.model_identity` (never raises; an error there is built-in)."""
    if bare.startswith(NO_DISABLE_TIER_PREFIXES + GPT6_TIER_PREFIXES) or "gpt-5.6" in bare:
        return True
    from agent.model_identity import model_identity

    return model_identity(bare).builtin


def is_no_disable_model(model: Optional[str]) -> bool:
    """The id's Responses ladder has no disable level on ANY route (a relay included): a
    ``NO_DISABLE_TIER_PREFIXES`` id, or a ``family: astra`` row id the built-in tables do not know,
    which is treated exactly as ``gpt-6.2-astra``. The built-in ``gpt-6-astra`` keeps its relay ladder.
    A slot name resolves first, as in :func:`is_astra_model`."""
    bare = _slot_bare(model)
    return bare.startswith(NO_DISABLE_TIER_PREFIXES) or (bare not in ASTRA_MODEL_IDS and is_astra_model(bare))


def _grok_facts(model: Optional[str]) -> tuple[str, Mapping]:
    """``(bare id, registry row)`` after the slot resolves; the row is ``{}`` for a built-in id or on any error."""
    from agent.model_identity import model_identity

    identity = model_identity(model)
    return identity.canonical.rsplit("/", 1)[-1], identity.row or {}


def grok_supports_reasoning_effort(model: Optional[str]) -> bool:
    """The native xAI wire takes ``reasoning.effort`` for this id: a table entry above, or a non-built-in id whose
    registry row says ``family: grok``. Any other Grok gets no dial."""
    bare, row = _grok_facts(model)
    return (
        bare in _GROK_EFFORT_CAPABLE_IDS or bare.startswith(_GROK_EFFORT_CAPABLE_PREFIXES)
        or str(row.get("family") or "").strip().lower() == "grok"
    )


def xai_supported_efforts(model: Optional[str]) -> tuple[str, ...]:
    """Levels the native xAI wire may carry for ``model``: the row's ``efforts`` (never ``none``, which xAI 400s),
    else the built-in ladder. Clamp with :data:`XAI_OVERRIDES`."""
    from agent.model_metadata import is_grok_46_family

    bare, row = _grok_facts(model)
    listed = tuple(level for level in _normalize_declared_efforts(row.get("efforts")) if level != "none")
    return listed or (XAI_GROK46_EFFORTS if is_grok_46_family(bare) else XAI_LEGACY_EFFORTS)


def xai_wire_effort(effort: Optional[str], model: Optional[str], *, allow_none: bool = False) -> Optional[str]:
    """The ``reasoning.effort`` the native xAI wire gets for a requested level, or None = send no dial: the model
    rejects it, or the level is not on the ladder (unlike :func:`clamp_effort`, which passes bespoke names through).
    ``allow_none`` keeps an explicit ``none`` for the built-in Grok that accepts it; a registry row never does."""
    requested = str(effort or "").strip().lower()
    if requested not in EFFORT_LADDER or not grok_supports_reasoning_effort(model):
        return None
    if allow_none and requested == "none":
        bare, row = _grok_facts(model)
        if bare.startswith(_GROK_NONE_CAPABLE_PREFIX) and not row.get("efforts"):
            return "none"
    return clamp_effort(requested, xai_supported_efforts(model), XAI_OVERRIDES)


def _slot_bare(model: Optional[str]) -> str:
    """The bare lower-cased id ``model`` names after its slot resolves (``cpa/astra`` -> ``gpt-6.3-astra``),
    the same resolver :func:`agent.model_identity.model_identity` uses; the raw id when the view is unreadable."""
    resolved = (_registry_read("slot_resolve", model) or (model, None))[0]
    return (resolved if isinstance(resolved, str) else model or "").strip().lower().rsplit("/", 1)[-1]


def _registry_read(name: str, model: str):
    """``hermes_cli.model_registry.<name>(model)``; None when the view cannot be read (fail open)."""
    try:
        from hermes_cli import model_registry

        return getattr(model_registry, name)(model)
    except Exception:
        return None


def is_gpt62_model(model: Optional[str]) -> bool:
    """A GPT-6.2 wire slug or its Hermes-side ``-900k`` picker alias, with or without ``vendor/``.
    Request-contract checks key off this; pricing keys off the wire slugs in ``GPT62_MODEL_IDS``."""
    return (model or "").strip().lower().rsplit("/", 1)[-1].removesuffix("-900k") in GPT62_MODEL_IDS


def is_gpt63_astra_model(model: Optional[str]) -> bool:
    """``gpt-6.3-astra`` or its Hermes-side ``-900k`` picker alias, with or without ``vendor/``."""
    return (model or "").strip().lower().rsplit("/", 1)[-1].removesuffix("-900k") in GPT63_ASTRA_MODEL_IDS


def model_supports_persistent_reasoning(model: Optional[str]) -> bool:
    """Whether ``model`` supports OpenAI/Codex Persistent reasoning mode."""
    return is_gpt63_astra_model(model)


_PUBLIC_OPENAI_RESPONSES_HOSTS: frozenset[str] = frozenset({
    "api.openai.com", "us.api.openai.com", "eu.api.openai.com",
})


def route_supports_persistent_reasoning(
    provider: Optional[str], model: Optional[str], api_mode: Optional[str] = None,
    base_url: Optional[str] = None,
) -> bool:
    """Whether ``(provider, model, api_mode, base_url)`` accepts Persistent reasoning mode
    (GPT-6.3 Astra on official OpenAI Responses API or Codex OAuth / app-server routes)."""
    if not model_supports_persistent_reasoning(model):
        return False
    mode = (api_mode or "").strip().lower()
    if mode and mode not in {"codex_responses", "codex_app_server", "auto", "hermes", "default"}:
        return False
    from agent.codex_headers import is_official_codex_base_url
    from utils import base_url_hostname

    prov = (provider or "").strip().lower()
    url = str(base_url or "").strip()
    host = base_url_hostname(url).lower() if url else ""
    if prov == "openai-codex":
        return not url or is_official_codex_base_url(url)
    if prov in {"openai", "openai-api"}:
        return not url or host in _PUBLIC_OPENAI_RESPONSES_HOSTS
    if not prov or prov == "custom":
        return bool(url) and (is_official_codex_base_url(url) or host in _PUBLIC_OPENAI_RESPONSES_HOSTS)
    return False


def codex_supported_efforts(model: Optional[str]) -> tuple[str, ...]:
    """Supported effort set for an OpenAI/Codex Responses model."""
    bare = (model or "").strip().lower().rsplit("/", 1)[-1]
    if is_astra_model(model) or is_no_disable_model(model):
        return CODEX_ASTRA_EFFORTS
    return (
        CODEX_GPT56_EFFORTS
        if "gpt-5.6" in bare or bare.startswith(GPT6_TIER_PREFIXES) or bare in DAYBREAK_MODEL_IDS
        else CODEX_LEGACY_EFFORTS
    )


def kimi_supported_efforts(model: Optional[str]) -> tuple[str, ...]:
    """Supported effort set for a Moonshot/Kimi slug (bare ``k3``, ``k3-256k``, ``kimi-k3*`` → K3).

    K3 is served as the bare slug ``k3``, plan variants like ``k3-256k``, and the ``kimi-k3*`` aliases; its
    documented set is low/high/max. Everything earlier speaks low/medium/high. Boundary-matched so K2-era
    names (``kimi-k2.6``) never match (detection regex from #76427 by @ruizanthony).
    """
    m = (model or "").strip().lower().split("/")[-1]
    return KIMI_K3_EFFORTS if _KIMI_K3_SLUG_RE.search(m) else KIMI_K2_EFFORTS


def clamp_effort(
    effort: Optional[str], supported: Optional[Sequence[str]], overrides: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Clamp a requested reasoning effort onto a wire's supported levels.

    ``overrides`` (a declared vendor mapping, e.g. Kimi K3 ``medium → high``) is consulted
    first. Otherwise the request passes through unchanged when it is supported, when the
    supported set is unknown/empty, or when it isn't a recognized ladder level (custom
    providers may use bespoke names). Else the **nearest weaker** supported level is returned
    so a clamp never escalates cost; when nothing weaker exists, the weakest supported level
    (the provider's floor is the closest honest match). Monotonic: a stronger request never
    resolves weaker than a weaker request would.
    """
    requested = str(effort or "").strip().lower()
    if not requested or not supported:
        return effort
    supported_norm = [lvl for lvl in (str(s).strip().lower() for s in supported) if lvl in EFFORT_LADDER]
    if not supported_norm or requested in supported_norm:
        return effort
    if overrides and overrides.get(requested) in supported_norm:
        return overrides[requested]
    if requested not in EFFORT_LADDER:
        return effort
    # "none" disables reasoning — never a degradation target for an enabled ask
    # (clamping "minimal" to "none" would silently switch thinking off).
    candidates = [level for level in supported_norm if level != "none"]
    if not candidates:
        return effort
    requested_idx = EFFORT_LADDER.index(requested)
    below = [level for level in candidates if EFFORT_LADDER.index(level) < requested_idx]
    return max(below, key=EFFORT_LADDER.index) if below else min(candidates, key=EFFORT_LADDER.index)


def _normalize_declared_efforts(raw: Any) -> tuple[str, ...]:
    """Declared levels normalized onto the canonical ladder: lowercase, deduped, order kept.

    Entries outside the wire vocabulary (:data:`OPENAI_COMPAT_WIRE_EFFORTS`) are ignored: a typo, or
    Hermes-internal ``ultra``, must never become a wire level.
    """
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: set[str] = set()
    levels: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        level = item.strip().lower()
        if level in OPENAI_COMPAT_WIRE_EFFORTS and level not in seen:
            seen.add(level)
            levels.append(level)
    return tuple(levels)


def _declared_model_efforts(entry: dict[str, Any], model: str) -> tuple[str, ...]:
    """``models.<model>.reasoning_efforts`` of one normalized provider entry, or ``()``."""
    models = entry.get("models")
    if not isinstance(models, dict):
        return ()
    model_cfg = models.get(model)
    if not isinstance(model_cfg, dict):
        target = model.strip().lower()
        model_cfg = next(
            (cfg for key, cfg in models.items()
             if str(key).strip().lower() == target and isinstance(cfg, dict)),
            None,
        )
    if not isinstance(model_cfg, dict):
        return ()
    return _normalize_declared_efforts(model_cfg.get("reasoning_efforts"))


def declared_reasoning_efforts(
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
) -> tuple[str, ...]:
    """User-declared per-model effort vocabulary from config.yaml, or ``()`` when unset.

    Mirrors ``agent.image_routing._supports_vision_override``: the live route (``base_url``)
    wins, else the named route (``provider``), then ``providers.<name>.models.<model>`` and the
    legacy ``custom_providers[].models.<model>`` are one normalized list. An explicit
    ``reasoning_efforts: [...]`` is the only source here; absent/unreadable config stays ``()``
    so every caller keeps its current behavior. ``config`` is a caller's already-loaded snapshot
    (the picker payload reads config once for every model).
    """
    model = str(model or "").strip()
    if not model:
        return ()
    try:
        from hermes_cli.config import get_compatible_custom_providers, load_config_readonly

        cfg = config if config is not None else load_config_readonly()
        entries = get_compatible_custom_providers(cfg)
        if base_url:
            from hermes_cli.config_providers import _entries_for_route

            entries = list(_entries_for_route(base_url, entries, cfg))
        elif provider and provider.strip().lower() != "custom":
            from hermes_cli.providers import custom_provider_aliases

            wanted = custom_provider_aliases(provider, "")
            entries = [
                e for e in entries
                if custom_provider_aliases(str(e.get("name") or ""), str(e.get("provider_key") or "")) & wanted
            ]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            levels = _declared_model_efforts(entry, model)
            if levels:
                return levels
    except Exception:  # an unreadable config must never break a request or a menu
        logging.getLogger(__name__).debug("reasoning_efforts lookup failed for %s", model, exc_info=True)
        return ()
    return ()


def declared_route_efforts(
    provider: Optional[str], model: Optional[str], base_url: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
) -> tuple[str, ...]:
    """The user's per-model ``reasoning_efforts`` as a wire set, or ``()`` when undeclared.

    ``none`` is the Thinking-off switch, not a template level: the server handles it before the
    template sees an effort, so a declaration that omits it still lets the user turn thinking off.
    """
    declared = declared_reasoning_efforts(provider, model, base_url, config)
    return declared if not declared or "none" in declared else ("none", *declared)


def explicit_route_efforts(
    provider: Optional[str], model: Optional[str], base_url: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
) -> tuple[str, ...]:
    """The levels a route's model EXPLICITLY declares: the user's per-model ``reasoning_efforts``,
    else the managed local catalog's chat-template list; ``()`` when neither names any (the route
    then takes the generic vocabulary). The entry clamp and the Desktop/``/reasoning`` level menus
    read this one answer, so a menu never offers a level the wire would remap."""
    declared = declared_route_efforts(provider, model, base_url, config)
    if declared:
        return declared
    from hermes_cli.local_runtime.capabilities import managed_reasoning_efforts
    local = managed_reasoning_efforts(provider or "", base_url or "", model or "")
    # llama-server turns thinking off for ``none`` itself, so a chat template never sees that level.
    return ("none", *local) if local else ()


def offered_effort_levels(
    provider: Optional[str], model: Optional[str], base_url: Optional[str] = None,
    api_mode: Optional[str] = None,
) -> tuple[str, ...]:
    """Levels ``/reasoning`` offers for the route: ``none`` plus the model's explicitly declared
    levels (:func:`explicit_route_efforts`), else ``none`` plus the full ladder."""
    from hermes_constants import VALID_REASONING_EFFORTS
    try:
        explicit = explicit_route_efforts(provider, model, base_url)
    except Exception:  # a menu must never break on a catalog read
        logging.getLogger(__name__).debug("explicit efforts lookup failed for %s", model, exc_info=True)
        explicit = ()
    from hermes_cli.reasoning_persistent import filter_persistent
    levels = (lv for lv in VALID_REASONING_EFFORTS if not explicit or lv in explicit)
    return ("none", *filter_persistent(levels, provider, model, base_url, api_mode))


def route_supported_efforts(
    provider: Optional[str], model: Optional[str], api_mode: Optional[str] = None,
    base_url: Optional[str] = None,
) -> tuple[str, ...]:
    """Levels the (provider, model) route's ENTRY clamp accepts: a user-declared per-model
    ``reasoning_efforts`` list, else the Codex/OpenAI Responses set per model generation, the
    levels a managed local model's chat template accepts, else the widest OpenAI-compatible
    vocabulary (narrower providers clamp again downstream, never upward). On the Codex app-server
    runtime ``ultra`` is codex's own harness mode, accepted wherever the model's ladder reaches
    ``max`` (codex runs it at ``max``; a model without ``max`` rejects it), so it is sent verbatim
    there."""
    if (provider or "").strip().lower() == "openai-codex":
        supported = codex_supported_efforts(model)
        extras: tuple[str, ...] = ()
        if api_mode == "codex_app_server" and "max" in supported:
            extras += ("ultra",)
        if route_supports_persistent_reasoning(provider, model, api_mode, base_url):
            extras += ("persistent",)
        return (*supported, *extras) if extras else supported
    explicit = explicit_route_efforts(provider, model, base_url)
    if explicit:
        return explicit
    if route_supports_persistent_reasoning(provider, model, api_mode, base_url):
        return (*codex_supported_efforts(model), "persistent")
    return OPENAI_COMPAT_WIRE_EFFORTS


def chat_endpoint_efforts(model: Optional[str], base_url: Optional[str]) -> tuple[str, ...]:
    """Levels an OpenAI-compatible chat request to ``base_url`` may carry for ``model``. The endpoint
    decides, whatever provider name the route carries: the managed local server answers with the
    levels the model's chat template accepts, every other endpoint with the OpenAI-compatible set."""
    return route_supported_efforts("custom", model, "chat_completions", base_url)


def route_effort_overrides(
    provider: Optional[str], model: Optional[str], base_url: Optional[str] = None,
) -> Optional[dict[str, str]]:
    """The route's own answer for a level it lacks, consulted before the nearest weaker level: a
    managed local model whose catalog entry names one. None for every other route."""
    from hermes_cli.local_runtime.capabilities import managed_reasoning_effort_overrides
    return managed_reasoning_effort_overrides(provider or "", base_url or "", model or "")


def route_effort(
    effort: Optional[str], provider: Optional[str], model: Optional[str], api_mode: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Optional[str]:
    """The level the (provider, model) route is sent for a requested one; None when the native xAI wire gets no dial."""
    if effort and effort != "none" and (api_mode or "codex_responses") == "codex_responses":
        from agent.codex_responses_adapter import classify_responses_route

        if classify_responses_route(SimpleNamespace(provider=provider, base_url=base_url)).is_xai_responses:
            return xai_wire_effort(effort, model)
    return clamp_effort(effort, route_supported_efforts(provider, model, api_mode, base_url),
                        route_effort_overrides(provider, model, base_url))


# The accepted-level list llama-server's chat-template check names ('reasoning_effort "medium" is
# not supported by the chat template, supported levels: low, high, xhigh', #164122): the levels the
# template renders distinctly. Closed-set enum wordings ("must be one of") keep the route default.
_REJECTION_LEVEL_LIST_RE = re.compile(r"\bsupported levels?\s*:\s*([\w ,-]+)")  # never "unsupported levels:"
# vLLM's structured form: the error body carries ``"supported": ["none", "low", ...]`` (#165192). Only a
# quoted key (escaped when the body is nested in a message string): prose such as "values not
# supported: ['max']" names the REFUSED levels.
_REJECTION_SUPPORTED_FIELD_RE = re.compile(r"""\\?['"]supported\\?['"]\s*:\s*\[([^\]]*)\]""")


def rejection_listed_efforts(error_msg: str) -> tuple[str, ...]:
    """Ladder levels a reasoning-level rejection lists as accepted (message order); empty if none."""
    text = (error_msg or "").lower()
    match = _REJECTION_LEVEL_LIST_RE.search(text) or _REJECTION_SUPPORTED_FIELD_RE.search(text)
    words = re.findall(r"[\w-]+", match.group(1)) if match else ()  # whole tokens: no "low" from "low-latency"
    return tuple(dict.fromkeys(w for w in words if w in EFFORT_LADDER))


def clamp_config_to_levels(cfg: Optional[dict], levels: Optional[Sequence[str]]) -> Optional[dict]:
    """``cfg`` with an enabled effort clamped onto the levels a route said it accepts (unchanged when
    no levels are known, the config is a disable, or the effort is already accepted)."""
    effort = requested_effort(cfg)
    if cfg is None or not effort or effort == "none":
        return cfg
    clamped = clamp_effort(effort, levels)
    return cfg if clamped == effort else {**cfg, "effort": clamped}


def effort_display_label(
    effort: Optional[str], provider: Optional[str] = None, model: Optional[str] = None,
    api_mode: Optional[str] = None, base_url: Optional[str] = None,
) -> str:
    """Picker / ``/reasoning`` status label for a ladder level: the level itself when the route sends
    it verbatim, else ``"<level> (sends <clamped> on this route)"`` so a Hermes-internal step such as
    ``ultra`` (#61634) is never presented as a distinct wire level the route does not have."""
    requested = str(effort or "").strip().lower()
    # A custom entry that declares its levels (providers.<name>.reasoning_efforts, t_58a4be06)
    # clamps on the wire; say so here too.
    from agent.custom_provider_efforts import custom_effort_policy
    policy = custom_effort_policy(provider, model) if requested and requested != "none" else None
    clamped = (clamp_effort(requested, *policy) if policy
               else route_effort(requested, provider, model, api_mode, base_url))
    sent = clamped or "no effort level"
    return requested if not requested or clamped == requested else f"{requested} (sends {sent} on this route)"


def session_effort_wire(
    effort: Optional[str], provider: Optional[str], model: Optional[str], api_mode: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """``session.info.reasoning_effort_wire``: the level the route sends for the session's effort.
    An unset effort is the provider profile's default (``unset_reasoning_default``; custom: medium);
    it reports only a real clamp of that default (a model declaring only low/high sends ``low``), so
    the pill never claims Medium for it. Unset and verbatim stays ``""``, and Thinking off sends none."""
    if effort == "none":
        return ""
    if effort:
        return str(route_effort(effort, provider, model, api_mode, base_url) or "")
    default = _profile_default_effort(provider, model)
    sent = route_effort(default, provider, model, api_mode, base_url) if default else None
    return sent if sent and sent != default else ""


def _profile_default_effort(provider: Optional[str], model: Optional[str]) -> Optional[str]:
    """The effort the provider profile sends for an unset one, or None when it sends none."""
    try:
        from providers import get_provider_profile
        profile = get_provider_profile(str(provider or ""))
        default = profile.default_reasoning_config(model) if profile is not None else None
    except Exception:  # session info must never break on a profile read
        logging.getLogger(__name__).debug("default effort lookup failed for %s", provider, exc_info=True)
        return None
    return requested_effort(default)


def requested_effort(reasoning_config: Optional[dict]) -> Optional[str]:
    """The user's explicit effort, or None (absent/malformed config, no effort, or reasoning
    disabled) — callers then omit the wire field."""
    if not isinstance(reasoning_config, dict) or reasoning_config.get("enabled") is False:
        return None
    return str(reasoning_config.get("effort") or "").strip().lower() or None


# (route label, requested, sent) triples already announced this process: the clamp notice is
# one line per route and level, not one per request.
_CLAMP_NOTICED: set[tuple[str, str, str]] = set()


@dataclass(frozen=True)
class EffortRoute:
    """How one chat-completions route takes OpenAI's top-level ``reasoning_effort``.

    ``supported`` is the wire vocabulary (``()`` = the route takes no effort field), ``overrides``
    a declared vendor mapping consulted before the nearest-weaker clamp, ``default`` what an unset
    effort sends (None = omit, the route's own default applies), ``label`` names the route in the
    clamp notice, and ``thinking_toggle`` adds Moonshot's ``extra_body.thinking`` on/off beside it.
    """

    supported: tuple[str, ...]
    overrides: Optional[dict[str, str]] = None
    default: Optional[str] = None
    label: str = ""
    thinking_toggle: bool = False


def resolve_wire_effort(
    reasoning_config: Optional[dict],
    supported: Sequence[str],
    overrides: Optional[dict[str, str]] = None,
    *,
    default: Optional[str] = None,
    route: str = "",
) -> Optional[str]:
    """The ``reasoning_effort`` value a top-level-knob wire gets for ``reasoning_config``, or None = omit.

    One resolver for every emitter of OpenAI's top-level ``reasoning_effort`` (config
    ``agent.reasoning_effort``, ``--reasoning``, per-task ``auxiliary.<task>.reasoning_effort`` all
    arrive here as a reasoning config): disabled → ``none`` when the route lists it, else omitted;
    unset → ``default`` (None keeps the field off); a ladder level → :func:`clamp_effort` onto
    ``supported`` (``overrides`` first), and when an explicit request is sent as a different level
    one log line names the route, the requested level and what was sent (never a silent
    downgrade). A bespoke non-ladder level passes through verbatim (custom relays publish their
    own tiers). An empty ``supported`` means the route takes no effort field: always None.
    """
    if not supported:
        return None
    if isinstance(reasoning_config, dict) and reasoning_config.get("enabled") is False:
        return "none" if "none" in supported else None
    requested = requested_effort(reasoning_config)
    explicit = requested is not None
    if requested is None:
        requested = default
    if requested is None:
        return None
    if requested == "none":
        return "none" if "none" in supported else None
    sent = clamp_effort(requested, supported, overrides)
    if explicit and sent != requested:
        key = (route, requested, str(sent))
        if key not in _CLAMP_NOTICED:
            _CLAMP_NOTICED.add(key)
            logger.warning(
                "reasoning_effort: %s accepts %s; '%s' sent as '%s'",
                route or "this route", "/".join(str(s) for s in supported), requested, sent,
            )
    return sent


def resolve_route_effort(reasoning_config: Optional[dict], route: EffortRoute) -> Optional[str]:
    """:func:`resolve_wire_effort` for an :class:`EffortRoute`."""
    return resolve_wire_effort(
        reasoning_config, route.supported, route.overrides, default=route.default, route=route.label,
    )


def kimi_effort_route(model: Optional[str]) -> EffortRoute:
    """Moonshot/Kimi direct hosts: K3 = low/high/max (server default high), K2-era = low/medium/high."""
    supported = kimi_supported_efforts(model)
    is_k3 = supported is KIMI_K3_EFFORTS
    return EffortRoute(
        supported, KIMI_K3_OVERRIDES if is_k3 else None, default="high" if is_k3 else "medium",
        label=f"kimi/{(model or '').rsplit('/', 1)[-1] or 'model'}", thinking_toggle=True,
    )


def tokenhub_effort_route() -> EffortRoute:
    """Tencent TokenHub: low/medium/high, server default high."""
    return EffortRoute(TOKENHUB_EFFORTS, default="high", label="tencent-tokenhub")


def profile_effort_route(
    declared: Optional[Sequence[str]], label: str, overrides: Optional[dict[str, str]] = None,
) -> EffortRoute:
    """A profile's ``supported_reasoning_efforts`` as a route: None = the widest OpenAI-compatible
    vocabulary (narrower upstreams clamp again), ``()`` = no effort field."""
    supported = OPENAI_COMPAT_WIRE_EFFORTS if declared is None else tuple(declared)
    return EffortRoute(supported, overrides, label=label)


def profile_route_for(profile, model: Optional[str]) -> EffortRoute:
    """The :class:`EffortRoute` a ``supports_reasoning_effort`` profile declares for *model*."""
    overrides_fn = getattr(profile, "reasoning_effort_overrides", None)
    overrides = overrides_fn(model) if callable(overrides_fn) else None
    return profile_effort_route(
        profile.supported_reasoning_efforts(model), f"{profile.name}/{model}",
        overrides if isinstance(overrides, dict) else None,
    )


#: Request-body keys that carry a reasoning/thinking control on some chat-completions wire.
REASONING_CONTROL_KEYS: frozenset[str] = frozenset({
    "reasoning", "reasoning_effort", "thinking", "thinking_config", "thinkingconfig",
    "thinking_budget", "thinkingbudget", "enable_thinking", "think", "verbosity",
})


def _has_top_level_control(value: object) -> bool:
    return isinstance(value, dict) and any(str(key).strip().lower() in REASONING_CONTROL_KEYS for key in value)


def has_reasoning_control(value: object) -> bool:
    """Whether a profile projection already carries a reasoning wire control.

    Only the places a control can physically sit are inspected: the projection's own
    top-level keys (``extra_body``-bound dicts carry ``reasoning``/``thinking``/...; kwargs
    dicts carry ``reasoning_effort``) and, for a kwargs dict, the top-level keys of a nested
    ``extra_body``. Nothing else is descended into: a ``response_format``/``guided_json``
    schema, a tool definition or any other request data may legitimately name a property
    ``reasoning`` or ``verbosity``, and that is data, not a control (Prism r1/r2 P1).
    """
    if not isinstance(value, dict):
        return False
    return _has_top_level_control(value) or _has_top_level_control(value.get("extra_body"))


def tokenhub_effort(requested: Optional[str]) -> str:
    """TokenHub's top-level ``reasoning_effort``: ``high`` when no level was chosen, else the
    request clamped to low/medium/high. Shared by the tencent-tokenhub profile and the host-based
    branch base_url-only agents take; callers handle thinking-off themselves."""
    return "high" if requested is None else (clamp_effort(requested, TOKENHUB_EFFORTS) or "high")


def generic_nested_reasoning(reasoning_config: Optional[dict]) -> dict:
    """The OpenAI-compatible ``extra_body`` fallback for a route whose profile declares no
    reasoning shape: ``{}`` with no config, ``{"reasoning": {"enabled": False}}`` when disabled,
    else ``{"reasoning": {"enabled": True, "effort": <effort or medium>}}``. Used by auxiliary
    calls, and by a profile hook that wants that fallback (``handles_reasoning`` skips it for any
    profile overriding ``build_api_kwargs_extras``)."""
    if not reasoning_config or not isinstance(reasoning_config, dict):
        return {}
    if reasoning_config.get("enabled") is False:
        return {"reasoning": {"enabled": False}}
    return {"reasoning": {"enabled": True, "effort": reasoning_config.get("effort") or "medium"}}


def clamp_reasoning_config(
    reasoning_config: Optional[dict], supported: Sequence[str] = OPENAI_COMPAT_WIRE_EFFORTS,
    overrides: Optional[dict[str, str]] = None,
) -> Optional[dict]:
    """Return ``reasoning_config`` with its ``effort`` clamped onto ``supported`` (non-dicts and
    configs without an effort pass through untouched), ``overrides`` first as in ``clamp_effort``.

    The entry clamp for an OpenAI-compatible chat-completions request builder: Hermes-internal
    ``ultra`` never reaches a wire (#89503 main transport, #112010 aux/MoA), while provider
    profiles with narrower vocabularies clamp again downstream. Unset stays unset.
    """
    if not isinstance(reasoning_config, dict):
        return reasoning_config
    effort = str(reasoning_config.get("effort") or "").strip().lower()
    clamped = clamp_effort(effort, supported, overrides) if effort else effort
    return {**reasoning_config, "effort": clamped} if clamped != effort else reasoning_config


def clamp_chat_reasoning(reasoning_config: Optional[dict], model: Optional[str], base_url: Optional[str]) -> Optional[dict]:
    """``reasoning_config`` as an OpenAI-compatible chat request to ``base_url`` may carry it for
    ``model``: the entry clamp of the main transport and of auxiliary calls."""
    return clamp_reasoning_config(reasoning_config, chat_endpoint_efforts(model, base_url),
                                  route_effort_overrides("custom", model, base_url))


def thinking_toggle_extras(
    reasoning_config: Optional[dict],
    efforts: Sequence[str],
    overrides: Optional[dict[str, str]] = None,
    *,
    always_emit_toggle: bool = False,
) -> tuple[dict, dict]:
    """Translate a reasoning config onto the Moonshot/DeepSeek chat_completions wire:
    ``extra_body.thinking`` toggle and top-level ``reasoning_effort``.

    Moonshot 400s when both are sent, so by default the effort (when it lands in
    ``efforts``) replaces the toggle. DeepSeek instead requires the toggle on every
    request (an omitted toggle defaults thinking on and then demands
    ``reasoning_content`` echoes), hence ``always_emit_toggle``. A requested effort of
    ``none`` is not a level on these wires; it falls back to the plain toggle.
    """
    if isinstance(reasoning_config, dict) and reasoning_config.get("enabled") is False:
        return {"thinking": {"type": "disabled"}}, {}
    effort = requested_effort(reasoning_config)
    clamped = clamp_effort(None if effort == "none" else effort, efforts, overrides)
    if clamped in efforts:
        return ({"thinking": {"type": "enabled"}} if always_emit_toggle else {}), {"reasoning_effort": clamped}
    return {"thinking": {"type": "enabled"}}, {}


# DashScope documents ``preserve_thinking`` (Qwen3.6+ and the Kimi K2.6/K2.7 it hosts) and a
# top-level ``clear_thinking`` (its GLM-5.x) as the switches that make the server KEEP replayed
# prior-turn ``reasoning_content``; without them the replay is accepted and dropped.
# https://www.alibabacloud.com/help/en/model-studio/deep-thinking
_DASHSCOPE_PRESERVE_MODELS = ("qwen3.6", "qwen3.7", "qwen3.8", "kimi-k2.6", "kimi-k2.7")


def dashscope_preserve_thinking_extras(model: Optional[str]) -> dict:
    """``extra_body`` keys that keep replayed reasoning on a DashScope-hosted model, else ``{}``."""
    m = (model or "").strip().lower()
    if any(token in m for token in _DASHSCOPE_PRESERVE_MODELS):
        return {"preserve_thinking": True}
    if m.startswith("glm-5"):
        return {"clear_thinking": False}
    return {}


def ox_alpha_reasoning_extras(reasoning_config: Optional[dict], model: Optional[str]) -> tuple[dict, dict]:
    """Ox Alpha (``x-preview-f-free``) ``reasoning_effort`` translation for the
    opencode-zen profile (low/high/max only; anything else 400s)."""
    if (model or "").strip().rsplit("/", 1)[-1].lower() != "x-preview-f-free":
        return {}, {}
    effort = requested_effort(reasoning_config)
    clamped = clamp_effort(None if effort == "none" else effort, OX_ALPHA_EFFORTS, OX_ALPHA_OVERRIDES)
    return ({}, {"reasoning_effort": clamped}) if clamped in OX_ALPHA_EFFORTS else ({}, {})
