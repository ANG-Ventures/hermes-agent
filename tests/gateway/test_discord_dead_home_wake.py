"""A wake whose session's home Discord channel is known deleted runs no turn (t_9aadce69).

Measured 12-06: 411 replies written by sessions homed to deleted channels went nowhere; one channel
took ~80 full model turns a day. The wake now appends one record line and files/folds one
agent-inbox item per dead channel per day; nothing is posted to Discord, no subscription is touched,
and a failed record or inbox call runs the turn as before.
"""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource

from tests.gateway.test_discord_dead_channel_cache import _ensure_discord_mock
from tests.gateway.test_goal_idle_wake_gateway import _Adapter, _drain, rig  # noqa: F401  (fixture)
from hermes_cli.goals import manager as goals

_ensure_discord_mock()

from plugins.platforms.discord.adapter import DiscordAdapter  # noqa: E402
from gateway import dead_home_wake as dhw  # noqa: E402

DEAD = "1566981483095261244"
DEAD_THREAD = "1558761637211803680"
LIVE = "1480525090331561984"


def _adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv(dhw.KILL_SWITCH_ENV, raising=False)
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = SimpleNamespace(get_channel=MagicMock(return_value=None),
                                      fetch_channel=AsyncMock(return_value=None))
    adapter._dead_channels.mark(DEAD)
    adapter._dead_channels.mark(DEAD_THREAD)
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
    monkeypatch.setattr(dhw, "file_channel_item", lambda chan, key, now=None: filed.append((chan, key)) or "item-1")
    return adapter, sent, turns, filed


def _wake(chat=DEAD, card="t_7672bd3b", kind="kanban", internal=True, thread=None, meta=None):
    # Real shapes: a group sub source is chat_id=<channel>; a thread sub source is
    # chat_id=<parent>, thread_id=<thread> (kanban_watchers_notifier).
    src = SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="thread" if thread else "group",
                        user_id="117431298246705156", thread_id=thread)
    return MessageEvent(text="[kanban] card moved", message_type=MessageType.TEXT, source=src,
                        internal=internal, wake_kind=kind,
                        metadata=meta if meta is not None else ({"card_id": card} if card else {}))


def _records(tmp_path):
    p = tmp_path / "gateway" / dhw.RECORD_FILENAME
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


# 1. Detect ---------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_wake_into_dead_group_channel_runs_no_turn(monkeypatch, tmp_path):
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    ev = _wake()
    await adapter.handle_message(ev)
    assert turns == [] and sent == []
    assert ev._gateway_accepted is True and ev._dead_home_diverted is True
    assert len(filed) == 1 and filed[0][0] == DEAD
    assert filed[0][1].startswith("agent:main:discord:group:" + DEAD)


@pytest.mark.asyncio
async def test_dead_thread_under_live_parent_is_detected(monkeypatch, tmp_path):
    """Prism fa3a1a4b3e19: the thread id is in source.thread_id (there is no source.session_id)."""
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake(chat=LIVE, thread=DEAD_THREAD))
    assert turns == [] and sent == []
    assert [r["channel"] for r in _records(tmp_path)] == [DEAD_THREAD]


@pytest.mark.asyncio
async def test_live_channel_live_thread_and_native_messages_still_run(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake(chat=LIVE))
    await adapter.handle_message(_wake(chat=LIVE, thread="1480525090331561999"))
    await adapter.handle_message(_wake(internal=False))
    assert len(turns) == 3 and sent == [] and _records(tmp_path) == []


