"""Gateway + CLI ``/reasoning persistent``: explicit, session-only, App Server only (t_470c9456).

The selection checks the route the session's next turn resolves (``_resolve_session_agent_runtime``, the turn
runner's own call); only ``openai-codex`` (ChatGPT sign-in) is accepted, and its persistent turns run on the
official Codex App Server for that session alone (``model.openai_runtime`` is never read or written).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

import gateway.run as gateway_run
from agent.persistent_reasoning import persistent_config
from agent.primary_auth_fallback import set_pending_fallback, take_pending_fallback
from tests.gateway.test_reasoning_command import _make_event, _make_runner

_ROUTES = {
    "openai-codex": dict(provider="openai-codex", api_mode="codex_responses",
                         base_url="https://chatgpt.com/backend-api/codex", api_key="stub"),
    "openai": dict(provider="openai", api_mode="codex_responses", base_url="https://api.openai.com/v1", api_key="stub"),
    "openai-elr": dict(provider="openai-elr", api_mode="codex_responses", base_url="http://127.0.0.1:18829/v1",
                       api_key="stub"),
    "cpa": dict(provider="cpa", api_mode="chat_completions", base_url="http://127.0.0.1:18812/v1", api_key="stub"),
}


def _credential_layer(monkeypatch):
    """Stand-in for provider credential resolution only; the gateway's own route resolution runs for real."""
    def default():
        cfg = gateway_run._load_gateway_config().get("model") or {}
        return dict(_ROUTES[cfg["provider"]])

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", default)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider",
                        lambda provider, target_model=None: dict(_ROUTES[provider]))


def _runner(tmp_path, monkeypatch, *, provider, model, base_url=None):
    home = tmp_path / "hermes"
    home.mkdir()
    url_line = f"  base_url: {base_url}\n" if base_url else ""
    (home / "config.yaml").write_text(
        f"model:\n  provider: {provider}\n  default: {model}\n{url_line}agent:\n  reasoning_effort: medium\n",
        encoding="utf-8")
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    _credential_layer(monkeypatch)
    return _make_runner(), home / "config.yaml"


@pytest.mark.asyncio
async def test_persistent_sets_a_session_override_on_openai_codex_without_config(tmp_path, monkeypatch):
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")
    before = cfg.read_bytes()
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert runner._session_reasoning_overrides[key] == persistent_config()
    assert "persistent" in reply and "24h" in reply and "Codex App Server" in reply
    assert cfg.read_bytes() == before  # session only: no config write, no openai_runtime
    route = runner._resolve_turn_agent_config("hi", "gpt-6.3-astra", dict(_ROUTES["openai-codex"]),
                                              reasoning_config=runner._session_reasoning_overrides[key])
    assert route["runtime"]["api_mode"] == "codex_app_server"
    medium = runner._resolve_turn_agent_config("hi", "gpt-6.3-astra", dict(_ROUTES["openai-codex"]),
                                               reasoning_config={"enabled": True, "effort": "medium"})
    assert medium["runtime"]["api_mode"] == "codex_responses" and medium["signature"] != route["signature"]


@pytest.mark.asyncio
async def test_persistent_needs_the_codex_runtime_permission(tmp_path, monkeypatch):
    """Prism 6dcbdcab818a: a user allowed `/reasoning` but not `/codex-runtime` cannot reach the native runtime."""
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    runner._check_slash_access = lambda source, cmd: "denied" if cmd == "codex-runtime" else None
    reply = await runner._handle_reasoning_command(event)
    assert "refused" in reply and "/codex-runtime" in reply
    assert key not in runner._session_reasoning_overrides


@pytest.mark.asyncio
async def test_persistent_global_is_refused(tmp_path, monkeypatch):
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")
    before = cfg.read_bytes()
    event = _make_event("/reasoning persistent --global")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides
    assert "session" in reply.lower() and "--global" in reply
    assert cfg.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, model, needle", [
    ("cpa", "astra", "chat/completions"),
    ("openai", "gpt-6.3-astra", "not part of this trial"),  # direct API Responses
    ("openai-elr", "gpt-6.3-astra", "not part of this trial"),  # credit relay
    ("openai-codex", "gpt-6.2-astra", "6.3 Astra"),
])
async def test_persistent_refused_on_unsupported_routes(tmp_path, monkeypatch, provider, model, needle):
    monkeypatch.setattr("hermes_cli.model_registry.slot_view", lambda: {"astra": "gpt-6.3-astra"})
    runner, _ = _runner(tmp_path, monkeypatch, provider=provider, model=model)
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides
    assert needle in reply
    if provider != "openai-codex":
        assert "--provider openai-codex" in reply  # actionable route guidance


