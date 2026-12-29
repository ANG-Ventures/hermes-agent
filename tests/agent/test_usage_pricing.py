import errno
import socket
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agent.usage_pricing import (
    _OFFICIAL_DOCS_PRICING,
    CanonicalUsage,
    NOTIONAL_ANTHROPIC_PROVIDERS,
    format_cost_label,
    estimate_usage_cost,
    get_pricing_entry,
    has_known_pricing,
    is_notional_anthropic_provider,
    is_notional_xai_provider,
    normalize_usage,
    resolve_billing_route,
)
from agent.usage_pricing import _infer_vendor_from_model


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No test in this file opens an IP socket. Pricing falls back to an endpoint's /models when
    nothing bundled matches, and on a pool host a loopback provider port (18813, the Gemini Bridge)
    is a lane door to the production service (t_152f0500). Refuse every AF_INET/AF_INET6 connect and
    fail the test with the destination named: the callers swallow the error, so the refusal alone
    would go unnoticed. Stub the fetch (e.g. ``agent.usage_pricing.fetch_endpoint_model_metadata``)."""
    attempts = []
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def _refused(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(address)
            return True
        return False

    def connect(self, address):
        if _refused(self, address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, f"test_usage_pricing: real connect to {address!r} refused")
        return real_connect(self, address)

    def connect_ex(self, address):
        return errno.ECONNREFUSED if _refused(self, address) else real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    yield attempts
    if attempts:
        pytest.fail(f"test opened {len(attempts)} real socket(s): {sorted(set(map(repr, attempts)))}; "
                    "stub the network fetch instead", pytrace=False)


def test_no_network_guard_refuses_and_names_destination(_no_network):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(ConnectionRefusedError, match="127.0.0.1', 18813"):
            s.connect(("127.0.0.1", 18813))
    assert _no_network == [("127.0.0.1", 18813)]
    _no_network.clear()  # the guard itself is under test here; do not fail this test at teardown


# Representative notional-Anthropic provider keys: the exact base members PLUS a
# spread of the failover family (matched by pattern, not membership). Tests
# that assert "every notional provider prices correctly" iterate THIS, not the
# frozenset — because the frozenset deliberately holds only the base names now.
# 2026-07-08 rename: pools claude-app/claude-pool → claude-apr, claude-bpp →
# claude-bpr; failover lanes claude-api-proxy-fN → claude-apx-N, claude-bridge-fN
# → claude-bpx-N. The old names are retired.
_REPRESENTATIVE_NOTIONAL = [
    "claude-api-proxy",
    "claude-bridge",
    "claude-apr",
    "claude-bpr",
    "claude-apx-1",
    "claude-apx-2",
    "claude-apx-5",
    "claude-bpx-1",
    "claude-bpx-3",
    "claude-bpx-5",
]
def test_astra_whole_request_price_tier_includes_cache_writes():
    below = estimate_usage_cost(
        "gpt-6-astra",
        CanonicalUsage(input_tokens=100_000, output_tokens=10_000, cache_read_tokens=10_000, cache_write_tokens=10_000),
        provider="openai",
    )
    above = estimate_usage_cost(
        "gpt-6-astra",
        CanonicalUsage(input_tokens=100_000, output_tokens=10_000, cache_read_tokens=100_000, cache_write_tokens=100_001),
        provider="openai",
    )

    # Whole-request tier: crossing 272K prompt tokens re-prices every component of the request,
    # including cache writes, at the *_above rates — so the cost ratio exceeds the token ratio.
    entry = _OFFICIAL_DOCS_PRICING[("openai", "gpt-6-astra")]
    assert above.amount_usd == (
        Decimal(100_000) * entry.input_cost_per_million_above
        + Decimal(10_000) * entry.output_cost_per_million_above
        + Decimal(100_000) * entry.cache_read_cost_per_million_above
        + Decimal(100_001) * entry.cache_write_cost_per_million_above
    ) / Decimal(1_000_000)
    assert below.amount_usd < above.amount_usd


# A Grok id absent from the fork's official-docs snapshot (grok-4.3 is bundled there,
# _XAI_GROK_CASES), so the models.dev leg is what prices it.
_UNLISTED_GROK = "grok-9-unlisted"
_MODELS_DEV_REGISTRY = {
    "openai": {"models": {"gpt-5-nano": {"cost": {"input": 0.05, "output": 0.4, "cache_read": 0.005}}}},
    "xai": {"models": {_UNLISTED_GROK: {"cost": {"input": 1.25, "output": 2.5, "cache_read": 0.2}}}},
}
_USAGE = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)


@pytest.fixture
def models_dev_registry(monkeypatch):
    """A models.dev cache holding the vendors' rate cards; the providers' own /models carry no prices."""
    from agent import models_dev

    monkeypatch.setattr(models_dev, "_models_dev_cache", _MODELS_DEV_REGISTRY)
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {})


@pytest.mark.parametrize(("provider", "base_url", "model", "expected"), [
    ("openai-api", "https://api.openai.com/v1", "gpt-5-nano", ("estimated", Decimal("0.455"))),
    ("openai", "", "gpt-5-nano", ("estimated", Decimal("0.455"))),
    ("xai", "https://api.x.ai/v1", _UNLISTED_GROK, ("estimated", Decimal("3.95"))),
    # The vendor's list price needs the vendor's own API: same provider name on
    # someone else's host or a downgraded origin keep ``unknown`` rather than
    # inheriting it.
    ("xai", "https://grok-relay.example.com/v1", _UNLISTED_GROK, ("unknown", None)),
    ("xai", "http://api.x.ai/v1", _UNLISTED_GROK, ("unknown", None)),
    # Fork contract: xai-oauth is the notional SuperGrok relay priced at xAI list rates for
    # cost visibility (is_notional_xai_provider), and api.x.ai over HTTPS is the metered
    # direct API whatever the lane is called (resolve_billing_route host match) — both
    # resolve to the ``xai`` vendor route and so price from the vendor's rate card.
    ("xai-oauth", "https://api.x.ai/v1", _UNLISTED_GROK, ("estimated", Decimal("3.95"))),
    ("custom", "https://api.x.ai/v1", _UNLISTED_GROK, ("estimated", Decimal("3.95"))),
])
def test_direct_first_party_route_prices_models_missing_from_snapshot(models_dev_registry, provider, base_url, model, expected):
    cost = estimate_usage_cost(model, _USAGE, provider=provider, base_url=base_url)

    assert (cost.status, cost.amount_usd) == expected


def test_normalize_usage_reads_deepseek_native_cache_hit_tokens():
    """DeepSeek's native API (api.deepseek.com) reports context-cache hits as
    top-level prompt_cache_hit_tokens / prompt_cache_miss_tokens (with
    prompt_tokens = hit + miss), not OpenAI's nested
    prompt_tokens_details.cached_tokens. Before this fix, direct DeepSeek
    sessions always normalized to cache_read_tokens=0 — cache hits were
    invisible in accounting and billed at the full input rate (#61871)."""
    usage = SimpleNamespace(
        prompt_tokens=2000,
        completion_tokens=400,
        prompt_cache_hit_tokens=1500,
        prompt_cache_miss_tokens=500,
    )

    normalized = normalize_usage(usage, provider="deepseek", api_mode="chat_completions")

    assert normalized.cache_read_tokens == 1500
    # prompt_tokens includes cached; input = 2000 - 1500 = the miss bucket
    assert normalized.input_tokens == 500
    assert normalized.output_tokens == 400


def test_normalize_usage_openai_reads_top_level_anthropic_cache_fields():
    """Some OpenAI-compatible proxies (OpenRouter, Vercel AI Gateway, Cline) expose
    Anthropic-style cache token counts at the top level of the usage object when
    routing Claude models, instead of nesting them in prompt_tokens_details.

    Regression guard for the bug fixed in cline/cline#10266 — before this fix,
    the chat-completions branch of normalize_usage() only read
    prompt_tokens_details.cache_write_tokens and completely missed the
    cache_creation_input_tokens case, so cache writes showed as 0 and reflected
    inputTokens were overstated by the cache-write amount.
    """
    usage = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=200,
        prompt_tokens_details=SimpleNamespace(cached_tokens=500),
        cache_creation_input_tokens=300,
    )

    normalized = normalize_usage(usage, provider="openrouter", api_mode="chat_completions")

    # Expected: cache read from prompt_tokens_details.cached_tokens (preferred),
    # cache write from top-level cache_creation_input_tokens (fallback).
    assert normalized.cache_read_tokens == 500
    assert normalized.cache_write_tokens == 300
    # input_tokens = prompt_total - cache_read - cache_write = 1000 - 500 - 300 = 200
    assert normalized.input_tokens == 200
    assert normalized.output_tokens == 200


def test_estimate_usage_cost_marks_true_subscription_routes_included(monkeypatch):
    """The included short-circuit must still fire for any route whose
    billing_mode is 'subscription_included'. (Codex is no longer such a route —
    it's now notional-OpenRouter — so we force the mode via the resolver to keep
    covering the included code path.)"""
    from agent import usage_pricing as up

    monkeypatch.setattr(
        "agent.usage_pricing.resolve_billing_route",
        lambda *a, **k: up.BillingRoute(
            provider="flat-sub", model="x", billing_mode="subscription_included"
        ),
    )
    result = estimate_usage_cost(
        "x", CanonicalUsage(input_tokens=1000, output_tokens=500), provider="flat-sub"
    )
    assert result.status == "included"
    assert result.amount_usd is not None and float(result.amount_usd) == 0.0  # type: ignore[arg-type]


def test_notional_anthropic_includes_failover_family_by_pattern():
    """Regression (the recurring lane alias gap): every failover lane —
    claude-apx-N / claude-bpx-N for ANY integer N — must price as
    notional-Anthropic, matched by PATTERN (not frozenset membership) so a new
    lane never needs a code edit. Missing aliases caused -f2 (audit 2026-06-13,
    ~25% of Opus spend) and then claude-pool/-f3/-f4/-f5 (audit 2026-06-17,
    ~$872 over 2 days) to price 'unknown'/$0, blinding /cost. The 2026-07-08
    rename (claude-api-proxy-fN → claude-apx-N, claude-bridge-fN → claude-bpx-N,
    pools → claude-apr/claude-bpr) reintroduced the SAME blind spot until the
    pattern + base set were updated to the new names."""
    for provider in (
        "claude-apx-0", "claude-apx-1", "claude-apx-2",
        "claude-apx-3", "claude-apx-5", "claude-apx-10",
        "claude-bpx-0", "claude-bpx-1", "claude-bpx-2",
        "claude-bpx-3", "claude-bpx-5", "claude-apr", "claude-bpr",
    ):
        assert is_notional_anthropic_provider(provider), provider
        result = estimate_usage_cost(
            "claude-opus-4-8",
            CanonicalUsage(input_tokens=1000, output_tokens=100,
                           cache_read_tokens=5000, cache_write_tokens=200),
            provider=provider,
        )
        assert result.status == "estimated", f"{provider}: {result.status}"
        assert result.amount_usd is not None and float(result.amount_usd) > 0


def test_notional_anthropic_pattern_is_open_ended_on_n():
    """The -N pattern must accept ANY integer N (today -0..-10, tomorrow -11+),
    proving a future failover lane is covered with zero code change."""
    for provider in (
        "claude-bpx-6", "claude-bpx-9", "claude-bpx-12",
        "claude-apx-7", "claude-apx-11", "claude-apx-99",
    ):
        assert is_notional_anthropic_provider(provider), provider
        route = resolve_billing_route("claude-opus-4-8", provider=provider)
        assert route.billing_mode == "official_docs_snapshot", provider


def test_notional_anthropic_pattern_rejects_non_failover():
    """The pattern must be ANCHORED + integer-only — it must NOT match a lookalike
    that isn't a real failover lane (else we'd misprice an unrelated provider as
    Anthropic). Guards against a greedy/unanchored regex. Includes the RETIRED
    old-scheme names (claude-app, claude-pool, claude-api-proxy-fN,
    claude-bridge-fN) which must now be REJECTED — they no longer exist."""
    for provider in (
        "claude-apx-frobnicate", "claude-bpx-foo", "claude-apx-",
        "claude-aprx3", "xclaude-apx-3", "claude-apx-3x",
        "claude-apx-3-extra", "claude-apr-3", "claude-aprx",
        # retired old-scheme names — must NOT match anymore:
        "claude-app", "claude-pool", "claude-bpp",
        "claude-api-proxy-f1", "claude-bridge-f3",
        "openai-codex", "anthropic", "openrouter", "", "   ",
    ):
        assert not is_notional_anthropic_provider(provider), repr(provider)
    # None must be safe too (Optional param)
    assert not is_notional_anthropic_provider(None)


def test_notional_anthropic_providers_price_at_official_rates():
    """The notional Claude subscription proxies/bridges/pool must price
    claude-opus-4-8 at official Anthropic rates ($5/$25 per M, $0.50 cache-read,
    $6.25 cache-write) and label the result 'estimated' — NOT 'unknown' (which
    suppresses /cost cards) and NOT 'included'/$0 (which hides spend in
    rollups). Iterates the representative set incl. -fN pattern members."""
    usage = CanonicalUsage(
        input_tokens=500_000, output_tokens=559,
        cache_read_tokens=499_000, cache_write_tokens=1000,
    )
    # 500000*5/1e6 + 559*25/1e6 + 499000*0.5/1e6 + 1000*6.25/1e6 = 2.769725
    expected = 2.769725
    for provider in _REPRESENTATIVE_NOTIONAL:
        result = estimate_usage_cost("claude-opus-4-8", usage, provider=provider)
        assert result.status == "estimated", f"{provider}: {result.status}"
        assert result.amount_usd is not None, f"{provider} priced None"
        assert float(result.amount_usd) == round(expected, 6), (
            f"{provider}: {result.amount_usd}"
        )


