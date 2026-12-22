"""M2 route-purity-gated reprice pass (SPEC §5C / INV-3,4,5,8,9).

Every case runs against the REAL store + REAL pricing engine under a temp
HERMES_HOME — no mocking the pricing path (AGENTS.md: E2E over green mocks).
"""
import importlib

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import plugins.blackbox.store as store_mod
    importlib.reload(store_mod)
    return store_mod


@pytest.fixture
def real_pricing_fn():
    from plugins.blackbox.cost import compute_turn_cost

    def _fn(model, provider, tok):
        return compute_turn_cost(
            model,
            provider,
            None,
            [
                dict(
                    input_tokens=tok["input_tokens"],
                    output_tokens=tok["output_tokens"],
                    cache_read_tokens=tok["cache_read_tokens"],
                    cache_write_tokens=tok["cache_write_tokens"],
                )
            ],
        )

    return _fn


def _seed(store, turn_id, provider, model, i=0, o=0, cr=0, cw=0, **cost_cols):
    from plugins.blackbox.record import TurnRecord

    rec = TurnRecord(
        turn_id=turn_id,
        provider=provider,
        model=model,
        input_tokens=i,
        output_tokens=o,
        cache_read_tokens=cr,
        cache_write_tokens=cw,
        cost_usd=cost_cols.get("cost_usd"),
        cost_uncached_usd=cost_cols.get("cost_uncached_usd"),
        cost_cache_read_usd=cost_cols.get("cost_cache_read_usd"),
        cost_cache_write_usd=cost_cols.get("cost_cache_write_usd"),
        cost_output_usd=cost_cols.get("cost_output_usd"),
        output_tokens_unknown=bool(cost_cols.get("output_tokens_unknown")),
        input_tokens_unknown=bool(cost_cols.get("input_tokens_unknown")),
        cache_read_tokens_unknown=bool(cost_cols.get("cache_read_tokens_unknown")),
        cache_write_tokens_unknown=bool(cost_cols.get("cache_write_tokens_unknown")),
        usage_unknown=bool(cost_cols.get("usage_unknown")),
    )
    store.insert_turn(rec)


def test_real_token_now_priceable_row_is_repriced(store, real_pricing_fn):
    _seed(store, "t1", "openai", "claude-opus-4-8", i=1826, o=548, cr=282825)
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res == {"scanned": 1, "repriced": 1, "zeroed": 0, "still_unknown": 0}
    row = store.get_turn("t1")
    assert row["cost_usd"] is not None and row["cost_usd"] > 0
    assert row["cost_status"] == "estimated"


def test_zero_token_row_becomes_priced_zero_regardless_of_route(store, real_pricing_fn):
    # copilot-acp resolves to billing_mode 'unknown' — but a 0-token turn is $0
    # regardless of route, so it heals to priced_zero, never still_unknown.
    _seed(store, "z1", "copilot-acp", "claude-opus-4-8")
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res == {"scanned": 1, "repriced": 0, "zeroed": 1, "still_unknown": 0}
    row = store.get_turn("z1")
    assert row["cost_usd"] == 0.0 and row["cost_status"] == "priced_zero"


def test_genuinely_unknown_real_token_row_stays_null(store, real_pricing_fn):
    _seed(store, "u1", "totally-unknown", "frobnicate-9", i=100, o=50)
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res["still_unknown"] == 1 and res["repriced"] == 0
    assert store.get_turn("u1")["cost_usd"] is None


def test_unknown_discriminator_is_scanned_and_reported_unresolved(store, real_pricing_fn):
    _seed(
        store,
        "u-flag",
        "anthropic",
        "claude-sonnet-4-5",
        i=100,
        output_tokens_unknown=True,
    )
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res == {"scanned": 1, "repriced": 0, "zeroed": 0, "still_unknown": 1}
    assert store.get_turn("u-flag")["cost_usd"] is None


