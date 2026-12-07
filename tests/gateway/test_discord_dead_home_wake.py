"""A wake whose session's home Discord channel is known deleted runs no turn (t_9aadce69).

Measured 12-06: 411 replies written by sessions homed to deleted channels went nowhere; one channel
took ~80 full model turns a day. The wake now posts one line to #alerts (once per card per day),
files one agent-inbox item per dead channel, and never runs the turn.
"""

import asyncio
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource

from tests.gateway.test_discord_dead_channel_cache import _ensure_discord_mock

_ensure_discord_mock()

from plugins.platforms.discord.adapter import DiscordAdapter  # noqa: E402
from gateway import dead_home_wake as dhw  # noqa: E402

DEAD = "1566981483095261244"
ALERTS = "1480528231286181948"


def _adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_ALERTS_CHANNEL", ALERTS)
    monkeypatch.delenv(dhw.KILL_SWITCH_ENV, raising=False)
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = SimpleNamespace(get_channel=MagicMock(return_value=None),
                                      fetch_channel=AsyncMock(return_value=None))
    adapter._dead_channels.mark(DEAD)
    sent = []

    async def _send(chat_id, content, reply_to=None, metadata=None):
        sent.append((str(chat_id), content))
        return SendResult(success=True, message_id="1")

    adapter.send = _send
    turns = []

    async def _base_handle(self, event):  # the turn path
        turns.append(event)
        event._gateway_accepted = True

    monkeypatch.setattr("gateway.platforms.base.BasePlatformAdapter.handle_message", _base_handle)
    filed = []
    monkeypatch.setattr(dhw, "file_channel_item", lambda chan, key, card=None: filed.append((chan, key, card)))
    return adapter, sent, turns, filed


def _wake(chat=DEAD, card="t_7672bd3b", kind="kanban", internal=True):
    src = SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="group",
                        user_id="117431298246705156")
    return MessageEvent(text="[kanban] card moved", message_type=MessageType.TEXT, source=src,
                        internal=internal, wake_kind=kind,
                        metadata={"card_id": card} if card else {})


@pytest.mark.asyncio
async def test_wake_into_dead_channel_runs_no_turn_and_posts_one_alerts_line(monkeypatch, tmp_path):
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    ev = _wake()
    await adapter.handle_message(ev)
    assert turns == []
    assert ev._gateway_accepted is True
    assert len(sent) == 1 and sent[0][0] == ALERTS
    line = sent[0][1]
    assert DEAD in line and "t_7672bd3b" in line and "agent:main:discord:group:" + DEAD in line
    assert len(line.splitlines()) == 1
    assert filed and filed[0][0] == DEAD


@pytest.mark.asyncio
async def test_same_card_same_day_posts_once_then_counts(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    for _ in range(3):
        ev = _wake()
        await adapter.handle_message(ev)
        assert ev._gateway_accepted is True
    assert turns == [] and len(sent) == 1
    data = json.loads((tmp_path / "gateway" / dhw.LEDGER_FILENAME).read_text())
    assert data["wakes"]["t_7672bd3b"]["held"] == 2
    # A different card in the same dead channel gets its own line.
    await adapter.handle_message(_wake(card="t_5c042e4f"))
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_window_expiry_posts_again(monkeypatch, tmp_path):
    adapter, sent, _, _ = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake())
    led = tmp_path / "gateway" / dhw.LEDGER_FILENAME
    data = json.loads(led.read_text())
    data["wakes"]["t_7672bd3b"]["at"] = time.time() - dhw.WINDOW_S - 5
    led.write_text(json.dumps(data))
    await adapter.handle_message(_wake())
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_cardless_wake_keys_on_channel_and_kind(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake(card=None, kind="watcher"))
    await adapter.handle_message(_wake(card=None, kind="watcher"))
    await adapter.handle_message(_wake(card=None, kind="goal"))
    assert turns == [] and len(sent) == 2
    assert "no card" in sent[0][1]


@pytest.mark.asyncio
async def test_alerts_send_failure_leaves_wake_unaccepted_for_retry(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)

    async def _fail(chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=False, error="boom")

    adapter.send = _fail
    ev = _wake()
    ev._gateway_accepted = False
    await adapter.handle_message(ev)
    assert turns == [] and ev._gateway_accepted is False
    # Not stamped: the retry posts.
    adapter.send = AsyncMock(return_value=SendResult(success=True))
    ev2 = _wake()
    await adapter.handle_message(ev2)
    assert adapter.send.await_count == 1 and ev2._gateway_accepted is True


@pytest.mark.asyncio
async def test_live_channel_and_native_messages_still_run(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake(chat="1480525090331561984"))
    await adapter.handle_message(_wake(internal=False))
    assert len(turns) == 2 and sent == []


@pytest.mark.asyncio
async def test_kill_switch_restores_the_turn(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    monkeypatch.setenv(dhw.KILL_SWITCH_ENV, "run")
    await adapter.handle_message(_wake())
    assert len(turns) == 1 and sent == []


@pytest.mark.asyncio
async def test_inbox_item_once_per_channel_per_day(monkeypatch, tmp_path):
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake())
    await adapter.handle_message(_wake(card="t_5c042e4f"))
    await asyncio.sleep(0)
    assert [f[0] for f in filed] == [DEAD]


def test_channel_item_lists_open_cards(monkeypatch, tmp_path):
    import sqlite3

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kdb = tmp_path / "kanban.db"
    c = sqlite3.connect(kdb)
    c.executescript(
        "create table tasks(id text, status text, title text, session_id text);"
        "create table kanban_notify_subs(task_id text, platform text, chat_id text, thread_id text);"
        "insert into tasks values('t_a','review','A title','s1');"
        "insert into tasks values('t_b','done','B','s1');"
        "insert into tasks values('t_c','todo','C title','sX');"
        "insert into tasks values('t_d','ready','D title','sY');"
        f"insert into kanban_notify_subs values('t_c','discord','{DEAD}','');"
        f"insert into kanban_notify_subs values('t_b','discord','{DEAD}','');")
    c.commit()
    c.close()
    sdb = tmp_path / "state.db"
    c = sqlite3.connect(sdb)
    c.executescript("create table sessions(id text, source text, chat_id text, thread_id text);"
                    f"insert into sessions values('s1','discord','{DEAD}',null);")
    c.commit()
    c.close()
    cards = dhw.open_cards_for_channel(DEAD, kanban_db=kdb, state_db=sdb)
    assert [c[0] for c in cards] == ["t_a", "t_c"]
    text = dhw.channel_item_text(DEAD, "agent:main:discord:group:" + DEAD, cards)
    assert "t_a" in text and "t_c" in text and "t_d" not in text
    assert f"-# fault=" in text