@pytest.mark.asyncio
async def test_relay_base_url_is_refused_at_selection_not_after(tmp_path, monkeypatch):
    """Prism 1e1b116f2cbd: the selection checks the resolved route, so a relay endpoint never gets accepted."""
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai-elr", model="gpt-6.3-astra",
                        base_url="https://relay.example/v1")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides and "refused" in reply


@pytest.mark.asyncio
async def test_selection_uses_the_turn_runners_route_resolution(tmp_path, monkeypatch):
    """Config default is cpa; the session's resolved route (here openai-codex) is what is checked."""
    runner, _ = _runner(tmp_path, monkeypatch, provider="cpa", model="astra")
    seen = []

    def resolve(**kw):
        seen.append(kw)
        return "gpt-6.3-astra", dict(_ROUTES["openai-codex"])

    runner._resolve_session_agent_runtime = resolve
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    await runner._handle_reasoning_command(event)
    assert runner._session_reasoning_overrides[key] == persistent_config()
    assert seen and seen[0]["session_key"] == key and seen[0]["background"] is True


@pytest.mark.asyncio
async def test_unresolvable_route_is_refused(tmp_path, monkeypatch):
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")

    def boom(**kw):
        raise RuntimeError("no credentials")

    runner._resolve_session_agent_runtime = boom
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides and "could not be resolved" in reply


SENTINEL_SECRET = "SENTINELSENTINEL"


@pytest.mark.asyncio
async def test_gateway_refusal_never_echoes_the_resolver_exception(tmp_path, monkeypatch):
    """Prism 7c887bfdc925: fixed text only, no exception echo."""
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")

    def boom(**kw):
        raise RuntimeError(f"401 at https://u:{SENTINEL_SECRET}@relay.example/v1?token={SENTINEL_SECRET}")

    runner._resolve_session_agent_runtime = boom
    event = _make_event("/reasoning persistent")
    reply = await runner._handle_reasoning_command(event)
    assert "refused" in reply and SENTINEL_SECRET not in reply and "relay.example" not in reply


@pytest.mark.asyncio
async def test_gateway_relay_base_url_refusal_never_echoes_the_url(tmp_path, monkeypatch):
    """Prism 756ffe23241e: an openai-codex relay URL with userinfo and a token is refused by setting name."""
    url = f"https://u:{SENTINEL_SECRET}@relay.example/v1?token={SENTINEL_SECRET}"
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")
    runner._resolve_session_agent_runtime = lambda **kw: ("gpt-6.3-astra", dict(_ROUTES["openai-codex"], base_url=url))
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides and "base_url" in reply
    assert SENTINEL_SECRET not in reply and "relay.example" not in reply and "://u:" not in reply


_FALLBACK_ROUTE = dict(_ROUTES["openai-codex"], model="gpt-6.3-astra", _fallback_notice="primary down; using fallback")


@pytest.mark.asyncio
async def test_gateway_selection_refuses_a_configured_fallback_route(tmp_path, monkeypatch):
    """Prism 286411fd2279: the primary (openai, API key) fails and the fallback chain would hand back an eligible
    openai-codex/gpt-6.3-astra route. The REAL _resolve_session_agent_runtime runs; selection refuses, nothing
    is committed and no fallback notice is stashed for the next turn."""
    runner, cfg = _runner(tmp_path, monkeypatch, provider="openai", model="gpt-6.3-astra")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(_FALLBACK_ROUTE))
    before = cfg.read_bytes()
    set_pending_fallback("untouched")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    reply = await runner._handle_reasoning_command(event)
    assert key not in runner._session_reasoning_overrides
    assert "refused" in reply and "without a fallback" in reply
    assert take_pending_fallback() == ("untouched", None) and cfg.read_bytes() == before
    assert key not in runner._session_model_overrides


