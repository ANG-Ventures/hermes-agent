"""A stale opt-out cannot bypass the session authority or keep a handler after drain."""
import asyncio
from types import SimpleNamespace

import pytest

from gateway.platforms.base import MessageEvent, MessageType
from gateway.run_runtime import drain_gateway_runtime
from gateway.session import build_session_key
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner, make_restart_source


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    return tmp_path


def _busy_runner(monkeypatch):
    """A runner with a live session authority and one running turn, on the real adapter path."""
    runner, adapter = make_restart_runner(RestartTestAdapter())
    adapter.set_message_handler(runner._handle_message)
    runner.session_authority = SimpleNamespace(hosted_room_service=None)
    runner.chat_queue_in_process = True  # stale attribute from a legacy caller
    runner._busy_input_mode = "queue"
    source = make_restart_source(chat_id="4242")
    key = build_session_key(source)
    adapter._active_sessions[key] = asyncio.Event()
    seen = {"busy": [], "authority": []}
    real_busy = runner._handle_active_session_busy_message

    async def _busy(event, session_key, *a, **k):
        seen["busy"].append(event.text)
        return await real_busy(event, session_key, *a, **k)

    async def _burst(_adapter, event, _session_key):
        seen["authority"].append(event.text)

    adapter.set_busy_session_handler(_busy)
    monkeypatch.setattr("gateway.session_ingress_burst.dispatch_busy_burst", _burst)
    return runner, adapter, source, key, seen


def _text(source, text, message_id):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id=message_id)


@pytest.mark.asyncio
async def test_the_session_authority_takes_it(home, monkeypatch):
    _runner, adapter, source, _key, seen = _busy_runner(monkeypatch)
    await adapter.handle_message(_text(source, "while you work", "m1"))
    assert seen == {"busy": [], "authority": ["while you work"]}

@pytest.mark.asyncio
async def test_the_drain_withdraws_every_handler(home, monkeypatch):
    runner, adapter, *_ = _busy_runner(monkeypatch)
    runner.session_runtime_descriptor = {}
    await drain_gateway_runtime(runner)
    assert adapter._message_handler is None
