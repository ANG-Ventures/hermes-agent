"""t_91d3ca1d: a model named WITHOUT a provider never runs on a lane that does not list it.

2026-12-11 04:12 (deleg_957cfa2d, deleg_2fb9409b): delegate_task(model="gpt-6.2-sol") with no
provider ran the child on claude-alr, the parent's lane. The lane answered 400 "names a different
vendor model", which surfaced as a context-length error. The invariant: route to the one lane the
routing config (model.aliases) names for the model, or refuse before any child starts.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import delegate_tool
from hermes_cli import kanban_db as kb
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
    (root / "config" / "model-retired-ids.txt").write_text(
        "gpt-5.6-sol cutover=2026-09-23T07:20-07:00\nclaude-opus-5 cutover=2026-09-23T08:50-07:00\n",
        encoding="utf-8")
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


def test_unpinned_model_routes_to_the_one_serving_lane(home, spawn):
    _write_config(home, {"sol": "cpa/sol", "opus": "claude-alr/opus"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert "stop: route captured" in out
    assert spawn["routes"] == [{"model": SOL, "provider": "cpa"}]


@pytest.mark.parametrize("aliases,named", [
    ({"opus": "claude-alr/opus"}, "[none]"),
    ({"sol": "cpa/sol", "sol-e": "openai-elr/sol"}, "[cpa, openai-elr]"),
])
def test_unpinned_model_refused_when_not_exactly_one_lane(home, spawn, aliases, named):
    _write_config(home, aliases)
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert spawn["routes"] == [] and spawn["children"] == 0
    assert SOL in out and "claude-alr" in out and named in out
    assert "not on the lane's model list" in out  # the same check the cpa lane refuses with


def test_model_on_the_parents_lane_is_unchanged(home, spawn):
    _write_config(home, {"sol": "cpa/sol"})
    out = delegate_tool.delegate_task(goal="g", model=OPUS, parent_agent=_parent())
    assert "stop: route captured" in out
    assert spawn["routes"] == [{"model": OPUS, "provider": ""}]


def test_explicit_provider_is_unchanged(home, spawn):
    _write_config(home, {"sol": "cpa/sol"})
    delegate_tool.delegate_task(goal="g", model=SOL, provider="openai-elr", parent_agent=_parent())
    assert spawn["routes"] == [{"model": SOL, "provider": "openai-elr"}]


@pytest.fixture
def unreadable(monkeypatch):
    """The live Claude relays: catalog_for('claude-alr') reads 0 ids (operator 2026-12-11 18:3x)."""
    monkeypatch.setitem(LISTS, "claude-alr", ())
    return LISTS


def test_unreadable_parent_lane_routes_to_the_one_readable_aliased_lane(home, spawn, unreadable):
    _write_config(home, {"sol": "cpa/sol", "opus": "claude-alr/opus"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert "stop: route captured" in out
    assert spawn["routes"] == [{"model": SOL, "provider": "cpa"}]


def test_unreadable_parent_lane_two_readable_aliased_lanes_refused(home, spawn, unreadable):
    _write_config(home, {"sol": "cpa/sol", "sol-e": "openai-elr/sol"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert spawn["routes"] == [] and spawn["children"] == 0
    assert SOL in out and "claude-alr" in out and "[cpa, openai-elr]" in out


def test_unreadable_parent_lane_named_by_an_alias_is_unchanged(home, spawn, unreadable):
    _write_config(home, {"sol": "cpa/sol", "sol-a": "claude-alr/sol"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert "stop: route captured" in out
    assert spawn["routes"] == [{"model": SOL, "provider": ""}]


def test_unreadable_parent_and_only_unreadable_candidates_is_unchanged(home, spawn, monkeypatch):
    """A Claude id on an unreadable Claude lane whose aliases name only another unreadable lane
    (claude-apr vs claude-alr on the Studio) must keep running where it runs today."""
    monkeypatch.setitem(LISTS, "claude-alr", ())
    monkeypatch.setitem(LISTS, "cpa", ())
    _write_config(home, {"sol": "cpa/sol"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert "stop: route captured" in out
    assert spawn["routes"] == [{"model": SOL, "provider": ""}]


def test_sole_unreadable_candidate_is_refused_never_picked(home, spawn, monkeypatch):
    """Prism c55b8b4a5d66: an unreadable candidate is named in the refusal, never chosen."""
    monkeypatch.setitem(LISTS, "claude-alr", (OPUS,))
    monkeypatch.setitem(LISTS, "cpa", ())
    _write_config(home, {"sol": "cpa/sol"})
    out = delegate_tool.delegate_task(goal="g", model=SOL, parent_agent=_parent())
    assert spawn["routes"] == [] and spawn["children"] == 0
    assert SOL in out and "claude-alr" in out and "[cpa]" in out


def test_orchestrator_only_hint_names_no_retired_id(home):
    from hermes_cli.model_policy import flagship_model_error

    text = flagship_model_error("gpt-6-astra")
    retired = [line.split()[0] for line in
               (home / "config" / "model-retired-ids.txt").read_text().splitlines() if line.strip()]
    assert retired and not [rid for rid in retired if f"/{rid} " in text or f" {rid}/" in text]
    assert f"openai-codex/{SOL}" in text and f"{OPUS}/claude-apr" in text


def _profile(home: Path, name: str, aliases: dict, provider: str = "claude-alr") -> None:
    profile = home / "profiles" / name
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "config.yaml").write_text(_config(aliases, provider), encoding="utf-8")


def test_kanban_create_model_without_provider_routes_or_refuses(home):
    kb.init_db()
    _profile(home, "worker-one", {"sol": "cpa/sol"})
    _profile(home, "worker-two", {"sol": "cpa/sol", "sol-e": "openai-elr/sol"})
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="routed", assignee="worker-one", model_override=SOL)
        assert kb.get_task(conn, tid).provider_override == "cpa"
        with pytest.raises(ValueError, match=r"claude-alr.*\[cpa, openai-elr\]"):
            kb.create_task(conn, title="ambiguous", assignee="worker-two", model_override=SOL)
        same = kb.create_task(conn, title="on lane", assignee="worker-one", model_override=OPUS)
        assert kb.get_task(conn, same).provider_override is None


def test_kanban_create_slot_name_checked_as_its_current_id(home):
    """Prism d0bf9d95e728: ``--model sol`` on a lane listing the sol slot's id is admitted."""
    kb.init_db()
    _profile(home, "worker-cpa", {}, provider="cpa")
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="slot", assignee="worker-cpa", model_override="sol")
        assert kb.get_task(conn, tid).provider_override is None


def test_kanban_create_reads_lane_lists_in_the_callers_scope(home, monkeypatch):
    """Prism 221f92463675: lane lists are fetched in the creating process's own scope (the one
    dispatch checks a stored pin in), never inside the assignee's home with the caller's
    credentials. Every catalog read sees the caller's home."""
    from hermes_constants import get_hermes_home

    seen = []

    def record(provider, force_refresh=False):
        seen.append(Path(get_hermes_home()).name)
        return LISTS.get(provider, ())

    monkeypatch.setattr(model_registry, "_fetch_catalog", record)
    kb.init_db()
    _profile(home, "worker-own-relay", {"sol": "cpa/sol"})
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="own relay", assignee="worker-own-relay", model_override=SOL)
        assert kb.get_task(conn, tid).provider_override == "cpa"
    assert seen and "worker-own-relay" not in seen, seen
