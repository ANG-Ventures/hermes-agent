"""web_search budget per caller tree (t_be4fe022): one ledger and one cap per host, a per-tree
share, a hard stop after STOP_AFTER calls that returned nothing after a budget refusal (breaker
open or not), UTC-day rollover."""
from __future__ import annotations

import json
import logging
import threading
from unittest.mock import patch

import pytest

import tools.web_search_budget as b
import tools.web_tools as web_tools
from agent import execution


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(b, "_budget", lambda: 10)  # share 0.4 -> 4 per tree
    return tmp_path


def who(tree, delegation="", card=""):
    return b.Caller(tree=tree, delegation=delegation, card=card)


def ledger():
    return json.loads(b._state_path().read_text(encoding="utf-8-sig"))


def spend_day(n=10):
    for i in range(n):
        b.record_call("exa", who(f"other-{i % 3}"))


# ── who ───────────────────────────────────────────────────────────────────────

def test_caller_is_the_tree_root_with_the_delegation_id(home, monkeypatch):
    from agent.delegation_context import delegated_child_context
    monkeypatch.setenv("HERMES_SESSION_ID", "root-sid")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_card1234")
    monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())  # as every entry point does at start
    assert b.caller() == who("root-sid", "", "t_card1234")
    with delegated_child_context("child-sid"):
        assert b.caller() == who("root-sid", "child-sid", "t_card1234")
        with delegated_child_context("grandchild-sid"):
            assert b.caller().tree == "root-sid"


def test_a_child_on_an_executor_thread_keeps_its_builders_tree(home, monkeypatch):
    from agent.delegation_context import delegated_child_context, register_delegation_root
    monkeypatch.setenv("HERMES_SESSION_ID", "root-sid")
    register_delegation_root("child-sid")  # _build_child_agent, on the parent's thread
    seen = {}

    def child():
        with delegated_child_context("child-sid"):
            seen["child"] = b.caller().tree

    t = threading.Thread(target=child)
    t.start()
    t.join()
    assert seen == {"child": "root-sid"}


def test_entries_and_log_lines_carry_tree_delegation_and_card(home, caplog):
    caplog.set_level(logging.INFO, logger="tools.web_search_budget")
    b.record_call("exa", who("root-1", "child-1", "t_abcd"))
    assert ledger()["callers"]["root-1"] == {"count": 1, "empty_after_refusal": 0, "delegation": "child-1", "card": "t_abcd"}
    assert any("tree=root-1 delegation=child-1 card=t_abcd" in r.getMessage() for r in caplog.records)


# ── one ledger and one cap per host ───────────────────────────────────────────