def test_notional_anthropic_route_resolves_to_anthropic_billing():
    """resolve_billing_route must rewrite the proxy provider to 'anthropic' with
    the docs-snapshot billing mode so all downstream pricing lookups work."""
    for provider in _REPRESENTATIVE_NOTIONAL:
        route = resolve_billing_route("claude-opus-4-8", provider=provider)
        assert route.provider == "anthropic", provider
        assert route.billing_mode == "official_docs_snapshot", provider
        assert route.model == "claude-opus-4-8", provider


def test_yunwu_is_not_a_notional_anthropic_provider():
    """Fork-PR audit DROP of #226: Yunwu (云雾) is a real-cash reseller with 0
    turns in 30d; it must not ride the notional Anthropic docs-snapshot route.
    Its claude-* turns fall through to the generic resolver (no bespoke rate)."""
    assert "yunwu" not in NOTIONAL_ANTHROPIC_PROVIDERS
    assert not is_notional_anthropic_provider("yunwu")
    route = resolve_billing_route("claude-opus-4-8", provider="yunwu")
    assert route.provider != "anthropic"
    assert route.billing_mode != "official_docs_snapshot"


def test_notional_anthropic_accepts_dot_notation_and_prefixed_model():
    """Dot-notation (claude-opus-4.8) and anthropic/ prefix must still resolve
    through the normal Anthropic normalization once the provider is remapped."""
    usage = CanonicalUsage(input_tokens=1000, output_tokens=1000)
    for model in ("claude-opus-4.8", "anthropic/claude-opus-4-8", "claude-opus-4-7"):
        result = estimate_usage_cost(model, usage, provider="claude-bridge")
        assert result.status == "estimated", f"{model}: {result.status}"
        assert result.amount_usd is not None and float(result.amount_usd) > 0  # type: ignore[arg-type]


def test_notional_anthropic_has_known_pricing():
    """has_known_pricing must return True for the notional providers (used by
    callers to decide whether to attempt cost display) — incl. -fN pattern
    members and claude-pool, since it routes through resolve_billing_route."""
    for provider in _REPRESENTATIVE_NOTIONAL:
        assert has_known_pricing("claude-opus-4-8", provider=provider), provider


# --- xAI Grok (SuperGrok/Premium+ OAuth notional + metered api.x.ai) ------------
# xai-oauth fronts Grok on a flat subscription (marginal cash $0) → priced at
# xAI official rates, status "estimated". The metered direct-API provider ("xai")
# prices from the SAME snapshot but bills real dollars. Single-vendor: everything
# routes to the fixed "xai" vendor.
_XAI_GROK_CASES = [
    # (model, in$/Mtok, out$/Mtok)  — 1M in + 1M out = in+out
    ("grok-build-0.1", 1.00, 2.00),
    # grok-4.7 GA 2026-09-21 — docs.x.ai short-context rate (<200k prompt tokens).
    ("grok-4.7", 2.00, 6.00),
    ("grok-4.6", 2.00, 6.00),
    ("grok-4.5", 2.00, 6.00),
    ("grok-4.3", 1.25, 2.50),
    ("grok-4.20", 1.25, 2.50),
    ("grok-4.20-multi-agent", 1.25, 2.50),
]


def test_notional_xai_predicate_matches_only_oauth():
    assert is_notional_xai_provider("xai-oauth")
    assert is_notional_xai_provider("XAI-OAUTH")  # normalized
    # the metered direct-API key and unrelated providers are NOT notional
    assert not is_notional_xai_provider("xai")
    assert not is_notional_xai_provider("openai")
    assert not is_notional_xai_provider("")
    assert not is_notional_xai_provider(None)


def test_xai_oauth_route_resolves_to_xai_billing():
    """resolve_billing_route rewrites xai-oauth AND the metered xai/x-ai/xai-api
    provider keys to provider 'xai' with the docs-snapshot billing mode."""
    for provider in ("xai-oauth", "xai", "x-ai", "xai-api"):
        route = resolve_billing_route("grok-build-0.1", provider=provider)
        assert route.provider == "xai", provider
        assert route.billing_mode == "official_docs_snapshot", provider
        assert route.model == "grok-build-0.1", provider


def test_xai_metered_route_resolves_via_base_url():
    """The metered direct API is also reachable by base_url host match
    (api.x.ai) with no explicit provider — it must still route to 'xai'."""
    route = resolve_billing_route(
        "grok-build-0.1", provider="", base_url="https://api.x.ai/v1"
    )
    assert route.provider == "xai"
    assert route.billing_mode == "official_docs_snapshot"
    assert route.model == "grok-build-0.1"


def test_xai_grok_prices_at_official_rates():
    """Every Grok model in the catalog must price at its exact xAI official rate
    (status 'estimated', never 'unknown'/$0) through BOTH the notional OAuth relay
    and the metered direct-API provider."""
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000)
    for model, in_rate, out_rate in _XAI_GROK_CASES:
        expected = round(in_rate + out_rate, 6)
        for provider in ("xai-oauth", "xai"):
            result = estimate_usage_cost(model, usage, provider=provider)
            assert result.status == "estimated", f"{provider}/{model}: {result.status}"
            assert result.amount_usd is not None, f"{provider}/{model} priced None"
            assert float(result.amount_usd) == expected, (
                f"{provider}/{model}: {result.amount_usd} != {expected}"
            )


def test_grok_vendor_inferred_from_model_id():
    """A bare grok-* id with no/unknown provider must still price via the M1
    vendor-inference fallback (grok- → xai) — mirrors claude-*/gpt-*/gemini-*."""
    assert _infer_vendor_from_model("grok-build-0.1") == "xai"
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000)
    for provider in ("", None):
        result = estimate_usage_cost("grok-build-0.1", usage, provider=provider)
        assert result.status == "estimated", f"provider={provider!r}: {result.status}"
        assert float(result.amount_usd) == 3.00, f"provider={provider!r}: {result.amount_usd}"


def test_unsupported_grok_model_stays_unpriced():
    """A grok-* id with no pricing entry must NOT masquerade as priced — it stays
    unknown/None rather than inventing a rate."""
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000)
    result = estimate_usage_cost("grok-nonexistent-99", usage, provider="xai-oauth")
    assert result.amount_usd is None
    assert result.status == "unknown"


def test_xai_has_known_pricing():
    for provider in ("xai-oauth", "xai"):
        assert has_known_pricing("grok-build-0.1", provider=provider), provider


# --- gemini-bridge lane retired (fork-PR audit DROP of #207/#208/#312) ---------
# The Google AI Ultra bridge had 0 turns in 30d of blackbox data, so its notional
# pricing branch (alias map, poly-vendor routing, "unsupported_notional" sentinel)
# was removed. The provider key is no longer a notional backend: a bridge-only
# alias names no vendor and must NOT resolve to a priced route.


def test_gemini_bridge_is_not_a_notional_backend():
    import agent.usage_pricing as up

    assert not hasattr(up, "is_notional_subscription_bridge")
    for provider in ("gemini-bridge", "custom:gemini-bridge"):
        route = resolve_billing_route("gemini-flash", provider=provider)
        assert route.billing_mode != "official_docs_snapshot", provider
        result = estimate_usage_cost(
            "gemini-flash",
            CanonicalUsage(input_tokens=1_000_000, output_tokens=100_000),
            provider=provider,
        )
        assert result.status == "unknown", provider
        assert result.amount_usd is None, provider


def test_m1_vendor_fallback_still_prices_vendor_named_model_on_mismatched_provider():
    """M1's real job: a vendor-named model on a MISMATCHED/unknown provider must
    still price via the M1 vendor fallback — a custom/localhost endpoint serving
    'claude-opus-4-6' relies on M1 to price it.
    """
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000)
    # A real Anthropic model id arriving on a non-anthropic/unknown provider: M1
    # infers vendor=anthropic and prices it. This is the exact case M1 was built for.
    result = estimate_usage_cost("claude-opus-4-6", usage, provider="some-custom-proxy")
    assert result.status == "estimated", f"status={result.status}"
    assert result.amount_usd is not None and float(result.amount_usd) > 0, (
        f"M1 fallback regressed: claude-opus-4-6 on a mismatched provider priced "
        f"{result.amount_usd} (expected a positive amount via vendor inference)"
    )


_CODEX_STUB_METADATA = {
    "gpt-5.5": {"pricing": {"prompt": "0.000005", "completion": "0.00003"}},
    "gpt-5.4": {"pricing": {"prompt": "0.0000025", "completion": "0.000015"}},
    "gpt-5.3-codex": {"pricing": {"prompt": "0.00000175", "completion": "0.000014"}},
    # Not in the curated snapshot, so it exercises the external-catalog path.
    "gpt-5.2": {"pricing": {"prompt": "0.00000175", "completion": "0.000014"}},
}


def test_anthropic_dated_release_suffix_falls_back_to_base_snapshot():
    """A new-scheme Anthropic id with a trailing -YYYYMMDD release date that has
    no explicit snapshot entry must fall back to its base model's pricing —
    NOT price 'unknown'. Fixes the dated-Haiku gap (claude-haiku-4-5-20251001
    priced $0 while bare claude-haiku-4-5 priced fine; audit 2026-06-17)."""
    usage = CanonicalUsage(input_tokens=1000, output_tokens=100,
                           cache_read_tokens=5000, cache_write_tokens=200)
    base = estimate_usage_cost("claude-haiku-4-5", usage, provider="claude-pool")
    dated = estimate_usage_cost("claude-haiku-4-5-20251001", usage, provider="claude-pool")
    assert base.status == "estimated"
    assert dated.status == "estimated", f"dated priced {dated.status}"
    assert dated.amount_usd is not None and dated.amount_usd == base.amount_usd, (
        f"dated {dated.amount_usd} != base {base.amount_usd}"
    )
    # Also covers a hypothetical future dated Opus id.
    opus = estimate_usage_cost("claude-opus-4-8-20260115", usage, provider="claude-bridge")
    assert opus.status == "estimated" and opus.amount_usd is not None


def test_anthropic_old_scheme_dated_model_is_not_date_stripped():
    """No-regression guard: an OLD-scheme id whose date is PART of the canonical
    name (claude-3-5-haiku-20241022) must hit its OWN snapshot entry directly,
    never get date-stripped to a non-existent base (claude-3-5-haiku). It has
    its own distinct rate, so stripping would mis-price it."""
    from agent.usage_pricing import _strip_anthropic_release_date
    # The strip helper must DECLINE the old-scheme name (no -N-N version tail).
    assert _strip_anthropic_release_date("claude-3-5-haiku-20241022") is None
    assert _strip_anthropic_release_date("claude-haiku-4-5-20251001") == "claude-haiku-4-5"
    assert _strip_anthropic_release_date("claude-opus-4-8-20260115") == "claude-opus-4-8"
    # Non-dated / partial-date names are left alone.
    for n in ("claude-haiku-4-5", "claude-opus-4-8", "claude-haiku-4-5-2025", "gpt-5.5"):
        assert _strip_anthropic_release_date(n) is None, n
    # End-to-end: the old-scheme dated Haiku still prices via its own entry,
    # and its rate is DISTINCT from the new 4-5 Haiku (proves no cross-contamination).
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=0)
    old = estimate_usage_cost("claude-3-5-haiku-20241022", usage, provider="anthropic")
    new = estimate_usage_cost("claude-haiku-4-5", usage, provider="anthropic")
    assert old.status == "estimated" and new.status == "estimated"
    assert old.amount_usd != new.amount_usd, "old-scheme must keep its own rate"


def test_openai_codex_route_resolves_to_notional_openrouter():
    """openai-codex must resolve to an OpenRouter-priced route (notional cost
    visibility), NOT subscription_included/$0 — so /cost cards can fire."""
    from agent.usage_pricing import NOTIONAL_OPENROUTER_PROVIDERS

    assert "openai-codex" in NOTIONAL_OPENROUTER_PROVIDERS
    route = resolve_billing_route("gpt-5.5", provider="openai-codex")
    assert route.provider == "openrouter"
    assert route.billing_mode == "official_models_api"
    assert route.model == "gpt-5.5"


def test_openai_codex_priced_from_openrouter_catalog(monkeypatch):
    """A codex turn is priced at the underlying OpenAI model's live OpenRouter
    rate and labelled 'estimated'."""
    # Pin the external source to OpenRouter so this test exercises the OpenRouter
    # catalog path it names (the default is now models.dev, which would answer
    # gpt-5.5 first and ignore the stub).
    monkeypatch.setattr(
        "agent.usage_pricing._pricing_source_order", lambda: ("openrouter",)
    )
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata", lambda: _CODEX_STUB_METADATA
    )
    usage = CanonicalUsage(input_tokens=120_000, output_tokens=8_000)
    # gpt-5.2 has no curated snapshot row (gpt-5.5 does since t_4a976965).
    # 120000*1.75/1e6 + 8000*14/1e6 = 0.21 + 0.112 = 0.322
    result = estimate_usage_cost("gpt-5.2", usage, provider="openai-codex")
    assert result.status == "estimated"
    assert result.amount_usd is not None and float(result.amount_usd) == 0.322  # type: ignore[arg-type]
    assert result.source == "provider_models_api"


def test_openai_codex_minus_codex_suffix_falls_back_to_base_model(monkeypatch):
    """gpt-5.5-codex is absent from the OpenRouter catalog while gpt-5.5 is
    present; the '-codex' fallback must price it as the base model."""
    monkeypatch.setattr(
        "agent.usage_pricing._pricing_source_order", lambda: ("openrouter",)
    )
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata", lambda: _CODEX_STUB_METADATA
    )
    usage = CanonicalUsage(input_tokens=120_000, output_tokens=8_000)
    result = estimate_usage_cost("gpt-5.5-codex", usage, provider="openai-codex")
    assert result.status == "estimated"
    assert result.amount_usd is not None and float(result.amount_usd) == 0.84  # type: ignore[arg-type]


def test_openai_codex_exact_codex_id_preferred_over_fallback(monkeypatch):
    """When the exact '-codex' id IS in the catalog, use it directly (no strip)."""
    monkeypatch.setattr(
        "agent.usage_pricing._pricing_source_order", lambda: ("openrouter",)
    )
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata", lambda: _CODEX_STUB_METADATA
    )
    entry = get_pricing_entry("gpt-5.3-codex", provider="openai-codex")
    assert entry is not None
    assert float(entry.input_cost_per_million) == 1.75  # type: ignore[arg-type]
    assert float(entry.output_cost_per_million) == 14.0  # type: ignore[arg-type]


