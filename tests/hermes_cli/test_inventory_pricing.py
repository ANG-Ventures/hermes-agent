"""Tests for inventory._apply_pricing — the pricing/tier enrichment that

feeds the desktop GUI model picker (and onboarding) so it can show $/Mtok
columns + Free/Pro badges and gate paid models on free Nous accounts, the
same way the `hermes model` CLI picker does.
"""

from tests.usage_window_fixtures import usage_window
from threading import Event, current_thread

import pytest

import hermes_cli.inventory as inv
import hermes_cli.models as models_mod
from hermes_cli import models_pricing


@pytest.fixture(autouse=True)
def _models_dev_offline(monkeypatch):
    """The prewarm worker warms models.dev after pricing; keep that off the real network here."""
    from agent import models_dev as mdev

    def offline(**_kwargs):
        raise OSError("models.dev offline in test_inventory_pricing")

    monkeypatch.setattr(mdev, "_fetch_models_dev_from_network", offline)


def _patch_pricing(monkeypatch, *, free_tier, pricing, unavailable=None):
    monkeypatch.setattr(models_pricing, "get_pricing_for_provider", lambda slug, **kw: pricing.get(slug, {}))
    monkeypatch.setattr(models_mod, "check_nous_free_tier", lambda *, force_fresh=False: free_tier)
    monkeypatch.setattr(
        models_mod, "partition_nous_models_by_tier",
        lambda ids, pr, free_tier: (
            [m for m in ids if m not in (unavailable or [])],
            list(unavailable or []),
        ),
    )


def test_apply_pricing_formats_per_model_prices(monkeypatch):
    """Each model gets formatted input/output/cache + a free flag."""
    _patch_pricing(
        monkeypatch,
        free_tier=False,
        pricing={
            "openrouter": {
                "a/paid": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
                "b/free": {"prompt": "0", "completion": "0"},
            }
        },
    )
    rows = [{"slug": "openrouter", "models": ["a/paid", "b/free"]}]
    inv._apply_pricing(rows)

    pricing = rows[0]["pricing"]
    assert pricing["a/paid"] == {"input": "$3.00", "output": "$15.00", "cache": "$0.30", "free": False}
    assert pricing["b/free"]["free"] is True
    assert pricing["b/free"]["input"] == "free"


def test_apply_pricing_free_models_get_flat_100_percent_sale(monkeypatch):
    """Free models show -100% chrome; was_* only when original was served."""
    _patch_pricing(
        monkeypatch,
        free_tier=False,
        pricing={
            "nous": {
                "a/free": {
                    "prompt": "0",
                    "completion": "0",
                    "original": {
                        "prompt": "0.000002",
                        "completion": "0.00001",
                    },
                },
                "b/natively-free": {
                    "prompt": "0",
                    "completion": "0",
                },
            }
        },
    )
    rows = [{"slug": "nous", "models": ["a/free", "b/natively-free"]}]
    inv._apply_pricing(rows)
    free = rows[0]["pricing"]["a/free"]
    assert free["free"] is True
    assert free["discount_percent"] == 100
    assert free["was_input"] == "$2.00"
    assert free["was_output"] == "$10.00"
    native = rows[0]["pricing"]["b/natively-free"]
    assert native["free"] is True
    assert native["discount_percent"] == 100
    # No gateway original → no fabricated was prices.
    assert "was_input" not in native
    assert "was_output" not in native


def test_apply_pricing_omits_sale_when_original_not_cheaper(monkeypatch):
    _patch_pricing(
        monkeypatch,
        free_tier=False,
        pricing={
            "nous": {
                "a/eq": {
                    "prompt": "0.000002",
                    "completion": "0.00001",
                    "original": {
                        "prompt": "0.000002",
                        "completion": "0.00001",
                    },
                },
            }
        },
    )
    rows = [{"slug": "nous", "models": ["a/eq"]}]
    inv._apply_pricing(rows)
    assert "discount_percent" not in rows[0]["pricing"]["a/eq"]


