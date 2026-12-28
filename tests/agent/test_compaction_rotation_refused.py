"""``compression.in_place: false`` is refused where it is read (agent init and a local ``/compress``): a compaction
that starts a new session leaves cards, wakes and processes holding a dead session id."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from agent import agent_init_compression_notice as notice
from agent.conversation_compression import compress_context
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.local_recovery_probe import child_env, daemon, rpc, websocket
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.test_session_mutation_compress import SummaryModel
from tests.waiting import async_wait_until

MESSAGES = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(8)]


@pytest.fixture(autouse=True)
def _fresh_process(monkeypatch):
    monkeypatch.setattr(notice, "_rotation_refused_profiles", set())
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")


def _configure(home: Path, compression: dict[str, object]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(yaml.safe_dump({"compression": compression}), encoding="utf-8")


def _agent(store, session_id: str):
    from run_agent import AIAgent

    agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model", quiet_mode=True,
                    persistence=store, session_id=session_id, skip_context_files=True, skip_memory=True)
    agent.context_compressor.compress = lambda messages, **_kw: [
        {"role": "user", "content": "[CONTEXT COMPACTION] summary"}, {"role": "assistant", "content": "recent reply"}]
    return agent


def _refusals(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "compression.in_place" in r.getMessage()]


def test_a_configured_rotation_is_refused_once_and_compacts_in_place(tmp_path, caplog):
    _configure(get_hermes_home(), {"in_place": False})
    store = storage_handle(tmp_path / "store")
    for sid in ("chat-1", "chat-2"):
        seed_session(store, sid, "discord", model="test/model")
        seed_messages(store, sid, *MESSAGES)
        agent = _agent(store, sid)
        compressed, _ = compress_context(agent, list(MESSAGES), approx_tokens=100_000, system_message="sys")
        assert len(compressed) == 2
        assert agent.session_id == sid and agent._last_compaction_in_place is True
    with raw_holder(store)._read_ctx() as conn:
        rows = conn.execute("SELECT id, parent_session_id, end_reason FROM sessions ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("chat-1", None, None), ("chat-2", None, None)]

    [refusal] = _refusals(caplog)
    assert refusal.levelno == logging.ERROR
    assert "'default'" in refusal.getMessage() or "'custom'" in refusal.getMessage()


@pytest.mark.parametrize("compression", [{}, {"in_place": True}], ids=["no-value", "true"])
def test_the_in_place_setting_logs_nothing(tmp_path, caplog, compression):
    _configure(get_hermes_home(), compression)
    assert _agent(storage_handle(tmp_path / "store"), "chat-1").compression_in_place is True
    assert _refusals(caplog) == []


def test_each_profile_a_process_serves_is_named_once(caplog):
    from hermes_cli.profiles import _get_profiles_root

    for name in ("ops", "home", "ops"):
        token = set_hermes_home_override(str(_get_profiles_root() / name))
        try:
            assert notice.refuse_compaction_rotation({"in_place": "false"}) is True
        finally:
            reset_hermes_home_override(token)
    assert [r.args for r in _refusals(caplog)] == [("ops",), ("home",)]


@pytest.mark.slow_test(180, reason="8 turns and 2 compressions against a real daemon: ~30 s on gpu-box")
def test_local_compress_on_a_live_gateway_keeps_the_session_and_logs_one_refusal(tmp_path):
    """CLI, TUI and desktop ``/compress`` is ``session.mutate``, which builds no agent and reads the setting itself."""
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / "state", tmp_path / "user"
    home.mkdir(mode=0o700)
    user.mkdir()
    peer = ThreadingHTTPServer(("127.0.0.1", 0), SummaryModel)
    peer.requests = []
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{peer.server_port}/v1"
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": False, "managed_workers": False},
        "model": {"provider": "custom", "default": "original", "base_url": url},
        "auxiliary": {"title_generation": {"enabled": False},
                      "compression": {"provider": "custom", "model": "summary", "base_url": url}},
        "platform_toolsets": {"cli": []},
        "compression": {"protect_first_n": 1, "protect_last_n": 2, "min_tail_user_messages": 1, "in_place": False}}),
        encoding="utf-8")
    (home / "models_dev_cache.json").write_text(json.dumps({"custom": {"id": "custom", "models": {
        name: {"id": name, "name": name, "limit": {"context": 1000000, "output": 4000}}
        for name in ("original", "summary")}}}), encoding="utf-8")
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY="loopback-only", OPENAI_BASE_URL=url, PYTHONUNBUFFERED="1")

    def rows(sql, *args):
        with closing(sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    async def run(desc):
        async with websocket(home, desc) as ws:
            async def call(method, **params):
                response = await rpc(ws, method, **params)
                assert "result" in response, response
                return response["result"]
            sid = (await call("session.create", source="cli", request_id="owner", toolsets=[], model="original",
                              provider="custom", base_url=url))["session_id"]
            for compress in ("first", "second"):
                for i in range(4):
                    text = f"{compress}_{i}"
                    await call("prompt.submit", session_id=sid, input_id=text, text=text)
                    await async_wait_until(lambda: rows(
                        "SELECT 1 FROM session_admissions WHERE request_id=? AND status='terminal'", text),
                        timeout=30, what=f"{text} terminal")
                state = await call("session.resume", session_id=sid)
                result = await call("session.mutate", session_id=sid, request_id=compress, operation="compress",
                                    payload={}, expected_revision=state["revision"],
                                    expected_generation=state["execution_generation"])
                assert result["target_session_id"] == sid
            return sid

    try:
        with daemon(root, home, env, barrier=False) as (_, desc):
            sid = asyncio.run(run(desc))
    finally:
        peer.shutdown()
        peer.server_close()
    assert rows("SELECT id, end_reason FROM sessions") == [(sid, None)]
    assert rows("SELECT count(*) FROM messages WHERE active=0 AND compacted=1")[0][0] > 0
    log = (home / "logs" / "agent.log").read_text(encoding="utf-8")
    assert log.count("compression.in_place: false in profile") == 1