def test_openai_codex_unknown_model_stays_unknown(monkeypatch):
    """A codex model absent from the catalog with no base fallback must degrade
    to 'unknown' (NOT fabricate a price)."""
    # Pin to OpenRouter AND ensure models.dev can't answer the imaginary id
    # either (it can't — but pinning keeps the test source-explicit).
    monkeypatch.setattr(
        "agent.usage_pricing._pricing_source_order", lambda: ("openrouter",)
    )
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata", lambda: _CODEX_STUB_METADATA
    )
    usage = CanonicalUsage(input_tokens=1000, output_tokens=500)
    result = estimate_usage_cost("gpt-9-imaginary", usage, provider="openai-codex")
    assert result.status == "unknown"
    assert result.amount_usd is None


def test_estimate_usage_cost_refuses_cache_pricing_without_official_cache_rate(monkeypatch):
    # This exercises the OpenRouter path's refuse-cache-without-official-rate
    # contract: a route with input/output but NO cache rate must NOT fabricate
    # a cache cost. Pin the external source to OpenRouter only — otherwise the
    # default models.dev source supplies a real cache_read rate for
    # gemini-2.5-pro and the turn prices honestly (a different, valid path).
    monkeypatch.setattr(
        "agent.usage_pricing._pricing_source_order", lambda: ("openrouter",)
    )
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata",
        lambda: {
            "google/gemini-2.5-pro": {
                "pricing": {
                    "prompt": "0.00000125",
                    "completion": "0.00001",
                }
            }
        },
    )

    result = estimate_usage_cost(
        "google/gemini-2.5-pro",
        CanonicalUsage(input_tokens=1000, output_tokens=500, cache_read_tokens=100),
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
    )

    assert result.status == "unknown"


def test_estimate_usage_cost_prices_cache_write_at_input_rate_when_no_cache_write_rate(monkeypatch):
    """OpenAI-family routes (e.g. gpt-5.x via codex/openrouter) publish no
    separate cache-write rate — cache-write tokens are billed at the input
    rate. The estimator must price the turn (status 'estimated'), NOT drop it
    as unpriced and silently lose real spend. Regression for the lone
    remaining 'unpriced' turn on the tokens.ace by-profile chart (2026-06).

    Uses gpt-5.2 (no curated snapshot row) so the catalog path is the one under
    test; gpt-5.5 has a snapshot row since t_4a976965."""
    monkeypatch.setattr(
        "agent.usage_pricing._pricing_source_order", lambda: ("openrouter",)
    )
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata",
        lambda: {
            "gpt-5.2": {
                "pricing": {
                    "prompt": "0.000005",       # $5/M input
                    "completion": "0.00003",    # $30/M output
                    "input_cache_read": "0.0000005",  # $0.50/M cache-read
                    # NO cache-write / input_cache_write key — the real-world gap
                }
            }
        },
    )

    result = estimate_usage_cost(
        "gpt-5.2",
        CanonicalUsage(
            input_tokens=6,
            output_tokens=3104,
            cache_read_tokens=206366,
            cache_write_tokens=114435,
        ),
        provider="openai-codex",
    )

    assert result.status == "estimated"
    assert result.amount_usd is not None
    # cache-write billed at the $5/M input rate, not dropped.
    expected = (6 * 5 + 3104 * 30 + 206366 * 0.5 + 114435 * 5) / 1_000_000
    assert abs(float(result.amount_usd) - expected) < 1e-4
    assert any("input rate" in n for n in result.notes)


def test_estimate_usage_cost_still_unknown_when_input_and_cache_write_both_missing(monkeypatch):
    """If BOTH the input rate AND the cache-write rate are missing, a turn with
    cache-write tokens is genuinely unpriceable — still bail to unknown (the
    input-rate fallback must not paper over a truly missing price)."""
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_model_metadata",
        lambda: {
            "mystery-model": {
                "pricing": {
                    "completion": "0.00001",  # only output priced
                }
            }
        },
    )

    result = estimate_usage_cost(
        "mystery-model",
        CanonicalUsage(input_tokens=0, output_tokens=10, cache_write_tokens=5000),
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
    )

    assert result.status == "unknown"


def test_bundled_pricing_skips_endpoint_metadata(monkeypatch):
    """An exact bundled price must not block on the provider's /models API."""
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_endpoint_model_metadata",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("endpoint metadata should not be fetched")
        ),
    )

    entry = get_pricing_entry(
        "deepseek-chat",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
    )

    assert entry is not None
    assert entry.source == "official_docs_snapshot"


def test_unknown_model_falls_back_to_endpoint_metadata(monkeypatch):
    """Models absent from the bundled table still use endpoint pricing."""
    monkeypatch.setattr(
        "agent.usage_pricing.fetch_endpoint_model_metadata",
        lambda *_args, **_kwargs: {
            "deepseek-future": {
                "pricing": {"prompt": "0.000001", "completion": "0.000002"}
            }
        },
    )

    entry = get_pricing_entry(
        "deepseek-future",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
    )

    assert entry is not None
    assert entry.source == "provider_models_api"
    assert entry.input_cost_per_million == Decimal(1)
    assert entry.output_cost_per_million == Decimal(2)


def test_deepseek_deprecated_aliases_price_as_flash():
    """Invariant: deepseek-v4-flash / deepseek-chat / deepseek-reasoner are retired aliases
    served by the current Flash model — they must bill at identical rates to the
    ``deepseek-flash`` entry, or sessions on the legacy names over/under-report cost."""
    flash = get_pricing_entry("deepseek-flash", provider="deepseek")
    assert flash is not None
    for alias in ("deepseek-v4-flash", "deepseek-chat", "deepseek-reasoner"):
        entry = get_pricing_entry(alias, provider="deepseek")
        assert entry is not None, alias
        assert entry.input_cost_per_million == flash.input_cost_per_million, alias
        assert entry.output_cost_per_million == flash.output_cost_per_million, alias
        assert (
            entry.cache_read_cost_per_million == flash.cache_read_cost_per_million
        ), alias


# ---------------------------------------------------------------------------
# SPEC-C — per-class cost breakdown on CostResult (tokens.ace priciest hover).
# The engine already computes each class term then sums; these assert it now
# ALSO exposes the four parts, that they reconcile to amount_usd, and that the
# OpenAI-family cache-write-at-input-rate path attributes to cache_write.
# ---------------------------------------------------------------------------
def test_cost_result_exposes_per_class_breakdown_summing_to_total():
    usage = CanonicalUsage(
        input_tokens=0,
        output_tokens=130_000,
        cache_read_tokens=109_700_000,
        cache_write_tokens=646_000,
    )
    r = estimate_usage_cost("claude-opus-4-8", usage, provider="claude-api-proxy")
    assert r.status == "estimated"
    # the four new per-class fields exist and are non-None on a priced turn
    assert r.cost_input_usd is not None
    assert r.cost_output_usd is not None
    assert r.cost_cache_read_usd is not None
    assert r.cost_cache_write_usd is not None
    # they reconcile EXACTLY to the total (Decimal arithmetic, same terms)
    parts = (r.cost_input_usd + r.cost_output_usd
             + r.cost_cache_read_usd + r.cost_cache_write_usd)
    assert parts == r.amount_usd
    # and each equals tokens × the published rate
    from agent.usage_pricing import get_pricing_entry
    e = get_pricing_entry("claude-opus-4-8", provider="claude-api-proxy")
    assert r.cost_cache_read_usd == (
        __import__("decimal").Decimal(109_700_000) * e.cache_read_cost_per_million
        / __import__("decimal").Decimal(1_000_000))


def test_per_class_unknown_route_leaves_all_four_none():
    usage = CanonicalUsage(input_tokens=1000, output_tokens=500)
    r = estimate_usage_cost("totally-unknown-model-xyz", usage, provider="mystery")
    assert r.status == "unknown"
    assert r.amount_usd is None
    assert r.cost_input_usd is None
    assert r.cost_output_usd is None
    assert r.cost_cache_read_usd is None
    assert r.cost_cache_write_usd is None


def test_per_class_pricing_is_linear_under_aggregation():
    # INV-7: price(A) + price(B) == price(A+B). The backfill (one aggregate
    # call) reproduces the live per-call sum ONLY if this holds.
    A = CanonicalUsage(input_tokens=1000, output_tokens=500,
                       cache_read_tokens=2_000_000, cache_write_tokens=10_000)
    B = CanonicalUsage(input_tokens=3000, output_tokens=20_000,
                       cache_read_tokens=500_000, cache_write_tokens=0)
    AB = CanonicalUsage(input_tokens=4000, output_tokens=20_500,
                        cache_read_tokens=2_500_000, cache_write_tokens=10_000)
    ra = estimate_usage_cost("claude-opus-4-8", A, provider="claude-api-proxy")
    rb = estimate_usage_cost("claude-opus-4-8", B, provider="claude-api-proxy")
    rab = estimate_usage_cost("claude-opus-4-8", AB, provider="claude-api-proxy")
    assert ra.amount_usd + rb.amount_usd == rab.amount_usd
    # per-class is linear too
    assert ra.cost_cache_read_usd + rb.cost_cache_read_usd == rab.cost_cache_read_usd
    assert ra.cost_output_usd + rb.cost_output_usd == rab.cost_output_usd


def test_cache_write_at_input_rate_attributes_to_cache_write_not_uncached():
    # INV-6: an OpenAI-family route with no separate cache-write rate bills
    # cache-write at the INPUT rate — that $ belongs to cost_cache_write_usd,
    # and cost_input_usd reflects only the real input_tokens.
    from agent.usage_pricing import get_pricing_entry
    e = get_pricing_entry("gpt-5.5", provider="openrouter")
    if e is None or e.input_cost_per_million is None:
        import pytest
        pytest.skip("gpt-5.5 openrouter pricing unavailable in this env")
    # only proceed if this route truly has no separate cache-write rate
    if e.cache_write_cost_per_million is not None:
        import pytest
        pytest.skip("route publishes a separate cache-write rate; INV-6 path N/A")
    usage = CanonicalUsage(input_tokens=1000, output_tokens=0,
                           cache_read_tokens=0, cache_write_tokens=2000)
    r = estimate_usage_cost("gpt-5.5", usage, provider="openrouter")
    from decimal import Decimal
    expect_cw = Decimal(2000) * e.input_cost_per_million / Decimal(1_000_000)
    expect_in = Decimal(1000) * e.input_cost_per_million / Decimal(1_000_000)
    assert r.cost_cache_write_usd == expect_cw
    assert r.cost_input_usd == expect_in
    # the cache-write $ must NOT be folded into uncached/input
    assert r.cost_input_usd != r.cost_cache_write_usd or 1000 == 2000


def test_bedrock_claude_rows_all_carry_cache_pricing():
    """Invariant: every Bedrock Claude pricing row must carry cache-read AND
    cache-write rates, otherwise a cached session prices as ``unknown``.

    Bedrock Claude routes through the AnthropicBedrock SDK and injects
    cache_control, so cached tokens are always reported — the pricing layer
    must be able to value them.  See #50295.
    """
    from agent.usage_pricing import _OFFICIAL_DOCS_PRICING

    claude_rows = [
        (prov, model)
        for (prov, model) in _OFFICIAL_DOCS_PRICING
        if prov == "bedrock" and "claude" in model
    ]
    assert claude_rows, "expected at least one bedrock Claude pricing row"
    for key in claude_rows:
        entry = _OFFICIAL_DOCS_PRICING[key]
        assert entry.input_cost_per_million is not None, key
        assert entry.cache_read_cost_per_million is not None, key
        assert entry.cache_write_cost_per_million is not None, key
        # Cache reads are cheaper than fresh input; cache writes cost more.
        assert entry.cache_read_cost_per_million < entry.input_cost_per_million, key
        assert entry.cache_write_cost_per_million > entry.input_cost_per_million, key


def test_bedrock_versioned_inference_profile_resolves_to_bare_pricing():
    """Bedrock profile IDs may include the provider's dated version suffix.

    The pricing table intentionally uses shorter model-family IDs, so the
    lookup needs a longest-prefix fallback after stripping the region scope.
    """
    bare = get_pricing_entry("anthropic.claude-sonnet-4-6", provider="bedrock")
    assert bare is not None

    for model in (
        "us.anthropic.claude-sonnet-4-6-20250514-v1:0",
        "global.anthropic.claude-sonnet-4-6-20250514-v1:0",
    ):
        scoped = get_pricing_entry(model, provider="bedrock")
        assert scoped is not None, model
        assert scoped.input_cost_per_million == bare.input_cost_per_million
        assert scoped.output_cost_per_million == bare.output_cost_per_million
        assert scoped.cache_read_cost_per_million == bare.cache_read_cost_per_million
        assert scoped.cache_write_cost_per_million == bare.cache_write_cost_per_million


def test_bedrock_claude_cached_session_estimates_cost_not_unknown():
    """A Bedrock Claude session with cache hits must produce a dollar estimate,
    not ``unknown`` — the user-visible symptom in #50295.
    """
    bedrock_url = "https://bedrock-runtime.us-east-1.amazonaws.com"
    usage = SimpleNamespace(
        input_tokens=55,
        output_tokens=7113,
        cache_read_input_tokens=1369379,
        cache_creation_input_tokens=42135,
    )
    canonical = normalize_usage(usage, provider="bedrock", api_mode="anthropic_messages")
    assert canonical.cache_read_tokens == 1369379
    assert canonical.cache_write_tokens == 42135

    result = estimate_usage_cost(
        "us.anthropic.claude-opus-4-6",
        canonical,
        provider="bedrock",
        base_url=bedrock_url,
    )
    assert result.status == "estimated"
    assert result.amount_usd is not None


