"""Mythos is held to the same worker/cron flagship restrictions as Fable (Ace M1 A, 2026-12-16).

Every worker and cron selector reads the one predicate in ``hermes_cli.model_policy``
(``flagship_model_match`` over ``banned_worker_model_substrings``). Each test runs the same
assertion for a Fable route and the matching Mythos route, so the two can never drift apart, and
keeps an ordinary model (opus/sonnet) as the control that must stay unrestricted.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import model_policy as mp

# (fable spelling, mythos spelling): literal ids, a bedrock id, a slot name, config aliases from
# model.aliases (``mythos-s`` -> claude-alx-26/mythos) and a provider-qualified pin.
PAIRS = [
    ("claude-fable-5-2", "claude-mythos-5-2"),
    ("CLAUDE-FABLE-5-1", "CLAUDE-MYTHOS-5-1"),
    ("anthropic.claude-fable-5", "anthropic.claude-mythos-5"),
    ("fable", "mythos"),
    ("fable-s", "mythos-s"),
    ("claude-apr/fable", "claude-alr/mythos"),
]
FLAGSHIPS = [m for pair in PAIRS for m in pair]
ORDINARY = ["claude-opus-5-5", "opus", "claude-sonnet-5-5", "claude-haiku-5-5", "gpt-6.2-sol"]


# ---------------------------------------------------------------------------
# The shared predicate (every selector below calls it)
# ---------------------------------------------------------------------------


def test_default_ban_list_names_mythos():
    assert "mythos" in mp.FLAGSHIP_MODEL_SUBSTRINGS
    assert mp.banned_worker_model_substrings({}) == mp.FLAGSHIP_MODEL_SUBSTRINGS


@pytest.mark.parametrize("fable,mythos", PAIRS)
def test_predicate_parity(fable, mythos):
    assert mp.flagship_model_match(fable, {}) == "fable"
    assert mp.flagship_model_match(mythos, {}) == "mythos"
    assert mp.is_firepower_model(fable, {}) is mp.is_firepower_model(mythos, {}) is True
    assert mp.route_kind(fable) == mp.route_kind(mythos) == "firepower"


@pytest.mark.parametrize("fable,mythos", PAIRS)
def test_validate_worker_model_parity(fable, mythos):
    for model in (fable, mythos):
        with pytest.raises(ValueError, match="orchestrator-only"):
            mp.validate_worker_model(model, config={})
        # Explicit authorization is unchanged: a reason admits the route and is returned.
        assert mp.validate_worker_model(model, allow_flagship_reason=" incident ", config={}) == "incident"
        assert mp.firepower_guard_error(model, None, config={}) is not None
        assert mp.firepower_guard_error(model, "incident", config={}) is None


@pytest.mark.parametrize("model", ORDINARY)
def test_ordinary_models_stay_unrestricted(model):
    assert mp.flagship_model_match(model, {}) is None
    assert mp.validate_worker_model(model, config={}) is None
    assert mp.is_firepower_model(model, {}) is False
    assert mp.route_kind(model) == "standard"


def test_config_alias_that_expands_to_mythos_is_caught():
    """A config alias whose NAME hides the family is judged on what it resolves to."""
    with patch(
        "hermes_cli.model_switch.resolve_model_pair_for_storage",
        side_effect=lambda m, p=None: {
            "premium-f": ("claude-fable-5-2", "claude-alr"),
            "premium-m": ("claude-mythos-5-2", "claude-alr"),
        }.get(m, (m, p)),
    ):
        assert mp.is_firepower_model("premium-f", {}) is True
        assert mp.is_firepower_model("premium-m", {}) is True


def test_operator_configured_list_still_replaces_default():
    """A configured ban list remains authoritative (existing contract): Mythos is not re-added."""
    cfg = {"kanban": {"banned_worker_model_substrings": ["ultra-worker"]}}
    assert mp.flagship_model_match("claude-mythos-5-2", cfg) is None
    assert mp.flagship_model_match("claude-fable-5-2", cfg) is None


def test_profile_allowance_parity(tmp_path):
    """A standing per-profile grant admits a Mythos default exactly as it admits a Fable one."""
    cfg = {"kanban": {"flagship_profile_allowances": {"tiresias": "Ace D1"}}}
    for model in ("claude-fable-5-2", "claude-mythos-5-2"):
        assert mp.profile_flagship_allowance("tiresias", model, cfg) == "Ace D1"
        assert mp.profile_flagship_allowance("other", model, cfg) is None
    assert mp.profile_flagship_allowance("tiresias", "claude-opus-5-5", cfg) is None


# ---------------------------------------------------------------------------
# Kanban worker selectors: create, set-model, programmatic create, dispatch
# ---------------------------------------------------------------------------


@pytest.fixture
def opus_fallback(tmp_path):
    """A flagship cron is stored only when it has another model to run on (cron/fork_ext/fable_refusal.py). Not an
    A-lane: create_job gives those jobs a chain of the same flagship."""
    (tmp_path / "config.yaml").write_text(
        "fallback_providers:\n  - {provider: claude-bpr, model: claude-opus-5-5}\n"
        "  - {provider: openai-codex, model: gpt-5.6-sol}\n")


@pytest.fixture
def kanban_home(tmp_path, monkeypatch, proven_operator):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    kc.build_parser(subparsers)
    return parser.parse_args(["kanban", *argv])


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_kanban_create_refuses_then_override_records_comment(kanban_home, capsys, model):
    rc = kc.kanban_command(
        _parse("create", "--board", "default", "guarded", "--assignee", "worker", "--model", model)
    )
    assert rc == 2
    assert f"flagship model '{model}' is orchestrator-only" in capsys.readouterr().err
    with kb.connect() as conn:
        assert kb.list_tasks(conn) == []

    rc = kc.kanban_command(
        _parse(
            "create", "--board", "default", "allowed", "--assignee", "worker",
            "--model", model, "--allow-flagship", "incident commander approved",
        )
    )
    out = capsys.readouterr().out
    assert rc == 0
    task_id = re.search(r"t_[a-f0-9]+", out).group(0)
    with kb.connect() as conn:
        assert kb.get_task(conn, task_id).model_override == model
        bodies = [c.body for c in kb.list_comments(conn, task_id)]
    assert "flagship override: incident commander approved" in bodies


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_kanban_set_model_refuses_without_reason(kanban_home, capsys, model):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="pin", assignee="worker")
    rc = kc.kanban_command(_parse("set-model", task_id, model))
    assert rc != 0
    assert f"flagship model '{model}' is orchestrator-only" in capsys.readouterr().err
    with kb.connect() as conn:
        assert kb.get_task(conn, task_id).model_override is None


@pytest.mark.parametrize("model", ["claude-fable-5", "claude-mythos-5"])
def test_programmatic_create_refuses(kanban_home, model):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="orchestrator-only"):
            kb.create_task(conn, title="bypass", assignee="worker", model_override=model)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5-5"])
def test_kanban_create_ordinary_model_needs_no_reason(kanban_home, capsys, model):
    rc = kc.kanban_command(
        _parse("create", "--board", "default", "plain", "--assignee", "worker", "--model", model)
    )
    assert rc == 0, capsys.readouterr().err


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_dispatch_refuses_direct_db_pin_and_honours_override(
    kanban_home, all_assignees_spawnable, model,
):
    spawned = []
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="bypass", assignee="worker")
        conn.execute("UPDATE tasks SET model_override = ? WHERE id = ?", (model, task_id))
        conn.commit()
        refused = kbd.dispatch_once(conn, spawn_fn=lambda task, ws: spawned.append(task.id))
        assert refused.flagship_refused == [task_id]
        assert spawned == []

        kb.add_comment(conn, task_id, "apollo", "flagship override: incident commander approved")
        allowed = kbd.dispatch_once(conn, spawn_fn=lambda task, ws: spawned.append(task.id))
    assert allowed.flagship_refused == []
    assert spawned == [task_id]


# ---------------------------------------------------------------------------
# Cron selectors: tool create/update, store create/update, auto-pin, config default
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_cron_tool_create_refuses_then_accepts_reason(tmp_path, monkeypatch, opus_fallback, model):
    from cron.jobs import get_job
    from tools.cronjob_tools import cronjob

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    refused = json.loads(cronjob(action="create", schedule="every 1h", prompt="Check status",
                                 model=model, provider="claude-bpr"))
    assert refused["success"] is False
    assert "--allow-flagship" in refused["error"]
    accepted = json.loads(cronjob(action="create", schedule="every 1h", prompt="Check status",
                                  model=model, provider="claude-bpr", allow_flagship_reason="incident"))
    assert accepted["success"] is True, accepted
    assert get_job(accepted["job_id"])["allow_flagship_reason"] == "incident"


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_cron_store_create_and_update_refuse_without_reason(tmp_path, monkeypatch, model):
    from cron.jobs import create_job, get_job, update_job

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="--allow-flagship"):
        create_job(prompt="Check status", schedule="every 1h", model=model)
    job = create_job(prompt="Check status", schedule="every 1h")
    with pytest.raises(ValueError, match="--allow-flagship"):
        update_job(job["id"], {"model": model})
    assert get_job(job["id"])["model"] is None
    updated = update_job(job["id"], {"model": model, "allow_flagship_reason": "incident"})
    assert updated["allow_flagship_reason"] == "incident"
    with pytest.raises(ValueError, match="--allow-flagship"):
        update_job(job["id"], {"allow_flagship_reason": None})


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_cron_store_checks_resolved_alias(tmp_path, monkeypatch, model):
    from cron.jobs import create_job

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with patch("hermes_cli.model_switch.resolve_model_pair_for_storage", return_value=(model, "claude-alr")):
        with pytest.raises(ValueError, match="--allow-flagship"):
            create_job(prompt="Check status", schedule="every 1h", model="premium")


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_cron_auto_pin_inherits_creating_primary(tmp_path, monkeypatch, opus_fallback, model):
    """An interactive session on the flagship may still auto-pin its own model (audited)."""
    from cron.jobs import get_job
    from tools.cronjob_tools import cronjob, set_current_agent_model

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    set_current_agent_model("claude-bpr", model)
    try:
        result = json.loads(cronjob(action="create", schedule="every 1h", prompt="Check status", model="auto"))
    finally:
        set_current_agent_model(None, None)
    assert result["success"] is True, result
    assert get_job(result["job_id"])["allow_flagship_reason"].startswith("auto-pin:")


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_cron_literal_flagship_config_default_refused(tmp_path, monkeypatch, opus_fallback, model):
    from tools.cronjob_tools import cronjob, set_current_agent_model

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    set_current_agent_model(None, None)
    with patch("hermes_cli.config.load_config",
               return_value={"cron": {"default_model": model, "default_provider": "claude-bpr"}}):
        refused = json.loads(cronjob(action="create", schedule="every 1h", prompt="Check status"))
    assert refused["success"] is False
    assert "--allow-flagship" in refused["error"]


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5-5"])
def test_cron_ordinary_model_needs_no_reason(tmp_path, monkeypatch, model):
    from cron.jobs import create_job

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    job = create_job(prompt="Check status", schedule="every 1h", model=model)
    assert not job.get("allow_flagship_reason")


# ---------------------------------------------------------------------------
# delegate_task (subagent worker selector)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_delegate_refuses_flagship_without_reason(model):
    from types import SimpleNamespace

    from agent.subagents.spawn import delegate_task

    result = delegate_task(goal="Diagnose concurrency failure", model=model,
                           parent_agent=SimpleNamespace(_delegate_depth=0))
    assert "--allow-flagship" in result
