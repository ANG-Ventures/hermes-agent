"""web_search budget per caller (t_be4fe022): name the caller, cap one caller's share, stop the
retry storm at the tool, page at 80% and at exhaustion, bill search-engine result pages."""
from __future__ import annotations

import json
import logging
import time
from unittest.mock import patch

import pytest

import tools.web_search_budget as b
import tools.web_tools as web_tools

_REAL_DISPATCH = b._dispatch_pager


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(b, "_budget", lambda: 10)
    monkeypatch.setattr(b, "_caller_share", lambda: 0.4)  # 4 of 10 per caller
    monkeypatch.setattr(b, "_refusal_stop", lambda: 5)
    pages = []
    monkeypatch.setattr(b, "_dispatch_pager", lambda args, release=None: pages.append(args))
    monkeypatch.setattr(b, "_pager_script", lambda: tmp_path / "episode_pager.py")
    monkeypatch.setattr(b, "_title", lambda sid: f"title of {sid}")
    b.pages = pages
    return b


def who(session, tree=None, card=""):
    return b.Caller(session=session, tree=tree or session, card=card)


# ── 1. every counted search and every refusal names the caller ────────────────

def test_caller_resolves_session_tree_and_card_inside_a_delegated_child(home, monkeypatch):
    from agent.delegation_context import delegated_child_context
    monkeypatch.setenv("HERMES_SESSION_ID", "root-sid")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_card1234")
    top = b.caller()
    assert (top.session, top.tree, top.card) == ("root-sid", "root-sid", "t_card1234")
    with delegated_child_context("child-sid"):
        c = b.caller()
        assert (c.session, c.tree) == ("child-sid", "root-sid")
        with delegated_child_context("grandchild-sid"):  # nested children keep the tree root
            assert (b.caller().session, b.caller().tree) == ("grandchild-sid", "root-sid")
    assert b.caller().tree == "root-sid"


def test_a_child_on_an_executor_thread_keeps_its_builders_tree(home, monkeypatch):
    """Prism 0199e1a31e4b: contextvars do not cross the executor thread a child runs on."""
    import threading
    from agent.delegation_context import delegated_child_context, register_delegation_root
    monkeypatch.setenv("HERMES_SESSION_ID", "root-sid")
    register_delegation_root("child-sid")  # _build_child_agent, on the parent's thread
    seen = {}

    def grandchild():
        with delegated_child_context("grandchild-sid"):
            seen["grandchild"] = b.caller().tree

    def child():
        with delegated_child_context("child-sid"):
            seen["child"] = b.caller().tree
            register_delegation_root("grandchild-sid")  # the child builds a grandchild
        t = threading.Thread(target=grandchild)
        t.start()
        t.join()

    t = threading.Thread(target=child)
    t.start()
    t.join()
    assert seen == {"child": "root-sid", "grandchild": "root-sid"}


def test_state_is_one_count_per_host_shared_by_profiles(tmp_path, monkeypatch):
    """Apollo 06:47: the Studio's default, athena and daedalus-opus homes each spent their own 300."""
    (tmp_path / "profiles" / "athena").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "athena"))
    assert b._state_path() == tmp_path / "state" / "web_search_budget.json"


def test_counted_and_refused_lines_carry_session_tree_and_card(home, caplog):
    caplog.set_level(logging.INFO, logger="tools.web_search_budget")
    w = who("s-1", tree="root-1", card="t_abcd")
    b.record_call("exa", w)
    counted = [r.getMessage() for r in caplog.records if "counted" in r.getMessage()]
    assert counted and "session=s-1 tree=root-1 card=t_abcd" in counted[0]
    for _ in range(9):
        b.record_call("exa", who("other"))
    caplog.clear()
    assert b.budget_exceeded("exa", w)
    refused = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert refused and "session=s-1 tree=root-1 card=t_abcd" in refused[0]


# ── 2. one caller cannot spend the whole day ──────────────────────────────────

def test_session_over_its_share_is_refused_and_told_the_setting(home):
    a = who("sess-a")
    for _ in range(4):
        assert b.budget_exceeded("tavily", a) is None
        b.record_call("tavily", a)
    msg = b.budget_exceeded("tavily", a)
    assert msg and "per-caller share" in msg and "4/4" in msg and "web.search_caller_share=0.4" in msg
    assert b.budget_exceeded("tavily", who("sess-b")) is None  # another caller still searches


