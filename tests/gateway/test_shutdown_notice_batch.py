"""The shutdown notices share one bound, so the drain starts soon after "Stopping gateway..." (t_47b12167).

2026-12-26 10:33, default gateway: 24 live turns, one notice after the other at about 0.4 s each. The drain
started 13.9 s into a 50 s watchdog budget and the stop ended 3.1 s before the watchdog.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import HomeChannel, Platform
from gateway.platforms.base import SendResult
from gateway.restart_notice import planned_restart_marker_path
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner

CHATS = [str(1000 + n) for n in range(24)]
HOME_CHAT = "home-42"


class SlowAdapter(RestartTestAdapter):
    """Every send takes 0.4 s, as Discord's did; a chat in ``hung`` never answers, one in ``refused`` fails once."""

    def __init__(self):
        super().__init__()
        self.hung, self.refused, self.delivered = set(), set(), []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        if chat_id in self.hung:
            await asyncio.Event().wait()
        await asyncio.sleep(0.4)  # health: allow HX013 -- the length of a send is what the batch is measured against
        if chat_id in self.refused:
            self.refused.discard(chat_id)
            return SendResult(success=False, error="refused")
        self.delivered.append(chat_id)
        return SendResult(success=True, message_id="1")


async def _stop(monkeypatch, tmp_path, adapter, keys):
    """The real ``stop()`` with a live turn per key; returns (seconds to the drain, what had happened by then)."""
    from gateway import run_exit_backstop as backstop

    for name in ("_exit_deadline", "_kill_deadline"):  # the real stop sets them for the whole process
        monkeypatch.setattr(backstop, name, None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("gateway.drain_control.drain_notification_suppressed", lambda: False)
    monkeypatch.setattr(GatewayRunner, "_post_interrupt_grace_timeout", lambda _self: 0.0)
    runner, _ = make_restart_runner(adapter)
    adapter.disconnect = AsyncMock()
    runner.config.platforms[Platform.TELEGRAM].home_channel = HomeChannel(
        platform=Platform.TELEGRAM, chat_id=HOME_CHAT, name="Family")
    runner._restart_drain_timeout = 0.05
    agents = {key: MagicMock(_session_messages=None) for key in keys}
    runner._running_agents = dict(agents)
    steps, seen = [], {}
    runner._spool_queued_for_restart = AsyncMock(side_effect=lambda: steps.append("spool"))
    mark = GatewayRunner._mark_running_sessions_resume_pending

    async def marks(self, prefix, **kwargs):
        steps.append(prefix)
        return await mark(self, prefix, **kwargs)

    monkeypatch.setattr(GatewayRunner, "_mark_running_sessions_resume_pending", marks)
    drain = runner._drain_active_agents

    async def spy(*args):
        seen.update(at=time.monotonic(), delivered=list(adapter.delivered), steps=list(steps),
                    interrupted=[k for k, agent in agents.items() if agent.interrupt.called])
        return await drain(*args)

    monkeypatch.setattr(runner, "_drain_active_agents", spy)
    started = time.monotonic()
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()
    return seen["at"] - started, seen


def _dm_key(chat_id):
    return f"agent:main:telegram:dm:{chat_id}"


@pytest.mark.asyncio
async def test_24_slow_notices_arrive_before_a_drain_that_starts_within_4_s(monkeypatch, tmp_path):
    adapter = SlowAdapter()
    to_drain, seen = await _stop(monkeypatch, tmp_path, adapter, map(_dm_key, CHATS))

    assert to_drain < 4.0
    assert sorted(seen["delivered"]) == sorted([*CHATS, HOME_CHAT]), "each chat is told once, before its turn is cut"
    assert seen["interrupted"] == []
    assert seen["steps"] == ["spool", "pre-drain mark_resume_pending"]
    assert planned_restart_marker_path().exists(), "the home chat was told goodbye: the next boot owes it an online"


@pytest.mark.asyncio
async def test_a_notice_that_hangs_is_dropped_by_name_and_holds_nobody_up(monkeypatch, tmp_path, caplog):
    adapter = SlowAdapter()
    adapter.hung = {CHATS[0]}
    to_drain, seen = await _stop(monkeypatch, tmp_path, adapter, map(_dm_key, CHATS))

    assert to_drain < 4.0
    assert sorted(seen["delivered"]) == sorted([*CHATS[1:], HOME_CHAT])
    dropped = [r.getMessage() for r in caplog.records if "Shutdown notice dropped" in r.getMessage()]
    assert len(dropped) == 1 and f"telegram:{CHATS[0]}" in dropped[0]


@pytest.mark.asyncio
async def test_two_turns_in_one_chat_get_one_notice_and_a_refused_one_is_retried(monkeypatch, tmp_path):
    """Sending at once must not turn one notice per chat into one per turn, nor lose the second try."""
    adapter = SlowAdapter()
    adapter.refused = {"-200", HOME_CHAT}
    keys = [build_session_key(SessionSource(platform=Platform.TELEGRAM, chat_id=chat, chat_type="group", user_id=user))
            for chat in ("-100", "-200", HOME_CHAT) for user in ("u1", "u2")]
    assert len(set(keys)) == 6, "precondition: one session per user"
    _, seen = await _stop(monkeypatch, tmp_path, adapter, keys)

    assert sorted(seen["delivered"]) == sorted(["-100", "-200", HOME_CHAT])
