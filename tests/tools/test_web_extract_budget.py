"""Paid web_extract daily URL budget (t_89784cea): one ledger and one cap per host (the root
config), a per-tree share, counted and refused in one locked step. Paging is a home cron's job."""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def xb(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    import tools.web_extract_budget as b
    import tools.web_search_budget as s
    monkeypatch.setattr(b, "_budget", lambda: 10)
    monkeypatch.setattr(b, "CALLER_SHARE", 0)  # share tested on its own below
    monkeypatch.setattr(b, "billed", lambda name: name in b.PAID_PROVIDERS)
    monkeypatch.setattr(s, "caller", lambda: s.Caller(tree="tree-1", delegation="", card=""))
    monkeypatch.setattr("tools.web_backend_breaker.open_until", lambda name: None)
    monkeypatch.setattr("tools.website_policy.check_website_access", lambda url: None)
    return b


def _as(monkeypatch, tree):
    import tools.web_search_budget as s
    monkeypatch.setattr(s, "caller", lambda: s.Caller(tree=tree, delegation="", card=""))


def _ledger_path(home):
    return Path(home) / "state" / "web_extract_budget.json"


def _state(xb):
    from tools.web_search_budget import _state_path
    return json.loads(_state_path(name=xb.LEDGER).read_text())


def _provider(name="firecrawl"):
    p = MagicMock()
    p.name = name
    p.extract = MagicMock(side_effect=lambda urls, format=None: [
        {"url": u, "title": "", "content": f"via {name}", "raw_content": "x", "error": None} for u in urls])
    return p


def _extract(provider, urls):
    from tools.web_tools_extract import _breaker_extract
    return asyncio.run(_breaker_extract(provider, urls, None, 0))


def test_extract_counts_each_url_against_the_budget(xb):
    _extract(_provider(), ["https://a.example/1", "https://a.example/2", "https://a.example/3"])
    assert _state(xb)["counts"] == {"firecrawl": 3}
    assert _state(xb)["callers"]["tree-1"]["count"] == 3


def test_extract_over_the_budget_is_refused_without_calling_the_vendor(xb):
    assert xb.admit("firecrawl", 10) is None
    provider = _provider()
    results = _extract(provider, ["https://a.example/1"])
    provider.extract.assert_not_called()
    err = results[0]["error"]
    assert err and "paid extract budget is spent (10/10" in err and "resets 00:00 UTC" in err


def test_a_batch_that_would_cross_the_cap_is_refused_and_not_counted(xb):
    assert xb.admit("firecrawl", 8) is None
    assert xb.admit("firecrawl", 3)
    assert _state(xb)["counts"] == {"firecrawl": 8}
    assert _state(xb)["callers"]["tree-1"] == {"count": 8, "empty_after_refusal": 0, "delegation": "", "card": ""}
    assert xb.admit("firecrawl", 2) is None


def test_free_providers_are_never_counted_or_refused(xb, tmp_path):
    for _ in range(20):
        assert xb.admit("searxng", 5) is None
    assert not _ledger_path(tmp_path).exists()


def test_zero_budget_disables_the_guard(xb, monkeypatch, tmp_path):
    monkeypatch.setattr(xb, "_budget", lambda: 0)
    for _ in range(50):
        assert xb.admit("firecrawl", 1) is None
    assert not _ledger_path(tmp_path).exists()


def test_the_tool_does_not_page(xb, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    xb.admit("firecrawl", 10)
    assert xb.admit("firecrawl", 1)
    assert calls == []
    assert set(_state(xb)) == {"day", "counts", "callers"}


def test_new_utc_day_resets_the_count(xb, monkeypatch):
    xb.admit("firecrawl", 10)
    monkeypatch.setattr("tools.web_search_budget._today", lambda: "2099-01-01")
    assert xb.admit("firecrawl", 1) is None
    assert _state(xb)["counts"] == {"firecrawl": 1}


def test_counted_line_names_the_tree_delegation_and_card(xb, monkeypatch, caplog):
    import tools.web_search_budget as s
    monkeypatch.setattr(s, "caller", lambda: s.Caller(tree="root-1", delegation="child-1", card="t_abcd"))
    caplog.set_level(logging.INFO, logger="tools.web_extract_budget")
    xb.admit("firecrawl", 2)
    assert _state(xb)["callers"]["root-1"] == {"count": 2, "empty_after_refusal": 0, "delegation": "child-1", "card": "t_abcd"}
    assert any("tree=root-1 delegation=child-1 card=t_abcd" in r.getMessage() for r in caplog.records)


# --- one caller tree cannot spend the day ---------------------------------------------------------

def test_one_tree_over_its_share_is_refused_and_others_still_served(xb, monkeypatch):
    monkeypatch.setattr(xb, "CALLER_SHARE", 0.5)  # 5 of 10
    _as(monkeypatch, "runaway")
    assert xb.admit("firecrawl", 5) is None
    refusal = xb.admit("firecrawl", 1)
    assert refusal and "used its share (5/5" in refusal and "CALLER_SHARE=0.5" in refusal
    _as(monkeypatch, "someone-else")
    assert xb.admit("firecrawl", 4) is None
    callers = _state(xb)["callers"]
    assert (callers["runaway"]["count"], callers["someone-else"]["count"]) == (5, 4)


def test_children_of_one_tree_share_one_allowance(tmp_path, monkeypatch):
    """Prism 66d614edf851: a delegated child is charged to its tree root, not a fresh caller."""
    from agent.delegation_context import delegated_child_context
    import tools.web_extract_budget as b
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "root-sid")
    monkeypatch.setattr(b, "_budget", lambda: 10)
    monkeypatch.setattr(b, "CALLER_SHARE", 0.5)
    monkeypatch.setattr(b, "billed", lambda name: True)
    for child in ("c1", "c2"):
        with delegated_child_context(child):
            assert b.admit("firecrawl", 2) is None
    with delegated_child_context("c3"):
        assert b.admit("firecrawl", 2)  # 4 + 2 > 5
    assert _state(b)["callers"]["root-sid"]["count"] == 4


def test_share_is_a_named_constant_below_the_whole_day():
    import tools.web_extract_budget as b
    assert 0 < b.CALLER_SHARE < 1
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["web"]["extract_daily_budget"] == b.DEFAULT_DAILY_BUDGET
    assert "extract_caller_share" not in DEFAULT_CONFIG["web"]


# --- one ledger and one cap per host ---------------------------------------------------------------

def test_profiles_on_one_host_share_the_root_ledger(tmp_path, monkeypatch):
    import tools.web_search_budget as s
    import tools.web_extract_budget as b
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    assert s._state_path(name=b.LEDGER) == tmp_path / "state" / "web_extract_budget.json"


def test_a_profile_config_value_does_not_change_the_enforced_cap(tmp_path, monkeypatch):
    """Prism 9e1918f3a25a: the cap comes from the root config.yaml only."""
    import tools.web_search_budget as s
    import tools.web_extract_budget as b
    (tmp_path / "profiles" / "athena").mkdir(parents=True)
    (tmp_path / "config.yaml").write_text("web:\n  extract_daily_budget: 2\n")
    (tmp_path / "profiles" / "athena" / "config.yaml").write_text("web:\n  extract_daily_budget: 100\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    monkeypatch.setattr(b, "billed", lambda name: True)
    monkeypatch.setattr(b, "CALLER_SHARE", 0)
    monkeypatch.setattr(s, "caller", lambda: s.Caller(tree="t", delegation="", card=""))
    assert b._budget() == 2
    assert b.admit("firecrawl", 2) is None
    msg = b.admit("firecrawl", 1)
    assert msg and "2/2" in msg


_WORKER = textwrap.dedent("""
    import sys
    sys.path.insert(0, {repo!r})
    import tools.web_extract_budget as b
    import tools.web_search_budget as s
    b._budget = lambda: {cap}
    b.CALLER_SHARE = 0
    b.billed = lambda name: True
    s.caller = lambda: s.Caller(tree="p", delegation="", card="")
    ok = sum(1 for _ in range({n}) if b.admit("firecrawl", 1) is None)
    print(ok)
""")


def _run_two_processes(tmp_path, cap, n):
    env = {"HERMES_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO)}
    code = _WORKER.format(repo=str(REPO), cap=cap, n=n)
    procs = [subprocess.Popen([sys.executable, "-c", code], env=env, cwd=str(REPO),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    outs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1][-2000:] for o in outs]
    return [int(o[0].strip().splitlines()[-1]) for o in outs]


def test_two_processes_lose_no_counts(tmp_path):
    admitted = _run_two_processes(tmp_path, cap=100000, n=150)
    assert admitted == [150, 150]
    assert json.loads(_ledger_path(tmp_path).read_text())["counts"]["firecrawl"] == 300


def test_two_processes_cannot_admit_past_the_cap(tmp_path):
    admitted = _run_two_processes(tmp_path, cap=120, n=100)
    assert sum(admitted) == 120
    assert json.loads(_ledger_path(tmp_path).read_text())["counts"]["firecrawl"] == 120


# --- only billed routes are counted (Prism cac640c4083a) -----------------------------------------

def test_free_tier_route_of_a_paid_vendor_is_not_billed(monkeypatch):
    import tools.web_extract_budget as b
    monkeypatch.setattr("plugins.web.keyless_mcp.provider_tier", lambda name: "free")
    assert b.billed("exa") is False and b.billed("tavily") is False and b.billed("keenable") is False
    monkeypatch.setattr("plugins.web.keyless_mcp.provider_tier", lambda name: "paid")
    assert b.billed("exa") is True and b.billed("tavily") is True
    assert b.billed("searxng") is False


def test_keyed_keenable_is_billed(monkeypatch):
    """Prism d4bcd4468504: keenable is not in PAID_PROVIDERS, but its keyed route is paid."""
    import tools.web_extract_budget as b
    monkeypatch.setattr("plugins.web.keyless_mcp.provider_tier", lambda name: "paid")
    assert b.billed("keenable") is True


def test_free_tier_extract_is_served_past_a_spent_budget(xb, monkeypatch):
    import tools.web_extract_budget as b
    monkeypatch.setattr(b, "billed", lambda name: False)  # e.g. web.provider_tier.exa: free
    xb_admit = xb.admit
    assert xb_admit("exa", 1) is None
    provider = _provider("exa")
    results = _extract(provider, ["https://a.example/1"])
    provider.extract.assert_called_once()
    assert results[0]["error"] is None


# --- what happens after a refusal (review finding 5, Prism 252e038b529f) -------------------------

def _dispatch(provider, urls):
    from tools.web_tools_extract import _dispatch_extract
    return asyncio.run(_dispatch_extract(provider, urls, None))


def test_a_refused_paid_batch_is_served_by_a_free_keyed_fallback(xb, monkeypatch):
    xb.admit("firecrawl", 10)
    primary, fallback = _provider("firecrawl"), _provider("searxng")
    monkeypatch.setattr("tools.web_tools._keyed_fallbacks", lambda cap, primary: iter([fallback]))
    monkeypatch.setattr("tools.web_tools._rescue_eligible", lambda p: False)
    results = _dispatch(primary, ["https://a.example/1"])
    primary.extract.assert_not_called()
    assert results[0]["error"] is None and results[0]["content"] == "via searxng"
    assert results[0]["metadata"]["fallback_from"] == "firecrawl"


def test_a_refused_paid_batch_is_served_by_keyless_rescue(xb, monkeypatch):
    xb.admit("firecrawl", 10)
    primary = _provider("firecrawl")
    monkeypatch.setattr("tools.web_tools._keyed_fallbacks", lambda cap, primary: iter(()))
    monkeypatch.setattr("tools.web_tools_rescue._keyless_rescue_enabled", lambda: True)
    monkeypatch.setattr("tools.web_tools_rescue._ring_vendor_keyless", lambda name: False)
    ring_calls = []

    def ring(name, urls):
        ring_calls.append(list(urls))
        return [{"url": u, "title": "", "content": "via ring", "error": None} for u in urls]
    monkeypatch.setattr("plugins.web.keyless_mcp.extract_with_failover", ring)
    results = _dispatch(primary, ["https://a.example/1"])
    primary.extract.assert_not_called()
    assert ring_calls == [["https://a.example/1"]]
    assert results[0]["content"] == "via ring" and results[0]["metadata"]["rescued_from"] == "firecrawl"


def test_a_policy_blocked_url_in_a_refused_batch_never_reaches_rescue(xb, monkeypatch):
    xb.admit("firecrawl", 10)
    blocked = {"host": "blocked.example", "rule": "blocked.example", "source": "config",
               "message": "Blocked by website policy: blocked.example"}
    monkeypatch.setattr("tools.website_policy.check_website_access",
                        lambda url: blocked if "blocked.example" in url else None)
    monkeypatch.setattr("tools.web_tools._keyed_fallbacks", lambda cap, primary: iter(()))
    monkeypatch.setattr("tools.web_tools_rescue._keyless_rescue_enabled", lambda: True)
    monkeypatch.setattr("tools.web_tools_rescue._ring_vendor_keyless", lambda name: False)
    ring_calls = []

    def ring(name, urls):
        ring_calls.append(list(urls))
        return [{"url": u, "title": "", "content": "via ring", "error": None} for u in urls]
    monkeypatch.setattr("plugins.web.keyless_mcp.extract_with_failover", ring)
    results = _dispatch(_provider(), ["https://blocked.example/", "https://a.example/1"])
    assert ring_calls == [["https://a.example/1"]]
    assert results[0]["blocked_by_policy"]["host"] == "blocked.example"
    assert results[1]["content"] == "via ring"


def test_every_url_sent_to_the_vendor_is_counted(xb, monkeypatch):
    """Prism 252e038b529f: the count equals what the paid vendor receives, blocked URLs included."""
    blocked = {"host": "b.example", "rule": "b.example", "source": "config", "message": "Blocked by website policy"}
    monkeypatch.setattr("tools.website_policy.check_website_access",
                        lambda url: blocked if "b.example" in url else None)
    provider = _provider()
    _extract(provider, ["https://b.example/", "https://a.example/1"])
    sent = provider.extract.call_args[0][0]
    assert _state(xb)["counts"] == {"firecrawl": len(sent)} == {"firecrawl": 2}

def _unreadable(monkeypatch, name):
    """OSError on reading one ledger file (a transient read error, not a missing file)."""
    real = Path.read_text

    def read_text(self, *a, **k):
        if self.name == name:
            raise OSError(5, "Input/output error")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)


def test_a_transient_read_error_refuses_and_keeps_the_day(xb, monkeypatch):
    """Prism b5ffed065e56: with 9 of 10 used, one OSError on read must not start a fresh day."""
    from tools.web_search_budget import _state_path
    path = _state_path(name=xb.LEDGER)
    assert xb.admit("firecrawl", 9) is None
    before = path.read_bytes()
    real = Path.read_text
    _unreadable(monkeypatch, xb.LEDGER)
    refusal = xb.admit("firecrawl", 2)
    assert refusal and "budget unreadable" in refusal
    assert path.read_bytes() == before
    monkeypatch.setattr(Path, "read_text", real)
    assert _state(xb)["counts"] == {"firecrawl": 9}


def test_a_corrupt_ledger_is_an_empty_day(xb):
    from tools.web_search_budget import _state_path
    _state_path(name=xb.LEDGER).write_text("{not json")
    assert xb.admit("firecrawl", 2) is None
    assert _state(xb)["counts"] == {"firecrawl": 2}
