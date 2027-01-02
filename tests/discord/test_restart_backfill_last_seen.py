"""The reconnect sweep reads each chat forward from the last message this gateway HEARD there, and knows by id
which messages it heard and did not finish.

A gateway that restarted lost what was typed meanwhile whenever the chat held more than 50 messages inside the
look-back, was a DM quiet for 15 minutes, ranked past the 50 most recent chats, was first used while the gateway
was away, or the gateway was away for longer than 15 minutes (38 of 105 typed messages in a 13-kill run). These
tests drive the real sweep on a real session store; the chat doubles answer ``history(after=)`` as Discord does.
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import tests.e2e.conftest  # noqa: F401  # its discord.py double has to be in place before the plugin is imported
import discord
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from plugins.platforms.discord import restart_backfill_seen, restart_backfill_sweep
from plugins.platforms.discord.adapter import _DiscordRestartRecoveryState
from tests.discord.test_restart_backfill import (
    _build_adapter_with_store, _FakeAuthor, _make_msg, _seed_session_for_channel, append_row)

GUILD = SimpleNamespace(id=44444, name="srv", unavailable=False)
PERSON = _FakeAuthor(11111)
BOT = _FakeAuthor(99999, "bot", bot=True)


def _id(seconds_ago: float, n: int = 0) -> int:
    return (int((time.time() - seconds_ago) * 1000 - 1420070400000) << 22) + n


class _Chat:
    """A channel or DM whose ``history`` gives every message after ``after``, oldest first."""

    def __init__(self, chat_id, *, name="general", dm_with=None):
        self.id, self.name, self.reads = chat_id, name, []
        self.guild = None if dm_with else GUILD
        self.recipient = dm_with
        self.messages = []

    @property
    def __class__(self):  # the adapter tells a DM by ``isinstance``
        return discord.DMChannel if self.recipient else _Chat

    def say(self, message_id, content, author=PERSON):
        self.messages.append(_make_msg(message_id, author, self, content=content))
        return self.messages[-1]

    @property
    def last_message_id(self):
        return max((m.id for m in self.messages), default=None)

    def history(self, *, after, oldest_first, limit):
        assert oldest_first is True
        self.reads.append({"after": after.id, "limit": limit})
        rows = sorted((m for m in self.messages if m.id > after.id), key=lambda m: m.id)

        async def _rows():
            for row in rows:
                yield row
        return _rows()


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _restarted(adapter):
    """A new process: the state is read from disk again."""
    adapter._restart_recovery.flush()
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)
    return adapter._restart_recovery


def _client(adapter, chats, *, dms=()):
    """Guild chats are in the client's cache; a DM never is after a start."""
    cached = {int(c.id): c for c in chats}
    by_id = {**cached, **{int(c.id): c for c in dms}}
    opened = []

    async def fetch_channel(chat_id):
        return by_id[int(chat_id)]

    async def create_dm(user):
        opened.append(str(user.id))
        return next(c for c in dms if c.recipient.id == user.id)

    guild = SimpleNamespace(id=GUILD.id, unavailable=False, text_channels=list(chats), voice_channels=[], threads=[])
    adapter._client = SimpleNamespace(
        user=BOT, get_channel=lambda chat_id: cached.get(int(chat_id)), fetch_channel=fetch_channel,
        create_dm=create_dm, guilds=[guild], get_guild=lambda guild_id: guild if int(guild_id) == GUILD.id else None)
    return opened


def _texts(adapter):
    return [m.content for m in adapter._dispatched]


def _finished(state, message):
    """Heard live and done with: a transcript row, or settled without one."""
    state.note_message(message)
    state.settled([message.id])
    return message


def _admits(adapter, *, unless=lambda msg: False):
    """The gateway takes every message, and a command begins at once (``GatewayRunner`` notes that before it acts)."""
    adapter._ready_event.set()

    async def dispatch(msg):
        adapter._dispatched.append(msg)
        if adapter._typed_command(msg):
            await adapter.note_command_starts(SimpleNamespace(message_id=str(msg.id)))
        return not unless(msg)
    adapter._dispatch_incoming_message = dispatch


async def _ran_live(adapter, message):
    """A command heard live that began."""
    adapter._note_heard(message)
    await adapter.note_command_starts(SimpleNamespace(message_id=str(message.id)))


@pytest.mark.asyncio
async def test_a_busy_chat_is_read_past_any_number_of_messages_to_the_one_typed_while_away(home):
    adapter, store, db = _build_adapter_with_store(home)
    chat = _Chat(987100)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    for n in range(130):  # people talking, each seen live and stored
        seen = chat.say(_id(60, n), f"talk {n}")
        adapter._restart_recovery.note_message(seen)
        append_row(db, session_id, role="user", content=seen.content, platform_message_id=str(seen.id))
    chat.say(_id(5), "typed while the gateway was down")
    _restarted(adapter)
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed while the gateway was down"]
    assert chat.reads == [{"after": _id_of(chat, "talk 30"), "limit": None}], \
        "one read, over the last 100 heard: one Discord skipped among them shows only there"


def _id_of(chat, content):
    return next(m.id for m in chat.messages if m.content == content)


@pytest.mark.asyncio
async def test_a_message_older_than_a_day_is_left_out_and_counted_and_a_younger_one_runs(home, caplog):
    adapter, store, db = _build_adapter_with_store(home)
    chat = _Chat(987101)
    _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _finished(adapter._restart_recovery, chat.say(_id(3 * 86400), "seen three days ago"))
    chat.say(_id(2 * 86400), "two days ago, gateway down")
    chat.say(_id(25 * 3600), "/new")
    chat.say(_id(23 * 3600), "23 hours ago, gateway down")
    chat.say(_id(60), "a minute ago, gateway down")
    fresh = _Chat(987140, name="fresh")
    fresh.say(_id(25 * 3600), "first message here, 25 hours ago")
    _restarted(adapter)
    _client(adapter, [chat, fresh])

    with caplog.at_level("WARNING"):
        await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["23 hours ago, gateway down", "a minute ago, gateway down"]
    assert [line.rsplit("left_out_over_24h=", 1)[1] for line in caplog.messages if "PHASE=restart_backfill " in line] == ["3"]


@pytest.mark.asyncio
async def test_a_known_dm_quiet_for_hours_is_read_though_no_dm_is_cached_after_a_start(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987102, dm_with=PERSON)
    _finished(adapter._restart_recovery, dm.say(_id(7200), "two hours ago"))
    dm.say(_id(4), "typed while the gateway was down")
    _restarted(adapter)
    opened = _client(adapter, [], dms=[dm])
    adapter._allowed_user_ids = {str(PERSON.id)}

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed while the gateway was down"]
    assert opened == [], "the entry already names this person's DM"


