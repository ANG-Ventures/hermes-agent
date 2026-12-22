"""Paid web_search daily budget + Firecrawl search cost caps (2026-10-09)."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def budget_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import tools.web_search_budget as b
    monkeypatch.setattr(b, "_budget", lambda: 3)
    monkeypatch.setattr(b, "CALLER_SHARE", 0)  # the day cap alone; shares: test_web_search_budget_callers
    return b



def test_free_providers_are_never_counted_or_refused(budget_home):
    b = budget_home
    assert b.budget_exceeded("searxng", b.Caller("t", "", "")) is None
    assert b.record_call("searxng", b.Caller("t", "", "")) == 0
    assert b.budget_exceeded("searxng", b.Caller("t", "", "")) is None


def test_paid_provider_refused_once_budget_reached(budget_home):
    b = budget_home
    for _ in range(3):
        assert b.budget_exceeded("firecrawl", b.Caller("t", "", "")) is None
        b.record_call("firecrawl", b.Caller("t", "", ""))
    msg = b.budget_exceeded("firecrawl", b.Caller("t", "", ""))
    assert msg and "budget is spent (3/3 today)" in msg
    # the cap is shared across paid providers, so a fallback paid vendor is refused too
    assert b.budget_exceeded("tavily", b.Caller("t", "", ""))
    # ...but a free one still serves
    assert b.budget_exceeded("searxng", b.Caller("t", "", "")) is None


def test_budget_state_resets_on_a_new_day(budget_home, monkeypatch):
    b = budget_home
    b.record_call("exa", b.Caller("t", "", "")); b.record_call("exa", b.Caller("t", "", "")); b.record_call("exa", b.Caller("t", "", ""))
    assert b.budget_exceeded("exa", b.Caller("t", "", ""))
    monkeypatch.setattr(b, "_today", lambda: "2099-01-01")
    assert b.budget_exceeded("exa", b.Caller("t", "", "")) is None
    assert json.loads(b._state_path().read_text(encoding="utf-8-sig"))["day"] != "2099-01-01"  # not rewritten until a call


def test_zero_budget_disables_the_guard(budget_home, monkeypatch):
    b = budget_home
    monkeypatch.setattr(b, "_budget", lambda: 0)
    for _ in range(10):
        b.record_call("firecrawl", b.Caller("t", "", ""))
    assert b.budget_exceeded("firecrawl", b.Caller("t", "", "")) is None


def test_breaker_search_refuses_without_calling_the_provider(budget_home, monkeypatch):
    b = budget_home
    for _ in range(3):
        b.record_call("firecrawl", b.Caller("t", "", ""))
    from tools import web_tools
    monkeypatch.setattr("tools.web_tools_rescue._ring_vendor_keyless", lambda name: False)  # keyed: billed
    provider = MagicMock(); provider.name = "firecrawl"
    resp = web_tools._breaker_search(provider, "q", 5)
    assert resp["success"] is False and "budget is spent" in resp["error"]
    provider.search.assert_not_called()


def test_breaker_search_counts_a_paid_call(budget_home, monkeypatch):
    b = budget_home
    from tools import web_tools
    monkeypatch.setattr("tools.web_backend_breaker.open_until", lambda name: None)
    monkeypatch.setattr("agent.web_search_provider.get_provider_env", lambda name: "tvly-test")  # keyed: keyless bills nothing
    provider = MagicMock(); provider.name = "tavily"
    provider.search.return_value = {"success": True, "data": {"web": []}}
    web_tools._breaker_search(provider, "q", 5)
    assert json.loads(b._state_path().read_text(encoding="utf-8-sig"))["counts"] == {"tavily": 1}


def test_firecrawl_search_caps_limit_at_ten(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
    from plugins.web.firecrawl import provider as fcp
    client = MagicMock()
    client.search.return_value = {"data": {"web": [{"url": "https://a", "title": "A", "description": "d"}]}}
    monkeypatch.setattr(fcp, "_get_firecrawl_client", lambda *_a: client)
    monkeypatch.setattr(fcp, "_use_keyless_ring", lambda *_a: False)
    monkeypatch.setattr("tools.interrupt.is_interrupted", lambda: False)
    fcp.FirecrawlWebSearchProvider().search("q", limit=50)
    kwargs = client.search.call_args.kwargs
    assert kwargs["limit"] == fcp.FIRECRAWL_SEARCH_MAX_LIMIT == 10
    assert "scrapeOptions" not in kwargs and "scrape_options" not in kwargs


def test_a_transient_read_error_refuses_and_keeps_the_day(budget_home, monkeypatch):
    """Prism b5ffed065e56: an OSError on read (not a missing file) must not reset today's counts."""
    from pathlib import Path
    b = budget_home
    who = b.Caller("t", "", "")
    for _ in range(2):
        b.record_call("firecrawl", who)
    path = b._state_path()
    before = path.read_bytes()
    real = Path.read_text

    def read_text(self, *a, **k):
        if self.name == path.name:
            raise OSError(5, "Input/output error")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)
    msg = b.budget_exceeded("firecrawl", who)
    assert msg and "budget unreadable" in msg
    assert b.record_call("firecrawl", who) == 0   # counted nowhere
    assert b.record_empty_after_refusal(who) == 0
    assert path.read_bytes() == before
    monkeypatch.setattr(Path, "read_text", real)
    assert json.loads(path.read_text())["counts"] == {"firecrawl": 2}