@pytest.mark.asyncio
async def test_kill_switch_restores_the_turn(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    monkeypatch.setenv(dhw.KILL_SWITCH_ENV, "run")
    await adapter.handle_message(_wake())
    assert len(turns) == 1 and _records(tmp_path) == []


# 2. Act ------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_every_diverted_wake_appends_one_record_line(monkeypatch, tmp_path):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    await adapter.handle_message(_wake())
    await adapter.handle_message(_wake(card=None, kind="loop"))
    rows = _records(tmp_path)
    assert len(rows) == 2 and turns == []
    assert rows[0]["session_key"].startswith("agent:main:discord:group:" + DEAD)
    assert rows[0]["channel"] == DEAD and rows[0]["cards"] == ["t_7672bd3b"]
    assert rows[1]["cards"] == [] and rows[1]["wake_kind"] == "loop"


@pytest.mark.asyncio
async def test_batched_owner_wake_records_every_card(monkeypatch, tmp_path):
    """Prism 0663e1987372: a multi-card wake carries its cards only in kanban_wake_cards."""
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)
    ev = _wake(meta={"kanban_owner_wake": True,
                     "kanban_wake_cards": [{"board": "default", "task_id": t}
                                           for t in ("t_11111111", "t_22222222", "t_33333333")]})
    await adapter.handle_message(ev)
    assert turns == [] and ev._gateway_accepted is True
    assert _records(tmp_path)[0]["cards"] == ["t_11111111", "t_22222222", "t_33333333"]


def _stores(tmp_path, tasks, subs, sessions):
    kdb, sdb = tmp_path / "kanban.db", tmp_path / "state.db"
    c = sqlite3.connect(kdb)
    c.executescript("create table tasks(id text, status text, title text, session_id text);"
                    "create table kanban_notify_subs(task_id text, platform text, chat_id text, thread_id text);")
    c.executemany("insert into tasks values(?,?,?,?)", tasks)
    c.executemany("insert into kanban_notify_subs values(?,?,?,?)", subs)
    c.commit()
    c.close()
    c = sqlite3.connect(sdb)
    c.execute("create table sessions(id text, source text, chat_id text, thread_id text, session_key text)")
    c.executemany("insert into sessions values(?,?,?,?,?)", sessions)
    c.commit()
    c.close()
    return kdb, sdb


def test_inventory_finds_cards_by_session_id_session_key_and_notify_sub(monkeypatch, tmp_path):
    """Prism 091e0836e708: gateway-created cards carry the session KEY in tasks.session_id."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key = "agent:main:discord:group:" + DEAD
    kdb, sdb = _stores(
        tmp_path,
        tasks=[("t_a", "review", "by id", "s1"), ("t_b", "done", "closed", "s1"),
               ("t_c", "todo", "by sub", "sX"), ("t_d", "ready", "elsewhere", "sY"),
               ("t_k", "ready", "by key", key)],
        subs=[("t_c", "discord", DEAD, ""), ("t_b", "discord", DEAD, "")],
        sessions=[("s1", "discord", DEAD, None, key)])
    cards = dhw.open_cards_for_channel(DEAD, kanban_dbs=[("default", kdb)], state_db=sdb)
    assert [c[1] for c in cards] == ["t_a", "t_c", "t_k"]
    text = dhw.channel_item_text(DEAD, key, cards, fault="dead-channel-x")
    assert "t_a" in text and "t_k" in text and "t_d" not in text and "-# fault=dead-channel-x" in text


def test_inbox_fault_key_is_one_per_channel_per_day(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    recorded = []

    class _Inbox:
        def __init__(self, d):
            pass

        def record(self, producer, sev, text):
            recorded.append(text)
            return {"id": "i1"}

    lib = SimpleNamespace(stamp_key=lambda k: k, Inbox=_Inbox, inbox_dir=lambda r: r)
    monkeypatch.setattr("cron.fork_ext.alerts_audience_gate._fleet_root", lambda h: tmp_path)
    monkeypatch.setattr("cron.fork_ext.alerts_audience_gate._load_lib", lambda r: lib)
    monkeypatch.setattr(dhw, "open_cards_for_channel", lambda d: [])
    day = 1796600000.0
    for now in (day, day + 60, day + 86400):
        assert dhw.file_channel_item(DEAD, "k", now=now) == "i1"
    faults = [line for t in recorded for line in t.splitlines() if line.startswith("-# fault=")]
    assert faults[0] == faults[1] != faults[2] and DEAD in faults[0]


def test_inventory_covers_every_active_board_and_names_it(monkeypatch, tmp_path):
    """Prism 1b7f0fa8e41d (r2): the owner-wake producer batches cards across boards; the inbox
    inventory must read every active board store, and say which board each card is on."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    kdb_a, sdb = _stores(tmp_path / "a", tasks=[("t_def", "ready", "on default", "s1")], subs=[],
                         sessions=[("s1", "discord", DEAD, None, "k")])
    kdb_b, _ = _stores(tmp_path / "b", tasks=[("t_named", "todo", "on named", "sZ")],
                       subs=[("t_named", "discord", DEAD, "")], sessions=[])
    cards = dhw.open_cards_for_channel(DEAD, kanban_dbs=[("default", kdb_a), ("fleet-shop", kdb_b)],
                                       state_db=sdb)
    assert [(c[0], c[1]) for c in cards] == [("default", "t_def"), ("fleet-shop", "t_named")]
    text = dhw.channel_item_text(DEAD, "k", cards, fault="f")
    assert "fleet-shop" in text and "t_named" in text and "2 open card(s)" in text


