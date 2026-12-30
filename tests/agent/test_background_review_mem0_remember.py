"""Background-review mem0 write path (memory.background_review_mem0_write).

The 2026-06 version of this feature was dark from merge until it was reverted: the dispatch
whitelist admitted memory_remember but the tool was never in the tools[] the review fork inherits,
so the model never saw it. These tests drive the real chain (config -> registry check_fn ->
toolset resolution -> fork tools[] -> fork whitelist -> registry dispatch -> mem0 REST) against a
temp HERMES_HOME, with only the HTTP layer faked.
"""

from __future__ import annotations

import json
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools.skill_provenance import reset_current_write_origin, set_current_write_origin


class _Resp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._raw


class _FakeMem0:
    """In-memory stand-in for the self-hosted mem0 REST API."""

    def __init__(self):
        self.rows: list[dict] = []
        self.calls: list[tuple[str, str, dict]] = []

    def urlopen(self, request, timeout=0, context=None):
        from urllib.parse import urlparse

        path = urlparse(request.full_url).path
        body = json.loads(request.data.decode()) if request.data else {}
        self.calls.append((request.get_method(), path, body))
        if path == "/memories" and request.get_method() == "POST":
            text = body["messages"][0]["content"]
            self.rows.append({"id": f"m{len(self.rows)}", "memory": text, "metadata": body.get("metadata") or {}})
            return _Resp({"results": [{"id": self.rows[-1]["id"], "memory": text}]})
        if path == "/search":
            if body.get("filters"):
                want = body["filters"]
                hits = [r for r in self.rows if all(r["metadata"].get(k) == v for k, v in want.items())]
            else:
                hits = list(self.rows)
            return _Resp({"results": hits[: int(body.get("top_k") or 10)]})
        raise AssertionError(f"unexpected mem0 call {request.get_method()} {path}")


