"""The LIVE gateway ``/model`` handler stores the slot for a slot's current id (t_fabc3108).

``GatewaySlashCommandsMixin._handle_model_command_locked`` (gateway/slash_commands.py) shadows the
``GatewayModelCommandsMixin`` copy that P6 (t_efde9d1a) taught to canonicalise, so every typed
``/model <id>``, every picker pick (it re-enters as ``/model <id> --provider <lane>``) and every
``session_model`` tool switch stored the literal id: the chats a rollout then had to sweep.
These tests drive the runner's real MRO-resolved handler; only ``switch_model`` is stubbed.
"""
import json
import os
import threading
import types

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from hermes_cli import model_registry
from hermes_cli.model_switch import ModelSwitchResult

SONNET = "claude-sonnet-5-5"
NOTE = f"stored as slot sonnet, currently id {SONNET}"


@pytest.fixture
def env(tmp_path, monkeypatch):
    import gateway.run as gateway_run

    home = tmp_path / ".hermes"
    (home / "config").mkdir(parents=True)
    (home / "config.yaml").write_text("model:\n  default: claude-opus-5-5\n  provider: my-apr\n", encoding="utf-8")
    slots = home / "config" / "model-slots.json"
    slots.write_text(json.dumps({"slots": {"sonnet": SONNET}}), encoding="utf-8")
    st = slots.stat()
    os.utime(slots, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    model_registry.clear_catalog_memo()
    # The lane serves the id (the canonicaliser's lane check), with no network.
    monkeypatch.setattr(model_registry, "resolve",
                        lambda provider, model, **kw: types.SimpleNamespace(ok=True, reason="ok"))
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **kw: ModelSwitchResult(
        success=True, new_model=kw["raw_input"], target_provider="my-apr", api_key="***",
        base_url="http://apr.invalid/v1"))
    monkeypatch.setattr("hermes_cli.model_switch.resolve_persist_behavior", lambda *a, **k: False)
    monkeypatch.setattr("gateway.slash_commands._model_switch_skew_guard", lambda: None)
    monkeypatch.setattr("hermes_cli.context_switch_guard.enrich_model_switch_warnings_for_gateway",
                        lambda *a, **k: None)

    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner._voice_mode = {}
    runner._session_model_overrides = {}
    runner._pending_model_notes = {}
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.Lock()
    runner._session_db = None
    runner._evict_cached_agent = lambda _session_key: None
    runner.session_store = None

    async def _noop(*_a, **_k):
        return None

    runner._announce_model_switch = _noop
    runner._announce_switch = _noop
    runner._switch_reasoning_kwargs = lambda **_k: {}
    calls = []
    agent = types.SimpleNamespace(model="claude-opus-5-5", provider="my-apr", reasoning_config=None,
                                  context_compressor=None, switch_model=lambda **kw: calls.append(kw))
    yield runner, agent, calls
    model_registry.clear_catalog_memo()


async def _model(runner, agent, text):
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="571820863", chat_type="dm", user_id="user-1"))
    key = runner._session_key_for_source(event.source)
    runner._agent_cache[key] = (agent, 0.0)
    reply = await runner._handle_model_command(event)
    return reply, runner._session_model_overrides.get(key, {}).get("model")


@pytest.mark.asyncio
async def test_typed_and_picker_pick_of_a_slot_id_store_the_slot(env):
    runner, agent, calls = env
    reply, stored = await _model(runner, agent, f"/model {SONNET}")
    assert stored == "sonnet", reply
    assert NOTE in reply, reply
    assert calls[-1]["new_model"] == "sonnet"
    # The picker re-enters the handler as ``/model <id> --provider <lane> --session``.
    _, stored = await _model(runner, agent, f"/model {SONNET} --provider my-apr --session")
    assert stored == "sonnet"


@pytest.mark.asyncio
async def test_exact_keeps_the_literal(env):
    runner, agent, _ = env
    reply, stored = await _model(runner, agent, f"/model {SONNET} --exact")
    assert stored == SONNET
    assert NOTE not in (reply or "")