def test_fable_5_prices_at_premium_tier_across_notional_providers():
    """claude-fable-5 (added after real claude-app turns landed unpriced,
    2026-07-01 sweep alert) must price at its premium tier — $10/$50 per M,
    $1.00 cache-read, $12.50 cache-write — through every notional provider
    AND the bare anthropic route, with status 'estimated', never 'unknown'."""
    usage = CanonicalUsage(
        input_tokens=100_000, output_tokens=10_000,
        cache_read_tokens=200_000, cache_write_tokens=4_000,
    )
    # 100000*10/1e6 + 10000*50/1e6 + 200000*1.00/1e6 + 4000*12.50/1e6 = 1.75
    expected = 1.75
    # "" and None cover the provider-less rows the blackbox store actually
    # contains (priced via the vendor-inference fallback, not the notional map).
    for provider in list(_REPRESENTATIVE_NOTIONAL) + ["anthropic", "", None]:
        result = estimate_usage_cost("claude-fable-5", usage, provider=provider)
        assert result.status == "estimated", f"{provider}: {result.status}"
        assert result.amount_usd is not None, f"{provider} priced None"
        assert float(result.amount_usd) == round(expected, 6), (
            f"{provider}: {result.amount_usd}"
        )
        assert has_known_pricing("claude-fable-5", provider=provider), provider


# =========================================================================
# Pluggable external pricing source (models.dev default, OpenRouter fallback)
# =========================================================================
# The external catalog that prices models NOT in the curated snapshot is now
# configurable (config.yaml `pricing.external_source`), defaulting to
# models.dev. These are behavior-contract tests: they assert the INVARIANTS
# (snapshot precedence, source dispatch, fallback ordering, honest cost
# extraction), not frozen provider/model lists.

import agent.usage_pricing as _up
import agent.models_dev as _mdev
from datetime import UTC


_FAKE_MDEV = {
    "openai": {"models": {"gpt-fake-1": {"cost": {"input": 5, "output": 30, "cache_read": 0.5}}}},
    "google": {"models": {"gemini-fake-1": {"cost": {"input": 2, "output": 12}}}},
    "anthropic": {"models": {"claude-fake-1": {"cost": {"input": 10, "output": 50, "cache_read": 1, "cache_write": 12.5}}}},
}


class TestExternalPricingSource:
    def test_config_can_select_openrouter_primary(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"pricing": {"external_source": "openrouter"}},
        )
        order = _up._pricing_source_order()
        assert order[0] == "openrouter"
        assert "models_dev" in order  # still present as fallback

    def test_default_source_is_models_dev(self, monkeypatch):
        monkeypatch.setattr("hermes_cli.config.load_config", dict)
        assert _up._pricing_source_order()[0] == "models_dev"

    def test_unknown_source_degrades_to_default(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"pricing": {"external_source": "nonsense"}},
        )
        assert _up._pricing_source_order()[0] == "models_dev"

    def test_models_dev_entry_builder_extracts_cost_and_cache(self, monkeypatch):
        monkeypatch.setattr(_mdev, "fetch_models_dev", lambda **_kw: _FAKE_MDEV)
        route = _up.BillingRoute(
            provider="openai", model="gpt-fake-1", base_url="", billing_mode="official_models_api"
        )
        entry = _up._models_dev_pricing_entry(route)
        assert entry is not None
        assert float(entry.input_cost_per_million) == 5.0
        assert float(entry.output_cost_per_million) == 30.0
        assert float(entry.cache_read_cost_per_million) == 0.5
        assert entry.cache_write_cost_per_million is None  # absent in fixture
        assert entry.pricing_version == "models-dev-api"

    def test_models_dev_entry_none_for_absent_model(self, monkeypatch):
        monkeypatch.setattr(_mdev, "fetch_models_dev", lambda **_kw: _FAKE_MDEV)
        route = _up.BillingRoute(
            provider="openai", model="no-such-id", base_url="", billing_mode="official_models_api"
        )
        assert _up._models_dev_pricing_entry(route) is None

    def test_external_entry_falls_back_to_openrouter_when_models_dev_misses(self, monkeypatch):
        # models.dev returns nothing for this id; OpenRouter fallback answers.
        monkeypatch.setattr(_mdev, "fetch_models_dev", lambda **_kw: {})
        monkeypatch.setattr(
            "agent.usage_pricing.fetch_model_metadata",
            lambda: {"or-only-model": {"pricing": {"prompt": "0.000004", "completion": "0.00002"}}},
        )
        route = _up.BillingRoute(
            provider="openrouter", model="or-only-model", base_url="", billing_mode="official_models_api"
        )
        entry = _up._external_pricing_entry(route)
        assert entry is not None
        assert float(entry.input_cost_per_million) == 4.0
        assert float(entry.output_cost_per_million) == 20.0
        assert entry.pricing_version == "openrouter-models-api"

    def test_snapshot_precedence_over_models_dev_intro_price(self, monkeypatch):
        # INVARIANT: the curated snapshot wins over the external catalog. Model
        # a models.dev rate that disagrees with the snapshot row; the snapshot's
        # rate must still be returned for a snapshot-covered model.
        from agent.usage_pricing import _OFFICIAL_DOCS_PRICING

        monkeypatch.setattr(
            _mdev,
            "fetch_models_dev",
            lambda: {"anthropic": {"models": {"claude-sonnet-5": {"cost": {"input": 99, "output": 999}}}}},
        )
        row = _OFFICIAL_DOCS_PRICING[("anthropic", "claude-sonnet-5")]
        entry = get_pricing_entry("claude-sonnet-5", provider="anthropic")
        assert entry is not None
        assert entry.source == "official_docs_snapshot"
        assert entry.input_cost_per_million == row.input_cost_per_million != 99
        assert entry.output_cost_per_million == row.output_cost_per_million != 999

    def test_models_dev_prices_openrouter_relay_model(self, monkeypatch):
        # A notional-OpenRouter relay model (openai-codex -> openrouter route)
        # absent from the snapshot prices from models.dev (the new default).
        monkeypatch.setattr(_mdev, "fetch_models_dev", lambda **_kw: _FAKE_MDEV)
        entry = get_pricing_entry("gpt-fake-1", provider="openai-codex")
        assert entry is not None
        assert float(entry.input_cost_per_million) == 5.0
        assert float(entry.output_cost_per_million) == 30.0
        assert entry.source == "provider_models_api"
        assert entry.pricing_version == "models-dev-api"


@pytest.mark.parametrize("bare", ["claude-opus-5", "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"])
@pytest.mark.parametrize("scope", ["", "us.", "global."])
def test_bedrock_claude_opus_5_prices_like_direct_anthropic(bare, scope):
    """Regression for #100848: Bedrock bills Claude at Anthropic's per-token
    rates, so a Bedrock Opus 5 / 5.5 session must price from the snapshot at
    the direct-Anthropic rates instead of falling through to ``unknown``."""
    direct = get_pricing_entry(bare, provider="anthropic")
    scoped = get_pricing_entry(f"{scope}anthropic.{bare}", provider="bedrock")
    assert direct is not None and scoped is not None
    assert scoped.source == "official_docs_snapshot"
    for field in ("input", "output", "cache_read", "cache_write"):
        attr = f"{field}_cost_per_million"
        assert getattr(scoped, attr) == getattr(direct, attr), attr


def test_static_bedrock_catalog_claude_models_price_from_snapshot():
    """Every Claude id Hermes offers in the offline Bedrock picker must price
    from the official snapshot; a missing row records $0 / ``unknown``."""
    from hermes_cli.models_catalog_static import _PROVIDER_MODELS

    claude_ids = [m for m in _PROVIDER_MODELS["bedrock"] if "anthropic.claude" in m]
    assert claude_ids
    for model in claude_ids:
        entry = get_pricing_entry(model, provider="bedrock")
        assert entry is not None and entry.source == "official_docs_snapshot", model


def test_fireworks_router_fast_tier_prices_distinctly():
    """Fast serving tiers live under accounts/fireworks/routers/<name>-fast and
    bill at higher rates than the standard model — the routing layer's
    rsplit("/", 1) must land on the distinct fast-tier entry."""
    standard = get_pricing_entry(
        "accounts/fireworks/models/kimi-k2p6",
        provider="fireworks",
        base_url="https://api.fireworks.ai/inference/v1",
    )
    fast = get_pricing_entry(
        "accounts/fireworks/routers/kimi-k2p6-fast",
        provider="fireworks",
        base_url="https://api.fireworks.ai/inference/v1",
    )
    assert standard is not None and fast is not None
    assert fast.input_cost_per_million > standard.input_cost_per_million
    assert fast.output_cost_per_million > standard.output_cost_per_million


def test_google_and_vertex_routes_share_official_pricing_snapshot():
    """Direct Gemini, Vertex, and Vertex's OpenAI-compatible hostname must
    all normalize to the Google official-pricing route.
    """
    routes = (
        resolve_billing_route("model", provider="gemini"),
        resolve_billing_route("google/model", provider="vertex"),
        resolve_billing_route(
            "google/model",
            provider="custom",
            base_url="https://aiplatform.googleapis.com/v1/projects/example",
        ),
    )

    assert all(route.provider == "google" for route in routes)
    assert all(route.billing_mode == "official_docs_snapshot" for route in routes)


def test_vertex_default_model_estimates_cached_usage(monkeypatch):
    """The bundled Vertex profile's default auxiliary model must fall back to
    Google snapshot pricing when the OpenAI-compatible endpoint has no model
    metadata, including for cache-read accounting.
    """
    from providers import get_provider_profile

    monkeypatch.setattr(
        "agent.usage_pricing.fetch_endpoint_model_metadata",
        lambda *_args, **_kwargs: {},
    )
    vertex = get_provider_profile("vertex")
    result = estimate_usage_cost(
        vertex.default_aux_model,
        CanonicalUsage(input_tokens=100, output_tokens=100, cache_read_tokens=100),
        provider=vertex.name,
        base_url=vertex.base_url,
    )

    assert result.status == "estimated"
    # Parity note (2026-08-07): the fork's copy asserted a hardcoded
    # ``== 0.28`` carried over from a 1M-input/500K-output scenario, but the
    # call above passes 100/100/100 — the literal never matched its own
    # inputs and simply tracked whichever model ``default_aux_model`` happened
    # to name (now google/gemini-3.6-flash). Upstream asserts the invariant
    # that actually matters: snapshot pricing produced a positive estimate.
    assert result.amount_usd is not None and result.amount_usd > 0


# ── Delegated custom-lane attribution (custom:<name>) ────────────────────────
# A subagent dispatched at a REGISTERED delegation.base_url records its provider
# as the custom-provider pool key (``custom:<name>``) so the turn ledger names
# the relay. When ``<name>`` is a known notional backend the lane must price
# NOTIONAL, not fall through to billing_mode="unknown" (the Week-30 audit gap:
# 14 Opus subagent turns, $166.70 notional, recorded unpriced).

def test_custom_lane_notional_anthropic_relay_routes_to_anthropic():
    """AC3: custom:<notional-anthropic-relay> prices at official Anthropic rates."""
    route = resolve_billing_route("claude-opus-5", provider="custom:claude-apr")
    assert route.provider == "anthropic"
    assert route.billing_mode == "official_docs_snapshot"


def test_custom_lane_notional_failover_family_covered_by_pattern():
    """The numbered -apx-N/-bpx-N failover family is matched by the SAME
    pattern predicate, so a new lane needs no code change here."""
    for lane in ("custom:claude-apx-7", "custom:claude-bpx-12"):
        route = resolve_billing_route("claude-opus-5", provider=lane)
        assert route.provider == "anthropic", lane
        assert route.billing_mode == "official_docs_snapshot", lane


def test_custom_lane_notional_xai_relay_routes_to_xai():
    """Lane unwrapping re-asks every existing notional predicate, not just the
    Anthropic one — a custom: lane over xai-oauth routes to the xai vendor."""
    route = resolve_billing_route("grok-4.5", provider="custom:xai-oauth")
    assert route.provider == "xai"
    assert route.billing_mode == "official_docs_snapshot"


def test_custom_lane_notional_cost_status_is_not_unknown():
    """AC3 (the symptom): a notional custom lane produces a priced turn with a
    cost_status that is NOT "unknown".

    The M1 last-resort vendor fallback rescues the PRICE of a vendor-named model
    (claude-opus-5) even with the lane classification reverted, so the status
    assertion alone is vacuous. The route's billing_mode is what carries the
    mutation proof: revert the lane unwrap in resolve_billing_route and it drops
    to "unknown". (This test used the gemini-bridge alias ``gemini-flash`` until
    that lane was retired.)
    """
    route = resolve_billing_route("claude-opus-5", provider="custom:claude-apr")
    assert route.billing_mode == "official_docs_snapshot"
    result = estimate_usage_cost(
        "claude-opus-5",
        CanonicalUsage(input_tokens=1_000_000, output_tokens=100_000),
        provider="custom:claude-apr",
    )
    assert result.status != "unknown"
    assert result.status == "estimated"
    assert result.amount_usd is not None
    assert result.amount_usd > 0


def test_custom_lane_notional_matches_bare_backend_pricing():
    """Invariant (not a snapshot): the lane-labeled turn must cost EXACTLY what
    the same turn costs under the bare backend name. Ties the two spellings
    together so a future rate change can never diverge them."""
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=100_000)
    lane = estimate_usage_cost("claude-opus-5", usage, provider="custom:claude-apr")
    bare = estimate_usage_cost("claude-opus-5", usage, provider="claude-apr")
    assert lane.amount_usd == bare.amount_usd
    assert lane.status == bare.status


def test_non_notional_custom_lane_still_unknown():
    """A registered but NON-notional lane (a real metered vendor behind a
    custom endpoint) is left alone — it must not be silently priced $0."""
    route = resolve_billing_route("some-model", provider="custom:together.ai")
    assert route.billing_mode == "unknown"


def test_bare_custom_provider_unchanged():
    """AC2 at the pricing layer: bare "custom" keeps its existing routing."""
    route = resolve_billing_route("some-model", provider="custom")
    assert route.provider == "custom"
    assert route.billing_mode == "unknown"


