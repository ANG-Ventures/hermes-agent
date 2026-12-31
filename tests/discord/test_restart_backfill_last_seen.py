"""The reconnect sweep reads each chat forward from the last message this gateway SAW there.

A gateway that restarted lost what was typed meanwhile whenever the chat held more than 50 messages inside the
look-back, was a DM quiet for 15 minutes, ranked past the 50 most recent chats, was first used while the gateway
was away, or the gateway was away for longer than 15 minutes (38 of 105 typed messages in a 13-kill run). These
tests drive the real sweep on a real session store; the chat doubles answer ``history(after=)`` as Discord does.
"""
import asyncio
import time
from types import SimpleNamespace

import pytest

import discord
from plugins.platforms.discord import restart_backfill_sweep
from plugins.platforms.discord.adapter import _DiscordRestartRecoveryState
from plugins.platforms.discord.restart_backfill_seen import SEEN_MARGIN_MS, before_margin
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
    assert chat.reads == [{"after": before_margin(_id_of(chat, "talk 129")), "limit": None}]


def _id_of(chat, content):
    return next(m.id for m in chat.messages if m.content == content)


@pytest.mark.asyncio
async def test_a_message_older_than_a_day_is_left_out_and_counted_and_a_younger_one_runs(home, caplog):
    adapter, store, db = _build_adapter_with_store(home)
    chat = _Chat(987101)
    _seed_session_for_channel(adapter, store, db, chat, PERSON)
    adapter._restart_recovery.note_message(chat.say(_id(3 * 86400), "seen three days ago"))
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
    adapter._restart_recovery.note_message(dm.say(_id(7200), "two hours ago"))
    dm.say(_id(4), "typed while the gateway was down")
    _restarted(adapter)
    opened = _client(adapter, [], dms=[dm])
    adapter._allowed_user_ids = {str(PERSON.id)}

    await adapter._backfill_missed_messages()

    assert _texts(adapter)[-1] == "typed while the gateway was down"
    assert opened == [], "the entry already names this person's DM"