@pytest.mark.asyncio
async def test_chats_first_used_while_the_gateway_was_away_are_found(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    known, fresh, stale = _Chat(987103), _Chat(987104, name="fresh"), _Chat(987105, name="stale")
    newcomer = _FakeAuthor(22222, "bob")
    first_dm = _Chat(987106, dm_with=newcomer)
    stale.say(_id(86400), "long before the gateway went down")
    _finished(adapter._restart_recovery, known.say(_id(900), "the last message seen anywhere"))
    fresh.say(_id(30), "first message in this channel")
    first_dm.say(_id(20), "first message from this person", author=newcomer)
    _restarted(adapter)
    opened = _client(adapter, [known, fresh, stale], dms=[first_dm])
    adapter._allowed_user_ids = {str(newcomer.id), "*", "a-username"}

    await adapter._backfill_missed_messages()

    assert sorted(_texts(adapter)) == ["first message from this person", "first message in this channel"]
    assert opened == [str(newcomer.id)]
    assert stale.reads == [], "a channel with nothing after the gap began costs no request"

    _restarted(adapter)
    opened = _client(adapter, [known, fresh, stale], dms=[first_dm])
    await adapter._backfill_missed_messages()
    assert opened == [], "the person's DM has an entry now"


@pytest.mark.asyncio
async def test_a_guild_chat_with_nothing_new_costs_no_request_and_an_unfinished_message_costs_one(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    quiet, waiting = _Chat(987107), _Chat(987110, name="waiting")
    _finished(adapter._restart_recovery, quiet.say(_id(10), "answered ten seconds before the gateway stopped"))
    adapter._restart_recovery.note_message(waiting.say(_id(10, 1), "heard, not finished when it stopped"))
    _restarted(adapter)
    _client(adapter, [quiet, waiting])

    await adapter._backfill_missed_messages()

    assert quiet.reads == [] and [read["limit"] for read in waiting.reads] == [1], "one request, for the message"
    assert _texts(adapter) == ["heard, not finished when it stopped"]
    assert adapter._restart_recovery.open_chats()[2] == []


@pytest.mark.asyncio
async def test_an_admitted_message_is_run_by_each_start_until_the_transcript_holds_it_and_a_refused_one_never(home):
    adapter, store, db = _build_adapter_with_store(home)
    chat = _Chat(987108)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _finished(adapter._restart_recovery, chat.say(_id(3600), "seen"))
    chat.say(_id(300), "not for the bot")
    admitted = chat.say(_id(290), "for the bot")
    _admits(adapter, unless=lambda msg: msg is not admitted)
    _restarted(adapter)
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()
    assert _texts(adapter) == ["not for the bot", "for the bot"]

    _restarted(adapter)  # killed before the turn was stored
    await adapter._backfill_missed_messages()
    assert _texts(adapter) == ["not for the bot", "for the bot", "for the bot"]

    append_row(db, session_id, role="user", content="for the bot", platform_message_id=str(admitted.id))
    state = _restarted(adapter)
    await adapter._backfill_missed_messages()
    assert len(adapter._dispatched) == 3 and state.open_chats()[2] == []


@pytest.mark.asyncio
async def test_a_typed_command_runs_once(home):
    """A typed command acts at once and is in no transcript: one heard live is not run again, and one typed while
    the gateway was down runs once, at whatever later start."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987121, dm_with=PERSON)
    await _ran_live(adapter, dm.say(_id(200), f"<@{BOT.id}> /new"))
    adapter._note_heard(dm.say(_id(100), "the last message heard"))
    dm.say(_id(4), "/retry")
    _admits(adapter)
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()
    assert _texts(adapter) == ["the last message heard", "/retry"]

    _restarted(adapter)  # "the last message heard" was admitted and is in no transcript yet: run again
    await adapter._backfill_missed_messages()
    assert _texts(adapter).count("/retry") == 1 and f"<@{BOT.id}> /new" not in _texts(adapter)


@pytest.mark.asyncio
async def test_a_message_still_waiting_when_the_gateway_died_is_run_up_to_15_minutes_after_it_was_typed(home, caplog):
    """Queued behind a long turn, it is in no transcript; what others said after it, in its own channel too, does
    not say it was stored (3 of 3 lost with the queue busy mode). Past 15 minutes it is settled and counted, not
    run: a message this gateway answered or dropped by a path that left it unfinished came back up to a day later
    (14 of 14), where the gateway before this record went back 15 minutes."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm, busy = _Chat(987132, dm_with=PERSON), _Chat(987133)
    state = adapter._restart_recovery
    state.note_message(dm.say(_id(960), "heard sixteen minutes before the start, never run"))
    state.note_message(busy.say(_id(400), "waited 400 s behind a long turn"))
    for n in range(3):
        _finished(state, busy.say(_id(300 - n), f"others talking {n}", author=_FakeAuthor(33333, "eve")))
    _restarted(adapter)
    _client(adapter, [busy], dms=[dm])

    with caplog.at_level("INFO", logger=restart_backfill_sweep.__name__):
        await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["waited 400 s behind a long turn"]
    assert ["unfinished_over_15m=1 " in line for line in caplog.messages if "PHASE=restart_backfill " in line] == [True]
    _restarted(adapter)
    await adapter._backfill_missed_messages()
    assert _texts(adapter).count("heard sixteen minutes before the start, never run") == 0, "settled, not kept"


@pytest.mark.asyncio
async def test_a_message_this_process_still_holds_is_not_given_again_when_discord_starts_a_new_session(home):
    """A DM waiting 20 minutes behind a long turn was given twice (5 of 5)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987147, dm_with=PERSON)
    _admits(adapter)
    await adapter._heard_message(dm.say(_id(1200), "waiting behind a long turn"))
    _client(adapter, [], dms=[dm])
    adapter._restart_recovery.open_gaps(time.time())

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["waiting behind a long turn"]


@pytest.mark.asyncio
async def test_a_message_this_process_holds_is_not_given_again_by_the_adapter_built_to_reconnect(home):
    """The gateway's reconnect builds a new adapter, whose record is read from disk like a new process's."""
    from gateway.platforms.helpers import carry_inbound_dedup

    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987156, dm_with=PERSON)
    _admits(adapter)
    await adapter._heard_message(dm.say(_id(1200), "waiting behind a long turn"))
    retired = SimpleNamespace(_restart_recovery=adapter._restart_recovery)
    _restarted(adapter)
    carry_inbound_dedup(retired, adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["waiting behind a long turn"]


@pytest.mark.asyncio
async def test_a_typed_answer_intake_consumed_is_not_run_by_a_later_start(home):
    """A typed answer to the bot's question, or a typed yes to an approval, leaves no transcript row: it ran again
    as a new request at the next start, hours later (5 of 5)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987148, dm_with=PERSON)
    _admits(adapter)
    _finished(adapter._restart_recovery, dm.say(_id(6 * 3600 + 60), "clean up"))
    answer = dm.say(_id(6 * 3600), "yes")
    await adapter._heard_message(answer)
    adapter.note_inbound_settled(SimpleNamespace(message_id=str(answer.id)))  # the gateway took it as the approval
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["yes"], "run once, when it was heard"


@pytest.mark.asyncio
async def test_a_message_a_gate_refused_live_is_not_run_by_a_later_start(home):
    """A person not on the allow-list writes and is put on it before the next start: his old DM ran then (1 of 1)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987149, dm_with=PERSON)
    _admits(adapter, unless=lambda msg: True)
    await adapter._heard_message(dm.say(_id(6 * 3600), "not on the list"))
    _restarted(adapter)
    _client(adapter, [], dms=[dm])
    _admits(adapter)

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["not on the list"], "given to the gates once, when it was heard"


@pytest.mark.parametrize("outcome", ["SUCCESS", "FAILURE", "CANCELLED"])
@pytest.mark.asyncio
async def test_a_message_is_finished_when_the_transcript_holds_it_not_when_its_handler_returned(home, outcome):
    """A message parked while the gateway starts, or queued behind a turn, has its handler return at once. It was
    recorded as finished there, and a kill before its turn began lost it for good (27 of 36)."""
    from gateway.platforms.event import ProcessingOutcome

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987150)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    parked, stored = chat.say(_id(700), "parked, killed before its turn began"), chat.say(_id(600), "its turn ran")
    for message in (parked, stored):
        await adapter._heard_message(message)
    append_row(db, session_id, role="user", content=stored.content, platform_message_id=str(stored.id))
    for message in (parked, stored):
        await adapter.on_processing_complete(
            SimpleNamespace(message_id=str(message.id), raw_message=message), ProcessingOutcome[outcome])
    _restarted(adapter)  # the kill
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[2:] == ["parked, killed before its turn began"]


@pytest.mark.asyncio
async def test_a_message_merged_into_one_that_waited_is_finished_with_it(home):
    """Two messages that waited behind a long turn ran as one turn, whose row carries the first one's id. No row
    named the second, and a start up to a day later ran it again (main does the same inside its 15 minutes)."""
    from gateway import inbound_record
    from gateway.platforms.event import MessageEvent, ProcessingOutcome

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987160)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    first, second = chat.say(_id(700), "waited behind a long turn"), chat.say(_id(690), "and so did this")
    turn, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m) for m in (first, second))
    for message in (first, second):
        await adapter._heard_message(message)
    inbound_record.mark_merged(turn, joined)  # the queue joins them into one turn
    append_row(db, session_id, role="user", content="both", platform_message_id=str(first.id))
    await adapter.on_processing_complete(turn, ProcessingOutcome.SUCCESS)
    state = _restarted(adapter)
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[2:] == [] and state.open_chats()[2] == []


@pytest.mark.asyncio
async def test_what_a_sweep_read_is_on_disk_when_it_ends(home):
    """The state is written at most every 10 s. A gateway killed sooner than that after each start read the same
    messages again at every start: 786 given again at the 13th start of a kill run, 60 more each time."""
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987163)
    _admits(adapter)
    await adapter._heard_message(chat.say(_id(700), "heard before the kill"))
    adapter._restart_recovery.flush()
    state = adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    state.flush()  # the writer's interval starts here
    chat.say(_id(600), "typed while the gateway was down")
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    on_disk = _DiscordRestartRecoveryState(persist_interval_s=0.0)  # the next process, after a kill right now
    assert on_disk.open_chats()[2][0][1]["c"] == chat.last_message_id


@pytest.mark.parametrize("row_written", [True, False])
@pytest.mark.asyncio
async def test_a_kill_during_a_joined_turn_runs_its_messages_again_only_when_the_turn_left_no_row(home, row_written):
    """The row carries the first message's id. With a row for each other message written as the turn was prepared,
    a kill before the model call lost them (11 of 111); with none, a kill after the row ran them again (6 of 170)."""
    from gateway import inbound_record
    from gateway.platforms.event import MessageEvent

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987162)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    first, second = chat.say(_id(700), "one line"), chat.say(_id(690), "and the next")
    turn, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m) for m in (first, second))
    for message in (first, second):
        await adapter._heard_message(message)
    inbound_record.mark_merged(turn, joined)
    await adapter.on_processing_start(turn)
    if row_written:
        append_row(db, session_id, role="user", content="both", platform_message_id=str(first.id))
    _restarted(adapter)  # the kill, during the turn
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[2:] == ([] if row_written else ["one line", "and the next"])


@pytest.mark.asyncio
async def test_a_dm_steered_into_a_running_turn_is_not_run_again(home):
    """Typed while a turn ran, it was steered into that turn: its row has no message id column, only the steer
    header. The sweep looked for it in a group session a DM does not have and ran it again (1 of 1; main too)."""
    from datetime import datetime

    from agent.prompt_builder import steer_user_row
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionEntry, SessionSource
    from tests.fixtures.storage_seed import seed_session

    adapter, store, db = _build_adapter_with_store(home)
    dm = _Chat(987161, dm_with=PERSON)
    source = adapter.build_source(chat_id=str(dm.id), chat_type="dm", user_id=str(PERSON.id), user_name="alice")
    key = store._generate_session_key(source)
    seed_session(db, "sess-dm", "discord")
    store._entries[key] = SessionEntry(session_key=key, session_id="sess-dm", created_at=datetime.now(),
                                       updated_at=datetime.now(), origin=source)
    _admits(adapter)
    steered = dm.say(_id(600), "and one more thing")
    await adapter._heard_message(steered)
    event = MessageEvent(text=steered.content, message_id=str(steered.id), source=SessionSource(
        platform=Platform.DISCORD, chat_id=str(dm.id), chat_type="dm", user_id=str(PERSON.id), message_id=str(steered.id)))
    row = steer_user_row(GatewayRunner(config=GatewayConfig())._steer_text_with_origin(steered.content, event), agent=None)
    append_row(db, "sess-dm", role="user", content=row["content"], display_kind=row["display_kind"])
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["and one more thing"], "given once, when it was heard"


@pytest.mark.asyncio
async def test_a_message_steered_into_a_turn_is_finished_with_that_turn_and_not_run_after_a_new_conversation(home):
    """Typed while the model worked, it was redirected into the running turn and answered. Its row names it only in
    the steer header, which only its own session's lookup reads: after ``/new`` and a restart it was answered again
    in the new conversation (6 of 6, 16 minutes later; the gateway before this record 0 of 6)."""
    from datetime import datetime

    from agent.prompt_builder import steer_user_row
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent, ProcessingOutcome
    from gateway.run import GatewayRunner
    from gateway.session import SessionEntry, SessionSource
    from tests.fixtures.storage_seed import seed_session

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    dm = _Chat(987164, dm_with=PERSON)
    source = adapter.build_source(chat_id=str(dm.id), chat_type="dm", user_id=str(PERSON.id), user_name="alice")
    key = store._generate_session_key(source)

    def conversation(session_id):
        seed_session(db, session_id, "discord")
        store._entries[key] = SessionEntry(session_key=key, session_id=session_id, created_at=datetime.now(),
                                           updated_at=datetime.now(), origin=source)
    conversation("sess-before")
    _admits(adapter)
    first, steered = dm.say(_id(620), "a long task"), dm.say(_id(600), "and one more thing")
    for message in (first, steered):
        await adapter._heard_message(message)
    turn, event = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m, source=SessionSource(
        platform=Platform.DISCORD, chat_id=str(dm.id), chat_type="dm", user_id=str(PERSON.id), message_id=str(m.id)))
        for m in (first, steered))
    append_row(db, "sess-before", role="user", content=first.content, platform_message_id=str(first.id))
    row = steer_user_row(GatewayRunner(config=GatewayConfig())._steer_text_with_origin(steered.content, event), agent=None)
    append_row(db, "sess-before", role="user", content=row["content"], display_kind=row["display_kind"])
    await adapter.on_processing_complete(turn, ProcessingOutcome.SUCCESS)
    conversation("sess-after")  # /new
    state = _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["a long task", "and one more thing"], "each given once, when it was heard"
    assert state.open_chats()[2] == []


async def _dealt_with_live(adapter, chat):
    """A command and a typed answer intake consumed, both heard live in ``chat``: neither leaves a transcript row."""
    command, answer = chat.say(_id(40), "/new"), chat.say(_id(30), "TYPEDANSWER the blue one")
    await _ran_live(adapter, command)
    adapter._note_heard(answer)
    adapter.note_inbound_settled(SimpleNamespace(message_id=str(answer.id)))


async def _a_start_that_does_not_read(adapter, dm, how):
    """A start with a message typed while away, whose read of the chat fails or never begins; then a command and a
    typed answer are heard live and dealt with, and the process is killed."""
    _finished(adapter._restart_recovery, dm.say(_id(900), "seen"))
    dm.say(_id(300), "typed while the gateway was down")
    state = _restarted(adapter)
    _client(adapter, [], dms=[dm])
    state.open_gaps(time.time())  # Discord's session begins
    if how == "fails":
        history = dm.history

        def refused(**_kwargs):
            raise OSError("400 from Discord")
        dm.history = refused
        await adapter._backfill_missed_messages()
        dm.history = history
        assert _texts(adapter) == []
    await _dealt_with_live(adapter, dm)
    return _restarted(adapter)  # the kill, before any sweep read the chat


@pytest.mark.parametrize("how", ["fails", "is cut"])
@pytest.mark.asyncio
async def test_what_was_dealt_with_live_is_not_run_again_when_the_starts_read_of_the_chat_failed_or_was_cut(home, how):
    """The chat's unread part began before those messages, and the next start ran all of it: quick commands ran a
    second time (6 of 6), a typed answer and a typed yes came back as new requests (2 of 2)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987157, dm_with=PERSON)
    _admits(adapter)
    await _a_start_that_does_not_read(adapter, dm, how)
    dm.say(_id(5), "typed while the gateway was down again")

    for _start in range(2):
        await adapter._backfill_missed_messages()
        state = _restarted(adapter)

    assert _texts(adapter)[:2] == ["typed while the gateway was down", "typed while the gateway was down again"]
    assert not {"/new", "TYPEDANSWER the blue one"} & set(_texts(adapter))
    assert [entry["holes"] for _chat_id, entry in state.open_chats()[2]] == [[(dm.last_message_id, 0)]]