def test_custom_lane_classification_imports_predicates_not_a_second_list():
    """AC4 (DRY): the lane classifier must delegate to the EXISTING predicates.
    Behavioral proof — extending the single source at runtime immediately
    covers the corresponding custom: lane, which is only possible if no second
    copy of the provider list exists."""
    from agent import usage_pricing as up

    fake = "totally-new-notional-relay"
    assert up._resolve_notional_custom_lane(f"custom:{fake}") is None
    original = up.NOTIONAL_ANTHROPIC_PROVIDERS
    try:
        up.NOTIONAL_ANTHROPIC_PROVIDERS = frozenset(original | {fake})
        # The lane classifier sees the new member with no change of its own.
        assert up._resolve_notional_custom_lane(f"custom:{fake}") == fake
        assert up.resolve_billing_route(
            "claude-opus-5", provider=f"custom:{fake}"
        ).provider == "anthropic"
    finally:
        up.NOTIONAL_ANTHROPIC_PROVIDERS = original


def test_curated_google_flash_models_resolve_official_snapshot_pricing(monkeypatch):
    """Every ``google/gemini-*-flash`` model curated for the OpenRouter and Nous
    pickers must also bill through the Google official-docs snapshot on the
    direct Gemini and Vertex routes — a model pickable via the aggregators but
    ``unknown`` to Google-route accounting is a catalog/pricing drift.
    """
    from hermes_cli.models_catalog_static import OPENROUTER_MODELS, _PROVIDER_MODELS

    monkeypatch.setattr(
        "agent.usage_pricing.fetch_endpoint_model_metadata",
        lambda *_args, **_kwargs: {},
    )
    curated = {m for m, _desc in OPENROUTER_MODELS} | set(_PROVIDER_MODELS["nous"])
    flash = sorted(m for m in curated if m.startswith("google/gemini-") and m.endswith("-flash"))
    assert flash, "expected curated google/gemini-*-flash picker entries"
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    for model in flash:
        bare = model.split("/", 1)[1]
        gemini = estimate_usage_cost(bare, usage, provider="gemini")
        vertex = estimate_usage_cost(model, usage, provider="vertex")
        assert gemini.status == "estimated", (model, gemini.status)
        assert gemini.source == "official_docs_snapshot", model
        assert vertex.amount_usd == gemini.amount_usd, model
        # Direct-route models the picker offers must also be pickable directly.
        from hermes_cli.models import static_catalog
        gemini_catalog = static_catalog("gemini")
        if gemini_catalog:
            assert bare in gemini_catalog, model
        assert model in _PROVIDER_MODELS["vertex"], model


def test_gemini_helium_is_priced_like_hydrogen(monkeypatch):
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_args, **_kwargs: {})
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    hydrogen = estimate_usage_cost("gemini-4-hydrogen", usage, provider="gemini")
    for model in ("gemini-helium", "gemini-4-helium"):
        cost = estimate_usage_cost(model, usage, provider="gemini")
        vertex_cost = estimate_usage_cost(f"google/{model}", usage, provider="vertex")
        assert (cost.status, cost.source) == ("estimated", "official_docs_snapshot"), model
        assert cost.amount_usd == hydrogen.amount_usd, model
        assert vertex_cost.amount_usd == cost.amount_usd, model


def test_gemini_4_neon_is_pickable_and_priced(monkeypatch):
    from hermes_cli.models import static_catalog

    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_args, **_kwargs: {})
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    cost = estimate_usage_cost("gemini-4-neon", usage, provider="gemini")
    vertex_cost = estimate_usage_cost("google/gemini-4-neon", usage, provider="vertex")
    gemini_catalog = static_catalog("gemini")
    if gemini_catalog:
        assert "gemini-4-neon" in gemini_catalog
    assert (cost.status, cost.source) == ("estimated", "official_docs_snapshot")
    assert vertex_cost.amount_usd == cost.amount_usd


def test_gemini_4_hydrogen_is_pickable_and_priced(monkeypatch):
    from hermes_cli.models import static_catalog

    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_args, **_kwargs: {})
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    cost = estimate_usage_cost("gemini-4-hydrogen", usage, provider="gemini")
    gemini_catalog = static_catalog("gemini")
    if gemini_catalog:
        assert "gemini-4-hydrogen" in gemini_catalog
    assert (cost.status, cost.source) == ("estimated", "official_docs_snapshot")


def test_gemini_4_carbon_is_pickable_and_prices_like_argon(monkeypatch):
    from hermes_cli.models import static_catalog

    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_args, **_kwargs: {})
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    carbon = estimate_usage_cost("gemini-4-carbon", usage, provider="gemini")
    argon = estimate_usage_cost("gemini-4-argon", usage, provider="gemini")
    gemini_catalog = static_catalog("gemini")
    if gemini_catalog:
        assert "gemini-4-carbon" in gemini_catalog
    assert (carbon.status, carbon.source) == ("estimated", "official_docs_snapshot")
    assert carbon.amount_usd == argon.amount_usd and carbon.amount_usd > 0






# ---------------------------------------------------------------------------
# Cost label formatting (#79220: sub-cent costs render as $0.00)
# ---------------------------------------------------------------------------


class TestFormatCostLabel:
    """Tests for magnitude-scaled cost label formatting."""

    def test_zero_renders_as_dollar_zero(self):
        assert format_cost_label(Decimal(0)) == "$0.00"

    def test_sub_cent_renders_4dp(self):
        """Costs below $0.01 render at 4 decimal places (#79220)."""
        label = format_cost_label(Decimal("0.004640"))
        assert label == "~$0.0046"
        # Must NOT be $0.00
        assert "$0.00" != label

    def test_exactly_one_cent_renders_2dp(self):
        """$0.01 renders at 2dp."""
        assert format_cost_label(Decimal("0.01")) == "~$0.01"

    def test_normal_cost_renders_2dp(self):
        assert format_cost_label(Decimal("1.23")) == "~$1.23"


    def test_below_4dp_floor_never_reads_zero(self):
        """Amounts below $0.00005 must not render as '~$0.0000' (#79220).

        4dp truncation of a positive amount would produce a zero-looking
        label — the exact dishonesty the formatter exists to fix.
        """
        label = format_cost_label(Decimal("0.00004"))
        assert label == "~$<0.0001"
        # Exact boundary: $0.00005 rounds to 0.0000 under ROUND_HALF_EVEN
        # and must also take the fallback.
        assert format_cost_label(Decimal("0.00005")) == "~$<0.0001"


# ---------------------------------------------------------------------------
# Subscription-included cost notes
# ---------------------------------------------------------------------------


class TestSubscriptionIncludedNotes:
    """Subscription-included costs should carry a note clarifying no invoice."""

    def test_included_cost_has_note(self):
        """estimate_usage_cost for subscription-included route includes a note."""
        # openai-codex is subscription_included
        usage = CanonicalUsage(
            input_tokens=1000,
            output_tokens=500,
            cache_read_tokens=0,
            cache_write_tokens=0,
            reasoning_tokens=0,
        )
        result = estimate_usage_cost(
            "gpt-5.4-mini",
            usage,
            provider="openai-codex",
        )
        # fork contract (fork-permanent, NOTIONAL_OPENROUTER_PROVIDERS):
        # openai-codex lanes are priced NOTIONALLY at catalog rates for cost
        # visibility — status "estimated" with a reconciliation note — instead
        # of upstream's flat subscription_included bash. See the block comment
        # above NOTIONAL_OPENROUTER_PROVIDERS in agent/usage_pricing.py.
        assert result.status == "estimated"
        assert result.amount_usd is not None and result.amount_usd > 0
        assert len(result.notes) > 0
        assert any("estimat" in note.lower() for note in result.notes)


def test_normalize_usage_reads_kimi_top_level_cached_tokens():
    """Kimi/Moonshot's native API reports context-cache hits as a top-level
    usage.cached_tokens, not OpenAI's nested
    prompt_tokens_details.cached_tokens and not DeepSeek's
    prompt_cache_hit_tokens. Neither existing fallback matches that name, so
    direct Kimi sessions normalized to cache_read_tokens=0 — the hits were
    invisible in accounting and billed at the full input rate (#65722)."""
    usage = SimpleNamespace(
        prompt_tokens=3000,
        completion_tokens=250,
        cached_tokens=1800,
    )

    normalized = normalize_usage(usage, provider="kimi", api_mode="chat_completions")

    assert normalized.cache_read_tokens == 1800
    # prompt_tokens includes the cached prefix: 3000 - 1800 = fresh input
    assert normalized.input_tokens == 1200
    assert normalized.output_tokens == 250


def test_kimi_fallback_does_not_override_the_nested_openai_shape():
    """A provider that reports BOTH shapes must keep the nested value.

    The new branch is last in the chain, so it only fills a genuine zero.
    """
    usage = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=400),
        cached_tokens=999,  # must be ignored
    )

    normalized = normalize_usage(usage, provider="kimi", api_mode="chat_completions")

    assert normalized.cache_read_tokens == 400


def test_kimi_fallback_does_not_override_deepseek_hit_tokens():
    usage = SimpleNamespace(
        prompt_tokens=2000,
        completion_tokens=100,
        prompt_cache_hit_tokens=1500,
        cached_tokens=999,  # must be ignored
    )

    normalized = normalize_usage(usage, provider="deepseek", api_mode="chat_completions")

    assert normalized.cache_read_tokens == 1500


def test_usage_without_any_cache_fields_still_normalizes():
    usage = SimpleNamespace(prompt_tokens=500, completion_tokens=50)

    normalized = normalize_usage(usage, provider="kimi", api_mode="chat_completions")

    assert normalized.cache_read_tokens == 0
    assert normalized.input_tokens == 500


def test_normalize_usage_handles_dict_openai_chat_completions():
    """Dict-shaped usage must also work in the default (OpenAI chat-completions)
    branch, not just the codex_responses branch.
    """
    payload = {
        "prompt_tokens": 500,
        "completion_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 200},
        "completion_tokens_details": {"reasoning_tokens": 30},
    }

    result = normalize_usage(payload, api_mode="chat_completions")

    assert result.output_tokens == 100
    assert result.cache_read_tokens == 200
    assert result.input_tokens == 500 - 200  # prompt_total - cache_read
    assert result.reasoning_tokens == 30


def test_normalize_usage_openai_reads_nested_cache_creation_tokens():
    usage = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=200,
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=100,
            cache_creation_input_tokens=300,
        ),
    )

    normalized = normalize_usage(usage, provider="openrouter", api_mode="chat_completions")

    assert normalized.cache_read_tokens == 100
    assert normalized.cache_write_tokens == 300
    assert normalized.input_tokens == 600


def test_normalize_usage_openai_prefers_nested_cache_write_tokens():
    usage = SimpleNamespace(
        prompt_tokens=1000,
        prompt_tokens_details=SimpleNamespace(
            cache_write_tokens=200,
            cache_creation_input_tokens=300,
        ),
        cache_creation_input_tokens=400,
        cache_write_tokens=500,
    )

    normalized = normalize_usage(usage, provider="openrouter", api_mode="chat_completions")

    assert normalized.cache_write_tokens == 200


def test_normalize_usage_mapping_anthropic_fields():
    usage = {
        "input_tokens": 80,
        "output_tokens": 20,
        "cache_read_input_tokens": 50,
        "cache_creation_input_tokens": 10,
        "output_tokens_details": {"reasoning_tokens": 7},
    }

    normalized = normalize_usage(usage, provider="anthropic", api_mode="anthropic_messages")

    assert normalized.cache_read_tokens == 50
    assert normalized.cache_write_tokens == 10
    assert normalized.reasoning_tokens == 7


def test_normalize_usage_mapping_codex_fields():
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "input_tokens_details": {
            "cached_tokens": 60,
            "cache_creation_tokens": 10,
        },
        "output_tokens_details": {"reasoning_tokens": 5},
    }

    normalized = normalize_usage(usage, provider="openai-codex", api_mode="codex_responses")

    assert normalized.input_tokens == 30
    assert normalized.cache_read_tokens == 60
    assert normalized.cache_write_tokens == 10
    assert normalized.reasoning_tokens == 5


def test_normalize_usage_clamps_negative_counters():
    usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=-5,
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=-10,
            cache_write_tokens=-20,
        ),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=-3),
    )

    normalized = normalize_usage(usage, provider="openrouter", api_mode="chat_completions")

    assert normalized.input_tokens == 100
    assert normalized.output_tokens == 0
    assert normalized.cache_read_tokens == 0
    assert normalized.cache_write_tokens == 0
    assert normalized.reasoning_tokens == 0


def test_normalize_usage_clamps_inconsistent_cache_total():
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "prompt_tokens_details": {
            "cached_tokens": 80,
            "cache_creation_input_tokens": 50,
        },
    }

    normalized = normalize_usage(usage, provider="openrouter", api_mode="chat_completions")

    assert normalized.input_tokens == 0
    assert normalized.prompt_tokens == 130


def test_normalize_usage_codex_responses_reads_cache_write_tokens():
    """GPT-5.6+ explicit prompt caching reports cache writes as
    input_tokens_details.cache_write_tokens (billed at 1.25x), per OpenAI's
    documented Responses API schema. Before this fix, the codex_responses
    branch only read the undocumented `cache_creation_tokens` name and always
    normalized cache writes to 0."""
    usage = SimpleNamespace(
        input_tokens=2006,
        output_tokens=400,
        input_tokens_details=SimpleNamespace(cached_tokens=1920, cache_write_tokens=50),
    )

    normalized = normalize_usage(usage, provider="openai", api_mode="codex_responses")

    assert normalized.cache_read_tokens == 1920
    assert normalized.cache_write_tokens == 50
    assert normalized.input_tokens == 2006 - 1920 - 50


def test_normalize_usage_codex_responses_falls_back_to_cache_creation_tokens():
    """If cache_write_tokens is absent, fall back to the legacy
    cache_creation_tokens name rather than reporting 0."""
    usage = SimpleNamespace(
        input_tokens=1000,
        output_tokens=100,
        input_tokens_details=SimpleNamespace(cached_tokens=200, cache_creation_tokens=80),
    )

    normalized = normalize_usage(usage, provider="openai", api_mode="codex_responses")

    assert normalized.cache_write_tokens == 80


