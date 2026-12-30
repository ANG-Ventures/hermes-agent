"""A turn on a configured named custom endpoint is billed and recorded under the entry's own key.

A ``providers:`` entry dispatches as runtime provider ``custom``. Every test starts where a real turn
does: config.yaml -> ``resolve_runtime_provider`` -> ``AIAgent`` -> ``run_conversation`` -> the real
Blackbox hook and store. The billing name is never passed in (t_494e219f, Prism b9610d28b2ae).
"""
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from hermes_cli import model_registry

MODEL = "deepseek-v4.1-flash"
URL = "http://10.0.0.7:8010/v1"
RATES = {"input": 0.25, "output": 1.5, "cache_read": 0.005}
WANT = (1000 * 0.25 + 100 * 1.5) / 1e6


def _response(tool=False):
    calls = [SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name="no_such_tool", arguments="{}"))]
    msg = SimpleNamespace(content=None if tool else "done", tool_calls=calls if tool else None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="tool_calls" if tool else "stop")], model=MODEL,
        usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=100, total_tokens=1100))


@pytest.fixture
def home(tmp_path, monkeypatch):
    import plugins.blackbox as blackbox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr("agent.agent_init_ollama.query_ollama_num_ctx", lambda *_a, **_k: None)
    monkeypatch.setattr("agent.context_compressor.get_model_context_length", lambda *_a, **_k: 256_000)
    hooks = {"on_session_end": blackbox._on_session_end, "on_turn_abandoned": blackbox._on_turn_abandoned}
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook",
                        lambda name, **kw: [hooks[name](**kw)] if name in hooks else [])
    # Bare ``custom`` must not price it for the wrong reason (hermes-agent#2150 drops that alias).
    monkeypatch.delitem(model_registry._SERVED_NAME_PRICE_ROWS, ("custom", MODEL), raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "model-meta.json").write_text(json.dumps(
        {"_generated": "t", "rendered_from": "x", "models": {"deepseek-v4.1-flash-peak": {"pricing": RATES}}}), encoding="utf-8")
    return tmp_path


def _configure(home, providers=None, model=None, **extra):
    (home / "config.yaml").write_text(yaml.safe_dump({
        "blackbox": {"enabled": True, "cost_alert_threshold_usd": 999.0}, "providers": providers or {},
        "model": model or {}, **extra}), encoding="utf-8")


def _agent(requested, model=MODEL, store=None, **resolve):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    rt = resolve_runtime_provider(requested=requested, target_model=model, **resolve)
    assert rt["provider"] == "custom"  # the dispatch provider is what it was: only billing changes
    with patch("tools.schemas.get_tool_definitions", return_value=[]), patch("run_agent.OpenAI"):
        agent = AIAgent(
            model=model, quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="s", platform="cli",
            persistence=store, **{k: rt.get(k) for k in ("api_key", "base_url", "provider", "requested_provider", "api_mode")})
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = lambda *a, **k: _response()
    return agent


def _rows(home):
    import sqlite3

    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        turns = conn.execute("SELECT provider, cost_usd, lane_family FROM turns").fetchall()
        calls = conn.execute("SELECT DISTINCT provider FROM turn_api_calls").fetchall()
    return turns, [c[0] for c in calls]


SPARK = {"spark-ds41f": {"base_url": URL, "api_key": "k-spark-1234"}}
OTHER_ADDRESS = {"another address": "http://10.0.0.9:8010/v1", "the address without /v1": URL.removesuffix("/v1")}


@pytest.mark.parametrize("requested", ["spark-ds41f", "custom:spark-ds41f", "Spark DS"])
def test_named_entry_is_billed_and_recorded_under_its_key(home, requested):
    _configure(home, {"spark-ds41f": {**SPARK["spark-ds41f"], "name": "Spark DS"}})
    agent = _agent(requested)
    agent.run_conversation("hello")
    assert agent.session_estimated_cost_usd == pytest.approx(WANT)
    assert agent.provider == "custom"
    (turn,), calls = _rows(home)
    assert turn == ("spark-ds41f", pytest.approx(WANT), "spark-ds41f")
    assert calls == ["spark-ds41f"]


@pytest.mark.parametrize("rejected", [False, True], ids=["accepted", "rejected"])
def test_the_session_store_names_the_entry_and_still_resumes_on_custom(home, monkeypatch, rejected):
    from agent.conversation_loop import _account_unaccepted_billed_call
    from agent.dispatch_route import live_route
    from persistence_assembly import open_persistence, profile_scope

    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *_a, **_k: None)
    _configure(home, SPARK)
    with open_persistence(profile_scope(home=home)) as store:
        agent = _agent("spark-ds41f", store=store)
        if rejected:
            _account_unaccepted_billed_call(agent, {**live_route(agent), "response": _response()}, None, None)
        else:
            agent.run_conversation("hello")
        assert store.usage.flush_usage()
        (row,) = store.usage_analytics.insight_model_usage(started_since=0)
        assert (row["billing_provider"], row["billing_base_url"], row["billing_name"]) == ("custom", URL, "spark-ds41f")
        route, session = store.usage.recent_route("s").route, store.sessions.get("s")
        assert (route.billing_provider, route.billing_base_url) == ("custom", URL)
        assert (session.billing_provider, session.billing_base_url) == ("custom", URL)


def test_a_named_entry_without_a_price_keeps_its_name_and_an_unknown_cost(home):
    _configure(home, {"my-box": {"base_url": URL, "api_key": "k-box-1234"}})
    _agent("my-box").run_conversation("hello")
    (turn,), calls = _rows(home)
    assert turn == ("my-box", None, "my-box") and calls == ["my-box"]