def test_unknown_discriminator_on_included_route_heals_to_zero(
    store, real_pricing_fn, monkeypatch
):
    from agent.usage_pricing import BillingRoute

    monkeypatch.setattr(
        store,
        "resolve_billing_route",
        lambda *a, **k: BillingRoute(
            provider="flat-plan",
            model="included-model",
            base_url="",
            billing_mode="subscription_included",
        ),
    )
    _seed(
        store,
        "u-included",
        "flat-plan",
        "included-model",
        i=100,
        output_tokens_unknown=True,
    )
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res == {"scanned": 1, "repriced": 1, "zeroed": 0, "still_unknown": 0}
    row = store.get_turn("u-included")
    assert row["cost_usd"] == 0.0
    assert row["cost_status"] == "included"


def test_live_catalog_route_left_null_route_purity(store, real_pricing_fn):
    # INV-9: an official_models_api (live-catalog) route must NOT be repriced
    # offline from summed tokens.
    _seed(store, "or1", "openrouter", "anthropic/claude-4.8-opus", i=1000, o=500)
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res["still_unknown"] == 1 and res["repriced"] == 0
    assert store.get_turn("or1")["cost_usd"] is None


def test_notional_codex_route_with_snapshot_entry_is_repriced(store, real_pricing_fn):
    # #650 made the openai-codex notional route consult the curated snapshot
    # before any live catalog. When the entry it resolves is the snapshot's,
    # the price is a pure function of (model, tokens) — same as an
    # official_docs_snapshot route — so an unpriced row is healable. Before
    # this, a day-one codex model paged "unpriced" once and stayed NULL forever
    # (gpt-6-astra, 2026-09-04) because only the live path ever priced it.
    from agent.usage_pricing import get_pricing_entry, resolve_billing_route

    route = resolve_billing_route("gpt-6-astra", provider="openai-codex")
    assert route.billing_mode == "official_models_api"  # the notional relay mode
    entry = get_pricing_entry("gpt-6-astra", provider="openai-codex")
    assert entry is not None and entry.source == "official_docs_snapshot"

    _seed(store, "cx1", "openai-codex", "gpt-6-astra", i=46111, o=17)
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res["repriced"] == 1 and res["still_unknown"] == 0
    row = store.get_turn("cx1")
    assert row["cost_usd"] is not None and row["cost_usd"] > 0
    assert row["cost_status"] == "estimated"


def test_notional_codex_route_without_snapshot_entry_stays_null(store, real_pricing_fn, monkeypatch):
    # The purity gate still holds when the codex route falls through to a live
    # catalog (no snapshot entry): leave NULL rather than price from today's rates.
    import plugins.blackbox.store as st

    monkeypatch.setattr(st, "get_pricing_entry", lambda *a, **k: None)
    _seed(store, "cx2", "openai-codex", "gpt-99-nonexistent", i=1000, o=10)
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res["still_unknown"] == 1 and res["repriced"] == 0
    assert store.get_turn("cx2")["cost_usd"] is None


def test_nonlinear_request_cost_route_left_null(store, real_pricing_fn, monkeypatch):
    # INV-9/RC-B: a resolved entry carrying request_cost != None can't be
    # reconstructed from summed tokens → leave NULL.
    import plugins.blackbox.store as store_mod
    from agent.usage_pricing import PricingEntry
    from decimal import Decimal

    real_get = store_mod.get_pricing_entry

    def fake_get(model, provider=None, base_url=None, api_key=None, at=None):
        entry = real_get(model, provider=provider, base_url=base_url)
        if entry is None:
            return None
        # clone with a non-linear per-request charge
        return PricingEntry(
            input_cost_per_million=entry.input_cost_per_million,
            output_cost_per_million=entry.output_cost_per_million,
            cache_read_cost_per_million=entry.cache_read_cost_per_million,
            cache_write_cost_per_million=entry.cache_write_cost_per_million,
            request_cost=Decimal("0.01"),
            source=entry.source,
            pricing_version=entry.pricing_version,
        )

    monkeypatch.setattr(store_mod, "get_pricing_entry", fake_get)
    _seed(store, "nl1", "openai", "claude-opus-4-8", i=1000, o=500)
    res = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res["still_unknown"] == 1 and res["repriced"] == 0
    assert store.get_turn("nl1")["cost_usd"] is None


