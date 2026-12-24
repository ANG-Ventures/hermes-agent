"""t_91d3ca1d: a model named WITHOUT a provider is refused on a lane not shown to serve it.

2026-12-11 04:12 (deleg_957cfa2d, deleg_2fb9409b): delegate_task(model="gpt-6.2-sol") with no
provider ran the child on claude-alr, the parent's lane. The lane answered 400 "names a different
vendor model", which surfaced as a context-length error. The rule: refuse before any child starts
when the lane is not shown to serve the model, the routing config (model.aliases) does not name
that lane for it, and another lane it names has a readable list with it. Otherwise as on main.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.subagents import spawn as delegate_tool
from hermes_cli import model_registry
from hermes_cli import model_switch as ms

SOL = "gpt-6.2-sol"
OPUS = "claude-opus-5-5"
LISTS = {"claude-alr": (OPUS,), "cpa": (SOL,), "openai-elr": (SOL,)}


def _config(aliases: dict, provider: str = "claude-alr") -> str:
    lines = ["model:", "  default: opus", f"  provider: {provider}", "  aliases:"]
    lines += [f"    {k}: {v}" for k, v in aliases.items()] or ["    {}"]
    lines += ["delegation:", "  provider: ''", "  model: ''"]
    return "\n".join(lines) + "\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    (root / "config").mkdir(parents=True)
    (root / "config" / "model-slots.json").write_text(
        json.dumps({"slots": {"sol": SOL, "opus": OPUS}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_PROFILE_NAME", "HERMES_PROFILE", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(var, raising=False)
    model_registry.clear_catalog_memo()
    monkeypatch.setattr(model_registry, "_fetch_catalog",
                        lambda provider, force_refresh=False: LISTS.get(provider, ()))
    saved = dict(ms.DIRECT_ALIASES)
    yield root
    ms.DIRECT_ALIASES.clear()
    ms.DIRECT_ALIASES.update(saved)
    model_registry.clear_catalog_memo()


def _write_config(home: Path, aliases: dict) -> None:
    (home / "config.yaml").write_text(_config(aliases), encoding="utf-8")


@pytest.fixture
def spawn(monkeypatch):
    """Stop delegate_task at the route it hands the child builder; count child builds."""
    seen: dict = {"routes": [], "children": 0}

    def fake_creds(cfg, parent_agent):
        seen["routes"].append({"model": cfg.get("model"), "provider": cfg.get("provider")})
        raise ValueError("stop: route captured")

    def fake_child(*a, **k):
        seen["children"] += 1
        raise AssertionError("no child may start")

    monkeypatch.setattr(delegate_tool, "_resolve_delegation_credentials", fake_creds)
    monkeypatch.setattr(delegate_tool, "_build_child_preserving_parent_tools", fake_child)
    return seen


def _parent():
    return SimpleNamespace(_delegate_depth=0, provider="claude-alr", model=OPUS)


@pytest.fixture
def unreadable(monkeypatch):
    """The live Claude relays: catalog_for('claude-alr') reads 0 ids (operator 2026-12-11 18:3x)."""
    monkeypatch.setitem(LISTS, "claude-alr", ())
    return LISTS


def _refused(out: str, spawn: dict, *lanes: str) -> None:
    assert spawn["routes"] == [] and spawn["children"] == 0
    assert SOL in out and "claude-alr" in out and "Pass provider=<lane>" in out
    assert f"[{', '.join(lanes)}]" in out


def _unchanged(out: str, spawn: dict, model: str = SOL, provider: str = "") -> None:
    assert "stop: route captured" in out
    assert spawn["routes"] == [{"model": model, "provider": provider}]


def test_unreadable_lane_two_readable_aliased_lanes_refused(home, spawn, unreadable):
    _write_config(home, {"sol": "cpa/sol", "sol-e": "openai-elr/sol"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    _refused(out, spawn, "cpa", "openai-elr")


def test_readable_lane_lacking_model_refused_not_routed(home, spawn):
    _write_config(home, {"sol": "cpa/sol", "opus": "claude-alr/opus"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    _refused(out, spawn, "cpa")
    assert "not on claude-alr's model list" in out


def test_lane_named_by_an_alias_is_unchanged(home, spawn, unreadable):
    _write_config(home, {"sol": "cpa/sol", "sol-a": "claude-alr/sol"})
    _unchanged(delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent()), spawn)


def test_unreadable_lane_and_no_proven_other_lane_is_unchanged(home, spawn, unreadable, monkeypatch):
    monkeypatch.setitem(LISTS, "cpa", ())
    _write_config(home, {"sol": "cpa/sol"})
    _unchanged(delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent()), spawn)


def test_model_on_the_parents_lane_is_unchanged(home, spawn):
    _write_config(home, {"sol": "cpa/sol"})
    out = delegate_tool.delegate_task(goal="g", model=OPUS, parent_agent=_parent())
    _unchanged(out, spawn, model=OPUS)


def test_explicit_provider_is_unchanged(home, spawn, unreadable):
    _write_config(home, {"sol": "cpa/sol"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, provider="openai-elr", parent_agent=_parent())
    _unchanged(out, spawn, provider="openai-elr")


def test_check_raising_proceeds_as_on_main(home, spawn, unreadable, monkeypatch, caplog):
    _write_config(home, {"sol": "cpa/sol", "sol-e": "openai-elr/sol"})

    def boom(*a, **k):
        raise RuntimeError("catalog exploded")

    monkeypatch.setattr(model_registry, "unpinned_lane_refusal", boom)
    with caplog.at_level("WARNING"):
        out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    _unchanged(out, spawn)
    assert "catalog exploded" in caplog.text


def test_orchestrator_only_hint_names_no_model_id():
    from hermes_cli.model_policy import flagship_model_error

    text = flagship_model_error("gpt-6-astra").replace("'gpt-6-astra'", "")
    assert not re.search(r"[a-z]+-[\w.-]*\d", text), text
    assert "opus slot on claude-apr" in text and "sol slot on openai-codex" in text