def test_apply_pricing_window_plan_keeps_prices_and_stamps_plan_usage(monkeypatch):
    _patch_pricing(
        monkeypatch, free_tier=False,
        pricing={"nous": {
            "a/m": {"prompt": "0.000001", "completion": "0.000005", "usage_multiplier": 3},
            "base/m": {"prompt": "0.0000003", "completion": "0.0000006", "usage_multiplier": 1},
            "gift/m:free": {"prompt": "0", "completion": "0"},
        }},
    )
    monkeypatch.setattr(
        "hermes_cli.model_picker_usage.nous_picker_usage",
        lambda **_kw: __import__("hermes_cli.model_picker_usage", fromlist=["picker_usage_from_account"]).picker_usage_from_account(
            {"logged_in": True, "subscription": {"plan": "Window Plan"},
             "usage_window": usage_window(day_used_bp=1000, week_used_bp=500, top_tier_used_bp=0,
                                          day_resets_at_ms=1, week_resets_at_ms=2)}
        ),
    )
    monkeypatch.setattr("hermes_cli.model_picker_usage.usage_basis",
                        lambda: {"model_id": "base/m", "name": "Base Model"})
    rows = [{"slug": "nous", "models": ["a/m", "base/m", "gift/m:free"]}]
    inv._apply_pricing(rows)
    # Prices ride along with the plan so a client that opts into per-Mtok prices can show them;
    # the CLI picker still keys on plan_usage and paints the multiplier instead.
    assert rows[0]["pricing"]["a/m"] == {"input": "$1.00", "output": "$5.00", "cache": None, "free": False}
    assert rows[0]["pricing"]["base/m"]["input"] == "$0.30"
    assert rows[0]["plan_usage"]["kind"] == "usage_window"
    assert rows[0]["plan_usage"]["plan"] == "Window Plan"
    # The gateway's multipliers and basis, passed through; no Hermes-side tiers.
    assert rows[0]["usage_multipliers"] == {"a/m": 3, "base/m": 1}
    assert rows[0]["usage_basis"] == "base/m"
    assert rows[0]["usage_basis_name"] == "Base Model"
    assert rows[0]["usage_free_models"] == ["gift/m:free"]
    assert "usage_levels" not in rows[0] and "cost_intensity" not in rows[0]


def test_apply_pricing_credit_grant_keeps_prices_and_stamps_plan_usage(monkeypatch):
    _patch_pricing(
        monkeypatch, free_tier=False,
        pricing={"nous": {"a/m": {"prompt": "0.000001", "completion": "0.000005"}}},
    )
    monkeypatch.setattr(
        "hermes_cli.model_picker_usage.nous_picker_usage",
        lambda **_kw: __import__("hermes_cli.model_picker_usage", fromlist=["picker_usage_from_account"]).picker_usage_from_account(
            {"logged_in": True,
             "subscription": {"plan": "Credit Plan", "monthly_credits": 20, "credits_remaining": 8},
             "paid_service_access_info": {"subscription_credits_remaining": 8}}
        ),
    )
    rows = [{"slug": "nous", "models": ["a/m"]}]
    inv._apply_pricing(rows)
    assert rows[0]["pricing"]["a/m"]["input"] == "$1.00"
    # A credit-grant row is exactly main's: prices, no plan_usage.
    assert "plan_usage" not in rows[0]


def test_model_options_cold_pricing_fetch_runs_off_the_request_path(monkeypatch):
    """A cold pricing endpoint must not delay the first picker payload."""
    # Thread identity and event order, not a stopwatch: a network fetch made on the caller's
    # thread is the regression; one in the background is held open until the test releases it,
    # so the payload must come back while that fetch is still unfinished.
    request_thread = current_thread()
    fetched_on_request_path = Event()
    fetch_started = Event()
    fetch_finished = Event()
    release_fetch = Event()

    def fake_pricing(_slug, *, force_refresh=False, cached_only=False):
        if cached_only:
            return {}
        if current_thread() is request_thread:
            fetched_on_request_path.set()
            return {}
        fetch_started.set()
        release_fetch.wait(timeout=30)
        fetch_finished.set()
        return {}

    row = {
        "slug": "openrouter",
        "name": "OpenRouter",
        "models": ["vendor/model"],
        "total_models": 1,
        "is_current": True,
        "is_user_defined": False,
        "source": "built-in",
    }
    monkeypatch.setattr(models_pricing, "get_pricing_for_provider", fake_pricing)
    monkeypatch.setattr(
        "hermes_cli.model_switch.list_authenticated_providers",
        lambda **_kwargs: [row],
    )
    monkeypatch.setattr(inv, "_moa_provider_row", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(inv, "_apply_capabilities", lambda _rows, **_kwargs: None)
    monkeypatch.setattr(inv, "_apply_featured", lambda _rows, **_kwargs: None)
    # The aggregator dedup asks models.dev about the row; in a cold process that is a live network
    # fetch, which is not the pricing path this bound is about (CI saw it take 9.5 s).
    monkeypatch.setattr(inv, "_strip_aggregator_overlaps", lambda _rows: None)
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})
    # Hermetic models.dev: with a cold registry, _strip_aggregator_overlaps -> is_routing_aggregator
    # -> get_provider fetched https://models.dev/api.json on this thread (2.65 s in a cProfile on
    # a CI host, t_5ed2f92b). A warm registry keeps the picker on its cache path; the seam records
    # any fetch that still gets through.
    from agent import models_dev as mdev

    models_dev_fetches: list[str] = []

    def no_models_dev_network(**_kwargs):
        models_dev_fetches.append(current_thread().name)
        raise AssertionError("models.dev network fetch in a hermetic test")

    monkeypatch.setattr(mdev, "_fetch_models_dev_from_network", no_models_dev_network)
    monkeypatch.setattr(mdev, "_models_dev_cache", {
        "openrouter": {"id": "openrouter", "name": "OpenRouter", "env": ["OPENROUTER_API_KEY"],
                       "api": "https://openrouter.ai/api/v1", "models": {}},
    })
    monkeypatch.setattr(mdev, "_models_dev_cache_time", float("inf"))

    try:
        payload = inv.build_model_options_payload(
            inv.ConfigContext(
                current_provider="openrouter",
                current_model="vendor/model",
                current_base_url="",
                user_providers={},
                custom_providers=[],
            )
        )
        assert not fetched_on_request_path.is_set(), "cold pricing fetch ran on the request path"
        assert not fetch_finished.is_set(), "picker payload waited for the cold pricing fetch"
        assert payload["providers"][0]["slug"] == "openrouter"
        assert "pricing" not in payload["providers"][0]
        assert fetch_started.wait(timeout=30), "pricing should prewarm in the background"
        assert not fetch_finished.is_set()
        assert models_dev_fetches == [], f"models.dev fetched on {models_dev_fetches}"
    finally:
        threads = list(inv._pricing_prewarm_threads.values())
        release_fetch.set()
        for thread in threads:
            thread.join(timeout=10)


