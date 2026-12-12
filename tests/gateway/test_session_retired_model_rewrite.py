"""A chat whose stored model the registry RETIRED moves to the successor on its next turn (t_fabc3108).

The stored id is rewritten once through ``model_registry.retired_rewrite``, persisted, and announced
with one notice line. A live id, or a retired id with no successor, is never touched.
"""
import json

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore

USER_CONFIG = {"model": {"default": "global-model", "provider": "openrouter"}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    (root / "config").mkdir(parents=True)
    (root / "config" / "model-retired-ids.txt").write_text(
        "old-model cutover=2026-12-01\norphan-model cutover=2026-12-01\n", encoding="utf-8")
    (root / "config" / "model-successors.json").write_text(
        json.dumps({"successors": {"old-model": "new-model"}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    return tmp_path


def _runner(sessions_dir, monkeypatch):
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    store = SessionStore(config=GatewayConfig(), sessions_dir=sessions_dir)
    store._db = None
    runner.session_store = store
    monkeypatch.setattr(runner, "_reresolve_model_override_credentials",
                        lambda identity: {**identity, "api_key": "k", "base_url": "https://example.test/v1"})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs",
                        lambda: {"provider": "openrouter", "api_key": "global"})
    return runner


def _session(runner, model):
    source = SessionSource(platform=Platform.DISCORD, chat_id="123", chat_type="group", user_id="alice")
    entry = runner.session_store.get_or_create_session(source)
    runner.session_store.set_model_override(entry.session_key, {"model": model, "provider": "openrouter"})
    return source, entry.session_key


def _turn(runner, source, key):
    model, _runtime = runner._resolve_session_agent_runtime(
        user_config=USER_CONFIG, source=source, session_key=key)
    # What the turn runner pops for this session (see the preflight test for the real path).
    return model, getattr(runner, "_retired_model_notices", {}).pop(key, None)


def test_retired_stored_id_moves_to_successor_once_with_notice(home, monkeypatch):
    runner = _runner(home / "sessions", monkeypatch)
    source, key = _session(runner, "old-model")
    # A boot rehydrate already warmed the cache with the stored (retired) id.
    runner._session_model_overrides[key] = {"model": "old-model", "provider": "openrouter", "api_key": "k"}

    model, notice = _turn(runner, source, key)
    assert model == "new-model"
    assert notice and "old-model" in str(notice) and "new-model" in str(notice)
    assert runner.session_store.lookup_persisted_route_identity(key).identity["model"] == "new-model"

    model, notice = _turn(runner, source, key)
    assert model == "new-model" and not notice

    # A restarted store reads the successor from disk.
    restarted = _runner(home / "sessions", monkeypatch)
    assert restarted.session_store.lookup_persisted_route_identity(key).identity["model"] == "new-model"


@pytest.mark.parametrize("stored", ["live-model", "orphan-model"])
def test_live_or_successorless_id_is_unchanged(home, monkeypatch, stored):
    runner = _runner(home / "sessions", monkeypatch)
    source, key = _session(runner, stored)

    model, notice = _turn(runner, source, key)
    assert model == stored and not notice
    assert runner.session_store.lookup_persisted_route_identity(key).identity["model"] == stored


def test_entry_only_override_is_rewritten_in_place_without_creating_a_chat_pin(home, monkeypatch):
    """Two topics of one chat, each with a session-only (entry) identity and no chat pin: migrating
    topic A rewrites A's entry only; topic B's model and the absence of a chat pin are unchanged."""
    runner = _runner(home / "sessions", monkeypatch)
    store = runner.session_store
    topics = []
    for thread in ("1", "2"):
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group",
                               user_id="alice", thread_id=thread)
        key = store.get_or_create_session(source).session_key
        store._update_entry(key, lambda e: setattr(
            e, "model_override_identity", {"model": "old-model", "provider": "openrouter"}))
        topics.append((source, key))
    (source_a, key_a), (_source_b, key_b) = topics
    assert store.get_chat_model_pin(key_a) == (False, None)

    model, notice = _turn(runner, source_a, key_a)
    assert model == "new-model" and notice
    assert store.lookup_persisted_route_identity(key_a).identity["model"] == "new-model"
    assert store.lookup_persisted_route_identity(key_b).identity["model"] == "old-model"
    assert store.get_chat_model_pin(key_a) == (False, None)


def test_notice_survives_the_inbound_preflight_and_reaches_the_turn(home, monkeypatch):
    """The gateway resolves the route in the inbound preflight (which performs the rewrite) and again
    in the turn runner; the notice must reach the agent of the turn that runs on the successor."""
    import asyncio
    import types
    from types import SimpleNamespace
    from unittest.mock import patch

    from gateway.run import GatewayRunner
    from gateway.run_turn import GatewayTurnMixin
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext
    from tests.gateway.test_pre_agent_fallback_notice import (
        _RecordingAgent, _runner_with_real_runtime_resolution,
    )

    real = _runner(home / "sessions", monkeypatch)
    source, key = _session(real, "old-model")
    runner = _runner_with_real_runtime_resolution()
    runner.session_store = real.session_store
    runner._session_model_overrides = {}
    runner._pending_one_turn_model_restores = {}
    runner._resolve_session_key_or_none.return_value = key
    for name, owner in (("_persisted_session_route_identity", GatewayRunner),
                        ("_rewrite_retired_session_model", GatewayTurnMixin),
                        ("_hmwa_check_persisted_route", GatewayTurnMixin)):
        setattr(runner, name, types.MethodType(getattr(owner, name), runner))

    def _state(_key):  # the rehydrated override mirrors the persisted identity, as on a live runner
        identity = runner.session_store.lookup_persisted_route_identity(key).identity
        return SimpleNamespace(conversation=SimpleNamespace(model_override={**identity, "api_key": "k"}))
    runner._peek_session_state.side_effect = _state

    ctx = TurnContext(
        source=source, message="hi", history=[], session_id="sid", session_key=key, user_config={},
        AIAgent=_RecordingAgent, resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
        _hooks_ref=SimpleNamespace(loaded_hooks=False),
    )
    with patch("gateway.run._load_gateway_config", return_value={}), \
         patch("gateway.run._resolve_gateway_model", return_value="global-model"), \
         patch("gateway.run._credential_pool_for_provider", return_value=None):
        assert asyncio.run(runner._hmwa_check_persisted_route(source, key)) is None
        result = TurnRunner(runner, ctx).run_sync()

    assert result["final_response"] == "ok"
    agent = ctx.agent_holder[0]
    assert agent.model == "new-model"
    notice = agent._pending_fallback_notice
    assert "old-model was retired; this chat now uses new-model." in (notice if isinstance(notice, list) else [notice])