@pytest.mark.asyncio
async def test_chats_first_used_while_the_gateway_was_away_are_found(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    known, fresh, stale = _Chat(987103), _Chat(987104, name="fresh"), _Chat(987105, name="stale")
    newcomer = _FakeAuthor(22222, "bob")
    first_dm = _Chat(987106, dm_with=newcomer)
    stale.say(_id(86400), "long before the gateway went down")
    adapter._restart_recovery.note_message(known.say(_id(900), "the last message seen anywhere"))
    fresh.say(_id(30), "first message in this channel")
    first_dm.say(_id(20), "first message from this person", author=newcomer)
    _restarted(adapter)
    opened = _client(adapter, [known, fresh, stale], dms=[first_dm])
    adapter._allowed_user_ids = {str(newcomer.id), "*", "a-username"}

    await adapter._backfill_missed_messages()

    assert sorted(_texts(adapter)[-2:]) == ["first message from this person", "first message in this channel"]
    assert opened == [str(newcomer.id)]
    assert stale.reads == [], "a channel with nothing after the gap began costs no request"

    _restarted(adapter)
    opened = _client(adapter, [known, fresh, stale], dms=[first_dm])
    await adapter._backfill_missed_messages()
    assert opened == [], "the person's DM has an entry now"


@pytest.mark.asyncio
async def test_a_guild_chat_with_nothing_new_costs_no_request_unless_it_was_in_use_at_the_end(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    quiet, in_use = _Chat(987107), _Chat(987110, name="in-use")
    adapter._restart_recovery.note_message(quiet.say(_id(3600), "an hour before the gateway stopped"))
    adapter._restart_recovery.note_message(in_use.say(_id(10), "seen, maybe not stored when it stopped"))
    _restarted(adapter)
    _client(adapter, [quiet, in_use])

    await adapter._backfill_missed_messages()

    assert quiet.reads == [] and len(in_use.reads) == 1
    assert adapter._restart_recovery.open_chats()[2] == []


@pytest.mark.asyncio
async def test_the_gap_stays_open_before_an_admitted_message_until_the_transcript_holds_it(home):
    adapter, store, db = _build_adapter_with_store(home)
    chat, later = _Chat(987108), _Chat(987120, name="later")
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    adapter._restart_recovery.note_message(chat.say(_id(3600), "seen"))
    append_row(db, session_id, role="user", content="seen", platform_message_id=str(_id_of(chat, "seen")))
    refused = chat.say(_id(3000), "not for the bot")
    admitted = chat.say(_id(2990), "for the bot")

    async def dispatch(msg):
        adapter._dispatched.append(msg)
        return msg is admitted
    adapter._dispatch_incoming_message = dispatch
    state = _restarted(adapter)
    _client(adapter, [chat, later])

    await adapter._backfill_missed_messages()

    [(chat_id, entry)] = state.open_chats()[2]
    assert (chat_id, entry["g"], entry["c"]) == (str(chat.id), refused.id, admitted.id)

    # Killed before the turn was stored, and started again long after another chat was heard: nothing in the
    # chat is newer than its last seen message, and it is read all the same.
    state.note_message(later.say(_id(60), "another chat, much later"))
    state = _restarted(adapter)
    await adapter._backfill_missed_messages()
    assert [m.content for m in adapter._dispatched].count("for the bot") == 2
    assert str(chat.id) in dict(state.open_chats()[2])

    append_row(db, session_id, role="user", content="for the bot", platform_message_id=str(admitted.id))
    state = _restarted(adapter)
    await adapter._backfill_missed_messages()
    assert str(chat.id) not in dict(state.open_chats()[2])


@pytest.mark.asyncio
async def test_a_typed_command_runs_once(home):
    """A typed command acts at once and is in no transcript: one heard live is not run again by the re-read of
    the last five minutes, and one typed while the gateway was down runs once, at whatever later start."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987121, dm_with=PERSON)
    state = adapter._restart_recovery
    state.note_message(dm.say(_id(200), f"<@{BOT.id}> /new"))
    state.note_message(dm.say(_id(100), "the last message heard"))
    dm.say(_id(4), "/retry")

    async def dispatch(msg):
        adapter._dispatched.append(msg)
        return True
    adapter._dispatch_incoming_message = dispatch
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()
    assert _texts(adapter) == ["the last message heard", "/retry"]

    _restarted(adapter)  # "the last message heard" was admitted and is in no transcript yet: read again
    await adapter._backfill_missed_messages()
    assert _texts(adapter).count("/retry") == 1 and f"<@{BOT.id}> /new" not in _texts(adapter)


@pytest.mark.asyncio
async def test_a_message_still_waiting_when_the_gateway_died_is_found_however_long_it_waited(home):
    """Queued behind a long turn, it is in no transcript; later messages in other chats do not say it was stored."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm, busy = _Chat(987132, dm_with=PERSON), _Chat(987133)
    adapter._restart_recovery.note_message(dm.say(_id(1200), "heard twenty minutes before the kill, never run"))
    adapter._restart_recovery.note_message(busy.say(_id(10), "heard just before the kill"))
    _restarted(adapter)
    _client(adapter, [busy], dms=[dm])

    await adapter._backfill_missed_messages()

    assert "heard twenty minutes before the kill, never run" in _texts(adapter)


@pytest.mark.asyncio
async def test_a_gap_left_open_a_week_ago_is_read_from_a_day_ago_on(home):
    """The holder forgets what it took after 7 days: re-reading that far back would run an answered message."""
    adapter, _store, _db = _build_adapter_with_store(home)
    dm = _Chat(987122, dm_with=PERSON)
    state = adapter._restart_recovery
    state.note_message(dm.say(_id(8 * 86400), "answered eight days ago"))
    state.settle(dm.id, 0, through=dm.last_message_id, gap=_id(8 * 86400 + 60), pending=True)
    state.note_message(_Chat(987141).say(_id(10), "the last message seen anywhere"))
    dm.say(_id(4), "typed while the gateway was down")
    _restarted(adapter)
    _client(adapter, [], dms=[dm])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["typed while the gateway was down"]
    assert [read["after"] >= _id(86400 + 60) for read in dm.reads] == [True]


@pytest.mark.parametrize("text, slash_commands", [("restart gateway", True), ("Please restart the gateway.", True),
                                                  ("!new", False), ("<@99999> !new", False)])
@pytest.mark.asyncio
async def test_a_command_only_intake_recognizes_runs_once(home, text, slash_commands):
    """Heard live it is not run again, typed while the gateway was down it runs once, however many starts follow."""
    adapter, _store, _db = _build_adapter_with_store(home)
    adapter._slash_command_scope = "all" if slash_commands else "none"
    dm = _Chat(987142, dm_with=PERSON)
    adapter._restart_recovery.note_message(dm.say(_id(30), text))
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
    adapter._restart_recovery.note_message(dm.say(_id(600), "seen"))
    dm.say(_id(4), "/restart")

    async def dispatch(msg):
        adapter._dispatched.append(msg)
        if msg.content == "/restart":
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
    adapter._restart_recovery.note_message(dm.say(_id(600), "/status"))
    dm.say(_id(60), "/new")
    state = _restarted(adapter)
    _client(adapter, [], dms=[dm])
    state.open_gaps(time.time())  # Discord's session begins
    state.note_message(dm.say(_id(1), "live, before the sweep"))

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["/new", "live, before the sweep"]


@pytest.mark.asyncio
async def test_a_command_heard_live_is_on_disk_at_once(home):
    """The batched write comes up to 10 s later: a gateway killed in between ran the command again."""
    adapter, _store, _db = _build_adapter_with_store(home)
    state = adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=3600.0)
    dm = _Chat(987146, dm_with=PERSON)
    state.note_message(dm.say(_id(60), "the first write is not batched"))
    state.flush()

    adapter._note_heard(dm.say(_id(1), "/new"))

    for _try in range(200):
        after_a_kill = _DiscordRestartRecoveryState(persist_interval_s=3600.0).open_chats()[2]
        if dict(after_a_kill)[str(dm.id)]["s"] == dm.last_message_id:
            break
        await asyncio.sleep(0.02)
    else:
        pytest.fail("the command is not on disk")


@pytest.mark.asyncio
async def test_a_chat_first_heard_live_after_the_restart_still_has_its_earlier_messages_read(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    known, early, during = _Chat(987124), _Chat(987125, name="early"), _Chat(987126, name="during")
    adapter._restart_recovery.note_message(known.say(_id(900), "the last message seen anywhere"))
    for chat in (early, during):
        chat.say(_id(600), f"typed in {chat.name} while the gateway was down")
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
    state.note_message(thread.say(_id(86400), "seen a day before"))
    state.note_message(other.say(_id(1800), "the last message seen anywhere"))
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
async def test_a_new_discord_session_reopens_every_chat_just_before_its_last_seen_message(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987109)
    state = adapter._restart_recovery
    seen = chat.say(_id(120), "seen")
    state.note_message(seen)
    assert state.open_chats()[2] == []

    state.open_gaps(time.time())

    generation, floor, [(chat_id, entry)] = state.open_chats()
    assert (chat_id, entry["g"], floor) == (str(chat.id), seen.id - (SEEN_MARGIN_MS << 22), entry["g"])
    state.settle(chat.id, generation - 1, through=seen.id)  # a sweep that began before this session
    assert state.open_chats()[2], "what the new session lost is still to be read"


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
    for dm in (left, flaky):
        adapter._restart_recovery.note_message(dm.say(_id(600), "seen"))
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
    assert "1" in state.seen_chat_ids() and len(state.seen_chat_ids()) == state._MAX_SEEN