@pytest.mark.parametrize("case", ["bare block on the entry's URL", "alias URL", *OTHER_ADDRESS, "openrouter", "openai", "moonshotai"])
def test_a_route_no_entry_name_proves_stays_custom(home, case):
    """The first two dial the entry's URL without naming it: a URL is never evidence."""
    if case == "bare block on the entry's URL":
        _configure(home, SPARK, {"provider": "custom", "base_url": URL, "api_key": "k-spark-1234", "default": MODEL})
        agent = _agent("custom")
    elif case == "alias URL":
        _configure(home, SPARK)
        agent = _agent("custom", explicit_base_url=URL)
    elif case in OTHER_ADDRESS:
        _configure(home, SPARK)
        agent = _agent("spark-ds41f", explicit_base_url=OTHER_ADDRESS[case])
    else:
        _configure(home, {case: {"base_url": URL, "api_key": "k-spark-1234"}})
        agent = _agent(f"custom:{case}")
    agent.run_conversation("hello")
    (turn,), calls = _rows(home)
    assert turn == ("custom", None, "custom") and calls == ["custom"]


@pytest.mark.parametrize("key", ["team-box", "commandcode-chat"])
def test_a_namespaced_model_keeps_the_price_its_endpoint_lists(home, monkeypatch, key):
    """The endpoint's /models names ``acct/private-v7``; as bare ``custom`` the turn was priced from it.
    ``commandcode-chat`` is also an alias of a built-in, which never shadows an entry."""
    listed = {"acct/private-v7": {"pricing": {"prompt": "0.00000025", "completion": "0.0000015"}}}
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: listed)
    _configure(home, {key: {"base_url": URL, "api_key": "k-box-1234"}})
    agent = _agent(f"custom:{key}", model="acct/private-v7")
    agent.run_conversation("hello")
    assert agent.session_estimated_cost_usd == pytest.approx(WANT)
    (turn,), calls = _rows(home)
    assert turn == (key, pytest.approx(WANT), key) and calls == [key]


KIMI = "moonshotai/Kimi-K2.7-Code"
KIMI_WANT = (1000 * 0.95 + 100 * 4.00) / 1e6
CHUTES = {"chutes": {"base_url": "https://llm.chutes.ai/v1", "api_key": "k-chu-1234"}}


@pytest.mark.parametrize("listed, cost", [({}, KIMI_WANT), ({KIMI: {"pricing": {"prompt": "0.00000025", "completion": "0.0000015"}}}, WANT)])
@pytest.mark.parametrize("provider", ["custom", "chutes", "custom:chutes"])
def test_a_vendor_named_model_takes_the_vendors_rate_when_its_endpoint_lists_none(home, monkeypatch, provider, listed, cost):
    """``provider``: as a session starts on the entry, as ``/model`` switches to it, as a delegated child runs."""
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: listed)
    _configure(home, CHUTES)
    agent = _agent("chutes", model=KIMI)
    agent.provider = provider
    agent.run_conversation("hello")
    assert agent.session_estimated_cost_usd == pytest.approx(cost)
    (turn,), _calls = _rows(home)
    assert turn[1] == pytest.approx(cost)


@pytest.mark.parametrize("model, provider, url, priced", [
    (KIMI, "chutes", CHUTES["chutes"]["base_url"], True),
    ("acct/kimi-k2.7-code", "chutes", CHUTES["chutes"]["base_url"], False),
    (KIMI, "custom", CHUTES["chutes"]["base_url"], False),
    (KIMI, "my-box", "http://127.0.0.1:8010/v1", False),
    (KIMI, "my-box", "http://127.0.0.2:8010/v1", False),
    (KIMI, "my-box", "http://[::1]:8010/v1", False),
    ("moonshotai/k3", "chutes", CHUTES["chutes"]["base_url"], True),
    ("acct/k3", "chutes", CHUTES["chutes"]["base_url"], False),
    ("xai/grok-4.7", "chutes", CHUTES["chutes"]["base_url"], True),
    ("x-ai/grok-4.7", "chutes", CHUTES["chutes"]["base_url"], True),
])
def test_only_the_vendors_own_prefix_on_a_remote_named_entry_takes_its_rate(home, model, provider, url, priced):
    from agent.usage_pricing import get_pricing_entry

    assert (get_pricing_entry(model, provider, url) is not None) is priced


@pytest.mark.parametrize("pricing", [
    {"prompt": "0.00000025", "completion": "0.0000015", "request": "-1"}, {"prompt": "-1", "completion": "-1"}])
def test_an_endpoint_that_declares_a_variable_price_does_not_take_the_vendors_rate(home, monkeypatch, pricing):
    """``-1`` says the price varies: it is unknown, not missing."""
    from agent.usage_pricing import get_pricing_entry

    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {KIMI: {"pricing": pricing}})
    assert get_pricing_entry(KIMI, "chutes", CHUTES["chutes"]["base_url"]) is None


# Snapshot keys that are a host's own tariff, not the model vendor's; every other key is a vendor.
RESELLERS = {"bedrock", "fireworks", "minimax-cn", "openrouter", "refuseless"}


def test_every_vendor_in_the_bundled_snapshot_prices_its_own_ids_on_a_named_entry(home):
    from agent.usage_pricing import _OFFICIAL_DOCS_PRICING, get_pricing_entry
    from hermes_cli.model_normalize import detect_vendor

    wrong = []
    for (key, model), row in _OFFICIAL_DOCS_PRICING.items():
        if key in RESELLERS:
            continue
        at = datetime(2026, 1, 1, tzinfo=UTC)  # before any announced rate change: the row itself
        for prefix in {key, detect_vendor(model)}:
            if get_pricing_entry(f"{prefix}/{model}", "team-box", "https://relay.example/v1", at=at) != row:
                wrong.append(f"{prefix}/{model}")
    assert wrong == []