def test_delegation_tree_shares_one_allowance(home):
    for i in range(4):
        b.record_call("exa", who(f"child-{i}", tree="root-x"))
    msg = b.budget_exceeded("exa", who("child-new", tree="root-x"))
    assert msg and "delegation tree used 4/4" in msg


# ── 3. K refusals in a row -> one terminal error, no keyless rescue ───────────

class _ExaBoom:
    name = "exa"
    display_name = "Exa"

    def supports_search(self):
        return True

    def is_available(self):
        return True

    def search(self, query, limit=5):
        raise AssertionError("budget-refused provider must not be called")


def test_refusal_storm_stops_at_the_tool_without_rescue(home, monkeypatch):
    from plugins.web import keyless_mcp
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: {"backend": "exa"})
    monkeypatch.setattr(web_tools, "_ensure_web_plugins_loaded", lambda: None)
    monkeypatch.setattr("agent.web_search_registry.get_provider", lambda name: _ExaBoom())
    monkeypatch.setattr("agent.web_search_provider.get_provider_env",
                        lambda name: "exa-key" if name == "EXA_API_KEY" else "")
    monkeypatch.setattr("agent.web_search_registry._keyless_tier_enabled", lambda: True)
    monkeypatch.setenv("HERMES_SESSION_ID", "storm-sid")
    for _ in range(10):
        b.record_call("exa", who("someone-else"))  # the day is spent
    ring_ok = {"success": True, "data": {"web": [{"url": "https://ring.example"}]}}
    with patch.object(keyless_mcp, "search_with_failover", return_value=ring_ok) as ring:
        outs = [json.loads(web_tools.web_search_tool(f"company {i}", limit=2)) for i in range(8)]
    assert [o["success"] for o in outs[:5]] == [True] * 5  # rescued while under the stop
    assert ring.call_count == 5  # calls 6..8 never reached the keyless rescue
    for o in outs[5:]:
        assert o["success"] is False
        assert "stop searching and report what was not searched" in o["error"]
        assert "web.search_refusal_stop=5" in o["error"] and "00:00 UTC" in o["error"]
    assert b.stopped(who("other-caller")) is None  # only the storming caller is stopped


def test_a_counted_search_resets_the_streak(home):
    w = who("s")
    for _ in range(4):
        with b.call_scope(w) as call:
            call["refused"] = True
    b.record_call("exa", w)
    with b.call_scope(w) as call:
        call["refused"] = True
    assert b.stopped(w) is None
    assert json.loads(b._state_path().read_text(encoding="utf-8-sig"))["callers"]["s"]["streak"] == 1


def test_an_answered_call_resets_a_stale_streak(home):
    """Prism 979c45ddfe89: refusals separated by a vendor answer are not "in a row"."""
    w = who("s")
    for _ in range(4):
        with b.call_scope(w) as call:
            call["refused"] = True
    with b.call_scope(w) as call:  # answered by the free tier: nothing counted, nothing refused
        call["success"] = True
    with b.call_scope(w) as call:
        call["refused"] = True
    assert json.loads(b._state_path().read_text(encoding="utf-8-sig"))["callers"]["s"]["streak"] == 1


def test_a_refused_call_served_by_a_keyed_fallback_does_not_extend_the_streak(home):
    w = who("s")
    for _ in range(6):
        with b.call_scope(w) as call:
            call["refused"], call["success"] = True, True  # a free keyed fallback answered
    assert b.stopped(w) is None


def _search_rig(monkeypatch, primary, providers, env):
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: {"backend": primary})
    monkeypatch.setattr(web_tools, "_ensure_web_plugins_loaded", lambda: None)
    monkeypatch.setattr("agent.web_search_registry.get_provider", lambda name: providers.get(name))
    monkeypatch.setattr("agent.web_search_provider.get_provider_env", lambda name: env.get(name, ""))
    monkeypatch.setattr("agent.web_search_registry._keyless_tier_enabled", lambda: True)


