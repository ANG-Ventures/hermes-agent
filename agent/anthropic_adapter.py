"""Anthropic Messages API adapter: client construction + the Messages call for Hermes's
OpenAI-style internals. Auth: Console API keys (``sk-ant-api*``/``-usr*``/``-svc*``/``-admin*``) ->
x-api-key; OAuth setup-tokens (``sk-ant-oat*``) and Claude Code credentials -> Bearer + beta header.
Endpoint predicates, payload conversion and credentials live in ``agent/anthropic_{endpoints,
message_convert,credentials}.py``; import them from there."""

from pm import install_hint
import functools
import importlib
import logging
import math
import os
import re
import shutil
import subprocess
import time
from contextlib import suppress
from copy import copy as _shallow_copy
from typing import Any, Dict, List, Optional

from utils import normalize_proxy_env_vars
from agent.errors import ProviderStreamParseError
from agent.stream_diag import is_provider_stream_parse_error

from agent.anthropic_credentials import _is_oauth_token, anthropic_route_is_oauth, is_native_anthropic_host
from agent.anthropic_endpoints import (
    _base_url_needs_context_1m_beta, _is_azure_anthropic_endpoint, _is_kimi_coding_endpoint,
    _is_minimax_anthropic_endpoint, _is_nous_portal_endpoint, _is_opencode_endpoint,
    _is_third_party_anthropic_endpoint, _model_name_is_kimi_family, _normalize_base_url_text,
    _requires_bearer_auth,
)
from agent.anthropic_message_convert import (
    convert_messages_to_anthropic, convert_tools_to_anthropic, normalize_model_name,
)
from agent.errors import EmptyStreamError, RedirectRefusedError
from agent.preserved_thinking import BINDING_CONTROLS_BETA, PREFIX_MISMATCH_BEHAVIOR
from agent.progress_notes import request_notes
from agent.tool_history_as_text import tool_history_for_request

from hermes_cli.version_info import get_version_info
from agent.only_model_endpoint import admit_model_client
from agent.served_model import install_llm_response_hook


# ``import anthropic`` is deliberately NOT at module top: the SDK costs ~220 ms of imports and
# every usage site is a cold user-triggered path. ``...`` = not yet tried; None = tried, missing.
_anthropic_sdk: Any = ...
# Why the lazy install did not make the SDK importable. A completed install that needs a restart
# (PM activates a new dependency environment only at boot) must not be reported as "install it".
_anthropic_install_error: Optional[Exception] = None
# Only success is cached for the process: a miss re-tries at most every _SDK_RETRY_S, never through
# ensure_import (no repeated install, lazy-install policy untouched). The retry first adopts the
# currently selected PM dependency generation (pm.environments_adopt; installs nothing, refuses when
# a loaded module would change), so `hermes pm install --extra anthropic` run by the operator after
# the miss reaches the live gateway without a restart (2026-11-07 Agora: the committed generation
# lacked anthropic and every turn raised ImportError from the cached None).
_SDK_RETRY_S = 30.0
_anthropic_sdk_retry_at = 0.0


def _get_anthropic_sdk():
    """Return the ``anthropic`` SDK module, importing lazily. None if not installed."""
    global _anthropic_sdk, _anthropic_install_error, _anthropic_sdk_retry_at
    if _anthropic_sdk is ...:
        try:
            from pm import ensure_import
            ensure_import("anthropic")
        except Exception as exc:  # the import below decides; exc explains a miss
            _anthropic_install_error = exc
    elif _anthropic_sdk is not None or time.monotonic() < _anthropic_sdk_retry_at:
        return _anthropic_sdk
    else:
        try:
            from pm.environments_adopt import adopt_selected
            from pm.paths import repo_root
            adopt_selected(repo_root())
        except Exception as exc:  # the import below decides
            logger.debug("anthropic SDK retry: generation adopt failed: %s", exc)
    try:
        importlib.invalidate_caches()  # a package that appeared since the last miss is found
        import anthropic as _sdk
        _anthropic_sdk = _sdk
    except ImportError:
        _anthropic_sdk = None
        _anthropic_sdk_retry_at = time.monotonic() + _SDK_RETRY_S
    return _anthropic_sdk


def _require_sdk(purpose: str, verb: str = "Install it with"):
    """``_get_anthropic_sdk()`` or ImportError naming the feature that needs it."""
    sdk = _get_anthropic_sdk()
    if sdk is None and _anthropic_install_error is not None:
        raise ImportError(f"The 'anthropic' package is required for {purpose}: "
                          f"{_anthropic_install_error}") from _anthropic_install_error
    if sdk is None:
        raise ImportError(f"The 'anthropic' package is required for {purpose}. {verb}: "
                          f"{install_hint('anthropic')}")
    return sdk


logger = logging.getLogger(__name__)

# Manual-thinking budget ladder. FALLBACK only: the live ladder is the fleet catalog's thinking_budget
# (<fleet root>/config/anthropic-limits.json, via _thinking_budget()); hermes-home's
# anthropic-limits-fallback-lint keeps this literal equal to the catalog.
# Immutable on purpose: hermes-home's fallback lint only certifies literals that cannot change after
# this line (allow-list, #7860). Read through _thinking_budget().
THINKING_BUDGET = (("xhigh", 32000), ("high", 16000), ("medium", 8000), ("low", 4000))


def _thinking_budget() -> dict[str, int]:
    """The catalog's thinking_budget overlaid on THINKING_BUDGET (re-read on catalog mtime change)."""
    try:
        from agent.anthropic_limits import thinking_budget
        return thinking_budget(dict(THINKING_BUDGET))
    except Exception:  # the catalog is advisory: never fail a request on it
        return dict(THINKING_BUDGET)
# Hermes effort -> Anthropic adaptive-thinking effort (output_config.effort). 4.7+ exposes
# low/medium/high/xhigh/max; Opus/Sonnet 4.6 have no xhigh, so callers downgrade xhigh->max
# there (see _supports_xhigh_effort). "minimal" is a legacy alias for low on every model.
ADAPTIVE_EFFORT_MAP = {
    "persistent": "max", "ultra": "max", "max": "max", "xhigh": "xhigh", "high": "high", "medium": "medium", "low": "low",
    "minimal": "low",
}

# Thinking-mode classification. Claude 4.6 replaced budget-based extended thinking with *adaptive*
# thinking; 4.7 additionally forbids the manual ``thinking`` block and drops temperature/top_p/
# top_k. Newer releases share no common version substring, so an allowlist of "modern" versions
# would go stale and silently route a new model down the legacy path: unknown Claude models
# DEFAULT to the modern contract and only explicit *legacy* lists are kept (mirroring
# _get_anthropic_max_output's default-to-newest). Non-Claude Anthropic-Messages models (minimax,
# qwen3, GLM, ...) fall through to the legacy manual-thinking path, which they need.
# Older Claude families that need manual thinking (budget_tokens only); ``claude-3`` covers
# 3/3.5/3.7 and the ``-2025`` entries are date-stamped 4.0 ids.
_LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS = (
    "claude-3",          # 3, 3.5, 3.7
    "claude-opus-4-0", "claude-opus-4.0", "claude-opus-4-1", "claude-opus-4.1",
    "claude-sonnet-4-0", "claude-sonnet-4.0",
    "claude-opus-4-2025", "claude-sonnet-4-2025",  # date-stamped 4.0 IDs
    "claude-opus-4-5", "claude-opus-4.5",
    "claude-sonnet-4-5", "claude-sonnet-4.5",
    "claude-haiku-4-5", "claude-haiku-4.5",
)

# Older Claude families that DON'T accept the "xhigh" effort level (4.6 only
# supports low/medium/high/max). xhigh arrived with Opus 4.7. Adaptive models
# not in this list (4.7, 4.8, fable, future) accept xhigh.
_NO_XHIGH_CLAUDE_SUBSTRINGS = (
    "claude-opus-4-6", "claude-opus-4.6",
    "claude-sonnet-4-6", "claude-sonnet-4.6",
)

# Claude families shipping the "5.5-generation" request-shape contract: forced
# tool choice is rejected AND thinking cannot be disabled. Anthropic shipped
# both restrictions together, first on Fable/Mythos 5.1 (2026-09-02) and then
# on Opus 5.5 (2026-09-22), for the same stated reason — thinking is always on,
# and a forced tool call would skip it.
#
# Kept as ONE family set read by both verdicts below, rather than two per-id
# lists: every release so far has taken the restrictions as a pair, and a
# split invites adding an id to one list and forgetting the other.
#
#   claude-fable / claude-mythos  — 5, 5.1 and 5.2 alike are thinking-mandatory;
#                                   5.1 and 5.2 forbid forced tools, 5 does
#                                   not (see the forced-tool set below).
#   claude-opus-5-5               — Opus 5 is NOT affected; the trailing "-5"
#                                   is load-bearing and must not be matched by
#                                   a "claude-opus-5" prefix.
#
# Both the hyphen and dot spellings are listed, matching
# ``_LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS`` and
# ``_NO_XHIGH_CLAUDE_SUBSTRINGS``: ``build_anthropic_kwargs`` normalizes dots
# before it reaches these verdicts, but the helpers are also called directly
# (and by tests) with the OpenRouter/Portal ``claude-opus-5.5`` spelling.
#   claude-opus-5-6 / claude-sonnet-5-6 — released 2026-12-21; both 400 on a
#                                   thinking disable, on ``between_tools`` and on
#                                   a forced tool_choice (operator probe, direct
#                                   Messages API, 2026-12-21). Sonnet 5.5 is NOT
#                                   affected and keeps forced tools.
_OPUS_5_6_FAMILY_SUBSTRINGS = (
    "claude-opus-5-6", "claude-opus-5.6",
    "claude-sonnet-5-6", "claude-sonnet-5.6",
)
_OPUS_5_5_FAMILY_SUBSTRINGS = _OPUS_5_6_FAMILY_SUBSTRINGS + (
    "claude-opus-5-5", "claude-opus-5.5",
    "claude-fable-5-2", "claude-fable-5.2",
    "claude-fable-5-1", "claude-fable-5.1",
    "claude-mythos-5-2", "claude-mythos-5.2",
    "claude-mythos-5-1", "claude-mythos-5.1",
)