def test_a_deepseek_id_on_a_named_entry_takes_deepseeks_rate(home):
    from agent.usage_pricing import get_pricing_entry

    entry = get_pricing_entry("deepseek/deepseek-v4-pro", "team-box", "https://relay.example/v1")
    assert entry and (float(entry.input_cost_per_million), float(entry.output_cost_per_million)) == (0.66, 1.98)


def test_a_reprice_leaves_a_turn_its_localhost_entry_could_not_price(home):
    """The stored row names the entry, not its address, so nothing proves the vendor served it."""
    from plugins.blackbox.commands import _handle_reprice

    _configure(home, {"my-box": {"base_url": "http://127.0.0.1:8010/v1", "api_key": "k-box-1234"}})
    _agent("my-box", model=KIMI).run_conversation("hello")
    assert _rows(home)[0] == [("my-box", None, "my-box")]
    _handle_reprice(["--apply"])
    assert _rows(home)[0] == [("my-box", None, "my-box")]


def test_an_entry_whose_v1_the_runtime_drops_is_still_named(home, monkeypatch):
    """An OpenCode-family entry on an Anthropic-wire model dials its address without ``/v1``."""
    from agent.dispatch_route import recorded_provider

    monkeypatch.setenv("GO_BRIDGE_KEY", "k-go-1234")
    _configure(home, {"opencode-go-bridge": {"base_url": "https://opencode.ai/zen/go/v1", "key_env": "GO_BRIDGE_KEY"}})
    agent = _agent("opencode-go-bridge", model="minimax-m2.7")
    assert not agent.base_url.rstrip("/").endswith("/v1")
    assert recorded_provider(agent) == "opencode-go-bridge"


@pytest.mark.parametrize("own, mode, dialled", [
    ("https://relay.example/tenant", "chat_completions", "https://relay.example/tenant/v1"),
    ("https://relay.example/tenant/v1", "anthropic_messages", "https://relay.example/tenant"),
    ("https://relay.example/tenant", None, "https://relay.example/tenant/v1"),
])
def test_an_opencode_named_entry_dialled_where_the_runtime_would_not_send_it_stays_custom(home, own, mode, dialled):
    """Prism 0251f7e6d073: a fixed ``api_mode`` is never normalized, and off opencode.ai ``/v1`` is never added."""
    _configure(home, {"opencode-go-bridge": {"base_url": own, "api_key": "k-go-1234", **({"api_mode": mode} if mode else {})}})
    from agent.dispatch_route import recorded_provider

    agent = _agent("opencode-go-bridge", explicit_base_url=dialled)
    assert agent.base_url.rstrip("/") == dialled
    assert recorded_provider(agent) == "custom"


def test_a_delegated_lane_named_after_a_vendor_is_priced_on_its_own_host():
    """A delegated child records ``custom:<key>`` as its provider, with no dispatch lookup."""
    from agent.usage_pricing import resolve_billing_route

    def vendor(url):
        return resolve_billing_route("kimi-k3.1-pro-abliterated", "custom:refuseless", url).provider == "refuseless"

    assert (vendor("https://api.refuseless.com/v1"), vendor(None), vendor(URL)) == (True, True, False)


REFUSELESS_MODEL = "kimi-k3.1-pro-abliterated"
REFUSELESS_WANT = (1000 * 1.40 + 100 * 2.80) / 1e6


@pytest.mark.parametrize("url, name, cost", [
    ("http://127.0.0.1:8010/v1", "custom", WANT),
    ("https://api.refuseless.com.evil.example/v1", "custom", WANT),
    ("https://api.refuseless.com/v1", "refuseless", REFUSELESS_WANT),
])
def test_a_vendor_price_name_counts_only_on_the_vendors_host(home, monkeypatch, url, name, cost):
    """Prism db59d3c313ac: elsewhere the endpoint's own /models tariff prices the turn, not the vendor's."""
    listed = {REFUSELESS_MODEL: {"pricing": {"prompt": "0.00000025", "completion": "0.0000015"}}}
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: listed)
    _configure(home, {"refuseless": {"base_url": url, "api_key": "k-ref-1234"}})
    agent = _agent("custom:refuseless", model=REFUSELESS_MODEL)
    agent.run_conversation("hello")
    assert agent.session_estimated_cost_usd == pytest.approx(cost)
    (turn,), calls = _rows(home)
    assert turn == (name, pytest.approx(cost), name) and calls == [name]


def test_a_bare_vendor_id_on_redpill_is_priced_at_the_bundled_vendor_rate_today(home, monkeypatch):
    """A pin, not a goal (t_33fc3713): redpill had 0 turns when this was written. The bundled rate wins over the price
    redpill lists for the same bare id; only the namespaced id takes redpill's own. To change that rule, change this."""
    from agent.usage_pricing import _OFFICIAL_DOCS_PRICING

    bare, namespaced = "kimi-k3.1-pro", "moonshotai/kimi-k3.1-pro"
    listed = {"pricing": {"prompt": "0.00000025", "completion": "0.0000015"}}
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {bare: listed, namespaced: listed})
    _configure(home, {"redpill": {"base_url": "https://tee.redpill.ai/v1", "api_key": "k-red-1234"}})
    vendor = _OFFICIAL_DOCS_PRICING["moonshotai", bare]
    bundled = float(1000 * vendor.input_cost_per_million + 100 * vendor.output_cost_per_million) / 1e6
    assert bundled != pytest.approx(WANT)
    for model in (bare, namespaced):
        _agent("redpill", model=model).run_conversation("hello")
    turns, calls = _rows(home)
    assert turns == [("redpill", pytest.approx(bundled), "redpill"), ("redpill", pytest.approx(WANT), "redpill")]
    assert calls == ["redpill"]