@pytest.mark.parametrize("damage", [
    lambda entry: entry.update(g=1),                       # an earlier format's reading point, set back
    lambda entry: entry.update(r=[[1, 1]]),
    lambda entry: entry.update(r=[[1, entry["c"]]]),
    lambda entry: entry.update(r="junk"),
    lambda entry: entry.pop("r"),
])
@pytest.mark.asyncio
async def test_a_state_file_with_its_reading_point_set_back_does_not_run_what_was_dealt_with_live(home, damage):
    import json

    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987158, dm_with=PERSON)
    _admits(adapter)
    state = await _a_start_that_does_not_read(adapter, dm, "is cut")
    stored = json.loads(state._state_path().read_text())
    damage(stored["seen"]["chats"][str(dm.id)])
    stored["seen"].update(floor=1, first=0)
    state._state_path().write_text(json.dumps(stored))
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)

    await adapter._backfill_missed_messages()

    assert not {"/new", "TYPEDANSWER the blue one"} & set(_texts(adapter))


def test_a_read_that_stopped_part_way_goes_on_from_there_and_not_over_what_was_heard_live(home):
    state = _DiscordRestartRecoveryState(persist_interval_s=0.0)
    seen, read, live, newest = _id(900), _id(500), _id(100), _id(90)
    state.note_seen(987159, seen)
    state.open_gaps(time.time())
    state.note_seen(987159, live)  # heard live before any sweep read the chat
    state.note_seen(987159, newest)
    _generation, _floor, [(_chat_id, entry)] = state.open_chats()
    assert entry["holes"] == [(seen, live)]

    state.read(987159, seen, read)  # a sweep got as far as this message, then the process died
    state.flush()
    _generation, _floor, [(_chat_id, entry)] = _DiscordRestartRecoveryState(persist_interval_s=0.0).open_chats()

    assert entry["holes"] == [(read, live), (newest, 0)]


@pytest.mark.asyncio
async def test_the_first_start_over_a_state_file_without_entries_reads_a_chat_somebody_spoke_in_first(home):
    """The start that installs this code: a live message made the chat's entry and took the chat out of the only
    read that would find what it missed (9 of 9 lost)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987151)
    adapter._restart_recovery.mark_channel_active(str(chat.id))  # all the older state file knows
    chat.say(_id(30), "typed while the gateway was down")
    state = _restarted(adapter)
    _client(adapter, [chat])
    state.open_gaps(time.time())  # Discord's session begins
    state.note_message(chat.say(_id(1), "just talking", author=_FakeAuthor(33333, "eve")))

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed while the gateway was down"]


@pytest.mark.asyncio
async def test_a_command_that_cannot_be_written_down_is_not_run(home):
    """With the state folder not writable, ``restart gateway`` typed while away restarted the gateway at every start."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987152, dm_with=PERSON)
    _finished(adapter._restart_recovery, dm.say(_id(600), "seen"))
    dm.say(_id(4), "/restart")
    state = _restarted(adapter)
    _client(adapter, [], dms=[dm])

    def refuse():
        raise PermissionError("read-only state folder")
    state._writer.flush = refuse

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == []


