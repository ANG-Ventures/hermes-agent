"""Owner reach: a voice note on each chat platform, and an iMessage or SMS, cancel an open question.

Voice notes go in as each service sends them, at the adapter's own entry: a Discord socket frame, a Matrix /sync
answer. Telegram's are in ``tests/plugins/test_telegram_intake_sentinel_wiring_ptb.py``, which has the real library.
Texts go in as rows of the host's text store.
"""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from gateway import owner_reach
from gateway.config import Platform, PlatformConfig
from gateway.owner_reach import TEXT_AFTER_S, TICK_S
from tests.gateway.test_owner_reach import IDS, OWNER, Fleet, _peer_state
from tests.gateway.test_owner_reach_faults import ALL_IDS, HIM, MatrixWire, _spin

PHONE, APPLE_ID, VOICE_LINE = "+15551234567", "me@example.com", "+15550009999"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.status.runtime_status_pid_is_live", lambda state: state.get("alive", True))
    monkeypatch.setattr(owner_reach, "_active", None)
    monkeypatch.setattr(owner_reach, "_failed", set())
    return Fleet(tmp_path)


# ── voice notes ─────────────────────────────────────────────────────────────────────────────────


async def _discord(monkeypatch, clock, sender, kind):
    """``on_socket_raw_receive`` as registered on the client."""
    from plugins.platforms.discord.adapter import DiscordAdapter
    adapter, events = DiscordAdapter(PlatformConfig(enabled=True, token="t")), {}
    adapter._register_owner_intake(SimpleNamespace(event=lambda fn: events.setdefault(fn.__name__, fn)))
    voice = {"id": "5", "filename": "voice-message.ogg", "content_type": "audio/ogg", "size": 9000,
             "url": "https://cdn.discordapp.com/attachments/7/5/voice-message.ogg", "duration_secs": 3.2, "waveform": "AAAA"}
    song = {"id": "5", "filename": "memo.m4a", "content_type": "audio/mp4", "size": 9000,
            "url": "https://cdn.discordapp.com/attachments/7/5/memo.m4a"}
    await events["on_socket_raw_receive"](json.dumps({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": {
        "id": "99", "type": 0, "channel_id": "7", "guild_id": "9", "content": "", "tts": False, "mentions": [],
        "timestamp": "2026-12-24T21:29:00.000000+00:00", "edited_timestamp": None, "embeds": [],
        "author": {"id": sender, "username": "u", "discriminator": "0"}, "member": {"roles": []},
        "flags": 8192 if kind == "voice" else 0,  # 1 << 13: IS_VOICE_MESSAGE
        "attachments": [voice if kind == "voice" else song]}}))


async def _matrix(monkeypatch, clock, sender, kind):
    """The real sync loop. In an encrypted room the answer does not say that it is audio."""
    wire = MatrixWire(monkeypatch, clock, "")
    audio = {"msgtype": "m.audio", "body": "Voice message", "url": "mxc://x/abc",
             "info": {"mimetype": "audio/ogg", "duration": 3200, "size": 9000}}
    if kind == "voice":
        audio |= {"org.matrix.msc3245.voice": {}, "org.matrix.msc1767.audio": {"duration": 3200, "waveform": [0, 1]}}
    event = {"type": "m.room.message", "content": audio}
    if kind == "encrypted voice":
        event = {"type": "m.room.encrypted", "content": {
            "algorithm": "m.megolm.v1.aes-sha2", "ciphertext": "AwgA", "session_id": "s", "device_id": "D"}}
    try:
        wire.server.append({**event, "sender": sender, "event_id": "$2", "origin_server_ts": 1})
        await wire.answer()
        await _spin()
    finally:
        wire.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("his", [True, False])
@pytest.mark.parametrize("platform,arrives,kind", [
    ("discord", _discord, "voice"), ("discord", _discord, "audio file"),
    ("matrix", _matrix, "voice"), ("matrix", _matrix, "audio file"), ("matrix", _matrix, "encrypted voice")])
async def test_a_voice_note_from_him_cancels(fleet, monkeypatch, platform, arrives, kind, his):
    reach = fleet.start()
    reach.owner_ids = ALL_IDS
    monkeypatch.setattr(owner_reach, "_active", reach)
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(60)
    sender = {"discord": OWNER, "matrix": HIM} if his else {"discord": "7", "matrix": "@eve:x"}
    await arrives(monkeypatch, fleet.clock, sender[platform], kind)
    assert bool(reach.questions) is not his
    await fleet.settle()
    await fleet.run(TEXT_AFTER_S + 60)
    assert len(fleet.sent) == (0 if his else 1)
    if his:
        assert fleet.why()[0].startswith(f"owner event: {platform} ")


