"""t_045102b3: ``hermes chat/-z -m <retired id>`` goes out as its successor.

A cron's scratch script ran ``hermes chat --provider claude-api-proxy-f2 -m claude-opus-4-8``
13-21 times a day; retired_rewrite ran only on cron/delegate/kanban, so the CLI sent the id as given.
"""
import inspect
import json
import logging
from types import SimpleNamespace

import pytest

from hermes_cli import main as cli_main

RETIRED = "# GENERATED\nclaude-opus-4-8 cutover=2026-11-30T13:44-08:00\n"
SUCCESSORS = {"_comment": "x", "successors": {"claude-opus-4-8": "claude-opus-5-5"}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    (root / "config" / "model-retired-ids.txt").write_text(RETIRED, encoding="utf-8")
    (root / "config" / "model-successors.json").write_text(json.dumps(SUCCESSORS), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_OWNER_PID", raising=False)
    # The module logger propagates to the root agent.log queue handler (real home): keep it local.
    quiet = logging.getLogger("t_045102b3.cli_retired_rewrite")
    quiet.propagate = False
    monkeypatch.setattr(cli_main, "logger", quiet)
    return root


def _args(model, provider="claude-api-proxy-f2"):
    return SimpleNamespace(model=model, provider=provider, source=None)


def test_retired_id_rewritten_and_logged_with_caller(home, capsys):
    args = _args("claude-opus-4-8")
    cli_main._rewrite_retired_cli_model(args)
    assert args.model == "claude-opus-5-5"
    err = capsys.readouterr().err
    assert "model_canonicalised:" in err
    assert "claude-opus-4-8 -> claude-opus-5-5" in err
    assert "/claude-api-proxy-f2/cli" in err


def test_lane_prefixed_retired_id_keeps_lane(home):
    args = _args("claude-apx-2/claude-opus-4-8", provider=None)
    cli_main._rewrite_retired_cli_model(args)
    assert args.model == "claude-apx-2/claude-opus-5-5"


@pytest.mark.parametrize("model", ["claude-opus-5-5", "opus", "some-unknown-model-9", None, ""])
def test_current_slot_unknown_and_empty_pass_through(home, capsys, model):
    args = _args(model)
    cli_main._rewrite_retired_cli_model(args)
    assert args.model == model
    assert "model_canonicalised" not in capsys.readouterr().err


def test_oneshot_path_sends_the_successor(home, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli_main, "_confirm_startup_expensive_model_override", lambda a: None)
    monkeypatch.setattr(cli_main, "_resolve_chat_session_args", lambda a, use_tui: None)
    monkeypatch.setattr("hermes_cli.gateway_chat_startup.launch_gateway_chat", lambda a: seen.update(model=a.model) or 0)
    args = SimpleNamespace(oneshot="hi", model="claude-opus-4-8", provider="claude-api-proxy-f2", source=None)
    with pytest.raises(SystemExit):
        cli_main._run_oneshot_from_args(args)
    assert seen["model"] == "claude-opus-5-5"


def test_cmd_chat_rewrites_before_the_model_is_consumed():
    src = inspect.getsource(cli_main.cmd_chat)
    at = src.index("_rewrite_retired_cli_model(args)")
    assert at < src.index("_launch_tui(")
    assert at < src.index('"model": args.model')


def test_dispatcher_owned_worker_keeps_its_authorized_model(home, monkeypatch, capsys):
    """Prism d018aa5f3bae: the dispatcher authorized -m <pin> (force-model, banned-successor gate)."""
    import os

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_deadbeef")
    monkeypatch.setenv("HERMES_KANBAN_OWNER_PID", str(os.getpid()))
    args = _args("claude-opus-4-8")
    cli_main._rewrite_retired_cli_model(args)
    assert args.model == "claude-opus-4-8"
    assert "model_canonicalised" not in capsys.readouterr().err


@pytest.mark.parametrize("owner", ["1", None])
def test_nested_cli_under_a_worker_is_still_rewritten(home, monkeypatch, owner):
    """A child inheriting the grant (other pid) or a task var with no stamp is not the worker."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_deadbeef")
    if owner:
        monkeypatch.setenv("HERMES_KANBAN_OWNER_PID", owner)
    args = _args("claude-opus-4-8")
    cli_main._rewrite_retired_cli_model(args)
    assert args.model == "claude-opus-5-5"