# ── Context-tiered pricing (Gemini Pro >200k prompts, #93469) ─────────────


def test_gemini_31_pro_below_tier_threshold_uses_base_rates():
    """Prompts at or below 200k tokens bill at the base rates — the tier
    fields must not change any below-threshold estimate."""
    result = estimate_usage_cost(
        "gemini-3.1-pro",
        CanonicalUsage(input_tokens=100_000, output_tokens=10_000),
        provider="google",
    )
    # 100k * $2/M + 10k * $12/M
    assert result.amount_usd == Decimal("0.32")

    at_threshold = estimate_usage_cost(
        "gemini-3.1-pro",
        CanonicalUsage(input_tokens=200_000, output_tokens=10_000),
        provider="google",
    )
    # Exactly 200k is still the lower tier (Google bills "> 200k" higher).
    # 200k * $2/M + 10k * $12/M
    assert at_threshold.amount_usd == Decimal("0.52")


def test_gemini_31_pro_above_tier_threshold_uses_tiered_rates_whole_request():
    """Once the prompt exceeds 200k tokens the >200k rates ($4 input /
    $18 output per million) apply to the ENTIRE request, not just the
    marginal tokens — matching Google's billing semantics (#93469).

    Before the fix this request priced at 250k*$2/M + 10k*$12/M = $0.62,
    under-counting input 2x and output 1.5x."""
    result = estimate_usage_cost(
        "gemini-3.1-pro",
        CanonicalUsage(input_tokens=250_000, output_tokens=10_000),
        provider="google",
    )
    # 250k * $4/M + 10k * $18/M
    assert result.amount_usd == Decimal("1.18")
    assert result.status == "estimated"


def test_gemini_31_pro_cache_read_tokens_count_toward_tier_and_tier_rate():
    """prompt_tokens (input + cache read + cache write) drives tier selection,
    and cache reads above the threshold bill at the $0.40/M tier rate."""
    result = estimate_usage_cost(
        "gemini-3.1-pro",
        CanonicalUsage(input_tokens=150_000, cache_read_tokens=100_000),
        provider="google",
    )
    # prompt = 250k > 200k → 150k * $4/M + 100k * $0.40/M
    assert result.amount_usd == Decimal("0.64")


def test_gemini_31_pro_preview_alias_shares_tiered_pricing():
    """The provider-emitted preview id aliases the canonical row, so it must
    pick up the tier fields too."""
    result = estimate_usage_cost(
        "gemini-3.1-pro-preview",
        CanonicalUsage(input_tokens=250_000, output_tokens=10_000),
        provider="google",
    )
    assert result.amount_usd == Decimal("1.18")


def test_gemini_38_flash_prices_at_google_list_rate(monkeypatch):
    """gemini-3.8-flash has a snapshot row (t_6ea3da6f): $0.75 in / $3.75 out /
    $0.075 cache read per 1M, Google pricing page 2026-09-28 (launch rates,
    so the clock is pinned inside the launch window)."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    monkeypatch.setattr(up, "_UTC_NOW", lambda: datetime(2026, 9, 28, tzinfo=timezone.utc))
    result = estimate_usage_cost(
        "gemini-3.8-flash",
        CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000,
                       cache_read_tokens=1_000_000),
        provider="google",
    )
    assert result.amount_usd == Decimal("4.575")


def test_gemini_38_flash_switches_to_2027_rates_on_jan_1(monkeypatch):
    """Google lists $1.50 / $7.50 / $0.15 from 2027-01-01 (t_08b04181): the
    launch row must stop pricing at launch rates then, for the base id and
    every effort-suffixed / bridge id that resolves to it."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000,
                           cache_read_tokens=1_000_000)
    cases = [("gemini-3.8-flash", "google")] + [
        (f"gemini-3.8-flash-{s}", p)
        for s in ("low", "medium", "high")
        for p in ("google", "gemini-bridge")
    ]
    for when, want in (
        (datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC), Decimal("4.575")),
        (datetime(2027, 1, 1, tzinfo=UTC), Decimal("9.15")),
        (datetime(2027, 6, 1, tzinfo=UTC), Decimal("9.15")),
    ):
        monkeypatch.setattr(up, "_UTC_NOW", lambda when=when: when)
        for model, provider in cases:
            got = estimate_usage_cost(model, usage, provider=provider)
            assert got.amount_usd == want, (when, model, provider, got.amount_usd)


def test_scheduled_rate_changes_are_well_formed():
    """Every announced rate change names both a tz-aware date and the successor
    rates, and each successor is itself fully priced."""
    from agent.usage_pricing import _OFFICIAL_DOCS_PRICING

    for key, entry in _OFFICIAL_DOCS_PRICING.items():
        while entry.superseded_at is not None or entry.superseded_by is not None:
            assert entry.superseded_at is not None and entry.superseded_by is not None, key
            assert entry.superseded_at.tzinfo is not None, key
            nxt = entry.superseded_by
            assert nxt.input_cost_per_million is not None, key
            assert nxt.output_cost_per_million is not None, key
            if nxt.superseded_at is not None:
                assert nxt.superseded_at > entry.superseded_at, key
            entry = nxt


def test_gemini_4_argon_prices_at_introductory_rate_bare_and_bridge(monkeypatch):
    """gemini-4-argon launch pricing (blog.google 2026-09-30, introductory):
    $2 in / $10 out / $0.10 cached input per 1M through 2026-11-30, $4 / $20 / $0.20
    from 2026-12-01 (pricing page archived 2026-11-01, t_e820dfb3). Bridge ids carry
    agy's effort tier (-low/-medium/-high) and must price as the base id, status estimated."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000,
                           cache_read_tokens=1_000_000)
    cases = [("gemini-4-argon", "google")] + [
        (f"gemini-4-argon-{s}", p)
        for s in ("low", "medium", "high")
        for p in ("google", "gemini-bridge")
    ]
    for now, want in ((datetime(2026, 11, 30, 23, 59, tzinfo=UTC), Decimal("12.10")),
                      (datetime(2026, 12, 1, tzinfo=UTC), Decimal("24.20"))):
        monkeypatch.setattr(up, "_UTC_NOW", lambda now=now: now)
        for model, provider in cases:
            got = estimate_usage_cost(model, usage, provider=provider)
            assert got.status == "estimated", (now, model, provider, got.status)
            assert got.amount_usd == want, (now, model, provider, got.amount_usd)


def test_gemini_4_carbon_prices_intro_then_standard_rate(monkeypatch):
    """gemini-4-carbon (ai.google.dev pricing, read 2026-11-11): $2 in / $10 out /
    $0.10 cached input per 1M through 2026-11-30, $4 / $20 / $0.20 from
    2026-12-01. cpa serves it as gemini-4-carbon-high (subs-bake price_coverage
    gate red since 2026-11-10, t_fed0d5bb); effort suffixes price as the base id."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000,
                           cache_read_tokens=1_000_000)
    cases = [("gemini-4-carbon", "google")] + [
        (f"gemini-4-carbon-{s}", p)
        for s in ("low", "medium", "high")
        for p in ("google", "gemini-bridge", "cpa")
    ]
    for now, want in ((datetime(2026, 11, 30, 23, 59, tzinfo=UTC), Decimal("12.10")),
                      (datetime(2026, 12, 1, tzinfo=UTC), Decimal("24.20"))):
        monkeypatch.setattr(up, "_UTC_NOW", lambda now=now: now)
        for model, provider in cases:
            got = estimate_usage_cost(model, usage, provider=provider)
            assert got.status == "estimated", (now, model, provider, got.status)
            assert got.amount_usd == want, (now, model, provider, got.amount_usd)


def test_gemini_4_neon_and_hydrogen_price_bare_and_bridge():
    """gemini-4-neon $3 / $15 / $0.15 cached and gemini-4-hydrogen $1.50 / $7.50 /
    $0.075 per 1M (ai.google.dev pricing, read 2026-11-26, flat). The gemini-bridge
    serves them as gemini-4-<family>-<effort> (subs-bake price_coverage red on
    gemini-4-hydrogen-low / gemini-4-neon-low, t_469fa2ce); each prices as its base id."""
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000,
                           cache_read_tokens=1_000_000)
    for family, want in (("neon", Decimal("18.15")), ("hydrogen", Decimal("9.075"))):
        cases = [(f"gemini-4-{family}", "google")] + [
            (f"gemini-4-{family}-{s}", p)
            for s in ("low", "medium", "high")
            for p in ("google", "gemini-bridge")
        ]
        for model, provider in cases:
            got = estimate_usage_cost(model, usage, provider=provider)
            assert got.status == "estimated", (model, provider, got.status)
            assert got.amount_usd == want, (model, provider, got.amount_usd)


def test_gemini_bridge_effort_suffix_prices_as_base_model():
    """The gemini-bridge appends agy's effort tier (-low/-medium/-high). Effort is
    not a SKU, so each suffixed id prices exactly like its base id, and via the
    vendor fallback too (provider=gemini-bridge)."""
    usage = CanonicalUsage(input_tokens=12_345, output_tokens=6_789, cache_read_tokens=1_000)
    base = estimate_usage_cost("gemini-3.8-flash", usage, provider="google")
    assert base.amount_usd is not None and base.amount_usd > 0
    for suffix in ("low", "medium", "high"):
        for provider in ("google", "gemini-bridge"):
            got = estimate_usage_cost(f"gemini-3.8-flash-{suffix}", usage, provider=provider)
            assert got.amount_usd == base.amount_usd, (suffix, provider)
    # A suffix that is not an effort tier stays unpriced (no guessing).
    assert estimate_usage_cost("gemini-3.8-flash-ultra", usage, provider="google").amount_usd is None
    # A real SKU whose name ends in a non-effort word keeps its own row.
    lite = estimate_usage_cost("gemini-3.5-flash-lite", usage, provider="google")
    assert lite.amount_usd != estimate_usage_cost("gemini-3.5-flash", usage, provider="google").amount_usd


def test_gemini_bridge_orchestrator_argon_prices_as_gemini_4_argon():
    usage = CanonicalUsage(input_tokens=12_345, output_tokens=6_789, cache_read_tokens=1_000)
    want = estimate_usage_cost("gemini-4-argon", usage, provider="google")
    assert want.amount_usd is not None and want.amount_usd > 0
    got = estimate_usage_cost("orchestrator-argon", usage, provider="gemini-bridge")
    assert got.amount_usd == want.amount_usd
    # Alias is bridge-only; an unknown bridge alias stays unpriced.
    assert estimate_usage_cost("orchestrator-argon", usage, provider="custom").amount_usd is None
    assert estimate_usage_cost("orchestrator-zeta", usage, provider="gemini-bridge").amount_usd is None


def test_gemini_bridge_requested_provider_prices_orchestrator_argon():
    from agent.dispatch_route import billing_provider_with_requested as bp

    usage = CanonicalUsage(input_tokens=12_345, output_tokens=6_789)
    want = estimate_usage_cost("gemini-4-argon", usage, provider="google").amount_usd
    assert want is not None

    def cost(model, provider, requested):
        return estimate_usage_cost(model, usage, provider=bp(provider, requested)).amount_usd

    # (a) configured providers.gemini-bridge: dispatch "custom", requested "gemini-bridge"
    assert cost("orchestrator-argon", "custom", "gemini-bridge") == want
    # (b) direct provider=gemini-bridge stays priced
    assert cost("orchestrator-argon", "gemini-bridge", "gemini-bridge") == want
    # (c) plain custom / other-named endpoints stay unpriced
    assert cost("orchestrator-argon", "custom", "custom") is None
    assert cost("orchestrator-argon", "custom", "my-proxy") is None
    # (d) unknown bridge alias stays unpriced
    assert cost("orchestrator-zeta", "custom", "gemini-bridge") is None


def _argon_turn(tmp_path, monkeypatch, model, requested):
    """One measured turn on a custom-dispatch route; returns (agent, turn_calls)."""
    from openai._models import construct_type
    from openai.types.chat import ChatCompletion

    from agent import turn_usage
    from run_agent import AIAgent

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # base_url is the bridge's real loopback port: stub every probe init and pricing would send there
    # (the /models fetch stays stubbed for the rest of the test, incl. compute_turn_cost).
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr("agent.agent_init_ollama.query_ollama_num_ctx", lambda *_a, **_k: None)
    monkeypatch.setattr("agent.context_compressor.get_model_context_length", lambda *_a, **_k: 256_000)
    resp = construct_type(type_=ChatCompletion, value={
        "id": "c", "object": "chat.completion", "created": 1, "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "x"}}],
        "usage": {"prompt_tokens": 12_345, "completion_tokens": 6_789, "total_tokens": 19_134},
    })
    a = AIAgent(api_key="k", base_url="http://127.0.0.1:18813/v1", provider="custom",
                api_mode="chat_completions", model=model, session_id="t", platform="cli",
                quiet_mode=True, skip_context_files=True, skip_memory=True,
                save_trajectories=False, enabled_toolsets=["file"])
    a.requested_provider = requested
    calls: list = []
    try:
        turn_usage.record_response_usage(
            a, resp, messages=[{"role": "user", "content": "go"}], api_call_count=1, api_duration=1.0,
            compression_attempts=0, max_compression_attempts=3, turn_calls=calls)
        session_cost = a.session_estimated_cost_usd
    finally:
        a.close()
    return session_cost, calls


