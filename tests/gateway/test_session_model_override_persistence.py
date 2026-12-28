"""A chat's /model choice must survive gateway restarts (#3659 salvage).

The choice is one row in the chat pin store: model, provider and api_mode, never a credential or an
endpoint. A turn after a restart resolves both from the provider's config.
"""
import pathlib
from unittest.mock import patch

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import (
    SessionSource,
    SessionStore,
)

OVERRIDE = {
    "model": "gpt-5o",
    "provider": "openai",
    "api_key": "sk-SUPER-SECRET-do-not-persist",
    "base_url": "https://api.openai.example/v1",
    "api_mode": "responses",
}


def _make_source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )


@pytest.fixture
def store_factory(tmp_path, monkeypatch):
    """Build SessionStores over a shared sessions dir, without SQLite."""

    def _raise(*args, **kwargs):
        raise RuntimeError("SQLite disabled in test")

    import persistence_assembly

    monkeypatch.setattr(persistence_assembly, "open_persistence", _raise)

    def _make() -> SessionStore:
        store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
        assert store.persistence is None
        return store

    return _make


def test_override_persists_and_survives_restart(store_factory, tmp_path):
    store = store_factory()
    entry = store.get_or_create_session(_make_source())
    session_key = entry.session_key

    store.set_model_override(session_key, OVERRIDE)

    # Simulated restart: a brand-new store instance reads the same dir.
    store2 = store_factory()
    persisted = store2.get_model_override(session_key)
    assert persisted == {"model": "gpt-5o", "provider": "openai", "api_mode": "responses"}
    for path in filter(pathlib.Path.is_file, tmp_path.rglob("*")):
        assert b"sk-SUP" not in path.read_bytes(), path.name


def _make_runner(store):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._session_model_overrides = {}
    runner.session_store = store
    return runner


def test_a_turn_after_restart_runs_the_pin_on_live_credentials(store_factory):
    store = store_factory()
    session_key = store.get_or_create_session(_make_source()).session_key
    store.set_model_override(session_key, OVERRIDE)

    runner = _make_runner(store_factory())
    resolved = {
        "model": "gpt-5o",
        "api_key": "fresh-login",
        "api_mode": "responses",
        "base_url": "https://api.openai.example/v1",
        "provider": "openai",
        "requested_provider": "custom:chatgpt-tier",
        "capabilities": {"openai_native_compaction": True},
        "max_tokens": 32_768,
    }
    with patch.object(runner, "_reresolve_model_override_credentials", side_effect=lambda pin: dict(resolved)):
        model, runtime = runner._resolve_session_agent_runtime(
            session_key=session_key, user_config={"model": {"default": "global-model"}})
        assert model == "gpt-5o"
        for key in resolved.keys() - {"model"}:
            assert runtime[key] == resolved[key], key
        route = runner._resolve_turn_agent_config("", model, runtime)
        assert route["runtime"]["capabilities"] == {"openai_native_compaction": True}
        # Nothing is kept: a rotated key reaches the very next turn.
        assert runner._held_model_override(session_key) is None
        resolved["api_key"] = "rotated-login"
        _, runtime = runner._resolve_session_agent_runtime(
            session_key=session_key, user_config={"model": {"default": "global-model"}})
        assert runtime["api_key"] == "rotated-login"


def _switch_result(**fields):
    """A ``ModelSwitchResult`` as ``switch_model`` returns it — the fork re-resolves a persisted route
    identity through ``_reresolve_model_override_credentials`` -> ``switch_model`` (never through the
    legacy ``_resolve_runtime_agent_kwargs_for_provider`` path, which is for identity-less stores)."""
    from hermes_cli.model_switch import ModelSwitchResult
    return ModelSwitchResult(success=True, **fields)


def test_llamacpp_pin_follows_live_managed_port(store_factory):
    """The managed llama.cpp supervisor may come back on an ephemeral port (18434 busy). The persisted
    loopback URL is a snapshot of the previous boot, so rehydration must take the live endpoint."""
    store = store_factory()
    session_key = store.get_or_create_session(_make_source()).session_key
    store.set_model_override(session_key, {
        "model": "Local.Model-Q4_K_M", "provider": "llamacpp", "base_url": "http://127.0.0.1:51489/v1"})

    runner = _make_runner(store_factory())
    with patch(
        "hermes_cli.model_switch.switch_model",
        return_value=_switch_result(new_model="Local.Model-Q4_K_M", target_provider="llamacpp",
                                    api_key="local-key", base_url="http://127.0.0.1:18434/v1"),
    ):
        _, override = runner._resolve_session_agent_runtime(
            session_key=session_key, user_config={"model": {"default": "global-model"}})

    assert override["base_url"] == "http://127.0.0.1:18434/v1"
    assert override["api_key"] == "local-key"