def test_two_profiles_on_one_host_share_one_count(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_budget", lambda: 10)
    (tmp_path / "profiles" / "athena").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    b.record_call("exa", who("a"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    assert b.record_call("tavily", who("b")) == 2
    assert json.loads((tmp_path / "state" / "web_search_budget.json").read_text())["counts"] == {"exa": 1, "tavily": 1}
    assert not (tmp_path / "profiles" / "athena" / "state" / "web_search_budget.json").exists()


def test_the_cap_is_read_from_the_root_config_only(tmp_path, monkeypatch):
    (tmp_path / "profiles" / "athena").mkdir(parents=True)
    (tmp_path / "config.yaml").write_text("web:\n  search_daily_budget: 7\n")
    (tmp_path / "profiles" / "athena" / "config.yaml").write_text("web:\n  search_daily_budget: 100\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    assert b._budget() == 7
    (tmp_path / "config.yaml").unlink()
    assert b._budget() == b.DEFAULT_DAILY_BUDGET


def test_a_profile_config_value_does_not_change_the_enforced_cap(tmp_path, monkeypatch):
    (tmp_path / "profiles" / "athena").mkdir(parents=True)
    (tmp_path / "config.yaml").write_text("web:\n  search_daily_budget: 2\n")
    (tmp_path / "profiles" / "athena" / "config.yaml").write_text("web:\n  search_daily_budget: 100\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    for tree in ("a", "b"):
        assert b.budget_exceeded("exa", who(tree)) is None
        b.record_call("exa", who(tree))
    msg = b.budget_exceeded("exa", who("c"))
    assert msg and "2/2" in msg


def test_an_unavailable_host_lock_fails_closed_to_the_profile_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_budget", lambda: 10)
    (tmp_path / "profiles" / "athena").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))

    class NoLock:
        def __init__(self, path):
            pass

        def __enter__(self):
            raise RuntimeError("no lock")

    monkeypatch.setattr("hermes_cli.active_sessions._FileLock", NoLock)
    b.record_call("exa", who("a"))
    assert not (tmp_path / "state" / "web_search_budget.json").exists()
    assert (tmp_path / "profiles" / "athena" / "state" / "web_search_budget.json").exists()


# ── one tree stops at its share ───────────────────────────────────────────────

def test_one_tree_stops_at_its_share_while_another_tree_searches(home):
    for _ in range(4):
        assert b.budget_exceeded("tavily", who("big")) is None
        b.record_call("tavily", who("big", "child-x"))
    msg = b.budget_exceeded("tavily", who("big"))
    assert msg and "share (4/4, CALLER_SHARE=0.4 of 10)" in msg and "\n" not in msg
    assert b.budget_exceeded("tavily", who("small")) is None


def test_a_refusal_names_the_reset_and_the_top_three_trees(home):
    for tree, n in (("t1", 4), ("t2", 3), ("t3", 2), ("t4", 1)):
        for _ in range(n):
            b.record_call("exa", who(tree))
    msg = b.budget_exceeded("exa", who("t5"))
    assert "resets 00:00 UTC" in msg and "top caller trees: t1 4, t2 3, t3 2" in msg and "t4" not in msg


# ── the stop: STOP_AFTER calls that returned nothing after a refusal ──────────

class _Ok:
    def __init__(self, name, refuse=False):
        self.name = self.display_name = name
        self.calls, self.refuse = 0, refuse

    def supports_search(self):
        return True

    def is_available(self):
        return True

    def search(self, query, limit=5):
        assert not self.refuse, "a refused provider must not be called"
        self.calls += 1
        return {"success": True, "data": {"web": [{"url": f"https://{self.name}.example"}]}}


def _rig(monkeypatch, providers, env, cfg):
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: cfg)
    monkeypatch.setattr(web_tools, "_ensure_web_plugins_loaded", lambda: None)
    monkeypatch.setattr("agent.web_search_registry.get_provider", lambda name: providers.get(name))
    monkeypatch.setattr("agent.web_search_provider.get_provider_env", lambda name: env.get(name, ""))
    monkeypatch.setattr("agent.web_search_registry._keyless_tier_enabled", lambda: True)


RING_OK = {"success": True, "data": {"web": [{"url": "https://ring.example"}]}}
RING_FAIL = {"success": False, "error": "every keyless vendor failed"}


def test_spent_budget_with_keyless_serving_never_stops(home, monkeypatch):
    from plugins.web import keyless_mcp
    _rig(monkeypatch, {"exa": _Ok("exa", refuse=True)}, {"EXA_API_KEY": "k"}, {"backend": "exa"})
    monkeypatch.setenv("HERMES_SESSION_ID", "storm-sid")
    spend_day()
    with patch.object(keyless_mcp, "search_with_failover", return_value=RING_OK) as ring:
        outs = [json.loads(web_tools.web_search_tool(f"company {i}", limit=2)) for i in range(10)]
    assert all(o["success"] is True for o in outs)
    assert ring.call_count == 10
    assert b.stopped(who("storm-sid")) is None
    assert ledger()["callers"].get("storm-sid", {}).get("empty_after_refusal", 0) == 0


@pytest.mark.parametrize("breaker_open", [False, True])
def test_three_empty_refused_calls_then_the_hard_stop(home, monkeypatch, breaker_open):
    from plugins.web import keyless_mcp
    _rig(monkeypatch, {"exa": _Ok("exa", refuse=True)}, {"EXA_API_KEY": "k"}, {"backend": "exa"})
    if breaker_open:
        monkeypatch.setattr("tools.web_backend_breaker.open_until", lambda name: 9e12)
    monkeypatch.setenv("HERMES_SESSION_ID", "storm-sid")
    spend_day()
    with patch.object(keyless_mcp, "search_with_failover", return_value=RING_FAIL) as ring:
        outs = [json.loads(web_tools.web_search_tool(f"company {i}", limit=2)) for i in range(4)]
        assert ring.call_count == b.STOP_AFTER == 3  # call 4 ran no hop, keyless rescue included
    for o in outs[:3]:
        assert o["success"] is False and "web_search refused 'exa'" in o["error"]
    assert "STOP: do not call web_search again today" in outs[3]["error"] and "00:00 UTC" in outs[3]["error"]
    assert b.stopped(who("other-caller")) is None


def test_one_call_with_three_refused_paid_hops_counts_once(home, monkeypatch):
    from plugins.web import keyless_mcp
    providers = {n: _Ok(n, refuse=True) for n in ("exa", "tavily", "parallel")}
    env = {"EXA_API_KEY": "k", "TAVILY_API_KEY": "k", "PARALLEL_API_KEY": "k"}
    _rig(monkeypatch, providers, env, {"backend": "exa", "search_fallbacks": ["tavily", "parallel"]})
    monkeypatch.setattr("plugins.web.keyless_mcp.use_keyless", lambda name, key: False)
    monkeypatch.setenv("HERMES_SESSION_ID", "storm-sid")
    spend_day()
    refusals = []
    real = b.budget_exceeded
    monkeypatch.setattr(b, "budget_exceeded", lambda p, w: refusals.append(p) or real(p, w))
    with patch.object(keyless_mcp, "search_with_failover", return_value=RING_FAIL):
        out = json.loads(web_tools.web_search_tool("acme", limit=2))
    assert out["success"] is False
    assert refusals == ["exa", "tavily", "parallel"]
    assert ledger()["callers"]["storm-sid"]["empty_after_refusal"] == 1
    assert b.stopped(who("storm-sid")) is None


# ── paid paths only ──────────────────────────────────────────────────────────

def test_managed_firecrawl_counts_and_is_refused_past_the_budget(home, monkeypatch):
    from tools import web_tools_rescue
    fc = _Ok("firecrawl")
    monkeypatch.setattr("agent.web_search_registry.get_provider", lambda name: fc)
    monkeypatch.setattr("agent.web_search_provider.get_provider_env", lambda name: "")
    monkeypatch.setattr(web_tools, "_managed_web_search", lambda: True)
    monkeypatch.setattr(web_tools, "_is_tool_gateway_ready", lambda: True)
    perplexity = type("P", (), {"name": "perplexity"})()
    assert web_tools_rescue._managed_search_fallback(perplexity, "boom", "q", 5)["success"]
    assert ledger()["counts"] == {"firecrawl": 1}
    spend_day(9)
    assert web_tools_rescue._managed_search_fallback(perplexity, "boom", "q", 5) is None
    assert fc.calls == 1


def test_free_exa_still_answers_at_a_spent_paid_budget(home, monkeypatch):
    exa = _Ok("exa")
    _rig(monkeypatch, {"exa": exa}, {}, {"backend": "exa"})  # no EXA_API_KEY: the free tier
    spend_day()
    out = json.loads(web_tools.web_search_tool("acme", limit=2))
    assert out["success"] is True and exa.calls == 1
    assert sum(ledger()["counts"].values()) == 10  # not counted


# ── UTC-day rollover ─────────────────────────────────────────────────────────

def test_rollover_across_utc_midnight(home, monkeypatch):
    monkeypatch.setattr(b, "_today", lambda: "2026-12-21")
    spend_day()
    for _ in range(b.STOP_AFTER):
        assert b.budget_exceeded("exa", who("late"))
        b.record_empty_after_refusal(who("late"))
    assert b.stopped(who("late"))
    monkeypatch.setattr(b, "_today", lambda: "2026-12-22")  # 23:59:59 -> 00:00:00 UTC
    assert b.stopped(who("late")) is None
    assert b.budget_exceeded("exa", who("late")) is None
    assert b.record_call("exa", who("late")) == 1
    assert ledger()["day"] == "2026-12-22" and list(ledger()["callers"]) == ["late"]