@pytest.mark.asyncio
async def test_one_start_with_the_clock_three_days_ahead_does_not_stop_later_recovery(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987153)
    _finished(adapter._restart_recovery, chat.say(_id(600), "seen"))
    chat.say(_id(60), "typed before the start with the wrong clock")
    _restarted(adapter)
    _client(adapter, [chat])
    await restart_backfill_sweep.run(adapter, now=time.time() + 3 * 86400)
    assert _texts(adapter) == [], "three days old by that clock"

    chat.say(_id(5), "typed before the next start")
    _restarted(adapter)
    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed before the start with the wrong clock", "typed before the next start"]


def test_a_stored_id_later_than_now_is_read_as_now(home):
    state = _DiscordRestartRecoveryState(persist_interval_s=0.0)
    state.open_gaps(time.time() + 3 * 86400)  # the first connection ever, under a wrong clock
    state.note_seen(987154, _id(-3 * 86400))
    state.flush()

    generation, floor, [(_chat_id, entry)] = _DiscordRestartRecoveryState(persist_interval_s=0.0).open_chats()

    assert max(floor, entry["c"], *entry["holes"][0]) <= _id(-1)


@pytest.mark.asyncio
async def test_recording_a_heard_message_never_stops_its_dispatch(home, monkeypatch):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987155, dm_with=PERSON)
    _admits(adapter)
    reply = dm.say(_id(2), "a reply to a deleted message")
    reply.reference = SimpleNamespace(
        resolved=discord.DeletedReferencedMessage(discord.MessageReference(message_id=1, channel_id=dm.id)))
    await adapter._heard_message(reply)

    monkeypatch.setattr(adapter._restart_recovery, "note_message", lambda message: 1 / 0)
    await adapter._heard_message(dm.say(_id(1), "a shape the note cannot read"))

    assert _texts(adapter) == ["a reply to a deleted message", "a shape the note cannot read"]



@pytest.mark.asyncio
async def test_a_gap_left_open_a_week_ago_is_read_from_a_day_ago_on(home):
    """The holder forgets what it took after 7 days: re-reading that far back would run an answered message."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987122, dm_with=PERSON)
    state = adapter._restart_recovery
    _finished(state, _Chat(987141).say(_id(10), "the last message seen anywhere"))
    state.note_seen(dm.id, _id(8 * 86400 + 60))
    state.open_gaps(time.time())  # a session whose read of this chat never happened
    state.note_message(dm.say(_id(8 * 86400), "heard eight days ago, never finished"))
    dm.say(_id(4), "typed while the gateway was down")
    state = _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed while the gateway was down"]
    assert [read["after"] >= _id(86400 + 60) for read in dm.reads] == [True]
    assert state.open_chats()[2] == []


@pytest.mark.parametrize("text, slash_commands", [("restart gateway", True), ("Please restart the gateway.", True),
                                                  ("!new", False), ("<@99999> !new", False)])
@pytest.mark.asyncio
async def test_a_command_only_intake_recognizes_runs_once(home, text, slash_commands):
    """Heard live it is not run again, typed while the gateway was down it runs once, however many starts follow."""
    adapter, _store, _db = _build_adapter_with_store(home)
    adapter._slash_command_scope = "all" if slash_commands else "none"
    dm = _Chat(987142, dm_with=PERSON)
    await _ran_live(adapter, dm.say(_id(30), text))
    _admits(adapter)
    _client(adapter, [], dms=[dm])
    for _start in range(3):
        _restarted(adapter)
        await adapter._backfill_missed_messages()
    assert _texts(adapter) == []

    dm.say(_id(4), text)
    for _start in range(3):
        _restarted(adapter)
        await adapter._backfill_missed_messages()
    assert _texts(adapter) == [text]


@pytest.mark.asyncio
async def test_a_path_and_an_ordinary_bang_are_messages_not_commands(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987143, dm_with=PERSON)
    for text in ("/etc/hosts looks wrong", "!new"):  # the slash menu is not restricted: ``!new`` is text
        adapter._restart_recovery.note_message(dm.say(_id(30, len(text)), text))
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert sorted(_texts(adapter)) == ["!new", "/etc/hosts looks wrong"]


@pytest.mark.asyncio
async def test_a_command_that_ends_the_process_is_on_disk_before_it_runs(home):
    class _Killed(BaseException):
        pass

    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987144, dm_with=PERSON)
    _finished(adapter._restart_recovery, dm.say(_id(600), "seen"))
    dm.say(_id(4), "/restart")

    async def dispatch(msg):
        adapter._dispatched.append(msg)
        if msg.content == "/restart":
            await adapter.note_command_starts(SimpleNamespace(message_id=str(msg.id)))
            raise _Killed  # the process is gone: nothing after this line is written
        return True
    adapter._dispatch_incoming_message = dispatch
    _restarted(adapter)
    _client(adapter, [], dms=[dm])
    with pytest.raises(_Killed):
        await adapter._backfill_missed_messages()

    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)
    await adapter._backfill_missed_messages()
    assert _texts(adapter).count("/restart") == 1


@pytest.mark.asyncio
async def test_a_command_typed_while_away_runs_though_a_live_message_came_before_the_sweep(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987145, dm_with=PERSON)
    await _ran_live(adapter, dm.say(_id(600), "/status"))
    dm.say(_id(60), "/new")
    state = _restarted(adapter)
    _client(adapter, [], dms=[dm])
    state.open_gaps(time.time())  # Discord's session begins
    state.note_message(dm.say(_id(1), "live, before the sweep"))

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["/new"], "the live message is with this process already"


@pytest.mark.asyncio
async def test_a_command_is_on_disk_as_finished_before_it_acts(home):
    """The batched write comes up to 10 s later: a gateway killed in between ran the command again. Until 2588's
    follow-up this was written when the command was heard, and one killed while it waited never ran (121 of 416)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    state = adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    dm = _Chat(987146, dm_with=PERSON)
    state.note_message(dm.say(_id(60), "the first write is not batched"))
    state.flush()

    command = dm.say(_id(1), "/new")
    adapter._note_heard(command)
    assert state.unfinished_of([command.id]) == [command.id], "heard, and waiting: not finished"

    await adapter.note_command_starts(SimpleNamespace(message_id=str(command.id)))

    after_a_kill = dict(_DiscordRestartRecoveryState(persist_interval_s=3600.0).open_chats()[2])[str(dm.id)]
    assert after_a_kill["c"] == command.id and command.id not in after_a_kill["o"]


def _full_disk():
    raise OSError("no space left on device")


