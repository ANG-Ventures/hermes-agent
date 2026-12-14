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
    if adapter._restart_gap._inbox_task is not None:
        await adapter._restart_gap._inbox_task


def _run(home, ids, items):
    adapter = _process(home, items)
    asyncio.run(_feed(adapter, ids))
    adapter._restart_gap.flush()  # what disconnect does (off-loop) before the next process starts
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


@pytest.mark.parametrize("content", [None, "", "{not json", "[1, 2]", '{"update_id": "x"}', '{"other": 5}',
                                     '{"update_id": 400}', '{"update_id": 400, "at": "x"}',
                                     '{"update_id": 400, "at": true}', '{"update_id": 400, "at": NaN}'])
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


def test_baseline_older_than_a_week_is_no_baseline(tmp_path, caplog):
    """An upward id jump across a week of silence is a Telegram sequence reset, not loss."""
    import time
    state_path(tmp_path, BOT).write_text(json.dumps({"update_id": 100, "at": time.time() - 8 * 86400}))
    items = []
    with caplog.at_level(logging.WARNING):
        _run(tmp_path, [200, 201], items)
    assert _gap_lines(caplog) == [] and items == []
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 201
    # a baseline inside the week is still compared
    state_path(tmp_path, BOT).write_text(json.dumps({"update_id": 100, "at": time.time() - 6 * 86400}))
    _run(tmp_path, [200], items)
    assert len(items) == 1 and "missed 99 update(s)" in items[0]


def _fake_inbox_lib(root):
    lib = root / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "agent_inbox.py").write_text(
        "from pathlib import Path\n"
        "def inbox_dir(root):\n    return Path(root) / 'inbox'\n"
        "class Inbox:\n"
        "    def __init__(self, d):\n        self.d = Path(d)\n"
        "    def record(self, producer, level, text):\n"
        "        self.d.mkdir(parents=True, exist_ok=True)\n"
        "        (self.d / 'item').write_text(producer)\n"
        "        return {'id': 'i1'}\n")


def test_inbox_library_only_from_home_or_profiles_root(tmp_path):
    from plugins.platforms.telegram.restart_gap import file_inbox_item
    _fake_inbox_lib(tmp_path)
    assert file_inbox_item("x", tmp_path) == "i1"  # the home itself
    assert file_inbox_item("x", tmp_path / "profiles" / "aegis") == "i1"  # root above profiles/<name>
    stray = tmp_path / "elsewhere" / "home"
    stray.mkdir(parents=True)
    assert file_inbox_item("x", stray) is None  # never a library from another ancestor


def test_reset_while_running_after_a_week_reseeds_the_baseline(tmp_path, monkeypatch):
    """A lower id after a week of silence in the SAME process is persisted, so the next restart compares."""
    import plugins.platforms.telegram.restart_gap as rg
    clock = [1_000_000.0]
    monkeypatch.setattr(rg.time, "time", lambda: clock[0])
    items = []
    gap = RestartGapCheck(tmp_path, file_item=lambda text: items.append(text) or "i")
    gap.observe(BOT, 900000000)
    clock[0] += 8 * 86400
    gap.observe(BOT, 100000000)
    gap.observe(BOT, 100000001)
    gap.observe(BOT, 100000002)
    gap.flush()
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 100000002
    nxt = RestartGapCheck(tmp_path, file_item=lambda text: items.append(text) or "i")
    assert nxt.observe(BOT, 100000006) is True  # 100000003..5 dropped across the restart
    assert len(items) == 1 and "missed 3 update(s)" in items[0]


def test_state_writes_are_throttled(tmp_path):
    """A burst of updates is one or two file writes, not one per update."""
    gap = RestartGapCheck(tmp_path, file_item=lambda text: "i")
    for uid in range(1000, 1200):
        gap.observe(BOT, uid)
    writer = gap._writers[str(BOT)]
    writer.wait_idle(timeout=0.5)  # the leading write; the trailing one waits out the interval
    assert writer.writes <= 2
    gap.flush()
    assert json.loads(state_path(tmp_path, BOT).read_text())["update_id"] == 1199
