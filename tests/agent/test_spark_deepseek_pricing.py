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
ROUTES = ["spark-ds41f", "custom:spark-ds41f", "custom"]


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


@pytest.mark.parametrize("provider, model", [
    ("opencode-go", SERVED),                 # another vendor's lane bills its own tariff
    ("custom", f"deepseek/{SERVED}"),        # bare custom names no endpoint: an aggregator's id stays unpriced
    ("spark-ds41f", "deepseek-v4-flash"),    # not the served name
])
def test_other_routes_and_names_do_not_take_it(home, provider, model):
    _registry(home)
    assert get_pricing_entry(model, provider=provider) is None


@pytest.mark.parametrize("provider", ["spark-ds41f", "custom:spark-ds41f"])
def test_a_prefixed_id_on_the_spark_route_is_the_served_model(home, provider):
    """The route names the endpoint, so a vendor prefix is only a spelling, as on every named route."""
    _registry(home)
    entry = get_pricing_entry(f"deepseek/{SERVED}", provider=provider)
    assert entry is not None and entry == get_pricing_entry(SERVED, provider=provider)


def test_bare_custom_with_a_url_takes_it_only_on_the_spark_gate(home, monkeypatch):
    _registry(home)
    gate, other, unpriced = "http://gate.test:8010/v1", "http://127.0.0.1:8080/v1", "http://unpriced.test/v1"
    (home / "config.yaml").write_text(json.dumps({"providers": {
        "spark-ds41f": {"base_url": gate}, "other": {"base_url": other}}}), encoding="utf-8")
    tariff = {SERVED: {"pricing": {"prompt": "0.000001", "completion": "0.000002"}}}
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata",
                        lambda url, **_: tariff if url == other else {})

    def rate(url):
        entry = get_pricing_entry(SERVED, provider="custom", base_url=url)
        return entry and float(entry.input_cost_per_million)

    assert rate(gate) == rate(gate + "/") == rate(None) == RATES["input"]
    assert rate(other) == 1.0  # the endpoint's own tariff
    assert rate(unpriced) is None  # somebody else's endpoint: unknown, not our rate


@pytest.mark.parametrize("model_key, priced", [("spark-key", True), ("other-key", False)])
@pytest.mark.parametrize("order", [("other", "spark-ds41f"), ("spark-ds41f", "other")])
def test_on_a_shared_url_the_account_in_use_decides(home, monkeypatch, order, model_key, priced):
    _registry(home)
    url = "http://relay.test/v1"
    keys = {"spark-ds41f": "spark-key", "other": "other-key"}
    (home / "config.yaml").write_text(json.dumps({
        "model": {"provider": "custom", "base_url": url, "api_key": model_key},
        "providers": {name: {"base_url": url, "api_key": keys[name]} for name in order}}), encoding="utf-8")
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_, **__: {})
    assert (get_pricing_entry(SERVED, provider="custom", base_url=url) is not None) is priced


def test_an_entry_keyed_custom_is_not_the_spark_gate(home, monkeypatch):
    """``custom`` in the alias table means a stored turn without a URL, never a ``providers.custom`` entry."""
    _registry(home)
    url = "http://foreign.test/v1"
    (home / "config.yaml").write_text(json.dumps({"providers": {"custom": {"base_url": url}}}), encoding="utf-8")
    tariff = {SERVED: {"pricing": {"prompt": "0.000001", "completion": "0.000002"}}}
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_, **__: tariff)
    entry = get_pricing_entry(SERVED, provider="custom", base_url=url)
    assert entry is not None and float(entry.input_cost_per_million) == 1.0


def test_a_legacy_display_name_is_not_the_spark_gate(home, monkeypatch):
    _registry(home)
    url = "http://foreign.test/v1"
    (home / "config.yaml").write_text(json.dumps(
        {"custom_providers": [{"name": "Spark DS41F", "base_url": url}]}), encoding="utf-8")
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_, **__: {})
    assert get_pricing_entry(SERVED, provider="custom", base_url=url) is None


def test_a_config_outage_leaves_the_cost_unknown(home, monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable

    def down(*_, **__):
        raise ConfigBackendUnavailable("down")

    _registry(home)
    monkeypatch.setattr("hermes_cli.config.load_config", down)
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_, **__: {})
    assert get_pricing_entry(SERVED, provider="custom", base_url="http://gate.test/v1") is None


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