@pytest.mark.parametrize("lane", ["idle", "mid-turn", "plugin, mid-turn"])
@pytest.mark.parametrize("failing", [lambda: False, _full_disk])
@pytest.mark.asyncio
async def test_a_recovered_command_does_not_run_when_its_start_cannot_be_written(home, monkeypatch, caplog, lane, failing):
    """Run, it would run again at the next start: the disk still says unfinished. One typed live runs all the same."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm, ran = _Chat(987171, dm_with=PERSON), []
    text = "/a-plugin" if lane.startswith("plugin") else "/restart"
    _finished(adapter._restart_recovery, dm.say(_id(600), "seen"))
    command = dm.say(_id(20), text)

    async def acts(event, *_rest):
        ran.append(event.message_id)
        return True, "ok", None, None
    monkeypatch.setattr("hermes_cli.plugins.registered_plugin_command", lambda name: name)
    monkeypatch.setattr("hermes_cli.plugins.plugin_command_runs_mid_turn", lambda name: True)
    runner = SimpleNamespace(
        _delivery_adapter_for=lambda source: adapter, _route_stop_epoch=lambda key: 0, _hm_resolve_command=acts,
        _is_deferred_setting=lambda *args: False, _hm_command_acts=lambda event, name: True,
        _slash_access_reply=AsyncMock(return_value=None), _dispatch_busy_slash_command=acts,
        _hm_quick_command=lambda name: (name, None))
    runner._hm_dispatch_plugin_command = AsyncMock(side_effect=lambda event, *_rest: ran.append(event.message_id) or (True, "ok", None))
    runner._hm_busy_plugin_command = GatewayRunner._hm_busy_plugin_command.__get__(runner)
    step = GatewayRunner._hm_dispatch_idle_commands if lane == "idle" else GatewayRunner._hm_busy_slash_or_photo

    async def begins(msg, *, breaks=True):
        state = adapter._restart_recovery
        with monkeypatch.context() as broken:
            if breaks:
                broken.setattr(state, "flush", failing)
            event = MessageEvent(text=msg.content, message_id=str(msg.id), source=SimpleNamespace())
            await step(runner, event, event.source, "key")
        return True
    adapter._dispatch_incoming_message = begins
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert ran == []
    assert [r.levelname for r in caplog.records if str(command.id) in r.getMessage()] == ["WARNING"]

    live = dm.say(_id(1), text)
    adapter._note_heard(live)
    await begins(live)
    assert ran == [str(live.id)]

    adapter._dispatch_incoming_message = lambda msg: begins(msg, breaks=False)
    for _start in range(2):  # the disk takes writes again
        _restarted(adapter)
        await adapter._backfill_missed_messages()
    assert ran == [str(live.id), str(command.id)]


@pytest.mark.parametrize("typed", ["heard live", "while away"])
@pytest.mark.asyncio
async def test_a_command_killed_while_it_waited_runs_once_at_the_next_start(home, typed):
    """Parked while the gateway started or queued behind a turn, it had not run: 121 of 416 were lost, all of them
    written down as finished when they were heard."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987170, dm_with=PERSON)
    _finished(adapter._restart_recovery, dm.say(_id(600), "seen"))
    command = dm.say(_id(20), "/status")
    adapter._ready_event.set()

    async def parks(msg):
        return True  # taken, and still waiting when the process dies
    adapter._dispatch_incoming_message = parks
    if typed == "heard live":
        await adapter._heard_message(command)
    else:
        _restarted(adapter)
        _client(adapter, [], dms=[dm])
        await adapter._backfill_missed_messages()
    _admits(adapter)
    for _start in range(3):
        _restarted(adapter)
        _client(adapter, [], dms=[dm])
        await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["/status"]


@pytest.mark.parametrize("typed", ["heard live", "while away"])
@pytest.mark.parametrize("killed, runs_again", [
    ("before it acts", True), ("as it acts", False), ("by a power cut", False), ("where no boot has a name", False), ("after the clock was set", True),
    ("as the append failed", True)])
@pytest.mark.asyncio
async def test_a_command_counts_as_finished_only_when_it_acts(home, monkeypatch, typed, killed, runs_again):
    """It was on disk as finished 45 to 200 ms before a busy event loop let it act: 11 of 711 were lost to a kill there."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987172, dm_with=PERSON)
    _finished(adapter._restart_recovery, dm.say(_id(600), "seen"))
    command = dm.say(_id(20), "/status")
    adapter._ready_event.set()
    at_the_kill = {}

    async def disk_then_loop(write, *args, _to_thread=asyncio.to_thread):
        result = await _to_thread(write, *args)
        at_the_kill.setdefault("before it acts", _files(home))  # written; the loop has not come back to it yet
        return result

    async def begins(msg):
        with monkeypatch.context() as patched:
            patched.setattr(restart_backfill_sweep.asyncio, "to_thread", disk_then_loop)
            assert await adapter.note_command_starts(SimpleNamespace(message_id=str(msg.id)))
        at_the_kill["as it acts"] = _files(home)
        return True
    adapter._dispatch_incoming_message = begins
    if typed == "heard live":
        await adapter._heard_message(command)
    else:
        _restarted(adapter)
        _client(adapter, [], dms=[dm])
        at_the_kill.clear()
        await adapter._backfill_missed_messages()
        at_the_kill.setdefault("as it acts", None)

    adapter._restart_recovery._writer.wait_idle()
    _put_back(at_the_kill["as it acts" if killed == "as it acts" else "before it acts"])
    if killed == "by a power cut":  # the line that says it began may be lost with the page cache
        monkeypatch.setattr("plugins.platforms.discord.restart_backfill_seen.machine_boot", lambda: "the next boot")
    elif killed == "where no boot has a name":  # Windows: a power cut cannot be told from a kill
        for path in home.rglob("discord_restart_recovery.json"):
            path.write_text(path.read_text().replace(restart_backfill_seen.machine_boot(), ""))
        monkeypatch.setattr("plugins.platforms.discord.restart_backfill_seen.machine_boot", lambda: "")
    elif killed == "after the clock was set":
        monkeypatch.setattr("psutil.boot_time", lambda: time.time() + 1)
    elif killed == "as the append failed":  # the disk took the id and not the end of the line
        next(iter(home.rglob("*.begun"))).write_text(str(command.id))
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    _admits(adapter)
    _client(adapter, [], dms=[dm])
    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["/status"] * runs_again


def _told(adapter, *results):
    """The texts the gateway sends by itself; each send has one of *results* (True: it arrived)."""
    texts, outcomes = [], iter(results)

    async def send(chat_id, content, **_kw):
        texts.append((chat_id, content))
        return SimpleNamespace(success=next(outcomes, True), error="refused")
    adapter._send_with_retry = send
    return texts


async def _begins_and_dies(adapter, home, message, *, written=False):
    """The kill comes between the line that says the command began and its first action; *written*: and the state file
    was written in between."""
    adapter._note_heard(message)
    assert await adapter.note_command_starts(SimpleNamespace(message_id=str(message.id)))
    if written:
        assert adapter._restart_recovery.flush()
    at_the_kill = _files(home)
    adapter._restart_recovery._writer.wait_idle()
    return at_the_kill


@pytest.mark.parametrize("written", [False, True])
@pytest.mark.asyncio
async def test_a_command_killed_as_it_began_is_told_to_its_chat_once_and_not_run(home, written):
    """It was dropped and nobody was told: written down as begun, and killed before its own first action."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987173, dm_with=PERSON)
    _put_back(await _begins_and_dies(adapter, home, dm.say(_id(20), "/restart now"), written=written))
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    _admits(adapter)
    _client(adapter, [], dms=[dm])
    told = _told(adapter, False)

    await adapter._backfill_missed_messages()
    assert len(told) == 1, "this send failed"
    for _start in range(2):
        _restarted(adapter)
        await adapter._backfill_missed_messages()

    assert [chat for chat, _text in told] == [str(dm.id)] * 2, "the next start tries again, and then it is told"
    assert "/restart began, so it may not have run" in told[1][1] and "\n" not in told[1][1]
    assert _texts(adapter) == []


