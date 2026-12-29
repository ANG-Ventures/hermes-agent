"""Headers, seat receipts, price class and body cap read the lane record, not lists of names (ontology A1 L4).

A pool gets what its row in lane-names.json lists. Any other name (a pin) goes by the relay its request dials.
"""
import json
from types import SimpleNamespace

import pytest

from agent import request_body_budget as rbb
from agent import usage_pricing as up
from agent.fork_ext import relay_headers as rh
from tests.agent import test_lane_facts as frozen
from tests.agent.test_lane_facts import (
    _ANSWERS, _DIALS, _FACTS, _RELAY, _TABLE, _checks, _first_request_pin, _headers_on_relay, _headers_sent, _served_by)

home, lf, registry = frozen.home, frozen.lf, frozen.registry   # its fixtures

_POOLS = [row["name"] for row in _TABLE["pools"]]
_SESSION, _LANE, _ACCEPTS = ["x-hermes-session"], ["x-hermes-lane", "x-hermes-lane-src"], ["x-hermes-accepts"]
_NEW = "claude-dplr"                                # a mode no code has heard of


def _add_pool(home, monkeypatch, listed, relay="http://127.0.0.1:18899", **changes):
    monkeypatch.setitem(_DIALS, _NEW, relay + "/v1")
    home.write_table(**{
        "families": {**_TABLE["families"], "d": {**_TABLE["families"]["d"], "modes": ["t", "h", "s", "p"]}},
        "modes": {**_TABLE["modes"], "p": {"value": "print"}},
        "pools": [*_TABLE["pools"], {"name": _NEW, "relay": relay, "path": "/v1", "capabilities": listed}], **changes})


def _rows(name, *, drop=(), add=()):
    return [{**row, "capabilities": [w for w in row["capabilities"] if w not in drop] + list(add)}
            if row["name"] == name else row for row in _TABLE["pools"]]


def _answers():
    return json.loads(json.dumps({check: {n: ask(n) for n in _FACTS} for check, ask in _checks().items()}))


def _changed(got, want=_ANSWERS):
    return {(check, n): now for check, row in got.items() for n, now in row.items() if want[check][n] != now}


# ── a pool that exists only in the table ──────────────────────────────────


@pytest.mark.parametrize("relay", ["http://127.0.0.1:18899", "http://127.0.0.1:18816"], ids=["own relay", "dtlr's relay"])
@pytest.mark.parametrize("listed,want", [
    (["session_affinity"], _SESSION),
    (["lane_header"], _LANE),
    (["error_class_v2"], _ACCEPTS),
    (["session_affinity", "lane_header", "error_class_v2"], _ACCEPTS + _LANE + _SESSION),
    ([], []),
])
def test_a_table_only_pool_gets_the_headers_its_row_lists(registry, home, monkeypatch, relay, listed, want):
    _add_pool(home, monkeypatch, listed, relay)
    assert _headers_sent(_NEW) == want
    pinned = bool({"session_affinity", "lane_header"} & set(listed))
    assert _first_request_pin(_NEW) == [["x-hermes-pin-sub"] if pinned else [], pinned]
    assert rh.pooled_capability_face(_NEW) is rh.pool_capability_lane(_NEW) is ("error_class_v2" in listed)


def test_a_pin_of_a_table_only_pool_goes_by_the_relay_it_dials(registry, home, monkeypatch):
    _add_pool(home, monkeypatch, ["session_affinity", "lane_header", "error_class_v2"])
    monkeypatch.setitem(_DIALS, "claude-dplx-7", _DIALS[_NEW])
    assert _headers_sent("claude-dplx-7") == _ACCEPTS + _LANE + _SESSION
    assert _headers_sent("claude-dplx-7", "http://10.0.0.7:18899/v1") == []


@pytest.mark.parametrize("listed,seat", [(["seat_receipt"], "sub-vps-7"), (["error_class_v2"], None)])
def test_a_table_only_pool_has_its_seat_recorded_when_its_row_says_so(registry, home, monkeypatch, listed, seat):
    _add_pool(home, monkeypatch, listed)
    assert _served_by(_NEW, "sub-vps-7") == [seat, "wire"]


