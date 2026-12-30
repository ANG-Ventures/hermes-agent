"""The Usage page and the Models page are groupings of one ledger, so their figures cannot disagree.

They used to be three aggregations of the same usage: tokens divided by another set's session count, old calls filed under
the session's current model, a header without the task rows its own table had, and warmups added twice.
"""

import time

import pytest

from agent.insights import InsightsEngine
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session
from hermes_cli.web_routers import analytics

DAY = 86400


def _call(store, session_id, model, tokens, *, task="", provider="p", name=None):
    store.usage.queue_usage(session_id, UsageDelta(
        tokens=TokenCounts(input_tokens=tokens, output_tokens=tokens // 10), api_call_count=1,
        route=BillingRoute(model=model, billing_provider=provider), task=task, billing_name=name))
    assert store.usage.flush_usage()


def _sql(store, sql, params=()):
    raw_holder(store)._execute_write(lambda conn: conn.execute(sql, params))


@pytest.fixture
def store(tmp_path):
    """``switch`` ran big, then small, and is labelled small; ``task`` ran small and compressed on big; ``warm`` ran big
    and had one cache warmup; ``idle`` never called a model. Two start days."""
    with open_persistence(profile_scope(home=tmp_path)) as opened:
        for session_id, model, age in (("switch", "big", 2), ("task", "small", 2), ("warm", "big", 1), ("idle", "small", 1)):
            seed_session(opened, session_id, "cli", model=model)
            _sql(opened, "UPDATE sessions SET started_at = ? WHERE id = ?", (time.time() - age * DAY, session_id))
        _call(opened, "switch", "big", 1000)
        _call(opened, "switch", "small", 200)
        _sql(opened, "UPDATE sessions SET model = 'small' WHERE id = 'switch'")
        _call(opened, "task", "small", 300)
        opened.usage.record_auxiliary_usage("task", "compression", model="big", billing_provider="p",
                                            tokens=TokenCounts(input_tokens=5000, output_tokens=500))
        _call(opened, "warm", "big", 400)
        _call(opened, "warm", "big", 70, task="cache_warm")
        yield opened


@pytest.fixture
def pages(store, tmp_path, monkeypatch):
    from hermes_cli.web_server_sessions import _open_session_db_at_path

    monkeypatch.setattr(analytics, "_open_session_db_for_profile",
                        lambda profile, read_only=True: _open_session_db_at_path(tmp_path / "state.db", read_only=True))
    return lambda: (analytics._get_usage_analytics(days=30), analytics._get_models_analytics(days=30))


def _inputs(rows):
    return {row["model"]: row["input_tokens"] for row in rows}


def test_tokens_per_session_divides_by_the_sessions_that_contributed(pages):
    """``task`` reached big only through its compression call; it is in the tokens, so it is in the denominator."""
    _, models = pages()
    big = next(row for row in models["models"] if row["model"] == "big")
    assert big["sessions"] == 3
    assert big["avg_tokens_per_session"] == pytest.approx((big["input_tokens"] + big["output_tokens"]) / 3)


def test_calls_stay_under_the_model_that_served_them_after_a_switch(pages, store):
    # Only the switched session: the other faults cannot move these numbers.
    _sql(store, "DELETE FROM sessions WHERE id != 'switch'")
    usage, _ = pages()
    assert _inputs(usage["by_model"]) == {"big": 1000, "small": 200}


def test_header_and_days_include_task_calls(pages, store):
    _sql(store, "DELETE FROM sessions WHERE id != 'task'")
    usage, _ = pages()
    assert (usage["totals"]["total_input"], usage["totals"]["total_api_calls"]) == (5300, 2)
    assert [(day["input_tokens"], day["api_calls"]) for day in usage["daily"]] == [(5300, 2)]


def test_a_warmup_is_counted_once(pages, store):
    _sql(store, "DELETE FROM sessions WHERE id != 'warm'")
    usage, _ = pages()
    assert [(row["model"], row["input_tokens"], row["api_calls"]) for row in usage["by_model"]] == [("big", 470, 2)]
    # The task table still names it.
    assert [(row["task"], row["input_tokens"]) for row in usage["by_task"]] == [("cache_warm", 70)]


def _assert_one_answer(store, usage, models):
    contributing: dict[str, set] = {}
    for session in store.usage_analytics.usage_ledger(started_after=0):
        for row in session["usage"] or ([session] if session["input_tokens"] else []):
            contributing.setdefault(row["model"], set()).add(session["session_id"])
    for figure, total in (("input_tokens", "total_input"), ("output_tokens", "total_output"), ("api_calls", "total_api_calls")):
        header = usage["totals"][total]
        assert header == models["totals"][total] > 0
        assert header == sum(row[figure] for row in usage["daily"]) == sum(row[figure] for row in usage["by_model"])
        assert header == sum(row[figure] for row in models["models"])
    for rows in (usage["by_model"], models["models"]):
        assert {row["model"]: row["sessions"] for row in rows} == {model: len(ids) for model, ids in contributing.items()}
    # The header counts the sessions started in the window, used or not.
    assert usage["totals"]["total_sessions"] == sum(day["sessions"] for day in usage["daily"]) == models["totals"]["total_sessions"]
    # `hermes insights` folds the same rows by its own names and prices.
    overview = InsightsEngine(None, persistence=store).generate(days=30)["overview"]
    assert overview["total_input_tokens"] == usage["totals"]["total_input"]


def test_every_figure_is_a_grouping_of_the_same_rows(pages, store):
    usage, models = pages()
    assert usage["totals"]["total_input"] == 1000 + 200 + 300 + 5000 + 400 + 70
    assert usage["totals"]["total_sessions"] == 4
    _assert_one_answer(store, usage, models)


def test_a_session_without_per_call_rows_counts_once_from_its_counters(pages, store):
    """A session from before the ledger, beside sessions that have one."""
    _sql(store, "DELETE FROM session_model_usage WHERE session_id = 'warm'")
    usage, models = pages()
    assert _inputs(usage["by_model"]) == {"big": 1000 + 5000 + 470, "small": 500}
    _assert_one_answer(store, usage, models)


def test_tool_calls_of_a_voice_only_session_go_to_the_route_that_served_it(pages, store):
    """A voice turn leaves ``sessions.model`` on the main model, which then has no card."""
    seed_session(store, "voice", "cli", model="main-model")
    _call(store, "voice", "voice-model", 10, task="voice_chat", provider="voicep")
    _sql(store, "UPDATE sessions SET tool_call_count = 1 WHERE id = 'voice'")
    _, models = pages()
    cards = {(row["model"], row["provider"]): row["tool_calls"] for row in models["models"]}
    assert cards[("voice-model", "voicep")] == 1
    assert "main-model" not in {model for model, _ in cards}


def test_a_session_on_two_providers_of_a_model_is_one_session_of_the_model(pages, store):
    _call(store, "warm", "big", 50, provider="q")
    for provider in ("p", "q"):
        _call(store, "warm", "lone", 5, provider=provider)
    _, models = pages()
    cards = {(row["model"], row["provider"]): (row["sessions"], row["model_sessions"]) for row in models["models"]}
    assert (cards["big", "p"], cards["big", "q"]) == ((3, 3), (1, 3))
    assert (cards["lone", "p"], cards["lone", "q"]) == ((1, 1), (1, 1))
    assert cards["small", "p"][1] is None          # its cards count nobody twice


def test_a_named_endpoint_has_its_own_card_with_the_sessions_tool_calls(pages, store):
    """It dispatches as ``custom``, which is all the session row says; a bigger card of the same model must not take its tools."""
    for session_id, provider, name in (("named", "custom", "my-box"), ("other", "p", None), ("bare", "custom", None)):
        seed_session(store, session_id, "cli", model="m")
        _call(store, session_id, "m", 9000 if name is None else 10, provider=provider, name=name)
    _sql(store, "UPDATE sessions SET tool_call_count = 4 WHERE id = 'named'")
    _, models = pages()
    cards = {row["provider"]: (row["input_tokens"], row["tool_calls"]) for row in models["models"] if row["model"] == "m"}
    assert cards == {"my-box": (10, 4), "p": (9000, 0), "custom": (9000, 0)}


def test_a_store_from_before_billing_names_keeps_its_per_call_rows(pages, store):
    """A read-only open adds no column, and losing the rows would file ``switch`` under one model."""
    before = pages()
    _sql(store, "ALTER TABLE session_model_usage DROP COLUMN billing_name")
    assert pages() == before
    assert len(store.usage_analytics.insight_model_usage(started_since=0)) == 6