@pytest.mark.asyncio
async def test_a_kill_right_after_the_chat_was_told_does_not_tell_it_again(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm, at_the_send = _Chat(987176, dm_with=PERSON), {}
    _put_back(await _begins_and_dies(adapter, home, dm.say(_id(20), "/status")))
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    _client(adapter, [], dms=[dm])

    async def send(chat_id, content, **_kw):
        at_the_send.update(_files(home))
        return SimpleNamespace(success=True)
    adapter._send_with_retry = send
    await adapter._backfill_missed_messages()
    adapter._restart_recovery._writer.wait_idle()
    _put_back(at_the_send)
    assert at_the_send and _DiscordRestartRecoveryState().untold() == {}


@pytest.mark.parametrize("ends", ["over", "stopped by the gateway's stop"])
@pytest.mark.asyncio
async def test_only_a_command_that_was_not_over_is_told(home, ends):
    adapter, _store, _db = _build_adapter_with_store(home)
    adapter.gateway_runner = SimpleNamespace(_draining=ends != "over")
    dm, begun = _Chat(987174, dm_with=PERSON), asyncio.Event()
    command = dm.say(_id(20), "/status")

    async def runs():
        await _begins_and_dies(adapter, home, command, written=True)
        begun.set()
        if ends != "over":
            await asyncio.Event().wait()
    task = asyncio.create_task(runs())
    await asyncio.wait_for(begun.wait(), 10)
    if ends != "over":
        task.cancel()
    await asyncio.wait({task})
    await asyncio.sleep(0)
    files = _files(home)  # killed here: the state file still says that it runs
    _put_back(files)
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    _client(adapter, [], dms=[dm])
    told = _told(adapter)
    await adapter._backfill_missed_messages()

    assert len(told) == (ends != "over")


@pytest.mark.asyncio
async def test_a_command_that_runs_while_the_adapter_is_replaced_is_not_told(home):
    """The new adapter reads the state file of the process it is in."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987175, dm_with=PERSON)
    await _begins_and_dies(adapter, home, dm.say(_id(20), "/status"), written=True)
    earlier, adapter._restart_recovery = adapter._restart_recovery, _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    adapter._restart_recovery.adopt(earlier)
    _client(adapter, [], dms=[dm])
    told = _told(adapter)
    await adapter._backfill_missed_messages()
    assert told == []

    assert list(_DiscordRestartRecoveryState().untold()) == [dm.messages[0].id], "a kill now: it is not over"


def _files(home):
    return {path: path.read_bytes() for path in home.rglob("discord_restart_recovery.*")}


def _put_back(files):
    for path, content in files.items():
        path.write_bytes(content)


@pytest.mark.asyncio
async def test_a_message_discord_skipped_between_two_heard_ones_runs_at_the_next_start(home):
    """The range from one heard message to the next counted as heard, so one Discord never delivered in between was
    in no unread span and lost for good."""
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987171)
    _admits(adapter)
    first = chat.say(_id(60), "/status")
    chat.say(_id(50), "Discord never delivered this one")
    last = chat.say(_id(40), "heard after it")
    _finished(adapter._restart_recovery, chat.say(_id(300), "seen"))
    await _ran_live(adapter, first)
    _finished(adapter._restart_recovery, last)
    for _start in range(3):
        _restarted(adapter)
        _client(adapter, [chat])
        await adapter._backfill_missed_messages()
        adapter._restart_recovery.settled([mid for mid in (m.id for m in adapter._dispatched)])  # answered

    assert _texts(adapter) == ["Discord never delivered this one"]


@pytest.mark.asyncio
async def test_a_skipped_message_is_found_though_a_live_one_came_before_the_sweep_read_the_chat(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987175)
    _admits(adapter)
    _finished(adapter._restart_recovery, chat.say(_id(60), "heard"))
    chat.say(_id(50), "Discord never delivered this one")
    _finished(adapter._restart_recovery, chat.say(_id(40), "heard after it"))
    state = _restarted(adapter)
    _client(adapter, [chat])
    state.open_gaps(time.time())  # Discord's session begins
    state.note_message(chat.say(_id(1), "live, before the sweep"))

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["Discord never delivered this one"]


@pytest.mark.asyncio
async def test_a_message_skipped_while_the_sweep_still_read_is_found_by_the_next_start(home):
    """The end of the read forgot every id heard, also those heard after Discord's last answer to it."""
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987176)
    _admits(adapter)
    _finished(adapter._restart_recovery, chat.say(_id(60), "heard"))
    away = chat.say(_id(50), "typed while away")
    state = _restarted(adapter)
    _client(adapter, [chat])
    history = chat.history

    def answered_before_the_rest(**kwargs):
        async def _rows():
            yield away
            for n, text in enumerate(("live", "Discord never delivered this one", "live after it")):
                message = chat.say(_id(20 - n), text)
                if n != 1:
                    _finished(state, message)
        return _rows()
    chat.history = answered_before_the_rest
    await adapter._backfill_missed_messages()
    state.settled([away.id])
    chat.history = history
    _restarted(adapter)

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed while away", "Discord never delivered this one"]


@pytest.mark.asyncio
async def test_a_skipped_command_runs_before_a_later_one_that_waited(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987177, dm_with=PERSON)
    _admits(adapter)
    _finished(adapter._restart_recovery, dm.say(_id(60), "heard"))
    dm.say(_id(50), "/pause off")
    adapter._note_heard(dm.say(_id(40), "/pause maintenance"))
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["/pause off", "/pause maintenance"]


@pytest.mark.asyncio
async def test_a_message_joined_into_a_steer_is_not_run_again_when_the_steers_row_is_stored(home):
    """The row names the steer's first message only in its text, which only the chat's own session is asked for."""
    from agent.prompt_builder import steer_user_row
    from gateway import inbound_record
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource

    adapter, store, db = _build_adapter_with_store(home)
    chat = _Chat(987178)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    first, second = chat.say(_id(60), "one line"), chat.say(_id(59), "and the next")
    source = SessionSource(platform=Platform.DISCORD, chat_id=str(chat.id), chat_type="group", user_id=str(PERSON.id))
    steer, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m, source=source)
                     for m in (first, second))
    for message in (first, second):
        await adapter._heard_message(message)
    inbound_record.mark_merged(steer, joined)
    await adapter.note_joined(steer)
    row = steer_user_row(GatewayRunner(config=GatewayConfig())._steer_text_with_origin("both", steer), agent=None)
    append_row(db, session_id, role="user", content=row["content"], display_kind=row["display_kind"])
    _restarted(adapter)  # killed before the turn ended
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[2:] == []


def _joined_behind_a_steer(adapter, chat):
    """Two steers no turn read, and a prompt queued behind them, as the one turn ``queue_release_mode: merged`` makes
    of them: it has no message id, its text names the steers and nothing but the event names the prompt."""
    from gateway import queue_mgmt
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource

    source = SessionSource(platform=Platform.DISCORD, chat_id=str(chat.id), chat_type="group", user_id=str(PERSON.id))
    messages = [chat.say(_id(60 - n), text) for n, text in enumerate(("steer one", "steer two", "queued behind them"))]
    *steers, later = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m, source=source) for m in messages)
    runner = GatewayRunner(config=GatewayConfig())
    unread = runner._leftover_steer_event(
        "\n\n".join(runner._steer_text_with_origin(e.text, e) for e in steers), {}, source, None)
    return messages, queue_mgmt.merge_user_events([unread, later])


@pytest.mark.parametrize("killed", ["after the turn", "during the turn", "before its row"])
@pytest.mark.asyncio
async def test_a_prompt_joined_behind_an_unread_steer_runs_again_only_when_the_turn_left_no_row(home, killed):
    """The turn has no message id, so nothing said that it held the prompt: a start within 15 minutes ran it again."""
    from gateway.platforms.event import ProcessingOutcome

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987179)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    messages, turn = _joined_behind_a_steer(adapter, chat)
    for message in messages:
        await adapter._heard_message(message)
    await adapter.on_processing_start(turn)
    if killed != "before its row":
        append_row(db, session_id, role="user", content=turn.text)
    if killed == "after the turn":
        await adapter.on_processing_complete(turn, ProcessingOutcome.SUCCESS)
        assert adapter._restart_recovery.unfinished_of([m.id for m in messages]) == []
    _restarted(adapter)
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[3:] == ([m.content for m in messages] if killed == "before its row" else [])


@pytest.mark.parametrize("change", ["edited", "dropped"])
@pytest.mark.asyncio
async def test_a_prompt_joined_behind_an_unread_steer_stays_with_it_when_the_queue_changes_it(home, change):
    """/queue edit and /queue rm took the steers' ids from the text and forgot the prompt's."""
    from gateway import queue_mgmt

    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987180)
    _admits(adapter)
    messages, turn = _joined_behind_a_steer(adapter, chat)
    for message in messages:
        await adapter._heard_message(message)
    if change == "edited":
        queue_mgmt._retype(turn, "say this instead", None)
    else:
        runner = SimpleNamespace(_delivery_adapter_for=lambda source: adapter, _is_goal_continuation_event=lambda e: False)
        queue_mgmt.drop_items(runner, "rm", "key", [turn])
    adapter.note_inbound_settled(turn)
    assert adapter._restart_recovery.unfinished_of([m.id for m in messages]) == []


@pytest.mark.asyncio
async def test_a_joined_message_is_run_again_when_the_first_one_ran_without_it(home):
    """Killed before the joined turn's row. The start runs the first message again, alone: once that had its row, the
    second counted as part of it and was lost."""
    from gateway import inbound_record

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987181)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    first, second = chat.say(_id(60), "one line"), chat.say(_id(59), "and the next")
    turn, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m) for m in (first, second))
    for message in (first, second):
        await adapter._heard_message(message)
    inbound_record.mark_merged(turn, joined)
    await adapter.on_processing_start(turn)
    _restarted(adapter)
    _client(adapter, [chat])
    admits = adapter._dispatch_incoming_message

    async def answers(msg):
        append_row(db, session_id, role="user", content=msg.content, platform_message_id=str(msg.id))
        return await admits(msg)
    adapter._dispatch_incoming_message = answers

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[2:] == ["one line", "and the next"]


@pytest.mark.asyncio
async def test_a_second_kill_does_not_bring_back_what_the_first_message_was_joined_to(home):
    """Two unread steers and a prompt joined as one turn, killed before its row. The start ran the first steer alone and
    was killed right after its row, before the state was written: the next one still had the others in that turn."""
    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987182)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    messages, turn = _joined_behind_a_steer(adapter, chat)
    for message in messages:
        await adapter._heard_message(message)
    await adapter.on_processing_start(turn)
    _restarted(adapter)
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    adapter._restart_recovery.flush()  # the next write by itself is an hour away
    _client(adapter, [chat])
    admits = adapter._dispatch_incoming_message

    async def killed_after_the_row(msg):
        append_row(db, session_id, role="user", content=msg.content, platform_message_id=str(msg.id))
        raise asyncio.CancelledError
    adapter._dispatch_incoming_message = killed_after_the_row
    with pytest.raises(asyncio.CancelledError):
        await adapter._backfill_missed_messages()
    adapter._dispatch_incoming_message = admits
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)  # as the disk has it
    adapter._dispatched.clear()

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["steer two", "queued behind them"]


