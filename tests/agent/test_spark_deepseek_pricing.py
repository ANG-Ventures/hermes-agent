"""The self-hosted DeepSeek serve's served name takes its price from the registry row under another id
(t_be699e5c). ``deepseek-v4.1-flash`` is built in (a context-window key), so a row under that name is
never read; hermes-home keeps the price under ``deepseek-v4.1-flash-peak``."""
import importlib
import json

import pytest

from agent.usage_pricing import get_pricing_entry, is_known_model

SERVED = "deepseek-v4.1-flash"
PRICE_ROW = "deepseek-v4.1-flash-peak"
RATES = {"input": 0.25, "output": 1.5, "cache_read": 0.005}  # not the live rates: the row must decide
ROUTES = ["spark-ds41f", "custom:spark-ds41f"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _registry(home):
    view = {"_generated": "test", "rendered_from": "x", "models": {PRICE_ROW: {"pricing": RATES}}}
    (home / "config" / "model-meta.json").write_text(json.dumps(view), encoding="utf-8")


@pytest.mark.parametrize("provider", ROUTES)
def test_served_name_takes_the_registry_rows_price(home, provider):
    assert get_pricing_entry(SERVED, provider=provider) is None  # no row, no invented rate
    _registry(home)
    entry = get_pricing_entry(SERVED, provider=provider)
    assert entry is not None and entry == get_pricing_entry(PRICE_ROW, provider=provider)
    assert is_known_model(SERVED, provider=provider)
    # The route names the endpoint, so a vendor prefix does not hide the served name.
    assert get_pricing_entry(f"deepseek/{SERVED}", provider=provider) == entry


@pytest.mark.parametrize("provider, model", [
    ("opencode-go", SERVED),                 # another vendor's lane bills its own tariff
    ("custom", SERVED),                      # names no endpoint: any server can use this model name
    ("custom", f"deepseek/{SERVED}"),
    ("team-box", f"deepseek/{SERVED}"),      # another named endpoint keeps its own id
    ("spark-ds41f", "deepseek-v4-flash"),    # not the served name
])
def test_other_routes_and_names_do_not_take_it(home, provider, model):
    _registry(home)
    assert get_pricing_entry(model, provider=provider) is None


def test_reprice_heals_stored_turns(home):
    import plugins.blackbox.store as store
    from plugins.blackbox.cost import compute_turn_cost
    from plugins.blackbox.record import TurnRecord

    importlib.reload(store)

    def price(model, provider, tok):  # as hermes-home scripts/tokens-reprice-sweep.py calls it
        return compute_turn_cost(model, provider, None, [{k: v for k, v in tok.items() if k != "at"}])

    for provider in ROUTES:
        store.insert_turn(TurnRecord(turn_id=provider, provider=provider, model=SERVED, input_tokens=1_000_000,
                                     output_tokens=1_000_000, cache_read_tokens=1_000_000))
    assert store.reprice_unpriced(price, apply=True)["still_unknown"] == len(ROUTES)
    _registry(home)
    assert store.reprice_unpriced(price, apply=True) == {
        "scanned": len(ROUTES), "repriced": len(ROUTES), "zeroed": 0, "still_unknown": 0}
    for provider in ROUTES:
        row = store.get_turn(provider)
        assert row["cost_status"] == "estimated"
        assert row["cost_usd"] == pytest.approx(sum(RATES.values()))