# The pool names (claude-apr, claude-bpr, ...) are not here: require_loopback_lane refuses them off this machine.
RESERVED_LANES = ("claude-api-proxy", "claude-bridge", "claude-apx-7", "cpa", "kimi-code", "kimi-cpa", "cliproxyapi")
OWN_TARIFF = {"pricing": {"prompt": "0.00000025", "completion": "0.0000015"}}


@pytest.mark.parametrize("model", ["acct/private-v7", "acct/claude-opus-4-8"])
@pytest.mark.parametrize("key", RESERVED_LANES)
def test_an_entry_named_like_a_subscription_lane_on_another_host_is_priced_by_its_endpoint(home, monkeypatch, key, model):
    """t_aff3ea6c: the lane name brought Anthropic's rate, or no price, over the one the endpoint lists."""
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {model: OWN_TARIFF})
    _configure(home, {key: {"base_url": URL, "api_key": "k-box-1234"}})
    agent = _agent(f"custom:{key}", model=model)
    agent.run_conversation("hello")
    assert agent.session_estimated_cost_usd == pytest.approx(WANT)
    (turn,), calls = _rows(home)
    assert turn == ("custom", pytest.approx(WANT), "custom") and calls == ["custom"]


def test_an_entry_named_like_a_lane_on_loopback_is_that_lane(home, monkeypatch):
    """The bridge we run on this machine keeps its name and Anthropic's rates, whatever its /models lists."""
    model = "claude-opus-4-8"
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {model: OWN_TARIFF})
    _configure(home, {"claude-bridge": {"base_url": "http://127.0.0.1:18811/v1", "api_key": "k-box-1234"}})
    agent = _agent("custom:claude-bridge", model=model)
    agent.run_conversation("hello")
    (turn,), calls = _rows(home)
    assert turn[0] == "claude-bridge" and calls == ["claude-bridge"]
    assert turn[1] == pytest.approx((1000 * 5 + 100 * 25) / 1e6)


@pytest.mark.parametrize("lane, model, vendor, url, honoured", [
    ("claude-bridge", "claude-opus-4-8", "anthropic", None, True),
    ("claude-bridge", "claude-opus-4-8", "anthropic", "http://localhost:18811/v1", True),
    ("claude-bridge", "claude-opus-4-8", "anthropic", "http://[::1]:18811/v1", True),
    ("claude-bridge", "claude-opus-4-8", "anthropic", "https://api.anthropic.com/v1", True),
    ("claude-bridge", "claude-opus-4-8", "anthropic", "https://api.anthropic.com.evil.example/v1", False),
    ("claude-bridge", "claude-opus-4-8", "anthropic", "https://127.0.0.1.evil.example/v1", False),
    ("claude-bridge", "claude-opus-4-8", "anthropic", "https://api.kimi.com/coding/v1", False),
    ("kimi-code", "kimi-k3", "moonshotai", "https://api.kimi.com/coding/v1", True),
    ("kimi-code", "kimi-k3", "moonshotai", URL, False),
    ("cpa", "grok-4.5", "xai", "http://127.0.0.1:8317/v1", True),
    ("cpa", "grok-4.5", "xai", URL, False),
])
def test_a_delegated_lane_name_is_honoured_only_on_its_vendors_host_or_loopback(lane, model, vendor, url, honoured):
    """A delegated child records ``custom:<key>``; the dispatch lookup never sees it."""
    from agent.usage_pricing import resolve_billing_route

    route = resolve_billing_route(model, f"custom:{lane}", url)
    assert route.provider == (vendor if honoured else f"custom:{lane}")


def _delegated_agent(model):
    """The child a ``delegation.base_url`` on URL gives: its provider is the entry's credential-pool key."""
    from agent.subagents.config import _resolve_delegation_credentials
    from run_agent import AIAgent

    creds = _resolve_delegation_credentials({"base_url": URL, "api_key": "k-box-1234", "model": model}, None)
    with patch("tools.schemas.get_tool_definitions", return_value=[]), patch("run_agent.OpenAI"):
        agent = AIAgent(
            quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="s", platform="cli",
            requested_provider=creds["provider"], **{k: creds[k] for k in ("model", "provider", "api_key", "base_url", "api_mode")})
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = lambda *a, **k: _response()
    return agent


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("key", ["claude-bridge", "cpa"])
@pytest.mark.parametrize("section", ["providers", "custom_providers"])
def test_a_child_delegated_to_a_lane_named_entry_elsewhere_is_never_booked_at_the_lanes_rate(home, monkeypatch, section, key, listed):
    """Prism 98c807b2cf73, 9023bf9f69fe: a ``providers:`` child runs as the bare key, a legacy one as ``custom:<key>``;
    the stored name carries no URL, so ``/cost reprice`` must not find a lane in it."""
    from plugins.blackbox.commands import handle_cost

    model = "acct/claude-opus-4-8"
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata",
                        lambda *_a, **_k: {model: OWN_TARIFF} if listed else {})
    entry = {"base_url": URL, "api_key": "k-box-1234"}
    _configure(home, **({"providers": {key: entry}} if section == "providers" else {"custom_providers": [{"name": key, **entry}]}))
    agent = _delegated_agent(model)
    assert agent.provider == (key if section == "providers" else f"custom:{key}")  # dispatch is unchanged
    agent.run_conversation("hello")
    want = ("custom", pytest.approx(WANT) if listed else None, "custom")
    assert _rows(home) == ([want], ["custom"])
    assert "APPLIED" in handle_cost("reprice --apply")
    assert _rows(home)[0] == [want]