@pytest.mark.asyncio
async def test_running_an_older_waiting_command_again_leaves_no_hole_over_a_finished_one(home):
    """Recorded as read by itself, the older command left what lies between it and the newest message unread, and
    the start after that ran a finished command a second time (1 of 171 in a kill run)."""
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987173)
    adapter._ready_event.set()

    async def parks(msg):
        return True
    adapter._dispatch_incoming_message = parks
    await adapter._heard_message(chat.say(_id(60), "/status"))
    await _ran_live(adapter, chat.say(_id(50), "/new"))
    _finished(adapter._restart_recovery, chat.say(_id(40), "seen"))
    for _start in range(2):  # it is parked again, and killed again
        _restarted(adapter)
        _client(adapter, [chat])
        await adapter._backfill_missed_messages()
    _admits(adapter)
    for _start in range(2):
        _restarted(adapter)
        _client(adapter, [chat])
        await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["/status"]


@pytest.mark.asyncio
async def test_a_check_for_skipped_messages_cut_part_way_leaves_no_hole_over_a_finished_command(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987174)
    _admits(adapter)
    for n in range(3):
        _finished(adapter._restart_recovery, chat.say(_id(300, n), f"seen {n}"))
    await _ran_live(adapter, chat.say(_id(200), "/new"))
    _finished(adapter._restart_recovery, chat.say(_id(190), "seen after it"))
    state = _restarted(adapter)
    _client(adapter, [chat])
    history = chat.history

    def cut(**kwargs):
        rows = history(**kwargs)

        async def _rows():
            yield await anext(rows)
            raise OSError("500 from Discord")
        return _rows()
    chat.history = cut
    await adapter._backfill_missed_messages()
    chat.history = history
    for n in range(state._MAX_CHECK + 1):  # the ids heard before are out of the list by now
        _finished(state, chat.say(_id(100, n), f"later {n}"))
    for _start in range(2):
        _restarted(adapter)
        _client(adapter, [chat])
        await adapter._backfill_missed_messages()

    assert _texts(adapter) == []


@pytest.mark.asyncio
async def test_messages_joined_in_a_stored_turn_are_not_run_beside_it(home):
    """Two messages joined in the queue are stored over a restart as one turn under the first one's id. The start
    replayed that turn and ran the second message by itself as well (2 of 3 double answers in a kill run)."""
    from gateway import inbound_record
    from gateway.platforms.event import MessageEvent

    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987172)
    _admits(adapter)
    first, second = chat.say(_id(30), "one line"), chat.say(_id(29), "and the next")
    turn, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m) for m in (first, second))
    for message in (first, second):
        await adapter._heard_message(message)
    inbound_record.mark_merged(turn, joined)
    await adapter.note_joined(turn)
    state = _restarted(adapter)
    _client(adapter, [chat])
    for message in (first, second):  # the file names both (``drain_notice.note_has``)
        adapter.mark_platform_message_held(str(message.id))

    await adapter._backfill_missed_messages()
    assert _texts(adapter)[2:] == []

    adapter.note_inbound_settled(SimpleNamespace(message_id=str(first.id)))
    assert state.unfinished_of([second.id]) == [], "finished with the turn it is in"


@pytest.mark.parametrize("first", ["the sweep", "the restored turn"])
@pytest.mark.parametrize("joins", ["after the write", "during the write"])
@pytest.mark.asyncio
async def test_a_photo_that_joined_a_stored_prompt_and_is_not_in_its_file_runs_by_itself(home, monkeypatch, joins, first):
    """An edited prompt is on disk, a photo joins it in the queue, and the gateway is killed before the turn's row. The
    start ran the prompt without the photo, and the photo counted as finished with it. ``during the write``: the
    photo came while the file was written, and the second write, which has it, failed."""
    from gateway import queue_mgmt
    from gateway.config import GatewayConfig, Platform
    from gateway.fork_ext import restart_followups
    from gateway.platforms.base import merge_pending_message_event
    from gateway.platforms.event import MessageType, ProcessingOutcome
    from tests.gateway.test_queue_held_spool_roundtrip import KEY, _runner

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987190)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    source = adapter.build_source(chat_id=str(chat.id), chat_type="group", user_id=str(PERSON.id),
                                  guild_id=str(chat.guild.id))

    def process():
        runner, _ = _runner()
        runner.adapters, runner.config = {Platform.DISCORD: adapter}, GatewayConfig()
        runner._session_key_for_source, runner._is_session_running = (lambda source: KEY), (lambda key: True)
        adapter._held_platform_message_ids = set()
        return runner
    said, photo = chat.say(_id(60), "as first typed"), chat.say(_id(50), "the photo")
    for message in (said, photo):
        await adapter._heard_message(message)
    prompt = MessageEvent(text=said.content, message_id=str(said.id), raw_message=said, source=source)
    picture = MessageEvent(text="", message_type=MessageType.PHOTO, message_id=str(photo.id), raw_message=photo,
                           source=source, media_urls=["/p.jpg"], media_types=["image/jpeg"])
    adapter._pending_messages[KEY] = prompt
    write, written = restart_followups.spool_followup, []

    def photo_joins_then_the_disk_is_full(**call):
        if written:
            return None
        written.append(write(**call))
        merge_pending_message_event(adapter._pending_messages, KEY, picture)
        return written[0]
    runner = process()
    queue_mgmt._retype(prompt, "as edited", None)
    with monkeypatch.context() as patched:
        if joins == "during the write":
            patched.setattr(queue_mgmt, "spool_followup", photo_joins_then_the_disk_is_full)
        await queue_mgmt.save_queue(runner, KEY, adapter)
    if joins == "after the write":
        merge_pending_message_event(adapter._pending_messages, KEY, picture)
    await adapter.on_processing_start(adapter._pending_messages.pop(KEY))  # killed here, before the turn's row

    runner = process()
    _restarted(adapter)
    _client(adapter, [chat])
    adapter._dispatched.clear()
    await runner._load_restart_followups()
    [again] = runner._restore_queue
    assert (again.text, again.media_urls) == ("as edited", []), "the file is without the photo"

    async def restored_turn():
        await adapter.on_processing_start(again)
        append_row(db, session_id, role="user", content=again.text, platform_message_id=str(said.id))
        await adapter.on_processing_complete(again, ProcessingOutcome.SUCCESS)
    if first == "the sweep":
        await adapter._backfill_missed_messages()
        await restored_turn()
    else:
        await restored_turn()
        await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["the photo"]
    adapter._held_platform_message_ids = set()
    adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)  # killed: as the disk has it
    adapter._dispatched.clear()
    await adapter._backfill_missed_messages()
    assert _texts(adapter) == ["the photo"], "no row of its own yet: the next start runs it, and not the prompt"


@pytest.mark.asyncio
async def test_a_live_command_whose_begin_could_not_be_appended_is_on_disk_as_finished_before_it_acts(home, monkeypatch):
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987193, dm_with=PERSON)
    state = adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    state.note_message(dm.say(_id(60), "the first write is not batched"))
    state.flush()
    command = dm.say(_id(1), "/undo")
    adapter._note_heard(command)
    monkeypatch.setattr(state, "command_begins", lambda ids: _full_disk())

    assert await adapter.note_command_starts(SimpleNamespace(message_id=str(command.id)))

    after_a_kill = dict(_DiscordRestartRecoveryState(persist_interval_s=3600.0).open_chats()[2])[str(dm.id)]
    assert command.id not in after_a_kill["o"], "the next start runs it again"


@pytest.mark.asyncio
async def test_a_message_split_from_a_restored_prompt_is_written_down_before_the_prompt_can_finish(home, monkeypatch):
    """The first write failed: the next turn hook writes it, or the prompt's row stands for the photo at a later start."""
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987192)
    _admits(adapter)
    first, second = chat.say(_id(60), "restored"), chat.say(_id(50), "the photo")
    for message in (first, second):
        await adapter._heard_message(message)
    adapter._restart_recovery.joined(first.id, [first.id, second.id])
    state = _restarted(adapter)
    adapter.mark_platform_message_held(str(first.id))
    with monkeypatch.context() as broken:
        broken.setattr(state, "flush", lambda: False)
        await adapter.note_joined(SimpleNamespace(message_id=str(first.id)))
    assert _DiscordRestartRecoveryState(persist_interval_s=0.0).turn_of(second.id) == first.id, "not on disk"

    await adapter.note_joined(SimpleNamespace(message_id=str(first.id)))

    assert _DiscordRestartRecoveryState(persist_interval_s=0.0).turn_of(second.id) == 0


