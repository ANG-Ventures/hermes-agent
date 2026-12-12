"""Policy half of the Telegram offline-backlog contract (no network).

The real-polling half lives in ``tests/plugins/test_telegram_offline_backlog_ptb.py``.
Config precedence: ``extra.drop_pending_on_cold_boot`` explicit true drops the cold-boot queue;
unset or false preserves it. A backlog update (dated before the polling session started) is
stale when it is a command older than ``pending_command_max_age_seconds`` (default 0) or any
other message older than ``pending_message_max_age_seconds`` (default 43200; 0 = no limit).
"""

import time
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


def _adapter(**extra) -> TelegramAdapter:
    return TelegramAdapter(PlatformConfig(enabled=True, token="test-token", extra=extra))


def _update(age_s: float, text: str = "hi", *, edited_age_s: float | None = None, cutoff_age: float = 10):
    from datetime import datetime, timezone

    now = time.time()
    msg = SimpleNamespace(
        date=datetime.fromtimestamp(now - age_s, tz=timezone.utc),
        edit_date=None if edited_age_s is None else datetime.fromtimestamp(now - edited_age_s, tz=timezone.utc),
        text=text, caption=None)
    return SimpleNamespace(update_id=1, effective_message=msg, message=msg), now - cutoff_age


@pytest.mark.parametrize("extra,age,text,edited,stale", [
    ({}, 60, "hello", None, False),                       # offline text inside the window
    ({}, 13 * 3600, "hello", None, True),                 # past the 12 h default
    ({}, 60, "/restart now", None, True),                 # backlog command
    ({}, 5, "/status", None, False),                      # after the cutoff: live, not backlog
    ({"pending_command_max_age_seconds": 120}, 60, "/status", None, False),
    ({"pending_message_max_age_seconds": 30}, 60, "hello", None, True),
    ({"pending_message_max_age_seconds": 0}, 13 * 3600, "hello", None, False),  # 0 = no age limit
    ({}, 13 * 3600, "hello", 5, False),                   # edited after the cutoff: live
])
def test_stale_backlog_policy(extra, age, text, edited, stale):
    adapter = _adapter(**extra)
    update, cutoff = _update(age, text, edited_age_s=edited)
    adapter._backlog_cutoff = cutoff
    assert adapter._stale_backlog_reason(update) is not None if stale else adapter._stale_backlog_reason(update) is None


def test_no_cutoff_means_nothing_is_backlog():
    adapter = _adapter()
    update, _ = _update(13 * 3600, "/restart")
    assert adapter._backlog_cutoff is None
    assert adapter._stale_backlog_reason(update) is None


@pytest.mark.parametrize("value,drop", [(None, False), (True, True), ("true", True), (False, False), ("off", False)])
def test_cold_boot_config_precedence(value, drop):
    adapter = _adapter() if value is None else _adapter(drop_pending_on_cold_boot=value)
    assert adapter._cold_boot_drop_pending(is_reconnect=False) is drop
    assert adapter._cold_boot_drop_pending(is_reconnect=True) is False
