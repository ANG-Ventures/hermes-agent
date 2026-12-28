"""``compression.in_place: false`` is refused where agent init reads it: a compaction that starts a new session
leaves cards, wakes and processes holding a dead session id."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from agent import agent_init
from agent.conversation_compression import compress_context
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import storage_handle

MESSAGES = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(8)]


@pytest.fixture(autouse=True)
def _fresh_process(monkeypatch):
    monkeypatch.setattr(agent_init, "_rotation_refused_profiles", set())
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
            assert agent_init._refuse_compaction_rotation({"in_place": "false"}) is True
        finally:
            reset_hermes_home_override(token)
    assert [r.args for r in _refusals(caplog)] == [("ops",), ("home",)]