@pytest.fixture
def cpa_plugin(request):
    """The fleet's ``cpa`` plugin, which is not bundled: the lane's name, registered, on this machine."""
    import providers
    from providers.base import ProviderProfile
    from tests.provider_generation import drop_providers

    providers.register_provider(ProviderProfile(
        name="cpa", auth_type="api_key", env_vars=("CPA_KEY",), base_url="http://127.0.0.1:18812/v1"))
    request.addfinalizer(lambda: drop_providers("cpa"))


@pytest.mark.parametrize("key, model", [("cpa", "acct/claude-opus-4-8"), ("deepseek", "private-v7")])
def test_a_child_delegated_to_an_entry_that_shadows_a_plugin_is_priced_by_its_endpoint(home, monkeypatch, cpa_plugin, key, model):
    """Prism 561207f2e01f: the entry has a registered plugin's key and its own address; the child carries the bare key."""
    from plugins.blackbox.commands import handle_cost

    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {model: OWN_TARIFF})
    _configure(home, {key: {"base_url": URL, "api_key": "k-box-1234"}})
    agent = _delegated_agent(model)
    assert agent.provider == key  # dispatch is unchanged
    agent.run_conversation("hello")
    want = ("custom", pytest.approx(WANT), "custom")
    assert _rows(home) == ([want], ["custom"])
    assert "APPLIED" in handle_cost("reprice --apply")
    assert _rows(home)[0] == [want]


@pytest.mark.parametrize("entry_url, dialled", [
    ("http://127.0.0.1:18812/v1/", "http://127.0.0.1:18812/v1"),  # the entry is on the plugin's own address
    (URL, "http://10.0.0.9:8010/v1"),                              # the route is not on the entry's address
    (None, URL),                                                   # no entry: the plugin on another host
])
def test_a_plugin_route_no_entry_owns_keeps_the_plugins_name(home, cpa_plugin, entry_url, dialled):
    from agent.dispatch_route import recorded_provider

    _configure(home, {"cpa": {"base_url": entry_url, "api_key": "k-box-1234"}} if entry_url else {})
    agent = SimpleNamespace(provider="cpa", requested_provider="cpa", base_url=dialled, api_mode="", model="m")
    assert recorded_provider(agent) == "cpa"


def test_a_provider_plugin_named_like_a_lane_keeps_its_name_on_any_host(home, monkeypatch):
    from agent.dispatch_route import recorded_provider

    monkeypatch.setattr("agent.usage_pricing._is_named_endpoint", lambda name: name != "claude-bridge")
    agent = SimpleNamespace(provider="claude-bridge", requested_provider="claude-bridge", base_url=URL, api_mode="", model="m")
    assert recorded_provider(agent) == "claude-bridge"


def test_a_route_returned_to_after_a_switch_keeps_its_name(home):
    from agent.dispatch_route import recorded_provider

    _configure(home, {**SPARK, "other": {"base_url": "http://10.0.0.8:8010/v1", "api_key": "k-other-1234"}})
    agent = _agent("spark-ds41f")
    assert recorded_provider(agent) == "spark-ds41f"
    agent.requested_provider, agent.base_url = "other", "http://10.0.0.8:8010/v1"
    assert recorded_provider(agent) == "other"
    _configure(home)  # both entries are gone when the first route comes back
    agent.requested_provider, agent.base_url = "spark-ds41f", URL
    assert recorded_provider(agent) == "spark-ds41f"


def test_two_entries_on_one_url_are_told_apart_by_the_requested_name(home):
    _configure(home, {"first": {"base_url": URL, "api_key": "k-first-1234"}, **SPARK})
    _agent("spark-ds41f").run_conversation("hello")
    (turn,), calls = _rows(home)
    assert turn[0] == "spark-ds41f" and calls == ["spark-ds41f"]


def test_the_name_is_read_once_per_route_and_an_edit_does_not_rename_it(home):
    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    replies = iter([True, False])

    def _create(*_a, **_k):
        _configure(home)  # the entry is gone while the turn runs
        return _response(tool=next(replies))

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    (turn,), calls = _rows(home)
    assert turn == ("spark-ds41f", pytest.approx(2 * WANT), "spark-ds41f") and calls == ["spark-ds41f"]


def test_a_switch_away_mid_call_leaves_the_name_with_the_call_it_served(home):
    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    replies = iter([True, False])

    def _create(*_a, **_k):
        tool = next(replies)
        agent.provider = agent.requested_provider = "openrouter"
        return _response(tool=tool)

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    assert sorted(_rows(home)[1]) == ["openrouter", "spark-ds41f"]


