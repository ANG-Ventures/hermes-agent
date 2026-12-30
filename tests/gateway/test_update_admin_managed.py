"""``updates.managed: true`` (root config): ``/update`` names the administrator on every route and starts nothing."""
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import Platform
from gateway.platform_registry import PlatformEntry, platform_registry
from tests.gateway.test_api_run_if_busy import _busy_session, _post, _status
from tests.gateway.test_api_unknown_resolution import _AUTH_HEADERS
from tests.gateway.test_update_command import _make_event, _make_runner

SENTENCE = "Updates on this computer are installed by your administrator"


def _root_config(monkeypatch, root, managed=None):
    """*root* as the root home; the process itself runs a named profile that does not carry the key."""
    profile = root / "profiles" / "clinic"
    profile.mkdir(parents=True)
    (root / "config.yaml").write_text("" if managed is None else f"updates:\n  managed: {managed}\n")
    (profile / "config.yaml").write_text("updates:\n  check: false\n")
    monkeypatch.setenv("HERMES_HOME", str(profile))


@pytest.fixture
def update_spawn(tmp_path, monkeypatch):
    """A git checkout ``/update`` would accept, and the spawn it would make."""
    (tmp_path / "project" / ".git").mkdir(parents=True)
    spawn = MagicMock()
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    monkeypatch.setattr("gateway.slash_commands.project_root_str", lambda: str(tmp_path / "project"))
    monkeypatch.setattr("hermes_cli.config.detect_install_method", lambda *_a, **_k: "git")
    monkeypatch.setattr("gateway.slash_commands._spawn_detached_update", spawn)
    # A platform plugin like the clinic's: it does not offer /update.
    monkeypatch.setitem(platform_registry._entries, "irc", PlatformEntry(
        name="irc", label="Staff chat", adapter_factory=MagicMock(), check_fn=lambda: True, allow_update_command=False))
    return spawn


def _runner():
    runner = _make_runner()
    runner._schedule_update_notification_watch = MagicMock()
    return runner


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform("irc"), Platform.WEBHOOK])
async def test_messaging_update_names_the_administrator(platform, tmp_path, monkeypatch, update_spawn):
    _root_config(monkeypatch, tmp_path / "root", managed="true")
    assert await _runner()._handle_update_command(_make_event(platform=platform)) == SENTENCE
    update_spawn.assert_not_called()
    assert not (tmp_path / ".update_pending.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [None, "false"])
async def test_messaging_update_still_starts_by_default(managed, tmp_path, monkeypatch, update_spawn):
    _root_config(monkeypatch, tmp_path / "root", managed=managed)
    assert "Starting Hermes update" in await _runner()._handle_update_command(_make_event())
    update_spawn.assert_called_once()
    refused = await _runner()._handle_update_command(_make_event(platform=Platform("irc")))
    assert "only available from messaging platforms" in refused


@pytest.mark.asyncio
async def test_web_chat_run_is_answered_without_a_turn(tmp_path, monkeypatch):
    """The web chat posts ``/update`` to ``/v1/runs`` as plain text: no turn, and the running one is left alone."""
    env = await _busy_session(tmp_path, monkeypatch)
    try:
        (tmp_path / "config.yaml").write_text("updates:\n  managed: true\n")
        status, run = await _post(env, "interrupt", " /update ")
        assert status == 202
        done = await _status(env, run["run_id"], {"completed", "failed"})
        assert (done["status"], done["output"]) == ("completed", SENTENCE)
        events = await env.client.get(f"/v1/runs/{run['run_id']}/events", headers=_AUTH_HEADERS)
        assert SENTENCE in await events.text()
        assert not env.agent._interrupt_requested
        assert env.seen["texts"] == ["long task"]
    finally:
        await env.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("config", "text"), [("", "/update"), ("updates:\n  managed: true\n", "/update the report")])
async def test_other_web_chat_text_reaches_the_agent(config, text, tmp_path, monkeypatch):
    env = await _busy_session(tmp_path, monkeypatch)
    try:
        (tmp_path / "config.yaml").write_text(config)
        env.release.set()
        _, run = await _post(env, None, text)
        assert (await _status(env, run["run_id"], {"completed", "failed"}))["output"] == f"ACK_{text}"
    finally:
        await env.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_other_api_chat_endpoints_are_answered_without_a_turn(stream, tmp_path, monkeypatch):
    """/v1/chat/completions, /v1/responses and /api/sessions/{id}/chat all run ``_run_agent``."""
    env = await _busy_session(tmp_path, monkeypatch)
    app = web.Application()
    app.router.add_post("/v1/chat/completions", env.adapter._handle_chat_completions)
    try:
        (tmp_path / "config.yaml").write_text("updates:\n  managed: true\n")
        async with TestClient(TestServer(app)) as client:
            reply = await client.post("/v1/chat/completions", headers=_AUTH_HEADERS, json={
                "stream": stream, "messages": [{"role": "user", "content": "/update"}]})
            assert reply.status == 200
            assert SENTENCE in await reply.text()
        assert env.seen["texts"] == ["long task"]
    finally:
        await env.close()