def test_opencode_pin_takes_the_relay_url_of_its_rederived_wire(store_factory):
    """api_mode is re-resolved from the target model, so a relay URL persisted by an older build for the
    previous wire (/v1-stripped for anthropic_messages) must be healed to match, not kept verbatim (#96066)."""
    store = store_factory()
    session_key = store.get_or_create_session(_make_source()).session_key
    store.set_model_override(session_key, {
        "model": "deepseek-v4-flash-vision-exp", "provider": "opencode-go", "base_url": "https://opencode.ai/zen/go"})

    runner = _make_runner(store_factory())
    with patch(
        "hermes_cli.model_switch.switch_model",
        return_value=_switch_result(new_model="deepseek-v4-flash-vision-exp", target_provider="opencode-go",
                                    api_key="go-key", api_mode="chat_completions",
                                    base_url="https://opencode.ai/zen/go/v1"),
    ):
        _, override = runner._resolve_session_agent_runtime(
            session_key=session_key, user_config={"model": {"default": "global-model"}})

    assert (override["api_mode"], override["base_url"]) == ("chat_completions", "https://opencode.ai/zen/go/v1")


@pytest.mark.parametrize("codex_on_turn", ["recovers", "still_unavailable"])
def test_codex_override_never_runs_on_the_default_providers_endpoint(store_factory, codex_on_turn):
    """A persisted openai-codex override whose credentials fail to re-resolve used to be layered over the
    DEFAULT provider's runtime (Nous URL + Nous key + chat_completions). The turn runs on ONE coherent
    route: the override's own provider when it resolves; otherwise the fork FAILS CLOSED — the
    preference is preserved and ``SessionRouteUnavailableError`` is raised (never a silent fallback to
    the default provider; see test_session_model_reset.py ``credentials-unavailable``)."""
    from gateway.run import SessionRouteUnavailableError

    store = store_factory()
    session_key = store.get_or_create_session(_make_source()).session_key
    store.set_model_override(session_key, {"model": "gpt-6-luna-900k", "provider": "openai-codex",
                                           "base_url": "https://inference-api.nousresearch.com/v1"})
    runner = _make_runner(store_factory())
    codex = {"provider": "openai-codex", "api_key": "codex-tok", "api_mode": "codex_responses",
             "base_url": "https://chatgpt.com/backend-api/codex"}
    nous = {"provider": "nous", "api_key": "nous-key", "api_mode": "chat_completions",
            "base_url": "https://inference-api.nousresearch.com/v1"}

    def _switch(raw_input, current_provider, current_model, **_kw):
        assert current_provider == "openai-codex"
        if codex_on_turn == "recovers":
            return _switch_result(new_model="gpt-6-luna-900k", target_provider="openai-codex",
                                  api_key="codex-tok", api_mode="codex_responses",
                                  base_url="https://chatgpt.com/backend-api/codex")
        raise RuntimeError("gone")

    user_config = {"model": {"default": "openai/gpt-6-luna", "provider": "nous"}}
    with patch("hermes_cli.model_switch.switch_model", side_effect=_switch), \
         patch("gateway.run._resolve_runtime_agent_kwargs", return_value=dict(nous)) as default_route:
        if codex_on_turn == "recovers":
            model, runtime = runner._resolve_session_agent_runtime(session_key=session_key, user_config=user_config)
            assert (model, {k: runtime[k] for k in codex}) == ("gpt-6-luna-900k", codex)
        else:
            with pytest.raises(SessionRouteUnavailableError):
                runner._resolve_session_agent_runtime(session_key=session_key, user_config=user_config)
            assert session_key in runner._session_model_override_unavailable
    # The default provider's runtime is never consulted for a session that pinned another provider.
    default_route.assert_not_called()
    # The preference is preserved either way.
    assert store_factory().get_model_override(session_key)["provider"] == "openai-codex"