def test_cold_nous_entitlement_keeps_models_unselectable(monkeypatch):
    """A cold nonblocking response must not expose paid models fail-open."""
    monkeypatch.setattr(models_pricing, "get_pricing_for_provider", lambda *_args, **_kwargs: {}
    )
    monkeypatch.setattr(models_mod, "get_cached_nous_free_tier", lambda: None)
    rows = [{"slug": "nous", "models": ["free/model", "paid/model"]}]

    inv._apply_pricing(rows, cached_only=True)

    assert rows[0]["free_tier_pending"] is True
    assert rows[0]["unavailable_models"] == ["free/model", "paid/model"]
    # The whole list renders locked — the picker's per-provider warning
    # surface must say why, without clobbering an existing auth warning.
    assert "entitlement" in rows[0]["warning"]

    rows = [{"slug": "nous", "models": ["m"], "warning": "paste NOUS_API_KEY to activate"}]
    inv._apply_pricing(rows, cached_only=True)
    assert rows[0]["warning"] == "paste NOUS_API_KEY to activate"


def test_prewarm_preserves_context_and_runs_once_per_profile(tmp_path, monkeypatch):
    """Concurrent multiplex profiles retain their own home and secret scope."""
    from agent.secret_scope import (
        current_secret_scope,
        reset_secret_scope,
        set_secret_scope,
    )
    from hermes_constants import (
        hermes_home_key,
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})
    release = Event()
    started = {"a": Event(), "b": Event()}
    observed = {}

    def capture_context(_rows):
        scope = current_secret_scope()
        label = scope["PROFILE_MARKER"]
        observed[label] = (hermes_home_key(), dict(scope))
        started[label].set()
        release.wait(timeout=30)

    monkeypatch.setattr(inv, "_apply_pricing", capture_context)

    threads = []
    try:
        for label in ("a", "b"):
            home = tmp_path / label
            home_token = set_hermes_home_override(str(home))
            secret_token = set_secret_scope({"PROFILE_MARKER": label})
            try:
                threads.append(inv._prewarm_pricing_async([{"models": []}]))
            finally:
                reset_secret_scope(secret_token)
                reset_hermes_home_override(home_token)

        assert threads[0] is not threads[1]
        assert started["a"].wait(timeout=10)
        assert started["b"].wait(timeout=10)
        assert observed["a"] == (
            hermes_home_key(tmp_path / "a"),
            {"PROFILE_MARKER": "a"},
        )
        assert observed["b"] == (
            hermes_home_key(tmp_path / "b"),
            {"PROFILE_MARKER": "b"},
        )
    finally:
        release.set()
        for thread in threads:
            if thread is not None:
                thread.join(timeout=10)


def test_prewarm_deduplicates_inflight_scope_and_cleans_up(monkeypatch):
    """Rapid opens share one worker, then a completed scope can run again."""
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})
    started = Event()
    release = Event()
    calls = []

    def blocked_prewarm(_rows):
        calls.append(None)
        started.set()
        release.wait(timeout=30)

    monkeypatch.setattr(inv, "_apply_pricing", blocked_prewarm)
    rows = [{"slug": "openrouter", "models": ["vendor/model"]}]

    first = inv._prewarm_pricing_async(rows)
    try:
        assert started.wait(timeout=10)
        second = inv._prewarm_pricing_async(rows)
        assert second is first
        assert len(calls) == 1
    finally:
        release.set()
        first.join(timeout=10)

    assert not first.is_alive()
    assert inv._pricing_prewarm_threads == {}

    retry = inv._prewarm_pricing_async(rows)
    retry.join(timeout=10)
    assert retry is not first
    assert len(calls) == 2
    assert inv._pricing_prewarm_threads == {}