def test_priced_row_never_touched(store, real_pricing_fn):
    _seed(store, "p1", "anthropic", "claude-opus-4-8", i=100, o=50, cost_usd=0.42)
    before = store.get_turn("p1")["cost_usd"]
    store.reprice_unpriced(real_pricing_fn, apply=True)
    assert store.get_turn("p1")["cost_usd"] == before


@pytest.mark.parametrize(
    "col",
    ["cost_uncached_usd", "cost_cache_read_usd", "cost_cache_write_usd", "cost_output_usd"],
)
def test_partial_perclass_row_never_clobbered(store, real_pricing_fn, col):
    # RC-C: cost_usd NULL but ANY one per-class col set → skip (each independently).
    _seed(store, f"pc_{col}", "openai", "claude-opus-4-8", i=100, o=50, **{col: 0.01})
    store.reprice_unpriced(real_pricing_fn, apply=True)
    assert store.get_turn(f"pc_{col}")["cost_usd"] is None


def test_dry_run_writes_nothing(store, real_pricing_fn):
    _seed(store, "d1", "openai", "claude-opus-4-8", i=1826, o=548, cr=282825)
    res = store.reprice_unpriced(real_pricing_fn, apply=False)
    assert res["repriced"] == 1  # would-be count
    assert store.get_turn("d1")["cost_usd"] is None  # but nothing written


def test_idempotent_second_run_zero(store, real_pricing_fn):
    _seed(store, "i1", "openai", "claude-opus-4-8", i=1826, o=548, cr=282825)
    store.reprice_unpriced(real_pricing_fn, apply=True)
    res2 = store.reprice_unpriced(real_pricing_fn, apply=True)
    assert res2 == {"scanned": 0, "repriced": 0, "zeroed": 0, "still_unknown": 0}


def test_reprice_never_flips_alerted(store, real_pricing_fn):
    _seed(store, "a1", "openai", "claude-opus-4-8", i=1826, o=548, cr=282825)
    store.reprice_unpriced(real_pricing_fn, apply=True)
    assert store.get_turn("a1")["alerted"] in (0, False)


def test_apply_writes_rollback_manifest(store, real_pricing_fn, tmp_path):
    import json
    from pathlib import Path

    _seed(store, "m1", "openai", "claude-opus-4-8", i=1826, o=548, cr=282825)
    store.reprice_unpriced(real_pricing_fn, apply=True)
    manifests = list((Path(tmp_path) / "blackbox").glob("reprice-run-*.json"))
    assert manifests, "expected a reprice-run manifest"
    ids = json.loads(manifests[0].read_text())
    assert "m1" in ids


def test_no_manifest_when_nothing_changed(store, real_pricing_fn, tmp_path):
    # A dry-run, or an apply with no eligible rows, must NOT drop a manifest
    # (manifest is written only after rows actually commit).
    from pathlib import Path

    _seed(store, "d1", "openai", "claude-opus-4-8", i=1826, o=548, cr=282825)
    store.reprice_unpriced(real_pricing_fn, apply=False)  # dry-run
    store.reprice_unpriced(real_pricing_fn, apply=True)   # applies d1 → 1 manifest
    store.reprice_unpriced(real_pricing_fn, apply=True)   # nothing left → no new manifest
    manifests = list((Path(tmp_path) / "blackbox").glob("reprice-run-*.json"))
    assert len(manifests) == 1, f"expected exactly one manifest, got {len(manifests)}"


# ── Dated pricing rows (t_21b8107b, Prism f75407325d48 on #1187) ─────────────
# A NULL-cost turn is repriced at the rate in force at the TURN's time, not today's.
# gemini-4-argon: $2/$10 through 2026-11-30, $4/$20 from 2026-12-01 00:00 UTC.

def _seed_at(store, turn_id, ts_start, ts_end, model="gemini-4-argon", i=100_000, o=10_000):
    from plugins.blackbox.record import TurnRecord

    store.insert_turn(TurnRecord(
        turn_id=turn_id, provider="google", model=model,
        input_tokens=i, output_tokens=o, ts_start=ts_start, ts_end=ts_end,
    ))


def _ts(text):
    from datetime import datetime

    return datetime.fromisoformat(text).timestamp()