@pytest.mark.asyncio
async def test_gateway_selection_without_fallback_still_accepts_the_primary(tmp_path, monkeypatch):
    """Control: the same real resolver with no fallback accepts the official openai-codex primary."""
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    await runner._handle_reasoning_command(event)
    assert runner._session_reasoning_overrides[key] == persistent_config()


@pytest.mark.asyncio
async def test_status_shows_persistent_and_back_to_medium(tmp_path, monkeypatch):
    runner, _ = _runner(tmp_path, monkeypatch, provider="openai-codex", model="gpt-6.3-astra")
    event = _make_event("/reasoning persistent")
    key = runner._session_key_for_source(event.source)
    await runner._handle_reasoning_command(event)
    status = await runner._handle_reasoning_command(_make_event("/reasoning"))
    assert "persistent" in status
    await runner._handle_reasoning_command(_make_event("/reasoning medium"))
    assert runner._session_reasoning_overrides[key] == {"enabled": True, "effort": "medium"}


def test_help_lists_persistent():
    from hermes_cli.commands import COMMAND_REGISTRY

    cmd = next(c for c in COMMAND_REGISTRY if c.name == "reasoning")
    assert "persistent" in cmd.subcommands


# --- CLI ---------------------------------------------------------------------------------------------------

def _cli(provider, model, rc=None, *, resolved=None, ok=True, base_url="https://chatgpt.com/backend-api/codex"):
    """``resolved`` is what the read-only primary resolution returns (a fresh CLI starts on a placeholder);
    ``base_url`` is the endpoint it resolves with it. Selection never mutates the CLI route (Prism 286411fd2279),
    so ``_ensure_runtime_credentials`` (fallback chain + route commit) must not run."""
    stub = SimpleNamespace(reasoning_config=rc, show_reasoning=False, agent=MagicMock(), provider=provider,
                           model=model, base_url=None, api_mode="chat_completions")

    def primary():
        if not ok or not resolved:
            return None
        return {"provider": resolved[0], "api_mode": resolved[1], "base_url": base_url}

    def ensure():
        raise AssertionError("selection must not resolve with fallback or commit a route")

    stub._resolve_primary_runtime_readonly = primary
    stub._ensure_runtime_credentials = ensure
    return stub


def test_cli_fresh_session_resolves_the_route_before_checking():
    """Prism 4e5484694c5f: the placeholder ``chat_completions`` of a fresh CLI is not what is checked."""
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    stub = _cli("openai-codex", "gpt-6.3-astra", {"enabled": True, "effort": "medium"},
                resolved=("openai-codex", "codex_responses"))
    with patch("cli.save_config_value") as save, patch("cli._cprint"):
        CLICommandsMixin._handle_reasoning_command(stub, "/reasoning persistent")
    save.assert_not_called()
    assert stub.reasoning_config == persistent_config()
    assert stub.agent is None  # retired so the next turn rebuilds on the App Server
    assert (stub.provider, stub.api_mode, stub.base_url) == ("openai-codex", "chat_completions", None)  # unmutated


def test_cli_relay_labelled_openai_codex_is_refused_at_selection():
    """Prism 711cc882fbf5: `--provider openai-codex --base-url https://relay.example/v1` keeps provider
    openai-codex and codex_responses; the endpoint is checked, so the relay is refused, never sent to ChatGPT."""
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    medium = {"enabled": True, "effort": "medium"}
    stub = _cli("openai-codex", "gpt-6.3-astra", dict(medium), resolved=("openai-codex", "codex_responses"),
                base_url="https://relay.example/v1")
    with patch("cli.save_config_value") as save, patch("cli._cprint") as out:
        CLICommandsMixin._handle_reasoning_command(stub, "/reasoning persistent")
    save.assert_not_called()
    assert stub.reasoning_config == medium
    printed = " ".join(str(c) for c in out.call_args_list)
    assert "base_url" in printed and "refused" in printed and "relay.example" not in printed