def test_board_stores_lists_active_boards_and_skips_delegations(monkeypatch):
    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kb, "list_boards", lambda include_archived=True: [
        {"slug": "default", "db_path": "/x/default.db"}, {"slug": "fleet-shop", "db_path": "/x/fs.db"},
        {"slug": "delegations", "db_path": "/x/d.db"}])
    assert [s for s, _ in dhw.board_stores()] == ["default", "fleet-shop"]


# 3. Accept only after the durable write; fail open --------------------------------------------------

@pytest.mark.asyncio
async def test_record_write_failure_runs_the_turn(monkeypatch, tmp_path):
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)

    def _boom(row):
        raise OSError("disk full")

    monkeypatch.setattr(dhw, "append_record", _boom)
    ev = _wake()
    await adapter.handle_message(ev)
    assert len(turns) == 1 and sent == [] and not getattr(ev, "_dead_home_diverted", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("inbox", ["raises", "none"])
async def test_inbox_failure_runs_the_turn(monkeypatch, tmp_path, inbox):
    adapter, sent, turns, _ = _adapter(monkeypatch, tmp_path)

    def _fail(chan, key, now=None):
        if inbox == "raises":
            raise RuntimeError("inbox locked")
        return None

    monkeypatch.setattr(dhw, "file_channel_item", _fail)
    ev = _wake()
    await adapter.handle_message(ev)
    assert len(turns) == 1 and sent == [] and not getattr(ev, "_dead_home_diverted", False)


@pytest.mark.asyncio
async def test_diverted_loop_tick_is_released(rig):
    """Prism d1819b68e38d: fire_tick marks awaiting_response; a diverted tick runs no turn, so the
    loop driver must settle it (else every later scan skips the loop forever)."""
    from hermes_cli import loops

    runner, adapter, received, key = rig

    async def _diverting_handle(event):  # what the Discord adapter does for a dead home
        event._dead_home_diverted = True
        event._gateway_accepted = True

    adapter.handle_message = _diverting_handle
    sid = "loop-sess"
    runner._adapters_for_profile = lambda profile: {Platform.DISCORD: adapter}
    runner._build_process_event_source = lambda evt: runner.session_store.list_sessions()[0].origin
    runner._session_key_for_source = lambda source: key
    runner._stop_latched = lambda k: False
    runner._is_user_authorized_for_source = lambda source: True  # the loop's sender is still allowed

    def _arm():
        mgr = loops.LoopManager(session_id=sid)
        mgr.set("poll CI", interval_seconds=300, route={"platform": "discord", "chat_id": DEAD})
        mgr.state.next_due_at = time.time() - 1
        loops.save_loop(sid, mgr.state)
        return loops.load_loop(sid)

    state = await asyncio.to_thread(_arm)
    await runner._loop_wakeup_fire_one(sid, state, time.time(), set())
    after = await asyncio.to_thread(loops.load_loop, sid)
    assert after.awaiting_response is False and after.ticks_fired == 1
    assert after.next_due_at > time.time()


def test_short_write_is_completed_before_the_wake_is_accepted(monkeypatch, tmp_path):
    """Prism f996b3e6977a: os.write may persist fewer bytes than asked without raising."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    real_write = dhw.os.write
    calls = []

    def _short(fd, data):
        calls.append(len(data))
        return real_write(fd, bytes(data[:-1]) if len(calls) == 1 else bytes(data))

    monkeypatch.setattr(dhw.os, "write", _short)
    dhw.append_record({"n": 1})
    dhw.append_record({"n": 2})
    assert [r["n"] for r in _records(tmp_path)] == [1, 2]


def test_interrupted_append_leaves_no_torn_prefix(monkeypatch, tmp_path):
    """Prism f996b3e6977a (r3): a write that persists a prefix and then raises must not leave the
    prefix behind, or the next accepted record is glued onto it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    dhw.append_record({"n": 1})
    real_write = dhw.os.write
    calls = []

    def _torn(fd, data):
        calls.append(1)
        if len(calls) == 1:
            return real_write(fd, bytes(data[:5]))
        raise OSError("disk full")

    monkeypatch.setattr(dhw.os, "write", _torn)
    with pytest.raises(OSError):
        dhw.append_record({"n": 2})
    monkeypatch.setattr(dhw.os, "write", real_write)
    dhw.append_record({"n": 3})
    assert [r["n"] for r in _records(tmp_path)] == [1, 3]


def test_zero_byte_write_raises_so_the_turn_runs(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(dhw.os, "write", lambda fd, data: 0)
    with pytest.raises(OSError):
        dhw.append_record({"n": 1})


@pytest.mark.asyncio
async def test_wake_that_absorbed_a_person_message_still_runs(monkeypatch, tmp_path):
    """Prism d1819b68e38d (r2): a queued wake that absorbed a person's text keeps internal=True;
    diverting it would drop the person's input (and restart replay deletes the spool)."""
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    ev = _wake()
    ev._absorbed_person_input = True
    await adapter.handle_message(ev)
    assert len(turns) == 1 and filed == [] and _records(tmp_path) == []


@pytest.mark.asyncio
async def test_diverted_goal_idle_wake_is_not_refunded(rig):
    """Prism d33be5daf3a9: a refunded diverted check-in stays due and re-fires every 15 s scan
    (one record line + inbox fold each); the diverted wake spends the check-in."""
    runner, adapter, received, key = rig

    async def _diverting_handle(event):  # what the Discord adapter does for a dead home
        event._dead_home_diverted = True
        event._gateway_accepted = True

    adapter.handle_message = _diverting_handle

    def _quiet_due():
        mgr = goals.GoalManager("goal-sess")
        mgr.set("g")
        mgr.state.created_at = mgr.state.last_turn_at = time.time() - 31 * 60
        mgr._save()

    await asyncio.to_thread(_quiet_due)
    entry = runner.session_store.list_sessions()[0]
    await runner._goal_idle_wake_one(entry, 30, 3)
    state = await asyncio.to_thread(goals.load_goal, "goal-sess")
    assert state.idle_wakes == 1 and state.last_idle_wake_at > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cards", [5, "t_x", [None, 3]])
async def test_malformed_wake_cards_run_the_turn(monkeypatch, tmp_path, cards):
    """Reader R2: a non-list ``kanban_wake_cards`` raised TypeError out of handle_message. Nothing in
    the dead-home path may raise into wake handling; a malformed wake fails open to the turn."""
    from gateway.kanban_wake_freshness import META_KEY

    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    ev = _wake(meta={META_KEY: cards})
    await adapter.handle_message(ev)
    diverted = getattr(ev, "_dead_home_diverted", False)
    assert diverted or len(turns) == 1  # never raises; either recorded cleanly or the turn runs
    if not diverted:
        assert _records(tmp_path) == []


@pytest.mark.asyncio
async def test_dead_home_check_error_runs_the_turn(monkeypatch, tmp_path):
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    monkeypatch.setattr(dhw, "dead_home_of", MagicMock(side_effect=RuntimeError("boom")))
    await adapter.handle_message(_wake())
    assert len(turns) == 1 and filed == []