@pytest.fixture
def mem0_home(tmp_path, monkeypatch):
    def make(knob: bool):
        (tmp_path / "config.yaml").write_text(
            "memory:\n  memory_enabled: true\n  provider: mem0\n"
            f"  background_review_mem0_write: {'true' if knob else 'false'}\n")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
        monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
        monkeypatch.setenv("MEM0_USER_ID", "ace")
        monkeypatch.delenv("MEM0_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # no embeddings: text-equality fallback
        fake = _FakeMem0()
        monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
        from tools import mem0_remember_tool as mrt
        from tools.registry import invalidate_check_fn_cache
        invalidate_check_fn_cache()
        mrt._providers.clear()
        return fake
    return make


def _parent_tools():
    from tools.schemas import get_tool_definitions
    return get_tool_definitions(enabled_toolsets=["hermes-cli"], quiet_mode=True)


def _names(tools):
    return {t["function"]["name"] for t in tools}


def _fork_from(parent_tools):
    """Build the review fork through the real cache-parity path with the parent's tools[]."""
    from agent.background_review import build_cache_parity_fork

    parent = SimpleNamespace(
        model="m", provider="openai", platform="cli", session_id="s", tools=parent_tools,
        valid_tool_names=_names(parent_tools), _cached_system_prompt="sys", session_start=object(),
        _memory_store=None, _memory_enabled=True, _user_profile_enabled=False,
        enabled_toolsets=["hermes-cli"], disabled_toolsets=None, request_overrides={},
    )

    class Fork:
        def __init__(self, **kw):
            self.tools, self.valid_tool_names, self._memory_manager, self.context_compressor = [], set(), None, None

    with patch("run_agent.AIAgent", Fork), patch(
            "agent.background_review._resolve_review_runtime",
            return_value={"model": "m", "provider": "openai", "routed": False}):
        fork, _, _ = build_cache_parity_fork(parent, max_iterations=3)
    return fork


def _dispatch(fact, supersedes=""):
    from tools.calls import handle_function_call
    token = set_current_write_origin("background_review")
    try:
        args = {"fact": fact, **({"supersedes": supersedes} if supersedes else {})}
        return json.loads(handle_function_call("memory_remember", args))
    finally:
        reset_current_write_origin(token)


def test_knob_on_tool_is_resident_in_fork_tools_whitelisted_and_writes(mem0_home):
    fake = mem0_home(knob=True)
    parent_tools = _parent_tools()
    assert "memory_remember" in _names(parent_tools)

    fork = _fork_from(parent_tools)
    assert "memory_remember" in _names(fork.tools)  # visible to the model

    from agent.background_review import _review_tool_whitelist
    whitelist, _ = _review_tool_whitelist(fork, None, review_memory=True)
    assert "memory_remember" in whitelist  # and dispatchable
    skill_only, _ = _review_tool_whitelist(fork, None, review_memory=False)
    assert "memory_remember" not in skill_only  # a skill-nudge review gets no memory writes

    out = _dispatch("Ace prefers dense utilitarian dashboards.")
    assert out["verdict"] == "stored", out
    assert fake.rows[0]["memory"] == "Ace prefers dense utilitarian dashboards."
    assert fake.rows[0]["metadata"]["write_origin"] == "background_review"


def test_knob_on_tool_resident_under_an_explicit_platform_toolsets_list(mem0_home, tmp_path):
    """A gateway resolves a SAVED ``platform_toolsets`` list (``memory``, ``skills``, ...) to
    toolset keys, not the ``hermes-<platform>`` composite. memory_remember must ride one of those
    keys, or the parent's tools[] never holds it and the review fork cannot see it (the
    2026-10-05..10-15 dark period: 2 ledger rows ever)."""
    mem0_home(knob=True)
    with (tmp_path / "config.yaml").open("a") as fh:
        fh.write("platform_toolsets:\n  discord:\n    - memory\n    - skills\n    - terminal\n")
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools
    from tools.schemas import get_tool_definitions

    enabled = sorted(_get_platform_tools(load_config(), "discord"))
    parent_tools = get_tool_definitions(enabled_toolsets=enabled, quiet_mode=True)
    assert "memory_remember" in _names(parent_tools)

    fork = _fork_from(parent_tools)
    from agent.background_review import _review_tool_whitelist
    whitelist, _ = _review_tool_whitelist(fork, None, review_memory=True)
    assert "memory_remember" in whitelist


def test_knob_off_tool_absent_everywhere(mem0_home):
    mem0_home(knob=False)
    parent_tools = _parent_tools()
    assert "memory_remember" not in _names(parent_tools)
    fork = _fork_from(parent_tools)
    from agent.background_review import _review_tool_whitelist
    whitelist, _ = _review_tool_whitelist(fork, None, review_memory=True)
    assert "memory_remember" not in whitelist


def test_ladder_dedups_supersedes_and_ledgers(mem0_home, tmp_path):
    fake = mem0_home(knob=True)
    first = _dispatch("Ace lives in Los Osos, CA.")
    exact = _dispatch("Ace lives in  Los Osos, CA.")
    assert (first["verdict"], exact["verdict"]) == ("stored", "deduped_exact")
    assert len(fake.rows) == 1

    changed = _dispatch("Ace lives in San Luis Obispo, CA.", supersedes="Ace lives in Los Osos, CA.")
    assert changed["verdict"] == "stored_supersedes"
    assert len(fake.rows) == 2  # the old row stays; nothing is overwritten
    assert fake.rows[1]["metadata"]["supersedes"] == "Ace lives in Los Osos, CA."
    assert "Supersedes" in fake.rows[1]["memory"]

    rows = [json.loads(l) for l in (tmp_path / "state" / "background-review-mem0.jsonl").read_text().splitlines()]
    assert [r["verdict"] for r in rows] == ["stored", "deduped_exact", "stored_supersedes"]
    assert all(r["fact"] and r["profile"] and r["ts"] for r in rows)


def test_similar_fact_is_deduped_without_supersedes(mem0_home, monkeypatch):
    fake = mem0_home(knob=True)
    from plugins.memory.mem0 import Mem0MemoryProvider
    monkeypatch.setattr(Mem0MemoryProvider, "_dedup_embed", lambda self, texts, timeout=15: [[1.0, 0.0]] * len(texts))
    assert _dispatch("Ace uses Alfred, not Raycast.")["verdict"] == "stored"
    out = _dispatch("Ace uses Alfred rather than Raycast.")
    assert out["verdict"] == "deduped_similar" and out["matched"] == "Ace uses Alfred, not Raycast."
    assert len(fake.rows) == 1


@pytest.mark.parametrize("cfg, score, verdict", [
    ({}, 0.92, "stored"),  # absent = 0.95: a 0.92 match is not a duplicate
    ({}, 0.96, "deduped_similar"),
    ({"dedup_cosine_threshold": 0.9}, 0.92, "deduped_similar"),
    ({"dedup_cosine_threshold": 0.9}, 0.89, "stored"),
    ({"dedup_cosine_threshold": "high"}, 0.92, "stored"),  # unusable = the default
])
def test_duplicate_threshold_comes_from_mem0_json(mem0_home, tmp_path, monkeypatch, cfg, score, verdict):
    fake = mem0_home(knob=True)
    (tmp_path / "mem0.json").write_text(json.dumps(cfg))
    from plugins.memory.mem0 import Mem0MemoryProvider
    monkeypatch.setattr(Mem0MemoryProvider, "_dedup_embed", lambda self, texts, timeout=15: [
        [1.0, 0.0]] + [[score, (1 - score**2) ** 0.5]] * (len(texts) - 1))
    fake.rows.append({"id": "old", "memory": "Ace uses Alfred, not Raycast.", "metadata": {}})
    out = _dispatch("Ace uses Alfred 5 rather than Raycast.")
    assert out["verdict"] == verdict and len(fake.rows) == (2 if verdict == "stored" else 1)
    # A named correction is stored whatever it scores.
    assert _dispatch("Ace uses Raycast now.", supersedes="Ace uses Alfred, not Raycast.")["verdict"] == "stored_supersedes"


KEEP = {"review_keep_new_specifics": True}
STORED = "The relay on ci-box listens on port 8443 since 2026-12-01."


@pytest.mark.parametrize("cfg, fact, verdict", [
    (KEEP, "The relay on ci-box listens on ports 8443 and 9443 since 2026-12-01.", "stored"),
    (KEEP, "The relay on ci-box listens on port 8443 since 2026-12-01, by relay-v2.service.", "stored"),
    (KEEP, "Since 2026-12-01 the ci-box relay listens on port 8443.", "deduped_similar"),
    (KEEP, "The ci-box relay is a well-known listener on port 8443.", "deduped_similar"),  # a hyphen is no identifier
    (KEEP, "The relay on ci-box listens on port 9443 since 2026-12-01.", "stored"),  # changed, and no supersedes: both stay
    ({}, "The relay on ci-box listens on ports 8443 and 9443 since 2026-12-01.", "deduped_similar"),
])
def test_a_near_duplicate_with_a_new_number_or_identifier(mem0_home, tmp_path, monkeypatch, cfg, fact, verdict):
    fake = mem0_home(knob=True)
    (tmp_path / "mem0.json").write_text(json.dumps(cfg))
    from plugins.memory.mem0 import Mem0MemoryProvider
    monkeypatch.setattr(Mem0MemoryProvider, "_dedup_embed", lambda self, texts, timeout=15: [[1.0, 0.0]] * len(texts))
    fake.rows.append({"id": "old", "memory": STORED, "metadata": {}})
    out = _dispatch(fact)
    assert out["verdict"] == verdict and out["matched"] == STORED
    assert len(fake.rows) == (2 if verdict == "stored" else 1)


@pytest.mark.parametrize("stored, more", [
    ("CI runners support A100.", "CI runners support A100 and H100."),
    ("The relay reads /srv/Relay-v2/config.", "The relay reads /srv/Relay-v2/config and /srv/relay-v2/config."),
    ("The meter is calibrated at 5 dB.", "The meter is calibrated at 5 dB and -5 dB."),
    # The same groups in another order are another address.
    ("The relay is at 2001:db8::1:2.", "The relay is at 2001:db8::1:2 and 2001:db8::2:1."),
    ("The relay is at [2001:db8:0:0:1:0:0:2]:443.", "The relay is at [2001:db8:0:0:1:0:0:2]:443 and [2001:db8:0:0:2:0:0:1]:443."),
    ("The plug is aa:bb:cc:dd:ee:01.", "The plug is aa:bb:cc:dd:ee:01 or aa:bb:cc:ee:dd:01."),
    ("The relay is at ab:12:34:56:78:9a:1:2.", "The relay is at ab:12:34:56:78:9a:1:2 and ab:12:34:56:78:9a:2:1."),
    ("The relay is at [2001:db8:0:0:1:2:192.0.2.10]:443.", "The relay is at [2001:db8:0:0:1:2:192.0.2.10]:443 and [2001:db8:0:0:2:1:192.0.2.10]:443."),
    ("The relay is at fe80::1%br-lan.", "The relay is at fe80::1%br-lan and fe80::1%br-guest."),
    ("The relay is at fe80::a%br-lan.", "The relay is at fe80::a%br-lan and fe80::a%br-guest."),
    ("The relay listens on [::1]:9119.", "The relay listens on [::1]:9119 and [::]:9119."),
    ("The relay reads /etc/certs/2001:db8::1.crt.", "The relay reads /etc/certs/2001:db8::1.crt and /etc/certs/2001:db8::1.pem."),
    # A path under a directory named after an address is one path.
    ("The relay reads /etc/certs/2001:db8::abcd/key.pem.", "The relay reads /etc/certs/2001:db8::abcd/key.pem and /etc/certs/2001:db8::abcd/cert.pem."),
    ("The relay reads /certs/fe80::a/key.", "The relay reads /certs/fe80::a/key and /certs/fe80::a/pem."),
])
def test_what_names_one_thing_is_compared_whole(stored, more):
    from plugins.memory.mem0.near_duplicate import is_repeat
    assert not is_repeat(more, stored, 1.0, {}, keep_new_specifics=True)
    assert is_repeat(stored, more, 1.0, {}, keep_new_specifics=True)
    assert is_repeat(f"**{stored[:-1]}**, (still).", stored, 1.0, {}, keep_new_specifics=True)


@pytest.mark.parametrize("stored, again", [
    ("The relay 2001:db8::1/64 started at 13:10:21 on ci-box:8443.", "At 13:10:21 the relay 2001:db8::1/64 started on ci-box:8443."),
    ("The std::vector note :: port 8443.", "Port 8443, the std::vector note."),
    ("The relay reads /certs/fe80::a/pem: it works.", "It works: the relay reads **/certs/fe80::a/pem**."),
])
def test_the_same_address_and_other_colons_are_no_new_specific(stored, again):
    from plugins.memory.mem0.near_duplicate import is_repeat
    assert is_repeat(again, stored, 1.0, {}, keep_new_specifics=True)


DATED_STATUS = [
    "Echo-Live call box svc-vps-1 state 2026-12-18 15:00 PT: REVISION edeab9a92 is deployed.",
    "Plutus booking-gate state as of 2026-12-24: rules 1 and 5 are merged, the rest are held.",
    "Factory Bench wave, status today: four cards are running.",
    "Migration progress on Dec 22: 3 of 8 hosts done.",
]
LASTING = [
    "Amazon shopping lane state since 2026-12-18: the checkpoint box is ticked by default.",
    "Ace's preference for state administrative work (2026-12-17): build systems, not one-offs.",
    "As of 2026-12-22 iCloud3 is held at v3.8.3 because an update forces a fresh Apple sign-in.",
    "Read gateway_state.json twice: one read on 2026-12-20 returned another gateway's sha.",
    "Ace lives in Los Osos, CA. " + "He likes it there. " * 8 + "Move status 2026-12-24: open.",
    "The gate state now lives in state/x.json",
    "Build status at marker 3 means done",
    "The status on decision 4 is settled",
]


@pytest.mark.parametrize("cfg", [{}, {"review_refuse_dated_status": False}, {"review_refuse_dated_status": "no"}])
def test_dated_status_is_stored_unless_the_knob_is_on(mem0_home, tmp_path, cfg):
    fake = mem0_home(knob=True)
    (tmp_path / "mem0.json").write_text(json.dumps(cfg))
    assert [_dispatch(f)["verdict"] for f in DATED_STATUS] == ["stored"] * 4 and len(fake.rows) == 4


def test_dated_status_is_refused_with_the_knob_on(mem0_home, tmp_path):
    fake = mem0_home(knob=True)
    (tmp_path / "mem0.json").write_text(json.dumps({"review_refuse_dated_status": True}))
    for fact in DATED_STATUS:
        out = _dispatch(fact)
        assert out["verdict"] == "refused_status" and "still true in a month" in out["error"]
    assert fake.calls == []  # refused before any request
    assert [_dispatch(f)["verdict"] for f in LASTING] == ["stored"] * len(LASTING)
    rows = [json.loads(l) for l in (tmp_path / "state" / "background-review-mem0.jsonl").read_text().splitlines()]
    assert [r["verdict"] for r in rows] == ["refused_status"] * 4 + ["stored"] * len(LASTING)


def test_refused_correction_says_the_older_fact_is_still_stored(mem0_home, tmp_path):
    fake = mem0_home(knob=True)
    (tmp_path / "mem0.json").write_text(json.dumps({"review_refuse_dated_status": True}))
    note = "The older fact named in supersedes is still stored."
    out = _dispatch(DATED_STATUS[0], supersedes="The call box runs REVISION 1.")
    assert out["verdict"] == "refused_status" and note in out["error"]
    assert note not in _dispatch(DATED_STATUS[0])["error"]
    assert fake.calls == []


def test_foreground_call_is_refused(mem0_home):
    fake = mem0_home(knob=True)
    from tools.calls import handle_function_call
    out = json.loads(handle_function_call("memory_remember", {"fact": "x is y"}))
    assert "error" in out and "memory_conclude" in out["error"]
    assert fake.rows == []


def test_review_prompt_carries_mem0_clause_only_when_resident():
    from agent.background_review import _MEMORY_REVIEW_MEM0_CLAUSE, spawn_background_review_thread

    def agent(tools):
        return SimpleNamespace(tools=tools, session_id="s")

    on = [{"function": {"name": "memory_remember"}}]
    _, prompt_on = spawn_background_review_thread(agent(on), [], review_memory=True, task_cfg={})
    _, prompt_off = spawn_background_review_thread(agent([]), [], review_memory=True, task_cfg={})
    _, prompt_skill = spawn_background_review_thread(agent(on), [], review_skills=True, task_cfg={})
    assert prompt_on.endswith(_MEMORY_REVIEW_MEM0_CLAUSE)
    assert _MEMORY_REVIEW_MEM0_CLAUSE not in prompt_off
    assert _MEMORY_REVIEW_MEM0_CLAUSE not in prompt_skill


def test_summary_surfaces_mem0_store_only():
    from agent.background_review import summarize_background_review_actions

    msgs = [
        {"role": "assistant", "tool_calls": [
            {"id": "a", "function": {"name": "memory_remember", "arguments": "{\"fact\": \"f\"}"}},
            {"id": "b", "function": {"name": "memory_remember", "arguments": "{\"fact\": \"g\"}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": json.dumps({"result": "Fact stored.", "verdict": "stored"})},
        {"role": "tool", "tool_call_id": "b", "content": json.dumps({"result": "dup", "verdict": "deduped_exact"})},
    ]
    assert summarize_background_review_actions(msgs, []) == ["Long-term memory updated"]


def test_case_differs_is_not_an_exact_duplicate(mem0_home):
    fake = mem0_home(knob=True)
    assert _dispatch("The checkout lives at /srv/Repo.")["verdict"] == "stored"
    assert _dispatch("The checkout lives at /srv/repo.", supersedes="The checkout lives at /srv/Repo.")["verdict"] == "stored_supersedes"
    assert len(fake.rows) == 2


def test_correction_back_to_an_old_value_is_recorded(mem0_home):
    fake = mem0_home(knob=True)
    _dispatch("The lane is alr.")
    _dispatch("The lane is dtlr.", supersedes="The lane is alr.")
    back = _dispatch("The lane is alr.", supersedes="The lane is dtlr.")
    assert back["verdict"] == "stored_supersedes"
    assert len(fake.rows) == 3


def test_secret_shaped_fact_is_refused_before_any_network_call(mem0_home, tmp_path):
    fake = mem0_home(knob=True)
    out = _dispatch("Ace's GitHub token is ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8")
    assert out["verdict"] == "refused_secret"
    assert fake.calls == [] and fake.rows == []
    ledger = (tmp_path / "state" / "background-review-mem0.jsonl").read_text()
    assert "ghp_" not in ledger


def test_provider_switched_away_from_mem0_refuses(mem0_home, tmp_path):
    fake = mem0_home(knob=True)
    (tmp_path / "config.yaml").write_text(
        "memory:\n  provider: holographic\n  background_review_mem0_write: true\n")
    out = _dispatch("Ace prefers tea.")
    assert "error" in out and fake.rows == []


def test_read_only_profile_is_not_offered_the_tool(mem0_home, tmp_path):
    mem0_home(True)
    assert "memory_remember" in _names(_parent_tools())
    (tmp_path / "mem0.json").write_text(json.dumps({"read_only": True}))
    from tools.registry import invalidate_check_fn_cache
    invalidate_check_fn_cache()
    assert "memory_remember" not in _names(_parent_tools())