class _Ok:
    def __init__(self, name):
        self.name = self.display_name = name
        self.calls = 0

    def supports_search(self):
        return True

    def is_available(self):
        return True

    def search(self, query, limit=5):
        self.calls += 1
        return {"success": True, "data": {"web": [{"url": f"https://{self.name}.example"}]}}


def test_free_tier_exa_is_not_refused_by_a_spent_budget(home, monkeypatch):
    """Prism 44b66ea4339d / c1cb4034033c: keyless Exa bills nothing, so no budget or share applies."""
    exa = _Ok("exa")
    _search_rig(monkeypatch, "exa", {"exa": exa}, {})  # no EXA_API_KEY: the free tier
    for _ in range(10):
        b.record_call("tavily", who("someone-else"))  # the day is spent
    out = json.loads(web_tools.web_search_tool("acme", limit=2))
    assert out["success"] is True and exa.calls == 1
    assert sum(json.loads(b._state_path().read_text(encoding="utf-8-sig"))["counts"].values()) == 10  # not counted


def test_free_tier_tavily_is_not_refused_by_a_spent_budget(home, monkeypatch):
    """Prism c1cb4034033c: ``web.provider_tier.tavily: free`` sends Tavily's keyless request, even with a key."""
    tavily = _Ok("tavily")
    _search_rig(monkeypatch, "tavily", {"tavily": tavily}, {"TAVILY_API_KEY": "k"})
    monkeypatch.setattr("plugins.web.keyless_mcp.provider_tier",
                        lambda name: "free" if name == "tavily" else "auto")
    for _ in range(10):
        b.record_call("exa", who("someone-else"))  # the day is spent
    out = json.loads(web_tools.web_search_tool("acme", limit=2))
    assert out["success"] is True and tavily.calls == 1
    assert sum(json.loads(b._state_path().read_text(encoding="utf-8-sig"))["counts"].values()) == 10  # not counted


def test_paid_tier_tavily_is_still_refused_by_a_spent_budget(home, monkeypatch):
    tavily = _Ok("tavily")
    _search_rig(monkeypatch, "tavily", {"tavily": tavily}, {"TAVILY_API_KEY": "k"})
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: {"backend": "tavily", "keyless_rescue": False})
    for _ in range(10):
        b.record_call("exa", who("someone-else"))
    web_tools.web_search_tool("acme", limit=2)
    assert tavily.calls == 0


def test_answers_from_a_keyed_fallback_never_stop_the_caller(home, monkeypatch):
    """Prism 2a9478dd27e2: a free keyed fallback answering past the budget is not a rescue."""
    searx = _Ok("searxng")
    _search_rig(monkeypatch, "tavily", {"tavily": _ExaBoom(), "searxng": searx},
                {"TAVILY_API_KEY": "k", "SEARXNG_URL": "http://searx"})
    monkeypatch.setattr(web_tools, "_load_web_config",
                        lambda: {"backend": "tavily", "search_fallbacks": ["searxng"]})
    monkeypatch.setenv("HERMES_SESSION_ID", "keyed-sid")
    for _ in range(10):
        b.record_call("tavily", who("someone-else"))  # the day is spent
    outs = [json.loads(web_tools.web_search_tool(f"q{i}", limit=2)) for i in range(8)]
    assert all(o["success"] for o in outs) and searx.calls == 8


def test_managed_firecrawl_fallback_is_billed_and_refused_past_the_budget(home, monkeypatch):
    """Prism f90bb7c0cc05: the managed Firecrawl fallback is a paid search too."""
    from tools import web_tools_rescue
    fc = _Ok("firecrawl")
    monkeypatch.setattr("agent.web_search_registry.get_provider", lambda name: fc)
    monkeypatch.setattr("agent.web_search_provider.get_provider_env", lambda name: "")
    monkeypatch.setattr(web_tools, "_managed_web_search", lambda: True)
    perplexity = type("P", (), {"name": "perplexity"})()
    assert web_tools_rescue._managed_search_fallback(perplexity, "boom", "q", 5)["success"]
    assert json.loads(b._state_path().read_text(encoding="utf-8-sig"))["counts"] == {"firecrawl": 1}
    for _ in range(9):
        b.record_call("exa", who("other"))
    assert web_tools_rescue._managed_search_fallback(perplexity, "boom", "q", 5) is None
    assert fc.calls == 1