@pytest.mark.parametrize("cmd, resolved, ok", [
    ("/reasoning persistent --global", ("openai-codex", "codex_responses"), True),
    ("/reasoning persistent", ("openai", "codex_responses"), True),
    ("/reasoning persistent", ("cpa", "chat_completions"), True),
    ("/reasoning persistent", None, False),
])
def test_cli_persistent_refusals_leave_the_session_unchanged(cmd, resolved, ok):
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    stub = _cli("openai-codex", "gpt-6.3-astra", {"enabled": True, "effort": "medium"}, resolved=resolved, ok=ok)
    with patch("cli.save_config_value") as save, patch("cli._cprint") as out:
        CLICommandsMixin._handle_reasoning_command(stub, cmd)
    save.assert_not_called()
    assert stub.reasoning_config == {"enabled": True, "effort": "medium"}
    assert "persistent" in " ".join(str(c) for c in out.call_args_list).lower()


def test_cli_runtime_resolution_moves_only_a_persistent_session_to_the_app_server(monkeypatch):
    """``_ensure_runtime_credentials``: persistent -> codex_app_server (agent rebuilt), medium -> back."""
    import cli as cli_mod

    runtime = dict(_ROUTES["openai-codex"], source="test")
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kw: dict(runtime))
    stub = object.__new__(cli_mod.HermesCLI)
    stub.__dict__.update(requested_provider="openai-codex", _explicit_api_key=None, _explicit_base_url=None,
                         model="gpt-6.3-astra", provider="openai-codex", api_mode="codex_responses",
                         acp_command=None, acp_args=[], api_key="stub", base_url=runtime["base_url"],
                         agent=None, _explicit_provider=None, _explicit_reasoning_config=None,
                         reasoning_config=persistent_config())
    monkeypatch.setattr(stub, "_normalize_model_for_provider", lambda p: False, raising=False)
    monkeypatch.setattr(stub, "_maybe_print_free_tier_available_notice", lambda: None, raising=False)
    assert stub._ensure_runtime_credentials()
    assert stub.api_mode == "codex_app_server"
    stub.reasoning_config = {"enabled": True, "effort": "medium"}
    assert stub._ensure_runtime_credentials()
    assert stub.api_mode == "codex_responses"


def test_cli_selection_refuses_the_fallback_and_mutates_nothing(monkeypatch):
    """Prism 286411fd2279: medium CLI on `openai`, primary AuthError, an eligible openai-codex/gpt-6.3-astra
    fallback configured. `/reasoning persistent` refuses; the fallback is never resolved and the CLI route,
    key and model are unchanged."""
    import cli as cli_mod
    from hermes_cli.auth import AuthError
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    calls: list = []

    def fail(**kw):
        calls.append(kw)
        raise AuthError(f"expired {SENTINEL_SECRET}")

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", fail)
    medium = {"enabled": True, "effort": "medium"}
    stub = object.__new__(cli_mod.HermesCLI)
    stub.__dict__.update(requested_provider="openai", _explicit_api_key=None, _explicit_base_url=None,
                         model="gpt-6.3-astra", provider="openai", api_mode="codex_responses",
                         acp_command=None, acp_args=[], api_key="stub", base_url="https://api.openai.com/v1",
                         agent=MagicMock(), _explicit_provider=None, _explicit_reasoning_config=None,
                         reasoning_config=dict(medium), show_reasoning=False)
    fallback = dict(_ROUTES["openai-codex"], model="gpt-6.3-astra")
    tried: list = []
    monkeypatch.setattr(stub, "_resolve_fallback_runtime", lambda *a, **k: tried.append(a) or dict(fallback),
                        raising=False)
    before = {k: stub.__dict__[k] for k in ("requested_provider", "provider", "model", "api_mode", "api_key",
                                            "base_url", "reasoning_config", "agent")}
    with patch("cli.save_config_value") as save, patch("cli._cprint") as out:
        CLICommandsMixin._handle_reasoning_command(stub, "/reasoning persistent")
    printed = " ".join(str(c) for c in out.call_args_list)
    save.assert_not_called()
    assert tried == [] and len(calls) == 1 and calls[0]["requested"] == "openai"
    assert {k: stub.__dict__[k] for k in before} == before
    assert "refused" in printed and "without a fallback" in printed and SENTINEL_SECRET not in printed


