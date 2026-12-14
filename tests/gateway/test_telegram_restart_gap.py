"""Cross-restart Telegram update-id gap check (t_93be0363).

A gap after a restart produces exactly one record (one agent-log WARNING line + one agent-inbox
item); contiguous ids produce none; a missing or corrupt state file is no baseline, not a gap.
"""

import asyncio
import json
import logging
import sys
from unittest.mock import MagicMock

import pytest


def _ensure_telegram_mock():
    if "telegram" in sys.modules and hasattr(sys.modules["telegram"], "__file__"):
        return
    telegram_mod = MagicMock()
    telegram_mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
    telegram_mod.constants.ParseMode.MARKDOWN_V2 = "MarkdownV2"
    telegram_mod.constants.ChatType.GROUP = "group"
    telegram_mod.constants.ChatType.SUPERGROUP = "supergroup"
    telegram_mod.constants.ChatType.CHANNEL = "channel"
    telegram_mod.constants.ChatType.PRIVATE = "private"
    telegram_mod.error.NetworkError = type("NetworkError", (OSError,), {})
    telegram_mod.error.TimedOut = type("TimedOut", (OSError,), {})
    for name in ("telegram", "telegram.ext", "telegram.constants", "telegram.request"):
        sys.modules.setdefault(name, telegram_mod)


_ensure_telegram_mock()

from gateway.config import PlatformConfig  # noqa: E402
from plugins.platforms.telegram.adapter import TelegramAdapter  # noqa: E402
from plugins.platforms.telegram.restart_gap import RestartGapCheck, state_path  # noqa: E402

BOT = 7001


class _Update:
    def __init__(self, update_id):
        self.update_id = update_id
        self.effective_chat = MagicMock(id=1)
        self.effective_user = MagicMock(id=2)
        self.message = MagicMock()
        for name in ("edited_message", "channel_post", "edited_channel_post", "callback_query",
                     "inline_query", "my_chat_member", "chat_member", "poll", "poll_answer"):
            setattr(self, name, None)


def _process(home, items):
    """One gateway process: an adapter whose bot is BOT, its inbox filings captured in ``items``."""
    adapter = TelegramAdapter.__new__(TelegramAdapter)
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter.platform = MagicMock(value="telegram")
    adapter._intake_last_update_id = None
    adapter._bot = MagicMock(id=BOT)
    adapter._restart_gap = RestartGapCheck(home, file_item=lambda text: items.append(text) or "item1")
    return adapter


async def _feed(adapter, ids):
    for uid in ids:
        await adapter._observe_intake_update(_Update(uid))
    gap = adapter._restart_gap
    for task in (gap._flush, gap._inbox_task):
        if task is not None:
            await task


def _run(home, ids, items):
    adapter = _process(home, items)
    asyncio.run(_feed(adapter, ids))
    return adapter


def _gap_lines(caplog):
    return [r for r in caplog.records if r.levelno >= logging.WARNING
            and "restart gap: bot" in r.getMessage()]


def test_gap_after_restart_records_exactly_once(tmp_path, caplog):
    items = []
    _run(tmp_path, [100, 101, 102], items)
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 102
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        adapter = _run(tmp_path, [106, 107, 110], items)  # restart; 103..105 missing; 108..109 is in-process
    lines = _gap_lines(caplog)
    assert len(lines) == 1
    assert "missed 3 update(s)" in lines[0].getMessage() and str(BOT) in lines[0].getMessage()
    assert len(items) == 1 and adapter._restart_gap.records == 1
    assert f"Telegram bot {BOT} missed 3 update(s)" in items[0]
    assert "last handled 102" in items[0] and "first after restart 106" in items[0]
    assert "restart 20" in items[0]  # the restart time is named
    assert f"-# fault=telegram-restart-gap-{BOT}-106" in items[0]
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 110


def test_contiguous_ids_across_restart_record_nothing(tmp_path, caplog):
    items = []
    _run(tmp_path, [100, 101], items)
    with caplog.at_level(logging.WARNING):
        adapter = _run(tmp_path, [102, 103], items)
        _run(tmp_path, [103, 104], items)  # a redelivered id after restart is not a gap either
    assert _gap_lines(caplog) == [] and items == [] and adapter._restart_gap.records == 0


@pytest.mark.parametrize("content", [None, "", "{not json", "[1, 2]", '{"update_id": "x"}', '{"other": 5}'])
def test_missing_or_corrupt_state_is_no_baseline(tmp_path, caplog, content):
    if content is not None:
        state_path(tmp_path, BOT).write_text(content)
    items = []
    with caplog.at_level(logging.WARNING):
        adapter = _run(tmp_path, [500, 501], items)
    assert _gap_lines(caplog) == [] and items == [] and adapter._restart_gap.records == 0
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 501  # baseline re-seeded


def test_id_sequence_reset_reseeds_the_baseline(tmp_path):
    """Telegram may restart ids after a week of silence: the stale high baseline is overwritten."""
    items = []
    _run(tmp_path, [9000], items)
    _run(tmp_path, [10, 11], items)
    assert items == []
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 11
    _run(tmp_path, [12], items)
    assert items == []