def test_a_page_is_retried_when_the_pager_script_is_missing(home, monkeypatch):
    """Prism e0131a3c9cc1: a page that could not be sent is not marked sent."""
    monkeypatch.setattr(b, "_pager_script", lambda: None)
    for _ in range(8):
        b.record_call("exa", who("s"))
    assert b.pages == [] and json.loads(b._state_path().read_text(encoding="utf-8-sig"))["paged"] == []
    monkeypatch.setattr(b, "_pager_script", lambda: b.Path("/x/episode_pager.py"))
    b.record_call("exa", who("s"))
    assert len(b.pages) == 1


# ── 4. one page at 80%, one at exhaustion, one episode per UTC day ─────────────

def test_pages_at_80_percent_and_exhaustion_once_each(home):
    for i in range(7):
        b.record_call("exa", who(f"s{i % 3}", tree="big" if i < 5 else f"s{i}"))
    assert b.pages == []
    b.record_call("exa", who("s0", tree="big"))  # 8/10
    assert len(b.pages) == 1
    page80 = b.pages[0]
    day = time.strftime("%Y-%m-%d", time.gmtime())
    assert page80[:5] == ["page", "--producer", "web-search-budget", "--key", day]
    text = page80[page80.index("--text") + 1]
    assert "80%" in text and "8/10" in text
    assert '1. `big` "title of big"' in text and text.count("\n2. ") == 1 and "\n3. " in text
    b.record_call("exa", who("x"))  # 9/10: no page
    assert len(b.pages) == 1
    b.record_call("exa", who("x"))  # 10/10: exhausted
    assert len(b.pages) == 2
    page100 = b.pages[1]
    assert page100[4] == day  # same episode key
    assert "spent" in page100[page100.index("--text") + 1] and "--remind-h" in page100
    for _ in range(3):
        assert b.budget_exceeded("exa", who("x"))
    assert len(b.pages) == 2


def test_new_utc_day_clears_yesterdays_episode(home, monkeypatch):
    for _ in range(8):
        b.record_call("exa", who("s"))
    assert len(b.pages) == 1
    monkeypatch.setattr(b, "_today", lambda: "2099-01-02")
    b.record_call("exa", who("s"))
    clear = b.pages[-1]
    assert clear[:5] == ["clear", "--producer", "web-search-budget", "--key", time.strftime("%Y-%m-%d", time.gmtime())]


def test_pager_runs_the_episode_pager_script(home, tmp_path, monkeypatch):
    out = tmp_path / "argv.json"
    script = tmp_path / "episode_pager.py"
    script.write_text(f"import json, sys\nopen({str(out)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\nprint('paged')\n")
    monkeypatch.setattr(b, "_pager_script", lambda: script)
    _REAL_DISPATCH(["page", "--producer", "web-search-budget", "--key", "2026-12-21", "--text", "x"])
    for _ in range(100):
        if out.exists():
            break
        time.sleep(0.05)
    assert json.loads(out.read_text(encoding="utf-8-sig"))[:5] == ["page", "--producer", "web-search-budget", "--key", "2026-12-21"]


def _paged_levels():
    return json.loads(b._state_path().read_text(encoding="utf-8-sig"))["paged"]


def test_a_failed_pager_run_releases_the_page_for_a_retry(home, tmp_path, monkeypatch):
    """Prism f8de1182e528: a pager that exits nonzero must not leave the level marked paged."""
    script = tmp_path / "episode_pager.py"
    script.write_text("import sys\nsys.exit(1)\n")
    monkeypatch.setattr(b, "_pager_script", lambda: script)
    monkeypatch.setattr(b, "_dispatch_pager", _REAL_DISPATCH)
    for _ in range(10):
        b.record_call("exa", who(f"s{_ % 4}"))  # 10/10: 80 and 100 both claimed, both sends fail
    for _ in range(200):
        if _paged_levels() == []:
            break
        time.sleep(0.05)
    assert _paged_levels() == []
    out = tmp_path / "argv.json"
    script.write_text(f"import json, sys\nopen({str(out)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n")
    assert b.budget_exceeded("exa", who("late"))  # the next refusal retries the exhaustion page
    for _ in range(200):
        if out.exists():
            break
        time.sleep(0.05)
    sent = json.loads(out.read_text(encoding="utf-8-sig"))
    assert "spent" in sent[sent.index("--text") + 1]
    time.sleep(0.2)
    assert "100" in _paged_levels()