def test_gemini_bridge_argon_blackbox_matches_session_estimate(tmp_path, monkeypatch):
    from plugins.blackbox.cost import compute_turn_cost

    want = float(estimate_usage_cost(
        "gemini-4-argon", CanonicalUsage(input_tokens=12_345, output_tokens=6_789),
        provider="google").amount_usd)
    # (a)+(b) configured bridge: custom dispatch, requested gemini-bridge
    session, calls = _argon_turn(tmp_path, monkeypatch, "orchestrator-argon", "gemini-bridge")
    assert calls[0]["provider"] == "custom" and calls[0]["billing_provider"] == "gemini-bridge"
    cost, status, _ = compute_turn_cost("orchestrator-argon", "custom", "http://127.0.0.1:18813/v1", calls)
    assert cost == pytest.approx(want) and status != "unknown"
    assert session == pytest.approx(cost)
    # (c) plain custom endpoint stays unpriced in both
    session, calls = _argon_turn(tmp_path, monkeypatch, "orchestrator-argon", "custom")
    assert "billing_provider" not in calls[0]
    cost, status, _ = compute_turn_cost("orchestrator-argon", "custom", "http://127.0.0.1:18813/v1", calls)
    assert cost is None and status == "unknown"
    assert not session
    # (d) an old row with no billing_provider prices exactly as before
    old = {k: v for k, v in calls[0].items() if k != "billing_provider"}
    assert compute_turn_cost("orchestrator-argon", "custom", None, [old])[0] is None


def test_gemini_25_pro_tiered_rates_with_cache_read_fallback(monkeypatch):
    """gemini-2.5-pro tiers at the same 200k threshold ($2.50 input / $15
    output above). Its snapshot has no tiered cache-read rate, so cache reads
    fall back to the base $0.125/M even above the threshold. Pinned before the
    2026-12-01 reroute to gemini-3.8-flash rates (t_e820dfb3)."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    monkeypatch.setattr(up, "_UTC_NOW", lambda: datetime(2026, 11, 30, 23, 59, tzinfo=UTC))
    result = estimate_usage_cost(
        "gemini-2.5-pro",
        CanonicalUsage(input_tokens=250_000, output_tokens=10_000),
        provider="google",
    )
    # 250k * $2.50/M + 10k * $15/M
    assert result.amount_usd == Decimal("0.775")

    with_cache = estimate_usage_cost(
        "gemini-2.5-pro",
        CanonicalUsage(input_tokens=150_000, cache_read_tokens=100_000),
        provider="google",
    )
    # prompt = 250k > 200k → 150k * $2.50/M + 100k * $0.125/M (base fallback)
    assert with_cache.amount_usd == Decimal("0.3875")


def test_flat_entries_unaffected_by_tier_machinery():
    """Entries without tier fields keep pricing every token at the flat rate
    no matter how large the prompt is."""
    entry = get_pricing_entry("gemini-3.1-flash-lite", provider="google")
    assert entry is not None
    assert entry.tier_threshold_tokens is None

    result = estimate_usage_cost(
        "gemini-3.1-flash-lite",
        CanonicalUsage(input_tokens=250_000, output_tokens=10_000),
        provider="google",
    )
    # 250k * $0.25/M + 10k * $1.50/M
    assert result.amount_usd == Decimal("0.0775")


# ── GPT-6 Sol / Luna (GA 2026-09-22) ─────────────────────────────────────
# Published rates: Sol $2/$10, Luna $0.10/$0.50 per 1M in/out; cache read
# 0.1x input, cache write 1.25x input; whole-request 2x input / 1.5x output
# tier above 272K prompt tokens.
# https://developers.openai.com/api/docs/models/gpt-6-sol (and .../gpt-6-luna)

import pytest


@pytest.mark.parametrize(
    "model,expected",
    [("gpt-6-sol", Decimal("2.00")), ("gpt-6-luna", Decimal("0.10"))],
)
def test_gpt6_sol_luna_price_from_official_snapshot(model, expected):
    entry = get_pricing_entry(model, provider="openai")
    assert entry is not None
    assert entry.source == "official_docs_snapshot"
    assert entry.input_cost_per_million == expected


@pytest.mark.parametrize(
    "model,expected",
    [
        # 1M input tokens. This prompt is above the documented 272K tier, so
        # the whole-request 2x input rate applies: Sol $4/M, Luna $0.20/M.
        ("gpt-6-sol", Decimal("4.00")),
        ("gpt-6-luna", Decimal("0.20")),
    ],
)
def test_gpt6_sol_luna_nonzero_cost_on_codex_lane(model, expected):
    """The fleet's codex turns carry provider="openai-codex"; that notional
    route must resolve the curated snapshot rather than $0/unknown."""
    result = estimate_usage_cost(
        model,
        CanonicalUsage(input_tokens=1_000_000),
        provider="openai-codex",
    )
    assert result.amount_usd == expected
    assert result.amount_usd > 0


@pytest.mark.parametrize("model", ["gpt-6-sol", "gpt-6-luna"])
def test_gpt6_sol_luna_900k_variant_prices_like_base(model):
    """The Hermes-side ``-900k`` picker suffix is stripped on the wire, so
    the variant must price identically instead of falling through."""
    variant = estimate_usage_cost(
        f"{model}-900k",
        CanonicalUsage(input_tokens=1_000_000),
        provider="openai-codex",
    )
    base = estimate_usage_cost(
        model,
        CanonicalUsage(input_tokens=1_000_000),
        provider="openai-codex",
    )
    assert variant.amount_usd == base.amount_usd
    assert variant.amount_usd > 0


def test_gpt6_sol_above_272k_uses_whole_request_tier():
    """Docs: "Prompts with more than 272K input tokens are priced at 2x input
    and cache rates and 1.5x output for the full request." """
    below = estimate_usage_cost(
        "gpt-6-sol",
        CanonicalUsage(input_tokens=272_000, output_tokens=10_000),
        provider="openai",
    )
    # 272k * $2/M + 10k * $10/M
    assert below.amount_usd == Decimal("0.644")

    above = estimate_usage_cost(
        "gpt-6-sol",
        CanonicalUsage(input_tokens=300_000, output_tokens=10_000),
        provider="openai",
    )
    # 300k * $4/M + 10k * $15/M
    assert above.amount_usd == Decimal("1.35")


def test_gpt6_luna_cache_read_discount_and_tier():
    entry = get_pricing_entry("gpt-6-luna", provider="openai")
    assert entry is not None
    assert entry.cache_read_cost_per_million == Decimal("0.01")
    assert entry.cache_write_cost_per_million == Decimal("0.125")
    assert entry.tier_threshold_tokens == 272_000
    assert entry.cache_read_cost_per_million_above == Decimal("0.02")


# ── Anthropic Claude Opus 5.5 (released 2026-09-22) ──────────────────────────
# Behaviour contracts, not a snapshot of the table: each assertion is about a
# COST RELATIONSHIP the announcement states ("20% less than Opus 5" on I/O,
# "60% less than Opus 5" on cache reads) plus the invariant that every relay
# spelling the fleet actually records in turns.db prices the same as the bare
# vendor name. A rate refresh that keeps those relationships stays green; a
# missing or $0-priced entry goes red.

def test_opus_5_5_prices_below_opus_5_on_a_1m_input_turn():
    """1M input on (anthropic, claude-opus-5-5) is non-zero and < opus-5."""
    usage = CanonicalUsage(input_tokens=1_000_000)
    new = estimate_usage_cost("claude-opus-5-5", usage, provider="anthropic")
    old = estimate_usage_cost("claude-opus-5", usage, provider="anthropic")
    assert new.amount_usd is not None and new.amount_usd > 0
    assert old.amount_usd is not None and old.amount_usd > 0
    assert new.amount_usd < old.amount_usd, (
        f"opus-5-5 ({new.amount_usd}) must cost less than opus-5 "
        f"({old.amount_usd}) — the announcement prices it 20% below."
    )


def test_opus_5_5_relay_spellings_price_identically_to_the_bare_vendor():
    """Every notional relay lane that appears in turns.db must price.

    claude-apr / claude-apx-N / claude-bpx-N are the provider strings the
    fleet's turn ledger actually records for Opus traffic. They route to the
    bare "anthropic" vendor via is_notional_anthropic_provider(), so a turn
    recorded under any of them must produce the SAME non-zero estimate as the
    bare name — never billing_mode="unknown" / $0.
    """
    usage = CanonicalUsage(input_tokens=1_000_000)
    bare = estimate_usage_cost("claude-opus-5-5", usage, provider="anthropic")
    assert bare.amount_usd is not None and bare.amount_usd > 0
    for lane in ("claude-apr", "claude-apx-1", "claude-bpx-22", "claude-bpx-3"):
        got = estimate_usage_cost("claude-opus-5-5", usage, provider=lane)
        assert got.status != "unknown", lane
        assert got.amount_usd == bare.amount_usd, lane
        old = estimate_usage_cost("claude-opus-5", usage, provider=lane)
        assert got.amount_usd < old.amount_usd, lane


def test_opus_5_5_cache_read_is_cheaper_than_opus_5():
    """Cache reads are the dominant agentic-coding cost; 0.05x input here."""
    new = get_pricing_entry("claude-opus-5-5", provider="anthropic")
    old = get_pricing_entry("claude-opus-5", provider="anthropic")
    assert new is not None and old is not None
    assert new.cache_read_cost_per_million > 0
    assert new.cache_read_cost_per_million < old.cache_read_cost_per_million
    assert new.cache_write_cost_per_million < old.cache_write_cost_per_million


def test_opus_5_5_fast_mode_costs_double_the_standard_tier():
    """Announcement: fast mode is $8/$40 against the standard $4/$20."""
    std = get_pricing_entry("claude-opus-5-5", provider="anthropic")
    fast = get_pricing_entry("claude-opus-5-5-fast", provider="anthropic")
    assert std is not None and fast is not None
    assert fast.input_cost_per_million == std.input_cost_per_million * 2
    assert fast.output_cost_per_million == std.output_cost_per_million * 2


def test_opus_5_5_dot_notation_resolves_to_the_same_entry():
    """``claude-opus-5.5`` normalizes onto the hyphenated key."""
    dotted = get_pricing_entry("claude-opus-5.5", provider="anthropic")
    hyphen = get_pricing_entry("claude-opus-5-5", provider="anthropic")
    assert dotted is not None and hyphen is not None
    assert dotted.input_cost_per_million == hyphen.input_cost_per_million
    assert dotted.output_cost_per_million == hyphen.output_cost_per_million


# ── OpenAI GPT-5.5 / GPT-5.4 / GPT-5.4 mini / GPT-5-Codex (codex-cli lane) ──
# Standard list rates from https://developers.openai.com/api/docs/pricing
# (read 2026-09-27). 13,338 codex-cli rows priced NULL before these rows
# existed (t_4a976965). Contract: each id the Codex CLI records prices on the
# bare "openai" route AND the notional "openai-codex" route, from the curated
# snapshot, with cached input at 0.1x input.


@pytest.mark.parametrize(
    "model,inp,out,cached",
    [
        ("gpt-5.5", "5.00", "30.00", "0.50"),
        ("gpt-5.4", "2.50", "15.00", "0.25"),
        ("gpt-5.4-mini", "0.75", "4.50", "0.075"),
        ("gpt-5-codex", "1.25", "10.00", "0.125"),
    ],
)
@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
def test_codex_cli_openai_models_price_from_snapshot(model, inp, out, cached, provider):
    result = estimate_usage_cost(
        model,
        CanonicalUsage(
            input_tokens=100_000, output_tokens=100_000, cache_read_tokens=100_000
        ),
        provider=provider,
    )
    assert result.status != "unknown"
    assert result.cost_input_usd == Decimal(inp) / 10
    assert result.cost_output_usd == Decimal(out) / 10
    assert result.cost_cache_read_usd == Decimal(cached) / 10
    assert Decimal(cached) * 10 == Decimal(inp)


@pytest.mark.parametrize(
    "model,inp_above,out_above",
    [("gpt-5.5", "10.00", "45.00"), ("gpt-5.4", "5.00", "22.50")],
)
def test_gpt55_gpt54_above_272k_uses_whole_request_tier(model, inp_above, out_above):
    above = estimate_usage_cost(
        model,
        CanonicalUsage(input_tokens=300_000, output_tokens=10_000),
        provider="openai",
    )
    assert above.cost_input_usd == Decimal("0.3") * Decimal(inp_above)
    assert above.cost_output_usd == Decimal("0.01") * Decimal(out_above)


def test_codex_auto_review_stays_unknown():
    """Hidden Codex-internal slug with no published price and no named
    underlying model: never guess a rate for it."""
    result = estimate_usage_cost(
        "codex-auto-review",
        CanonicalUsage(input_tokens=1_000, output_tokens=100),
        provider="openai",
    )
    assert result.amount_usd is None


@pytest.mark.parametrize("provider,model", [
    ("kimi-code", "kimi-k3"),
    ("cpa", "kimi-k3"),
    ("cpa", "k3"),
    ("cpa", "k3-256k"),
])
def test_kimi_k3_lanes_price_from_the_one_moonshot_row(provider, model):
    """Every lane that serves Kimi K3 prices from the single moonshotai/kimi-k3 row
    (tokens-reprice-sweep paged kimi-code/kimi-k3 and cpa/kimi-k3 as unpriced,
    t_d77c1865 / t_a0cdc01a). Relation, not a URL snapshot: the lane's entry IS the
    vendor row, so a re-sourced vendor row cannot strand a lane."""
    vendor_row = get_pricing_entry("kimi-k3", provider="moonshotai")
    assert vendor_row is not None
    assert get_pricing_entry(model, provider=provider) == vendor_row
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    result = estimate_usage_cost(model, usage, provider=provider)
    assert result.amount_usd is not None and result.status == "estimated"


def test_cpa_non_k3_kimi_id_stays_unpriced():
    """kimi-for-coding is a different model family: no borrowed K3 rate."""
    assert get_pricing_entry("kimi-for-coding", provider="cpa") is None


def test_openrouter_kimi_k3_prices_from_snapshot_without_catalog(monkeypatch):
    """moonshotai/kimi-k3 on the openrouter route prices from the curated row,
    never the live catalog (t_01655aa1: subs.ace ledger NULL-priced these)."""
    def _no_catalog(route):
        raise AssertionError(f"external catalog consulted for {route.model}")

    monkeypatch.setattr("agent.usage_pricing._external_pricing_entry", _no_catalog)
    entry = get_pricing_entry("moonshotai/kimi-k3", provider="openrouter")
    assert entry is not None and entry.source == "official_docs_snapshot"
    assert entry.source_url == "https://openrouter.ai/moonshotai/kimi-k3"
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    result = estimate_usage_cost("moonshotai/kimi-k3", usage, provider="openrouter")
    # 3.00 + 15.00 + 0.30
    assert result.amount_usd is not None and float(result.amount_usd) == 18.30  # type: ignore[arg-type]



