"""Gateway + CLI ``/reasoning persistent``: explicit, session-only, route-gated (t_470c9456)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

import gateway.run as gateway_run
from agent.persistent_reasoning import persistent_config
from tests.gateway.test_reasoning_command import _make_event, _make_runner


def _runner(tmp_path, monkeypatch, *, provider, model, runtime=None):
    home = tmp_path / "hermes"
    home.mkdir()
    runtime_line = f"  openai_runtime: {runtime}\n" if runtime else ""
    (home / "config.yaml").write_text(
        f"model:\n  provider: {provider}\n  default: {model}\n{runtime_line}agent:\n  reasoning_effort: medium\n",
        encoding="utf-8")
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    return _make_runner(), home / "config.yaml"


@pytest.mark.asyncio
async def test_persistent_sets_a_session_override_on_the_official_route(tmp_path, monkeypatch):
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai", model="gpt-6.3-astra")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert runner._session_reasoning_overrides[key] == persistent_config()
    assert "persistent" in reply and "24h" in reply
    assert yaml.safe_load(cfg.read_text())["agent"]["reasoning_effort"] == "medium"  # no config write


@pytest.mark.asyncio
async def test_persistent_global_is_refused(tmp_path, monkeypatch):
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai", model="gpt-6.3-astra")
    event = _make_event("/reasoning persistent --global")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides
    assert "session" in reply.lower() and "--global" in reply
    assert yaml.safe_load(cfg.read_text())["agent"]["reasoning_effort"] == "medium"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, model, needle", [
    ("cpa", "astra", "chat/completions"),
    ("openai-codex", "gpt-6.3-astra", "effort=disabled"),
    ("openai", "gpt-6.2-astra", "6.3 Astra"),
])
async def test_persistent_refused_on_unsupported_routes(tmp_path, monkeypatch, provider, model, needle):
    import agent.persistent_reasoning as pr

    monkeypatch.setattr("hermes_cli.model_registry.slot_view", lambda: {"astra": "gpt-6.3-astra"})
    real_profile = pr._profile
    cpa = SimpleNamespace(api_mode="chat_completions", base_url="http://127.0.0.1:18812/v1")  # the live cpa plugin's shape
    monkeypatch.setattr(pr, "_profile", lambda p: cpa if p == "cpa" else real_profile(p))
    runner, _ = _runner(tmp_path, monkeypatch, provider=provider, model=model)
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides
    assert needle in reply


@pytest.mark.asyncio
async def test_session_model_override_decides_the_route(tmp_path, monkeypatch):
    """Config default is cpa; the session's explicit /model to openai/gpt-6.3-astra is what is checked."""
    runner, _ = _runner(tmp_path, monkeypatch, provider="cpa", model="astra")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    runner._session_model_overrides = {key: {"provider": "openai", "model": "gpt-6.3-astra"}}
    await runner._handle_reasoning_command(event)
    assert runner._session_reasoning_overrides[key] == persistent_config()


@pytest.mark.asyncio
async def test_status_shows_persistent_and_back_to_medium(tmp_path, monkeypatch):
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai", model="gpt-6.3-astra")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    await runner._handle_reasoning_command(event)
    status = await runner._handle_reasoning_command(_make_event("/reasoning"))
    assert "persistent" in status
    await runner._handle_reasoning_command(_make_event("/reasoning medium"))
    assert runner._session_reasoning_overrides[key] == {"enabled": True, "effort": "medium"}


@pytest.mark.asyncio
async def test_persistent_accepted_on_the_codex_app_server_subscription_route(tmp_path, monkeypatch):
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra",
                          runtime="codex_app_server")
    before = cfg.read_text()
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert runner._session_reasoning_overrides[key] == persistent_config()
    assert "Codex App Server" in reply and "ChatGPT" in reply
    assert cfg.read_text() == before  # session only: no config write
    await runner._handle_reasoning_command(_make_event("/reasoning medium"))
    assert runner._session_reasoning_overrides[key] == {"enabled": True, "effort": "medium"}


@pytest.mark.asyncio
async def test_cpa_refusal_names_the_subscription_route(tmp_path, monkeypatch):
    import agent.persistent_reasoning as pr

    real_profile = pr._profile
    cpa = SimpleNamespace(api_mode="chat_completions", base_url="http://127.0.0.1:18812/v1")
    monkeypatch.setattr(pr, "_profile", lambda p: cpa if p == "cpa" else real_profile(p))
    runner, _ = _runner(tmp_path, monkeypatch, provider="cpa", model="gpt-6.3-astra", runtime="codex_app_server")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides
    assert "/codex-runtime on" in reply and "openai-codex" in reply


def test_help_lists_persistent():
    from hermes_cli.commands import COMMAND_REGISTRY

    cmd = next(c for c in COMMAND_REGISTRY if c.name == "reasoning")
    assert "persistent" in cmd.subcommands


# --- CLI ---------------------------------------------------------------------------------------------------

def _cli(provider, model, rc=None):
    return SimpleNamespace(reasoning_config=rc, show_reasoning=False, agent=MagicMock(), provider=provider,
                           model=model, base_url=None, api_mode=None)


def test_cli_persistent_session_only():
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    stub = _cli("openai", "gpt-6.3-astra", {"enabled": True, "effort": "medium"})
    with patch("cli.save_config_value") as save, patch("cli._cprint"):
        CLICommandsMixin._handle_reasoning_command(stub, "/reasoning persistent")
    save.assert_not_called()
    assert stub.reasoning_config == persistent_config()
    assert stub.agent is None  # retired so the next turn rebuilds with the mode


@pytest.mark.parametrize("cmd", ["/reasoning persistent --global", "/reasoning persistent"])
def test_cli_persistent_refusals_leave_the_session_unchanged(cmd):
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    provider = "openai" if "--global" in cmd else "openai-codex"
    stub = _cli(provider, "gpt-6.3-astra", {"enabled": True, "effort": "medium"})
    with patch("cli.save_config_value") as save, patch("cli._cprint") as out:
        CLICommandsMixin._handle_reasoning_command(stub, cmd)
    save.assert_not_called()
    assert stub.reasoning_config == {"enabled": True, "effort": "medium"}
    assert "persistent" in " ".join(str(c) for c in out.call_args_list).lower()