def test_reprice_prices_each_side_of_a_superseded_at_boundary_at_its_own_rate(store):
    from plugins.blackbox.commands import _handle_reprice

    _seed_at(store, "before", _ts("2026-11-30T12:00:00+00:00"), _ts("2026-11-30T12:01:00+00:00"))
    _seed_at(store, "after", _ts("2026-12-02T12:00:00+00:00"), _ts("2026-12-02T12:01:00+00:00"))
    out = _handle_reprice(["--apply"])
    assert "repriced=2" in out and "still_unknown=0" in out, out
    assert store.get_turn("before")["cost_usd"] == pytest.approx(0.30)
    assert store.get_turn("after")["cost_usd"] == pytest.approx(0.60)


def test_reprice_leaves_null_when_the_stored_interval_spans_a_rate_change(store):
    from plugins.blackbox.commands import _handle_reprice

    # straddles the boundary, and a legacy row with no timestamps (ts 0) on a dated row
    _seed_at(store, "straddle", _ts("2026-11-30T23:59:00+00:00"), _ts("2026-12-01T00:01:00+00:00"))
    _seed_at(store, "no_time", 0.0, 0.0)
    out = _handle_reprice(["--apply"])
    assert "repriced=0" in out and "still_unknown=2" in out, out
    assert store.get_turn("straddle")["cost_usd"] is None
    assert store.get_turn("no_time")["cost_usd"] is None


def test_reprice_leaves_null_when_one_stored_end_is_missing_on_a_dated_row(store):
    # Prism 7bec55e0a504: ts_start 0 with ts_end just past the boundary does not show the turn
    # ran wholly after it; the missing end is unbounded, not a copy of the other.
    from plugins.blackbox.commands import _handle_reprice

    _seed_at(store, "half", 0.0, _ts("2026-12-01T00:01:00+00:00"))
    out = _handle_reprice(["--apply"])
    assert "repriced=0" in out and "still_unknown=1" in out, out
    assert store.get_turn("half")["cost_usd"] is None


def test_reprice_leaves_null_when_summed_prompt_crosses_a_per_request_tier(store):
    # Prism 76fdb134c55d: pre-December gemini-2.5-pro bills above 200k PER REQUEST. Turn totals
    # over the threshold cannot say which requests crossed it (two 150k requests sum to 300k).
    # Totals at or under it prove every request was under it, so those still price.
    from plugins.blackbox.commands import _handle_reprice

    nov = (_ts("2026-11-30T12:00:00+00:00"), _ts("2026-11-30T12:01:00+00:00"))
    _seed_at(store, "over", *nov, model="gemini-2.5-pro", i=300_000, o=10_000)
    _seed_at(store, "under", *nov, model="gemini-2.5-pro", i=150_000, o=5_000)
    out = _handle_reprice(["--apply"])
    assert "repriced=1" in out and "still_unknown=1" in out, out
    assert store.get_turn("over")["cost_usd"] is None
    assert store.get_turn("under")["cost_usd"] == pytest.approx(0.2375)


def test_reprice_runs_on_a_legacy_ledger_without_ts_start(tmp_path, monkeypatch, real_pricing_fn):
    # Prism ded7af2260ae: _ensure_schema opens a ledger whose turns table predates ts_start
    # without adding it; reprice must still scan it (the row has no time -> dated rows NULL).
    import sqlite3
    from pathlib import Path

    import plugins.blackbox.store as store_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    importlib.reload(store_mod)
    db = store_mod._db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    fixture = Path(__file__).parents[1] / "plugins/blackbox/fixtures/pre_api_calls.sql"
    legacy = fixture.read_text().replace("ts_start REAL,", "")
    assert "ts_start" not in legacy
    conn = sqlite3.connect(db)
    conn.executescript(legacy)
    conn.commit()
    conn.close()
    with store_mod._connect() as c:
        c.execute(
            "INSERT INTO turns (turn_id, model, provider, ts_end, input_tokens, output_tokens)"
            " VALUES ('legacy', 'claude-opus-4-8', 'anthropic', 0, 1000, 100)"
        )
    res = store_mod.reprice_unpriced(real_pricing_fn, apply=False)
    assert res["scanned"] == 1 and res["repriced"] == 1, res