@pytest.mark.parametrize("provider,model,expected", [
    ("cpa", "kimi-k3.1-pro", 12.20),             # 2.00 + 10.00 + 0.20
    ("kimi-code", "kimi-k3.1-pro", 12.20),
    ("cpa", "kimi-k3.1-pro-highspeed", 24.40),   # 4.00 + 20.00 + 0.40
    ("openrouter", "moonshotai/kimi-k3.1-pro", 12.20),
])
def test_kimi_k3_1_pro_lanes_have_their_own_rows(provider, model, expected):
    """K3.1 Pro (2026-10-23) is repriced vs K3 and must never borrow the K3 row:
    the kimi-k3 normalizer keys on exact ids, so k3.1 needs its own priced rows or
    every cpa turn records cost_status=unknown (measured 2026-10-28 on the first
    daedalus-kimi / athena-kimi turns)."""
    k3 = get_pricing_entry("kimi-k3", provider="moonshotai")
    entry = get_pricing_entry(model, provider=provider)
    assert entry is not None and entry != k3
    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    result = estimate_usage_cost(model, usage, provider=provider)
    assert result.amount_usd is not None
    assert round(float(result.amount_usd), 2) == expected  # type: ignore[arg-type]

# ── Anthropic Claude Sonnet 5.5 (launched 2026-09-28) ────────────────────────
# Behaviour contracts from the announcement: 1M context, $2/$10 in/out, $0.20
# cache read. The older claude-sonnet-5 row must keep pricing (ADD-KEEP).

def test_sonnet_5_5_has_1m_context():
    from agent.model_metadata import get_model_context_length

    assert get_model_context_length("claude-sonnet-5-5") == 1_000_000


def test_sonnet_5_5_prices_at_launch_rates_and_sonnet_5_still_prices():
    usage = CanonicalUsage(
        input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000
    )
    new = estimate_usage_cost("claude-sonnet-5-5", usage, provider="anthropic")
    row = get_pricing_entry("claude-sonnet-5-5", provider="anthropic")
    assert row is not None
    expected = row.input_cost_per_million + row.output_cost_per_million + row.cache_read_cost_per_million
    assert new.amount_usd == expected
    old = estimate_usage_cost("claude-sonnet-5", usage, provider="anthropic")
    assert old.amount_usd is not None and old.amount_usd > 0


def _anthropic_usage(speed=None):
    """Canonical usage from an Anthropic-shaped usage payload; ``speed`` rides ``raw_usage``."""
    payload = {"input_tokens": 100_000, "output_tokens": 10_000, "cache_read_input_tokens": 200_000, "cache_creation_input_tokens": 50_000}
    if speed:
        payload["speed"] = speed
    return normalize_usage(payload, provider="anthropic", api_mode="anthropic_messages")


def test_anthropic_fast_mode_responses_price_from_the_fast_rate_row():
    from agent.model_metadata import _ANTHROPIC_FAST_MODE_MODELS
    from agent.usage_pricing import _ANTHROPIC_FAST_MODE_PRICING

    # Every model the fast-mode gate sends ``speed`` to has a fast rate and a standard rate.
    assert set(_ANTHROPIC_FAST_MODE_PRICING) == set(_ANTHROPIC_FAST_MODE_MODELS)
    for model in _ANTHROPIC_FAST_MODE_MODELS:
        standard_entry = get_pricing_entry(model, provider="anthropic")
        assert standard_entry is not None
        fast = estimate_usage_cost(model, _anthropic_usage("fast"), provider="anthropic")
        standard = estimate_usage_cost(model, _anthropic_usage(), provider="anthropic")
        assert fast.pricing_version == _ANTHROPIC_FAST_MODE_PRICING[model].pricing_version
        assert standard.pricing_version == standard_entry.pricing_version
        assert fast.amount_usd > standard.amount_usd
        # A response the API reports as standard speed is billed like one without the field.
        assert estimate_usage_cost(model, _anthropic_usage("standard"), provider="anthropic").amount_usd == standard.amount_usd
    # Vendor-prefixed, dotted ids price from the same fast row.
    assert estimate_usage_cost("anthropic/claude-opus-5.5", _anthropic_usage("fast"), provider="anthropic").amount_usd == (
        estimate_usage_cost("claude-opus-5-5", _anthropic_usage("fast"), provider="anthropic").amount_usd
    )


def test_anthropic_fast_response_without_a_fast_rate_is_unknown():
    result = estimate_usage_cost("claude-sonnet-4-6", _anthropic_usage("fast"), provider="anthropic")
    assert result.amount_usd is None
    assert result.status == "unknown"


# ── Anthropic Claude Haiku 5.5 ───────────────────────────────────────────────
# Behaviour contracts from docs.claude.com/en/docs/models/haiku-5-5/overview: 1M
# context, prompt-size tiered pricing (whole request re-priced above 100K prompt
# tokens). claude-haiku-4-5 keeps its 200K window and its price (ADD-KEEP).

def test_haiku_5_5_has_1m_context_and_haiku_4_5_keeps_200k():
    from agent.model_metadata import get_model_context_length

    assert get_model_context_length("claude-haiku-5-5") == 1_000_000
    assert get_model_context_length("claude-haiku-4-5") == 200_000


def test_haiku_5_5_whole_request_tier_above_100k_prompt_tokens():
    entry = _OFFICIAL_DOCS_PRICING[("anthropic", "claude-haiku-5-5")]
    below_usage = CanonicalUsage(
        input_tokens=50_000, output_tokens=10_000, cache_read_tokens=40_000, cache_write_tokens=10_000
    )  # prompt = 100_000, not above the threshold
    above_usage = CanonicalUsage(
        input_tokens=50_000, output_tokens=10_000, cache_read_tokens=40_000, cache_write_tokens=10_001
    )
    below = estimate_usage_cost("claude-haiku-5-5", below_usage, provider="anthropic")
    above = estimate_usage_cost("claude-haiku-5-5", above_usage, provider="anthropic")

    assert below.amount_usd == (
        Decimal(50_000) * entry.input_cost_per_million
        + Decimal(10_000) * entry.output_cost_per_million
        + Decimal(40_000) * entry.cache_read_cost_per_million
        + Decimal(10_000) * entry.cache_write_cost_per_million
    ) / Decimal(1_000_000)
    assert above.amount_usd == (
        Decimal(50_000) * entry.input_cost_per_million_above
        + Decimal(10_000) * entry.output_cost_per_million_above
        + Decimal(40_000) * entry.cache_read_cost_per_million_above
        + Decimal(10_001) * entry.cache_write_cost_per_million_above
    ) / Decimal(1_000_000)
    assert below.amount_usd < above.amount_usd
    old = estimate_usage_cost("claude-haiku-4-5", below_usage, provider="anthropic")
    assert old.amount_usd is not None and old.amount_usd > 0


# t_22b11caa: models.dev-repriced rows. 1k in / 1k out / 10k cache_read turn, exact Decimal.
_REPRICED_TURN = CanonicalUsage(input_tokens=1_000, output_tokens=1_000, cache_read_tokens=10_000)


@pytest.mark.parametrize(("provider", "model", "expected"), [
    ("anthropic", "claude-sonnet-5", Decimal("0.014")),
    ("anthropic", "claude-sonnet-5-5", Decimal("0.013")),
    ("google", "gemini-2.5-flash", Decimal("0.0031")),
    ("google", "gemini-3.6-flash", Decimal("0.00525")),
    ("openai", "gpt-5.6-luna", Decimal("0.0016")),
    ("openai", "gpt-5.6-sol", Decimal("0.028")),
    ("openai", "gpt-5.6-terra", Decimal("0.016")),
    ("openai", "o3", Decimal("0.015")),
])
def test_repriced_rows_price_turn_at_models_dev_rates(provider, model, expected, monkeypatch):
    # Pinned at the 2026-10-08 reprice's validity window: gpt-5.6-sol switches on 2026-12-01,
    # gemini-3.6-flash on 2027-01-01 (t_e820dfb3).
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    monkeypatch.setattr(up, "_UTC_NOW", lambda: datetime(2026, 11, 30, 23, 59, tzinfo=UTC))
    assert estimate_usage_cost(model, _REPRICED_TURN, provider=provider).amount_usd == expected


def test_gpt_5_6_sol_272k_tier_crossing(monkeypatch):
    """Sol promo $4/$20 ends 2026-11-30 PT; $5/$30 (tier $10/$45) from 2026-12-01 PT (t_e820dfb3)."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    for now, want_below, want_above in (
        # 100k*$4 + 1k*$20 per M; 300k*$8 + 1k*$30 per M (whole-request tier)
        (datetime(2026, 12, 1, 7, 59, tzinfo=UTC), Decimal("0.42"), Decimal("2.43")),
        # 100k*$5 + 1k*$30 per M; 300k*$10 + 1k*$45 per M
        (datetime(2026, 12, 1, 8, 0, tzinfo=UTC), Decimal("0.53"), Decimal("3.045")),
    ):
        monkeypatch.setattr(up, "_UTC_NOW", lambda now=now: now)
        below = estimate_usage_cost(
            "gpt-5.6-sol", CanonicalUsage(input_tokens=100_000, output_tokens=1_000), provider="openai"
        )
        above = estimate_usage_cost(
            "gpt-5.6-sol", CanonicalUsage(input_tokens=300_000, output_tokens=1_000), provider="openai"
        )
        assert below.amount_usd == want_below, now
        assert above.amount_usd == want_above, now


def test_gemini_25_pro_prices_at_gemini_38_flash_rates_after_reroute(monkeypatch):
    """Since 2026-12-01 gemini-2.5-pro routes to gemini-3.8-flash at its rates: flat $0.75 / $3.75 /
    $0.075 through 2026-12-31, $1.50 / $7.50 / $0.15 from 2027-01-01 (t_e820dfb3)."""
    from datetime import datetime, timezone

    import agent.usage_pricing as up

    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    for now, want in ((datetime(2026, 12, 1, tzinfo=UTC), Decimal("4.575")),
                      (datetime(2027, 1, 1, tzinfo=UTC), Decimal("9.15"))):
        monkeypatch.setattr(up, "_UTC_NOW", lambda now=now: now)
        assert estimate_usage_cost("gemini-2.5-pro", usage, provider="google").amount_usd == want, now
        assert estimate_usage_cost("gemini-2.5-pro", usage, provider="google").amount_usd == \
            estimate_usage_cost("gemini-3.8-flash", usage, provider="google").amount_usd, now


def test_gemini_35_flash_prices_at_gemini_36_flash_rates_after_reroute(monkeypatch):
    """Google routes gemini-3.5-flash to gemini-3.6-flash, so both price the same on either side of
    the 2027-01-01 switch (t_20d54e5a)."""
    from datetime import datetime

    import agent.usage_pricing as up

    usage = CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    for now in (datetime(2026, 12, 31, 23, 59, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)):
        monkeypatch.setattr(up, "_UTC_NOW", lambda now=now: now)
        got = estimate_usage_cost("gemini-3.5-flash", usage, provider="google").amount_usd
        assert got is not None
        assert got == estimate_usage_cost("gemini-3.6-flash", usage, provider="google").amount_usd, now


def test_gemini_35_flash_keeps_its_own_rates_before_the_reroute():
    """A backfill prices a turn at its own time: $1.50 / $9 / $0.15 until the 2026-10-08 reroute,
    gemini-3.6-flash's rates from then on (t_b9038a73)."""
    from datetime import datetime

    from agent.usage_pricing import get_pricing_entry

    def rates(model, at):
        e = get_pricing_entry(model, provider="google", at=at)
        return e.input_cost_per_million, e.output_cost_per_million, e.cache_read_cost_per_million

    own = (Decimal("1.50"), Decimal("9.00"), Decimal("0.15"))
    for at in (datetime(2026, 7, 15, tzinfo=UTC), datetime(2026, 10, 7, 23, 59, tzinfo=UTC)):
        assert rates("gemini-3.5-flash", at) == own, at
    for at in (datetime(2026, 10, 8, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)):
        assert rates("gemini-3.5-flash", at) == rates("gemini-3.6-flash", at), at


def test_billing_provider_accepts_model_setup_spelling():
    # Prism 5def86d32cb5: model setup saves model.provider custom:gemini-bridge.
    from agent.dispatch_route import billing_provider_with_requested as b
    assert b("custom", "gemini-bridge") == "gemini-bridge"
    assert b("custom", "custom:gemini-bridge") == "gemini-bridge"
    assert b("custom", "custom:other") == "custom"
    assert b("custom", "custom") == "custom"
    assert b("openrouter", "custom:gemini-bridge") == "openrouter"


@pytest.mark.parametrize(
    "model,inp,out,read,write",
    [
        ("claude-mythos-5-2", "8.00", "40.00", "0.20", "10.00"),
        ("claude-mythos-5-1", "10.00", "50.00", "0.25", "12.50"),
        ("claude-mythos-5", "10.00", "50.00", "1.00", "12.50"),
    ],
)
def test_mythos_models_have_a_rate_on_every_claude_lane(model, inp, out, read, write):
    """Mythos had no rate at all: the unpriced-model sentinel paged for it on a pinned seat lane."""
    from decimal import Decimal

    from agent.usage_pricing import get_pricing_entry, is_known_model

    for provider in ("anthropic", "claude-alr", "claude-apx-26", "claude-alx-26", "claude-alx-0", "claude-btpx-26"):
        assert is_known_model(model, provider, None), provider
    entry = get_pricing_entry(model, provider="anthropic")
    assert entry is not None
    assert entry.input_cost_per_million == Decimal(inp)
    assert entry.output_cost_per_million == Decimal(out)
    assert entry.cache_read_cost_per_million == Decimal(read)
    assert entry.cache_write_cost_per_million == Decimal(write)