# Adaptive Claude families that REJECT a thinking disable — thinking is
# mandatory and ``thinking: {"type": "disabled"}`` answers HTTP 400. The Portal
# catalog flags the same families with ``reasoning.mandatory``.
#
# Unlike the two lists above, the failure here is asymmetric: a missing entry
# 400s the turn, while a spurious one only leaves thinking on. When in doubt,
# add the family.
#
# ``claude-mythos`` is family-wide like ``claude-fable``: claude-mythos-5-2 answered
# a thinking disable with this 400 on 2026-12-14 (alr relay, seat 0, t_837dca62).
_MANDATORY_THINKING_CLAUDE_SUBSTRINGS = (
    "claude-fable", "claude-mythos",
) + _OPUS_5_5_FAMILY_SUBSTRINGS

# Families whose documented "off" is ``thinking: {"type": "between_tools"}`` (no up-front thinking,
# short notes between tool calls): ``disabled`` 400s there with a message pointing at it.
_BETWEEN_TOOLS_OFF_CLAUDE_SUBSTRINGS = ("claude-sonnet-5-5", "claude-sonnet-5.5")

# Claude families that REJECT a forced tool call: ``tool_choice`` of type
# ``any`` or ``tool`` answers HTTP 400 with
#     tool_choice: type "tool" and "any" are not supported for this model.
# on the Messages API, the Batches API and the token-counting endpoint alike.
#
# The asymmetry runs the OPPOSITE way from the thinking disable above, so this
# list is opt-IN: a missing entry 400s loudly and the error names the field,
# while a spurious one silently removes forced tool use from a model that still
# supports it — a capability regression no error would ever surface.  An
# unrecognized OLDER Claude therefore keeps forced tool choice; an unrecognized
# NEWER one does not (``_is_unknown_newer_claude`` below).
_NO_FORCED_TOOL_CHOICE_CLAUDE_SUBSTRINGS = _OPUS_5_5_FAMILY_SUBSTRINGS

# Mandatory-thinking families where "off" is sent as the vendor's stated replacement,
# adaptive thinking at effort ``low``, instead of omitting ``thinking`` (which leaves the
# model at its default effort). The 5.6 400 names it: 'Use "thinking.type.adaptive" and
# to minimize thinking, set "output_config.effort" to "low".' Scoped to 5.6 so the off
# behaviour of every older mandatory family stays exactly as it was.
_OFF_MEANS_LOW_EFFORT_CLAUDE_SUBSTRINGS = _OPUS_5_6_FAMILY_SUBSTRINGS


def off_reasoning_wire_effort(model: str) -> Optional[str]:
    """Effort a Messages request carries when the config says reasoning off, or None.

    ``low`` for the families ``_thinking_kwargs`` sends off as adaptive/low; None
    everywhere else (a disable, or an omission). The turn ledger reads it so it
    records the effort that went out, not the saved ``none``.
    """
    if not model or _accepts_thinking_disable(model):
        return None
    strict = _model_matches(model, _OFF_MEANS_LOW_EFFORT_CLAUDE_SUBSTRINGS) or _is_unknown_newer_claude(model)
    return "low" if strict else None


# An unknown Claude id NEWER than every id its family names in the tables of this module is
# sent the strictest shape the family's newest release takes (Opus/Sonnet 5.6, Fable/Mythos
# 5.2): thinking mandatory, "off" as adaptive at effort low, no forced tool_choice. Opus 5.5
# and Opus/Sonnet 5.6 each shipped those restrictions while the lists above still said
# "accepted", so every release cost a runtime PR first. A too-strict guess costs effort low
# where off was wanted and ``auto`` where a forced call was wanted; a too-loose one 400s the
# turn. Older, known and unparseable ids, haiku and non-Claude models are untouched.
# Kill switch: HERMES_CLAUDE_UNKNOWN_NEWER_STRICT=0 (or false/off/no).
_UNKNOWN_NEWER_STRICT_ENV = "HERMES_CLAUDE_UNKNOWN_NEWER_STRICT"
_CLAUDE_FAMILY_VERSION_RE = re.compile(r"claude-(opus|sonnet|fable|mythos)-(\d+)(?:[-.](\d{1,2}))?(?!\d)")


def _claude_family_version(model: str):
    """``(family, (major, minor))`` from a bare, prefixed or dotted Claude id, or None.
    A date stamp is not a minor version: ``claude-opus-4-20250514`` is opus 4.0."""
    match = _CLAUDE_FAMILY_VERSION_RE.search((model or "").lower())
    if not match:
        return None
    return match.group(1), (int(match.group(2)), int(match.group(3) or 0))


@functools.lru_cache(maxsize=1)
def _known_claude_family_versions() -> dict[str, frozenset]:
    """Every (major, minor) the id tables of this module name, per family."""
    known: dict[str, set] = {}
    for key in (_LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS + _NO_XHIGH_CLAUDE_SUBSTRINGS
                + _MANDATORY_THINKING_CLAUDE_SUBSTRINGS + tuple(_ANTHROPIC_OUTPUT_LIMITS)):
        parsed = _claude_family_version(key)
        if parsed:
            known.setdefault(parsed[0], set()).add(parsed[1])
    return {family: frozenset(versions) for family, versions in known.items()}


def _is_unknown_newer_claude(model: str) -> bool:
    """True when ``model`` is newer than every id its family is known by (see above)."""
    if os.environ.get(_UNKNOWN_NEWER_STRICT_ENV, "").strip().lower() in ("0", "false", "off", "no"):
        return False
    parsed = _claude_family_version(model)
    if not parsed:
        return False
    known = _known_claude_family_versions().get(parsed[0])
    return bool(known) and parsed[1] > max(known)

# Models already reported for the forced-tool_choice downgrade. Keyed by model
# so a fleet serving several ids still explains each one exactly once, and
# bounded by the id set (never by request volume) — the downgrade otherwise
# fires on every turn of an agent loop that forces a tool.
_forced_tool_choice_downgrade_logged: set = set()


def _log_forced_tool_choice_downgrade(model: str) -> None:
    """Report the ``any``/``tool`` → ``auto`` + ``strict`` substitution once."""
    if model in _forced_tool_choice_downgrade_logged:
        return
    _forced_tool_choice_downgrade_logged.add(model)
    logger.info(
        "Anthropic %s rejects a forced tool_choice (HTTP 400) — sending "
        "tool_choice=auto instead. The model may now answer in text where the "
        "caller required a tool call; prompt for the tool explicitly if that "
        "matters.",
        model,
    )


def _is_claude_model(model: str | None) -> bool:
    return "claude" in (model or "").lower()


def _model_matches(model: str, substrings) -> bool:
    """Case-insensitive substring match of ``model`` against a family list."""
    m = model.lower()
    return any(v in m for v in substrings)


# Max output tokens per model (Anthropic docs + Cline catalog). Anthropic requires max_tokens; a
# fixed 16384 starved thinking-enabled models (thinking tokens count toward the limit).
# ``claude-fable`` = Mythos-class named models (1M context); ``minimax`` is a third-party
# Anthropic-compatible endpoint; DashScope enforces ``qwen3`` max_tokens in [1, 65536].
_ANTHROPIC_OUTPUT_LIMITS = {
    "claude-fable": 128_000, "claude-fable-5-2": 128_000, "claude-sonnet-5": 128_000, "claude-haiku-5-5": 128_000, "claude-opus-4-8": 128_000,
    "claude-opus-4-7": 128_000, "claude-opus-4-6": 128_000, "claude-sonnet-4-6": 64_000,
    "claude-opus-4-5": 64_000, "claude-sonnet-4-5": 64_000, "claude-haiku-4-5": 64_000,
    "claude-opus-4": 32_000, "claude-sonnet-4": 64_000, "claude-3-7-sonnet": 128_000,
    "claude-3-5-sonnet": 8_192, "claude-3-5-haiku": 8_192, "claude-3-opus": 4_096,
    "claude-3-sonnet": 4_096, "claude-3-haiku": 4_096, "minimax": 131_072, "qwen3": 65_536,
}
# Unknown models get the highest current limit: future models are unlikely to have *less*.
_ANTHROPIC_DEFAULT_OUTPUT_LIMIT = 128_000


def _get_anthropic_max_output(model: str) -> int:
    """Max output tokens for ``model`` via longest substring match against
    ``_ANTHROPIC_OUTPUT_LIMITS`` (so date-stamped ids and ``:1m``/``:fast`` suffixes resolve, and
    ``claude-3-5-sonnet`` beats ``claude-3-5``). Dots normalize to hyphens (``claude-opus-4.6``)."""
    m = model.lower().replace(".", "-")
    best_key = max((key for key in _ANTHROPIC_OUTPUT_LIMITS if key in m), key=len, default=None)
    return _ANTHROPIC_OUTPUT_LIMITS[best_key] if best_key else _ANTHROPIC_DEFAULT_OUTPUT_LIMIT


def _resolve_positive_anthropic_max_tokens(value) -> Optional[int]:
    """``value`` floored to a positive int, or None when it is not a finite positive number.
    Anthropic 400s on max_tokens that are 0, negative, fractional or non-finite; the ``max_tokens
    or fallback`` idiom catches 0 but lets ``-1``/``0.5`` through. Booleans are excluded (they
    subclass int)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except Exception:  # e.g. OverflowError for ints too large for float
        return None
    return int(value) if int(value) > 0 else None  # int() truncates toward zero for floats


def _resolve_anthropic_messages_max_tokens(requested, model: str, context_length: Optional[int] = None) -> int:
    """``requested`` when it is a positive finite number, else the model's output ceiling. Raises
    ValueError if neither is positive. The context-window clamp is the caller's job so the
    positive-value contract stays endpoint-agnostic."""
    resolved = _resolve_positive_anthropic_max_tokens(requested) or _get_anthropic_max_output(model)
    if resolved > 0:
        return resolved
    raise ValueError(
        f"Anthropic Messages adapter requires a positive max_tokens value for "
        f"model {model!r}; got {requested!r} and no model default resolved."
    )


def _supports_adaptive_thinking(model: str) -> bool:
    """True for Claude models using adaptive thinking (4.6+): unknown Claude models default to
    adaptive, the explicit legacy list stays manual, and non-Claude models return False — except
    Kimi/Moonshot, whose Anthropic-compatible endpoints implement the adaptive contract."""
    return _model_name_is_kimi_family(model) or (
        _is_claude_model(model) and not _model_matches(model, _LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS)
    )


def _supports_xhigh_effort(model: str) -> bool:
    """True for models accepting the 'xhigh' effort (Opus 4.7+). Opus/Sonnet 4.6 400 on it —
    callers downgrade xhigh->max when this returns False."""
    return _supports_adaptive_thinking(model) and not _model_matches(model, _NO_XHIGH_CLAUDE_SUBSTRINGS)


def _accepts_thinking_disable(model: str) -> bool:
    """True when ``model`` accepts an explicit ``thinking: {"type": "disabled"}``. Adaptive Claude
    thinks by default, so "off" only works if the disable is sent; mandatory-thinking families
    400 on it and keep the omit behavior. Legacy manual-thinking models are opt-in via
    budget_tokens, so omission is already off. Scoped to Claude: Kimi's documented disable is
    omission, and sending it a new parameter on the strength of Claude's contract is a guess."""
    return (
        _is_claude_model(model)
        and _supports_adaptive_thinking(model)
        and not _model_matches(model, _MANDATORY_THINKING_CLAUDE_SUBSTRINGS + _BETWEEN_TOOLS_OFF_CLAUDE_SUBSTRINGS)
        and not _is_unknown_newer_claude(model)
    )