def test_a_config_outage_records_the_turn_as_custom_and_never_ends_it(home, monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable

    _configure(home, SPARK)
    agent = _agent("spark-ds41f")

    def _down(*_a, **_k):
        raise ConfigBackendUnavailable("backend down")  # a SystemExit

    monkeypatch.setattr("hermes_cli.runtime_provider_custom.dispatched_entry_key", _down)
    assert agent.run_conversation("hello")["final_response"] == "done"
    assert agent.session_total_tokens == 1100
    (turn,), calls = _rows(home)
    assert turn == ("custom", None, "custom") and calls == ["custom"]


def test_a_billed_reply_the_loop_drops_is_priced_on_the_entry(home):
    from agent.chat_completion_helpers import _note_billed_response
    from agent.conversation_loop import _settle_unaccepted_billed_responses

    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    agent._current_turn_id = "t1"
    _note_billed_response(agent, _response())
    calls = []
    assert _settle_unaccepted_billed_responses(agent, calls, "t1") == 1
    assert calls[0]["billing_provider"] == "spark-ds41f"
    assert agent.session_estimated_cost_usd == pytest.approx(WANT)


def test_a_turn_abandoned_at_shutdown_is_recorded_under_the_entry(home):
    from agent.turn_finalizer import emit_abandoned_session_ends

    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    seen = []

    def _create(*_a, **_k):
        emit_abandoned_session_ends([agent], "shutdown")
        seen.extend(_rows(home)[0])
        return _response()

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    assert [row[0] for row in seen] == ["spark-ds41f"]


def test_a_held_stream_receipt_is_priced_on_the_entry_it_was_dispatched_on(home):
    import threading

    from agent.chat_completion_stream_monitor import StreamingWaitMonitor
    from agent.dispatch_route import live_route

    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    dispatch = live_route(agent)
    call = SimpleNamespace(
        agent=agent, api_kwargs={}, _receipt_lock=threading.Lock(), _owned_receipts={1: (_response(), 0.1)},
        _booked_attempts=set(), _receipt_task="", _dispatch=dispatch,
        _request_route=tuple(dispatch[k] for k in ("model", "provider", "base_url", "api_mode")))
    agent.provider = agent.requested_provider = "openrouter"  # the live route moved on
    StreamingWaitMonitor._book_owned_receipts(call)
    assert agent.session_estimated_cost_usd == pytest.approx(WANT)


OTHER = {"other": {"base_url": "http://10.0.0.8:8010/v1", "api_key": "k-other-1234"}}
EFFORT = {"spark-ds41f": "low", "other": "high"}


def _use(agent, name, model=MODEL, slot=""):
    """What a reroute, a fallback and its restore do to the live route."""
    entry = {**SPARK, **OTHER}[name]
    agent.requested_provider, agent.base_url, agent.model, agent._model_slot = name, entry["base_url"], model, slot
    agent.reasoning_config = {"enabled": True, "effort": EFFORT[name]}


def _turn_row(home):
    import sqlite3

    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        (row,) = conn.execute("SELECT provider, model, model_slot, lane_family FROM turns").fetchall()
    return row


def _turn_effort(home):
    import sqlite3

    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        ((effort,),) = conn.execute("SELECT reasoning_effort FROM turns").fetchall()
    return effort


@pytest.mark.parametrize("put, sent", [({}, "low"), ({"reasoning_effort": "high"}, "high"),
                                       ({"reasoning_effort": "xhigh"}, "xhigh"), ({"reasoning_effort": "none"}, "none")])
def test_the_turn_row_names_the_route_of_the_accepted_call_not_the_restored_one(home, monkeypatch, put, sent):
    """Prism 3931f89e7f03: execution middleware reroutes the one call and restores the route after it.
    Prism af81170661e2: the effort is the one the request carries. Row 1 was built on the primary and keeps
    its effort, whatever the rerouted agent is set to."""
    _configure(home, {**SPARK, **OTHER})
    agent = _agent("spark-ds41f")
    _use(agent, "spark-ds41f", slot="spark")

    def _reroute(api_kwargs, dispatch, **_k):
        _use(agent, "other", "other-model", "rung")
        try:
            return dispatch({**api_kwargs, "model": "other-model", **put})
        finally:
            _use(agent, "spark-ds41f", slot="spark")

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", _reroute)
    agent.run_conversation("hello")
    assert _turn_row(home) == ("other", "other-model", "rung", "other")
    (call,) = agent.client.chat.completions.create.call_args_list
    assert (call.kwargs["model"], call.kwargs["reasoning_effort"]) == ("other-model", sent)
    assert _turn_effort(home) == sent
    assert _rows(home)[1] == ["other"]


def test_a_configured_off_sent_on_a_reroute_is_recorded_as_off(home, monkeypatch):
    """Prism d28f0456a254: the request says ``none``; the agent it was rerouted to is set to ``high``."""
    _configure(home, {**SPARK, **OTHER})
    agent = _agent("spark-ds41f")
    agent.reasoning_config = {"enabled": False}

    def _reroute(api_kwargs, dispatch, **_k):
        _use(agent, "other", "other-model")
        return dispatch({**api_kwargs, "model": "other-model"})

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", _reroute)
    agent.run_conversation("hello")
    (call,) = agent.client.chat.completions.create.call_args_list
    assert call.kwargs["reasoning_effort"] == _turn_effort(home) == "none"


@pytest.mark.parametrize("put, want", [({}, None), ({"output_config": {"effort": "max"}}, "max")])
def test_a_one_shot_off_sent_as_low_does_not_name_the_turns_effort(put, want):
    """Prism d28f0456a254: Opus 5.6 takes no off, so the one-shot continuation goes out at ``low``."""
    from agent.anthropic_adapter import build_anthropic_kwargs
    from agent.chat_completion_helpers import _reasoning_config_for_wire
    from agent.dispatch_route import built_request, sent_route

    agent = SimpleNamespace(provider="anthropic", model="claude-opus-5-6", base_url="", api_mode="anthropic_messages",
                            reasoning_config={"enabled": True, "effort": "high"}, _ephemeral_reasoning_off=True)

    def _build():
        return build_anthropic_kwargs(model=agent.model, messages=[{"role": "user", "content": "hi"}], tools=None,
                                      max_tokens=4096, reasoning_config=_reasoning_config_for_wire(agent))

    request = _build()
    assert request["output_config"]["effort"] == "low"
    assert sent_route(agent, {**request, **put}, built_request(agent, request)).get("reasoning_effort") == want
    agent.reasoning_config = {"enabled": True, "effort": "low"}
    request = _build()  # the next request is an ordinary one: its ``low`` is the turn's, whatever the agent is set to now
    agent.reasoning_config = {"enabled": True, "effort": "high"}
    assert sent_route(agent, request, built_request(agent, request))["reasoning_effort"] == "low"


def test_a_one_shot_answer_without_thinking_does_not_name_the_turns_effort(home):
    """The length continuation turns reasoning off for one request; the turn still ran at its own effort."""
    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    _use(agent, "spark-ds41f")
    sent = []

    def _create(*_a, **request):
        sent.append(request["reasoning_effort"])
        agent._ephemeral_reasoning_off = len(sent) == 1
        return _response(tool=len(sent) == 1)

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    assert sent == [EFFORT["spark-ds41f"], "none"]
    assert _turn_effort(home) == EFFORT["spark-ds41f"]


def _reasoning_only():
    """A reply cut at the length limit with nothing visible: the loop arms the one-shot continuation."""
    reply = _response()
    reply.choices[0].message = SimpleNamespace(content="", tool_calls=None, reasoning_content="hm " * 50)
    reply.choices[0].finish_reason = "length"
    return reply


@pytest.mark.parametrize("levels, start, then, sent, want", [
    (["low", "medium"], "xhigh", "xhigh", ["medium", "none"], "medium"),  # the route clamps the level
    (None, "low", "high", ["low", "none"], "low"),  # /reasoning changed between the two calls
    # The route refuses an off, so the continuation goes out as an ordinary call and names the turn.
    ("mandatory", "low", "high", ["low", "high"], "high"),
])
def test_a_turn_that_ends_on_the_one_shot_keeps_the_effort_of_the_call_before(home, levels, start, then, sent, want):
    """Prism 4f25acc823a6: the row took the live effort, which no call of the turn was sent at."""
    entry = {**SPARK["spark-ds41f"], **({"reasoning_efforts": levels} if isinstance(levels, list) else {})}
    _configure(home, {"spark-ds41f": entry})
    agent = _agent("spark-ds41f")
    agent.reasoning_config = {"enabled": True, "effort": start}
    agent._reasoning_disable_rejected = levels == "mandatory"
    seen = []

    def _create(*_a, **request):
        seen.append(request["reasoning_effort"])
        agent.reasoning_config = {"enabled": True, "effort": then}
        return _reasoning_only() if len(seen) == 1 else _response()

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    assert seen == sent
    assert _turn_effort(home) == want


@pytest.mark.parametrize("wire", [MODEL, "wire/" + MODEL])
def test_a_one_shot_that_is_refused_too_leaves_the_effort_of_the_call_before(home, monkeypatch, wire):
    """Prism 38ef9125bff9: neither call is accepted, so the row names the live route, not a level nobody sent.
    The failed calls are recorded under the name the request carried, which an adapter may have rewritten."""
    _configure(home, {"spark-ds41f": {**SPARK["spark-ds41f"], "reasoning_efforts": ["low", "medium"]}})
    agent = _agent("spark-ds41f")
    agent.reasoning_config = {"enabled": True, "effort": "xhigh"}
    build = agent._build_api_kwargs
    monkeypatch.setattr(agent, "_build_api_kwargs", lambda *a, **k: {**build(*a, **k), "model": wire})
    refused = _response()
    refused.choices[0].message = SimpleNamespace(content="", tool_calls=None, refusal="no")
    refused.choices[0].finish_reason = "content_filter"
    agent.client.chat.completions.create.side_effect = [_reasoning_only(), refused]
    agent.run_conversation("hello")
    sent = [call.kwargs["reasoning_effort"] for call in agent.client.chat.completions.create.call_args_list]
    assert sent == ["medium", "none"]
    assert _turn_effort(home) == "medium"


def test_a_failed_call_on_a_model_middleware_put_in_does_not_name_the_live_routes_effort(home, monkeypatch):
    """Only the agent's own wire form of the live model is the live route; another model is not."""
    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    agent.reasoning_config = {"enabled": True, "effort": "high"}
    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware",
                        lambda kwargs, dispatch, **_k: dispatch({**kwargs, "model": "other", "reasoning_effort": "low"}))
    refused = _response()
    refused.choices[0].message = SimpleNamespace(content="", tool_calls=None, refusal="no")
    refused.choices[0].finish_reason = "content_filter"
    agent.client.chat.completions.create.side_effect = [refused]
    agent.run_conversation("hello")
    assert (_turn_row(home)[1], _turn_effort(home)) == (MODEL, "high")