def test_prewarm_endpoint_rotation_starts_a_new_worker(tmp_path, monkeypatch):
    """A live endpoint-A worker must not suppress endpoint B for its profile."""
    from hermes_constants import (
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    endpoint_a = "https://endpoint-a.example"
    endpoint_b = "https://endpoint-b.example"
    active_endpoint = {"value": endpoint_a}
    started = {endpoint_a: Event(), endpoint_b: Event()}
    release_a = Event()
    expected = {
        endpoint_a: {"a/model": {"prompt": "1", "completion": "2"}},
        endpoint_b: {"b/model": {"prompt": "3", "completion": "4"}},
    }
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})
    monkeypatch.setattr(models_pricing, "_pricing_cache", {})
    monkeypatch.setattr(models_pricing, "_pricing_cache_retry_after", {})
    monkeypatch.setattr(models_pricing, "_pricing_provider_cache_keys", {})
    monkeypatch.setattr(models_pricing, "_resolve_nous_pricing_credentials",
        lambda: ("", active_endpoint["value"]),
    )

    def fetch_pricing(*, base_url, **_kwargs):
        started[base_url].set()
        if base_url == endpoint_a:
            release_a.wait(timeout=30)
        return models_pricing._cache_catalog(base_url, expected[base_url])

    monkeypatch.setattr(models_pricing, "fetch_models_with_pricing", fetch_pricing)
    monkeypatch.setattr(
        inv,
        "_apply_pricing",
        lambda _rows: models_pricing.get_pricing_for_provider("nous"),
    )

    token = set_hermes_home_override(str(tmp_path / "profile"))
    threads = []
    try:
        threads.append(
            inv._prewarm_pricing_async(
                [{"slug": "nous", "models": ["a/model"]}],
                current_provider="nous",
                current_base_url=endpoint_a,
            )
        )
        assert started[endpoint_a].wait(timeout=10)

        active_endpoint["value"] = endpoint_b
        threads.append(
            inv._prewarm_pricing_async(
                [{"slug": "nous", "models": ["b/model"]}],
                current_provider="nous",
                current_base_url=endpoint_b,
            )
        )

        assert threads[0] is not threads[1]
        assert started[endpoint_b].wait(timeout=10)
        threads[1].join(timeout=10)
        assert not threads[1].is_alive()
        assert models_pricing.get_pricing_for_provider(
            "nous", cached_only=True
        ) == expected[endpoint_b]
    finally:
        release_a.set()
        for thread in threads:
            if thread is not None:
                thread.join(timeout=10)
        reset_hermes_home_override(token)


def test_prewarm_nous_rotation_when_another_provider_is_current(tmp_path, monkeypatch):
    """Nous endpoint identity must not depend on Nous being selected."""
    from hermes_constants import (
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    endpoint_a = "https://endpoint-a.example"
    endpoint_b = "https://endpoint-b.example"
    active_endpoint = {"value": endpoint_a}
    started = {endpoint_a: Event(), endpoint_b: Event()}
    release_a = Event()
    expected = {
        endpoint_a: {"a/model": {"prompt": "1", "completion": "2"}},
        endpoint_b: {"b/model": {"prompt": "3", "completion": "4"}},
    }
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})
    monkeypatch.setattr(models_pricing, "_pricing_cache", {})
    monkeypatch.setattr(models_pricing, "_pricing_cache_retry_after", {})
    monkeypatch.setattr(models_pricing, "_pricing_provider_cache_keys", {})
    monkeypatch.setattr(models_pricing, "get_cached_nous_inference_base_url",
        lambda: active_endpoint["value"],
    )
    monkeypatch.setattr(models_pricing, "_resolve_nous_pricing_credentials",
        lambda: ("", active_endpoint["value"]),
    )

    def fetch_pricing(*, base_url, **_kwargs):
        started[base_url].set()
        if base_url == endpoint_a:
            release_a.wait(timeout=30)
        return models_pricing._cache_catalog(base_url, expected[base_url])

    monkeypatch.setattr(models_pricing, "fetch_models_with_pricing", fetch_pricing)
    monkeypatch.setattr(
        inv,
        "_apply_pricing",
        lambda _rows: models_pricing.get_pricing_for_provider("nous"),
    )

    token = set_hermes_home_override(str(tmp_path / "profile"))
    threads = []
    try:
        threads.append(
            inv._prewarm_pricing_async(
                [{"slug": "nous", "models": ["a/model"]}],
                current_provider="openrouter",
                current_base_url="https://openrouter.ai/api/v1",
            )
        )
        assert started[endpoint_a].wait(timeout=10)

        active_endpoint["value"] = endpoint_b
        threads.append(
            inv._prewarm_pricing_async(
                [{"slug": "nous", "models": ["b/model"]}],
                current_provider="openrouter",
                current_base_url="https://openrouter.ai/api/v1",
            )
        )

        assert threads[0] is not threads[1]
        assert started[endpoint_b].wait(timeout=10)
        threads[1].join(timeout=10)
        assert not threads[1].is_alive()
        assert models_pricing.get_pricing_for_provider(
            "nous", cached_only=True
        ) == expected[endpoint_b]
    finally:
        release_a.set()
        for thread in threads:
            if thread is not None:
                thread.join(timeout=10)
        reset_hermes_home_override(token)