# ── iMessage and SMS ────────────────────────────────────────────────────────────────────────────


class Store:
    """The text store, with the columns of hermes-home ``scripts/text_portal/store.py`` that are read here."""

    def __init__(self, fleet):
        self.clock, self.sources = fleet.clock, ("iphone", "gvoice")
        self.path = fleet.root / "var/text-portal/text.db"
        self.path.parent.mkdir(parents=True)
        self.do("PRAGMA journal_mode=WAL")
        self.do("CREATE TABLE messages (id INTEGER PRIMARY KEY, source TEXT, peer TEXT, direction TEXT, sent_at REAL,"
                " body TEXT, conversation TEXT, own_address TEXT)")
        self.do("CREATE TABLE reactions (id INTEGER PRIMARY KEY, source TEXT, direction TEXT, sender TEXT, sent_at REAL)")
        self.do("CREATE TABLE source_health (source TEXT PRIMARY KEY, failures INTEGER, last_ok_at REAL)")

    def do(self, sql, *args):
        with sqlite3.connect(self.path) as db:
            db.execute(sql, args)
        db.close()

    def filled(self, *sources):
        for source in sources or self.sources:
            self.do("INSERT OR REPLACE INTO source_health VALUES (?, 0, ?)", source, self.clock())

    def text(self, direction, peer, own, body="yes", *, source="iphone", conversation=None, ago=0.0):
        self.do("INSERT INTO messages (source, peer, direction, sent_at, body, conversation, own_address)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                source, peer, direction, self.clock() - ago, body, conversation or (peer if source == "iphone" else None), own)

    async def run(self, fleet, seconds, *sources):
        """The minute job keeps filling the store meanwhile."""
        for _ in range(int(seconds // 60)):
            self.filled(*sources)
            await fleet.run(60)


@pytest.fixture
def store(fleet):
    store = Store(fleet)
    store.filled()
    fleet.start().owner_ids = {**IDS, "imessage": frozenset({PHONE, APPLE_ID})}
    return store


HIS = {
    "iMessage from his phone": lambda s: s.text("in", PHONE, APPLE_ID),
    "iMessage from his Apple account": lambda s: s.text("in", APPLE_ID, PHONE),
    "voice note as iMessage": lambda s: s.text("in", PHONE, APPLE_ID, "\ufffc"),
    "in a group": lambda s: s.text("in", PHONE, APPLE_ID, conversation="chat123"),
    "answer to our text": lambda s: s.text("in", PHONE, None, source="gvoice"),
    "only the sent copy is there": lambda s: s.text("out", APPLE_ID, PHONE),
    "sent and incoming copy": lambda s: (s.text("out", APPLE_ID, PHONE), s.text("in", APPLE_ID, PHONE)),
    "tapback": lambda s: s.do("INSERT INTO reactions (source, direction, sender, sent_at) VALUES ('iphone', 'in', ?, ?)",
                              PHONE, s.clock()),
}
NOT_HIS = {
    "somebody else": lambda s: s.text("in", "+15557654321", PHONE),
    "a login code": lambda s: s.text("in", "24273", PHONE, "Your code is 123456"),
    "our own text": lambda s: s.text("in", VOICE_LINE, PHONE, "Ship it?"),
    "an agent's iMessage to him and its copy": lambda s: (
        s.text("out", PHONE, APPLE_ID, "Ship it?"), s.text("in", PHONE, APPLE_ID, "Ship it?", ago=2)),
    "sent from the Mac to somebody": lambda s: s.text("out", "+15557654321", APPLE_ID),
    "from before the question": lambda s: s.text("in", PHONE, APPLE_ID, ago=3600),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["text", "call"])
@pytest.mark.parametrize("name", [*HIS, *NOT_HIS])
async def test_a_text_from_him_cancels_and_no_other_does(fleet, store, name, stage):
    await store.run(fleet, 60)
    await fleet.ask()
    before = [] if stage == "text" else ["text"]
    await store.run(fleet, 60 if stage == "text" else TEXT_AFTER_S + 120)
    assert [kind for kind, *_ in fleet.sent] == before
    {**HIS, **NOT_HIS}[name](store)
    await store.run(fleet, 2400)
    assert [kind for kind, *_ in fleet.sent] == (before if name in HIS else ["text", "call"])
    if name in HIS:
        assert fleet.why()[0].startswith("owner event: imessage text")


@pytest.mark.asyncio
async def test_nothing_is_sent_before_the_store_was_filled_past_the_due_time(fleet, store):
    """His text can sit in Messages for a minute before the store has it."""
    await store.run(fleet, 60)
    await fleet.ask()
    await store.run(fleet, TEXT_AFTER_S - 60)
    store.filled()
    await fleet.run(60 + 8 * TICK_S)
    assert fleet.sent == [] and fleet.gateways["default"].questions
    store.text("in", PHONE, APPLE_ID, ago=100)
    await store.run(fleet, 600)
    assert fleet.sent == [] and fleet.why() == ["owner event: imessage text (iphone)"]


def _never_filled(store):
    store.do("DELETE FROM source_health")


def _garbage(store):
    store.path.write_bytes(b"not a database" * 100)


def _old_schema(store):
    store.do("ALTER TABLE messages DROP COLUMN own_address")


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [
    lambda s: None, _never_filled, _garbage, _old_schema, lambda s: s.path.unlink(), lambda s: s.do("DROP TABLE messages")],
    ids=["not filled any more", "never filled", "garbage", "old schema", "gone", "no messages"])
async def test_a_store_that_is_stale_or_unreadable_is_unknown(fleet, store, broken):
    await store.run(fleet, 60)
    await fleet.ask()
    broken(store)
    await fleet.run(3600)
    assert fleet.sent == [] and fleet.why()[0].startswith("unknown: ")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_without_the_macs_own_messages_it_is_unknown(fleet, store, missing):
    await store.run(fleet, 60)
    await fleet.ask()
    if missing:
        store.do("DELETE FROM source_health WHERE source = 'iphone'")
    await store.run(fleet, 3600, "gvoice")
    assert fleet.sent == [] and fleet.why() == ["unknown: the text store is not up to date"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stops", ["6 h before", "after the question"])
async def test_another_line_that_is_not_read_any_more_is_named_and_silences_nothing(fleet, store, stops):
    if stops == "6 h before":
        await store.run(fleet, 6 * 3600, "iphone")
    else:
        await store.run(fleet, 60)
    await fleet.ask()
    await store.run(fleet, 3600, "iphone")
    assert [kind for kind, *_ in fleet.sent] == ["text", "call"] and fleet.why() == []
    named = [(row["event"], row["unread_lines"]) for row in fleet.ledger() if "unread_lines" in row]
    assert named == [("would_text", ["gvoice"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["iphone", "gvoice"])
async def test_his_text_in_the_store_cancels_also_when_a_line_stopped(fleet, store, line):
    """Also one that the stopped line still brought."""
    await store.run(fleet, 60)
    await fleet.ask()
    store.text("in", PHONE, None, source=line)
    fleet.clock.now += 6 * 3600
    store.filled("iphone")
    await fleet.run(60)
    assert fleet.sent == [] and fleet.why() == [f"owner event: imessage text ({line})"]


@pytest.mark.asyncio
async def test_a_store_without_an_id_for_him_is_unknown(fleet, store):
    fleet.gateways["default"].owner_ids = IDS
    await store.run(fleet, 60)
    await fleet.ask()
    await store.run(fleet, 1200)
    assert fleet.sent == [] and fleet.why() == ["unknown: no owner id for imessage"]


@pytest.mark.asyncio
async def test_an_id_without_a_store_is_unknown(fleet):
    fleet.start().owner_ids = {**IDS, "imessage": frozenset({PHONE})}
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(3600)
    assert fleet.sent == [] and fleet.why()[0].startswith("unknown: ")


@pytest.mark.asyncio
async def test_his_number_counts_as_yaml_reads_it(fleet, store, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"gateway:\n  owner_reach:\n    owner_ids:\n      discord: '{OWNER}'\n      imessage: [{PHONE}, Me@Example.com]\n")
    ids = owner_reach.configured_owner_ids()
    assert ids["imessage"] == {PHONE[1:], "Me@Example.com"}  # the plus is gone
    from gateway.owner_reach_texts import survey
    for sender in (PHONE, APPLE_ID):
        asked = store.clock()
        assert survey(fleet.root, ids["imessage"], asked, asked) == (asked, [])
        store.text("in", sender, None)
        assert survey(fleet.root, ids["imessage"], asked, asked) == ("owner event: imessage text (iphone)", [])
        store.do("DELETE FROM messages")


@pytest.mark.asyncio
async def test_a_text_cancels_the_question_of_every_gateway(fleet, store):
    _peer_state(fleet, "aegis")
    fleet.start("aegis").owner_ids = fleet.gateways["default"].owner_ids
    await store.run(fleet, 60)
    await fleet.ask()
    await fleet.ask("aegis", key="k2")
    store.text("in", PHONE, APPLE_ID)
    await store.run(fleet, 60)
    assert not any(g.questions for g in fleet.gateways.values()) and len(fleet.why()) == 2
