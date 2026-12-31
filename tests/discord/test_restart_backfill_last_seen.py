"""The reconnect sweep reads each chat forward from the last message this gateway SAW there.

A gateway that restarted lost what was typed meanwhile whenever the chat held more than 50 messages inside the
look-back, was a DM quiet for 15 minutes, ranked past the 50 most recent chats, was first used while the gateway
was away, or the gateway was away for longer than 15 minutes (38 of 105 typed messages in a 13-kill run). These
tests drive the real sweep on a real session store; the chat doubles answer ``history(after=)`` as Discord does.
"""
import time
from types import SimpleNamespace

import pytest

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
async def test_a_chat_is_read_from_its_last_seen_message_however_long_the_gateway_was_away(home):
    adapter, store, db = _build_adapter_with_store(home)
    chat = _Chat(987101)
    _seed_session_for_channel(adapter, store, db, chat, PERSON)
    adapter._restart_recovery.note_message(chat.say(_id(3 * 86400), "seen three days ago"))
    chat.say(_id(2 * 86400), "two days ago, gateway down")
    chat.say(_id(60), "a minute ago, gateway down")
    _restarted(adapter)
    _client(adapter, [chat])

    await adapter._backfill_missed_messages()

    assert _texts(adapter) == ["seen three days ago", "two days ago, gateway down", "a minute ago, gateway down"]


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
    chat = _Chat(987108)
    session_id = _seed_session_for_channel(adapter, store, db, chat, PERSON)
    adapter._restart_recovery.note_message(chat.say(_id(3600), "seen"))
    append_row(db, session_id, role="user", content="seen", platform_message_id=str(_id_of(chat, "seen")))
    refused = chat.say(_id(50), "not for the bot")
    admitted = chat.say(_id(40), "for the bot")

    async def dispatch(msg):
        adapter._dispatched.append(msg)
        return msg is admitted
    adapter._dispatch_incoming_message = dispatch
    state = _restarted(adapter)
    _client(adapter, [chat])
    sweep = restart_backfill_sweep._Sweep(adapter, generation=state.open_chats()[0])

    await restart_backfill_sweep._read_forward(sweep, chat, state.open_chats()[2][0][1]["g"])

    [(chat_id, entry)] = state.open_chats()[2]
    assert (chat_id, entry["g"], entry["c"]) == (str(chat.id), refused.id, admitted.id)

    restart_backfill_sweep.confirm_landed(sweep)
    assert state.open_chats()[2], "not in the transcript yet: a kill now must find it again"

    append_row(db, session_id, role="user", content="for the bot", platform_message_id=str(admitted.id))
    restart_backfill_sweep.confirm_landed(sweep)
    assert state.open_chats()[2] == [] and not sweep.in_flight


@pytest.mark.asyncio
async def test_a_new_discord_session_reopens_every_chat_just_before_its_last_seen_message(home):
    adapter, _store, _db = _build_adapter_with_store(home)
    chat = _Chat(987109)
    state = adapter._restart_recovery
    seen = chat.say(_id(120), "seen")
    state.note_message(seen)
    assert state.open_chats()[2] == []

    state.open_gaps()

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
    state.open_gaps()
    for n in range(state._MAX_SEEN + 5):
        state.note_seen(1000 + n, _id(60, n))
    assert "1" in state.seen_chat_ids() and len(state.seen_chat_ids()) == state._MAX_SEEN
