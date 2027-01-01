from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.run import GatewayRunner
from gateway.session import SessionSource


def _make_source() -> SessionSource:
    return SessionSource(
        platform=Platform.SLACK,
        chat_id="C123",
        chat_type="channel",
        user_id="U123",
        thread_id="111.222",
    )


def _make_runner(extra=None):
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={
            Platform.SLACK: PlatformConfig(enabled=True, token="***", extra=extra or {})
        }
    )
    adapter = MagicMock()
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="public-1"))
    adapter.send_private_notice = AsyncMock(return_value=SendResult(success=True, message_id="private-1"))
    runner.adapters = {Platform.SLACK: adapter}
    return runner, adapter


@pytest.mark.asyncio
async def test_deliver_platform_notice_uses_private_delivery_when_configured():
    runner, adapter = _make_runner(extra={"notice_delivery": "private"})

    await runner._deliver_platform_notice(_make_source(), "hello")

    adapter.send_private_notice.assert_awaited_once_with(
        "C123",
        "U123",
        "hello",
        # user_id rides along since the R3-5 per-turn identity stamp (Slack
        # sources carry their author in thread metadata for the connector's
        # chat.startStream recipient fields). Additive and harmless here.
        metadata={"thread_id": "111.222", "user_id": "U123"},
    )
    adapter.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_sent_notice_leaves_one_log_line_without_its_text(caplog, private, confirmed):
    """t_24fbef58: whether a "Subagent failed" line reached a chat could not be told from the log."""
    runner, adapter = _make_runner(extra={"notice_delivery": "private"} if private else None)
    if not confirmed:
        adapter.send.return_value = adapter.send_private_notice.return_value = SendResult(success=False, error="no")
    with caplog.at_level("INFO"):
        await runner._deliver_platform_notice(_make_source(), "⚠️ Subagent failed: SECRET-GOAL", kind="subagent failed")
    said = "posted" if confirmed else "not confirmed"
    assert [m for m in caplog.messages if "platform notice" in m] == [
        f"platform notice {said}: kind=subagent failed platform=slack chat=C123"]
    assert "SECRET-GOAL" not in caplog.text
    assert adapter.send.await_count == int(not (private and confirmed))