def test_cli_credential_failure_never_falls_back_for_a_persistent_session(monkeypatch):
    """Prism f698d2f5d584: a primary credential failure must not move the trial to a (paid) fallback route."""
    import cli as cli_mod
    from hermes_cli.auth import AuthError

    def fail(**kw):
        raise AuthError("expired")

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", fail)
    stub = object.__new__(cli_mod.HermesCLI)
    stub.__dict__.update(requested_provider="openai-codex", _explicit_api_key=None, _explicit_base_url=None,
                         model="gpt-6.3-astra", provider="openai-codex", api_mode="codex_responses",
                         acp_command=None, acp_args=[], api_key="stub", base_url="https://chatgpt.com/backend-api/codex",
                         agent=None, _explicit_provider=None, _explicit_reasoning_config=None,
                         reasoning_config=persistent_config())
    tried: list = []
    monkeypatch.setattr(stub, "_resolve_fallback_runtime", lambda *a, **k: tried.append(a) or None, raising=False)
    monkeypatch.setattr(stub, "_maybe_print_free_tier_available_notice", lambda: None, raising=False)
    with patch("cli._cprint") as out:
        assert not stub._ensure_runtime_credentials()
    assert tried == [] and stub.model == "gpt-6.3-astra" and stub.reasoning_config == persistent_config()
    assert "expired" not in " ".join(str(c) for c in out.call_args_list)  # no exception echo


def test_cli_persistent_credential_warning_goes_to_stderr_only(monkeypatch, capsys):
    """Prism 529579de59d4: in quiet / JSON output modes stdout is machine-readable; the persistent no-fallback
    warning (and the fixed failure line) go to stderr and leave stdout empty."""
    import cli as cli_mod
    from hermes_cli.auth import AuthError

    def fail(**kw):
        raise AuthError(f"expired {SENTINEL_SECRET}")

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", fail)
    stub = object.__new__(cli_mod.HermesCLI)
    stub.__dict__.update(requested_provider="openai-codex", _explicit_api_key=None, _explicit_base_url=None,
                         model="gpt-6.3-astra", provider="openai-codex", api_mode="codex_responses",
                         acp_command=None, acp_args=[], api_key="stub", base_url="https://chatgpt.com/backend-api/codex",
                         agent=None, _explicit_provider=None, _explicit_reasoning_config=None,
                         reasoning_config=persistent_config(), tool_progress_mode="off")
    monkeypatch.setattr(stub, "_resolve_fallback_runtime", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(stub, "_maybe_print_free_tier_available_notice", lambda: None, raising=False)
    assert not stub._ensure_runtime_credentials()
    out = capsys.readouterr()
    assert out.out == ""
    assert "Persistent reasoning" in out.err and "no fallback" in out.err and SENTINEL_SECRET not in out.err


# --- carry-over: /new and /branch never carry the opt-in (Prism 6dcbdcab818a) ------------------------------

def test_manual_reset_drops_persistent_but_keeps_ordinary_effort(tmp_path, monkeypatch):
    import hermes_state
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore

    monkeypatch.setattr(hermes_state, "SessionDB", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db")))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    for rc, expected in ((persistent_config(), None), ({"enabled": True, "effort": "high"},
                                                       {"enabled": True, "effort": "high"})):
        src = SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id=f"c-{bool(expected)}", chat_type="dm")
        entry = store.get_or_create_session(src)
        with store._lock:
            entry.reasoning_override = dict(rc)
            store._save()
        new = store.reset_session(entry.session_key, preserve_route_preferences=True)
        assert new.reasoning_override == expected


@pytest.mark.parametrize("rc, expected", [
    (persistent_config(), None),
    ({"enabled": True, "effort": "high"}, {"enabled": True, "effort": "high"}),
])
def test_branch_drops_persistent_but_keeps_ordinary_effort(rc, expected):
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    states = {"parent": SimpleNamespace(conversation=SimpleNamespace(reasoning_override=dict(rc))),
              "child": SimpleNamespace(conversation=SimpleNamespace(reasoning_override=None))}
    child = SimpleNamespace(reasoning_override=None, model_override_identity=None)
    parent = SimpleNamespace(reasoning_override=dict(rc), model_override_identity=None)
    runner = SimpleNamespace(session_store=SimpleNamespace(entry_for=lambda key: child),
                             _session_state=lambda key: states[key], _pinned_model_choice=lambda key: None)
    GatewaySessionCommandsMixin._branch_inherit_route_overrides(runner, parent, "parent", "child")
    assert child.reasoning_override == expected
    assert states["child"].conversation.reasoning_override == expected