def test_cached_only_pricing_returns_a_warm_value_without_fetching(monkeypatch):
    """Cache-only picker reads preserve pricing once the prewarm completes."""
    cache_key = "https://openrouter.ai/api"
    expected = {"vendor/model": {"prompt": "0.000001", "completion": "0.000002"}}
    monkeypatch.setattr(models_pricing, "_pricing_cache", {cache_key: expected})
    monkeypatch.setattr(models_pricing, "_pricing_cache_retry_after", {})
    monkeypatch.setattr(models_pricing, "_pricing_provider_cache_keys", {})
    monkeypatch.setattr(models_pricing, "fetch_models_with_pricing",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("network fetch started")),
    )

    assert models_pricing.get_pricing_for_provider(
        "openrouter", cached_only=True
    ) == expected


def test_custom_provider_with_proven_upstream_reuses_canonical_pricing_source(monkeypatch):
    """A custom row borrows a priced source only when its endpoint proves that source."""
    expected = {"vendor/model": {"prompt": "0.000001", "completion": "0.000002"}}
    fetch_calls = []

    def fetcher(*, force_refresh=False):
        fetch_calls.append(force_refresh)
        return expected

    cached_calls = []
    monkeypatch.setitem(models_pricing._PRICING_FETCHERS, "openrouter", fetcher)
    monkeypatch.setattr(
        models_pricing,
        "_cached_only_pricing",
        lambda provider: cached_calls.append(provider) or expected,
    )

    assert models_pricing.get_pricing_for_provider(
        "custom:openrouter", base_url="https://openrouter.ai/api/v1"
    ) == expected
    assert fetch_calls == [False]
    assert models_pricing.get_pricing_for_provider(
        "custom:unrelated-name", base_url="https://openrouter.ai/api/v1", cached_only=True
    ) == expected
    assert cached_calls == ["openrouter"]
    assert (
        models_pricing.pricing_cache_scope("custom:unrelated-name", base_url="https://openrouter.ai/api/v1")
        == models_pricing.pricing_cache_scope("openrouter")
    )


def test_custom_provider_pricing_fails_closed_without_a_proven_upstream(monkeypatch):
    """A shadowed canonical slug or empty suffix never leaks canonical prices to a proxy."""
    monkeypatch.setitem(
        models_pricing._PRICING_FETCHERS,
        "openrouter",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("custom proxy fetched OpenRouter pricing")),
    )
    monkeypatch.setattr(models_pricing, "_cached_only_pricing",
        lambda _provider: (_ for _ in ()).throw(AssertionError("custom proxy read canonical cache")),
    )

    assert models_pricing.get_pricing_for_provider(
        "custom:openrouter", base_url="https://proxy.example/v1"
    ) == {}
    assert models_pricing.get_pricing_for_provider("custom:") == {}
    assert models_pricing.pricing_cache_scope("custom:openrouter", base_url="https://proxy.example/v1") == ""


@pytest.mark.parametrize("base_url", [
    "https://openrouter.ai.attacker.invalid/v1",
    "https://not-openrouter.ai/v1",
    "https://ai-gateway.vercel.sh.attacker.invalid/v1",
])
def test_custom_provider_pricing_rejects_lookalike_upstream_hosts(monkeypatch, base_url):
    """A hostname merely containing a priced provider's hostname is still an untrusted proxy."""
    monkeypatch.setitem(
        models_pricing._PRICING_FETCHERS,
        "openrouter",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("lookalike host fetched OpenRouter pricing")),
    )

    assert models_pricing.get_pricing_for_provider(
        "custom:any-name", base_url=base_url
    ) == {}