def test_a_nova_turn_on_bedrock_records_the_level_the_converse_request_carried(home, monkeypatch):
    """Prism 97e6717dd99f: Nova tops out at ``high``, in a field nested in ``additionalModelRequestFields``."""
    from run_agent import AIAgent

    _configure(home)
    bedrock = MagicMock()
    bedrock.converse_stream.side_effect = lambda **_k: {"stream": [
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "done"}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5}}}]}
    monkeypatch.setattr("agent.bedrock_adapter._get_bedrock_runtime_client", lambda *_a, **_k: bedrock)
    with patch("tools.schemas.get_tool_definitions", return_value=[]):
        agent = AIAgent(model="us.amazon.nova-2-lite-v1:0", provider="bedrock", api_mode="bedrock_converse", api_key="aws-sdk",
                        base_url="https://bedrock-runtime.us-east-1.amazonaws.com", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, session_id="s", platform="cli")
    agent.reasoning_config = {"enabled": True, "effort": "xhigh"}
    agent.run_conversation("hello")
    (call,) = bedrock.converse_stream.call_args_list
    assert call.kwargs["additionalModelRequestFields"]["reasoningConfig"]["maxReasoningEffort"] == "high"
    assert _turn_effort(home) == "high"


def test_a_one_shot_whose_request_names_no_effort_does_not_name_the_turn():
    """A wire whose effort is not read (Gemini), or that names no off (Nova), is still a one-shot; with no call before it, the
    live effort is all there is."""
    from agent.dispatch_route import built_request, sent_route, turn_route
    from agent.turn_finalizer import turn_reasoning_effort

    agent = SimpleNamespace(provider="gemini", model="m", base_url="", api_mode="chat_completions",
                            reasoning_config={"enabled": True, "effort": "high"}, _wire_one_shot_off=True)
    one_shot = {"route": sent_route(agent, {}, built_request(agent, {}))}
    before = {"route": {**one_shot["route"], "provider": "before", "reasoning_effort": "low"}}
    cut = {"accepted": False, "reasoning_effort": "medium"}
    for calls, want in (([before, one_shot], "low"), ([before, one_shot, one_shot], "low"), ([one_shot], "high"),
                        ([before, cut, one_shot], "medium"), ([before, one_shot, cut], "low")):
        route = turn_route(agent, calls)
        assert (route["provider"], turn_reasoning_effort(agent, calls, route)) == ("gemini", want)
    # No accepted call: the row names the live route, and only an effort sent on that route goes with it.
    here = {**cut, "provider": "gemini", "model": "m", "base_url": ""}
    refused = {**here}
    del refused["reasoning_effort"]
    for calls, want in (([here, refused], "medium"), ([{**here, "model": "fallback"}, refused], "high"), ([refused], "high")):
        assert turn_reasoning_effort(agent, calls, turn_route(agent, calls)) == want