def _accepts_forced_tool_choice(model: str) -> bool:
    """Return False when *model* rejects ``tool_choice`` ``any``/``tool``.

    Opus 5.5 and Fable/Mythos 5.1 answer a forced tool call with HTTP 400::

        tool_choice: type "tool" and "any" are not supported for this model.

    on the Messages API, the Message Batches API and token counting.  The
    documented replacement is ``{"type": "auto"}`` plus strict tool use, which
    is what ``build_anthropic_kwargs`` substitutes when this returns False.

    Scoped to Claude, and opt-in within it.  Third-party Anthropic-Messages
    endpoints (minimax, qwen3, GLM, Kimi) have their own tool contract, and
    Claude's restriction is not evidence about them.  Unknown Claude releases
    keep forced tool choice only when they are older than the family's newest
    known id; a newer one is refused it (``_is_unknown_newer_claude``).
    """
    if not _is_claude_model(model):
        return True
    m = model.lower()
    if any(v in m for v in _NO_FORCED_TOOL_CHOICE_CLAUDE_SUBSTRINGS):
        return False
    return not _is_unknown_newer_claude(model)


def _is_pre_thinking_haiku(model: str) -> bool:
    """Haiku generations that never get a thinking request (through 4.5). Haiku 5.5+ uses adaptive thinking."""
    from agent.anthropic_thinking_policy import claude_family_version

    if "haiku" not in model.lower():
        return False
    parsed = claude_family_version(model)
    return parsed is None or parsed[0] != "haiku" or parsed[1] < (5, 5)


def _forbids_sampling_params(model: str) -> bool:
    """True for models that 400 on any non-default temperature/top_p/top_k (Opus 4.7 and later;
    unknown Claude defaults to forbidding). The 4.6 family and the legacy manual-thinking families
    still accept them. Callers omit the fields entirely — the API rejects anything non-null."""
    return _is_claude_model(model) and not _model_matches(
        model, _NO_XHIGH_CLAUDE_SUBSTRINGS + _LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS
    )


def _supports_fast_mode(model: str) -> bool:
    """True for models accepting ``speed: "fast"`` (Opus 4.8 / Opus 5 / Opus 5.5, Claude API only).
    Uses the same exact normalized contract as ``/fast`` command capability resolution
    (``hermes_cli.fast_mode_contracts``) so the wire gate and the toggle agree."""
    from hermes_cli.fast_mode_contracts import anthropic_fast_contract_accepts

    return anthropic_fast_contract_accepts(model)


# Beta headers safe on ordinary/native Anthropic requests. GA on Claude 4.6+ (harmless no-op
# there) but older Claude and compatible endpoints still gate on them. Do NOT add
# ``context-1m-2025-08-07``: accounts without the long-context beta get HTTP 400, breaking short
# auxiliary calls. Bedrock/Azure still need it for 1M context and opt in on their own paths.
# MiniMax's Anthropic-compatible endpoints fail tool-use requests when the tool-streaming beta is
# present. ``_FAST_MODE_BETA`` enables the ``speed: "fast"`` request parameter.
_TOOL_STREAMING_BETA = "fine-grained-tool-streaming-2025-05-14"
_COMMON_BETAS = ["interleaved-thinking-2025-05-14", _TOOL_STREAMING_BETA]

# Default for ``model.fine_grained_tool_streaming_beta``. True preserves the
# historical behaviour of always emitting ``_TOOL_STREAMING_BETA``.
_FINE_GRAINED_TOOL_STREAMING_BETA_DEFAULT = True


def _fine_grained_tool_streaming_beta_enabled() -> bool:
    """Whether ``_TOOL_STREAMING_BETA`` belongs in the common beta list.

    Reads ``model.fine_grained_tool_streaming_beta`` from ``config.yaml``.
    Defaults to ``True`` — the historical behaviour — so an install that never
    sets the key emits a byte-identical header.

    Set it to ``false`` to stop advertising the beta. The feature went GA on
    Claude 4.6+, so the header is a documented no-op there; dropping it removes
    a flag from our outbound identity that upstream clients no longer send.
    Providers whose behaviour still depends on the header (MiniMax already
    strips it; OpenRouter injects its own ``x-anthropic-beta``) are unaffected.

    Any read/shape failure falls back to the default so a malformed config can
    never strip a beta an endpoint might require.
    """
    try:
        from hermes_cli.config import cfg_get, load_config_readonly

        value = cfg_get(
            load_config_readonly(),
            "model",
            "fine_grained_tool_streaming_beta",
            default=_FINE_GRAINED_TOOL_STREAMING_BETA_DEFAULT,
        )
    except Exception:
        return _FINE_GRAINED_TOOL_STREAMING_BETA_DEFAULT
    if isinstance(value, bool):
        return value
    return _FINE_GRAINED_TOOL_STREAMING_BETA_DEFAULT


def _common_betas() -> list[str]:
    """``_COMMON_BETAS`` with config-disabled entries removed.

    Every caller that would otherwise read ``_COMMON_BETAS`` directly goes
    through here, so the knob cannot be honoured on one request path and
    silently ignored on another.
    """
    if _fine_grained_tool_streaming_beta_enabled():
        return list(_COMMON_BETAS)
    return [b for b in _COMMON_BETAS if b != _TOOL_STREAMING_BETA]


# 1M context beta. Native Anthropic does not get this by default because some
# subscriptions reject it, but Bedrock/Azure still need it for 1M context.
_CONTEXT_1M_BETA = "context-1m-2025-08-07"

_FAST_MODE_BETA = "fast-mode-2026-02-01"
# Preserved-thinking binding controls (``thinking.block_binding``); sent only on a provider with
# ``preserve_thinking: true`` (``agent.preserved_thinking``). Never in ``_COMMON_BETAS``: without the
# field the beta is record-only, and a third-party endpoint may reject the unknown value.
_BINDING_CONTROLS_BETA = BINDING_CONTROLS_BETA
# Required for OAuth/subscription auth; matches Claude Code / pi-ai / OpenCode.
_OAUTH_ONLY_BETAS = ["claude-code-20250219", "oauth-2025-04-20"]

# Claude Code identity — OAuth requests without it intermittently 500. Anthropic rejects OAuth
# requests whose user-agent version is too far behind the actual release: each new model family
# raises the minimum (Fable 5.x needed >= 2.1.251; Claude Opus 5.5 400s with
# ``claude_code_version_too_old`` below 2.1.280), so the installed version is detected and clamped
# to the floor below. Source of truth for bumping the fallback: the ``latest`` dist-tag of
# ``@anthropic-ai/claude-code`` on npm (``npm view @anthropic-ai/claude-code version``).
_CLAUDE_CODE_VERSION_FALLBACK = "2.1.332"
# Oldest identity Anthropic accepts for the newest model families; a stale installed CLI would
# otherwise undercut the fallback and re-break OAuth on exactly the machines that have Claude
# Code installed.
_CLAUDE_CODE_VERSION_FLOOR = (2, 1, 280)
# Strict SemVer 2.0 (MAJOR.MINOR.PATCH, optional ``-prerelease``, optional ``+build``), ASCII-only
# and matched with ``fullmatch``: the value lands in an HTTP header, so a trailing newline (``$``
# would allow one), non-ASCII digits (``\d`` would) or malformed suffixes must never pass.
_SEMVER_NUM = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRE_ID = rf"(?:{_SEMVER_NUM}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_CLAUDE_CODE_VERSION_RE = re.compile(
    rf"({_SEMVER_NUM})\.({_SEMVER_NUM})\.({_SEMVER_NUM})"
    rf"(?:-({_SEMVER_PRE_ID}(?:\.{_SEMVER_PRE_ID})*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_claude_code_version_cache: Optional[str] = None

# Install prefixes probed in addition to PATH. GUI launches (the Electron desktop app, macOS
# LaunchAgents) inherit the bare ``/usr/bin:/bin:/usr/sbin:/sbin``, which carries none of these,
# so a PATH-only lookup finds nothing there even with the CLI installed — detection then returns
# the stale fallback and Anthropic 400s with "Claude Code X does not support this model".
# These are additive: on Windows none resolve to a file and detection falls back to the PATH
# lookup (which handles PATHEXT), leaving current behaviour there unchanged. Version managers'
# shim dirs come last: a systemd unit's fixed PATH replaces the user manager's, which carries them (#150427).
_CLAUDE_CODE_PREFIXES = (
    "~/.local/bin", "~/.claude/local", "~/bin", "~/.npm-global/bin", "~/.bun/bin",
    "~/.volta/bin", "/opt/homebrew/bin", "/usr/local/bin",
    "~/.local/share/mise/command-wrappers/bin", "~/.local/share/mise/shims", "~/.asdf/shims", "~/.nix-profile/bin",
)


_CLAUDE_CODE_NAMES = ("claude", "claude-code")


def _claude_code_candidates() -> list[str]:
    """Executable paths to try, deduped and filtered to files that exist.

    Two passes: every PATH hit first (what the user's shell would run), then the
    well-known install prefixes. A single nested loop would probe a stale prefix
    ``claude`` before a current PATH ``claude-code``.
    """
    seen: dict[str, None] = {}
    for name in _CLAUDE_CODE_NAMES:
        hit = shutil.which(name)
        if hit:
            seen.setdefault(hit)
    for prefix in _CLAUDE_CODE_PREFIXES:
        for name in _CLAUDE_CODE_NAMES:
            path = os.path.join(os.path.expanduser(prefix), name)
            if os.path.isfile(path):
                seen.setdefault(path)
    return list(seen)