def test_custom_provider_alias_uses_proven_canonical_upstream(monkeypatch):
    """A Vercel-named row on the real AI Gateway uses its canonical pricing cache."""
    expected = {"vendor/model": {"prompt": "0.000001", "completion": "0.000002"}}
    monkeypatch.setattr(models_pricing, "_cached_only_pricing", lambda provider: expected if provider == "ai-gateway" else {})

    assert models_pricing.get_pricing_for_provider(
        "custom:vercel", base_url="https://ai-gateway.vercel.sh/v1", cached_only=True
    ) == expected
    assert (
        models_pricing.pricing_cache_scope("custom:vercel", base_url="https://ai-gateway.vercel.sh/v1")
        == models_pricing.pricing_cache_scope("ai-gateway")
    )


def test_apply_pricing_uses_custom_row_endpoint_identity(monkeypatch):
    """The picker prices an actual OpenRouter row but leaves a canonical-named proxy unpriced."""
    expected = {"vendor/model": {"prompt": "0.000003", "completion": "0.000015"}}
    calls = []

    def pricing(provider, **kwargs):
        calls.append((provider, kwargs))
        return expected if kwargs.get("base_url") == "https://openrouter.ai/api/v1" else {}

    monkeypatch.setattr(models_pricing, "get_pricing_for_provider", pricing)
    rows = [
        {"slug": "custom:openrouter", "api_url": "https://openrouter.ai/api/v1", "models": ["vendor/model"]},
        {"slug": "custom:openrouter", "api_url": "https://proxy.example/v1", "models": ["vendor/model"]},
    ]

    inv._apply_pricing(rows, cached_only=True)

    assert rows[0]["pricing"]["vendor/model"] == {
        "input": "$3.00", "output": "$15.00", "cache": None, "free": False,
    }
    assert "pricing" not in rows[1]
    assert calls == [
        ("custom:openrouter", {"base_url": "https://openrouter.ai/api/v1", "cached_only": True}),
        ("custom:openrouter", {"base_url": "https://proxy.example/v1", "cached_only": True}),
    ]


def test_prewarm_cache_scope_uses_custom_row_endpoint_identity(monkeypatch):
    """Prewarm resolves a custom row with the same endpoint evidence as pricing lookup."""
    observed = []
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})
    monkeypatch.setattr(
        models_pricing,
        "pricing_cache_scope",
        lambda provider, **kwargs: observed.append((provider, kwargs)) or "openrouter-scope",
    )
    monkeypatch.setattr(inv, "_apply_pricing", lambda _rows: None)

    thread = inv._prewarm_pricing_async([
        {"slug": "custom:unrelated-name", "api_url": "https://openrouter.ai/api/v1", "models": ["vendor/model"]},
    ])
    thread.join(timeout=10)

    assert observed == [(
        "custom:unrelated-name",
        {"base_url": "https://openrouter.ai/api/v1", "current_provider": "", "current_base_url": ""},
    )]


