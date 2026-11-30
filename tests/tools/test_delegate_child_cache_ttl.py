"""Subagent prompt-cache tier. An explicit ``prompt_caching.cache_ttl: 1h`` is the operator's tier for
every call, so a summary/none child keeps it (fork: Ace 2026-10-16, subscription lanes meter 5m and 1h
writes the same). Any other route to a child 1h (``auto`` resolving from a human session source) is
clamped to 5m, and the child's wire markers then carry no ``ttl``. A disabled cache stays disabled."""
from types import SimpleNamespace

import pytest

import agent.agent_runtime_helpers as arh
from agent.prompt_caching import apply_anthropic_cache_control
from tools.delegate_tool import _apply_child_cache_ttl


def _markers(messages):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            out += [b["cache_control"] for b in c if isinstance(b, dict) and "cache_control" in b]
        if "cache_control" in m:
            out.append(m["cache_control"])
    return out


@pytest.mark.parametrize("configured", [None, "5m"])
def test_child_1h_not_configured_becomes_5m_and_wire_markers_drop_ttl(monkeypatch, configured):
    # None = ``auto`` (or unreadable config): configured_cache_ttl() reports no explicit tier.
    monkeypatch.setattr(arh, "configured_cache_ttl", lambda: configured)
    child = SimpleNamespace(_cache_ttl="1h")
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


def test_explicit_1h_config_is_kept(monkeypatch):
    monkeypatch.setattr(arh, "configured_cache_ttl", lambda: "1h")
    child = SimpleNamespace(_cache_ttl="1h")
    _apply_child_cache_ttl(child)
    assert child._cache_ttl == "1h"


def test_disabled_and_5m_are_left_alone():
    for ttl in (None, "5m"):
        child = SimpleNamespace(_cache_ttl=ttl)
        _apply_child_cache_ttl(child)
        assert child._cache_ttl == ttl


def test_real_spawn_path_keeps_explicit_1h(tmp_path, monkeypatch):
    """Through ``_build_child_agent`` with a real AIAgent: parent configured 1h, a summary/none child
    (the boomerang-wake fold when the fork is ineligible) requests 1h too, as the operator ruled."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "prompt_caching:\n  cache_ttl: 1h\nmodel:\n  default: anthropic/claude-sonnet-4.6\n", encoding="utf-8")
    from run_agent import AIAgent
    from tools import delegate_tool as dt
    import tools.delegate_tool_config as dtc
    monkeypatch.setattr(dt, "_load_config", lambda: {})
    monkeypatch.setattr(dtc, "_load_config", lambda: {})
    kw = dict(api_key="k", base_url="https://openrouter.ai/api/v1", provider="openrouter",
              api_mode="chat_completions", model="anthropic/claude-sonnet-4.6", platform="cli", quiet_mode=True,
              skip_context_files=True, skip_memory=True, save_trajectories=False, enabled_toolsets=["file"])
    parent = AIAgent(session_id="p", **kw)
    assert parent._cache_ttl == "1h", "fixture: the operator's 1h must actually be in effect"
    child = dt._build_child_agent(task_index=0, goal="goal", context=None, toolsets=["file"], model=None,
                                  max_iterations=4, task_count=1, parent_agent=parent)
    try:
        assert child._cache_ttl == "1h"
        assert parent._cache_ttl == "1h"
    finally:
        child.close()
        parent.close()
