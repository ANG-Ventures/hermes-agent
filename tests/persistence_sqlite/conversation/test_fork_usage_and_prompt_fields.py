"""The fork's storage fields through the storage interface: unknown-usage flags, the last-turn split and the
stored prompt's static prefix length."""

import pytest

from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta

ROUTE = BillingRoute(model="m", billing_provider="p")


@pytest.fixture
def store(backend, scope_a):
    from persistence.sqlite.conversation._store.sessions import create_session

    handle = backend.open(scope_a)
    create_session(handle.holder(), "s", "cli", model="m")
    return handle


def _row(store, table="sessions", key="id", value="s"):
    return dict(store.holder()._read_one(f"SELECT * FROM {table} WHERE {key} = ?", (value,)))


def _apply(store, *deltas, together=False):
    for delta in deltas:
        store.usage.queue_usage("s", delta)
        assert together or store.usage.flush_usage()
    assert store.usage.flush_usage()


@pytest.mark.parametrize("together", [False, True], ids=["one-by-one", "merged"])
def test_an_unknown_counter_latches_and_the_last_turn_is_a_snapshot(store, together):
    _apply(
        store,
        UsageDelta(tokens=TokenCounts(input_tokens=10, output_tokens=5), api_call_count=1, route=ROUTE,
                   cache_read_tokens_unknown=True, last_turn_input_tokens=10, last_turn_output_tokens=5,
                   last_turn_cache_read_tokens_unknown=True),
        UsageDelta(tokens=TokenCounts(input_tokens=7, output_tokens=2), api_call_count=1, route=ROUTE,
                   last_turn_input_tokens=7, last_turn_cache_read_tokens_unknown=False),
        together=together,
    )
    for row in (_row(store), _row(store, "session_model_usage", "session_id")):
        assert (row["input_tokens"], row["output_tokens"], row["api_call_count"]) == (17, 7, 2)
        # Unknown is not zero, and one unmeasured call marks the total for good.
        assert (row["cache_read_tokens_unknown"], row["input_tokens_unknown"], row["usage_unknown"]) == (1, 0, 0)
    row = _row(store)
    # Never summed; a field the newest report leaves out keeps the stored value.
    assert (row["last_turn_input_tokens"], row["last_turn_output_tokens"]) == (7, 5)
    assert row["last_turn_cache_read_tokens_unknown"] == 0


def test_an_unpriced_call_reads_partial_only_beside_priced_spend(store):
    unknown = UsageDelta(tokens=TokenCounts(input_tokens=1), api_call_count=1, route=ROUTE, cost_status="unknown")
    _apply(store, unknown)
    assert _row(store)["cost_status"] == "unknown"
    _apply(store, UsageDelta(
        tokens=TokenCounts(input_tokens=1), api_call_count=1, route=ROUTE, estimated_cost_usd=0.5, cost_status="estimated"))
    _apply(store, unknown)
    assert _row(store)["cost_status"] == "partial"
    # Another route's row holds no priced spend, whatever the session total says.
    _apply(store, UsageDelta(
        tokens=TokenCounts(input_tokens=1), api_call_count=1, route=BillingRoute(model="free", billing_provider="p"),
        cost_status="partial"))
    assert _row(store, "session_model_usage", "model", "free")["cost_status"] == "unknown"
    assert _row(store, "session_model_usage", "model", "m")["cost_status"] == "partial"


def test_auxiliary_usage_keeps_its_unknown_flags(store):
    store.usage.record_auxiliary_usage("s", "vision", model="v", billing_provider="p",
                                       tokens=TokenCounts(input_tokens=3), usage_unknown=True, output_tokens_unknown=True)
    row = _row(store, "session_model_usage", "task", "vision")
    assert (row["input_tokens"], row["usage_unknown"], row["output_tokens_unknown"], row["input_tokens_unknown"]) == (3, 1, 1, 0)
    assert _row(store)["usage_unknown"] == 0


def test_the_static_prefix_length_follows_its_prompt(store):
    store.sessions.update_system_prompt("s", "static|suffix", static_prefix_len=7)
    assert _row(store)["system_prompt_static_len"] == 7
    store.lineage.publish_compression_child(
        "s", CompressionChild(session_id="child", source="cli", system_prompt="stat|suffix", static_prefix_len=5),
        [NewMessage(role="user", content="handoff")], require_compression_lease=False)
    assert _row(store, value="child")["system_prompt_static_len"] == 5
    # A new prompt without a split never keeps the old one's length.
    store.sessions.update_system_prompt("s", "other")
    assert _row(store)["system_prompt_static_len"] is None
