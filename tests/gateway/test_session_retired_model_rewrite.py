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
    notice = runner._pre_agent_fallback_notice
    runner._pre_agent_fallback_notice = None
    return model, notice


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
