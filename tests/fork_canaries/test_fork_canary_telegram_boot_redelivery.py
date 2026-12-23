"""Fork canary T01: after a hard kill, a Telegram update that was already answered is not answered again.

Telegram re-sends an update whose offset was never confirmed. ``gateway/telegram_redelivery.py`` (fork-only)
keeps a high-water mark on disk; ``GatewayRunner._is_telegram_boot_redelivered_duplicate`` (gateway/run.py) uses it
from the turn path (gateway/run_turn.py). The shipped tests exercise the decision helpers, so all of them stay
green when the gateway stops asking. Here one gateway answers, a second one boots on the same home, and the same
update arrives again.

RED-proven 2026-12-22 (card t_a0af515e): the method returning False, its call removed, and the boot-time
high-water mark read removed.
"""

import time

import pytest

from tests.fork_canaries._gateway_turn_rig import GatewayBoot


def _checkpoint(boot):
    """The periodic checkpoint (every 30 s) reached the disk before the kill; nothing else is shut down."""
    tracker = getattr(boot.runner, "_tg_redelivery_hwm", None)
    if tracker is not None:  # None = the gateway no longer tracks updates; the second boot shows what that costs
        assert tracker.maybe_checkpoint(force=True)


@pytest.mark.asyncio
async def test_answered_update_redelivered_after_a_kill_runs_no_second_turn(monkeypatch, tmp_path):
    first = GatewayBoot(monkeypatch, tmp_path)
    await first.deliver("what time is it", message_id="500", update_id=1000)
    assert len(first.turns) == 1 and len(first.replies) == 1
    _checkpoint(first)

    second = GatewayBoot(monkeypatch, tmp_path)
    # Past the 120 s no-mark window, so only the high-water mark can recognise the update.
    second.runner._startup_time = time.time() - 3600
    await second.deliver("what time is it", message_id="500", update_id=1000)
    assert second.turns == [] and second.replies == [], "the same Telegram message was answered twice"

    await second.deliver("and now", message_id="501", update_id=1001)
    assert len(second.turns) == 1 and len(second.replies) == 1, "a genuinely new message was swallowed"


@pytest.mark.asyncio
async def test_redelivered_update_that_was_never_answered_still_runs(monkeypatch, tmp_path):
    first = GatewayBoot(monkeypatch, tmp_path)
    await first.deliver("answered", message_id="500", update_id=1000)
    _checkpoint(first)

    second = GatewayBoot(monkeypatch, tmp_path)
    await second.deliver("lost in the kill", message_id="499", update_id=999)
    assert len(second.turns) == 1, "an unanswered message was dropped as a duplicate"