@pytest.mark.parametrize("kind,notional", [(None, True), ("api", False)])
def test_a_table_only_family_gets_the_price_class_of_its_billing(registry, home, kind, notional):
    assert not up.is_notional_anthropic_provider("claude-flr")
    home.write_table(families={**_TABLE["families"], "f": {**_TABLE["families"]["a"], **({"kind": kind} if kind else {})}},
                     url_fields={**_TABLE["url_fields"], "f.l": "flx_url"},
                     pools=[*_TABLE["pools"], {"name": "claude-flr", "relay": "http://127.0.0.1:18899", "path": "/v1",
                                               "capabilities": []}])
    for name in ("claude-flr", "claude-flx-7"):
        assert up.is_notional_anthropic_provider(name) is notional
        assert up.resolve_billing_route("claude-opus-5-5", provider=f"custom:{name}").billing_mode == (
            "official_docs_snapshot" if notional else "unknown")


@pytest.fixture
def uncapped(monkeypatch):
    """Every profile but anthropic's own states no body cap, as the relay plugins' do."""
    cap = {"anthropic": 1000}
    monkeypatch.setattr("providers.get_provider_profile",
                        lambda name: SimpleNamespace(get_max_request_body_bytes=lambda model: cap.get(name)))


def _cap(name):
    return rbb.request_body_limit_for_provider(name, "claude-opus-5-5", api_mode="anthropic_messages")


def test_the_body_cap_follows_the_row(registry, home, uncapped, monkeypatch):
    assert [_cap(n) for n in ("claude-apr", "claude-apx-7", "claude-apx-07")] == [1000] * 3
    assert [_cap(n) for n in ("claude-alr", "claude-alx-7", "claude-bpx-7", "claude-dslx-7", "openrouter")] == [None] * 5
    _add_pool(home, monkeypatch, ["anthropic_body_cap"])
    assert _cap(_NEW) == _cap("claude-dplx-7") == 1000
    home.table.unlink()
    assert [_cap(n) for n in ("claude-apr", "claude-apx-7", "claude-alr", "claude-bpx-7", _NEW)] == [
        1000, 1000, None, None, None]


def test_an_edited_row_counts_from_the_next_request_also_for_a_published_lane(registry, lf, home):
    lf.register(lf.lane_of("claude-dtlr"))
    assert "x-hermes-lane" in _headers_sent("claude-dtlr")
    home.write_table(pools=_rows("claude-dtlr", drop=["lane_header"]))
    assert _headers_sent("claude-dtlr") == _ACCEPTS


# ── pins ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("words", [None, {"error_class_v2"}, {"error_class_v2", "lane_header"}],
                         ids=["unpublished", "published before", "published with lane_header"])
@pytest.mark.parametrize("bridge_lane", [True, False])
def test_a_bpx_pin_on_the_bpr_relay_keeps_its_lane_header(registry, lf, words, bridge_lane):
    """claude-bpr's row has no lane_header; claude-btpr shares its relay and has. The pin goes by the relay."""
    if words is not None:
        lf.register(lf.LaneFacts(**{**vars(lf.lane_of("claude-bpx-7")), "capabilities": frozenset(words)}))
    assert set(_LANE) <= set(_headers_on_relay("claude-bpx-7", bridge_lane=bridge_lane))
    assert "x-hermes-lane" not in _headers_on_relay("claude-bpr", bridge_lane=False)


def test_a_pin_whose_pool_is_unknown_is_not_read_as_lacking_a_header(registry, lf):
    """claude-dslx-N does not say its pool; until its publish the record has no words for it."""
    assert lf.lane_of("claude-dslx-7").capabilities == frozenset()
    before = _headers_sent("claude-dslx-7")
    assert before == _ACCEPTS + _LANE
    lf.register(lf.LaneFacts(**{**vars(lf.lane_of("claude-dslx-7")), "pool": "claude-dtlr",
                                "capabilities": lf.lane_of("claude-dtlr").capabilities}))
    assert _headers_sent("claude-dslx-7") == before


# ── seat_attribution and seat_receipt are two behaviours ──────────────────


@pytest.mark.parametrize("name", _POOLS)
def test_each_word_answers_for_the_column_it_replaced(registry, name):
    from agent import chat_completion_helpers as cch

    row = next(r["capabilities"] for r in _TABLE["pools"] if r["name"] == name)
    assert ("seat_attribution" in row) is _ANSWERS["chat_completion_helpers.POOLED_PROVIDERS"][name]
    assert ("seat_attribution" in cch.pool_capabilities(name)) is ("seat_attribution" in row)
    assert ("seat_receipt" in row) is (rh.receipt_relay_class(name, _DIALS[name]) == "seat")