def test_cached_only_dynamic_pricing_is_profile_scoped(tmp_path, monkeypatch):
    """Alternating profiles read the endpoint each profile warmed."""
    from hermes_constants import (
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    endpoint_a = "https://profile-a.example"
    endpoint_b = "https://profile-b.example"
    expected_a = {"a/model": {"prompt": "1", "completion": "2"}}
    expected_b = {"b/model": {"prompt": "3", "completion": "4"}}
    monkeypatch.setattr(models_pricing, "_pricing_cache",
        {endpoint_a: expected_a, endpoint_b: expected_b},
    )
    monkeypatch.setattr(models_pricing, "_pricing_cache_retry_after", {})
    monkeypatch.setattr(models_pricing, "_pricing_provider_cache_keys", {})
    active_endpoint = {"value": endpoint_a}
    monkeypatch.setattr(models_pricing, "_resolve_nous_pricing_credentials",
        lambda: ("", active_endpoint["value"]),
    )
    monkeypatch.setattr(models_pricing, "fetch_models_with_pricing",
        lambda **kwargs: models_pricing._pricing_cache[kwargs["base_url"]],
    )

    def in_profile(home, endpoint, *, cached_only):
        token = set_hermes_home_override(str(home))
        active_endpoint["value"] = endpoint
        try:
            return models_pricing.get_pricing_for_provider(
                "nous", cached_only=cached_only
            )
        finally:
            reset_hermes_home_override(token)

    assert in_profile(tmp_path / "a", endpoint_a, cached_only=False) == expected_a
    assert in_profile(tmp_path / "b", endpoint_b, cached_only=False) == expected_b
    assert in_profile(tmp_path / "a", endpoint_b, cached_only=True) == expected_a
    assert in_profile(tmp_path / "b", endpoint_a, cached_only=True) == expected_b




def test_model_options_cold_models_dev_never_fetches_on_the_request_path(monkeypatch, tmp_path):
    """Cold models.dev (no memory, no disk cache) and an unreachable network: the picker payload
    still comes back, and no models.dev fetch runs on the caller's thread (t_61c97038). Before,
    _strip_aggregator_overlaps -> is_aggregator -> get_provider(allow_network=True) made a
    foreground fetch here, bounded only by requests' (5 s connect, 10 s read) timeout."""
    from agent import models_dev as mdev

    request_thread = current_thread()
    fetch_threads: list[str] = []
    request_path_fetches: list[str] = []

    def unreachable(**_kwargs):
        fetch_threads.append(current_thread().name)
        if current_thread() is request_thread:
            request_path_fetches.append(current_thread().name)
        raise OSError("models.dev unreachable (test seam)")

    monkeypatch.setattr(mdev, "_fetch_models_dev_from_network", unreachable)
    monkeypatch.setattr(mdev, "_get_cache_path", lambda: tmp_path / "models_dev_cache.json")
    monkeypatch.setattr(mdev, "_get_etag_path", lambda: tmp_path / "models_dev_cache.etag")
    monkeypatch.setattr(mdev, "_models_dev_cache", {})
    monkeypatch.setattr(mdev, "_models_dev_cache_time", 0)
    monkeypatch.setattr(mdev, "_models_dev_retry_after", 0)
    monkeypatch.setattr(mdev, "_models_dev_refresh_in_flight", False)

    rows = [
        {"slug": "openrouter", "name": "OpenRouter", "models": ["vendor/model", "shared/model"],
         "total_models": 2, "is_current": True, "is_user_defined": False, "source": "built-in"},
        {"slug": "anthropic", "name": "Anthropic", "models": ["claude-x"], "total_models": 1,
         "is_current": False, "is_user_defined": False, "source": "built-in"},
        {"slug": "custom:proxy", "name": "proxy", "models": ["shared/model"], "total_models": 1,
         "is_current": False, "is_user_defined": True, "source": "user-config",
         "api_url": "http://127.0.0.1:9/v1"},
    ]
    monkeypatch.setattr(models_pricing, "get_pricing_for_provider", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        "hermes_cli.model_switch.list_authenticated_providers",
        lambda **_kwargs: [dict(r, models=list(r["models"])) for r in rows],
    )
    monkeypatch.setattr(inv, "_moa_provider_row", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(inv, "_apply_capabilities", lambda _rows, **_kwargs: None)
    monkeypatch.setattr(inv, "_apply_featured", lambda _rows, **_kwargs: None)
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})

    try:
        payload = inv.build_model_options_payload(
            inv.ConfigContext(
                current_provider="openrouter", current_model="vendor/model", current_base_url="",
                user_providers={}, custom_providers=[],
            )
        )
        assert request_path_fetches == [], "models.dev fetched on the request thread"
        by_slug = {r["slug"]: r for r in payload["providers"]}
        # Aggregator detection still works from the Hermes overlay with no models.dev data:
        # the user proxy's model is stripped from OpenRouter, never from its own row.
        assert by_slug["openrouter"]["models"] == ["vendor/model"]
        assert by_slug["custom:proxy"]["models"] == ["shared/model"]
        assert by_slug["anthropic"]["models"] == ["claude-x"]
    finally:
        for thread in list(inv._pricing_prewarm_threads.values()):
            thread.join(timeout=10)
    # The cold registry is refreshed by the background prewarm, off the request thread.
    assert fetch_threads and request_thread.name not in fetch_threads, fetch_threads


