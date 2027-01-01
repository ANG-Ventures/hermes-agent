"""A chat whose adapter is down at boot: no message a Stop held may start before the owed reply is out.

One gateway stops a chat with five queued messages and is killed. The next answers a fresh ``hello``, settles that
turn as completed and is killed as its send begins, so the ledger owes the reply. Both are real processes. The third
gateway runs here with the real boot and reconnect steps; its chat adapter connects before or after boot.
"""
from pathlib import Path

import pytest

from evals.gateway_queue_switch import replay
from gateway.config import Platform
from tests.gateway.test_chat_reply_order import _chat, _ledger_states
from tests.waiting import async_wait_until

TELEGRAM = Platform.TELEGRAM
HELD = [f'item{i}x' for i in range(5)]


async def _next_message(chat):
    await chat.say('later', chat='42')


async def _recovery_pass(chat):
    """What ``_install_reconnected_adapter`` runs by itself after a late Relay connection."""
    from gateway.session_native_recovery_routes import recover_after_late_connection
    await recover_after_late_connection(chat.runner)


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason='two gateway processes, one after another, on a loaded host')
@pytest.mark.parametrize('late, drains', [(False, _next_message), (True, _next_message), (True, _recovery_pass)],
                         ids=['up-at-boot', 'late-then-next-message', 'late-then-recovery-pass'])
async def test_no_held_message_starts_before_the_owed_reply_is_out(monkeypatch, durable_chat_queue, late, drains):
    from hermes_constants import get_hermes_home
    home = Path(get_hermes_home()).resolve()
    replay.child(home, 'stop')
    replay.child(home, 'hello-send')
    assert _ledger_states() == ['attempting'], 'the killed gateway owes the reply'

    chat = await _chat(monkeypatch)
    runner, adapter, seen = chat.runner, chat.adapter, []
    turn, send = runner._handle_message_with_agent, adapter.send

    async def started(event, *args):
        seen.append(event.text)
        return await turn(event, *args)

    async def sent(chat_id, content, *args, **kwargs):
        result = await send(chat_id, content, *args, **kwargs)
        seen.append(content)
        return result

    async def no_hosted(_runner):
        return None
    monkeypatch.setattr(runner, '_handle_message_with_agent', started)
    monkeypatch.setattr(adapter, 'send', sent)
    monkeypatch.setattr('gateway.session_hosted_service.ensure_hosted_service', no_hosted)
    monkeypatch.setattr(runner, '_schedule_restart_notice_replay', lambda: None)
    runner._running = adapter._running = True
    if late:
        runner.adapters = {}

    # As ``_start_finish_wiring`` boots, and then as the reconnect watcher installs the adapter.
    from gateway.run_runtime import recover_gateway_native_sessions
    await runner._await_startup_boot_sends(planned_restart_notification_pending=False)
    await recover_gateway_native_sessions(runner)
    if late:
        assert not seen and _ledger_states() == ['attempting']
        runner._failed_platforms[TELEGRAM] = {}
        await runner._install_reconnected_adapter(TELEGRAM, adapter)
    await drains(chat)

    await async_wait_until(lambda: set(HELD) <= set(seen), timeout=30, what=f'the five held messages, saw {seen}')
    before = seen[:min(seen.index(text) for text in HELD)]
    assert any(text.endswith('reply to hello') for text in before), (
        f'held messages started with the reply still owed: {seen}, ledger {_ledger_states()}')
