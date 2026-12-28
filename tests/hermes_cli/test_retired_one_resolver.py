"""Retirement is one decision; only a subagent spawn stops on a broken chain."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.subagents import spawn
from hermes_cli import kanban_db, main, model_registry, model_switch
from tools import kanban_tools


@pytest.fixture
def broken(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for key in ("HERMES_KANBAN_OWNER_PID", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(key, raising=False)
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "model-retired-ids.txt").write_text("old-1 cutover=yesterday\nold-2\n")
    (cfg / "model-successors.json").write_text(json.dumps({"successors": {"old-1": "old-2"}}))
    model, note, refusal = model_registry.retired_resolve("old-1")
    assert (model, note) == ("old-1", None)
    assert "old-2 is retired with no successor" in refusal
    return refusal


def test_spawn_stops(broken, monkeypatch):
    dispatch = Mock(side_effect=AssertionError("unexpected spawn"))
    monkeypatch.setattr(spawn, "_delegate_task_impl", dispatch)
    result = json.loads(spawn.delegate_task(goal="probe", model="old-1", parent_agent=object()))
    assert result["error"] == f"delegate_task: {broken}"
    dispatch.assert_not_called()


def test_session_logs_and_continues(broken, monkeypatch):
    log = Mock()
    monkeypatch.setattr(main, "logger", log)
    args = SimpleNamespace(model="old-1")
    main._rewrite_retired_cli_model(args)
    assert args.model == "old-1"
    log.warning.assert_called_once_with("%s", broken)


@pytest.mark.parametrize("model", ["old-1", " old-1 "])
def test_card_keeps_id_and_returns_note(broken, model):
    kanban_db.init_db()
    result = json.loads(kanban_tools._handle_create({
        "board": "default", "title": "retired probe", "assignee": "peer",
        "unhomed": True, "model": model,
    }))
    assert result["ok"], result
    conn = kanban_db.connect()
    try:
        assert kanban_db.get_task(conn, result["task_id"]).model_override == "old-1"
    finally:
        conn.close()
    expected = model_registry.retired_resolve(model)[2]
    assert expected and result["model_rewritten"] == expected


@pytest.mark.parametrize("separator", [":", "/"])
def test_inline_preserves_typed_spelling_and_vendor_slugs(separator):
    parse = model_switch._parse_inline_provider_model
    assert parse(f"anthropic{separator}Vendor/Mixed-900k", "openai-codex") == (
        "anthropic", "Vendor/Mixed-900k")
    assert parse(f"openai{separator}gpt-5.5", "openrouter") is None


@pytest.mark.parametrize("raw, expected", [
    ("custom:box/qwen", ("custom:box", "qwen")),
    ("custom:box/Vendor/Qwen:beta", ("custom:box", "Vendor/Qwen:beta")),
    ("custom:other/qwen", ("custom", "other/qwen")),
    ("custom:box:Vendor/Qwen", ("custom:box", "Vendor/Qwen")),
])
def test_startup_named_custom_route(raw, expected):
    route = model_switch.resolve_startup_model_route(
        raw, current_provider="openai-codex",
        custom_providers=[{"name": "box", "base_url": "http://localhost:8080/v1"}],
    )
    assert (route.provider, route.model) == expected


def test_custom_provider_slash_fallback_off_aggregators():
    custom = [{"name": "box", "base_url": "http://localhost:8080/v1"}]
    parse = model_switch._parse_inline_provider_model
    assert parse("custom:box/qwen", "openai-codex", custom_providers=custom) == ("custom:box", "qwen")
    assert parse("custom:box/qwen", "openrouter", custom_providers=custom) is None


@pytest.mark.parametrize("separator", [":", "/"])
def test_absolute_model_path_is_not_a_slot(separator):
    assert model_switch._parse_inline_provider_model(
        f"anthropic{separator}/models/Mixed", "openai-codex"
    ) == ("anthropic", "/models/Mixed")