def test_dropping_seat_receipt_from_one_row_refuses_only_that_pools_receipt(registry, home):
    home.write_table(pools=_rows("claude-btpr", drop=["seat_receipt"]))
    assert _changed(_answers()) == {
        ("relay_headers.receipt_relay_class", "claude-btpr"): "",
        ("chat_completion_helpers.served_by_seat", "claude-btpr"): [None, "wire"]}


def test_adding_seat_attribution_to_that_row_leaves_its_receipt_alone(registry, home):
    home.write_table(pools=_rows("claude-btpr", add=["seat_attribution"]))
    assert _changed(_answers()) == {
        ("chat_completion_helpers.POOLED_PROVIDERS", "claude-btpr"): True,
        ("fallback_policy.pool_can_seat_attribution", "claude-btpr"): True,
        ("fallback_events.quota_seat_on_relay", "claude-btpr"): True}


def test_a_table_older_than_seat_receipt_changes_no_answer(registry, home):
    """The runtime may deploy first. Read as "no pool names its seat", the old table would drop every call's seat."""
    home.write_table(pools=[{**r, "capabilities": [w for w in r["capabilities"] if w != "seat_receipt"]}
                            for r in _TABLE["pools"]])
    assert _changed(_answers()) == {}


def test_the_credit_relay_names_a_key_and_never_a_seat(registry):
    """claude-pool credit_lane_relay stamps ``credit:<persona>`` on every reply, on both of its pooled faces."""
    for name in ("claude-elr", "claude-epr"):
        assert _served_by(name, "credit:sub-vps-7") == ["credit:sub-vps-7", "wire"]
        assert _served_by(name, "sub-vps-7") == [None, "wire"]
        assert rh.receipt_relay_class(name, "http://127.0.0.1:18899/anthropic") == ""


def test_a_fork_pins_its_first_request_on_claude_btprf(registry, home):
    """It shares claude-btpr's relay, which honours the pin; the old list of names had left it out."""
    assert _first_request_pin("claude-btprf") == _first_request_pin("claude-btpr") == [["x-hermes-pin-sub"], True]
    home.write_table(pools=_rows("claude-btprf", drop=["lane_header"]))
    assert _first_request_pin("claude-btprf") == [[], False]


# ── no table to trust, and names outside it ───────────────────────────────

# What the lists of names answered, where the table now answers otherwise.
_BY_NAME_ONLY = {
    "relay_headers.first_request_pin": {"claude-btprf": [[], False]},
    "relay_headers.pooled_capability_face": {"claude-btprf": False},
    "chat_completion_helpers.served_by_seat": {"claude-alx-s": [None, "wire"]},
    "chat_completion_helpers.served_by_credit_key": {"claude-alx-s": [None, "wire"]},
}


@pytest.mark.parametrize("table", [None, "{", json.dumps({**_TABLE, "pools": [*_TABLE["pools"], _TABLE["pools"][0]]})],
                         ids=["missing", "not json", "one lane twice"])
def test_without_a_table_every_lane_answers_as_the_lists_did(registry, lf, home, table):
    if table is None:
        home.table.unlink()
    else:
        home.write(home.table, table)
    mine = {check: ask for check, ask in _checks().items()
            if check.split(".")[0] in ("relay_headers", "chat_completion_helpers", "request_body_budget")}
    got = json.loads(json.dumps({check: {n: ask(n) for n in _FACTS} for check, ask in mine.items()}))
    want = {check: {**_ANSWERS[check], **_BY_NAME_ONLY.get(check, {})} for check in mine}
    assert _changed(got, want) == {}
    assert {n for n in _FACTS if up.is_notional_anthropic_provider(n)} == {
        "claude-apr", "claude-alr", "claude-alrf", "claude-bpr", "claude-apx-0", "claude-apx-7", "claude-bpx-0",
        "claude-bpx-7"}


