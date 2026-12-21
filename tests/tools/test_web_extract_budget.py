"""Paid web_extract daily URL budget + #alerts pages at 80 % / 100 % (t_89784cea)."""
from __future__ import annotations

import asyncio
import json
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
    import tools.web_extract_budget as b
    monkeypatch.setattr(b, "_budget", lambda: 10)
    monkeypatch.setattr(b, "_caller_share", lambda: 0)  # share tested on its own below
    monkeypatch.setattr(b, "billed", lambda name: name in b.PAID_PROVIDERS)
    monkeypatch.setattr("tools.web_backend_breaker.open_until", lambda name: None)
    monkeypatch.setattr("tools.website_policy.check_website_access", lambda url: None)
    pages = []
    monkeypatch.setattr(b, "_pager", lambda *args: pages.append(args))
    b.pages = pages
    return b


def _state(xb):
    return json.loads(xb._state_path().read_text())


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
    assert sum(_state(xb)["callers"].values()) == 3


def test_extract_over_the_budget_is_refused_without_calling_the_vendor(xb):
    assert xb.admit("firecrawl", 10) is None
    provider = _provider()
    results = _extract(provider, ["https://a.example/1"])
    provider.extract.assert_not_called()
    assert results[0]["error"] and "daily budget reached (10/10" in results[0]["error"]


def test_a_batch_that_would_cross_the_cap_is_refused_and_not_counted(xb):
    assert xb.admit("firecrawl", 8) is None
    assert xb.admit("firecrawl", 3)
    assert _state(xb)["counts"] == {"firecrawl": 8}
    assert xb.admit("firecrawl", 2) is None


def test_free_providers_are_never_counted_or_refused(xb):
    for _ in range(20):
        assert xb.admit("searxng", 5) is None
    assert not xb._state_path().exists() or _state(xb)["counts"] == {}


def test_zero_budget_disables_the_guard(xb, monkeypatch):
    monkeypatch.setattr(xb, "_budget", lambda: 0)
    for _ in range(50):
        assert xb.admit("firecrawl", 1) is None
    assert xb.pages == []


def test_pages_once_at_80_and_once_at_100_percent(xb):
    for _ in range(7):
        xb.admit("firecrawl", 1)
    assert xb.pages == []
    xb.admit("firecrawl", 1)  # 8/10 = 80 %
    assert [p[1] for p in xb.pages] == ["web-extract-budget:80"]
    xb.admit("firecrawl", 1)  # 9/10: no new page
    assert len(xb.pages) == 1
    xb.admit("firecrawl", 1)  # 10/10 = 100 %
    assert [p[1] for p in xb.pages] == ["web-extract-budget:80", "web-extract-budget:100"]
    assert xb.pages[-1][0] == "page" and "10/10" in xb.pages[-1][2]


def test_a_refusal_pages_100_when_the_count_never_reached_it(xb):
    xb.admit("firecrawl", 9)
    assert xb.admit("firecrawl", 5)  # 9 + 5 > 10: refused
    assert [p[1] for p in xb.pages] == ["web-extract-budget:80", "web-extract-budget:100"]
    xb.admit("firecrawl", 5)
    assert len(xb.pages) == 2


def test_new_day_clears_the_open_pages_and_resets_the_count(xb, monkeypatch):
    xb.admit("firecrawl", 10)
    monkeypatch.setattr(xb, "_today", lambda: "2099-01-01")
    assert xb.admit("firecrawl", 1) is None
    clears = [p for p in xb.pages if p[0] == "clear"]
    assert sorted(p[1] for p in clears) == ["web-extract-budget:100", "web-extract-budget:80"]
    assert _state(xb)["counts"] == {"firecrawl": 1}


def test_caller_is_recorded_from_the_session(xb, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-abc")
    xb.admit("firecrawl", 2)
    assert _state(xb)["callers"] == {"sess-abc": 2}


# --- one caller cannot spend the day (review finding 2) ------------------------------------------

def test_one_caller_over_its_share_is_refused_and_others_still_served(xb, monkeypatch):
    monkeypatch.setattr(xb, "_caller_share", lambda: 0.5)  # 5 of 10
    assert xb.admit("firecrawl", 5, caller="runaway") is None
    refusal = xb.admit("firecrawl", 1, caller="runaway")
    assert refusal and "per-caller share" in refusal and "web.extract_caller_share" in refusal
    assert xb.admit("firecrawl", 4, caller="someone-else") is None
    assert _state(xb)["callers"] == {"runaway": 5, "someone-else": 4}


def test_default_share_is_a_named_constant_below_the_whole_day():
    import tools.web_extract_budget as b
    assert 0 < b.DEFAULT_CALLER_SHARE < 1
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["web"]["extract_caller_share"] == b.DEFAULT_CALLER_SHARE
    assert DEFAULT_CONFIG["web"]["extract_daily_budget"] == b.DEFAULT_DAILY_BUDGET


# --- the count is one per host and safe across processes (review findings 1 and 3) ---------------

def test_profiles_on_one_host_share_the_root_ledger(tmp_path, monkeypatch):
    import tools.web_extract_budget as b
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    assert b._state_path() == tmp_path / "state" / "web_extract_budget.json"


_WORKER = textwrap.dedent("""
    import sys
    sys.path.insert(0, {repo!r})
    import tools.web_extract_budget as b
    b._budget = lambda: {cap}
    b._caller_share = lambda: 0
    b.billed = lambda name: True
    b._pager = lambda *a: None
    ok = sum(1 for _ in range({n}) if b.admit("firecrawl", 1, caller="p") is None)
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
    state = json.loads((tmp_path / "state" / "web_extract_budget.json").read_text())
    assert state["counts"]["firecrawl"] == 300


def test_two_processes_cannot_admit_past_the_cap(tmp_path):
    admitted = _run_two_processes(tmp_path, cap=120, n=100)
    assert sum(admitted) == 120
    state = json.loads((tmp_path / "state" / "web_extract_budget.json").read_text())
    assert state["counts"]["firecrawl"] == 120


# --- only billed routes are counted (Prism cac640c4083a) -----------------------------------------

def test_free_tier_route_of_a_paid_vendor_is_not_billed(monkeypatch):
    import tools.web_extract_budget as b
    monkeypatch.setattr("plugins.web.keyless_mcp.provider_tier", lambda name: "free")
    assert b.billed("exa") is False and b.billed("tavily") is False
    monkeypatch.setattr("plugins.web.keyless_mcp.provider_tier", lambda name: "paid")
    assert b.billed("exa") is True and b.billed("tavily") is True
    assert b.billed("searxng") is False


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


def test_policy_blocked_urls_are_not_counted(xb, monkeypatch):
    blocked = {"host": "b.example", "rule": "b.example", "source": "config", "message": "Blocked by website policy"}
    monkeypatch.setattr("tools.website_policy.check_website_access",
                        lambda url: blocked if "b.example" in url else None)
    _extract(_provider(), ["https://b.example/", "https://a.example/1"])
    assert _state(xb)["counts"] == {"firecrawl": 1}
