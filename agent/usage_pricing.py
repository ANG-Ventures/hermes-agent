from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone, UTC
from decimal import Decimal
from typing import Any, Dict, Literal, Optional

from agent.lane_facts import lane_of
from agent.model_metadata import fetch_endpoint_model_metadata, fetch_model_metadata, strip_codex_context_variant_suffix
from agent.proxy_bypass import is_loopback_host
from agent.reasoning_effort import GPT62_MODEL_IDS
from utils import base_url_host_matches, base_url_hostname, base_url_origin

logger = logging.getLogger(__name__)

_ZERO = Decimal(0)
_ONE_MILLION = Decimal(1000000)


def positive_finite_usd(value: Any) -> Optional[float]:
    """Return a finite positive USD float, else None (rejects NaN/Inf/negative/non-numeric)."""
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0.0 else None


_NOUS_DEFAULT_BASE_URL = "https://inference-api.nousresearch.com/v1"
# Pay-per-token first-party APIs whose models.dev rate card is the vendor's own
# list price, keyed by billing-route provider -> API domain. A model missing from
# the snapshot below is priced from models.dev only on HTTPS:443 to that domain
# (or with no base URL, i.e. the provider default): a proxy, relay or custom
# endpoint serving the same model id may bill differently, and subscription
# routes (openai-codex, xai-oauth) keep their own policy.
_MODELS_DEV_DIRECT_HOSTS = {
    "openai": "openai.com", "xai": "x.ai", "anthropic": "anthropic.com", "google": "googleapis.com",
    "deepseek": "deepseek.com", "xiaomi": "xiaomimimo.com",
}

# Below $0.01, render at 4 dp so cheap-model costs never display as $0.00.
# Sub-cent cost threshold: below $0.01, render at 4 decimal places so the display is non-zero (e.g. $0.0046
# instead of $0.00). See #79220.
_SUBCENT_THRESHOLD = Decimal("0.01")

# Attached to every CostResult with status="included" so consumers can
# distinguish "free because subscription" from "free because $0 pricing".
_INCLUDED_NOTE = "subscription-included; no provider invoice for usage"


def format_cost_label(amount: Decimal) -> str:
    """Cost display label: zero → "$0.00"; sub-cent → "~$0.0046" (4 dp, or
    "~$<0.0001" when it rounds to 0.0000 so the label never reads as zero);
    else "~$1.23". Shared by per-response labels and insights cost buckets.

    This fixes #79220 where sub-cent per-turn costs on cheap models (DeepSeek, etc.) rendered as "$0.00"
    despite amount_usd carrying full Decimal precision.
    """
    if amount == _ZERO:
        return "$0.00"
    if amount < _SUBCENT_THRESHOLD:
        label = f"~${amount:.4f}"
        # Compare the rendered label: a naive `< 0.00005` threshold misses
        # the exact boundary under ROUND_HALF_EVEN.
        # A positive amount that rounds to 0.0000 at 4 dp would render "~$0.0000" — a zero-looking label,
        # the exact #79220 dishonesty.
        return label if label != "~$0.0000" else "~$<0.0001"
    return f"~${amount:.2f}"

CostStatus = Literal["actual", "estimated", "included", "unknown"]
CostSource = Literal[
    "provider_cost_api", "provider_generation_api", "provider_models_api", "official_docs_snapshot",
    "user_override", "custom_contract", "none",
]


# Local subscription proxies / bridges / pools that front the Anthropic API.
# Their marginal cash cost is $0 (flat Claude subscription / tailnet failover /
# local relay), but we price them at official Anthropic API rates for fleet cost
# *visibility* and label the result "estimated". Provider names match the
# `provider:` keys used in ~/.hermes/config.yaml + plugins/model-providers/*
# across the fleet.
#
# Which lanes these are is the lane record's `billing` (agent/lane_facts.py): a new
# pool or pin needs no entry here. The names and the pattern below answer only for a
# name the record does not know: a retired spelling on an old row that is priced
# again, or any lane while there is no lane table. So a rename never drops a price.
# Use the predicate, not bare `in` membership, at every call site.
#
# 2026-07-08 rename: the api-proxy pool `claude-pool`/`claude-app` → `claude-apr`
# and its failover lanes `claude-api-proxy-fN` → `claude-apx-N`; the bridge pool
# → `claude-bpr` and `claude-bridge-fN` → `claude-bpx-N`. The old names are gone
# fleet-wide (no config/session/cron references) so they are dropped here.
NOTIONAL_ANTHROPIC_PROVIDERS = frozenset({
    "claude-api-proxy",
    "claude-bridge",
    "claude-apr",
    "claude-alr",  # the apr relay under its a-local name (t_4c1a9bee)
    "claude-alrs", "claude-alrf", "claude-dalrs", "claude-dalrf",  # its harness faces (t_ee99d1cd)
    "claude-bpr",
})

# claude-apx-1, claude-bpx-2, … -<any integer>. Anchored + integer-only so it
# matches ONLY the disciplined failover naming and never an unrelated
# "claude-bridge-frobnicate". The pools themselves (claude-apr / claude-bpr) have
# no numbered family (failover happens inside the relay), so they stay exact base
# members above.
_NOTIONAL_ANTHROPIC_FN_RE = re.compile(r"^claude-(?:apx|bpx)-\d+$")


def is_notional_anthropic_provider(provider_name: Optional[str]) -> bool:
    """True if a provider key should be priced at notional Anthropic rates.

    A lane billed by a subscription seat is; an ``api`` lane (claude-elr) pays per
    token and is not. A name that is no lane is matched against the retired names
    above. Unknown is False: priced per token.
    """
    p = (provider_name or "").strip().lower()
    if not p:
        return False
    facts = lane_of(p)
    if facts is not None:
        return facts.billing == "subscription"
    return p in NOTIONAL_ANTHROPIC_PROVIDERS or bool(
        _NOTIONAL_ANTHROPIC_FN_RE.match(p)
    )


# Notional pricing for the xAI Grok OAuth provider (xai-oauth). Marginal cash
# cost is $0 (covered by a flat SuperGrok / X Premium+ subscription), but for
# fleet cost *visibility* we price its turns at xAI's official API rates and
# label the result "estimated" — mirroring the notional-Anthropic relays above.
# xAI is SINGLE-vendor (the OAuth provider fronts only Grok models), so a turn
# routes to a fixed "xai" vendor. The
# metered direct-API provider ("xai", api.x.ai key) prices from the SAME snapshot
# entries below — it just bills real dollars instead of notional ones, so it is
# routed to the "xai" vendor there too (see resolve_billing_route()).
NOTIONAL_XAI_PROVIDERS = frozenset({
    "xai-oauth",
})


def is_notional_xai_provider(provider_name: Optional[str]) -> bool:
    """True if a provider key is the subscription-fronting xAI Grok OAuth relay.

    The xai-oauth provider fronts Grok models on a flat SuperGrok / X Premium+
    subscription (marginal cash $0); we price its turns at xAI's official API
    rates for cost visibility and label them "estimated". Single-vendor: every
    model behind it is an xAI Grok model, so it routes to the fixed "xai" vendor.
    """
    p = (provider_name or "").strip().lower()
    return bool(p) and p in NOTIONAL_XAI_PROVIDERS


# A delegated subagent dispatched at an explicit ``delegation.base_url`` records
# its provider as ``custom:<name>`` when the endpoint is a registered entry (see
# ``_resolve_delegation_credentials``), and ``<name>`` is the backend it fronts.
# Unresolved, a ``custom:claude-apr`` turn was unpriced (Week-30 audit: 14 Opus
# turns, $166.70 notional). The predicates decide, so a new lane needs no entry here.
def _resolve_notional_custom_lane(provider_name: str, base_url: Optional[str] = None) -> Optional[str]:
    """Return the bare backend name for a notional ``custom:<name>`` lane.

    ``None`` when the provider is not a custom lane, when ``<name>`` is no known
    notional backend, or when ``base_url`` is neither on this machine (a bridge we
    run) nor the lane's own vendor: that endpoint bills its own tariff. No URL
    recorded proves nothing against the name.
    """
    lane = provider_name.split(":", 1)[1].strip().lower() if provider_name.startswith("custom:") else ""
    domains: tuple[str, ...] = ()  # a proxy lane (cpa) has no vendor of its own
    if is_notional_anthropic_provider(lane):
        domains = ("anthropic.com",)
    elif is_notional_xai_provider(lane):
        domains = ("x.ai",)
    elif lane in NOTIONAL_OPENROUTER_PROVIDERS:
        domains = ("chatgpt.com", "openai.com")
    elif lane in NOTIONAL_MOONSHOT_PROVIDERS:
        domains = ("kimi.com", "moonshot.ai", "moonshot.cn")
    elif lane not in NOTIONAL_PROXY_PROVIDERS:
        return None
    if not base_url or is_loopback_host(base_url_hostname(base_url)):
        return lane
    return lane if any(base_url_host_matches(base_url, domain) for domain in domains) else None


def lane_name_on_foreign_host(name: str, base_url: Optional[str]) -> bool:
    """A custom entry's key (bare or ``custom:<key>``) that is a notional lane's name, on a host that is not the lane's."""
    lane = f"custom:{name.strip().lower().removeprefix('custom:')}"
    return bool(_resolve_notional_custom_lane(lane)) and not _resolve_notional_custom_lane(lane, base_url)


# Notional pricing for ChatGPT-subscription Codex providers (openai-codex).
# Marginal cash cost is $0 (covered by a flat ChatGPT subscription), but for
# fleet cost *visibility* we price these at OpenRouter's live catalog rates for
# the underlying OpenAI model and label the result "estimated". Unlike the
# Anthropic proxies (which fall back to a static docs snapshot), OpenAI models
# are priced from the configured external pricing catalog (models.dev by
# default, OpenRouter as fallback) — the same dynamic source that powers
# `provider: openrouter` routes fleet-wide. See resolve_billing_route() and
# _external_pricing_entry().
NOTIONAL_OPENROUTER_PROVIDERS = frozenset({
    "openai-codex",
})


# Notional pricing for the Kimi Code membership lanes: the native device-flow
# provider (kimi-oauth) and the CLIProxyAPI plugin lane (kimi-code). Marginal
# cash cost is $0 (flat Kimi membership); for cost visibility their K3 turns
# are priced at the OpenRouter ``moonshotai/kimi-k3`` snapshot below and carry
# status "estimated". Membership model ids (k3, k3-256k) and the harness id
# (kimi-k3) all normalize to that one vendor model. The K2.x ids the cpa
# proxy serves have their own rows next to K3 (t_a9b4f1ad). kimi-for-coding*
# (a different model family, not served by cpa) stays unpriced.
# Vendor membership is decided by the shared _infer_vendor_from_model(), never
# by the provider name alone. kimi-code is now an alias of the multi-vendor
# ``cpa`` proxy lane and stays here only for rows recorded before the rename;
# ``cpa`` itself dispatches per served model via the same function (t_d59c7936).
NOTIONAL_MOONSHOT_PROVIDERS = frozenset({
    "kimi-oauth",
    "kimi-code",
})

_KIMI_K3_MODEL_IDS = frozenset({"k3", "k3-256k", "kimi-k3", "kimi-k3-256k"})


def _normalize_kimi_membership_model(model: str) -> str:
    bare = (model or "").split("/")[-1].strip().lower()
    return "kimi-k3" if bare in _KIMI_K3_MODEL_IDS else bare


# Multi-vendor subscription proxy lanes (t_d59c7936). The ``cpa`` provider plugin
# fronts the local CLIProxyAPI, which serves Kimi, Codex and Grok subscriptions
# behind one key; ``kimi-code``, ``kimi-cpa`` and ``cliproxyapi`` are its aliases.
# The provider name says nothing about the vendor, so pricing and the blackbox
# vendor label both dispatch on the SERVED model id via _infer_vendor_from_model.
NOTIONAL_PROXY_PROVIDERS = frozenset({
    "cpa",
    "kimi-code",
    "kimi-cpa",
    "cliproxyapi",
})

# Served-model vendor -> the single-vendor notional lane that prices it. A proxy
# turn is priced exactly as that lane would price it (status "estimated").
_PROXY_VENDOR_PRICING_LANE = {
    "moonshotai": "kimi-oauth",
    "openai": "openai-codex",
    "xai": "xai-oauth",
    # Gemini via the Antigravity (Google AI Ultra OAuth) lane: priced at the
    # Google snapshot rows, the same numbers the gemini-bridge ids get
    # (t_673e956a). Antigravity's renamed ids go through _ANTIGRAVITY_GEMINI_ALIASES.
    "google": "google",
    # Claude via cpa's ``claude`` openai-compatibility entry, which forwards to the
    # bpr relay on :18811 (cpa holds no Claude auth of its own): priced as bpr is.
    "anthropic": "claude-bpr",
}

# Vendor key (_infer_vendor_from_model) -> (display vendor, upstream provider a
# proxy lane reached for it). Only the display half is used for direct lanes.
VENDOR_ATTRIBUTION: dict[str, tuple[str, str]] = {
    "moonshotai": ("Kimi (Moonshot)", "kimi"),
    "openai": ("OpenAI", "openai-codex"),
    "xai": ("xAI", "xai"),
    "anthropic": ("Anthropic", "anthropic"),
    "google": ("Google", "google"),
}
UNKNOWN_VENDOR = "vendor-unknown"


def proxy_lane(provider: Optional[str]) -> Optional[str]:
    """``"cpa"`` when ``provider`` (bare or ``custom:<name>``) is a proxy lane."""
    p = (provider or "").strip().lower()
    if p.startswith("custom:"):
        p = p.split(":", 1)[1].strip()
    return "cpa" if p in NOTIONAL_PROXY_PROVIDERS else None


def attribute_route(provider: Optional[str], model: Optional[str]) -> dict[str, str]:
    """``{vendor, vendor_label, served_provider}`` for one recorded route.

    ``vendor`` is the vendor API key from the served model id (``moonshotai``,
    ``openai``, ...) or ``vendor-unknown``; never ``other``. ``served_provider``
    is the upstream a proxy lane reached (``kimi`` for a cpa/kimi-k3 turn) and
    the recorded provider for every other lane.
    """
    bare_model = (model or "").strip().split("/")[-1]
    vendor = _infer_vendor_from_model(bare_model) or UNKNOWN_VENDOR
    label, upstream = VENDOR_ATTRIBUTION.get(vendor, (UNKNOWN_VENDOR, UNKNOWN_VENDOR))
    recorded = (provider or "").strip().lower()
    served = upstream if proxy_lane(recorded) else (recorded or "unknown")
    return {"vendor": vendor, "vendor_label": label, "served_provider": served}


@dataclass(frozen=True)
class CanonicalUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    request_count: int = 1
    raw_usage: Optional[dict[str, Any]] = None
    # UNKNOWN != 0. Some providers report an explicit "I could not measure the
    # output of this turn" (a null count plus a discriminator flag) rather than
    # a number — e.g. the claude-bpx bridge's parallel-batch path, which emits
    # ``completion_tokens: null`` + ``output_tokens_unavailable: true`` on ~40%
    # of parallel-batch turns. ``output_tokens`` stays an int so every arithmetic
    # consumer keeps working, but this flag is the discriminator every PRICING,
    # PERSISTENCE and DISPLAY site must branch on so an unmeasured turn is never
    # recorded or rendered as a measured zero.
    output_tokens_unknown: bool = False
    input_tokens_unknown: bool = False
    cache_read_tokens_unknown: bool = False
    cache_write_tokens_unknown: bool = False
    usage_unknown: bool = False

    @classmethod
    def fully_unknown(cls) -> CanonicalUsage:
        """Usage for a call the provider measured in NO bucket.

        Every discriminator is set, not just the aggregate ``usage_unknown``.
        Consumers read these flags narrowly — ``output_tokens_unknown`` alone
        gates the output line on the thin ``/usage`` card and the ``out=``
        API log, ``prompt_tokens_unknown`` ORs only the three input flags — so
        an aggregate-only UNKNOWN still lets a narrow reader present this
        object's placeholder 0 as a measurement.
        """
        return cls(
            input_tokens_unknown=True,
            output_tokens_unknown=True,
            cache_read_tokens_unknown=True,
            cache_write_tokens_unknown=True,
            usage_unknown=True,
        )
    # Granted cache tier per written token, when the response names it: Anthropic (and Kimi's
    # Messages wire) ``cache_creation.ephemeral_5m/1h_input_tokens``, OpenAI Responses
    # ``cache_write_tokens_details.ttl_30m/12h_tokens``. ``(("1h", 4096),)``; empty = not reported.
    cache_write_by_ttl: tuple[tuple[str, int], ...] = ()

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens

    @property
    def total_tokens_unknown(self) -> bool:
        """A total missing any term is not a measurement."""
        return any(getattr(self, key) for key in USAGE_UNKNOWN_FIELDS)

    @property
    def has_tokens(self) -> bool:
        return self.total_tokens > 0 or self.reasoning_tokens > 0

    def __add__(self, other: CanonicalUsage) -> CanonicalUsage:
        """Sum two usage buckets. ``raw_usage`` and ``cache_write_by_ttl`` (single-response
        detail) are dropped; ``request_count`` adds so callers see how many API calls a
        combined figure covers.

        Unknown is ABSORBING: a sum that is missing one side's output term is
        itself unmeasured, and saying so is the whole point of the flag.
        """
        if not isinstance(other, CanonicalUsage):
            return NotImplemented
        merged = {}
        for f in fields(CanonicalUsage):
            if f.name in _PER_RESPONSE_FIELDS:
                continue
            mine, theirs = getattr(self, f.name), getattr(other, f.name)
            merged[f.name] = (mine or theirs) if isinstance(mine, bool) else mine + theirs
        return CanonicalUsage(**merged)


_PER_RESPONSE_FIELDS = frozenset({"raw_usage", "cache_write_by_ttl"})


@dataclass(frozen=True)
class BillingRoute:
    provider: str
    model: str
    base_url: str = ""
    billing_mode: str = "unknown"


@dataclass(frozen=True)
class PricingEntry:
    input_cost_per_million: Optional[Decimal] = None
    output_cost_per_million: Optional[Decimal] = None
    cache_read_cost_per_million: Optional[Decimal] = None
    cache_write_cost_per_million: Optional[Decimal] = None
    #: A catalog's own 1-hour write rate (``input_cache_write_1h``); see ``_cache_write_buckets``.
    cache_write_1h_cost_per_million: Optional[Decimal] = None
    request_cost: Optional[Decimal] = None
    source: CostSource = "none"
    source_url: Optional[str] = None
    pricing_version: Optional[str] = None
    fetched_at: Optional[datetime] = None
    # Context-tiered pricing (e.g. Gemini Pro above 200k prompt tokens): when
    # ``usage.prompt_tokens`` exceeds ``tier_threshold_tokens`` the ``*_above``
    # rates replace the base rates for the WHOLE request (Google's semantics,
    # not marginal brackets). A None ``*_above`` falls back to its base rate.
    tier_threshold_tokens: Optional[int] = None
    input_cost_per_million_above: Optional[Decimal] = None
    output_cost_per_million_above: Optional[Decimal] = None
    cache_read_cost_per_million_above: Optional[Decimal] = None
    cache_write_cost_per_million_above: Optional[Decimal] = None
    # Announced rate change. When a vendor publishes the rates a model will
    # switch to on a known date, the row carries both: from ``superseded_at``
    # (tz-aware, inclusive) ``get_pricing_entry`` returns ``superseded_by``
    # instead of this entry. See ``_effective_pricing_entry``.
    superseded_at: Optional[datetime] = None
    superseded_by: Optional[PricingEntry] = None


@dataclass(frozen=True)
class CostResult:
    amount_usd: Optional[Decimal]
    status: CostStatus
    source: CostSource
    label: str
    fetched_at: Optional[datetime] = None
    pricing_version: Optional[str] = None
    notes: tuple[str, ...] = ()
    # Per-class cost breakdown (SPEC-C). The engine already computes each class
    # term below; these expose the parts so consumers (blackbox telemetry →
    # tokens.ace) can show WHY a turn cost what it did without a second pricing
    # system. They sum to ``amount_usd`` for a priced turn; all None when the
    # turn is unknown/unpriceable. ``cost_input_usd`` is the fresh-input class
    # (a.k.a. "uncached"). Cache-write-at-input-rate (OpenAI family, no separate
    # cache-write fee) is attributed to ``cost_cache_write_usd`` — it is the
    # real cost of those cache-write tokens.
    cost_input_usd: Optional[Decimal] = None
    cost_output_usd: Optional[Decimal] = None
    cost_cache_read_usd: Optional[Decimal] = None
    cost_cache_write_usd: Optional[Decimal] = None