@pytest.mark.parametrize("with_table", [True, False])
def test_retired_names_keep_their_price(registry, home, with_table):
    """Old rows are priced again under the name they were recorded with."""
    if not with_table:
        home.table.unlink()
    for name in ("claude-alrs", "claude-dalrs", "claude-dalrf", "claude-api-proxy", "claude-bridge", "claude-apx-07",
                 "claude-bpx-999"):
        assert up.is_notional_anthropic_provider(name), name
    for name in ("claude-elr", "claude-epr", "claude-elx-7", "claude-nonsense", "anthropic", "", None):
        assert not up.is_notional_anthropic_provider(name), name


def test_the_three_names_without_a_row(registry, monkeypatch):
    """claude-alrs spells claude-alr. The other two name no lane: nothing by name, the relay's headers by origin."""
    monkeypatch.setitem(_DIALS, "claude-alrs", _RELAY["claude-alr"])
    assert _headers_sent("claude-alrs") == _headers_sent("claude-alr")
    for name in ("claude-dalrs", "claude-dalrf"):
        assert _headers_sent(name) == []
        assert _first_request_pin(name) == [[], False]
        assert rh.receipt_relay_class(name, None) == ""
        assert _headers_sent(name, _RELAY["claude-alr"]) == _headers_sent("claude-alr")


def test_the_loopback_guard_does_not_depend_on_the_table(registry, home):
    home.table.unlink()
    for name in (*_POOLS, "claude-alrs", "claude-dalrs", "claude-dalrf", "claude-dtlrs", "claude-bpr-tui", "claude-bhpr",
                 "claude-duet", "openai-elr", "gemini-elr"):
        with pytest.raises(rh.LoopbackLaneRefused):
            rh.require_loopback_lane("https://relay.example.com/v1", name)


@pytest.mark.parametrize("url", ["https://relay.example.com/v1", "http://10.0.0.7:18899/v1"])
def test_a_table_only_pool_may_dial_only_this_machine(registry, home, monkeypatch, url):
    """It gets headers and a receipt by name, so it takes the guard of the pools that always had them."""
    _add_pool(home, monkeypatch, ["session_affinity", "lane_header", "seat_receipt"])
    with pytest.raises(rh.LoopbackLaneRefused, match=_NEW):
        rh.require_loopback_lane(url, _NEW)
    assert rh.require_loopback_lane(_DIALS[_NEW], _NEW) == _NEW
    assert rh.require_loopback_lane(url, "claude-dplx-7") == ""      # a pin may dial its own box


@pytest.mark.parametrize("moved_by", ["variable", "config entry"])
def test_an_unnamed_route_to_a_table_only_pools_moved_address_is_that_lane(registry, home, monkeypatch, moved_by):
    from agent.fork_ext import lane_settings

    _add_pool(home, monkeypatch, ["session_affinity", "seat_receipt"])
    url = "http://10.0.0.7:18899/v1"
    assert rh.require_loopback_lane(url, "custom") == ""
    if moved_by == "variable":
        monkeypatch.setenv("CLAUDE_DPLR_BASE_URL", url)
    else:
        monkeypatch.setattr(lane_settings, "_config_endpoints", lambda: iter([("k", _NEW, "http://10.0.0.7:18899")]))
    with pytest.raises(rh.LoopbackLaneRefused, match=_NEW):
        rh.require_loopback_lane(url, "custom")


def test_a_table_only_pool_stays_on_this_machine_after_its_table_is_gone(registry, lf, home, monkeypatch):
    """The gateway still has the lane registered, with its address and its key."""
    _add_pool(home, monkeypatch, ["session_affinity", "seat_receipt"])
    lf.register(lf.lane_of(_NEW))
    for change in (lambda: home.write_table(), lambda: home.write(home.table, "{"), home.table.unlink):
        change()
        with pytest.raises(rh.LoopbackLaneRefused, match=_NEW):
            rh.require_loopback_lane("https://relay.example.com/v1", _NEW)
        assert rh.receipt_relay_class(_NEW, "https://relay.example.com/v1") == ""


