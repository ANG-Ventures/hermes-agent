"""Subagent prompt-cache tier. An explicit ``prompt_caching.cache_ttl: 1h`` holds for a summary/none
child only on a subscription lane (fork: Ace 2026-10-16, subscription lanes meter 5m and 1h writes the
same). On a per-token lane (lane-name table family ``kind: api``, e.g. claude-elr) or a provider the
table does not name, the child is clamped to 5m (#14971: 2x write, no retention to collect). Any other
route to a child 1h (``auto``) is clamped too, and the child's wire markers then carry no ``ttl``. A
disabled cache stays disabled."""
import json
from types import SimpleNamespace

import pytest

import agent.agent_runtime_helpers as arh
import agent.relay_lanes as rl
from agent.prompt_caching import apply_anthropic_cache_control
from agent.subagents.spawn import _apply_child_cache_ttl

# The shape of hermes-home plugins/model-providers/lane-names.json that the classifier reads.
_TABLE = {
    "prefix": "claude-",
    "families": {"a": {}, "b": {}, "c": {}, "d": {},
                 "e": {"kind": "api", "provider": "claude-api"}},
    "modes": {"t": {}, "h": {}, "s": {}, "a": {}},
    "hosts": {"p": {}, "l": {}},
    "faces": {"x": {"takes_n": True}, "r": {"takes_n": False}},
    "harnesses": {"f": {}, "s": {}},
    "aliases": [{"old": "claude-api-proxy", "new": "claude-apx-0"},
                {"old": "claude-credit-alias", "new": "claude-elr"}],
    "alias_templates": [{"old": "claude-bridge-f{n}", "new": "claude-bpx-{n}"}],
}


@pytest.fixture
def lane_table(tmp_path, monkeypatch):
    d = tmp_path / "plugins" / "model-providers"
    d.mkdir(parents=True)
    (d / "lane-names.json").write_text(json.dumps(_TABLE), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rl._TABLE_MEMO.clear()
    yield tmp_path
    rl._TABLE_MEMO.clear()


def _markers(messages):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            out += [b["cache_control"] for b in c if isinstance(b, dict) and "cache_control" in b]
        if "cache_control" in m:
            out.append(m["cache_control"])
    return out


@pytest.mark.parametrize("name,expected", [
    ("claude-alr", True), ("claude-apr", True), ("claude-apx-23", True), ("claude-dtlr", True),
    ("claude-btpr", True), ("claude-alrf", True), ("claude-api-proxy", True), ("claude-bridge-f3", True),
    ("claude-elr", False), ("claude-epr", False), ("claude-elx-0", False), ("claude-credit-alias", False),
    ("claude-api", False), ("anthropic", False), ("openrouter", False), ("", False), (None, False),
])
def test_lane_class_from_table(lane_table, name, expected):
    assert rl.is_subscription_lane(name) is expected


def test_no_table_means_per_token(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rl._TABLE_MEMO.clear()
    assert rl.is_subscription_lane("claude-alr") is False


@pytest.mark.parametrize("configured", [None, "5m"])
def test_child_1h_not_configured_becomes_5m_and_wire_markers_drop_ttl(lane_table, monkeypatch, configured):
    # None = ``auto`` (or unreadable config): configured_cache_ttl() reports no explicit tier.
    monkeypatch.setattr(arh, "configured_cache_ttl", lambda: configured)
    child = SimpleNamespace(_cache_ttl="1h", provider="claude-alr")
    _apply_child_cache_ttl(child)
    assert child._cache_ttl == "5m"
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok"}, {"role": "user", "content": "go"}]
    wire = apply_anthropic_cache_control([dict(m) for m in msgs], cache_ttl=child._cache_ttl)
    marks = _markers(wire)
    assert marks and all("ttl" not in m for m in marks), marks
    # and the parent's 1h layout really is different, so this is not a vacuous check
    parent_marks = _markers(apply_anthropic_cache_control([dict(m) for m in msgs], cache_ttl="1h"))
    assert any(m.get("ttl") == "1h" for m in parent_marks)


def test_explicit_1h_kept_on_subscription_lane(lane_table, monkeypatch):
    monkeypatch.setattr(arh, "configured_cache_ttl", lambda: "1h")
    child = SimpleNamespace(_cache_ttl="1h", provider="claude-alr")
    _apply_child_cache_ttl(child)
    assert child._cache_ttl == "1h"


@pytest.mark.parametrize("provider", ["claude-elr", "claude-elx-3", "anthropic", "openrouter"])
def test_explicit_1h_clamped_on_per_token_lane(lane_table, monkeypatch, provider):
    monkeypatch.setattr(arh, "configured_cache_ttl", lambda: "1h")
    child = SimpleNamespace(_cache_ttl="1h", provider=provider)
    _apply_child_cache_ttl(child)
    assert child._cache_ttl == "5m"


def test_disabled_and_5m_are_left_alone():
    for ttl in (None, "5m"):
        child = SimpleNamespace(_cache_ttl=ttl, provider="claude-alr")
        _apply_child_cache_ttl(child)
        assert child._cache_ttl == ttl


@pytest.mark.parametrize("subscription", [True, False])
def test_real_spawn_path(tmp_path, monkeypatch, subscription):
    """Through ``_build_child_agent`` with a real AIAgent: parent configured 1h, a summary/none child
    (the boomerang-wake fold when the fork is ineligible) keeps 1h on a subscription lane and is
    clamped to 5m on a per-token lane; the parent keeps 1h either way."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "prompt_caching:\n  cache_ttl: 1h\nmodel:\n  default: anthropic/claude-sonnet-4.6\n", encoding="utf-8")
    from run_agent import AIAgent
    from agent.subagents import spawn as dt
    import agent.subagents.config as dtc
    monkeypatch.setattr("agent.subagents.config._load_config", dict)
    monkeypatch.setattr(dtc, "_load_config", dict)
    seen = []
    monkeypatch.setattr(rl, "is_subscription_lane", lambda p: seen.append(p) or subscription)
    kw = dict(api_key="k", base_url="https://openrouter.ai/api/v1", provider="openrouter",
              api_mode="chat_completions", model="anthropic/claude-sonnet-4.6", platform="cli", quiet_mode=True,
              skip_context_files=True, skip_memory=True, save_trajectories=False, enabled_toolsets=["file"])
    parent = AIAgent(session_id="p", **kw)
    assert parent._cache_ttl == "1h", "fixture: the operator's 1h must actually be in effect"
    child = dt._build_child_agent(task_index=0, goal="goal", context=None, toolsets=["file"], model=None,
                                  max_iterations=4, task_count=1, parent_agent=parent)
    try:
        assert seen == ["openrouter"], "the lane class is read for the child's own provider"
        assert child._cache_ttl == ("1h" if subscription else "5m")
        assert parent._cache_ttl == "1h"
    finally:
        child.close()
        parent.close()
