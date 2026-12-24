"""t_93bc04af: Refuseless Kimi prices from one snapshot row, attributed by provider name or base-URL host only.

Temp HERMES_HOME; no live DB, no network, no model call.
"""
import importlib

import pytest

from agent.usage_pricing import get_pricing_entry, resolve_billing_route

URL = "https://api.refuseless.com/v1"
KIMI = "kimi-k3.1-pro-abliterated"


@pytest.mark.parametrize(
    "provider,base_url",
    [("custom", URL), ("custom", "https://API.Refuseless.com/v1/"), ("refuseless", ""), ("custom:refuseless", "")],
)
def test_attribution_positive(provider, base_url):
    route = resolve_billing_route(KIMI, provider=provider, base_url=base_url)
    assert (route.provider, route.model, route.billing_mode) == ("refuseless", KIMI, "official_docs_snapshot")


def test_entry_rates_with_recorded_base_url():
    entry = get_pricing_entry(KIMI, provider="custom", base_url=URL)
    assert entry is not None
    assert float(entry.input_cost_per_million) == 1.40
    assert float(entry.output_cost_per_million) == 2.80
    assert float(entry.cache_read_cost_per_million) == 0.14


@pytest.mark.parametrize(
    "provider,base_url",
    [
        ("custom", "https://other-vendor.example/v1"),
        ("custom", "https://api.refuseless.com.evil.example/v1"),
        ("openrouter", ""),
        ("together", ""),
        ("kimi-oauth", ""),
        ("moonshot", ""),
        ("custom:other", ""),
        ("custom", ""),
    ],
)
def test_attribution_negative(provider, base_url):
    assert resolve_billing_route(KIMI, provider=provider, base_url=base_url).provider != "refuseless"


def test_empty_custom_base_url_not_priced_by_model_name():
    """Case 3 at e274d7cd: bare custom with no base URL was priced from the model id alone."""
    assert get_pricing_entry(KIMI, provider="custom", base_url="") is None


def test_unlisted_refuseless_id_does_not_take_vendor_tariff():
    assert get_pricing_entry("kimi-k3.1-pro", provider="refuseless", base_url=URL) is None


def test_recorder_prices_turn_at_record_time(monkeypatch, tmp_path):
    """The recorder passes the call's base URL; the turn is priced with no reprice run."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import plugins.blackbox as bb

    call = {"input_tokens": 66410, "output_tokens": 45, "base_url": URL}
    rec = bb._build_record(
        session_id="s", interrupted=False, model=KIMI, platform="cli", provider="custom",
        user_message="", final_response="", turn_usage={**call, "calls": [call]},
        cfg={"store_text": False}, kwargs={"base_url": URL},
    )
    assert rec is not None
    assert rec.cost_usd == pytest.approx(66410 * 1.40e-6 + 45 * 2.80e-6)
    assert round(rec.cost_usd, 4) == 0.0931


def test_reprice_leaves_urlless_custom_rows_unknown(monkeypatch, tmp_path):
    """Case 1 at e274d7cd: one session ledger row certified two turns. turns.db keeps no base
    URL, so a bare-custom Kimi row is never priced by reprice, with or without session evidence."""
    import sqlite3

    from agent.usage_pricing import CanonicalUsage
    from plugins.blackbox.cost import compute_turn_cost
    from plugins.blackbox.record import TurnRecord
    from persistence.sqlite._schema import _SESSION_MODEL_USAGE_HEAL_DDL

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import plugins.blackbox.store as store

    importlib.reload(store)
    for seq, tid in enumerate(("s:t1", "s:t2")):
        store.insert_turn(TurnRecord(turn_id=tid, provider="custom", model=KIMI, input_tokens=1000, output_tokens=0))
        store.insert_api_call(
            tid, 0, ts=1.0 + seq, provider="custom", model=KIMI,
            usage=CanonicalUsage(input_tokens=1000, output_tokens=0), sub_key=None, attribution="wire",
        )
    conn = sqlite3.connect(str(store._db_path().parent.parent / "state.db"))
    with conn:
        conn.execute(_SESSION_MODEL_USAGE_HEAL_DDL)
        conn.execute(
            "INSERT INTO session_model_usage (session_id, model, billing_provider, billing_base_url, api_call_count) "
            "VALUES ('s', ?, 'custom', ?, 1)", (KIMI, URL),
        )
    conn.close()

    def pricing_fn(model, provider, tok):
        return compute_turn_cost(model, provider, None, [dict(tok)])

    out = store.reprice_unpriced(pricing_fn, apply=True)
    assert out["repriced"] == 0
    assert out["still_unknown"] == 2
    again = store.reprice_unpriced(pricing_fn, apply=True)
    assert again["repriced"] == 0