@pytest.mark.parametrize("read_by", ["publish", "table"])
def test_a_pool_that_lists_no_word_keeps_its_guard_when_its_row_goes(registry, lf, home, monkeypatch, read_by):
    """The guard follows from having been a pool, not from a word in the row. Each home remembers its own pools."""
    _add_pool(home, monkeypatch, [])
    facts = lf.lane_of(_NEW)
    assert facts.capabilities == frozenset()
    if read_by == "publish":                         # the plugin read the table; this module never did
        lf._homes.clear()
        home.table.unlink()
        lf.register(facts)
    nothing = lambda: None                                                                    # noqa: E731
    for change in (nothing, lambda: home.write_table(), lambda: home.write(home.table, "{"),
                   lambda: home.table.unlink(missing_ok=True)):
        change()
        with pytest.raises(rh.LoopbackLaneRefused, match=_NEW):
            rh.require_loopback_lane("https://relay.example.com/v1", _NEW)
        assert rh.require_loopback_lane(_DIALS[_NEW], _NEW) == _NEW
        assert rh.require_loopback_lane("https://relay.example.com/v1", "claude-cpr") == ""   # never had a row
        assert _NEW not in lf.pools() or change is nothing                                    # a grant still ends


def test_a_row_that_writes_out_its_default_harness_guards_both_spellings(registry, home):
    """lane_of reads claude-baprs as claude-bapr, so the guard is asked for a name no row spells."""
    home.write_table(pools=[*_TABLE["pools"], {"name": "claude-baprs", "relay": "http://127.0.0.1:18899", "path": "/v1",
                                               "capabilities": ["seat_receipt"]}])
    for change in (lambda: None, home.table.unlink):
        change()
        for name in ("claude-baprs", "claude-bapr"):
            with pytest.raises(rh.LoopbackLaneRefused, match="claude-bapr"):
                rh.require_loopback_lane("https://relay.example.com/v1", name)


def test_the_loopback_guard_knows_every_spelling_that_gets_a_pools_headers(registry, home):
    """claude-aprs is claude-apr with its default harness written out; no provider plugin has that alias."""
    assert _headers_sent("claude-aprs", _RELAY["claude-apr"]) == _headers_sent("claude-apr")
    with pytest.raises(rh.LoopbackLaneRefused, match="claude-apr"):
        rh.require_loopback_lane("https://relay.example.com/v1", "claude-aprs")
    for name in ("claude-cpr", "claude-apx-7", "claude-alx-s", "openrouter"):   # no pool row
        assert rh.require_loopback_lane("https://relay.example.com/v1", name) == ""


def test_a_pin_known_only_to_the_record_needs_its_relay_for_a_receipt(registry):
    """claude-alx-s is seat 26 by its name; a reply from anywhere else must not say otherwise."""
    from agent import chat_completion_helpers as cch

    def recorded(url):
        return cch._route_identity("claude-alx-s", {"x-pool-served-by": "sub-vps-7"}, base_url=url)

    assert recorded("https://example.com") == recorded(None) == ("claude-alx-s", "pinned")
    assert recorded(_RELAY["claude-alr"]) == ("sub-vps-7", "wire")


@pytest.mark.parametrize("name,dials,seat", [
    ("claude-epr", "claude-epr", "credit:sub-vps-7"), ("claude-elr", "claude-elr", "credit:sub-vps-7"),
    ("claude-apr", "claude-apr", "sub-vps-7"),
    ("claude-dalrf", "claude-apr", "sub-vps-7"),        # no row: trusted by the relay it dials
    ("claude-dalrf", "openrouter", None), ("openrouter", "openrouter", None),
    ("claude-alx-7", "claude-alr", None)])              # a pin's row goes by its name, as before
def test_a_non_streaming_messages_call_keeps_the_receipt(registry, name, dials, seat):
    from agent import chat_completion_helpers as cch

    def create(api_kwargs, *, client, on_response=None):
        if on_response:
            on_response(SimpleNamespace(headers={"x-pool-served-by": seat or "sub-vps-7"}))
        return SimpleNamespace()

    agent = SimpleNamespace(provider=name, api_mode="anthropic_messages", _anthropic_messages_create=create,
                            base_url=_RELAY.get(dials, "https://example.com"),
                            _capture_anthropic_response_headers=lambda response: None)
    reply = cch._dispatch_nonstreaming_api_request(agent, {}, make_client=lambda *a, **k: object())
    assert (getattr(reply, "pool_headers", None) or {}).get("x-pool-served-by") == seat


# ── the URL a call used decides its receipt ───────────────────────────────

_ENTRY = "my-apr"                                   # a user's provider entry, registered on the claude-apr relay