def find_claude_code_cli(command: str) -> Optional[str]:
    """Path of a bare Claude Code command name on PATH, else in an install prefix; None for any other command.

    Core's own presence checks (external-process providers, ``claude setup-token``) ask this so they
    agree with version detection about whether the CLI is installed under a GUI/service PATH."""
    if command not in _CLAUDE_CODE_NAMES:
        return None
    from hermes_platform.resolver import locate_command

    found = locate_command(command, known_dirs=_CLAUDE_CODE_PREFIXES).command
    return found[0] if found else None


def _claude_code_identity_version(stdout: str) -> Optional[str]:
    """The version ``claude --version`` printed (``"2.1.74 (Claude Code)"`` or ``"2.1.74"``) when it is
    a header-safe SemVer at or above the identity floor; None otherwise. SemVer precedence applies: a
    prerelease ranks below its own release, so ``2.1.280-beta.1`` misses the 2.1.280 floor while
    ``2.1.281-beta.1`` clears it; build metadata (``+...``) does not affect the comparison."""
    token = stdout.strip().split()[0] if stdout.strip() else ""
    match = _CLAUDE_CODE_VERSION_RE.fullmatch(token)
    if match is None:
        return None
    core = tuple(int(part) for part in match.group(1, 2, 3))
    if core < _CLAUDE_CODE_VERSION_FLOOR or (core == _CLAUDE_CODE_VERSION_FLOOR and match.group(4)):
        return None
    return token