def test_an_open_breaker_still_counts_the_refusal_toward_the_stop(home, monkeypatch):
    """Prism c1cb4034033c (r3): an open breaker must not hide a spent budget from the refusal streak."""
    from plugins.web import keyless_mcp
    from tools import web_backend_breaker
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: {"backend": "exa"})
    monkeypatch.setattr(web_tools, "_ensure_web_plugins_loaded", lambda: None)
    monkeypatch.setattr("agent.web_search_registry.get_provider", lambda name: _ExaBoom())
    monkeypatch.setattr("agent.web_search_provider.get_provider_env",
                        lambda name: "exa-key" if name == "EXA_API_KEY" else "")
    monkeypatch.setattr("agent.web_search_registry._keyless_tier_enabled", lambda: True)
    monkeypatch.setattr(web_backend_breaker, "open_until", lambda name: time.time() + 3600)
    monkeypatch.setenv("HERMES_SESSION_ID", "breaker-sid")
    for _ in range(10):
        b.record_call("exa", who("someone-else"))  # the day is spent
    ring_ok = {"success": True, "data": {"web": [{"url": "https://ring.example"}]}}
    with patch.object(keyless_mcp, "search_with_failover", return_value=ring_ok) as ring:
        outs = [json.loads(web_tools.web_search_tool(f"company {i}", limit=2)) for i in range(8)]
    assert ring.call_count == 5
    assert all("stop searching" in o["error"] for o in outs[5:])


# ── 5. web_extract of a search-engine results page bills the same budget ──────

@pytest.mark.parametrize("url,serp", [
    ("https://www.google.com/search?q=acme+inc", True),
    ("https://www.google.co.uk/search?q=x", True),
    ("https://www.bing.com/search?q=x", True),
    ("https://duckduckgo.com/?q=x", True),
    ("https://html.duckduckgo.com/html/?q=x", True),
    ("https://lite.duckduckgo.com/lite/?q=x", True),
    ("https://search.brave.com/search?q=x", True),
    ("google.com/search?q=acme", True),  # Prism a53ed446b4c2: schemeless, and bing's other verticals
    ("www.bing.com/news/search?q=x", True),
    ("google.com/search?q=https://example.com", True),  # Prism c0ed3e5ea9b4: a URL in the query
    ("HTTPS://www.google.com/search?q=x", True),
    ("https://www.bing.com/images/search?q=x", True),
    ("https://www.google.com/?q=x", True),
    ("https://www.google.com/maps/place/x", False),
    ("https://example.com/search?q=x", False),
    ("https://duckduckgo.com/about", False),
    ("https://brave.com/search/", False),
])
def test_serp_url_detection(url, serp):
    assert b.is_serp_url(url) is serp


def test_serp_extract_is_counted_and_refused_past_the_budget(home):
    refused = {}
    urls, idx = web_tools._bill_serp_extracts(
        ["https://www.google.com/search?q=a", "https://example.com/a"], [0, 1], refused)
    assert urls == ["https://www.google.com/search?q=a", "https://example.com/a"] and not refused
    assert json.loads(b._state_path().read_text(encoding="utf-8-sig"))["counts"] == {"serp_extract": 1}
    for _ in range(9):
        b.record_call("exa", who("other"))
    urls, idx = web_tools._bill_serp_extracts(
        ["https://www.bing.com/search?q=a", "https://example.com/b"], [0, 1], refused)
    assert urls == ["https://example.com/b"] and idx == [1]
    assert "daily budget reached" in refused[0]["error"]


@pytest.mark.asyncio
async def test_web_extract_never_fetches_a_refused_serp(home, monkeypatch):
    for _ in range(10):
        b.record_call("exa", who("other"))

    async def _allow(url, **kw):
        return True

    monkeypatch.setattr(web_tools, "async_is_safe_url", _allow)
    monkeypatch.setattr(web_tools, "_resolve_extract_provider",
                        lambda backend: (_ for _ in ()).throw(AssertionError("no fetch")))
    raw = await web_tools.web_extract_tool(["https://www.google.com/search?q=acme"])
    assert "daily budget reached" in raw