def _recorded_seat(url, *, streaming):
    """The seat the ledger row of one Messages call of ``_ENTRY`` to ``url`` gets, when the reply names sub-vps-7."""
    from agent import chat_completion_helpers as cch

    reply = SimpleNamespace(headers={"x-pool-served-by": "sub-vps-7"})

    def create(api_kwargs, *, client, on_response=None):
        if on_response:
            on_response(reply)
        return SimpleNamespace(usage=None)

    agent = SimpleNamespace(provider=_ENTRY, model="claude-opus-5-5", api_mode="anthropic_messages", base_url=url,
                            _anthropic_messages_create=create,
                            _capture_anthropic_response_headers=lambda response: None)
    if streaming:                                    # it keeps every reply's headers; the ledger row is the gate
        message = cch._stamp_pool_headers(SimpleNamespace(usage=None), cch._snapshot_pool_headers(reply))
    else:
        message = cch._dispatch_nonstreaming_api_request(agent, {}, make_client=lambda *a, **k: object())
        assert bool(getattr(message, "pool_headers", None)) is (url == _RELAY["claude-apr"])
    return cch._api_call_identity(agent, getattr(message, "pool_headers", None) or {}, _ENTRY)[0]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("url,seat", [("https://example.com", None), (_RELAY["claude-apr"], "sub-vps-7")])
def test_an_entry_on_a_pool_relay_records_a_seat_only_when_it_dialed_it(registry, monkeypatch, streaming, url, seat):
    monkeypatch.setitem(_DIALS, _ENTRY, _RELAY["claude-apr"])
    assert _recorded_seat(url, streaming=streaming) == seat


@pytest.mark.parametrize("name", [_ENTRY, "claude-dalrf"])
def test_the_registered_relay_answers_only_when_no_url_is_given(registry, monkeypatch, name):
    """An advisor's call in a composite turn carries only the provider's name."""
    assert rh.receipt_relay_class(name) == ""
    monkeypatch.setitem(_DIALS, name, _RELAY["claude-apr"])
    rh.reset_affinity_relay_origins()
    assert rh.receipt_relay_class(name) == rh.receipt_relay_class(name, "") == "seat"
    assert rh.receipt_relay_class(name, _RELAY["claude-apr"]) == "seat"
    for url in ("https://example.com", "http://127.0.0.1:18899/anthropic", "no-scheme.example.com"):
        assert rh.receipt_relay_class(name, url) == ""
        assert not rh.messages_call_keeps_receipt(name, url)


def test_each_profile_home_judges_a_url_by_its_own_relays(registry, tmp_path, monkeypatch):
    """One process serves many homes, and their registries may put claude-apr on different ports."""
    from hermes_constants import get_hermes_home

    first, second = tmp_path, tmp_path / "second"
    second.mkdir()
    (second / "plugins").symlink_to(first / "plugins")                      # one table, so both ask for the same pools
    port = {first: 18899, second: 18900}
    monkeypatch.setattr(rh, "_provider_base_url", lambda name: (
        f"http://127.0.0.1:{port[get_hermes_home()]}/v1" if name == "claude-apr" else None))
    for bound in (first, second, first):             # the memo of one home is warm when the next one asks
        monkeypatch.setenv("HERMES_HOME", str(bound))
        for home_, number in port.items():
            assert rh.receipt_relay_class(_ENTRY, f"http://127.0.0.1:{number}/v1") == ("seat" if home_ is bound else "")


# ── the expensive-model warning ───────────────────────────────────────────


def test_the_cost_warning_fires_on_subscription_lanes_and_not_on_the_credit_relays(registry, monkeypatch):
    """A lane has a known price when a subscription seat bills it, whatever its mode, harness or pin. Decided for all of
    them as for claude-alr: the warning is about the model picked, and the lane does not change that."""
    from hermes_cli.model_cost_guard import expensive_model_warning

    monkeypatch.setitem(up._OFFICIAL_DOCS_PRICING, ("anthropic", "claude-costly-9"), up.PricingEntry(
        input_cost_per_million=up.Decimal("20.01"), output_cost_per_million=up.Decimal(50), source="official_docs_snapshot"))

    def warned(model):
        return {n for n in _FACTS for provider in (n, f"custom:{n}")
                if expensive_model_warning(model, provider=provider, base_url=_DIALS.get(n))}

    silent = {"claude-elr", "claude-epr", "claude-elx-0", "claude-elx-7", "claude-epx-7"}
    assert warned("claude-costly-9") == set(_FACTS) - silent
    assert warned("claude-opus-5-5") == set()