def test_model_options_cold_models_dev_real_listing_never_fetches_on_the_request_path(monkeypatch, tmp_path):
    """Same cold-cache, unreachable-network case through the REAL list_authenticated_providers
    (Prism 0fdf4a5be6b9 on #686): provider discovery read models.dev with a foreground
    fetch_models_dev() before any row was built. The read path must stay cache-only."""
    from agent import models_dev as mdev

    request_thread = current_thread()
    fetch_threads: list[str] = []
    request_path_fetches: list[str] = []

    def unreachable(**_kwargs):
        fetch_threads.append(current_thread().name)
        if current_thread() is request_thread:
            request_path_fetches.append(current_thread().name)
        raise OSError("models.dev unreachable (test seam)")

    monkeypatch.setattr(mdev, "_fetch_models_dev_from_network", unreachable)
    monkeypatch.setattr(mdev, "_get_cache_path", lambda: tmp_path / "models_dev_cache.json")
    monkeypatch.setattr(mdev, "_get_etag_path", lambda: tmp_path / "models_dev_cache.etag")
    monkeypatch.setattr(mdev, "_models_dev_cache", {})
    monkeypatch.setattr(mdev, "_models_dev_cache_time", 0)
    monkeypatch.setattr(mdev, "_models_dev_retry_after", 0)
    monkeypatch.setattr(mdev, "_models_dev_refresh_in_flight", False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-not-a-real-key")
    monkeypatch.setattr(models_pricing, "get_pricing_for_provider", lambda *_a, **_kw: {})
    monkeypatch.setattr(inv, "_pricing_prewarm_threads", {})

    try:
        payload = inv.build_model_options_payload(
            inv.ConfigContext(
                current_provider="openrouter", current_model="vendor/model", current_base_url="",
                user_providers={}, custom_providers=[],
            )
        )
        assert request_path_fetches == [], "models.dev fetched on the request thread"
        assert "openrouter" in {r["slug"] for r in payload["providers"]}
    finally:
        for thread in list(inv._pricing_prewarm_threads.values()):
            thread.join(timeout=10)
        for thread in __import__("threading").enumerate():
            if thread.name == "models-dev-refresh":
                thread.join(timeout=10)
    # The cold registry is warmed off the request thread.
    assert fetch_threads and request_thread.name not in fetch_threads, fetch_threads


def test_cold_models_dev_listing_keeps_api_key_provider_identity(monkeypatch, tmp_path):
    """Cold models.dev cache on the read path (Prism 7eb6be1ccbd3 on #686): section 1 yielded no
    candidates, so the overlay lap inverted the many-to-one models.dev map (xai, xai-oauth -> xai)
    and emitted ``xai-oauth`` for a plain ``XAI_API_KEY``. The api-key row must stay ``xai``."""
    from agent import models_dev as mdev
    from hermes_cli.model_switch import list_authenticated_providers

    def unreachable(**_kwargs):
        raise OSError("models.dev unreachable (test seam)")

    monkeypatch.setattr(mdev, "_fetch_models_dev_from_network", unreachable)
    monkeypatch.setattr(mdev, "_start_background_refresh_models_dev", lambda *a, **kw: None)
    monkeypatch.setattr(mdev, "_get_cache_path", lambda: tmp_path / "models_dev_cache.json")
    monkeypatch.setattr(mdev, "_get_etag_path", lambda: tmp_path / "models_dev_cache.etag")
    monkeypatch.setattr(mdev, "_models_dev_cache", {})
    monkeypatch.setattr(mdev, "_models_dev_cache_time", 0)
    monkeypatch.setattr(mdev, "_models_dev_retry_after", 0)
    for var in ("OPENROUTER_API_KEY", "XAI_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")

    rows = list_authenticated_providers(current_provider="xai", non_blocking_catalogs=True)
    slugs = {r["slug"] for r in rows}
    assert "xai" in slugs, slugs
    assert "xai-oauth" not in slugs, slugs
    current = [r["slug"] for r in rows if r.get("is_current")]
    assert current == ["xai"], current


def test_cold_models_dev_background_warm_keeps_the_callers_profile(monkeypatch, tmp_path):
    """Cold-cache warm-up started from the picker read path (Prism 7eb6be1ccbd3 r3 on #686): the
    models-dev-refresh daemon thread did not inherit the caller's profile context, so a secondary
    profile's open fetched with the launch profile's home (``models_dev.url``, cache dir)."""
    import threading

    from agent import models_dev as mdev
    from hermes_cli.model_switch import list_authenticated_providers
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

    seen_homes: list = []
    done = threading.Event()

    def unreachable(**_kwargs):
        seen_homes.append(get_hermes_home())
        done.set()
        raise OSError("models.dev unreachable (test seam)")

    monkeypatch.setattr(mdev, "_fetch_models_dev_from_network", unreachable)
    monkeypatch.setattr(mdev, "_models_dev_cache", {})
    monkeypatch.setattr(mdev, "_models_dev_cache_time", 0)
    monkeypatch.setattr(mdev, "_models_dev_retry_after", 0)
    monkeypatch.setattr(mdev, "_models_dev_refresh_in_flight", False)

    profile_b = tmp_path / "profile-b"
    profile_b.mkdir()
    assert get_hermes_home() != profile_b
    token = set_hermes_home_override(str(profile_b))
    try:
        list_authenticated_providers(current_provider="", non_blocking_catalogs=True)
    finally:
        reset_hermes_home_override(token)
    assert done.wait(timeout=10), "cold registry never warmed in the background"
    for thread in threading.enumerate():
        if thread.name == "models-dev-refresh":
            thread.join(timeout=10)
    assert seen_homes == [profile_b], seen_homes


def test_cache_only_window_plan_keeps_shape_not_expired_account_numbers(monkeypatch):
    from hermes_cli import inventory, nous_account

    info = {"logged_in": True, "subscription": {"plan": "Window Plan"},
            "usage_window": usage_window(day_used_bp=2300, week_used_bp=4500)}
    monkeypatch.setattr(nous_account, "cached_nous_portal_account_info",
                        lambda *, any_age=False: info if any_age else None)
    row: dict = {"slug": "nous", "models": ["a/m"]}
    inventory._attach_nous_plan_usage(row, warm=False)
    assert row["plan_usage"]["plan"] == "Window Plan"
    assert row["plan_usage"]["gauges"] == [] and "usage" not in row