@pytest.mark.parametrize("request_, want", [
    ({"reasoning_effort": "High "}, "high"),
    ({"reasoning_effort": "low", "extra_body": {"reasoning_effort": "max"}}, "max"),
    ({"extra_body": {"reasoning": {"enabled": True, "effort": "xhigh"}}}, "xhigh"),
    ({"extra_body": {"reasoning": {"enabled": False}}}, "none"),
    ({"reasoning": {"effort": "medium", "summary": "auto"}}, "medium"),
    ({"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}}, "max"),
    ({"thinking": {"type": "disabled"}}, "none"),
    ({"thinking": {"type": "enabled", "budget_tokens": 8000}}, ""),
    ({"additionalModelRequestFields": {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "high"}}}, "high"),
    ({"additionalModelRequestFields": {"reasoningConfig": {"type": "disabled"}}}, "none"),
    ({"additionalModelRequestFields": {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}}}, "max"),
    ({"additionalModelRequestFields": {"thinking": {"type": "enabled", "budget_tokens": 8000}}}, ""),
    ({"reasoning_effort": "default"}, ""),  # Groq's word for "on": not a level
    ({"output_config": {"format": {}}, "extra_body": None}, ""),
    (None, ""),
])
def test_the_effort_a_request_carries_is_read_in_every_wire_shape(request_, want):
    from agent.dispatch_route import request_reasoning_effort

    assert request_reasoning_effort(request_) == want


@pytest.mark.parametrize("sent, slot", [("other-model", ""), ("wire/" + MODEL, "spark")])
def test_a_model_only_middleware_put_in_the_request_does_not_carry_the_slot(home, monkeypatch, sent, slot):
    """Prism c1f1a9c42c72: the agent stays on its slot, the request does not. A wire form the agent itself
    built (row 2) is still the slot's model."""
    _configure(home, SPARK)
    agent = _agent("spark-ds41f")
    agent._model_slot = "spark"
    if slot:
        build = agent._build_api_kwargs
        monkeypatch.setattr(agent, "_build_api_kwargs", lambda *a, **k: {**build(*a, **k), "model": sent})
    else:
        monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware",
                            lambda kwargs, dispatch, **_k: dispatch({**kwargs, "model": sent}))
    agent.run_conversation("hello")
    assert _turn_row(home)[1:3] == (sent, slot)


@pytest.mark.parametrize("ending", ["fails", "abandoned", "signaled"])
def test_a_route_that_answered_nothing_does_not_name_the_turn(home, ending):
    """The stored shape: a fallback answers, then errors; the session is put back on its primary, which
    never answers before the turn ends."""
    import cli as cli_mod
    from agent.turn_finalizer import emit_abandoned_session_ends

    _configure(home, {**SPARK, **OTHER})
    agent = _agent("other", model="other-model")
    _use(agent, "other", "other-model")
    seen = []

    def _create(*_a, **_k):
        if not seen:
            seen.append("answered")
            return _response(tool=True)
        _use(agent, "spark-ds41f", slot="spark")
        if ending != "fails" and len(seen) == 1:
            if ending == "abandoned":
                emit_abandoned_session_ends([agent], "shutdown")
            else:  # SIGTERM to a kanban worker
                cli_mod._emit_interrupted_session_end(SimpleNamespace(agent=agent), reason="signal_15")
            seen.append((*_turn_row(home), _turn_effort(home)))
        agent._interrupt_requested = True
        raise RuntimeError("primary is down")

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    want = ("other", "other-model", "", "other", EFFORT["other"])
    assert (*_turn_row(home), _turn_effort(home)) == want
    assert seen[1:] == ([] if ending == "fails" else [want])


def test_a_turn_answered_on_two_routes_names_the_last_and_stays_mixed(home):
    _configure(home, {**SPARK, **OTHER})
    agent = _agent("spark-ds41f")
    replies = iter([True, False])

    def _create(*_a, **_k):
        tool = next(replies)
        # Between the calls: on to the other route. After the last one: back to the first.
        _use(agent, "other" if tool else "spark-ds41f")
        return _response(tool=tool)

    agent.client.chat.completions.create.side_effect = _create
    agent.run_conversation("hello")
    assert _turn_row(home) == ("other", MODEL, "", "mixed")
    assert sorted(_rows(home)[1]) == ["other", "spark-ds41f"]