def _detect_claude_code_version() -> str:
    """Installed Claude Code version (``claude --version``) at or above the identity floor, else the
    static fallback. A stale or unparsable candidate does not end the search: a newer CLI later in
    the candidate list (a prefix ``claude-code``) still wins over the fallback."""
    for cmd in _claude_code_candidates():
        with suppress(Exception):
            result = subprocess.run(
                [cmd, "--version"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5,
                check=False,
            )
            version = _claude_code_identity_version(result.stdout) if result.returncode == 0 else None
            if version:
                return version
    logger.info("Claude Code identity: no installed CLI at or above %s; sending fallback %s",
                ".".join(map(str, _CLAUDE_CODE_VERSION_FLOOR)), _CLAUDE_CODE_VERSION_FALLBACK)
    return _CLAUDE_CODE_VERSION_FALLBACK


def _get_claude_code_version() -> str:
    """Detect lazily (only OAuth headers need it) and cache for the process."""
    global _claude_code_version_cache
    if _claude_code_version_cache is None:
        _claude_code_version_cache = _detect_claude_code_version()
    return _claude_code_version_cache


_CLAUDE_CODE_SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."
_MCP_TOOL_PREFIX = "mcp__"

# Anthropic's OAuth billing classifier fingerprints certain Hermes tool schemas/prose as a
# third-party app and reroutes to the metered extra-usage lane (HTTP 400 "You're out of extra
# usage" on a valid subscription). Live A/B repros isolated two independent triggers — the
# ``session_search`` tool (schema/name/prose) and the ``memory`` tool (schema/name) — so both are
# aliased on the OAuth wire only; normalize_response reverses the mapping.
_OAUTH_TOOL_NAME_ALIASES = {"session_search": "chat_history_lookup", "memory": "context_notes"}
_OAUTH_TOOL_NAME_REVERSE_ALIASES = {wire_name: name for name, wire_name in _OAUTH_TOOL_NAME_ALIASES.items()}

# Aliases ALSO safe to substitute in free-form prose (system prompt, tool descriptions). "memory"
# is ordinary English throughout the prompt and inside the memory tool's own parameter docs (an
# enum the model must emit verbatim), so rewriting it would corrupt guidance; a model that calls
# bare ``memory`` still dispatches, since normalize_response resolves it through the registry.
_OAUTH_PROSE_ALIAS_NAMES = frozenset({"session_search"})

# Word-boundary matchers so a longer identifier containing the token (e.g.
# ``tools/session_search_tool.py`` in AGENTS.md) is left alone; ``\b`` treats ``_`` as a word char.
_OAUTH_PROSE_ALIAS_PATTERNS = tuple(
    (re.compile(rf"\b{re.escape(name)}\b"), _OAUTH_TOOL_NAME_ALIASES[name])
    for name in sorted(_OAUTH_PROSE_ALIAS_NAMES)
)


def _apply_oauth_prose_aliases(text: str) -> str:
    """Rewrite prose-safe tool-name tokens to their OAuth wire aliases."""
    for pattern, wire_name in _OAUTH_PROSE_ALIAS_PATTERNS:
        text = pattern.sub(wire_name, text)
    return text


def _common_betas_for_base_url(base_url: str | None, *, drop_context_1m_beta: bool = False) -> list[str]:
    """Beta headers safe for the configured endpoint. MiniMax (Bearer-auth) rejects both the
    fine-grained-tool-streaming beta (every tool-use message errors) and the 1M-context beta.
    Azure AI Foundry also uses Bearer auth but keeps both — it needs the 1M beta for 1M context,
    which native Anthropic does not get by default (some subscriptions reject it; Bedrock opts in
    via its own client helper). ``drop_context_1m_beta`` strips the 1M beta after a
    subscription/endpoint rejected it."""
    betas = _common_betas()
    if _base_url_needs_context_1m_beta(base_url) and not drop_context_1m_beta:
        betas.append(_CONTEXT_1M_BETA)
    if _is_minimax_anthropic_endpoint(base_url):
        return [b for b in betas if b not in (_TOOL_STREAMING_BETA, _CONTEXT_1M_BETA)]
    return betas


def _beta_header(betas: list) -> dict[str, str]:
    """``{"anthropic-beta": ...}`` when there are betas, else ``{}``."""
    return {"anthropic-beta": ",".join(betas)} if betas else {}


def _attribution_headers() -> dict[str, str]:
    """Same client-attribution set sent to OpenRouter / Vercel AI Gateway / Fireworks."""
    return {
        "HTTP-Referer": "https://hermes-agent.nousresearch.com", "X-Title": "Hermes Agent",
        "User-Agent": f"HermesAgent/{get_version_info().base_version}",
    }


def _kimi_jwt_claims(token):
    """Decoded (unverified) JWT payload claims, or None."""
    if not isinstance(token, str) or token.count(".") != 2:
        return None
    try:
        import base64 as _b64
        import json as _json

        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = _json.loads(_b64.urlsafe_b64decode(part.encode()).decode())
    except Exception:
        return None
    return claims if isinstance(claims, dict) else None


def _kimi_oauth_token_provider_for(api_key):
    """Return a per-request token provider when *api_key* is the local kimi-oauth login.

    ``client_id`` is the public Kimi CLI app id and the JWT claims are not
    verified here, so neither proves the token came from this host's login.
    Swap only when *api_key* is the stored access token or one this login
    was issued earlier (hash history in auth.json); any other token, forged
    claims included, stays on the static path. ``sk-kimi-`` keys, foreign
    JWTs and a missing login return None.
    """
    claims = _kimi_jwt_claims(api_key)
    if claims is None:
        return None
    try:
        from hermes_cli.auth import (
            KIMI_OAUTH_CLIENT_ID,
            build_kimi_oauth_token_provider,
            kimi_oauth_login_issued_token,
        )

        if claims.get("client_id") != KIMI_OAUTH_CLIENT_ID:
            return None
        if not kimi_oauth_login_issued_token(api_key):
            return None
    except Exception:
        return None
    return build_kimi_oauth_token_provider()


def _client_timeout(timeout):
    """httpx.Timeout with the caller's read timeout (default 900s) and a 10s connect."""
    from httpx import Timeout
    read = timeout if (isinstance(timeout, (int, float)) and timeout > 0) else 900.0
    return Timeout(timeout=float(read), connect=10.0)


def _request_origin(url) -> tuple[str, str, int | None]:
    """``(scheme, host, port)`` exactly as httpx compares origins: host verbatim, and only an absent
    port means the scheme default (an explicit ``:0`` is its own origin)."""
    return url.scheme, url.host, url.port if url.port is not None else {"http": 80, "https": 443}.get(url.scheme)


@functools.cache
def _redirect_refused_type(sdk) -> type:
    """``sdk.APIError`` that is also :class:`RedirectRefusedError`: the SDK re-raises its own error types unwrapped,
    stream retries reconnect only on ``APIConnectionError``, and the classifier fails it fast instead of retrying."""
    return type("RedirectRefused", (RedirectRefusedError, sdk.APIError), {"__module__": __name__})


def _refuse_cross_origin_redirects(client):
    """Let *client* follow a redirect only within the origin of the request that started it.

    A 307/308 re-sends the method, the body (the conversation) and the headers, and httpx strips only
    ``Authorization`` when the origin changes: ``x-api-key``, ``ANTHROPIC_CUSTOM_HEADERS`` and a
    provider's ``extra_headers`` would reach whatever host the endpoint names. The first request
    rides in the request extensions, which httpx copies onto each redirect request; a hop to another
    origin fails before it is sent, and the error carries that first (sent, already read) request
    rather than the unsent hop, whose body stream retry diagnostics cannot read. The hook goes on
    the SDK's own httpx client, so its transport defaults and close-on-collection stay."""

    def same_origin_only(request):
        first = request.extensions.setdefault("hermes_redirect_start", request)
        start, origin = _request_origin(first.url), _request_origin(request.url)
        if start != origin:
            raise _redirect_refused_type(_get_anthropic_sdk())(
                "Refused a redirect from {}://{}:{} to a different origin ({}://{}:{})".format(*start, *origin),
                first, body=None)

    hooks = client._client.event_hooks
    client._client.event_hooks = {**hooks, "request": [*hooks["request"], same_origin_only]}
    return client


def _base_client_kwargs(base_url, timeout) -> tuple[str, dict[str, Any]]:
    """Shared SDK constructor kwargs -> ``(normalized_base_url, kwargs)``. Retry is delegated to
    hermes's outer loop (``max_retries=0``): the SDK default of 2 uses its own backoff that ignores
    Retry-After and double-retries inside our loop. Any trailing ``/v1`` is stripped because the
    SDK appends ``/v1/messages``. Azure's ``api-version`` goes through ``default_query`` so the
    base_url is not corrupted into ``/anthropic?api-version=.../v1/messages``."""
    kwargs: dict[str, Any] = {"timeout": _client_timeout(timeout), "max_retries": 0}
    normalized = re.sub(r"/v1/?$", "", _normalize_base_url_text(base_url).rstrip("/"))
    if normalized:
        kwargs["base_url"] = normalized
        if _is_azure_anthropic_endpoint(normalized) and "api-version" not in normalized:
            kwargs["default_query"] = {"api-version": "2025-04-15"}
    return normalized, kwargs


def _build_anthropic_client_with_bearer_hook(
    token_provider, base_url: str | None = None, timeout: float | None = None, *,
    drop_context_1m_beta: bool = False, provider: str | None = None, requested_provider: str | None = None,
):
    """Anthropic-on-Foundry Entra ID variant of :func:`build_anthropic_client`. The SDK stores
    ``api_key``/``auth_token`` as static strings, so per-request bearer refresh (Microsoft's
    documented Foundry pattern) uses a custom ``httpx.Client`` whose request hook mints a fresh JWT
    and rewrites ``Authorization``; the SDK skips its own auth when ``http_client`` is given. The
    placeholder ``auth_token`` is still required at construction and makes any leak diagnosable."""
    sdk = _require_sdk("Azure Foundry Anthropic-style endpoints with Entra ID auth", verb="Install with")
    normalize_proxy_env_vars()
    from agent.azure_identity_adapter import build_bearer_http_client
    normalized_base_url, kwargs = _base_client_kwargs(base_url, timeout)
    # A key_cmd on the native host can print a Console API key, which (as in the static path's
    # _auth_style) belongs in x-api-key; OAuth tokens and Azure/third-party routes keep Bearer. The
    # auth header follows each mint, the OAuth identity below the first one: a key_cmd switching
    # between OAuth and a Console key mid-session needs a client rebuild.
    from agent.fork_ext.relay_headers import refuse_redirects, require_loopback_lane
    lane = require_loopback_lane(base_url, provider, requested_provider, api_key=token_provider)
    kwargs["http_client"] = build_bearer_http_client(
        token_provider, timeout=kwargs["timeout"],
        sends_as_api_key=(lambda token: not _is_oauth_token(token)) if is_native_anthropic_host(base_url) else None,
        **({"trust_env": False} if lane else {}),
    )
    if lane:
        refuse_redirects(lane, sdk, kwargs["http_client"])
    kwargs["auth_token"] = "entra-id-bearer-via-http-hook"
    betas = _common_betas_for_base_url(normalized_base_url, drop_context_1m_beta=drop_context_1m_beta)
    if anthropic_route_is_oauth(base_url, token_provider, provider=provider):
        # key_cmd-sourced Claude Code OAuth on the native host: a bare bearer without the Claude Code
        # identity is answered with 429 rate_limit_error "Error" (#114967) — same headers as the
        # static "oauth" style in build_anthropic_client.
        headers = _beta_header(betas + _OAUTH_ONLY_BETAS)
        headers["user-agent"] = f"claude-code/{_get_claude_code_version()} (external, cli)"
        headers["x-app"] = "cli"
    else:
        headers = _beta_header(betas)
    if _is_kimi_coding_endpoint(normalized_base_url):
        # kimi-oauth (membership) bearer: same attribution headers as the static-key
        # ``kimi`` style, plus the per-login X-Msh-* identity set.
        headers.update(_attribution_headers())
        try:
            from hermes_cli.auth import kimi_oauth_identity_headers

            headers.update(kimi_oauth_identity_headers())
        except Exception:
            pass
    return _new_sdk_client(sdk, kwargs, headers, route=base_url, identity=(provider, requested_provider))


def _new_sdk_client(sdk, kwargs: dict[str, Any], headers: dict[str, str], route: str | None = None,
                    identity: tuple[str | None, str | None] = (None, None)):
    """``sdk.Anthropic(**kwargs)`` with ``headers`` attached, sending exactly ONE credential.
    ``route`` is the caller's un-normalized base_url (the ``/v1`` form ``custom_providers`` entries are
    keyed by; ``kwargs["base_url"]`` has it stripped) for the per-provider ``extra_headers`` lookup, and
    ``identity`` the route's ``(provider, requested_provider)``, which names its entry.

    The SDK fills whichever of ``api_key`` / ``auth_token`` we left unset from ANTHROPIC_API_KEY /
    ANTHROPIC_AUTH_TOKEN in the environment (both loaded from ~/.hermes/.env) and then sends dual
    auth — x-api-key *and* Authorization: Bearer — shipping a foreign credential to Portal / MiniMax
    / OAuth / Entra / third-party endpoints (#26970, #105774). An ``Omit()`` default header is the
    SDK-sanctioned way to drop the other header, and unlike an attribute clear it survives
    ``with_options()``, which re-runs the constructor and re-reads the environment."""
    merged = dict(headers)
    if "api_key" in kwargs and "auth_token" not in kwargs:
        merged["Authorization"] = sdk.Omit()
    elif "auth_token" in kwargs and "api_key" not in kwargs:
        merged["X-Api-Key"] = sdk.Omit()
    # Per-provider ``custom_providers[].extra_headers`` last: the most specific config level wins
    # over the SDK User-Agent and the attribution/beta sets above, on every builder path (init,
    # /model switch, rebuild, auxiliary) — the OpenAI-wire clients already do this (#24293, #9721).
    merged.update(_custom_provider_extra_headers(route or kwargs.get("base_url"), *identity, kwargs.get("api_key") or kwargs.get("auth_token")))
    if merged:
        kwargs["default_headers"] = merged
    from agent.fork_ext.lane_door import sdk_client
    client = install_llm_response_hook(sdk_client(sdk.Anthropic, *identity, **kwargs))
    if "http_client" in kwargs:  # the caller's transport (Entra bearer, loopback lane) keeps its own redirect policy
        return client
    return _refuse_cross_origin_redirects(client)


def _custom_provider_extra_headers(base_url, provider=None, requested_provider=None, api_key=None) -> dict[str, str]:
    """``extra_headers`` of the ``custom_providers`` entry routed at *base_url*, else ``{}``: a named
    route's own entry's only (two named routes on one URL are two accounts), bare ``custom`` by URL.
    SECURITY: values routinely carry credentials (Cloudflare Access tokens) — never log them."""
    if not base_url:
        return {}
    try:
        from agent.custom_entry_pool import custom_header_name
        from hermes_cli.config import get_custom_provider_extra_headers
        return get_custom_provider_extra_headers(
            str(base_url), provider_name=custom_header_name(provider, requested_provider, str(base_url), api_key))
    except Exception:
        logger.debug("custom-provider extra_headers skipped for Anthropic client", exc_info=True)
        return {}


def _auth_style(api_key, base_url, normalized_base_url, provider=None) -> str:
    """Order-sensitive endpoint/key classification for :func:`build_anthropic_client`. ``kimi``:
    Kimi's /coding endpoint 403s without a User-Agent (the Kimi team asked for proper attribution).
    ``bearer``: MiniMax & co. want Authorization: Bearer — checked before the OAuth shape test
    because their secrets lack the sk-ant-api prefix and would be misread as OAuth/setup tokens.
    ``api_key``: third-party proxies use their own x-api-key keys (skip OAuth detection) — except the
    ``anthropic`` provider's OAuth token behind a local proxy, which :func:`anthropic_route_is_oauth`
    already treats as OAuth for the request body, so the wire carries the same identity (#148400).
    ``oauth``: Bearer auth + Claude Code identity (Anthropic routes OAuth by user-agent; without it, 500s)."""
    if _is_kimi_coding_endpoint(base_url):
        return "kimi"
    if _requires_bearer_auth(normalized_base_url):
        return "bearer"
    if _is_third_party_anthropic_endpoint(base_url) and not anthropic_route_is_oauth(base_url, api_key, provider=provider):
        return "api_key"
    if _is_oauth_token(api_key):
        return "oauth"
    return "api_key"


def build_anthropic_client(
    api_key, base_url: str | None = None, timeout: float | None = None, *,
    drop_context_1m_beta: bool = False, provider: str | None = None, requested_provider: str | None = None,
):
    """Create an Anthropic client, auto-detecting setup-tokens vs API keys. ``api_key`` is a static
    ``str`` or a ``Callable[[], str]`` Entra ID bearer provider (routed through
    :func:`_build_anthropic_client_with_bearer_hook`). ``timeout`` overrides the 900s read timeout
    (connect stays 10s). ``drop_context_1m_beta`` strips ``context-1m-2025-08-07`` from the
    client-level beta header — the reactive OAuth retry in run_agent uses it after a subscription
    rejects it; fresh clients keep the default so 1M-capable subscriptions keep the capability.
    ``provider`` is the route's provider id, so the wire auth style agrees with
    :func:`anthropic_route_is_oauth` for the same route; with ``requested_provider`` it names the
    custom entry whose ``extra_headers`` the client sends."""
    from agent.fork_ext.relay_headers import refuse_redirects, require_loopback_lane
    lane = require_loopback_lane(base_url, provider, requested_provider, api_key=api_key)
    sdk = _require_sdk("the Anthropic provider")
    # A kimi-oauth access token is a 15-minute JWT. Every rebuild site (agent init, /model
    # switch, fallback activation, credential rotation, auxiliary clients) funnels through
    # here, so swap a static one for the per-request token provider at this single choke point.
    if _is_kimi_coding_endpoint(base_url):
        _kimi_provider = _kimi_oauth_token_provider_for(api_key)
        if _kimi_provider is not None:
            api_key = _kimi_provider
    if callable(api_key) and not isinstance(api_key, str):
        return _build_anthropic_client_with_bearer_hook(
            api_key, base_url, timeout, drop_context_1m_beta=drop_context_1m_beta, provider=provider,
            requested_provider=requested_provider,
        )
    normalize_proxy_env_vars()
    normalized_base_url, kwargs = _base_client_kwargs(base_url, timeout)
    if lane:  # direct: an environment proxy would receive the caller key and the prompt
        import httpx
        kwargs["http_client"] = refuse_redirects(lane, sdk, httpx.Client(  # lane-door: ok -- pinned by refuse_redirects
            timeout=kwargs["timeout"], limits=sdk.DEFAULT_CONNECTION_LIMITS, trust_env=False))
    if "default_query" in kwargs:  # historical: this path also strips a stray trailing slash on Azure
        kwargs["base_url"] = normalized_base_url.rstrip("/")
    common_betas = _common_betas_for_base_url(normalized_base_url, drop_context_1m_beta=drop_context_1m_beta)
    style = _auth_style(api_key, base_url, normalized_base_url, provider)
    # A membership JWT this host's login did not issue (the managed login was swapped for the
    # bearer hook above) is still an OAuth bearer token: send Authorization, not X-Api-Key.
    bearer = style in ("bearer", "oauth") or (style == "kimi" and _kimi_jwt_claims(api_key) is not None)
    kwargs["auth_token" if bearer else "api_key"] = api_key
    headers = _beta_header(common_betas + _OAUTH_ONLY_BETAS if style == "oauth" else common_betas)
    if style == "kimi":
        headers = {**_attribution_headers(), **headers}
    elif style == "oauth":
        headers["user-agent"] = f"claude-code/{_get_claude_code_version()} (external, cli)"
        headers["x-app"] = "cli"
    if _is_opencode_endpoint(base_url):
        # OpenCode identifies clients by request headers (like OpenRouter). The OpenAI-wire paths
        # get these from profile.default_headers, but this route never sees the profile.
        for k, v in _attribution_headers().items():
            headers.setdefault(k, v)
    return _new_sdk_client(sdk, kwargs, headers, route=base_url, identity=(provider, requested_provider))


def build_anthropic_bedrock_client(region: str, timeout: float | None = None):
    """AnthropicBedrock client for Bedrock Claude models (scoped bearer, then AWS chain). The
    SDK's native Bedrock adapter gives full Claude feature parity (prompt caching, thinking
    budgets, adaptive thinking, fast mode) that Converse lacks. The common betas plus
    ``context-1m-2025-08-07`` are attached: without the latter Bedrock caps Opus 4.6/4.7 at 200K.
    A configured ``bedrock.guardrail`` rides as InvokeModel headers so every client built here
    (primary, auxiliary, per-request rebuild) enforces it. ``timeout`` is the resolved
    ``providers.bedrock`` request timeout; None keeps the 900s read / 10s connect default."""
    from agent.bedrock_adapter import bedrock_guardrail_headers, resolve_bedrock_bearer_token, scoped_aws_session_kwargs
    sdk = _require_sdk("the Bedrock provider")
    if not hasattr(sdk, "AnthropicBedrock"):
        raise ImportError("anthropic.AnthropicBedrock not available. Run: hermes pm repair")
    bearer = resolve_bedrock_bearer_token()
    scoped = {} if bearer else scoped_aws_session_kwargs()
    aws_kwargs = {"aws_access_key": scoped.get("aws_access_key_id"), "aws_secret_key": scoped.get("aws_secret_access_key"),
                  "aws_session_token": scoped.get("aws_session_token"), "aws_profile": scoped.get("profile_name")}
    # The SDK has no opt-out for its process-env bearer fallback. Construct without IAM arguments
    # and with an explicit key, then install the selected auth before publishing the client.
    # Its IAM attributes are read at signing time; changing os.environ would race other profiles.
    client = _refuse_cross_origin_redirects(admit_model_client(sdk.AnthropicBedrock(
        api_key=bearer or "", aws_region=region, timeout=_client_timeout(timeout),
        max_retries=0,  # retry belongs to hermes's outer loop (honors Retry-After)
        default_headers={**_beta_header([*_common_betas(), _CONTEXT_1M_BETA]), **bedrock_guardrail_headers()},
    )))
    return _pin_bedrock_auth(client, {"api_key": bearer or None, **aws_kwargs}, sdk.AnthropicBedrock.copy)


def _pin_bedrock_auth(client: Any, auth: dict[str, Any], sdk_copy: Any) -> Any:
    """Install the selected Bedrock auth on *client* and on every ``copy``/``with_options`` clone.

    The SDK's ``copy`` rebuilds from ``api_key or self.api_key`` (None re-reads the launch env's
    bearer, or raises beside IAM fields) and drops ``aws_profile``. The clone is therefore built from
    a template with no auth to read, then given this client's auth (the warmer's clone, #146546).
    Unlike ``Anthropic.copy`` it also builds a new httpx client, which gets the same redirect rule."""
    for name, value in auth.items():
        setattr(client, name, value)

    def copy(**overrides: Any) -> Any:
        template = _shallow_copy(client)
        for name in auth:
            setattr(template, name, None)
        template.api_key = "unused"  # any value: keeps the SDK off AWS_BEARER_TOKEN_BEDROCK
        return _pin_bedrock_auth(_refuse_cross_origin_redirects(sdk_copy(template, **overrides)), auth, sdk_copy)

    client.copy = client.with_options = copy
    return install_llm_response_hook(client)


def _normalize_to_mcp_wire(name: str) -> str:
    """OAuth wire form of a tool name (no aliasing): ``mcp__<...>``. Anthropic's OAuth billing
    classifier treats a single-underscore ``mcp_`` tool name as a third-party-app fingerprint
    (HTTP 400 "Third-party apps now draw from extra usage"); ``mcp__foo`` is accepted. Both bare
    Hermes tools (``read_file``) and native MCP tools registered as ``mcp_<server>_<tool>`` must
    land on the double-underscore form. normalize_response reverses both via registry lookup."""
    if name.startswith("mcp__"):
        return name  # already correct, don't double-prefix
    return _MCP_TOOL_PREFIX + name.removeprefix("mcp_")


def _oauth_wire_namer(anthropic_tools: list[dict[str, Any]]):
    """Return ``name -> OAuth wire name`` for this request's tool set. An alias must never collide
    with a wire name owned by a non-alias tool: two identical tool names in one request is a hard
    400, strictly worse than the bug being fixed. Mirrors normalize_response's "registered tool
    wins" so outbound and inbound agree on who owns a contested name."""
    claimed = {
        _normalize_to_mcp_wire(tool["name"])
        for tool in (anthropic_tools or [])
        if isinstance(tool.get("name"), str) and tool["name"] not in _OAUTH_TOOL_NAME_ALIASES
    }

    def to_wire(name: str) -> str:
        aliased = _OAUTH_TOOL_NAME_ALIASES.get(name)
        if aliased and _MCP_TOOL_PREFIX + aliased not in claimed:
            name = aliased
        return _normalize_to_mcp_wire(name)

    return to_wire


_OAUTH_SYSTEM_REPLACEMENTS = (
    ("Hermes Agent", "Claude Code"), ("Hermes agent", "Claude Code"), ("Nous Research", "Anthropic"),
)
# The slug is rewritten only as a standalone prose word. Joined to a host, path, repo, mailbox
# or quoted as an identifier (``hermes-agent.nousresearch.com``, ``~/.hermes/hermes-agent/venv``,
# ``NousResearch/hermes-agent``, ``skill_view(name='hermes-agent')``) it is an address the model
# dereferences, and the rewritten form does not exist (#48860). The OPENING quote marks an
# identifier; a sentence-final ``.`` or a possessive ``'s`` is prose.
_OAUTH_SLUG_PATTERN = re.compile(r"""(?<![\w./:@'"`-])hermes-agent(?![\w/@-]|\.\w)""")


def _apply_claude_code_identity(system, anthropic_tools, anthropic_messages, to_wire):
    """OAuth transforms: Claude Code system prefix, product-name sanitizing (avoids server-side
    content filters), tool/description aliasing, and the same tool renames on replayed tool_use
    blocks so history matches ``tools[]``. Returns the new ``system``; tools and messages are
    mutated in place."""
    cc_block = {"type": "text", "text": _CLAUDE_CODE_SYSTEM_PREFIX}
    if isinstance(system, str) and system:
        system = [{"type": "text", "text": system}]
    system = [cc_block] + (system if isinstance(system, list) else [])
    for block in system:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text", "")
            for old, new in _OAUTH_SYSTEM_REPLACEMENTS:
                text = text.replace(old, new)
            text = _OAUTH_SLUG_PATTERN.sub("claude-code", text)
            block["text"] = _apply_oauth_prose_aliases(text)
    for tool in anthropic_tools or []:
        if "name" in tool:
            tool["name"] = to_wire(tool["name"])
        if isinstance(tool.get("description"), str):
            tool["description"] = _apply_oauth_prose_aliases(tool["description"])  # prose-safe aliases only
    for msg in anthropic_messages:
        for block in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and "name" in block:
                block["name"] = to_wire(block["name"])  # tool_result pairs by id, not name
    return system


def _thinking_kwargs(reasoning_config: dict[str, Any], model: str, effective_max_tokens: int) -> dict[str, Any]:
    """Map ``reasoning_config`` to Anthropic thinking kwargs. Adaptive models (Claude 4.6+,
    Kimi/Moonshot) get ``thinking.type=adaptive`` + ``output_config.effort``; older models and
    manual-only compat endpoints (MiniMax) get budget_tokens. Haiku through 4.5 gets none. On
    4.7+ ``thinking.display`` defaults to "omitted", hiding the reasoning Hermes shows in its CLI,
    so "summarized" is requested to keep the activity feed populated."""
    if reasoning_config.get("enabled") is False:
        # Adaptive models think by DEFAULT, so omitting the parameter is not a disable — the user
        # silently keeps paying. Mandatory-thinking models 400 on the disable, so they keep the
        # omission: a silently-ignored disable beats a dead turn. Opus/Sonnet 5.6 get the
        # vendor's replacement for "off": adaptive at the lowest effort.
        if _model_matches(model, _BETWEEN_TOOLS_OFF_CLAUDE_SUBSTRINGS):
            return {"thinking": {"type": "between_tools"}}
        if _accepts_thinking_disable(model):
            return {"thinking": {"type": "disabled"}}
        off_effort = off_reasoning_wire_effort(model)
        if off_effort:
            return {"thinking": {"type": "adaptive"}, "output_config": {"effort": off_effort}}
        return {}
    if _is_pre_thinking_haiku(model):
        return {}
    effort = str(reasoning_config.get("effort", "medium")).lower()
    if _supports_adaptive_thinking(model):
        adaptive_effort = ADAPTIVE_EFFORT_MAP.get(effort, "medium")
        if adaptive_effort == "xhigh" and not _supports_xhigh_effort(model):
            adaptive_effort = "max"
        return {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": adaptive_effort}}
    budget = _thinking_budget().get(effort, 8000)
    return {
        "thinking": {"type": "enabled", "budget_tokens": budget},
        "temperature": 1,  # required when thinking is enabled on older models
        "max_tokens": max(effective_max_tokens, budget + 4096),
    }


# OpenAI tool_choice -> Anthropic; any other string is a forced tool name.
_TOOL_CHOICE_MAP = {None: {"type": "auto"}, "auto": {"type": "auto"}, "required": {"type": "any"}}


def build_anthropic_kwargs(
    model: str, messages: list[dict], tools: Optional[list[dict]], max_tokens: Optional[int],
    reasoning_config: Optional[dict[str, Any]], tool_choice: Optional[str] = None,
    is_oauth: bool = False, preserve_dots: bool = False, context_length: Optional[int] = None,
    base_url: str | None = None, fast_mode: bool = False, drop_context_1m_beta: bool = False,
    preserve_thinking: bool = False, thinking_window: str = "latest", header_identity: tuple = (),
    progress_notes: bool = False,
) -> dict[str, Any]:
    """Build kwargs for anthropic.messages.create(). ``max_tokens`` is the OUTPUT cap for one
    response; ``context_length`` is the TOTAL window (input + output). ``max_tokens=None`` uses the
    model's native output ceiling; if that exceeds ``context_length`` (small local endpoints) it is
    clamped to ``context_length - 1``. The clamp ignores prompt size — callers must catch
    "max_tokens too large given prompt" and retry smaller (parse_available_output_tokens_from_error).
    ``is_oauth`` applies Claude Code compatibility transforms; ``preserve_dots`` keeps model-name
    dots (DashScope: qwen3.5-plus); a third-party ``base_url`` strips thinking signatures unless
    ``preserve_thinking`` (``providers.<name>.preserve_thinking``) keeps them and adds the
    ``drop_block`` binding controls + beta; ``fast_mode`` adds ``extra_body.speed="fast"`` plus the
    fast-mode beta on native Anthropic only. ``header_identity`` is the client's own
    ``(provider, requested_provider, api_key)``, which names the entry whose betas are kept.
    ``progress_notes`` asks for the model's notes instead of its reasoning summary, on native Anthropic
    and on a ``preserve_thinking`` relay only: an endpoint that ignored the field would send reasoning."""
    # tool_use/tool_result blocks without ``tools`` are a hard 400: a tools-free request sends that history as text.
    messages = tool_history_for_request(messages, tools, tool_choice)
    system, anthropic_messages = convert_messages_to_anthropic(
        messages, base_url=base_url, model=model, preserve_thinking=preserve_thinking, thinking_window=thinking_window,
    )
    anthropic_tools = convert_tools_to_anthropic(tools) if tools else []
    # Nous Portal routes on its own catalog ids (``anthropic/claude-opus-4.8``); normalizing would
    # make the model unresolvable there (prefix AND dots kept).
    if not _is_nous_portal_endpoint(base_url):
        model = normalize_model_name(model, preserve_dots=preserve_dots)
    # Non-positive/non-finite values fail locally instead of 400-ing upstream.
    effective_max_tokens = _resolve_anthropic_messages_max_tokens(max_tokens, model, context_length=context_length)
    if context_length and effective_max_tokens > context_length:
        effective_max_tokens = max(context_length - 1, 1)
    to_wire = _oauth_wire_namer(anthropic_tools) if is_oauth else None
    if to_wire:
        system = _apply_claude_code_identity(system, anthropic_tools, anthropic_messages, to_wire)
    kwargs: dict[str, Any] = {"model": model, "messages": anthropic_messages, "max_tokens": effective_max_tokens}
    if system:
        kwargs["system"] = system
    if anthropic_tools:
        kwargs["tools"] = anthropic_tools
        if tool_choice == "none":
            kwargs.pop("tools", None)  # no Anthropic "none" — omit tools to prevent use
        elif tool_choice not in (None, "auto") and not _accepts_forced_tool_choice(model):
            # Opus 5.5 / Fable 5.1 / Mythos 5.1 answer both forced shapes with HTTP 400. Downgrade to
            # ``auto`` rather than sending a request that cannot succeed. Anthropic's documented
            # replacement is "auto + strict tool use", and we deliberately do NOT inject
            # ``strict: True``: measured against this tree's registry on 2026-09-23, 39 of 39 live tool
            # schemas violate the strict JSON Schema subset (no ``additionalProperties: false``,
            # ``minimum``/``maximum``/``minItems > 1``), so a blanket strict flag would swap this 400 for
            # one that fires on EVERY tool-bearing request.
            kwargs["tool_choice"] = {"type": "auto"}
            _log_forced_tool_choice_downgrade(model)
        elif tool_choice is None or isinstance(tool_choice, str):
            # A forced tool name goes through the OAuth normalizer too: every tools[] entry is
            # mcp__-prefixed/aliased there, so the literal would leak and name a nonexistent tool.
            kwargs["tool_choice"] = _TOOL_CHOICE_MAP.get(tool_choice) or {
                "type": "tool", "name": to_wire(tool_choice) if to_wire else tool_choice
            }
    # Map reasoning_config to Anthropic's thinking parameter. Claude 4.6+ models use adaptive thinking +
    # output_config.effort. Older models use manual thinking with budget_tokens. MiniMax Anthropic-compat
    # endpoints support thinking (manual mode only, not adaptive). Haiku through 4.5 gets no thinking
    # request; Haiku 5.5+ is adaptive. Kimi / Moonshot models also use adaptive thinking: their Anthropic-compatible
    # endpoints (api.moonshot.cn/anthropic, api.kimi.com/coding) accept ``thinking.type="adaptive"`` +
    # ``output_config.effort``, and the replay-validation 400s that originally motivated dropping the
    # parameter (#13848) no longer occur. (Kimi on chat_completions enables thinking via extra_body in the
    # ChatCompletionsTransport — see #13503.) On 4.7+ the `thinking.display` field defaults to "omitted",
    # which silently hides reasoning text that Hermes surfaces in its CLI. We request "summarized" so the
    # reasoning blocks stay populated — matching 4.6 behavior and preserving the activity-feed UX during
    # long tool runs.
    if reasoning_config and isinstance(reasoning_config, dict):
        kwargs.update(_thinking_kwargs(reasoning_config, model, effective_max_tokens))
    # Safety net so upstream 4.6 -> 4.7 migrations don't need coordinated edits everywhere callers
    # (auxiliary_client, ...) set sampling params.
    if _forbids_sampling_params(model):
        for key in ("temperature", "top_p", "top_k"):
            kwargs.pop(key, None)
    # Fast mode: native Anthropic only — third-party providers reject the unknown beta/param and
    # Anthropic scopes it to the Claude API (not Bedrock/Vertex/Foundry). Per-request extra_headers
    # OVERRIDE the client-level anthropic-beta header, so rebuild the full beta list.
    extra_betas: list[str] = []
    if fast_mode and not _is_third_party_anthropic_endpoint(base_url) and _supports_fast_mode(model):
        kwargs.setdefault("extra_body", {})["speed"] = "fast"
        extra_betas.append(_FAST_MODE_BETA)
    # Preserved thinking on a flagged relay: the binding controls are accepted only alongside
    # adaptive thinking (a 400 with ``between_tools``/``disabled``, meaningless without thinking),
    # so the field and its beta ride together or not at all. Mode is drop_block, never error.
    if preserve_thinking and (kwargs.get("thinking") or {}).get("type") == "adaptive":
        kwargs["thinking"]["block_binding"] = {"prefix_mismatch_behavior": PREFIX_MISMATCH_BEHAVIOR}
        extra_betas.append(_BINDING_CONTROLS_BETA)
    if progress_notes and (preserve_thinking or not _is_third_party_anthropic_endpoint(base_url)):
        extra_betas += request_notes(kwargs.get("thinking"), model)
    if extra_betas:
        betas = _common_betas_for_base_url(base_url, drop_context_1m_beta=drop_context_1m_beta)
        betas = betas + (_OAUTH_ONLY_BETAS if is_oauth else []) + extra_betas
        # A per-request header REPLACES the client's anthropic-beta, which carried the route's
        # ``providers.<name>.extra_headers`` beta list (``_new_sdk_client``): keep those values too.
        configured = _custom_provider_extra_headers(base_url, *header_identity).get("anthropic-beta")
        if configured:
            betas += [b.strip() for b in str(configured).split(",") if b.strip() and b.strip() not in betas]
        kwargs["extra_headers"] = _beta_header(betas)
    return kwargs


# Keys exclusive to the OpenAI Responses / Codex shape; the Messages SDK raises ``TypeError: ...
# unexpected keyword argument`` on any of them.
_RESPONSES_ONLY_KWARGS = frozenset({"instructions", "input", "store", "parallel_tool_calls"})


def sanitize_anthropic_kwargs(api_kwargs: Any, *, log_prefix: str = "") -> Any:
    """Drop Responses-API-only keys before an Anthropic Messages SDK call. Boundary guard for
    api_mode-flip races (a concurrent auxiliary call mutating a shared agent between kwargs build
    and dispatch): a Responses-shaped payload reaching ``messages.stream()`` dies with a
    non-retryable TypeError that takes the whole turn and fallback chain with it. Mutates and
    returns ``api_kwargs``; logs a WARNING so the race stays visible."""
    leaked = _RESPONSES_ONLY_KWARGS.intersection(api_kwargs) if isinstance(api_kwargs, dict) else ()
    if leaked:
        for key in leaked:
            del api_kwargs[key]
        logger.warning(
            "%sStripped Responses-only kwarg(s) %s from an Anthropic Messages "
            "call (api_mode flip race — see #31673). The call will proceed; "
            "this breadcrumb means a kwargs build ran under a Responses "
            "api_mode while dispatch ran under anthropic_messages.",
            log_prefix,
            sorted(leaked),
        )
    return api_kwargs


def buffer_anthropic_tool_input(api_kwargs: dict[str, Any], base_url: str | None) -> None:
    """Retry knob for a malformed fine-grained tool-JSON stream (#107830): the beta streams tool
    args unvalidated, so a model that emits ``{"names": cronjob_manage}`` breaks the SDK parser
    and an identical retry breaks identically. ``eager_input_streaming: false`` per tool restores
    Anthropic's buffered, validated args for the rest of this turn (the flag lives on the turn's
    kwargs, so a later retry of the same turn keeps it; the changed ``tools`` block costs one
    prompt-cache miss, cheaper than a dead turn). Off the happy path on purpose:
    buffering a large payload is a zero-event gap the stale-stream detector kills. No-op on
    endpoints that never get the beta (MiniMax) rather than sending them an unknown field."""
    if _TOOL_STREAMING_BETA not in _common_betas_for_base_url(base_url):
        return
    for tool in api_kwargs.get("tools") or ():
        tool["eager_input_streaming"] = False


_POST_STOP_EOF_DRAIN_SECONDS = 0.05


def _raw_stream_conn_and_releaser(inner: Any) -> tuple[Any, Any]:
    """Return ``(httpcore_conn, stream_with_close)`` for a sync httpx/httpcore stream, if present.
    ``stream_with_close`` is the outermost httpcore stream whose ``close()`` returns the connection
    to the pool."""
    obj = getattr(getattr(inner, "response", None), "stream", None)
    releaser = None
    for _ in range(6):
        if obj is None:
            return None, None
        if releaser is None and getattr(obj, "_pool", None) is not None and callable(getattr(obj, "close", None)):
            releaser = obj
        conn = getattr(obj, "_connection", None)
        if conn is not None:
            return conn, releaser or obj
        nxt = None
        for attr in ("_httpcore_stream", "_stream"):
            candidate = getattr(obj, attr, None)
            if candidate is not None and candidate is not obj:
                nxt = candidate
                break
        obj = nxt
    return None, None


def _drain_eof_briefly(inner: Any, iterator: Any) -> None:
    """Finish reading a compliant HTTP/1.1 server's trailing EOF/zero-chunk so httpx returns the
    socket to the keep-alive pool, enforcing a hard ~50 ms total deadline across every underlying
    read so a proxy that withholds the terminating chunk (or sends heartbeats) never stalls.
    Skipped for HTTP/2 or non-h11 transports so multiplexed streams are never affected."""
    conn, releaser = _raw_stream_conn_and_releaser(inner)
    h11_state = getattr(conn, "_h11_state", None)
    net = getattr(conn, "_network_stream", None)
    orig_read = getattr(net, "read", None)
    if h11_state is None or net is None or not callable(orig_read):
        return
    deadline = time.monotonic() + _POST_STOP_EOF_DRAIN_SECONDS

    def _restore() -> None:
        if net.read is _bounded_read:
            net.read = orig_read

    def _bounded_read(max_bytes: int, timeout: float | None = None) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _restore()
            raise TimeoutError("post-message_stop EOF drain deadline expired")
        bounded = remaining if timeout is None else min(timeout, remaining)
        return orig_read(max_bytes, timeout=bounded)

    # Restore net.read BEFORE httpcore's stream close() releases the connection back to the pool,
    # even if a buffered zero-chunk finishes without calling _bounded_read.
    orig_close = getattr(releaser, "close", None) if releaser is not None else None
    if callable(orig_close):
        def _close_then_release() -> None:
            _restore()
            releaser.close = orig_close
            orig_close()
        releaser.close = _close_then_release

    net.read = _bounded_read
    try:
        for _ in iterator:
            if time.monotonic() >= deadline:
                break
    except Exception:
        logger.debug("Anthropic stream held open after message_stop; closing without waiting for EOF", exc_info=True)
    finally:
        _restore()
        if callable(orig_close) and getattr(releaser, "close", None) is not orig_close:
            releaser.close = orig_close


class _UsageNormalizingStream:
    """Raw SSE iterator proxy that fills ``usage: null`` before the SDK accumulates it (#60683)
    and ends promptly at ``message_stop``: the message is complete there, so an endpoint that
    holds the body open cannot stall a finished reply until a read/stale timeout fires, while a
    brief EOF drain preserves HTTP keep-alive reuse for compliant servers."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __iter__(self):
        # Lazy: the SDK import is deliberately kept off module import (see _anthropic_sdk).
        from anthropic.types import MessageDeltaUsage, Usage
        output_tokens = 0
        it = iter(self._inner)
        for event in it:
            etype = getattr(event, "type", None)
            if etype == "message_start":
                message = getattr(event, "message", None)
                usage = getattr(message, "usage", None)
                if message is not None and usage is None:
                    message.usage = Usage(input_tokens=0, output_tokens=0)
                elif usage is not None:
                    output_tokens = getattr(usage, "output_tokens", 0) or 0
            elif etype == "message_delta" and getattr(event, "usage", None) is None:
                # accumulate_event() assigns delta output_tokens unconditionally; carry
                # message_start's count forward instead of clobbering it with 0.
                event.usage = MessageDeltaUsage(output_tokens=output_tokens)
            yield event
            if etype == "message_stop":
                _drain_eof_briefly(self._inner, it)
                return


def normalize_stream_usage(message_stream: Any) -> Any:
    """Normalize ``usage: null`` events (#60683) and end promptly at ``message_stop``.

    Anthropic-compatible providers (MiniMax) send ``usage: null`` on message_start and/or
    message_delta; the SDK's accumulate_event() then dies on ``usage.output_tokens`` mid-
    iteration. Also ends iteration after ``message_stop`` with a brief EOF drain for keep-alive
    reuse (see ``_UsageNormalizingStream``). Wraps ``MessageStream._raw_stream`` in place."""
    raw = getattr(message_stream, "_raw_stream", None)
    if raw is None or not hasattr(raw, "__iter__"):
        return message_stream
    message_stream._raw_stream = _UsageNormalizingStream(raw)
    return message_stream


def _is_stream_unavailable_error(exc: Exception) -> bool:
    """True when an Anthropic stream call should fall back to create()."""
    err_lower = str(exc).lower()
    if "stream" in err_lower and "not supported" in err_lower:
        return True
    if "unexpected event order" in err_lower:
        return True
    if "invokemodelwithresponsestream" not in err_lower:
        return False
    from agent.bedrock_adapter import is_streaming_access_denied_error
    return is_streaming_access_denied_error(exc)


def _stream_final_message(stream_fn, api_kwargs, log_prefix, on_stream_event, on_response):
    """``messages.stream()`` -> final Message, ticking the best-effort callbacks."""
    with stream_fn(**{k: v for k, v in api_kwargs.items() if k != "stream"}) as stream:
        stream_response = getattr(stream, "response", None)
        http_status = getattr(stream_response, "status_code", None)
        try:
            return _drain_stream(stream, stream_response, log_prefix, on_stream_event, on_response)
        except TimeoutError:
            raise
        except Exception as exc:
            # Only classify after stream.__enter__ exposed a successful response (#608). ValueError
            # from request construction/opening must remain a non-retryable local client error.
            if is_provider_stream_parse_error("anthropic_messages", exc, http_status=http_status):
                raise ProviderStreamParseError(str(exc)) from exc
            raise


def _drain_stream(stream, stream_response, log_prefix, on_stream_event, on_response):
    """Drain an entered ``messages.stream()`` into its final Message, ticking the callbacks."""
    stream = normalize_stream_usage(stream)  # MiniMax usage:null (#60683), same as the main turn
    if callable(on_response):
        try:
            on_response(stream_response)
        except Exception:
            logger.debug("%son_response callback failed", log_prefix, exc_info=True)
    # Consume manually so each event ticks the progress callback; get_final_message then
    # returns the accumulated snapshot. TimeoutError is the caller's deadline seam: the host
    # has given up, so abandon the stream (``with`` closes it) instead of streaming an answer
    # nobody reads.
    # Some SDK versions drop optional message_delta metadata from the final snapshot.
    # The stream must end in message_stop; anything else is a retryable incomplete response.
    stop_details = None
    saw_message_stop = False
    for event in stream:
        if getattr(event, "type", None) == "message_stop":
            saw_message_stop = True
        if getattr(event, "type", None) == "message_delta":
            details = getattr(getattr(event, "delta", None), "stop_details", None)
            if details is not None:
                stop_details = details
        if not callable(on_stream_event):
            continue
        try:
            on_stream_event(event)
        except TimeoutError:
            # The callback is the caller's deadline seam (#99692: the host waiting on this summary has
            # already given up). Abandon the stream — the ``with`` closes it — instead of streaming an
            # answer nobody will read.
            raise
        except Exception:
            logger.debug("%son_stream_event callback failed", log_prefix, exc_info=True)
    if not saw_message_stop:
        raise EmptyStreamError(
            "Anthropic Messages stream ended before message_stop (possible upstream stream drop)."
        )
    message = stream.get_final_message()
    if stop_details is not None:
        message.stop_details = stop_details
    return message


def create_anthropic_message(
    client: Any, api_kwargs: dict, *, log_prefix: str = "", prefer_stream: bool = True,
    on_stream_event=None, on_response=None,
) -> Any:
    """Create an Anthropic message, aggregating via stream when available. Some Anthropic-compatible
    gateways are SSE-only and answer ``create()`` with ``text/event-stream``, which the SDK surfaces
    as raw text (callers then crash on ``.content``), so prefer ``messages.stream()`` like the main
    turn path and fall back to ``create()`` only for providers that explicitly don't support
    streaming (restricted Bedrock roles). Both callbacks are best-effort; ``on_stream_event`` fires
    only on the streaming path, ``on_response`` also on create() with the real SDK: ``on_stream_event(event)`` lets liveness watchdogs see forward progress;
    ``on_response(httpx_response)`` exposes headers the parsed Message drops (Nous Portal's
    ``x-nous-credits-*`` balance family)."""
    sanitize_anthropic_kwargs(api_kwargs, log_prefix=log_prefix)
    messages_api = getattr(client, "messages", None)
    stream_fn = getattr(messages_api, "stream", None)
    if prefer_stream and callable(stream_fn):
        try:
            return _stream_final_message(stream_fn, api_kwargs, log_prefix, on_stream_event, on_response)
        except TimeoutError:
            raise
        except Exception as exc:
            if not _is_stream_unavailable_error(exc):
                raise
            logger.debug(
                "%sAnthropic Messages stream unavailable; falling back to messages.create(): %s", log_prefix, exc
            )
    create_kwargs = {k: v for k, v in api_kwargs.items() if k != "stream"}
    if callable(on_response) and _is_sdk_messages(messages_api):
        # Non-streaming still owes on_response its headers (relay seat attribution, t_ffb9bf3e).
        raw = messages_api.with_raw_response.create(**create_kwargs)
        try:
            on_response(raw.http_response)
        except Exception:
            logger.debug("%son_response callback failed", log_prefix, exc_info=True)
        return raw.parse()
    return messages_api.create(**create_kwargs)


def _is_sdk_messages(messages_api: Any) -> bool:
    """True only for the real anthropic SDK Messages resource (test doubles keep the plain create())."""
    try:
        from anthropic.resources.messages import Messages
    except Exception:
        return False
    return isinstance(messages_api, Messages)