@pytest.mark.asyncio
async def test_what_joins_a_restored_prompt_in_this_process_stays_with_it(home):
    """It is in the turn that runs here, so nothing takes it out again: a kill after the turn's row ran it twice."""
    from gateway import inbound_record

    adapter, store, db = _build_adapter_with_store(home)
    adapter._reactions_enabled = lambda: False
    chat = _Chat(987191)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    _admits(adapter)
    stored, later = chat.say(_id(60), "restored"), chat.say(_id(20), "typed now")
    adapter.mark_platform_message_held(str(stored.id))
    await adapter._heard_message(later)
    turn, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m) for m in (stored, later))
    inbound_record.mark_merged(turn, joined)
    await adapter.on_processing_start(turn)
    await adapter.note_joined(turn)
    append_row(db, session_id, role="user", content="both", platform_message_id=str(stored.id))
    adapter._held_platform_message_ids = set()
    _restarted(adapter)
    _client(adapter, [chat])
    adapter._dispatched.clear()

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == []


@pytest.mark.asyncio
async def test_a_message_joined_in_a_turn_of_the_durable_queue_is_not_run_beside_it(home):
    """``gateway.chat_queue_in_process: false``: the two messages of a burst are one row of the durable queue, under
    the first one's id. That row runs after the restart; once it is gone without a transcript row, the message does."""
    from gateway import inbound_record
    from gateway.platforms.event import MessageEvent
    from tests.fixtures.storage_seed import seed_session

    adapter, _store, db = _build_adapter_with_store(home)
    chat = _Chat(987173)
    _admits(adapter)
    first, second = chat.say(_id(30), "one line"), chat.say(_id(29), "and the next")
    turn, joined = (MessageEvent(text=m.content, message_id=str(m.id), raw_message=m) for m in (first, second))
    for message in (first, second):
        await adapter._heard_message(message)
    inbound_record.mark_merged(turn, joined)
    await adapter.note_joined(turn)
    seed_session(db, "s", "discord")
    epoch = db.runtime.begin_epoch(instance_id="a")
    row, _new = db.admissions.admit(epoch=epoch, principal_id="p", session_id="s", request_id=str(first.id),
                                    payload={"text": "one line\nand the next"})
    adapter.gateway_runner = SimpleNamespace(session_authority=SimpleNamespace(persistence=db))
    _restarted(adapter).settled([first.id])
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()
    assert _texts(adapter)[2:] == []

    db.admissions.cancel(epoch=epoch, admission_id=row.admission_id)
    _restarted(adapter)
    await adapter._backfill_missed_messages()
    assert _texts(adapter)[2:] == ["and the next"]


@pytest.mark.asyncio
async def test_a_chat_first_heard_live_after_the_restart_still_has_its_earlier_messages_read(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    known, early, during = _Chat(987124), _Chat(987125, name="early"), _Chat(987126, name="during")
    _finished(adapter._restart_recovery, known.say(_id(900), "the last message seen anywhere"))
    for n, chat in enumerate((early, during)):  # a message id is Discord-wide
        chat.say(_id(600, n), f"typed in {chat.name} while the gateway was down")
    known.say(_id(500), "typed while the gateway was down")
    state = _restarted(adapter)
    _client(adapter, [known, early, during])
    state.note_message(early.say(_id(1), "live, before the sweep began"))
    read = known.history

    def history(**kwargs):  # Discord delivers a live message while the sweep reads another chat
        state.note_message(during.say(_id(0), "live, while the sweep ran"))
        return read(**kwargs)
    known.history = history

    await adapter._backfill_missed_messages()

    assert {"typed in early while the gateway was down", "typed in during while the gateway was down"} <= set(_texts(adapter))
    assert state.open_chats()[1] == 0


@pytest.mark.asyncio
async def test_a_thread_archived_again_while_the_gateway_was_away_is_looked_at_after_an_hour_only(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    thread, other = _Chat(987127, name="thread"), _Chat(987128)
    state = adapter._restart_recovery
    _finished(state, thread.say(_id(86400), "seen a day before"))
    _finished(state, other.say(_id(1800), "the last message seen anywhere"))
    thread.say(_id(1700), "typed while the gateway was down")
    state = _restarted(adapter)
    _client(adapter, [other], dms=[thread])  # not in the cache: only fetch_channel gives it
    fetched = []
    fetch = adapter._client.fetch_channel

    async def fetch_channel(chat_id):
        fetched.append(int(chat_id))
        return await fetch(chat_id)
    adapter._client.fetch_channel = fetch_channel

    await restart_backfill_sweep.run(adapter, now=time.time())
    def in_thread():
        return [m.content for m in adapter._dispatched if m.channel is thread]
    assert fetched == [] and in_thread() == [], "away half an hour: a thread written to is still active"

    state.open_gaps(time.time())
    await restart_backfill_sweep.run(adapter, now=time.time() + 3600)
    assert fetched == [thread.id] and in_thread()[-1] == "typed while the gateway was down"


@pytest.mark.asyncio
async def test_the_first_message_ever_is_found_when_it_came_while_the_gateway_was_down(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    newcomer = _FakeAuthor(22222, "bob")
    first_dm, old = _Chat(987129, dm_with=newcomer), _Chat(987130)
    old.say(_id(86400), "from before the gateway was ever connected")
    first_dm.say(_id(660), "a minute before the gateway was ever connected", author=newcomer)
    adapter._restart_recovery.open_gaps(time.time() - 600)  # connected once; no message came
    assert adapter._restart_recovery.open_chats()[1] == 0, "nothing from before the first connection is read"
    first_dm.say(_id(30), "first message from this person", author=newcomer)
    _restarted(adapter)
    _client(adapter, [old], dms=[first_dm])
    adapter._allowed_user_ids = {str(newcomer.id)}

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["first message from this person"] and old.reads == []


@pytest.mark.asyncio
async def test_a_channel_of_the_older_map_that_is_ignored_now_is_not_read(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987131)
    chat.say(_id(30), "typed while the gateway was down")
    adapter._restart_recovery.mark_channel_active(str(chat.id))
    _client(adapter, [chat])
    adapter._get_ignored_channels = lambda: {str(chat.id)}

    await adapter._backfill_missed_messages()

    assert chat.reads == [] and _texts(adapter) == []


@pytest.mark.asyncio
async def test_a_new_discord_session_reopens_every_chat_at_its_last_heard_message(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987109)
    state = adapter._restart_recovery
    seen = _finished(state, chat.say(_id(120), "seen"))
    assert state.open_chats()[2] == []

    state.open_gaps(time.time())

    generation, floor, [(chat_id, entry)] = state.open_chats()
    assert (chat_id, entry["holes"], floor) == (str(chat.id), [(seen.id, 0)], seen.id)
    state.read_to_present(chat.id, generation - 1, seen.id)  # a sweep that began before this session
    assert state.open_chats()[2], "what the new session lost is still to be read"
    state.read_to_present(chat.id, generation, seen.id)
    assert state.open_chats()[2] == []


@pytest.mark.asyncio
async def test_the_adapter_opens_the_gaps_when_discord_starts_a_new_session(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    handlers = {}
    adapter._register_owner_intake(SimpleNamespace(event=lambda fn: handlers.setdefault(fn.__name__, fn)))
    adapter._restart_recovery.note_message(_Chat(987113).say(_id(120), "seen"))

    await handlers["on_connect"]()

    assert [chat_id for chat_id, _entry in adapter._restart_recovery.open_chats()[2]] == ["987113"]


@pytest.mark.asyncio
async def test_a_chat_discord_no_longer_lets_the_bot_read_is_closed_and_a_failed_read_is_kept(home):
    class _Refused(Exception):
        status = 403

    adapter, _store, _db = _build_adapter_with_store(home)
    left, flaky = _Chat(987111, dm_with=PERSON), _Chat(987112, dm_with=_FakeAuthor(33333, "eve"))
    for n, dm in enumerate((left, flaky)):
        adapter._restart_recovery.note_message(dm.say(_id(600, n), "heard, not finished"))
    state = _restarted(adapter)
    _client(adapter, [], dms=[left, flaky])

    async def fetch_channel(chat_id):
        raise _Refused() if int(chat_id) == left.id else OSError("connection reset")
    adapter._client.fetch_channel = fetch_channel

    await adapter._backfill_missed_messages()

    assert [chat_id for chat_id, _entry in state.open_chats()[2]] == [str(flaky.id)]


def test_an_open_gap_survives_when_the_entries_are_bounded(home):
    state = _DiscordRestartRecoveryState(persist_interval_s=0.0)
    state.note_seen(1, _id(9000))
    state.open_gaps(time.time())
    state.close_floor(state.open_chats()[0])  # the sweep is over: a chat heard from here on has no gap
    for n in range(state._MAX_SEEN + 5):
        state.note_seen(1000 + n, _id(60, n))
    state.flush()
    kept = dict(_DiscordRestartRecoveryState(persist_interval_s=0.0).open_chats()[2])
    assert "1" in kept and len(kept) == state._MAX_SEEN