_UTC_NOW = lambda: datetime.now(UTC)
_INCLUDED_ENTRY = PricingEntry(
    input_cost_per_million=_ZERO, output_cost_per_million=_ZERO, cache_read_cost_per_million=_ZERO,
    cache_write_cost_per_million=_ZERO, source="none", pricing_version="included-route",
)


def _snap(
    inp: str, out: str, cache_read: Optional[str] = None, cache_write: Optional[str] = None, *,
    version: str, url: Optional[str] = None, **tiers: Any,
) -> PricingEntry:
    """Build an official-docs snapshot entry from per-million USD rate strings."""
    return PricingEntry(
        input_cost_per_million=Decimal(inp), output_cost_per_million=Decimal(out),
        cache_read_cost_per_million=Decimal(cache_read) if cache_read is not None else None,
        cache_write_cost_per_million=Decimal(cache_write) if cache_write is not None else None,
        source="official_docs_snapshot", source_url=url, pricing_version=version, **tiers,
    )


# Official docs snapshot entries. Models whose published pricing and cache
# semantics are stable enough to encode exactly.
_OFFICIAL_DOCS_PRICING: dict[tuple[str, str], PricingEntry] = {
    # ── Moonshot Kimi K3 ─────────────────────────────────────────────────
    # OpenRouter catalog snapshot for moonshotai/kimi-k3 (2026-09-27: $3/M in,
    # $15/M out, $0.30/M cache read; no cache-write rate → priced at input).
    # Reached by the notional Kimi membership lanes (kimi-oauth, kimi-code).
    (
        "moonshotai",
        "kimi-k3",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/moonshotai/kimi-k3",
        pricing_version="openrouter-kimi-k3-2026-09-27",
    ),
    # ── Moonshot Kimi K3.1 Pro (2026-10-23) ──────────────────────────────
    # OpenRouter moonshotai/kimi-k3.1-pro models API 2026-10-28: $2/M in,
    # $10/M out, $0.20/M cache read (K3's $3/$15 cut by a third). Served on the
    # Kimi membership via cpa (notional, status "estimated").
    (
        "moonshotai",
        "kimi-k3.1-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/moonshotai/kimi-k3.1-pro",
        pricing_version="openrouter-kimi-k3.1-pro-2026-10-28",
    ),
    # Highspeed: Moonshot API list $4/M in, $20/M out (2x Pro; not on
    # OpenRouter 2026-10-28). Cache read not published for this id: 10% of
    # input, the ratio every K3/K3.1 row carries.
    (
        "moonshotai",
        "kimi-k3.1-pro-highspeed",
    ): PricingEntry(
        input_cost_per_million=Decimal("4.00"),
        output_cost_per_million=Decimal("20.00"),
        cache_read_cost_per_million=Decimal("0.40"),
        source="official_docs_snapshot",
        source_url="https://platform.kimi.ai/",
        pricing_version="moonshot-kimi-k3.1-pro-highspeed-2026-10-28",
    ),
    # ── Refuseless (api.refuseless.com, metered) ─────────────────────────
    # Vendor pricing page + /v1/models, read by the operator 2026-12-15
    # (t_93bc04af): $1.40/M in, $0.14/M cached in, $2.80/M out. No cache-write
    # rate published. Keyed on the provider "refuseless"; resolve_billing_route
    # attributes a turn to it by provider name or base-URL host only.
    ("refuseless", "kimi-k3.1-pro-abliterated"): _snap(
        "1.40", "2.80", "0.14", version="refuseless-kimi-k3.1-pro-abliterated-2026-12-15",
        url="https://api.refuseless.com/v1/models",
    ),
    # ── Moonshot Kimi K2.x (membership ids the cpa proxy serves) ──────────
    # Notional list prices so these turns read "estimated", not "unknown"
    # (t_a9b4f1ad). Membership cash cost stays $0. Source: models.dev
    # 2026-09-28, first-party ``moonshotai`` row first, else the moonshot row
    # a gateway republishes, else OpenRouter ``moonshotai/*``. USD per 1M
    # tokens; cache write priced at input (none published). Ids with no public
    # price alias onto a sibling row below the dict.
    # models.dev openrouter moonshotai/kimi-k2 2026-09-28 (no cache price: cache read = input)
    ("moonshotai", "kimi-k2"): PricingEntry(
        input_cost_per_million=Decimal("0.57"),
        output_cost_per_million=Decimal("2.30"),
        cache_read_cost_per_million=Decimal("0.57"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # models.dev openrouter moonshotai/kimi-k2-thinking 2026-09-28
    ("moonshotai", "kimi-k2-thinking"): PricingEntry(
        input_cost_per_million=Decimal("0.60"),
        output_cost_per_million=Decimal("2.50"),
        cache_read_cost_per_million=Decimal("0.15"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # models.dev llmgateway-providers moonshot/kimi-k2.5 2026-09-28
    ("moonshotai", "kimi-k2.5"): PricingEntry(
        input_cost_per_million=Decimal("0.60"),
        output_cost_per_million=Decimal("3.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # models.dev moonshotai 2026-09-28
    ("moonshotai", "kimi-k2.6"): PricingEntry(
        input_cost_per_million=Decimal("0.95"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.16"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # models.dev moonshotai 2026-09-28
    ("moonshotai", "kimi-k2.7-code"): PricingEntry(
        input_cost_per_million=Decimal("0.95"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.19"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # models.dev moonshotai 2026-09-28
    ("moonshotai", "kimi-k2.7-code-highspeed"): PricingEntry(
        input_cost_per_million=Decimal("1.90"),
        output_cost_per_million=Decimal("8.00"),
        cache_read_cost_per_million=Decimal("0.38"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # ── xAI Grok ─────────────────────────────────────────────────────────
    # Priced from OpenRouter's live catalog snapshot (per-1M in/out; cache
    # read = input_cache_read; xAI publishes no cache-write rate → None).
    # Keyed on the "xai" vendor: both the notional SuperGrok/Premium+ OAuth
    # relay (xai-oauth, is_notional_xai_provider → status "estimated", $0
    # real cash) AND the metered direct api.x.ai key (provider "xai") route
    # here. Source: https://openrouter.ai/x-ai
    (
        "xai",
        "grok-build-0.1",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.00"),
        output_cost_per_million=Decimal("2.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/x-ai/grok-build-0.1",
        pricing_version="xai-pricing-2026-07",
    ),
    (
        "xai",
        "grok-4.7",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("6.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        source="official_docs_snapshot",
        source_url="https://docs.x.ai/developers/pricing",
        pricing_version="xai-pricing-2026-09",
    ),
    (
        "xai",
        "grok-4.6",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("6.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/x-ai/grok-4.6",
        pricing_version="xai-pricing-2026-08",
    ),
    (
        "xai",
        "grok-4.5",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("6.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/x-ai/grok-4.5",
        pricing_version="xai-pricing-2026-07",
    ),
    (
        "xai",
        "grok-4.3",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.25"),
        output_cost_per_million=Decimal("2.50"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/x-ai/grok-4.3",
        pricing_version="xai-pricing-2026-07",
    ),
    (
        "xai",
        "grok-4.20",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.25"),
        output_cost_per_million=Decimal("2.50"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/x-ai/grok-4.20",
        pricing_version="xai-pricing-2026-07",
    ),
    (
        "xai",
        "grok-4.20-multi-agent",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.25"),
        output_cost_per_million=Decimal("2.50"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/x-ai/grok-4.20-multi-agent",
        pricing_version="xai-pricing-2026-07",
    ),
    # models.dev poe/helicone xai/grok-3-mini 2026-09-28 (no first-party xai row)
    ("xai", "grok-3-mini"): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("0.50"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="modelsdev-2026-09-28",
    ),
    # grok-3-mini-fast: absent from models.dev/OpenRouter 2026-09-28; xAI's
    # published launch rate (grok-3-mini-fast-beta) is $0.60/$4.00, NOT the
    # grok-3-mini rate. No cache-read rate published: cache read = input.
    ("xai", "grok-3-mini-fast"): PricingEntry(
        input_cost_per_million=Decimal("0.60"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.60"),
        source="official_docs_snapshot",
        source_url="https://docs.x.ai/docs/models",
        pricing_version="xai-grok-3-mini-fast-launch-2025",
    ),
    # ── OpenAI GPT-5.6 series (Sol/Terra/Luna) ───────────────────────────
    # Repriced (read 2026-10-08 from the per-model docs pages and models.dev):
    # Sol $4/$20 (promotional, "at least through November 21, 2026"; $5/$30 from
    # 2026-12-01, below), Terra
    # $2/$12, Luna $0.20/$1.20 per 1M in/out. Cache read 0.1x input, cache
    # write 1.25x input. "Prompts with >272K input tokens are priced at 2x
    # input and 1.5x output for the full request."
    # Note: "Sol Fast mode" ($12.5/$75, up to 750 tok/s via Cerebras) is a
    # separate serving tier, not covered by these entries. The "-pro"
    # variants (high-effort modes, GA alongside base tiers) bill at the
    # SAME per-token rates and are aliased onto these entries below the
    # dict (they cost more per task by consuming more tokens, not by a
    # higher rate — verified against OpenRouter's live pricing 2026-07-09).
    # Source: https://openai.com/index/previewing-gpt-5-6-sol/
    # Sol's promo ended: the model page archived 2026-11-29 says "promotional pricing is
    # available until November 30, 2026"; the live page (read 2026-12-21) lists $5 / $0.50
    # cached / $6.25 cache write / $30, same 272K 2x/1.5x tier (t_e820dfb3).
    (
        "openai",
        "gpt-5.6-sol",
    ): PricingEntry(
        input_cost_per_million=Decimal("4.00"),
        output_cost_per_million=Decimal("20.00"),
        cache_read_cost_per_million=Decimal("0.40"),
        cache_write_cost_per_million=Decimal("5.00"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5.6-sol",
        pricing_version="openai-gpt-5.6-2026-10",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("8.00"),
        output_cost_per_million_above=Decimal("30.00"),
        cache_read_cost_per_million_above=Decimal("0.80"),
        cache_write_cost_per_million_above=Decimal("10.00"),
        superseded_at=datetime(2026, 12, 1, 8, tzinfo=UTC),  # 2026-12-01 00:00 PST
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("5.00"),
            output_cost_per_million=Decimal("30.00"),
            cache_read_cost_per_million=Decimal("0.50"),
            cache_write_cost_per_million=Decimal("6.25"),
            source="official_docs_snapshot",
            source_url="https://developers.openai.com/api/docs/models/gpt-5.6-sol",
            pricing_version="openai-gpt-5.6-sol-2026-12-01",
            tier_threshold_tokens=272_000,
            input_cost_per_million_above=Decimal("10.00"),
            output_cost_per_million_above=Decimal("45.00"),
            cache_read_cost_per_million_above=Decimal("1.00"),
            cache_write_cost_per_million_above=Decimal("12.50"),
        ),
    ),
    (
        "openai",
        "gpt-5.6-terra",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("12.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5.6-terra",
        pricing_version="openai-gpt-5.6-2026-10",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("4.00"),
        output_cost_per_million_above=Decimal("18.00"),
        cache_read_cost_per_million_above=Decimal("0.40"),
        cache_write_cost_per_million_above=Decimal("5.00"),
    ),
    (
        "openai",
        "gpt-5.6-luna",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.20"),
        output_cost_per_million=Decimal("1.20"),
        cache_read_cost_per_million=Decimal("0.02"),
        cache_write_cost_per_million=Decimal("0.25"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5.6-luna",
        pricing_version="openai-gpt-5.6-2026-10",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("0.40"),
        output_cost_per_million_above=Decimal("1.80"),
        cache_read_cost_per_million_above=Decimal("0.04"),
        cache_write_cost_per_million_above=Decimal("0.50"),
    ),
    # ── OpenAI GPT-6 Astra ───────────────────────────────────────────────
    # GA 2026-09-04. OpenAI's flagship; replaces gpt-5.6-sol as the codex
    # workhorse. Cache read is the standard 0.1x input discount; cache write
    # 1.25x input, same ratio as the 5.6 tiers. Whole-request pricing above
    # the 272K prompt tier (2x input + cache, 1.5x output), like Sol/Luna.
    # Source: https://developers.openai.com/api/docs/models/gpt-6-astra
    (
        "openai",
        "gpt-6-astra",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("1.00"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-6-astra",
        pricing_version="openai-gpt-6-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("20.00"),
        output_cost_per_million_above=Decimal("75.00"),
        cache_read_cost_per_million_above=Decimal("2.00"),
        cache_write_cost_per_million_above=Decimal("25.00"),
    ),
    # ── OpenAI GPT-6 Sol / Luna ──────────────────────────────────────────
    # GA 2026-09-22 (https://openai.com/index/introducing-gpt-6-sol-and-luna/):
    # a 50% cut against the GPT-5.6 promotional rates. Sol $2/$10, Luna
    # $0.10/$0.50 per 1M in/out. Cache read is the standard 0.1x input
    # discount, cache write 1.25x input — both stated verbatim on the model
    # docs pages, which also document a whole-request context tier: "Prompts
    # with more than 272K input tokens are priced at 2x input and cache rates
    # and 1.5x output for the full request."
    # Source: https://developers.openai.com/api/docs/models/gpt-6-sol
    (
        "openai",
        "gpt-6-sol",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-6-sol",
        pricing_version="openai-gpt-6-sol-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("4.00"),
        output_cost_per_million_above=Decimal("15.00"),
        cache_read_cost_per_million_above=Decimal("0.40"),
        cache_write_cost_per_million_above=Decimal("5.00"),
    ),
    # ── OpenAI GPT-6.1 Sol ───────────────────────────────────────────────
    # Released 2026-09-29 (OpenAI DevDay). Rates from models.dev api.json
    # openai.models["gpt-6.1-sol"] (read 2026-09-29): same $2/$10 in/out and
    # $2.50 cache write as gpt-6-sol, but cache read is $0.10 (gpt-6-sol:
    # $0.20). Above 272K prompt tokens: $4 / $15 / $0.20 cache read / $5
    # cache write.
    (
        "openai",
        "gpt-6.1-sol",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://openai.com/index/introducing-gpt-6-1-sol/",
        pricing_version="openai-gpt-6.1-sol-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("4.00"),
        output_cost_per_million_above=Decimal("15.00"),
        cache_read_cost_per_million_above=Decimal("0.20"),
        cache_write_cost_per_million_above=Decimal("5.00"),
    ),
    # ── OpenAI GPT-6.2 Sol / Astra ───────────────────────────────────────
    # Rates from models.dev api.json openai.models["gpt-6.2-sol"/"gpt-6.2-astra"].cost (read
    # 2026-11-17). Sol: $2 / $10 / $0.10 cache read / $2.50 cache write; above 272K prompt tokens
    # (whole request) $4 / $15 / $0.20 / $5. Astra: $8 / $40 / $0.40 / $10; above 272K $16 / $60 /
    # $0.80 / $20. Astra is CHEAPER than gpt-6-astra ($10/$50): not the gpt-6-astra row.
    (
        "openai",
        "gpt-6.2-sol",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="models-dev-gpt-6.2-2026-11-17",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("4.00"),
        output_cost_per_million_above=Decimal("15.00"),
        cache_read_cost_per_million_above=Decimal("0.20"),
        cache_write_cost_per_million_above=Decimal("5.00"),
    ),
    (
        "openai",
        "gpt-6.2-astra",
    ): PricingEntry(
        input_cost_per_million=Decimal("8.00"),
        output_cost_per_million=Decimal("40.00"),
        cache_read_cost_per_million=Decimal("0.40"),
        cache_write_cost_per_million=Decimal("10.00"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="models-dev-gpt-6.2-2026-11-17",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("16.00"),
        output_cost_per_million_above=Decimal("60.00"),
        cache_read_cost_per_million_above=Decimal("0.80"),
        cache_write_cost_per_million_above=Decimal("20.00"),
    ),
    # ── OpenAI GPT-6.3 Astra ─────────────────────────────────────────────
    # models.dev api.json openai.models["gpt-6.3-astra"].cost (read 2026-12-11): same rates as
    # gpt-6.2-astra, $8 / $40 / $0.40 / $10; above 272K prompt tokens $16 / $60 / $0.80 / $20.
    (
        "openai",
        "gpt-6.3-astra",
    ): PricingEntry(
        input_cost_per_million=Decimal("8.00"),
        output_cost_per_million=Decimal("40.00"),
        cache_read_cost_per_million=Decimal("0.40"),
        cache_write_cost_per_million=Decimal("10.00"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="models-dev-gpt-6.3-astra-2026-12-11",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("16.00"),
        output_cost_per_million_above=Decimal("60.00"),
        cache_read_cost_per_million_above=Decimal("0.80"),
        cache_write_cost_per_million_above=Decimal("20.00"),
    ),
    # ── OpenAI GPT-6.1 Terra ─────────────────────────────────────────────
    # Rates from models.dev api.json openai.models["gpt-6.1-terra"].cost (read 2026-11-06):
    # $1 / $5 / $0.05 cache read / $1.25 cache write; above 272K prompt tokens (whole
    # request): $2 / $7.50 / $0.10 / $2.50. NOT the gpt-5.6-terra row ($2/$12).
    (
        "openai",
        "gpt-6.1-terra",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.00"),
        output_cost_per_million=Decimal("5.00"),
        cache_read_cost_per_million=Decimal("0.05"),
        cache_write_cost_per_million=Decimal("1.25"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-6.1-terra",
        pricing_version="openai-gpt-6.1-terra-2026-11",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("2.00"),
        output_cost_per_million_above=Decimal("7.50"),
        cache_read_cost_per_million_above=Decimal("0.10"),
        cache_write_cost_per_million_above=Decimal("2.50"),
    ),
    # Source: https://developers.openai.com/api/docs/models/gpt-6-luna
    (
        "openai",
        "gpt-6-luna",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.10"),
        output_cost_per_million=Decimal("0.50"),
        cache_read_cost_per_million=Decimal("0.01"),
        cache_write_cost_per_million=Decimal("0.125"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-6-luna",
        pricing_version="openai-gpt-6-luna-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("0.20"),
        output_cost_per_million_above=Decimal("0.75"),
        cache_read_cost_per_million_above=Decimal("0.02"),
        cache_write_cost_per_million_above=Decimal("0.25"),
    ),
    # ── OpenAI GPT-5.5 / GPT-5.4 / GPT-5.4 mini / GPT-5-Codex ───────────
    # Older models the fleet's Codex CLI still runs (codex-cli rollouts).
    # Standard-tier list rates, read 2026-09-27 from the pricing page
    # (https://developers.openai.com/api/docs/pricing) and each model page.
    # OpenAI publishes no cache-write rate for these ("-"), so cache_write
    # stays None and the engine bills written tokens at the input rate.
    # gpt-5.5 and gpt-5.4: "prompts with >272K input tokens are priced at 2x
    # input and 1.5x output for the full session" (long-context columns on the
    # pricing page: cached input also 2x). gpt-5.4-mini and gpt-5-codex cap
    # input at 272K, so they have no long-context tier.
    # Source: https://developers.openai.com/api/docs/models/gpt-5.5
    (
        "openai",
        "gpt-5.5",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("30.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5.5",
        pricing_version="openai-gpt-5.5-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("10.00"),
        output_cost_per_million_above=Decimal("45.00"),
        cache_read_cost_per_million_above=Decimal("1.00"),
    ),
    # Source: https://developers.openai.com/api/docs/models/gpt-5.4
    (
        "openai",
        "gpt-5.4",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.50"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.25"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5.4",
        pricing_version="openai-gpt-5.4-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("5.00"),
        output_cost_per_million_above=Decimal("22.50"),
        cache_read_cost_per_million_above=Decimal("0.50"),
    ),
    # Source: https://developers.openai.com/api/docs/models/gpt-5.4-mini
    (
        "openai",
        "gpt-5.4-mini",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.75"),
        output_cost_per_million=Decimal("4.50"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5.4-mini",
        pricing_version="openai-gpt-5.4-mini-2026-09",
    ),
    # Same rates as gpt-5 (the model page's own comparison table).
    # Source: https://developers.openai.com/api/docs/models/gpt-5-codex
    (
        "openai",
        "gpt-5-codex",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.25"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.125"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/gpt-5-codex",
        pricing_version="openai-gpt-5-codex-2026-09",
    ),
    # NOT priced: codex-auto-review. It is a hidden Codex-internal slug
    # (~/.codex/models_cache.json: visibility "hide", "Automatic approval
    # review model for Codex"). It appears on no OpenAI pricing or model page
    # and its catalog entry names no underlying model id (only "based on
    # GPT-5", which is a family, not a price row). Aliasing it to any gpt-5.x
    # would be a guess, so it stays unknown and its rows stay NULL-priced.
    # ── Anthropic Claude Opus 5 ──────────────────────────────────────────
    # Released 2026-07-24, same $5/$25 base pricing as Opus 4.8 (announcement:
    # "priced at $5 per million input tokens and $25 per million output tokens
    # (the same as Opus 4.8)"). Cache read $0.50 (0.1x input), cache write
    # $6.25 — same tier as 4.8, all four numbers from one (list) tier. Fast
    # mode is 2x, mirroring the 4.8-fast pattern. Subscription relays price
    # NOTIONAL via is_notional_anthropic_provider(); this entry only prices
    # the bare "anthropic" provider (direct key / Bedrock / Vertex).
    # Source: https://www.anthropic.com/news/claude-opus-5
    (
        "anthropic",
        "claude-opus-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-07",
    ),
    (
        "anthropic",
        "claude-opus-5-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("1.00"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-07",
    ),
    # ── Anthropic Claude Opus 5.5 ────────────────────────────────────────
    # Released 2026-09-22, the first Claude 5.5-family model. Priced BELOW
    # Opus 5 on every axis (announcement: "Input and output tokens are $4 and
    # $20 per million, 20% less than Opus 5. Cache reads ... are $0.20 per
    # million tokens, 60% less than Opus 5"); cache write $5 keeps the table's
    # 1.25x-input convention. All four numbers are one (list) tier — no promo.
    # Fast mode is 2x ($8/$40), stated verbatim in the announcement, mirroring
    # the opus-5-fast / opus-4-8-fast pattern. Subscription relays price
    # NOTIONAL via is_notional_anthropic_provider(); this entry only prices
    # the bare "anthropic" provider (direct key / Bedrock / Vertex).
    # Source: https://www.anthropic.com/claude-opus-5-5
    (
        "anthropic",
        "claude-opus-5-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("4.00"),
        output_cost_per_million=Decimal("20.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("5.00"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude-opus-5-5",
        pricing_version="anthropic-opus-5-5-2026-09",
    ),
    (
        "anthropic",
        "claude-opus-5-5-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("8.00"),
        output_cost_per_million=Decimal("40.00"),
        cache_read_cost_per_million=Decimal("0.40"),
        cache_write_cost_per_million=Decimal("10.00"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude-opus-5-5",
        pricing_version="anthropic-opus-5-5-2026-09",
    ),
    # ── Anthropic Claude Opus 5.6 ────────────────────────────────────────
    # Released 2026-12-21. Input/output $4/$20 per MTok from the announcement
    # (https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6); cache read $0.20
    # and cache write $5.00 from models.dev anthropic.models.claude-opus-5-6.cost
    # (fetched 2026-12-21; same 4/20 there). No fast-mode SKU is priced: no source
    # lists one for 5.6 yet.
    (
        "anthropic",
        "claude-opus-5-6",
    ): PricingEntry(
        input_cost_per_million=Decimal("4.00"),
        output_cost_per_million=Decimal("20.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("5.00"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6",
        pricing_version="anthropic-opus-5-6-2026-12",
    ),
    # ── Anthropic Claude 4.8 ─────────────────────────────────────────────
    # Same $5/$25 base pricing as 4.6/4.7.  Fast-mode variant is a separate
    # model ID with 2x premium (vs the 6x premium on older Opus generations).
    # Source: https://openrouter.ai/anthropic/claude-opus-4.8
    (
        "anthropic",
        "claude-opus-4-8",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-opus-4-8-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("1.00"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/anthropic/claude-opus-4.8-fast",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # ── Anthropic Claude Fable 5 ─────────────────────────────────────────
    # Premium 1M-context model priced at the opus-4-8-fast tier ($10/$50,
    # cache read 0.1x input, cache write 1.25x input). Subscription relays
    # (claude-apr/-bpr/-api-proxy/-bridge) price NOTIONAL via
    # is_notional_anthropic_provider(); this entry supplies the rate.
    # Rates confirmed by Anthropic's official model page: "$10 per million
    # input tokens and $50 per million output tokens, with the existing 90%
    # input token discount for prompt caching" — the 90% caching discount is
    # exactly the cache_read = 0.1x input below. Numbers UNCHANGED from the
    # prior OpenRouter-sourced entry; this is a provenance upgrade only
    # (openrouter.ai/anthropic/claude-fable-5 agrees at $10/$50).
    # Source: https://www.anthropic.com/claude/fable
    (
        "anthropic",
        "claude-fable-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("1.00"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude/fable",
        pricing_version="anthropic-pricing-2026-07",
    ),
    # ── Anthropic Claude Fable 5.1 ───────────────────────────────────────
    # Launched 2026-09-01. Same list I/O as Fable 5 ($10/$50) but cache reads
    # cut 75% to $0.25/MTok (announcement: "Cache reads now cost $0.25 per
    # million tokens, 75% less than Fable 5"). Cache write kept at 1.25x
    # input ($12.50) per the table convention. Subscription relays price
    # NOTIONAL via is_notional_anthropic_provider(); this entry supplies the
    # metered rate. Source: https://www.anthropic.com/claude/fable
    (
        "anthropic",
        "claude-fable-5-1",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("0.25"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude/fable",
        pricing_version="anthropic-pricing-2026-09",
    ),
    # ── Anthropic Claude Fable 5.2 ───────────────────────────────────────
    # Launched 2026-11-09. Repriced DOWN from Fable 5.1: $8/$40 per MTok,
    # cache read $0.20, cache write $10.00, no context tiers. Values from
    # models.dev (anthropic.models.claude-fable-5-2.cost, fetched 2026-11-09),
    # NOT inferred from the 5.1 row. Subscription relays price NOTIONAL via
    # is_notional_anthropic_provider(); this entry supplies the metered rate.
    (
        "anthropic",
        "claude-fable-5-2",
    ): PricingEntry(
        input_cost_per_million=Decimal("8.00"),
        output_cost_per_million=Decimal("40.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("10.00"),
        source="official_docs_snapshot",
        source_url="https://models.dev/api.json",
        pricing_version="anthropic-pricing-2026-11",
    ),
    # ── Anthropic Claude Mythos 5 / 5.1 / 5.2 ────────────────────────────
    # Limited-access models; each is listed at its Fable sibling's rates on
    # Anthropic's pricing table ("Additional models", read 2026-12-14):
    # 5.2 $8/$40, read $0.20, 5m write $10; 5.1 $10/$50, read $0.25, 5m write
    # $12.50; 5 $10/$50, read $1, 5m write $12.50. Until these rows existed a
    # Mythos turn had no rate on ANY lane (the sentinel paged for
    # claude-mythos-5-2 on claude-alx-26, 2026-12-14). Subscription relays
    # price NOTIONAL as for Fable.
    (
        "anthropic",
        "claude-mythos-5-2",
    ): PricingEntry(
        input_cost_per_million=Decimal("8.00"),
        output_cost_per_million=Decimal("40.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("10.00"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-12",
    ),
    (
        "anthropic",
        "claude-mythos-5-1",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("0.25"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-12",
    ),
    (
        "anthropic",
        "claude-mythos-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("10.00"),
        output_cost_per_million=Decimal("50.00"),
        cache_read_cost_per_million=Decimal("1.00"),
        cache_write_cost_per_million=Decimal("12.50"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-12",
    ),
    # ── Anthropic Claude Sonnet 5 ────────────────────────────────────────
    # Launched 2026-06-30. Introductory pricing ($2/$10 per MTok) runs
    # through 2026-08-31, after which it reverts to $3/$15 (matching
    # Sonnet 4.6). Update this entry when the intro window closes.
    # Source: https://platform.claude.com/docs/en/about-claude/pricing
    (
        "anthropic",
        "claude-sonnet-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-06-intro",
    ),
    # ── Anthropic Claude 4.7 ─────────────────────────────────────────────
    # Opus 4.5/4.6/4.7 share $5/$25 pricing (new tokenizer, up to 35% more
    # tokens for the same text).
    # Source: https://platform.claude.com/docs/en/about-claude/pricing
    (
        "anthropic",
        "claude-opus-4-7",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-opus-4-7-20250507",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # ── Anthropic Claude 4.6 ─────────────────────────────────────────────
    (
        "anthropic",
        "claude-opus-4-6",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-opus-4-6-20250414",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # Claude Sonnet 5.6 (released 2026-12-21): $2/$10 per MTok in/out from the announcement
    # (https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6); cache read $0.10 and cache
    # write $2.50 from models.dev anthropic.models.claude-sonnet-5-6.cost (fetched 2026-12-21).
    (
        "anthropic",
        "claude-sonnet-5-6",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6",
        pricing_version="anthropic-sonnet-5-6-2026-12",
    ),
    # Claude Sonnet 5.5 (launched 2026-09-28): $2/$10 per MTok in/out, cache read
    # $0.10, cache write $2.50 (5-minute TTL). Read 2026-10-08 from the pricing page.
    # Source: https://platform.claude.com/docs/en/about-claude/pricing
    (
        "anthropic",
        "claude-sonnet-5-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-10",
    ),
    # Claude Sonnet 5 (released 2026-06-30). The pricing page still lists $2/$10 in/out,
    # cache read $0.20, cache write $2.50 (read 2026-10-08); the announced revert to
    # $3/$15 after 2026-08-31 did not happen. Subscription relays (claude-apr/-bpr/
    # -api-proxy/-bridge) price NOTIONAL via is_notional_anthropic_provider(); this
    # entry only prices the bare "anthropic" provider (direct key / Bedrock / Vertex).
    (
        "anthropic",
        "claude-sonnet-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-10",
    ),
    (
        "anthropic",
        "claude-sonnet-4-6",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-sonnet-4-6-20250414",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # ── Anthropic Claude 4.5 ─────────────────────────────────────────────
    (
        "anthropic",
        "claude-opus-4-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-sonnet-4-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # Claude Haiku 5.5: prompt-size tiered. <=100K prompt tokens: $0.10/$0.50 in/out, cache read
    # $0.01, 5m cache write $0.125; >100K: $0.50/$2.50/$0.05/$0.625 for the whole request.
    # Source: https://docs.claude.com/en/docs/models/haiku-5-5/overview
    (
        "anthropic",
        "claude-haiku-5-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.10"),
        output_cost_per_million=Decimal("0.50"),
        cache_read_cost_per_million=Decimal("0.01"),
        cache_write_cost_per_million=Decimal("0.125"),
        source="official_docs_snapshot",
        source_url="https://docs.claude.com/en/docs/models/haiku-5-5/overview",
        pricing_version="anthropic-pricing-2026-10",
        tier_threshold_tokens=100_000,
        input_cost_per_million_above=Decimal("0.50"),
        output_cost_per_million_above=Decimal("2.50"),
        cache_read_cost_per_million_above=Decimal("0.05"),
        cache_write_cost_per_million_above=Decimal("0.625"),
    ),
    (
        "anthropic",
        "claude-haiku-4-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.00"),
        output_cost_per_million=Decimal("5.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        cache_write_cost_per_million=Decimal("1.25"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # ── Anthropic Claude 4 / 4.1 ─────────────────────────────────────────
    (
        "anthropic",
        "claude-opus-4-20250514",
    ): PricingEntry(
        input_cost_per_million=Decimal("15.00"),
        output_cost_per_million=Decimal("75.00"),
        cache_read_cost_per_million=Decimal("1.50"),
        cache_write_cost_per_million=Decimal("18.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-sonnet-4-20250514",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # OpenAI
    (
        "openai",
        "gpt-4o",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.50"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("1.25"),
        source="official_docs_snapshot",
        source_url="https://openai.com/api/pricing/",
        pricing_version="openai-pricing-2026-03-16",
    ),
    (
        "openai",
        "gpt-4o-mini",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.15"),
        output_cost_per_million=Decimal("0.60"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://openai.com/api/pricing/",
        pricing_version="openai-pricing-2026-03-16",
    ),
    (
        "openai",
        "gpt-4.1",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("8.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        source="official_docs_snapshot",
        source_url="https://openai.com/api/pricing/",
        pricing_version="openai-pricing-2026-03-16",
    ),
    (
        "openai",
        "gpt-4.1-mini",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.40"),
        output_cost_per_million=Decimal("1.60"),
        cache_read_cost_per_million=Decimal("0.10"),
        source="official_docs_snapshot",
        source_url="https://openai.com/api/pricing/",
        pricing_version="openai-pricing-2026-03-16",
    ),
    (
        "openai",
        "gpt-4.1-nano",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.10"),
        output_cost_per_million=Decimal("0.40"),
        cache_read_cost_per_million=Decimal("0.025"),
        source="official_docs_snapshot",
        source_url="https://openai.com/api/pricing/",
        pricing_version="openai-pricing-2026-03-16",
    ),
    (
        "openai",
        "o3",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("8.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        source="official_docs_snapshot",
        source_url="https://developers.openai.com/api/docs/models/o3",
        pricing_version="openai-pricing-2026-10",
    ),
    (
        "openai",
        "o3-mini",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.10"),
        output_cost_per_million=Decimal("4.40"),
        cache_read_cost_per_million=Decimal("0.55"),
        source="official_docs_snapshot",
        source_url="https://openai.com/api/pricing/",
        pricing_version="openai-pricing-2026-03-16",
    ),
    # ── Anthropic older models (pre-4.5 generation) ────────────────────────
    (
        "anthropic",
        "claude-3-5-sonnet-20241022",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-3-5-haiku-20241022",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.80"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.08"),
        cache_write_cost_per_million=Decimal("1.00"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-3-opus-20240229",
    ): PricingEntry(
        input_cost_per_million=Decimal("15.00"),
        output_cost_per_million=Decimal("75.00"),
        cache_read_cost_per_million=Decimal("1.50"),
        cache_write_cost_per_million=Decimal("18.75"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    (
        "anthropic",
        "claude-3-haiku-20240307",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.25"),
        output_cost_per_million=Decimal("1.25"),
        cache_read_cost_per_million=Decimal("0.03"),
        cache_write_cost_per_million=Decimal("0.30"),
        source="official_docs_snapshot",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_version="anthropic-pricing-2026-05",
    ),
    # DeepSeek
    # Snapshot of https://api-docs.deepseek.com/quick_start/pricing (2026-09-10),
    # off-peak USD rates (peak = 2x, Mon-Fri 01-04 + 06-10 UTC). ``deepseek-flash``
    # is the canonical Flash id; ``deepseek-v4-flash`` and the retired
    # deepseek-chat / deepseek-reasoner aliases are served by V4.1-Flash at the
    # Flash price.
    (
        "deepseek",
        "deepseek-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.15"),
        output_cost_per_million=Decimal("0.60"),
        cache_read_cost_per_million=Decimal("0.003"),
        source="official_docs_snapshot",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        pricing_version="deepseek-pricing-2026-09-10",
    ),
    (
        "deepseek",
        "deepseek-chat",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.15"),
        output_cost_per_million=Decimal("0.60"),
        cache_read_cost_per_million=Decimal("0.003"),
        source="official_docs_snapshot",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        pricing_version="deepseek-pricing-2026-09-10",
    ),
    (
        "deepseek",
        "deepseek-reasoner",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.15"),
        output_cost_per_million=Decimal("0.60"),
        cache_read_cost_per_million=Decimal("0.003"),
        source="official_docs_snapshot",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        pricing_version="deepseek-pricing-2026-09-10",
    ),
    (
        "deepseek",
        "deepseek-v4-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.66"),
        output_cost_per_million=Decimal("1.98"),
        cache_read_cost_per_million=Decimal("0.022"),
        source="official_docs_snapshot",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        pricing_version="deepseek-pricing-2026-09-10",
    ),
    (
        "deepseek",
        "deepseek-v4-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.15"),
        output_cost_per_million=Decimal("0.60"),
        cache_read_cost_per_million=Decimal("0.003"),
        source="official_docs_snapshot",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        pricing_version="deepseek-pricing-2026-09-10",
    ),
    # Google Gemini
    # gemini-4-argon: launch announcement 2026-09-30 (blog.google; not yet on
    # ai.google.dev/pricing or models.dev at pre-stage time). $2 in / $10 out /
    # $0.10 cached input (95% off) per 1M. These are INTRODUCTORY rates: $4 / $20
    # after the intro period (end date unannounced, so no superseded_at yet; the
    # reprice sweep adds it when Google names the date). No cache-write price, same
    # as every sibling Gemini row (Google bills no explicit cache write).
    # Bridge ids gemini-4-argon-{low,medium,high} resolve here via
    # _strip_gemini_effort_suffix.
    # Intro end date (t_e820dfb3): the pricing page archived 2026-11-01 lists Argon Standard
    # "$2.00 through November 30, 2026 / $4.00 starting December 1, 2026" ($10 -> $20 out,
    # $0.10 -> $0.20 cached). Since 2026-12-15 the id routes to gemini-4-carbon at Carbon
    # rates (the same $4 / $20 / $0.20; deprecations page read 2026-12-21).
    (
        "google",
        "gemini-4-argon",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        source="official_docs_snapshot",
        source_url="https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-4-argon/",
        pricing_version="google-gemini-4-argon-intro-2026-09-30",
        superseded_at=datetime(2026, 12, 1, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("4.00"),
            output_cost_per_million=Decimal("20.00"),
            cache_read_cost_per_million=Decimal("0.20"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            pricing_version="google-gemini-4-argon-2026-12-01",
        ),
    ),
    # gemini-4-carbon Standard paid tier, read 2026-11-11 from the pricing page:
    # $2 in / $10 out (thinking included) / $0.10 cached input per 1M through
    # 2026-11-30, then $4 / $20 / $0.20 from 2026-12-01. Implicit caching only,
    # so no cache-write price. Served on the Ultra sub as gemini-4-carbon-high
    # (cpa); effort ids resolve here via _strip_gemini_effort_suffix (t_fed0d5bb).
    (
        "google",
        "gemini-4-carbon",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.10"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-gemini-4-carbon-intro-2026-11-11",
        superseded_at=datetime(2026, 12, 1, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("4.00"),
            output_cost_per_million=Decimal("20.00"),
            cache_read_cost_per_million=Decimal("0.20"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            pricing_version="google-gemini-4-carbon-2026-12-01",
        ),
    ),
    # gemini-4-neon / gemini-4-hydrogen Standard paid tier, read 2026-11-26 from the
    # pricing page: flat across the 1M window, no dated change listed. Neon $3 in /
    # $15 out (thinking included) / $0.15 cached input per 1M; Hydrogen $1.50 /
    # $7.50 / $0.075. Implicit caching only, so no cache-write price. The
    # gemini-bridge serves them as gemini-4-{neon,hydrogen}-<effort>; those ids
    # resolve here via _strip_gemini_effort_suffix (subs-bake price_coverage, t_469fa2ce).
    (
        "google",
        "gemini-4-neon",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.15"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-gemini-4-neon-2026-11-26",
    ),
    ("google", "gemini-helium"): _snap(
        "1.50", "7.50", "0.075", version="google-pricing-2026-12-18", url="https://ai.google.dev/gemini-api/docs/pricing",
    ),
    ("google", "gemini-4-helium"): _snap(
        "1.50", "7.50", "0.075", version="google-pricing-2026-12-18", url="https://ai.google.dev/gemini-api/docs/pricing",
    ),
    (
        "google",
        "gemini-4-hydrogen",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.50"),
        output_cost_per_million=Decimal("7.50"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-gemini-4-hydrogen-2026-11-26",
    ),
    # gemini-3.8-flash Standard paid tier, read 2026-09-28 from the pricing page.
    # These are the launch rates Google lists "through December 31, 2026"; the
    # page lists $1.50 / $7.50 / $0.15 "starting January 1, 2027". Both are
    # encoded: the launch row switches to the 2027 row at 2027-01-01T00:00Z.
    (
        "google",
        "gemini-3.8-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.75"),
        output_cost_per_million=Decimal("3.75"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-pricing-2026-09-28",
        superseded_at=datetime(2027, 1, 1, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("1.50"),
            output_cost_per_million=Decimal("7.50"),
            cache_read_cost_per_million=Decimal("0.15"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            pricing_version="google-pricing-2027-01-01",
        ),
    ),
    # gemini-3.7-flash Standard paid tier, read 2026-10-01 from the pricing page:
    # the same launch / 2027 rates as gemini-3.8-flash. Served on the Ultra sub
    # (agy, cpa/Antigravity gemini-3.7-flash-high), unpriced until t_673e956a.
    (
        "google",
        "gemini-3.7-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.75"),
        output_cost_per_million=Decimal("3.75"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-pricing-2026-10-01",
        superseded_at=datetime(2027, 1, 1, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("1.50"),
            output_cost_per_million=Decimal("7.50"),
            cache_read_cost_per_million=Decimal("0.15"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            pricing_version="google-pricing-2027-01-01",
        ),
    ),
    (
        "google",
        "gemini-3.6-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.75"),
        output_cost_per_million=Decimal("3.75"),
        cache_read_cost_per_million=Decimal("0.075"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-pricing-2026-10-08",
        superseded_at=datetime(2027, 1, 1, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("1.50"),
            output_cost_per_million=Decimal("7.50"),
            cache_read_cost_per_million=Decimal("0.15"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            pricing_version="google-pricing-2027-01-01",
        ),
    ),
    # gemini-3.5-flash: $1.50 / $9 / $0.15 cached until Google routed the id to gemini-3.6-flash on
    # 2026-10-08 (changelog of that day); from then on that row's rates and its 2027-01-01 switch.
    (
        "google",
        "gemini-3.5-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.50"),
        output_cost_per_million=Decimal("9.00"),
        cache_read_cost_per_million=Decimal("0.15"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
        superseded_at=datetime(2026, 10, 8, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("0.75"),
            output_cost_per_million=Decimal("3.75"),
            cache_read_cost_per_million=Decimal("0.075"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/changelog",
            pricing_version="google-gemini-3.5-flash-routed-3.6-flash-2026-10-08",
            superseded_at=datetime(2027, 1, 1, tzinfo=UTC),
            superseded_by=PricingEntry(
                input_cost_per_million=Decimal("1.50"),
                output_cost_per_million=Decimal("7.50"),
                cache_read_cost_per_million=Decimal("0.15"),
                source="official_docs_snapshot",
                source_url="https://ai.google.dev/gemini-api/docs/pricing",
                pricing_version="google-pricing-2027-01-01",
            ),
        ),
    ),
    (
        "google",
        "gemini-3.5-flash-lite",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("2.50"),
        cache_read_cost_per_million=Decimal("0.03"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-pricing-2026-07-28",
    ),
    (
        "google",
        "gemini-3.1-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("12.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        tier_threshold_tokens=200_000,
        input_cost_per_million_above=Decimal("4.00"),
        output_cost_per_million_above=Decimal("18.00"),
        cache_read_cost_per_million_above=Decimal("0.40"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
    ),
    (
        "google",
        "gemini-3.1-flash-lite",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.25"),
        output_cost_per_million=Decimal("1.50"),
        cache_read_cost_per_million=Decimal("0.025"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
    ),
    (
        "google",
        "gemini-3-pro-preview",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("12.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
    ),
    (
        "google",
        "gemini-3-flash-preview",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.50"),
        output_cost_per_million=Decimal("3.00"),
        cache_read_cost_per_million=Decimal("0.05"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
    ),
    # gemini-2.5-pro (t_e820dfb3): $1.25 / $10 / $0.125 cached up to 200K, $2.50 / $15 above
    # (pricing page archived 2026-11-01). Since 2026-12-01 the id routes to
    # gemini-3.8-flash "at Gemini 3.8 Flash rates" (deprecations page read 2026-12-21): the
    # flat 3.8-flash launch rates through 2026-12-31, then its 2027 rates.
    (
        "google",
        "gemini-2.5-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.25"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.125"),
        tier_threshold_tokens=200_000,
        input_cost_per_million_above=Decimal("2.50"),
        output_cost_per_million_above=Decimal("15.00"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
        superseded_at=datetime(2026, 12, 1, tzinfo=UTC),
        superseded_by=PricingEntry(
            input_cost_per_million=Decimal("0.75"),
            output_cost_per_million=Decimal("3.75"),
            cache_read_cost_per_million=Decimal("0.075"),
            source="official_docs_snapshot",
            source_url="https://ai.google.dev/gemini-api/docs/deprecations",
            pricing_version="google-gemini-2.5-pro-routed-3.8-flash-2026-12-01",
            superseded_at=datetime(2027, 1, 1, tzinfo=UTC),
            superseded_by=PricingEntry(
                input_cost_per_million=Decimal("1.50"),
                output_cost_per_million=Decimal("7.50"),
                cache_read_cost_per_million=Decimal("0.15"),
                source="official_docs_snapshot",
                source_url="https://ai.google.dev/gemini-api/docs/pricing",
                pricing_version="google-pricing-2027-01-01",
            ),
        ),
    ),
    (
        "google",
        "gemini-2.5-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("2.50"),
        cache_read_cost_per_million=Decimal("0.03"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        pricing_version="google-pricing-2026-10-08",
    ),
    (
        "google",
        "gemini-2.0-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.10"),
        output_cost_per_million=Decimal("0.40"),
        cache_read_cost_per_million=Decimal("0.01"),
        source="official_docs_snapshot",
        source_url="https://ai.google.dev/pricing",
        pricing_version="google-pricing-2026-07-07",
    ),
    # AWS Bedrock — pricing per the Bedrock pricing page.
    # Bedrock charges the same per-token rates as the model provider but
    # through AWS billing.  These are the on-demand prices (no commitment).
    # Source: https://aws.amazon.com/bedrock/pricing/
    # Current-gen Claude Opus on Bedrock. Commercial Bedrock on-demand
    # mirrors Anthropic's published list price for the Claude line
    # ($5/$25 for Opus 4.6/4.7/4.8; cache write = 1.25x input at the
    # 5-minute TTL, cache read = 0.1x input). NOTE: the AWS Price List API
    # had not published these SKUs machine-readably as of 2026-07 — these
    # are commercial-list snapshots pending an authoritative machine source.
    # Opus 5 / 5.5 (#100848, upstream 0.21.6) and Fable 5.2 (in the offline Bedrock picker):
    # billed at Anthropic's list rates, the same numbers as the direct "anthropic" rows above.
    ("bedrock", "anthropic.claude-opus-5"): _snap(
        "5.00", "25.00", "0.50", "6.25", version="anthropic-list-2026-09", url="https://aws.amazon.com/bedrock/pricing/",
    ),
    # Opus 5.6 / Sonnet 5.6 on Bedrock: Anthropic's per-token rates, cache hits 0.05x input.
    ("bedrock", "anthropic.claude-opus-5-6"): _snap(
        "4.00", "20.00", "0.20", "5.00", version="anthropic-list-2026-12", url="https://aws.amazon.com/bedrock/pricing/",
    ),
    ("bedrock", "anthropic.claude-sonnet-5-6"): _snap(
        "2.00", "10.00", "0.10", "2.50", version="anthropic-list-2026-12", url="https://aws.amazon.com/bedrock/pricing/",
    ),
    ("bedrock", "anthropic.claude-opus-5-5"): _snap(
        "4.00", "20.00", "0.20", "5.00", version="anthropic-list-2026-09", url="https://aws.amazon.com/bedrock/pricing/",
    ),
    ("bedrock", "anthropic.claude-fable-5-2"): _snap(
        "8.00", "40.00", "0.20", "10.00", version="anthropic-list-2026-11", url="https://aws.amazon.com/bedrock/pricing/",
    ),
    (
        "bedrock",
        "anthropic.claude-opus-4-8",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="anthropic-list-2026-07",
    ),
    (
        "bedrock",
        "anthropic.claude-opus-4-7",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="anthropic-list-2026-07",
    ),
    (
        "bedrock",
        "anthropic.claude-opus-4-6",
    ): PricingEntry(
        input_cost_per_million=Decimal("5.00"),
        output_cost_per_million=Decimal("25.00"),
        cache_read_cost_per_million=Decimal("0.50"),
        cache_write_cost_per_million=Decimal("6.25"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="anthropic-list-2026-07",
    ),
    (
        "bedrock",
        "anthropic.claude-sonnet-5-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        cache_write_cost_per_million=Decimal("2.50"),
        source="official_docs_snapshot",
        source_url="https://www.anthropic.com/claude-sonnet-5-5",
        pricing_version="anthropic-sonnet-5-5-2026-09",
    ),
    (
        "bedrock",
        "anthropic.claude-sonnet-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-06",
    ),
    (
        "bedrock",
        "anthropic.claude-sonnet-4-6",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-04",
    ),
    (
        "bedrock",
        "anthropic.claude-sonnet-4-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        cache_write_cost_per_million=Decimal("3.75"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-04",
    ),
    (
        "bedrock",
        "anthropic.claude-haiku-5-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.10"),
        output_cost_per_million=Decimal("0.50"),
        cache_read_cost_per_million=Decimal("0.01"),
        cache_write_cost_per_million=Decimal("0.125"),
        source="official_docs_snapshot",
        source_url="https://docs.claude.com/en/docs/models/haiku-5-5/overview",
        pricing_version="anthropic-pricing-2026-10",
        tier_threshold_tokens=100_000,
        input_cost_per_million_above=Decimal("0.50"),
        output_cost_per_million_above=Decimal("2.50"),
        cache_read_cost_per_million_above=Decimal("0.05"),
        cache_write_cost_per_million_above=Decimal("0.625"),
    ),
    (
        "bedrock",
        "anthropic.claude-haiku-4-5",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.80"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.08"),
        cache_write_cost_per_million=Decimal("1.00"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-04",
    ),
    (
        "bedrock",
        "amazon.nova-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.80"),
        output_cost_per_million=Decimal("3.20"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-04",
    ),
    (
        "bedrock",
        "amazon.nova-lite",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.06"),
        output_cost_per_million=Decimal("0.24"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-04",
    ),
    (
        "bedrock",
        "amazon.nova-micro",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.035"),
        output_cost_per_million=Decimal("0.14"),
        source="official_docs_snapshot",
        source_url="https://aws.amazon.com/bedrock/pricing/",
        pricing_version="bedrock-pricing-2026-04",
    ),
    # MiniMax
    (
        "minimax",
        "minimax-m2.7",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("1.20"),
        source="official_docs_snapshot",
        pricing_version="minimax-pricing-2026-04",
    ),
    (
        "minimax-cn",
        "minimax-m2.7",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("1.20"),
        source="official_docs_snapshot",
        pricing_version="minimax-pricing-2026-04",
    ),
    # Fireworks AI — serverless pricing for the models hermes typically routes
    # through when configured with provider="fireworks". Fireworks publishes a
    # cached_input rate per model alongside input/output, which maps to
    # cache_read_cost_per_million. No separately published cache_write rate.
    # Snapshot of https://docs.fireworks.ai/serverless/pricing (Standard tier).
    (
        "fireworks",
        "kimi-k2p6",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.95"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.16"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "kimi-k2p7-code",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.95"),
        output_cost_per_million=Decimal("4.00"),
        cache_read_cost_per_million=Decimal("0.19"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "glm-5p2",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.40"),
        output_cost_per_million=Decimal("4.40"),
        cache_read_cost_per_million=Decimal("0.14"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "deepseek-v4-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.74"),
        output_cost_per_million=Decimal("3.48"),
        cache_read_cost_per_million=Decimal("0.145"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "deepseek-v4-flash",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.14"),
        output_cost_per_million=Decimal("0.28"),
        cache_read_cost_per_million=Decimal("0.028"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "qwen3p7-plus",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.40"),
        output_cost_per_million=Decimal("1.60"),
        cache_read_cost_per_million=Decimal("0.08"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "minimax-m3",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("1.20"),
        cache_read_cost_per_million=Decimal("0.06"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "gpt-oss-120b",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.15"),
        output_cost_per_million=Decimal("0.60"),
        cache_read_cost_per_million=Decimal("0.015"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "gpt-oss-20b",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.07"),
        output_cost_per_million=Decimal("0.30"),
        cache_read_cost_per_million=Decimal("0.035"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "glm-5p1",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.40"),
        output_cost_per_million=Decimal("4.40"),
        cache_read_cost_per_million=Decimal("0.26"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "minimax-m2p7",
    ): PricingEntry(
        input_cost_per_million=Decimal("0.30"),
        output_cost_per_million=Decimal("1.20"),
        cache_read_cost_per_million=Decimal("0.06"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    # Fast/turbo serving tiers — exposed as accounts/fireworks/routers/<name>,
    # so rsplit("/", 1) yields these distinct ids with their own (higher) rates.
    (
        "fireworks",
        "kimi-k2p6-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("8.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "kimi-k2p6-turbo",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("8.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "kimi-k2p7-code-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("1.90"),
        output_cost_per_million=Decimal("8.00"),
        cache_read_cost_per_million=Decimal("0.38"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "glm-5p2-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.10"),
        output_cost_per_million=Decimal("6.60"),
        cache_read_cost_per_million=Decimal("0.21"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    (
        "fireworks",
        "glm-5p1-fast",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.80"),
        output_cost_per_million=Decimal("8.80"),
        cache_read_cost_per_million=Decimal("0.52"),
        source="official_docs_snapshot",
        source_url="https://docs.fireworks.ai/serverless/pricing",
        pricing_version="fireworks-pricing-2026-07",
    ),
    # ── OpenRouter-hosted third-party models ─────────────────────────────
    # Keyed on the OpenRouter namespaced id, consulted first on the
    # ``openrouter`` route (see get_pricing_entry). Without a row these price
    # from the live models.dev/OpenRouter catalog, which the subs.ace ledger
    # must not depend on per row. OpenRouter publishes no cache-write rate.
    # Source: https://openrouter.ai/moonshotai/kimi-k3 (models API 2026-09-28:
    # prompt $3/M, completion $15/M, input_cache_read $0.30/M)
    (
        "openrouter",
        "moonshotai/kimi-k3",
    ): PricingEntry(
        input_cost_per_million=Decimal("3.00"),
        output_cost_per_million=Decimal("15.00"),
        cache_read_cost_per_million=Decimal("0.30"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/moonshotai/kimi-k3",
        pricing_version="openrouter-pricing-2026-09",
    ),
    # Source: https://openrouter.ai/moonshotai/kimi-k3.1-pro (models API 2026-10-28:
    # prompt $2/M, completion $10/M, input_cache_read $0.20/M)
    (
        "openrouter",
        "moonshotai/kimi-k3.1-pro",
    ): PricingEntry(
        input_cost_per_million=Decimal("2.00"),
        output_cost_per_million=Decimal("10.00"),
        cache_read_cost_per_million=Decimal("0.20"),
        source="official_docs_snapshot",
        source_url="https://openrouter.ai/moonshotai/kimi-k3.1-pro",
        pricing_version="openrouter-pricing-2026-10",
    ),
}

# GPT-5.6 "-pro" high-effort variants bill at the same per-token rates as
# their base tiers (more tokens per task, not a higher rate). Alias them
# onto the base entries so the snapshot stays single-source. The Hermes-side
# "-900k" large-context Codex picker variants are the same underlying model
# (the suffix is stripped on the wire), so they alias identically.
for _base_56 in ("gpt-6-astra", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
    _OFFICIAL_DOCS_PRICING[("openai", f"{_base_56}-pro")] = _OFFICIAL_DOCS_PRICING[
        ("openai", _base_56)
    ]
    _OFFICIAL_DOCS_PRICING[("openai", f"{_base_56}-900k")] = _OFFICIAL_DOCS_PRICING[
        ("openai", _base_56)
    ]
del _base_56

# OpenAI Ultrafast (``service_tier: "ultrafast"``): 6x Standard on every bucket, same 272K
# whole-request tier. Selected by the tier the response reports it was SERVED at (a request asking
# for Ultrafast can be served at ``default``, and is then billed at Standard).
_OPENAI_ULTRAFAST_PRICING: dict[str, PricingEntry] = {
    "gpt-6-astra": _snap(
        "60.00", "300.00", "6.00", "75.00",
        url="https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast",
        version="openai-ultrafast-2026-09",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("120.00"),
        output_cost_per_million_above=Decimal("450.00"),
        cache_read_cost_per_million_above=Decimal("12.00"),
        cache_write_cost_per_million_above=Decimal("150.00"),
    ),
    # "Ultrafast pricing data" table, developers.openai.com/api/docs/pricing (checked 2026-10-13):
    # 6x the gpt-6.1-sol Standard row on every bucket, both context tiers.
    "gpt-6.1-sol": _snap(
        "12.00", "60.00", "0.60", "15.00",
        url="https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast",
        version="openai-ultrafast-2026-10",
        tier_threshold_tokens=272_000,
        input_cost_per_million_above=Decimal("24.00"),
        output_cost_per_million_above=Decimal("90.00"),
        cache_read_cost_per_million_above=Decimal("1.20"),
        cache_write_cost_per_million_above=Decimal("30.00"),
    ),
}
# GPT-6.2 Sol / Astra (t_9720ecae): "Ultrafast costs 3 times the Standard rate through February 28,
# 2027, and 6 times the Standard rate starting March 1, 2027 (Pacific time)" (same pricing page,
# checked 2026-11-20; its 6.2 table reads $6/$30/$0.30/$7.50 Sol and $24/$120/$1.20/$30 Astra).
# Built from the Standard rows so the weekly Standard drift lint covers them too.
_ULTRAFAST_62_SWITCH = datetime(2027, 3, 1, 8, tzinfo=UTC)  # 2027-03-01 00:00 PST


def _ultrafast_times_standard(model: str, factor: int, version: str, **extra: Any) -> PricingEntry:
    std = _OFFICIAL_DOCS_PRICING[("openai", model)]
    scaled = {f.name: getattr(std, f.name) * factor for f in fields(PricingEntry)
              if f.name.endswith("_per_million") or f.name.endswith("_per_million_above")
              if getattr(std, f.name) is not None}
    return replace(std, **scaled, source_url="https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast",
                   pricing_version=version, **extra)


for _m62 in ("gpt-6.2-sol", "gpt-6.2-astra"):
    _OPENAI_ULTRAFAST_PRICING[_m62] = _ultrafast_times_standard(
        _m62, 3, "openai-ultrafast-6.2-intro-2026-11", superseded_at=_ULTRAFAST_62_SWITCH,
        superseded_by=_ultrafast_times_standard(_m62, 6, "openai-ultrafast-6.2-2027-03"))
del _m62
# The Hermes-side "-900k" Codex picker variant requests Ultrafast too (model_supports_ultrafast strips it),
# and is the same model on the wire: alias it so its served-ultrafast turns price.
_OPENAI_ULTRAFAST_PRICING.update({f"{_m}-900k": _e for _m, _e in list(_OPENAI_ULTRAFAST_PRICING.items())})
# Anthropic fast mode (``speed: "fast"``): a premium on the whole context window, with the
# prompt-caching multipliers applied on top. Selected per response by ``usage.speed``.
_ANTHROPIC_FAST_MODE_PRICING: dict[str, PricingEntry] = {
    _model: _snap(*_rates, version="anthropic-fast-mode-2026-09", url="https://platform.claude.com/docs/en/about-claude/pricing#fast-mode-pricing")
    for _models, _rates in (
        (("claude-opus-4-8", "claude-opus-5"), ("10.00", "50.00", "1.00", "12.50")),
        (("claude-opus-5-5",), ("8.00", "40.00", "0.40", "10.00")),
        (("claude-fable-5-2", "claude-mythos-5-2"), ("16.00", "80.00", "0.40", "20.00")),
    )
    for _model in _models
}

# GPT-6 Sol/Luna/6.1 Sol/6.1 Terra: the "-pro" high-effort variants bill at the base
# tier's per-token rates (more tokens per task, not a higher rate), and the
# Hermes-side "-900k" Codex picker variant is the same model with the suffix
# stripped on the wire — alias both onto the base entry.
for _base_6 in ("gpt-6-sol", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna"):
    _OFFICIAL_DOCS_PRICING[("openai", f"{_base_6}-pro")] = _OFFICIAL_DOCS_PRICING[
        ("openai", _base_6)
    ]
    _OFFICIAL_DOCS_PRICING[("openai", f"{_base_6}-900k")] = _OFFICIAL_DOCS_PRICING[
        ("openai", _base_6)
    ]
del _base_6
# GPT-6.2 Sol/Astra, GPT-6.3 Astra: only the "-900k" picker alias (no "-pro" SKU is known).
for _base_62 in ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra"):
    _OFFICIAL_DOCS_PRICING[("openai", f"{_base_62}-900k")] = _OFFICIAL_DOCS_PRICING[("openai", _base_62)]
del _base_62

# The direct Gemini provider currently exposes preview IDs for these two
# models. Keep the official snapshot keyed by both their documented stable
# names and the provider's emitted IDs so a catalog selection is billable.
for _alias, _canonical in {
    "gemini-3.1-pro-preview": "gemini-3.1-pro",
    "gemini-3.1-flash-lite-preview": "gemini-3.1-flash-lite",
}.items():
    _OFFICIAL_DOCS_PRICING[("google", _alias)] = _OFFICIAL_DOCS_PRICING[
        ("google", _canonical)
    ]
del _alias, _canonical

# Ids the cpa proxy serves (t_a9b4f1ad). Dated grok-4.20 ids: models.dev xai
# 2026-09-28 prices each at the undated row's rate (1.25/2.5/0.2), so alias
# rather than duplicate. The rest have NO public price as of 2026-09-28 and
# borrow a sibling row (named per id) so the turn reads "estimated".
for _vendor, _alias, _canonical in (
    ("xai", "grok-4.20-0309-reasoning", "grok-4.20"),  # models.dev xai
    ("xai", "grok-4.20-0309-non-reasoning", "grok-4.20"),  # models.dev xai
    ("xai", "grok-4.20-multi-agent-0309", "grok-4.20-multi-agent"),  # models.dev xai
    ("xai", "grok-4.7-build-fast", "grok-build-0.1"),  # sibling grok-build-0.1
    ("xai", "grok-composer-2.5-fast", "grok-build-0.1"),  # sibling grok-build-0.1
    ("moonshotai", "kimi-k2.8", "kimi-k2.7-code"),  # sibling kimi-k2.7-code
    ("moonshotai", "kimi-k2.8-code", "kimi-k2.7-code"),  # sibling kimi-k2.7-code
):
    _OFFICIAL_DOCS_PRICING[(_vendor, _alias)] = _OFFICIAL_DOCS_PRICING[
        (_vendor, _canonical)
    ]
del _vendor, _alias, _canonical


def _to_decimal(value: Any) -> Optional[Decimal]:
    try:
        return None if value is None else Decimal(str(value))
    except Exception:
        return None


def _usage_field(obj: Any, *path: str) -> int:
    """Non-negative int at ``obj.path[0].path[1]...``; 0 if any hop is falsy or
    non-numeric. Hops read dicts and attribute objects alike (the Responses API
    returns either); negative counters from providers are clamped so they cannot
    corrupt session accounting."""
    for hop in path:
        if not obj:
            return 0
        obj = obj.get(hop, 0) if isinstance(obj, dict) else getattr(obj, hop, 0)
    try:
        return max(0, int(obj or 0))
    except Exception:
        return 0


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except Exception:
        return 0


def _usage_get(obj: Any, name: str, default: Any = 0) -> Any:
    """Read a field from a usage object that may be a dict or an attribute object.

    The Responses API can return usage as either a typed SDK object (accessible
    via ``getattr``) or a plain ``dict`` (from JSON deserialisation).  Using
    ``getattr`` on a dict silently yields the default, zeroing out all token
    counts.  This helper normalises access so both shapes work transparently.
    """
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _usage_count(value: Any) -> int:
    """Coerce a usage counter to a non-negative integer.

    Providers occasionally emit malformed negative counters; clamp them to 0
    so a bad field cannot corrupt session accounting (#85706).
    """
    return max(0, _to_int(value))


def _first_nonzero(obj: Any, *paths: tuple[str, ...]) -> int:
    """First non-zero ``_usage_field`` across candidate paths, else 0."""
    return next((v for v in (_usage_field(obj, *path) for path in paths) if v), 0)


# Picker slugs → snapshot provider key ("openai-api" is the slug for direct
# api.openai.com). Google and Fireworks are matched by name OR host below.
_SNAPSHOT_PROVIDER_ALIASES = {
    "anthropic": "anthropic", "openai": "openai", "openai-api": "openai", "minimax": "minimax", "minimax-cn": "minimax-cn",
}
# AI Studio and Vertex host the same Gemini models (the Vertex "google/" vendor
# prefix is stripped with the rest of the path).
_GOOGLE_PROVIDER_NAMES = {"google", "gemini", "vertex", "google-gemini", "google-ai-studio", "google-vertex", "vertex-ai"}
_XAI_PROVIDER_NAMES = {"xai", "xai-api", "x-ai"}

# Discriminator key a provider sets alongside a null output count to say "this
# turn's output was never measured" rather than "it was measured at 0". This is
# the claude-bpx bridge's egress spelling (bridge/src/server.js usagePayload,
# emitted on the unknown path only).
_OUTPUT_UNKNOWN_FLAGS = ("output_tokens_unavailable",)

# Output counters, in the order the shapes are tried. A provider that sends an
# EXPLICIT null for the field it actually uses is declaring an unknown; a
# provider that simply omits the field is not (see ``_output_is_unknown``).
_OUTPUT_COUNT_KEYS = ("completion_tokens", "output_tokens")

# The one spelling of "we don't know" every usage renderer must use. Single-
# sourced so usage.ace, the MacBar and the chat cards cannot drift.
UNKNOWN_TOKENS_LABEL = "unknown"
USAGE_UNKNOWN_FIELDS = (
    "input_tokens_unknown", "output_tokens_unknown", "cache_read_tokens_unknown",
    "cache_write_tokens_unknown", "usage_unknown",
)


def _declared_null(obj: Any, key: str) -> bool:
    """True when ``key`` is a WIRE null the provider actually wrote.

    An SDK optional whose value is ``None`` only because nobody set it is not a
    declaration — pydantic records the keys that arrived on the wire in
    ``model_fields_set``, so honour that when it exists.
    """
    if not _usage_has(obj, key):
        return False
    fields = getattr(obj, "model_fields_set", None)
    if fields is not None and key not in fields:
        return False
    return _usage_get(obj, key) is None


def _bucket_is_unknown(obj: Any, keys: tuple[str, ...], flags: tuple[str, ...] = ()) -> bool:
    """Did the provider declare this bucket UNMEASURED?

    An explicit ``*_unavailable`` flag always wins. Otherwise a wire null on one
    of ``keys`` is a declaration — UNLESS a SIBLING alias in the same bucket
    carries a measured value. ``keys`` lists the aliases for ONE bucket across
    API dialects (``prompt_tokens``/``input_tokens``), and a unified provider
    schema routinely serializes the dialect it is not speaking as ``null``. A
    measured alias is proof the bucket WAS measured, so the inactive dialect's
    null must not turn a fully-measured call into an unpriceable UNKNOWN.
    """
    extra = _usage_get(obj, "model_extra", {}) or {}
    if any(_usage_get(obj, key, False) or _usage_get(extra, key, False) for key in flags):
        return True
    if not any(_declared_null(obj, key) for key in keys):
        return False
    # A present, non-null counter in the same bucket establishes measurement.
    return not any(
        _usage_has(obj, key) and _usage_get(obj, key) is not None for key in keys
    )


def _cache_bucket_is_unknown(
    locations: tuple[tuple[Any, tuple[str, ...]], ...],
    flag_obj: Any,
    flags: tuple[str, ...],
    *,
    container: Any = None,
    payload_measured: bool = False,
) -> bool:
    """Cross-location version of ``_bucket_is_unknown`` for the cache buckets.

    A cache count can arrive in EITHER of two places: inside the details
    container (``prompt_tokens_details.cached_tokens``) or as a top-level alias
    (``cache_read_input_tokens``). ``_bucket_is_unknown``'s sibling-alias
    protection only looks at keys on the SAME object, so OR-ing two independent
    calls lets a JSON-null on the dialect the provider is not speaking override
    a measured value in the other location — a unified OpenAI-compatible schema
    serialized without ``exclude_none`` emits exactly that shape, and the
    resulting ``cache_read_tokens_unknown`` escalates into
    ``total_tokens_unknown``, makes the turn unpriceable, and ``reprice_unpriced``
    never heals it.

    Same rule as ``_bucket_is_unknown``, one bucket spanning both locations:
    an explicit unavailable flag wins; otherwise a declared wire null means
    UNKNOWN only when NO location carries a measured value for this bucket.

    One further narrowing (r6 finding 4). A top-level cache alias is an
    OPTIONAL field: a request that used no caching has no cache bucket to
    report, and a unified schema serialized without ``exclude_none`` writes
    that absence as ``null``. ``{"input_tokens": 100, "output_tokens": 50,
    "cache_read_input_tokens": null}`` — the exact shape this repo's own
    Anthropic transport reads with ``... or 0`` — is therefore "no caching on
    this request", not "the cache bucket was not measured", and treating it as
    UNKNOWN escalated through ``total_tokens_unknown`` into an unpriceable
    turn whose billable buckets were measured right beside it, which
    ``reprice_unpriced`` then refused to heal. So when the rest of the payload
    IS measured and the null sits only on a top-level alias — no present
    details CONTAINER declaring a null count, no ``*_unavailable`` flag — the
    bucket is a measured zero. A null inside a present container still means
    UNKNOWN: there the provider is speaking the cache dialect and declined to
    fill in the number.
    """
    extra = _usage_get(flag_obj, "model_extra", {}) or {}
    if any(_usage_get(flag_obj, key, False) or _usage_get(extra, key, False) for key in flags):
        return True
    if not any(
        _declared_null(obj, key) for obj, keys in locations for key in keys
    ):
        return False
    if any(
        _usage_has(obj, key) and _usage_get(obj, key) is not None
        for obj, keys in locations
        for key in keys
    ):
        return False
    # r6 F4: the null is only on a top-level OPTIONAL alias, and the rest of
    # the payload was measured -> "no caching on this request", a measured
    # zero. A null inside a PRESENT details container keeps its UNKNOWN
    # meaning (the provider is speaking the cache dialect and declined to
    # supply the number), and so does any null when the payload itself is not
    # measured.
    if not payload_measured:
        return True
    container_declares_null = container is not None and any(
        _declared_null(obj, key)
        for obj, keys in locations
        if obj is container
        for key in keys
    )
    return container_declares_null


def prompt_tokens_unknown(usage: Any) -> bool:
    """Shared display rule for an input total derived from three buckets."""
    return any(bool(_usage_get(usage, key, False)) for key in (
        "input_tokens_unknown", "cache_read_tokens_unknown",
        "cache_write_tokens_unknown", "usage_unknown",
    ))


def last_call_prompt_unknown(record: Any) -> bool:
    """Was the FINAL call's prompt count unmeasured? The one gate, for every renderer.

    ``context_used`` and the ``last_cache_*`` split describe the final call
    ONLY. The turn-level ``*_unknown`` flags are absorbing (``any()`` over every
    call of the turn, ``agent/turn_finalizer.py::_rollup_turn_usage``), so they
    answer a different question and would blank a fully measured final call just
    because call #2 returned no usage (r6 finding 9).

    Two shapes reach this, and both must agree — ``plugins/blackbox/last_turn.py``
    renders a raw ``SELECT *`` dict row, ``plugins/blackbox/card.py`` renders a
    hydrated ``TurnRecord``. Duplicating the rule per renderer is how the two
    drifted in the first place (r6 round-4 finding 6: ``• Context: 0/200k 🟢``
    on the same record ``/context`` read as ``unknown``), so it lives here once.

    NULL is not False. ``plugins/blackbox/store.py`` ALTERs this column in
    without a DEFAULT, so rows written before it existed hold SQL NULL — and
    ``TurnRecord.last_call_prompt_unknown`` is typed ``bool`` but carries that
    ``None`` straight through ``_record_from_row``. A bare truth test on
    ``None`` silently asserts "the final call was measured" about every historic
    row. Those rows fall back to the turn-level flag, i.e. exactly the behaviour
    they already had before the column existed.
    """
    flag = _usage_get(record, "last_call_prompt_unknown", None)
    if flag is None:
        return prompt_tokens_unknown(record)
    return bool(flag)


# Cumulative session counters live on the agent under a ``session_`` prefix
# (agent/agent_init.py, run_agent.py) and carry ABSORBING unknown provenance:
# one unmeasured call latches the flag for the whole window.
_SESSION_FLAG_PREFIX = "session_"


def session_usage_unknown_flags(agent: Any) -> dict[str, bool]:
    """Read an agent's cumulative UNKNOWN provenance as unprefixed flags.

    Returns the same key shape ``CanonicalUsage`` uses, so the SAME display
    rules (``prompt_tokens_unknown``, ``format_token_count``) apply to a
    session-wide total as to one turn. Forking a second rule for cumulative
    figures is how the two drift; this exists so they cannot.

    An agent that predates the flags (or is a stub) reads as fully measured.
    """
    return {
        key: bool(getattr(agent, _SESSION_FLAG_PREFIX + key, False))
        for key in USAGE_UNKNOWN_FIELDS
    }


def session_total_tokens_unknown(agent: Any) -> bool:
    """True when a session-wide TOTAL is missing at least one measured term."""
    return any(session_usage_unknown_flags(agent).values())


def _usage_has(obj: Any, name: str) -> bool:
    """True when a usage object carries ``name`` at all (even as None)."""
    if isinstance(obj, dict):
        return name in obj
    return hasattr(obj, name)


def _output_is_unknown(response_usage: Any) -> bool:
    """Does this usage object declare its output count UNMEASURED?

    Two independent tells, either of which is sufficient:

    1. An explicit discriminator flag (``output_tokens_unavailable`` /
       ``unavailable``) set truthy. This is the contract the claude-bpx bridge
       egresses, and it survives the OpenAI client as ``model_extra``.
    2. A PRESENT output counter whose value is a WIRE ``None`` — and no sibling
       output alias carrying a measured value. A null the provider deliberately
       wrote is an unknown even without the flag, but a null on the dialect the
       provider is NOT speaking (``completion_tokens: null`` beside a measured
       ``output_tokens``) is just an unused field.

    An ABSENT key is NOT an unknown — providers that never speak this dialect
    (every pre-existing one) must keep normalizing to integers, and a usage
    object that simply omits ``completion_tokens`` has always meant 0 here.
    """
    if response_usage is None:
        return False
    return _bucket_is_unknown(response_usage, _OUTPUT_COUNT_KEYS, _OUTPUT_UNKNOWN_FLAGS)


def format_token_count(
    value: Any,
    *,
    unknown: bool = False,
    formatter: Any = None,
) -> str:
    """Render a token count for a human, honouring the UNKNOWN state.

    THE UNKNOWN DISPLAY RULE LIVES HERE, not in each renderer. usage.ace, the
    MacBar and the chat cards are three renderers over one usage record; an
    unmeasured turn must read the same in all three. An unknown renders
    ``UNKNOWN_TOKENS_LABEL`` — never ``0``, which is indistinguishable from a
    measured dead call.

    ``formatter`` lets a caller keep its own magnitude formatting (renderers
    differ on k/M suffixes) while still routing the unknown case through here.
    """
    if unknown:
        return UNKNOWN_TOKENS_LABEL
    if formatter is not None:
        return formatter(value)
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        n = 0
    if abs(n) >= 1_000_000:
        return f"{n // 1_000_000}M" if n % 1_000_000 == 0 else f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1_000:
        return f"{n // 1_000}k" if n % 1_000 == 0 else f"{n / 1_000:.1f}k"
    return str(n)


def verbose_token_usage_log_args(
    canonical_usage: Any, prompt_tokens: Any, completion_tokens: Any, total_tokens: Any
) -> tuple[str, str, str]:
    """(prompt, completion, total) as rendered for the verbose token-usage log.

    Extracted from ``agent/conversation_loop.py``'s ``verbose_logging`` block so
    the UNKNOWN routing is callable — and therefore testable — instead of only
    reachable by re-parsing an 8k-line module's source. This log's own
    comma-grouped vocabulary is preserved via ``formatter``; only the unknown
    case goes through the shared rule.
    """
    comma = lambda v: f"{int(v or 0):,}"
    return (
        format_token_count(
            prompt_tokens, unknown=prompt_tokens_unknown(canonical_usage), formatter=comma
        ),
        format_token_count(
            completion_tokens,
            unknown=bool(canonical_usage.output_tokens_unknown)
            or bool(canonical_usage.usage_unknown),
            formatter=comma,
        ),
        format_token_count(
            total_tokens, unknown=canonical_usage.total_tokens_unknown, formatter=comma
        ),
    )


def cache_stats_line(canonical_usage: Any, prompt_tokens: Any) -> Optional[str]:
    """The console cache-hit line for a turn, or None when there is nothing to say.

    Extracted from ``agent/conversation_loop.py``'s post-call console block.
    UNKNOWN wins over the hit-rate render: a hit percentage computed from an
    unmeasured prompt total is a fabricated measurement, so an unknown input
    reports ``unknown`` and suppresses both the ``% hit`` and ``written`` terms.

    But UNKNOWN only wins where the line would have SPOKEN. The inline code this
    replaced printed nothing at all when there was no cache activity, and this
    runs per API CALL — so an unconditional unknown branch adds one noise line
    per call for any provider that routinely omits ``usage`` (r6 finding 3).
    The discriminator is ``usage_unknown`` ALONE: it means the call carried NO
    usage payload at all, so there is no cache-specific fact to report and the
    turn card already says the turn is unmeasured. Every narrower unknown is
    still news and still prints ``unknown`` — a present payload that declares
    its prompt unmeasured, a null cache bucket inside a present container, or
    measured cache counts beside an unmeasured prompt total. In those cases the
    percentage that would otherwise print is the fabrication being refused.
    """
    cached = canonical_usage.cache_read_tokens
    written = canonical_usage.cache_write_tokens
    if _usage_get(canonical_usage, "usage_unknown", False):
        return None
    if prompt_tokens_unknown(canonical_usage):
        return f"💾 Cache: {format_token_count(None, unknown=True)}"
    if not (cached or written):
        return None
    prompt = int(prompt_tokens or 0)
    hit_pct = (cached / prompt * 100) if prompt > 0 else 0
    return (
        f"💾 Cache: {cached:,}/{prompt:,} tokens "
        f"({hit_pct:.0f}% hit, {written:,} written)"
    )


def _is_named_endpoint(provider_name: str) -> bool:
    """A provider name that is no built-in's id: the key of a configured custom entry. A built-in's alias
    (``solar``) counts as one, as at dispatch: only the id shadows an entry. Reads no config."""
    from hermes_cli.auth import PROVIDER_REGISTRY

    return bool(provider_name) and getattr(PROVIDER_REGISTRY.get(provider_name), "id", None) != provider_name


def resolve_billing_route(
    model_name: str, provider: Optional[str] = None, base_url: Optional[str] = None
) -> BillingRoute:
    provider_name = (provider or "").strip().lower()
    base = (base_url or "").strip().lower()
    model = (model_name or "").strip()
    # A slot name (``sol``, ``cpa/sol``) is priced as the id it resolves to; a recorded slot turn
    # heals on the next reprice. Literal ids and a missing view pass through.
    from hermes_cli.model_registry import slot_resolve
    _resolved, _slot = slot_resolve(model)
    if _slot:
        model = str(_resolved)
        if "/" in model and model.split("/", 1)[0].lower() == provider_name:
            model = model.split("/", 1)[1]  # ``cpa/sol`` on provider cpa: the lane is the provider
    if not provider_name and "/" in model:
        inferred_provider, bare_model = model.split("/", 1)
        if inferred_provider in {"anthropic", "openai", "google"}:
            provider_name = inferred_provider
            model = bare_model

    url = base_url or ""
    # Fireworks ids look like accounts/fireworks/models/<name>; keys use <name>.
    # Every other snapshot provider keys on the last path segment as well.
    bare = model.split("/")[-1]

    def host(name: str) -> bool:
        return base_url_host_matches(url, name)

    # Unwrap a delegated custom LANE (``custom:<name>``) whose registered name is
    # a known notional backend down to that bare backend name, so every notional
    # branch below applies to it unchanged. Purely an alias step — a lane that is
    # not notional (custom:together.ai, custom:my-local-server) is left as-is and
    # still falls through to the {"custom", "local"} branch at the bottom.
    _notional_lane = _resolve_notional_custom_lane(provider_name, url)
    if _notional_lane:
        provider_name = _notional_lane

    # Multi-vendor proxy lane (cpa + aliases): re-route to the single-vendor
    # notional lane of the SERVED model's vendor, so a cpa turn prices exactly
    # like kimi-oauth / openai-codex / xai-oauth would. An unrecognised vendor
    # stays unknown rather than borrowing another vendor's rates.
    if provider_name in NOTIONAL_PROXY_PROVIDERS:
        _proxy_vendor = _infer_vendor_from_model(model.split("/")[-1])
        _pricing_lane = _PROXY_VENDOR_PRICING_LANE.get(_proxy_vendor or "")
        if _pricing_lane is None:
            return BillingRoute(provider=provider_name, model=model.split("/")[-1], base_url=base_url or "", billing_mode="unknown")
        provider_name = _pricing_lane

    # Notional pricing for local subscription proxies/bridges that front the
    # Anthropic API (Claude Code OAuth billing, tailnet failovers, etc.). The
    # marginal cash cost is $0 (covered by a flat subscription), but for fleet
    # cost *visibility* we price these at official Anthropic API rates and label
    # the result "estimated" so /cost cards, top, and session rollups carry
    # meaningful numbers. See NOTIONAL_ANTHROPIC_PROVIDERS.
    if is_notional_anthropic_provider(provider_name):
        return BillingRoute(
            provider="anthropic",
            model=model.split("/")[-1],
            base_url=base_url or "",
            billing_mode="official_docs_snapshot",
        )

    # Notional pricing for the xAI Grok OAuth provider (xai-oauth). Marginal cash
    # cost is $0 (flat SuperGrok / X Premium+ sub), but for cost *visibility* we
    # price its Grok turns at xAI's official API rates (status "estimated").
    # Single-vendor: everything behind it is an xAI Grok model, so route to the
    # fixed "xai" vendor. The metered direct-API provider ("xai", api.x.ai) hits
    # the SAME snapshot entries just below and bills real dollars.
    if is_notional_xai_provider(provider_name):
        return BillingRoute(
            provider="xai",
            model=model.split("/")[-1],
            base_url=base_url or "",
            billing_mode="official_docs_snapshot",
        )

    # Notional pricing for ChatGPT-subscription Codex routes. Marginal cash cost
    # is $0, but for cost *visibility* we resolve to the underlying OpenAI model
    # and price it from the live OpenRouter catalog (status "estimated"). The
    # OpenRouter catalog lists base + dated families (gpt-5.5, gpt-5.3-codex,
    # ...) but not every "-codex" variant (e.g. gpt-5.5-codex is absent while
    # gpt-5.5 is present), so _normalize_codex_model_name() strips a trailing
    # "-codex" as a fallback when the exact id is missing.
    if (
        provider_name in NOTIONAL_MOONSHOT_PROVIDERS
        and _infer_vendor_from_model(model.split("/")[-1]) == "moonshotai"
    ):
        return BillingRoute(
            provider="moonshotai",
            model=_normalize_kimi_membership_model(model),
            base_url=base_url or "",
            billing_mode="official_docs_snapshot",
        )
    if provider_name in NOTIONAL_OPENROUTER_PROVIDERS:
        return BillingRoute(
            provider="openrouter",
            model=model.split("/")[-1],
            base_url=base_url or "",
            billing_mode="official_models_api",
        )
    if provider_name == "openai-codex":
        return BillingRoute(provider="openai-codex", model=model, base_url=url, billing_mode="subscription_included")
    if provider_name == "openrouter" or host("openrouter.ai"):
        return BillingRoute(provider="openrouter", model=model, base_url=url, billing_mode="official_models_api")
    if provider_name == "nous" or host("inference-api.nousresearch.com"):
        return BillingRoute(provider="nous", model=model, base_url=base_url or _NOUS_DEFAULT_BASE_URL, billing_mode="official_models_api")
    snapshot_provider = _SNAPSHOT_PROVIDER_ALIASES.get(provider_name)
    if snapshot_provider is None:
        if (
            provider_name in _GOOGLE_PROVIDER_NAMES
            or host("aiplatform.googleapis.com") or host("generativelanguage.googleapis.com")
        ):
            snapshot_provider = "google"
        elif provider_name == "fireworks" or host("api.fireworks.ai"):
            snapshot_provider = "fireworks"
        # Metered direct xAI API (api.x.ai, XAI_API_KEY). Bills real dollars; prices
        # from the same official-docs Grok snapshot as the notional xai-oauth relay.
        elif provider_name in _XAI_PROVIDER_NAMES or host("api.x.ai"):
            snapshot_provider = "xai"
        # Refuseless (t_93bc04af): by base-URL host; by name only when no URL was recorded (Prism db59d3c313ac).
        elif host("api.refuseless.com") or (not url and provider_name in {"refuseless", "custom:refuseless"}):
            snapshot_provider = "refuseless"
    if snapshot_provider:
        if snapshot_provider == "openai" and (not url or host("api.openai.com")):
            bare = strip_codex_context_variant_suffix(bare)
        return BillingRoute(provider=snapshot_provider, model=bare, base_url=url, billing_mode="official_docs_snapshot")
    # A named custom endpoint serves its own ids: ``tenant/model`` is the id its tariff lists (Prism eb353e094b06).
    if provider_name in {"custom", "local"} or _is_named_endpoint(provider_name) or (base and base_url_hostname(base) in ("localhost", "127.0.0.1")):
        return BillingRoute(provider=provider_name or "custom", model=model, base_url=url, billing_mode="unknown")
    return BillingRoute(provider=provider_name or "unknown", model=bare if model else "", base_url=url, billing_mode="unknown")


_BEDROCK_REGION_PREFIXES = ("global.", "us.", "eu.", "apac.", "ap.", "au.", "jp.", "ca.", "sa.", "me.", "af.")
# Bedrock ids end in documented date/revision/profile components (``-20250514-v1:0``).
_BEDROCK_TRAILERS = (r":\d+$", r"-v\d+$", r"-\d{8}$")


def _strip_prefix(name: str, prefixes: tuple[str, ...]) -> str:
    """Drop the first matching prefix (at most one), else return ``name`` unchanged."""
    return next((name[len(p):] for p in prefixes if name.startswith(p)), name)


def _normalize_bedrock_model_name(model: str) -> str:
    """Bare foundation-model id: strip the cross-region inference-profile scope
    (``us.``/``global.``/...), map dotted versions (``4.7`` → ``4-7``), then
    strip the trailing date/revision/profile components."""
    name = re.sub(r"(\d+)\.(\d+)", r"\1-\2", _strip_prefix(model.lower().strip(), _BEDROCK_REGION_PREFIXES))
    for pattern in _BEDROCK_TRAILERS:
        name = re.sub(pattern, "", name)
    return name


def _normalize_anthropic_model_name(model: str) -> str:
    """Strip an ``anthropic/`` prefix and map dotted versions (4.7 → 4-7)."""
    return re.sub(r"(\d+)\.(\d+)", r"\1-\2", _strip_prefix(model.lower().strip(), ("anthropic/",)))


# Anthropic dot-notation (opus-4.7) and Bedrock region-prefixed ids need
# normalizing before a second lookup.
_MODEL_NORMALIZERS = {"anthropic": _normalize_anthropic_model_name, "bedrock": _normalize_bedrock_model_name}


# Trailing 8-digit release-date suffix on a NEW-scheme Anthropic model id, e.g.
# claude-haiku-4-5-20251001 → the dated alias of claude-haiku-4-5. Anchored to
# the end and require a preceding "-N" version segment so we only strip a date
# that was APPENDED to an already-versioned name — never the canonical OLD-scheme
# ids whose date IS part of the name (claude-3-5-haiku-20241022, where stripping
# would land on the non-existent claude-3-5-haiku). Used ONLY as a last-resort
# snapshot fallback, after direct + dot-normalized lookups, so a real dated entry
# always wins.
_ANTHROPIC_DATED_SUFFIX_RE = re.compile(r"^(claude-.*-\d+-\d+)-\d{8}$")


def _strip_anthropic_release_date(name: str) -> Optional[str]:
    """Strip a trailing -YYYYMMDD appended to a versioned new-scheme name.

    claude-haiku-4-5-20251001 → claude-haiku-4-5 ; claude-opus-4-8-20260115 →
    claude-opus-4-8. Returns None when there is no such suffix to strip (incl.
    the old-scheme claude-3-5-haiku-20241022, which lacks the -N-N version tail
    before the date and so is left intact for its own direct entry).
    """
    m = _ANTHROPIC_DATED_SUFFIX_RE.match(name)
    return m.group(1) if m else None


# Trailing reasoning-effort tier the gemini-bridge appends to a Gemini id
# (agy's "(Low|Medium|High)" display suffix, slugged: gemini-3.8-flash-low).
# CLIProxyAPI's Antigravity registry also uses -minimal and -extra-low
# (gemini-3.5-flash-extra-low = "Gemini 3.5 Flash (Low)"). Non-greedy so the
# two-word tier is stripped whole, not as "-low" off "gemini-3.5-flash-extra".
_GEMINI_EFFORT_SUFFIX_RE = re.compile(
    r"^(gemini-.+?)-(?:extra-low|minimal|low|medium|high)$"
)

# Antigravity ids (CLIProxyAPI internal/registry/models/models.json,
# "antigravity" section, read at ANG-Ventures/CLIProxyAPI@684e390c) that do not
# carry the Google API id. Mapped by the registry's display_name.
_ANTIGRAVITY_GEMINI_ALIASES = {
    "gemini-3-flash": "gemini-3-flash-preview",  # "Gemini 3 Flash"
    "gemini-3-flash-agent": "gemini-3.5-flash",  # "Gemini 3.5 Flash (High)"
    "gemini-pro-agent": "gemini-3.1-pro",  # "Gemini 3.1 Pro (High)"
}


# gemini-bridge model slugs that carry no "gemini-" prefix, mapped to the Google
# row they serve. bridge docs/http/limits.md: "Orchestrator (Argon)", id
# gemini-pro-orchestrator-argon, slug orchestrator-argon (t_5f7001d0).
_GEMINI_BRIDGE_SLUG_ALIASES = {
    "orchestrator-argon": "gemini-4-argon",
}


def _strip_gemini_effort_suffix(name: str) -> Optional[str]:
    """gemini-3.8-flash-medium → gemini-3.8-flash; None when there is no suffix."""
    m = _GEMINI_EFFORT_SUFFIX_RE.match(name)
    return m.group(1) if m else None


def _infer_vendor_from_model(model: str) -> Optional[str]:
    """Infer the pricing vendor from an unambiguous model-id prefix (M1, SPEC §5B).

    Assumes these prefixes are vendor-EXCLUSIVE (true 2026-06-30): a future prefix
    collision (a non-Anthropic ``claude-*``, etc.) must revisit this map — see
    SPEC INV-2/RR-1. Used ONLY as a last-resort pricing fallback in
    ``_lookup_official_docs_pricing`` — a real ``(provider, model)`` entry always
    wins first, so this never overrides a specific price. Returns None when the id
    names no known vendor.
    """
    name = (model or "").lower().strip()
    if name.startswith("claude-"):
        return "anthropic"
    if name.startswith(("gpt-", "codex-")) or re.fullmatch(r"o[1-9][a-z0-9.\-]*", name):
        return "openai"
    if name.startswith("gemini-"):
        return "google"
    if name.startswith("grok-"):
        return "xai"
    # Kimi / Moonshot: public ids (kimi-k3, kimi-for-coding) and the membership
    # ids Kimi Code serves (k3, k3-256k). The ONE model->vendor map shared by the
    # native kimi-oauth lane and the multi-vendor cpa proxy lane (t_d59c7936).
    if name.startswith("kimi-") or name == "k3" or name.startswith("k3-"):
        return "moonshotai"
    return None


def _lookup_official_docs_pricing(route: BillingRoute) -> Optional[PricingEntry]:
    """Resolve a route to a static official-docs pricing entry, most-specific first.

    Lookup precedence (first hit wins, so a more-specific entry never loses to a
    fallback): exact ``(provider, model)`` → for Anthropic, the dot-normalized
    name (e.g. ``opus-4.7`` → ``opus-4-7``) → then the date-stripped base of a
    versioned new-scheme id (``claude-haiku-4-5-20251001`` → ``claude-haiku-4-5``).
    Returns None when no entry matches at any tier.
    """
    model = route.model.lower()
    entry = _OFFICIAL_DOCS_PRICING.get((route.provider, model))
    if entry:
        return entry
    # Try normalized name for Anthropic (handles dot-notation like opus-4.7)
    if route.provider == "anthropic":
        normalized = _normalize_anthropic_model_name(model)
        if normalized != model:
            entry = _OFFICIAL_DOCS_PRICING.get((route.provider, normalized))
            if entry:
                return entry
        # Last-resort: strip a trailing -YYYYMMDD release date appended to a
        # versioned new-scheme id and retry on the base (claude-haiku-4-5-
        # 20251001 → claude-haiku-4-5). Runs AFTER direct + dot-normalized so a
        # real dated entry (e.g. claude-3-5-haiku-20241022) always wins on its
        # own key. Fixes the dated-Haiku unpriced gap (audit 2026-06-17).
        base = _strip_anthropic_release_date(normalized)
        if base and base != normalized:
            entry = _OFFICIAL_DOCS_PRICING.get((route.provider, base))
            if entry:
                return entry
    # Google ids from the gemini-bridge carry the agy reasoning-effort tier as a
    # suffix (gemini-3.8-flash-low, gemini-3.1-pro-high). Effort is not a SKU:
    # Google bills thinking tokens at the model's output rate, so retry on the
    # base id. Runs after the direct lookup, so a real "-high" SKU would win.
    if route.provider == "google":
        base = _strip_gemini_effort_suffix(model)
        if base:
            entry = _OFFICIAL_DOCS_PRICING.get((route.provider, base))
            if entry:
                return entry
        alias = _ANTIGRAVITY_GEMINI_ALIASES.get(base or model)
        if alias:
            entry = _OFFICIAL_DOCS_PRICING.get((route.provider, alias))
            if entry:
                return entry
    # Bedrock cross-region inference profiles carry a region prefix
    # (us./global./eu./...) that the bare pricing keys don't have.
    if route.provider == "bedrock":
        normalized = _normalize_bedrock_model_name(model)
        if normalized != model:
            entry = _OFFICIAL_DOCS_PRICING.get((route.provider, normalized))
            if entry:
                return entry
    # LAST-RESORT vendor fallback (M1, SPEC §5B): the (provider, model) is unpriced
    # at every specific tier above, but the model id unambiguously names a vendor.
    # Retry the WHOLE tiered lookup under that vendor as provider. ONE hop only:
    # guarded by ``vendor != route.provider`` so the inner call (provider == vendor)
    # cannot re-infer-and-recurse (RC-5 termination). Fixes Class A (openai/claude-*)
    # and every future proxy/bridge lane with a vendor-named model.
    if route.provider == "gemini-bridge":
        served = _GEMINI_BRIDGE_SLUG_ALIASES.get((route.model or "").lower().strip())
        if served:
            return _OFFICIAL_DOCS_PRICING.get(("google", served))
    # Refuseless bills its own tariff, not the model vendor's: an unlisted id stays unpriced.
    if route.provider == "refuseless":
        return None
    vendor = _infer_vendor_from_model(route.model)
    if vendor and vendor != route.provider:
        return _lookup_official_docs_pricing(
            BillingRoute(
                provider=vendor,
                # Kimi Code membership ids (k3, k3-256k) name the one kimi-k3 row,
                # same as the notional kimi lanes (cpa/k3 was unpriced, t_a0cdc01a).
                model=(
                    _normalize_kimi_membership_model(route.model)
                    if vendor == "moonshotai"
                    else route.model
                ),
                base_url=route.base_url,
                billing_mode=route.billing_mode,
            )
        )
    return None


def with_served_service_tier(usage: CanonicalUsage, response: Any) -> CanonicalUsage:
    """``usage`` with the response's served ``service_tier`` folded into ``raw_usage``. OpenAI reports
    the tier on the response, not inside ``usage``, and pricing reads it from ``raw_usage``."""
    tier = getattr(response, "service_tier", None)
    if not isinstance(tier, str) or not tier.strip():
        return usage
    return replace(usage, raw_usage={**(usage.raw_usage or {}), "service_tier": tier.strip().lower()})


def _served_openai_tier(usage: CanonicalUsage) -> Optional[str]:
    return usage.raw_usage.get("service_tier") if isinstance(usage.raw_usage, dict) else None


def _openai_served_tier_entry(model: str, tier: Optional[str], at: Optional[datetime] = None) -> Optional[PricingEntry]:
    """The row for the tier OpenAI reports it SERVED: Ultrafast (dated rows: GPT-6.2's launch discount expires
    2027-03-01 Pacific), or GPT-6.2 Priority at 2x Standard. ``at``: the turn's own time; None = now."""
    if tier == "ultrafast":
        return _effective_pricing_entry(_OPENAI_ULTRAFAST_PRICING.get(model), at)
    if tier != "priority" or model not in GPT62_MODEL_IDS:
        return None
    entry = _effective_pricing_entry(_OFFICIAL_DOCS_PRICING[("openai", model)], at)
    return replace(entry, pricing_version=f"{entry.pricing_version}-priority-2x", **{
        field.name: value * 2 for field in fields(PricingEntry)
        if "cost_per_million" in field.name and (value := getattr(entry, field.name)) is not None})


def _served_fast(usage: CanonicalUsage) -> bool:
    """Anthropic names the speed that served a fast-mode request in ``usage.speed``."""
    return isinstance(usage.raw_usage, dict) and usage.raw_usage.get("speed") == "fast"


def _anthropic_fast_mode_entry(model: str) -> Optional[PricingEntry]:
    name = model.lower()
    return _ANTHROPIC_FAST_MODE_PRICING.get(name) or _ANTHROPIC_FAST_MODE_PRICING.get(
        _normalize_anthropic_model_name(name))


def _normalize_codex_model_name(model: str) -> Optional[str]:
    """Map a Codex model id to its underlying OpenAI catalog id when they differ.

    OpenRouter lists base/dated OpenAI families (gpt-5.5, gpt-5.3-codex, ...) but
    not every "-codex" variant. When an exact id is missing we strip a trailing
    "-codex" segment so e.g. gpt-5.5-codex falls back to gpt-5.5. Returns None if
    no normalization applies (i.e. the name has no "-codex" suffix to strip).
    """
    name = model.lower().strip()
    if name.endswith("-codex"):
        return name[: -len("-codex")]
    return None


# --- External (dynamic-catalog) pricing sources ------------------------------
#
# For models NOT in the curated _OFFICIAL_DOCS_PRICING snapshot (e.g. the
# gpt-5.x family behind the openai-codex notional relay), price falls back to a
# live external catalog. Historically this was OpenRouter's models API only.
# It is now a CONFIGURABLE source (config.yaml `pricing.external_source`),
# defaulting to models.dev — a git-backed registry that already powers the
# fleet's context-window resolution and carries per-million cost fields. The
# curated snapshot ALWAYS takes precedence over any external source (see
# get_pricing_entry): the snapshot encodes deliberate corrections a live
# catalog can't know — most importantly the list-price-not-intro-promo rule
# (e.g. Sonnet 5's standing $3/$15, where models.dev/OpenRouter track the
# temporary $2/$10 intro rate and would under-bill once the promo lapses).

_VALID_PRICING_SOURCES = ("models_dev", "openrouter")
_DEFAULT_PRICING_SOURCE = "models_dev"


def _pricing_source_order() -> tuple:
    """Resolve the external pricing-source preference order from config.yaml.

    Reads `pricing.external_source` (default 'models_dev'). Returns a tuple with
    the configured primary first and the other valid source(s) after it as
    automatic fallback, so a model missing from the primary catalog still
    resolves from the secondary. Any unrecognized/missing value degrades to the
    default order (never raises — pricing must not break a turn).
    """
    primary = _DEFAULT_PRICING_SOURCE
    try:
        from hermes_cli.config import load_config

        cfg = load_config() or {}
        pricing_cfg = cfg.get("pricing")
        if isinstance(pricing_cfg, dict):
            candidate = pricing_cfg.get("external_source")
            if isinstance(candidate, str) and candidate.strip().lower() in _VALID_PRICING_SOURCES:
                primary = candidate.strip().lower()
    except Exception:
        primary = _DEFAULT_PRICING_SOURCE
    # Primary first, then the remaining valid sources as ordered fallback.
    return (primary, *[s for s in _VALID_PRICING_SOURCES if s != primary])


def _models_dev_pricing_entry(route: BillingRoute) -> Optional[PricingEntry]:
    """Build a PricingEntry from the models.dev registry cost block.

    models.dev stores cost already in per-million USD, so (unlike the OpenRouter
    path) no per-token→per-million conversion is applied. Resolution mirrors the
    context-window path: try the model's mapped provider first, then a
    cross-provider scan (for aggregator ids that belong to no single mapped
    provider). Returns None if models.dev has no usable cost for the id.
    """
    from agent.models_dev import (
        lookup_models_dev_pricing,
        lookup_models_dev_pricing_any_provider,
    )

    cost = lookup_models_dev_pricing(route.provider, route.model)
    if cost is None:
        cost = lookup_models_dev_pricing_any_provider(route.model)
    if cost is None:
        # "-codex" variant absent → price the stripped base model id.
        fallback = _normalize_codex_model_name(route.model)
        if fallback:
            cost = lookup_models_dev_pricing_any_provider(fallback)
    if cost is None:
        return None

    inp = _to_decimal(cost.get("input"))
    out = _to_decimal(cost.get("output"))
    if inp is None and out is None:
        return None
    cache_read = _to_decimal(cost.get("cache_read"))
    cache_write = _to_decimal(cost.get("cache_write"))
    return PricingEntry(
        input_cost_per_million=inp,
        output_cost_per_million=out,
        cache_read_cost_per_million=cache_read,
        cache_write_cost_per_million=cache_write,
        request_cost=None,
        source="provider_models_api",
        source_url="https://models.dev/api.json",
        pricing_version="models-dev-api",
        fetched_at=_UTC_NOW(),
    )


def _openrouter_pricing_entry(route: BillingRoute) -> Optional[PricingEntry]:
    metadata = fetch_model_metadata()
    entry = _pricing_entry_from_metadata(
        metadata,
        route.model,
        source_url="https://openrouter.ai/docs/api/api-reference/models/get-models",
        pricing_version="openrouter-models-api",
    )
    if entry is not None:
        return entry
    # Fallback: a "-codex" variant absent from the catalog → price the base model.
    fallback = _normalize_codex_model_name(route.model)
    if fallback:
        return _pricing_entry_from_metadata(
            metadata,
            fallback,
            source_url="https://openrouter.ai/docs/api/api-reference/models/get-models",
            pricing_version="openrouter-models-api",
        )
    return None


# Dispatch table: pricing-source name → entry builder.
_PRICING_SOURCE_BUILDERS = {
    "models_dev": _models_dev_pricing_entry,
    "openrouter": _openrouter_pricing_entry,
}


def _external_pricing_entry(route: BillingRoute) -> Optional[PricingEntry]:
    """Price a route from the configured external catalog(s).

    Tries the config-selected primary source (default models.dev), then the
    other valid source as fallback, so a model absent from the primary catalog
    still resolves. This is ONLY consulted after the curated snapshot has
    missed (see get_pricing_entry), so the snapshot's deliberate corrections
    always win. Never raises.
    """
    for source in _pricing_source_order():
        builder = _PRICING_SOURCE_BUILDERS.get(source)
        if builder is None:
            continue
        try:
            entry = builder(route)
        except Exception:
            entry = None
        if entry is not None:
            return entry
    return None


def _pricing_entry_from_metadata(
    metadata: dict[str, dict[str, Any]], model_id: str, *, source_url: str, pricing_version: str,
    rejected: Optional[set[str]] = None,  # filled with the rates the listing declares as varying
) -> Optional[PricingEntry]:
    if model_id not in metadata:
        return None
    pricing = metadata[model_id].get("pricing")
    if not isinstance(pricing, Mapping):  # catalogs cache ``pricing`` verbatim; a non-object is no price
        pricing = {}
    rejected = set() if rejected is None else rejected

    def rate(key: str, *aliases: str) -> Optional[Decimal]:
        raw = pricing.get(key)
        for alias in aliases:  # alias chain is truthiness-based (``a or b or c``)
            raw = raw or pricing.get(alias)
        value = _to_decimal(raw)
        # A negative rate is a "pricing varies" sentinel (OpenRouter publishes "-1" for
        # openrouter/auto), not a price: priced through, it books huge negative session costs.
        # NaN raises in the cost sum and Infinity books an infinite cost, so neither is a price.
        if value is not None and (not value.is_finite() or value < 0):
            logger.debug("Ignoring unusable %s rate %s for %s (variable-pricing sentinel)", key, raw, model_id)
            rejected.add(key)
            return None
        return value

    def per_million(key: str, *aliases: str) -> Optional[Decimal]:
        value = rate(key, *aliases)
        return None if value is None else value * _ONE_MILLION

    prompt = per_million("prompt")
    completion = per_million("completion")
    request = rate("request")
    # A missing request rate means "no per-request fee"; a sentinel one means the fee is unknown,
    # and dropping it would under-count, so the whole entry is unknown.
    if "request" in rejected or (prompt is None and completion is None and request is None):
        return None
    return PricingEntry(
        input_cost_per_million=prompt, output_cost_per_million=completion,
        cache_read_cost_per_million=per_million("cache_read", "cached_prompt", "input_cache_read"),
        cache_write_cost_per_million=per_million("cache_write", "cache_creation", "input_cache_write"),
        cache_write_1h_cost_per_million=per_million("cache_write_1h", "input_cache_write_1h"),
        request_cost=request, source="provider_models_api", source_url=source_url,
        pricing_version=pricing_version, fetched_at=_UTC_NOW(),
    )


def _trusted_models_dev_pricing_entry(route: BillingRoute) -> Optional[PricingEntry]:
    """models.dev list price for a direct first-party route (see ``_MODELS_DEV_DIRECT_HOSTS``)."""
    domain = _MODELS_DEV_DIRECT_HOSTS.get(route.provider)
    if not domain or not route.model:
        return None
    if route.base_url:
        scheme, host, port = base_url_origin(route.base_url)
        if (scheme, port) != ("https", 443) or not (host == domain or host.endswith("." + domain)):
            return None
    from agent.models_dev import get_model_info

    model_info = get_model_info(route.provider, route.model)
    if model_info is None or not model_info.has_cost_data():
        return None
    return PricingEntry(
        input_cost_per_million=_to_decimal(model_info.cost_input),
        output_cost_per_million=_to_decimal(model_info.cost_output),
        cache_read_cost_per_million=_to_decimal(model_info.cost_cache_read),
        cache_write_cost_per_million=_to_decimal(model_info.cost_cache_write),
        source="provider_models_api", source_url="https://models.dev", pricing_version="models.dev",
        fetched_at=_UTC_NOW(),
    )


def _is_unpriced_proxy_route(route: BillingRoute) -> bool:
    """True for a proxy-lane route whose served vendor has no pricing lane.

    ``resolve_billing_route`` re-routes a proxy turn to its vendor's notional
    lane (``_PROXY_VENDOR_PRICING_LANE``); a route still carrying the proxy's
    own provider name is one it refused. Such a turn must stay unpriced: the
    M1 vendor fallback in ``_lookup_official_docs_pricing`` would otherwise
    price e.g. ``claude-*`` via ``cpa`` at Anthropic rates the proxy has no
    lane for.
    """
    return route.provider in NOTIONAL_PROXY_PROVIDERS


def _effective_pricing_entry(
    entry: Optional[PricingEntry], now: Optional[datetime] = None
) -> Optional[PricingEntry]:
    """Follow an entry's announced rate changes that have taken effect by ``now``."""
    when = now or _UTC_NOW()
    while (
        entry is not None
        and entry.superseded_at is not None
        and entry.superseded_by is not None
        and when >= entry.superseded_at
    ):
        entry = entry.superseded_by
    return entry


def _registry_pricing_entry(route: BillingRoute) -> Optional[PricingEntry]:
    """Slot aliases P7 (t_efde9d1a): the registry row's price (config/model-meta.json), read
    before the built-in snapshot tables; None (no view, no row, no input+output) falls back."""
    from hermes_cli.model_registry import registry_pricing

    rates = registry_pricing(route.model, route.provider)
    if rates is None:
        return None

    def rate(key: str) -> Optional[Decimal]:
        return Decimal(rates[key]) if key in rates else None

    threshold = rates.get("tier_threshold_tokens")
    return PricingEntry(
        input_cost_per_million=Decimal(rates["input"]),
        output_cost_per_million=Decimal(rates["output"]),
        cache_read_cost_per_million=rate("cache_read"),
        cache_write_cost_per_million=rate("cache_write"),
        source="official_docs_snapshot",
        pricing_version="model-registry",
        # pricing.tiers (one-row rollout PR2, t_7864c5a1): the same whole-request tier as a built-in entry.
        tier_threshold_tokens=int(threshold) if threshold is not None else None,
        input_cost_per_million_above=rate("input_above"),
        output_cost_per_million_above=rate("output_above"),
        cache_read_cost_per_million_above=rate("cache_read_above"),
        cache_write_cost_per_million_above=rate("cache_write_above"),
    )


def _vendor_named_pricing_entry(route: BillingRoute) -> Optional[PricingEntry]:
    """The vendor's rate for a ``vendor/model`` id (``moonshotai/Kimi-K2.7-Code``) on a remote named custom endpoint
    that lists no price. ``acct/claude-...`` names no vendor; a route with no address (a reprice) may be localhost."""
    from hermes_cli.model_normalize import detect_vendor

    prefix, _, bare = route.model.partition("/")
    vendor = _infer_vendor_from_model(bare) or detect_vendor(bare)  # the first spells it as the snapshot is keyed
    local = route.provider in {"custom", "local"} or not (host := base_url_hostname(route.base_url)) or is_loopback_host(host)
    if route.billing_mode != "unknown" or local or "/" in bare or {"x-ai": "xai"}.get(prefix.lower(), prefix.lower()) != vendor:
        return None
    route = replace(route, provider=vendor, model=_normalize_kimi_membership_model(bare) if vendor == "moonshotai" else bare)
    return _registry_pricing_entry(route) or _lookup_official_docs_pricing(route)


def get_pricing_entry(
    model_name: str, provider: Optional[str] = None, base_url: Optional[str] = None,
    api_key: Optional[str] = None, at: Optional[datetime] = None,
) -> Optional[PricingEntry]:
    """``at``: the time the rate must be in force (a historical turn's own time); None = now."""
    return _effective_pricing_entry(
        _resolve_pricing_entry(model_name, provider, base_url, api_key), at
    )


def _resolve_pricing_entry(
    model_name: str, provider: Optional[str] = None, base_url: Optional[str] = None, api_key: Optional[str] = None,
) -> Optional[PricingEntry]:
    route = resolve_billing_route(model_name, provider=provider, base_url=base_url)
    if _is_unpriced_proxy_route(route):
        return None
    if route.billing_mode == "subscription_included":
        return _INCLUDED_ENTRY
    # The registry row (config/model-meta.json) replaces the built-in snapshot tables only. On a
    # metered relay route the relay's configured tariff wins over it, and the row prices the id
    # when that lookup has nothing (Prism df9e5fd55d0d, Apollo 2026-11-20).
    registry_entry = _registry_pricing_entry(route)
    if route.provider == "openrouter":
        if registry_entry is not None:
            return _external_pricing_entry(route) or registry_entry
        # Curated snapshot before the external catalog (_external_pricing_entry): catalogs lag a launch, and
        # gpt-6-astra (2026-09-04) booked $0 on every turn while its snapshot row sat unused.
        snapshot = _OFFICIAL_DOCS_PRICING.get(("openrouter", route.model.lower()))
        if snapshot is not None:
            return snapshot
        snapshot = _lookup_official_docs_pricing(
            BillingRoute(
                provider="openai",
                model=route.model,
                base_url=route.base_url,
                billing_mode="official_docs_snapshot",
            )
        )
        if snapshot is not None:
            return snapshot
        return _external_pricing_entry(route)

    if registry_entry is not None:
        return registry_entry
    bundled_entry = _lookup_official_docs_pricing(route)
    if bundled_entry:
        return bundled_entry
    varies: set[str] = set()
    if route.base_url:
        from agent.fork_ext.relay_headers import naming_route
        with naming_route(route.provider, base_url=route.base_url):
            entry = _pricing_entry_from_metadata(
                fetch_endpoint_model_metadata(route.base_url, api_key=api_key or ""), route.model,
                source_url=f"{route.base_url.rstrip('/')}/models", pricing_version="openai-compatible-models-api", rejected=varies)
        if entry:
            return entry
    return _trusted_models_dev_pricing_entry(route) or (None if varies else _vendor_named_pricing_entry(route))


# Usage-field candidate paths per API shape: (input/prompt total, output, cache
# read, cache write); the first non-zero path wins.
_ANTHROPIC_USAGE_SHAPE = (
    (("input_tokens",),), (("output_tokens",),), (("cache_read_input_tokens",),), (("cache_creation_input_tokens",),)
)
# OpenAI's documented GPT-5.6+ field is `cache_write_tokens` (billed at 1.25x);
# `cache_creation_tokens` is a fallback for older endpoints.
_CODEX_USAGE_SHAPE = (
    (("input_tokens",),), (("output_tokens",),), (("input_tokens_details", "cached_tokens"),),
    (("input_tokens_details", "cache_write_tokens"), ("input_tokens_details", "cache_creation_tokens")),
)
# OpenAI-style names first, then Anthropic-style: local OpenAI-compatible
# servers (e.g. mlx_vlm.server) emit input_tokens/output_tokens and the OpenAI
# client preserves them as extra attributes. Cache reads: nested OpenAI shape,
# then Anthropic-style top-level fields exposed by proxies routing Claude
# (OpenRouter, Vercel AI Gateway, Cline), then DeepSeek's prompt_cache_hit_tokens,
# then Kimi/Moonshot's cached_tokens — without these, direct sessions show 0
# hits and bill hits at the full input rate.
_CHAT_USAGE_SHAPE = (
    (("prompt_tokens",), ("input_tokens",)),
    (("completion_tokens",), ("output_tokens",)),
    (("prompt_tokens_details", "cached_tokens"), ("cache_read_input_tokens",), ("prompt_cache_hit_tokens",), ("cached_tokens",)),
    (("prompt_tokens_details", "cache_write_tokens"), ("prompt_tokens_details", "cache_creation_tokens"),
     ("prompt_tokens_details", "cache_creation_input_tokens"), ("cache_creation_input_tokens",), ("cache_write_tokens",)),
)


def is_known_model(
    model_name: str,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> bool:
    """True when this (model, provider) resolves to a rate we can price OFFLINE.

    Public, cheap, network-free membership probe over the static pricing
    snapshot — the supported way to ask "do we have a rate for this model?"
    without reaching into the private ``_OFFICIAL_DOCS_PRICING`` table. Added
    for the new-model pricing sentinel (card t_2e382a4b), which fires the
    instant a turn records with an unknown cost for a model we have never
    priced.

    Deliberately narrow, in both directions:

    * It answers only from the STATIC tiers — the official-docs snapshot (with
      its Anthropic dot/date normalization and the M1 vendor fallback) plus the
      ``subscription_included`` $0 route. It never touches a live catalog
      (``official_models_api``) or a ``/models`` endpoint, so it makes **no
      network call** and is safe on the turn-record hot path.
    * A live-catalog route (openrouter/nous/custom endpoint) therefore returns
      ``True``: those routes are priced by a dynamic catalog rather than by a
      snapshot entry, so a missing rate there is a catalog-availability
      problem, not a "we forgot to add the new model's rate" problem. The
      sentinel exists for the latter; alerting on the former would be noise on
      every transient catalog miss.

    Returns ``False`` only for a route that is meant to be priced from the
    snapshot but has no entry at any tier — i.e. exactly the new-model gap.
    """
    try:
        route = resolve_billing_route(model_name, provider=provider, base_url=base_url)
    except Exception:
        # Never let a probe raise into a caller on the record path.
        return True
    if _is_unpriced_proxy_route(route):
        return False
    if route.billing_mode == "subscription_included":
        return True
    # Dynamic-catalog and endpoint-metadata routes are out of scope (see above).
    if route.billing_mode not in {"official_docs_snapshot", "unknown"}:
        return True
    # A proxy-lane turn (cpa + aliases) re-routed to its vendor's snapshot lane
    # carries the PROXY's endpoint URL, not a catalog's: keep the snapshot check.
    _prov = (provider or "").strip().lower()
    _via_proxy = (_resolve_notional_custom_lane(_prov, base_url) or _prov) in NOTIONAL_PROXY_PROVIDERS
    if route.provider == "openrouter" or (route.base_url and not _via_proxy):
        return True
    # The registry row (config/model-meta.json) prices the id on the record path ahead of the snapshot, so it is
    # a rate here too (a local read, no network): without it glm-5.3-cyber read as unpriced to the fleet-variant gate.
    try:
        if _registry_pricing_entry(route) is not None:
            return True
    except Exception:
        pass
    try:
        return _lookup_official_docs_pricing(route) is not None
    except Exception:
        return True


def has_chat_usage_counts(usage: Any) -> bool:
    """A Chat usage snapshot: some prompt/completion counter ``normalize_usage`` reads (alias or explicit
    zero) is present, and every present one is a non-negative int. A parsed ``{}`` is no snapshot."""
    counts = [n for paths in _CHAT_USAGE_SHAPE[:2] for (key,) in paths
              if (n := usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)) is not None]
    return bool(counts) and all(type(n) is int and n >= 0 for n in counts)


# Where each wire reports the tier a cache write was granted at: (tier, path).
_CACHE_WRITE_TIER_PATHS = (
    ("5m", ("cache_creation", "ephemeral_5m_input_tokens")),
    ("1h", ("cache_creation", "ephemeral_1h_input_tokens")),
    ("30m", ("input_tokens_details", "cache_write_tokens_details", "ttl_30m_tokens")),
    ("12h", ("input_tokens_details", "cache_write_tokens_details", "ttl_12h_tokens")),
)


def cache_write_tiers(response_usage: Any) -> tuple[tuple[str, int], ...]:
    """Non-zero ``(tier, tokens)`` pairs the response proved for its cache writes."""
    return tuple((tier, n) for tier, path in _CACHE_WRITE_TIER_PATHS if (n := _usage_field(response_usage, *path)))


def normalize_usage(
    response_usage: Any, *, provider: Optional[str] = None, api_mode: Optional[str] = None
) -> CanonicalUsage:
    """Normalize raw API response usage into canonical token buckets (Anthropic,
    Codex Responses, or OpenAI Chat Completions shape)."""
    if not response_usage:
        return CanonicalUsage()

    provider_name = (provider or "").strip().lower()
    mode = (api_mode or "").strip().lower()
    # UNKNOWN != 0 (see CanonicalUsage.output_tokens_unknown). Computed once,
    # before the per-shape branches, because the discriminator is shape-agnostic:
    # it is a property of the usage object, not of which dialect it speaks.
    output_unknown = _output_is_unknown(response_usage)
    input_unknown = _bucket_is_unknown(
        response_usage, ("prompt_tokens", "input_tokens"),
        ("prompt_tokens_unavailable", "input_tokens_unavailable"),
    )
    details_key = "input_tokens_details" if mode == "codex_responses" else "prompt_tokens_details"
    details = _usage_get(response_usage, details_key, None)
    # Hoisted above the cache-bucket calls: a top-level cache alias that
    # arrived as a wire null is only a "no caching on this request" zero when
    # the rest of the payload really was measured (r6 F4).
    input_measured = any(
        _usage_has(response_usage, key) and _usage_get(response_usage, key) is not None
        for key in ("prompt_tokens", "input_tokens")
    )
    output_measured = any(
        _usage_has(response_usage, key) and _usage_get(response_usage, key) is not None
        for key in _OUTPUT_COUNT_KEYS
    )
    # The CACHE buckets are input-side. `cache_read`/`cache_write` are
    # components of the prompt, so whether a top-level cache null means "no
    # caching on this request" is answered by the INPUT side alone. Requiring a
    # measured OUTPUT too made a payload with a measured prompt, an explicitly
    # unmeasured output (`completion_tokens: null` + `output_tokens_unavailable`)
    # and a unified-schema `cache_read_input_tokens: null` mark the cache
    # UNKNOWN — which ORs into `prompt_tokens_unknown` and
    # `last_call_prompt_unknown`, so the compressor skipped a real prompt
    # occupancy update and Blackbox blanked the window numbers, for a call whose
    # window WAS measured (r6 round-4 finding 9, the claude-bpx parallel-batch
    # shape). The turn is already correctly unpriceable via
    # `output_tokens_unknown`; nothing is gained by also losing the prompt.
    #
    # This narrows ONLY the top-level-alias case. Both settled contracts are
    # untouched: a null details CONTAINER is still no-cache-breakdown → measured
    # zeros, and a null count INSIDE a present container is still UNKNOWN (the
    # provider is speaking the cache dialect and declined to fill in the
    # number) — `_cache_bucket_is_unknown` decides those before consulting this.
    _prompt_side_measured = input_measured and not input_unknown
    # A null details CONTAINER is not an unknown COUNT. ``"prompt_tokens_details":
    # null`` is the ordinary serialization of an OpenAI-compatible server that has
    # no cache breakdown to report (any encoder without ``exclude_none`` emits it,
    # and pydantic puts the explicitly-null wire field in ``model_fields_set``), so
    # reading it as "both cache buckets were unmeasured" escalated into
    # ``input_tokens_unknown`` and made every such turn permanently unpriceable —
    # with ``prompt_tokens`` measured right beside it. Absent cache detail means
    # zero cache, exactly as it did before the UNKNOWN work. Only a null on a
    # counter the provider actually uses (``cached_tokens: null`` inside a PRESENT
    # container, a null top-level cache field) or an explicit ``cache_*_unavailable``
    # discriminator is a declaration that the bucket was not measured.
    cache_read_unknown = _cache_bucket_is_unknown(
        (
            (details, ("cached_tokens",)),
            (response_usage, ("cache_read_input_tokens", "prompt_cache_hit_tokens", "cached_tokens")),
        ),
        response_usage,
        ("cache_read_tokens_unavailable",),
        container=details,
        payload_measured=_prompt_side_measured,
    )
    cache_write_unknown = _cache_bucket_is_unknown(
        (
            (details, ("cache_write_tokens", "cache_creation_tokens", "cache_creation_input_tokens")),
            (response_usage, ("cache_creation_input_tokens", "cache_write_tokens")),
        ),
        response_usage,
        ("cache_write_tokens_unavailable",),
        container=details,
        payload_measured=_prompt_side_measured,
    )
    if mode != "anthropic_messages" and provider_name != "anthropic":
        input_unknown = input_unknown or cache_read_unknown or cache_write_unknown
    # An aggregate count is derivable when BOTH component buckets carry usable
    # numbers. A wire ``total_tokens: null`` beside measured prompt+completion
    # is therefore not an unknown total; it is merely an omitted redundant
    # field. An explicit unavailable flag still wins.
    aggregate_unavailable = any(
        bool(_usage_get(response_usage, key, False))
        or bool(_usage_get(_usage_get(response_usage, "model_extra", {}) or {}, key, False))
        for key in ("total_tokens_unavailable", "unavailable")
    )
    aggregate_null = _bucket_is_unknown(response_usage, ("total_tokens",))
    usage_unknown = aggregate_unavailable or (
        aggregate_null and not (input_measured and output_measured)
    )
    # Bucket-level discriminators already preserve the unknown state; keep the
    # aggregate discriminator for the aggregate-only case.
    usage_unknown = usage_unknown and not (
        input_unknown or output_unknown or cache_read_unknown or cache_write_unknown
    )
    u = response_usage

    if mode == "anthropic_messages" or provider_name == "anthropic":
        shape = _ANTHROPIC_USAGE_SHAPE
    elif mode == "codex_responses":
        shape = _CODEX_USAGE_SHAPE
    else:
        shape = _CHAT_USAGE_SHAPE
    prompt_total, output_tokens, cache_read_tokens, cache_write_tokens = (
        _first_nonzero(u, *paths) for paths in shape
    )
    # Anthropic reports uncached input directly; Codex/Chat totals INCLUDE
    # cached tokens, so the cache buckets are subtracted back out.
    input_tokens = prompt_total if shape is _ANTHROPIC_USAGE_SHAPE else max(
        0, prompt_total - cache_read_tokens - cache_write_tokens
    )

    # Responses API: output_tokens_details.reasoning_tokens. Chat Completions
    # (OpenAI, OpenRouter, DeepSeek, ...): completion_tokens_details.reasoning_tokens.
    # Anthropic Messages: output_tokens_details.thinking_tokens (the full thinking, not the summary).
    # Hidden thinking dominates output spend on reasoning models, so read all three.
    reasoning_tokens = _first_nonzero(
        u, ("output_tokens_details", "reasoning_tokens"), ("completion_tokens_details", "reasoning_tokens"),
        ("output_tokens_details", "thinking_tokens"),
    )

    # On MiniMax-M3's Anthropic wire, cache_read_input_tokens carries a constant
    # +128 floor and cache_creation is always 0, so cache_read is not a reliable
    # hit signal; the input_tokens drop between consecutive calls is.
    # Docs: https://platform.minimax.io/docs/api-reference/text-prompt-caching
    if provider_name in {"minimax", "minimax-cn"} and mode == "anthropic_messages":
        logger.debug(
            "cache_observability provider=%s mode=%s input_tokens=%s "
            "output_tokens=%s cache_read_tokens=%s cache_write_tokens=%s "
            "(note: on MiniMax-M3 cache_read carries a +128 constant "
            "floor and is not a reliable hit signal — track input_tokens "
            "drops across calls instead)",
            provider_name, mode, input_tokens, output_tokens,
            cache_read_tokens, cache_write_tokens,
        )

    return CanonicalUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        reasoning_tokens=reasoning_tokens,
        output_tokens_unknown=output_unknown,
        input_tokens_unknown=input_unknown,
        cache_read_tokens_unknown=cache_read_unknown,
        cache_write_tokens_unknown=cache_write_unknown,
        usage_unknown=usage_unknown,
        raw_usage=dict(u) if isinstance(u, dict) else (u.model_dump() if callable(getattr(u, 'model_dump', None)) else None),
        cache_write_by_ttl=cache_write_tiers(u),
    )


# Anthropic bills a 1-hour cache write at 2x base input; the table's cache_write rate is the 5-minute
# tier (1.25x). Pricing every write at the 5m rate under-reports a 1h session's spend by ~37%. A live
# catalog prices the 1h tier itself: its ``input_cache_write_1h`` (Claude on Nous Portal / OpenRouter:
# 2x) or, absent one, its single write rate (Qwen on Nous bills a 1h write at 1.25x).
_ONE_HOUR_WRITE_MULTIPLIER = Decimal(2)
_WRITE_NOTE = ("cache-write pricing unavailable for route",)


def _cache_write_buckets(usage: CanonicalUsage, entry: PricingEntry) -> tuple[tuple[Any, ...], ...]:
    """``(tokens, rate, rate_above, note)`` rows for the cache writes: the 1h-tier tokens the usage
    names at 2x input, the rest at the table's (5-minute) write rate."""
    one_hour = min(dict(usage.cache_write_by_ttl).get("1h", 0), usage.cache_write_tokens)
    if one_hour and entry.source == "provider_models_api":
        rate = entry.cache_write_1h_cost_per_million or entry.cache_write_cost_per_million
        return ((usage.cache_write_tokens - one_hour, entry.cache_write_cost_per_million, None, _WRITE_NOTE),
                (one_hour, rate, None, _WRITE_NOTE))
    if not one_hour or entry.input_cost_per_million is None:
        return ((usage.cache_write_tokens, entry.cache_write_cost_per_million,
                 entry.cache_write_cost_per_million_above, _WRITE_NOTE),)
    above = entry.input_cost_per_million_above
    return (
        (usage.cache_write_tokens - one_hour, entry.cache_write_cost_per_million,
         entry.cache_write_cost_per_million_above, _WRITE_NOTE),
        (one_hour, entry.input_cost_per_million * _ONE_HOUR_WRITE_MULTIPLIER,
         above * _ONE_HOUR_WRITE_MULTIPLIER if above is not None else None, _WRITE_NOTE),
    )


def _unknown_cost(source: CostSource, *notes: str) -> CostResult:
    return CostResult(amount_usd=None, status="unknown", source=source, label="n/a", notes=notes)


def _price_buckets(entry: PricingEntry, usage: CanonicalUsage, above: bool, notes: list[str]):
    """The four per-class Decimals for ``usage`` at one context tier, or an unknown CostResult."""
    parts: list[Decimal] = []
    for tokens, rate, rate_above, note, is_cache_write in (
        (usage.input_tokens, entry.input_cost_per_million, entry.input_cost_per_million_above, (), False),
        (usage.output_tokens, entry.output_cost_per_million, entry.output_cost_per_million_above, (), False),
        (usage.cache_read_tokens, entry.cache_read_cost_per_million, entry.cache_read_cost_per_million_above,
         ("cache-read pricing unavailable for route",), False),
        *((*row, True) for row in _cache_write_buckets(usage, entry)),
    ):
        if above and rate_above is not None:
            rate = rate_above
        if rate is None and is_cache_write and tokens and entry.input_cost_per_million is not None:
            # No published cache-write rate. For OpenAI-family routes (and any
            # provider that doesn't charge a separate cache-write premium) the
            # live models API omits this field by design — cache-write tokens
            # are just input tokens that were also written to cache and are
            # billed at the regular input rate. So if we DO know the input
            # rate, price cache-write at the input rate rather than dropping
            # the entire turn as unpriced (which silently loses real spend).
            # Only bail when input pricing is ALSO missing (truly unpriceable).
            rate = entry.input_cost_per_million
            if above and entry.input_cost_per_million_above is not None:
                rate = entry.input_cost_per_million_above
            _note = "cache-write priced at input rate (no separate cache-write rate published)"
            if _note not in notes:
                notes.append(_note)
        if rate is None:
            if tokens:
                return _unknown_cost(entry.source, *note)
            parts.append(_ZERO)
            continue
        parts.append(Decimal(tokens) * rate / _ONE_MILLION)
    return [*parts[:3], sum(parts[3:], _ZERO)]  # both cache-write tiers are one cost class


def _multi_request_tier_parts(
    entry: PricingEntry, usage: CanonicalUsage, notes: list[str], *, last_prompt: int,
    last_usage: Optional[CanonicalUsage], requests: Optional[int],
):
    """Price a bill that sums several requests' prompts on a context-tiered route (t_044f701c).

    Only the LAST request's prompt (``last_prompt``, and its buckets ``last_usage``) is reported;
    the remainder R = S - L is the sum of the earlier prompts. Every earlier prompt is <= R, so
    R <= T means every earlier request was below the tier; with exactly two requests R IS the
    earlier request. Anything else cannot be tiered per request: unknown, never one guessed tier.
    """
    threshold = entry.tier_threshold_tokens
    if last_usage is not None and prompt_tokens_unknown(last_usage):
        # The last request's prompt is unmeasured: its placeholder zeros must not pick a tier or a
        # split. Every request is <= S, so S <= T is still exact at base; otherwise unknown.
        if usage.prompt_tokens <= threshold:
            return _price_buckets(entry, usage, False, notes)
        return _unknown_cost(
            entry.source, "context tier mixed across requests; last request's prompt unmeasured",
        )
    remainder = max(int(usage.prompt_tokens) - int(last_prompt), 0)
    last_above = last_prompt > threshold
    if remainder <= threshold:
        earlier_above = False
    elif requests == 2:
        earlier_above = True
    else:
        n = "several" if requests is None else str(requests)
        return _unknown_cost(
            entry.source,
            f"context tier mixed across {n} requests; per-request prompt sizes unavailable",
        )
    if earlier_above == last_above:
        return _price_buckets(entry, usage, last_above, notes)
    if last_usage is None:
        return _unknown_cost(
            entry.source, "context tier mixed across requests; last request's token split unavailable",
        )
    last_tiers = dict(last_usage.cache_write_by_ttl)
    rest = CanonicalUsage(
        input_tokens=usage.input_tokens - last_usage.input_tokens,
        cache_read_tokens=usage.cache_read_tokens - last_usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens - last_usage.cache_write_tokens,
        cache_write_by_ttl=tuple(
            (tier, n - last_tiers.get(tier, 0)) for tier, n in usage.cache_write_by_ttl if n > last_tiers.get(tier, 0)),
    )
    if min(rest.input_tokens, rest.cache_read_tokens, rest.cache_write_tokens) < 0:
        return _unknown_cost(entry.source, "relay bill smaller than its last request; unpriceable")
    last = CanonicalUsage(
        input_tokens=last_usage.input_tokens, cache_read_tokens=last_usage.cache_read_tokens,
        cache_write_tokens=last_usage.cache_write_tokens, cache_write_by_ttl=last_usage.cache_write_by_ttl,
    )
    # The relay reports output only as a sum, so its per-request tier is unknown: price it at the
    # greater of the two tiers' output rates (an upper bound, never an under-bill; the above-tier
    # rate is not always the greater one) and say so.
    output_only = CanonicalUsage(output_tokens=usage.output_tokens)
    notes.append(
        "context tier mixed across 2 requests; prompts priced per request, output priced at the "
        "greater of the two tiers' output rates, an upper bound (per-request output split unavailable)"
    )
    priced = [
        _price_buckets(entry, rest, earlier_above, notes),
        _price_buckets(entry, last, last_above, notes),
        _price_buckets(entry, output_only, False, notes),
        _price_buckets(entry, output_only, True, notes),
    ]
    for part in priced:
        if isinstance(part, CostResult):
            return part
    priced[2:] = [max(priced[2:], key=lambda part: part[1])]
    return [sum(column, _ZERO) for column in zip(*priced)]


def estimate_usage_cost(
    model_name: str, usage: CanonicalUsage, *, provider: Optional[str] = None,
    base_url: Optional[str] = None, api_key: Optional[str] = None,
    tier_prompt_tokens: Optional[int] = None,
    tier_last_usage: Optional[CanonicalUsage] = None,
    tier_requests: Optional[int] = None,
    at: Optional[datetime] = None,
) -> CostResult:
    """``at``: price at the rate in force then (a historical turn's own time); None = now.
    ``tier_prompt_tokens``: the LAST request's own prompt when ``usage`` bills several requests
    (a multi-request relay, t_caa85ee7); None = ``usage`` is one request. On a context-tiered route
    the bill is priced per request where the payload allows it (``tier_last_usage`` = the last
    request's own buckets, ``tier_requests`` = N) and is UNKNOWN where it does not (t_044f701c)."""
    from providers import get_provider_profile
    profile = get_provider_profile(provider or '')
    reported = profile.get_usage_cost(model_name, usage) if profile else None
    if reported is not None:
        return reported
    route = resolve_billing_route(model_name, provider=provider, base_url=base_url)
    if route.billing_mode == "subscription_included":
        # A subscription route's marginal cost is $0 BY DEFINITION OF THE ROUTE —
        # it does not depend on token counts, so an unmeasured usage cannot make
        # it unpriceable. This branch is deliberately ABOVE the unknown-usage
        # refusal below: refusing here would persist cost_usd NULL for a turn we
        # already know was free, and ``store.reprice_unpriced`` filters unknown
        # rows out forever, so the NULL would never heal. Mirrors the ordering
        # plugins/observability/langfuse/__init__.py already uses.
        return CostResult(
            amount_usd=_ZERO, status="included", source="none", label="included",
            pricing_version="included-route", notes=(_INCLUDED_NOTE,),
        )
    if usage.total_tokens_unknown:
        return CostResult(amount_usd=None, status="unknown", source="none", label="n/a",
                          notes=("usage unavailable from provider; turn is unpriceable",))

    entry = get_pricing_entry(
        model_name, provider=provider, base_url=base_url, api_key=api_key, at=at
    )
    if route.provider == "anthropic" and _served_fast(usage):
        entry = _anthropic_fast_mode_entry(route.model)
        if not entry:
            return _unknown_cost("official_docs_snapshot", "fast-mode pricing unavailable for model")
    served_tier = _served_openai_tier(usage)
    if served_tier == "fast" and route.model in GPT62_MODEL_IDS:
        served_tier = "priority"
    if route.provider == "openai" and served_tier in {"ultrafast", "priority"}:
        served_entry = _openai_served_tier_entry(route.model, served_tier, at)
        if served_entry:
            entry = served_entry
        elif served_tier == "ultrafast":
            return _unknown_cost("official_docs_snapshot", "ultrafast pricing unavailable for model")
    if not entry:
        return _unknown_cost("none")

    # Whole-request context tier (e.g. Gemini Pro >200k prompts): above the
    # threshold the *_above rates apply to the entire request.
    notes: list[str] = []
    if tier_prompt_tokens is not None and entry.tier_threshold_tokens is not None:
        priced = _multi_request_tier_parts(
            entry, usage, notes, last_prompt=int(tier_prompt_tokens),
            last_usage=tier_last_usage, requests=tier_requests,
        )
    else:
        above = (entry.tier_threshold_tokens is not None
                 and usage.prompt_tokens > entry.tier_threshold_tokens)
        priced = _price_buckets(entry, usage, above, notes)
    if isinstance(priced, CostResult):
        return priced
    parts: list[Decimal] = priced
    amount = sum(parts, _ZERO)
    # Fork: per-class cost attribution (CostResult cost_*_usd fields), priced at
    # the tier-aware rates resolved above. The four parts sum to amount_usd.
    cost_input, cost_output, cost_cache_read, cost_cache_write = parts
    if entry.request_cost is not None and usage.request_count:
        # Per-request structural charge. Fold into the input/uncached class so
        # the four-class breakdown still sums exactly to amount_usd. (All fleet
        # routes have request_cost=None today; SPEC-C's backfill NULL-splits any
        # route that doesn't, since aggregate pricing can't reconstruct N calls.)
        req_amount = Decimal(usage.request_count) * entry.request_cost
        cost_input += req_amount
        amount += req_amount

    status: CostStatus = "estimated"
    label = format_cost_label(amount)
    if entry.source == "none" and amount == _ZERO:
        status = "included"
        label = "included"
        notes.append(_INCLUDED_NOTE)

    if route.provider == "openrouter":
        notes.append("OpenRouter cost is estimated from the models API until reconciled.")

    return CostResult(
        amount_usd=amount,
        status=status,
        source=entry.source,
        label=label,
        fetched_at=entry.fetched_at,
        pricing_version=entry.pricing_version,
        notes=tuple(notes),
        cost_input_usd=cost_input,
        cost_output_usd=cost_output,
        cost_cache_read_usd=cost_cache_read,
        cost_cache_write_usd=cost_cache_write,
    )


def measured_cost_floor(
    model_name: str,
    usage: CanonicalUsage,
    *,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Optional[Decimal]:
    """A LOWER BOUND on what this call bills, priced from the MEASURED buckets only.

    ``estimate_usage_cost`` refuses any usage with ``total_tokens_unknown`` and
    that refusal is correct and settled: a total missing a term is not a total,
    and a partial number must never be persisted or displayed as the turn's
    cost. This is deliberately NOT that number. It is a floor, for decisions —
    "is one attempt already over the ceiling?" — and it is never persisted,
    never rendered, and never fed back into ``cost_status``.

    Why it has to exist (r6 round-4 finding 3). The deterministic-empty guard
    correctly stopped classifying a declared-unmeasured output as a measured
    zero, but the cost-aware guard beside it was ALREADY inert for the same
    payloads: it asks ``estimate_usage_cost``, gets ``None``, and falls back to
    the full 3-retry budget. So a bridge that declares only its OUTPUT
    unmeasured (``completion_tokens: null`` + ``output_tokens_unavailable``,
    prompt fully measured) lost both protections at once, and every unsignaled
    empty re-sent the whole prompt three times — the exact "charged ~$2.33 for
    an empty answer" incident class ``agent/empty_response_guard.py`` exists to
    prevent, except now at whatever the prompt actually costs.

    The data is right there: the INPUT buckets are measured in that payload,
    and input is what an empty attempt actually bills. Pricing what is known
    and omitting what is not gives a number that is wrong only in the safe
    direction — it can never exceed the real bill, so a ceiling that trips on
    it cannot trip early.

    Returns ``None`` when nothing can be priced: no measured bucket, no pricing
    entry, or a rate missing for a measured bucket. A subscription-included
    route floors at ``0`` — its marginal cost is $0 by definition of the route.
    """
    zeroed = CanonicalUsage(
        input_tokens=0 if usage.input_tokens_unknown or usage.usage_unknown else usage.input_tokens,
        output_tokens=(
            0 if usage.output_tokens_unknown or usage.usage_unknown else usage.output_tokens
        ),
        cache_read_tokens=(
            0
            if usage.cache_read_tokens_unknown or usage.usage_unknown
            else usage.cache_read_tokens
        ),
        cache_write_tokens=(
            0
            if usage.cache_write_tokens_unknown or usage.usage_unknown
            else usage.cache_write_tokens
        ),
        reasoning_tokens=usage.reasoning_tokens,
        request_count=usage.request_count,
    )
    if zeroed.total_tokens <= 0:
        # Nothing measured survived; there is no floor to state. (A genuinely
        # all-zero MEASURED usage does not reach here — it has no unknown flag,
        # so estimate_usage_cost prices it directly.)
        route = resolve_billing_route(model_name, provider=provider, base_url=base_url)
        return _ZERO if route.billing_mode == "subscription_included" else None
    result = estimate_usage_cost(
        model_name, zeroed, provider=provider, base_url=base_url, api_key=api_key
    )
    return result.amount_usd


def has_known_pricing(
    model_name: str, provider: Optional[str] = None, base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> bool:
    """True if pricing data exists for this model+route (direct lookup, no dummy usage)."""
    return get_pricing_entry(model_name, provider=provider, base_url=base_url, api_key=api_key) is not None


def format_duration_compact(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = seconds / 60
    if minutes < 60:
        return f"{minutes:.0f}m"
    hours = minutes / 60
    if hours < 24:
        remaining_min = int(minutes % 60)
        return f"{int(hours)}h {remaining_min}m" if remaining_min else f"{int(hours)}h"
    return f"{hours / 24:.1f}d"


def format_token_count_compact(value: int) -> str:
    abs_value = abs(int(value))
    if abs_value < 1_000:
        return str(int(value))

    sign = "-" if value < 0 else ""
    threshold, suffix = next((t, sfx) for t, sfx in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")) if abs_value >= t)
    scaled = abs_value / threshold
    text = f"{scaled:.2f}" if scaled < 10 else f"{scaled:.1f}" if scaled < 100 else f"{scaled:.0f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{sign}{text}{suffix}"
