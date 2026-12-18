"""Matrix provenance is SDK evidence, not a claim inside an event body."""
from enum import IntEnum
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import inbound_record
from gateway.config import PlatformConfig
from plugins.platforms.matrix.adapter import MatrixAdapter
from plugins.platforms.matrix import evidence
from plugins.platforms.matrix.evidence import matrix_record, original_ts_seconds
from tests.agent.test_redact_cards import MC, VISA, _cfg
from hermes_state import SessionDB

NOW = 1797550260.0  # one minute after the fixtures' origin_server_ts


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch):
    """The fixtures' origin_server_ts is a fixed instant; the future bound reads the host clock, so pin it."""
    monkeypatch.setattr(evidence.time, "time", lambda: NOW)


class Trust(IntEnum):
    UNVERIFIED = 0
    CROSS_SIGNED_TOFU = 100
    CROSS_SIGNED_TRUSTED = 200
    VERIFIED = 300


def event(**content):
    return SimpleNamespace(sender="@alice:example.org", room_id="!room:example.org", event_id="$evt",
                           timestamp=1797550200000, content={"msgtype": "m.text", "body": "hello", **content})


def sdk_event(room_id="!room:example.org"):
    types = pytest.importorskip("mautrix.types")
    from mautrix.client import SyncStream
    ev = types.Event.deserialize(dict(type="m.room.message", sender="@alice:example.org", room_id=room_id,
                                      event_id="$evt", origin_server_ts=1797550200000,
                                      content=dict(msgtype="m.text", body="!model")))
    ev.source = SyncStream.JOINED_ROOM | SyncStream.TIMELINE
    return ev


def test_untrusted_content():
    e = event(sender_id="@fake:evil", encrypted=True, verified_sender=True, device_verified=True,
              mautrix={"trust_state": 300, "was_encrypted": True})
    rec = matrix_record(e, e.content, pending=True)
    assert rec["sender_id"] == "@alice:example.org"
    assert rec["verified_sender"] is rec["encrypted"] is rec["device_verified"] is False
    assert rec["date"] == 1797550200
    assert rec["text"] == "hello"


@pytest.mark.parametrize("field", ["sender", "room_id", "timestamp", "event_id"])
def test_missing_envelope(field):
    e = event()
    setattr(e, field, None)
    assert matrix_record(e, e.content, pending=True) is None


@pytest.mark.parametrize("extra,flag", [({"m.relates_to": {"m.in_reply_to": {}}}, "quoted"),
                                         ({"m.new_content": {}}, "edited"),
                                         ({"m.relates_to": {"rel_type": "m.replace"}}, "edited"),
                                         ({"org.matrix.mscXXXX.forwarded": False}, "forwarded"),
                                         ({"formatted_body": "<mx-reply>hi</mx-reply>"}, "quoted")])
def test_restrictions(extra, flag):
    e = event(**extra)
    assert matrix_record(e, e.content, pending=True)[flag] is True


def test_real_sdk_trust_identity_not_numeric_value():
    e = sdk_event()
    from mautrix.types import TrustState
    from mautrix.client import SyncStream
    for trust in (300, "verified", Trust.VERIFIED, TrustState.CROSS_SIGNED_TOFU, TrustState.UNVERIFIED,
                  TrustState.UNKNOWN_DEVICE, None):
        e["mautrix"] = dict(trust_state=trust, was_encrypted=True, forwarded_keys=False)
        assert not matrix_record(e, e.content.serialize(), pending=True)["verified_sender"]
    e["mautrix"]["trust_state"] = TrustState.VERIFIED
    assert not matrix_record(e, e.content.serialize(), pending=False)["verified_sender"]
    e["mautrix"]["forwarded_keys"] = True
    assert not matrix_record(e, e.content.serialize(), pending=True)["verified_sender"]
    e["mautrix"].pop("forwarded_keys")
    assert not matrix_record(e, e.content.serialize(), pending=True)["verified_sender"]
    e["mautrix"]["forwarded_keys"] = False
    e.source = SyncStream.LEFT_ROOM | SyncStream.TIMELINE
    assert not matrix_record(e, e.content.serialize(), pending=True)["verified_sender"]


def adapter():
    a = MatrixAdapter(PlatformConfig(enabled=True, token="test", extra={
        "homeserver": "https://example.org", "user_id": "@bot:example.org"}))
    a._user_id = "@bot:example.org"
    a._startup_ts = 0
    a._text_batch_delay_seconds = 0
    a._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
        display_name="test", room_topic=None, server_name="example.org", chat_type="dm"))
    a._get_display_name = AsyncMock(return_value="Alice")
    a._background_read_receipt = MagicMock()
    a._record_delivered = MagicMock()
    a._release_encrypted = MagicMock()
    a.handle_message = AsyncMock()
    return a


@pytest.mark.asyncio
async def test_dispatch_and_existing_gateway_metadata():
    e = sdk_event()
    from mautrix.types import TrustState
    e["mautrix"] = dict(trust_state=TrustState.VERIFIED, was_encrypted=True, forwarded_keys=False)
    a = adapter()
    a._pending_encrypted[e.event_id] = 1.0
    await a._on_room_message(e)
    msg = a.handle_message.await_args.args[0]
    rec = json.loads(json.dumps(inbound_record.display_metadata(msg)))["inbound_record"]
    assert rec["verified_sender"] is rec["device_verified"] is rec["encrypted"] is True
    assert rec["event_id"] == rec["message_id"] == msg.message_id == "$evt"
    assert rec["room_id"] == msg.source.chat_id == "!room:example.org"
    assert rec["text"] == "!model" and msg.text == "/model"
    assert not any(rec[k] for k in ("edited", "forwarded", "quoted", "shared_voice"))
    assert rec["kind"] == "text" and rec["platform"] == "matrix"
    inbound_record.mark_merged(msg)
    assert inbound_record.display_metadata(msg)["inbound_record"]["merged"]
    msg.internal = True
    assert not inbound_record.display_metadata(msg)


@pytest.mark.asyncio
async def test_voice_fails_closed_and_does_not_borrow_mention_proof():
    a = adapter()
    e = event(msgtype="m.audio", **{"org.matrix.msc3245.voice": {}})
    await a._on_room_message(e)
    msg = a.handle_message.await_args.args[0]
    rec = inbound_record.display_metadata(msg)["inbound_record"]
    assert rec["kind"] == "voice" and rec["shared_voice"] and not rec["verified_sender"]
    await a._handle_media_message(e.room_id, e.sender, "$parked", 0, e.content, {}, "m.audio", mention_claimed=True)
    assert not inbound_record.display_metadata(a.handle_message.await_args.args[0])


MODERN_ROOM = "!31hneApxJ_1o-63DmFrpeqnkFfWppnzWso1JvH3ogLM"   # room v12: create-event hash, no server part


@pytest.mark.parametrize("room", [MODERN_ROOM, "!room:example.org", "!room:example.org:8448", "!a-b_c:sub.example.org"])
def test_room_ids_the_shopper_gate_accepts(room):
    e = event()
    e.room_id = room
    rec = matrix_record(e, e.content, pending=True, now=NOW)
    assert rec is not None and rec["room_id"] == rec["chat_id"] == room


@pytest.mark.parametrize("room", ["", "!", "room:example.org", "#alias:example.org", "!bad room", "!r:ex ample.org",
                                  "!r:example.org:port", "!" + "a" * 256, "!r\n:example.org", 12])
def test_room_ids_outside_the_shopper_shape_fail_closed(room):
    e = event()
    e.room_id = room
    assert matrix_record(e, e.content, pending=True, now=NOW) is None


@pytest.mark.parametrize("stamp,date", [(1797550200000, 1797550200), (1797550200123, 1797550200.123),
                                        (int(NOW * 1000) + 119_000, NOW + 119)])
def test_original_timestamp_is_kept_exactly(stamp, date):
    e = event()
    e.timestamp = stamp
    assert matrix_record(e, e.content, pending=True, now=NOW)["date"] == date


@pytest.mark.parametrize("stamp", [None, 0, -1, True, 1797550200.0, "1797550200000", 1797550200,  # seconds-scaled
                                   1_399_999_999_999, 2**53, int(NOW * 1000) + 121_000])
def test_missing_invalid_or_future_timestamp_fails_closed(stamp):
    e = event()
    e.timestamp = stamp
    assert original_ts_seconds(stamp, NOW) is None
    assert matrix_record(e, e.content, pending=True, now=NOW) is None


def test_future_bound_follows_the_host_clock():
    stamp = int(NOW * 1000) + 600_000
    assert original_ts_seconds(stamp, NOW) is None
    assert original_ts_seconds(stamp, NOW + 600) == stamp / 1000


@pytest.mark.asyncio
async def test_modern_room_original_timestamp_survives_to_trusted_metadata():
    e = sdk_event(MODERN_ROOM)
    from mautrix.types import TrustState
    e["mautrix"] = dict(trust_state=TrustState.CROSS_SIGNED_TRUSTED, was_encrypted=True, forwarded_keys=False)
    a = adapter()
    a._pending_encrypted[e.event_id] = 1.0
    await a._on_room_message(e)
    msg = a.handle_message.await_args.args[0]
    rec = json.loads(json.dumps(inbound_record.display_metadata(msg)))["inbound_record"]
    assert rec["room_id"] == rec["chat_id"] == msg.source.chat_id == MODERN_ROOM
    assert rec["verified_sender"] is rec["device_verified"] is rec["encrypted"] is True
    assert rec["date"] == 1797550200  # origin_server_ts, not the gateway's receive time
    assert rec["date"] != msg.timestamp.timestamp()


@pytest.mark.asyncio
async def test_unknown_timestamp_dispatches_without_a_record():
    e = sdk_event(MODERN_ROOM)
    from mautrix.types import TrustState
    e["mautrix"] = dict(trust_state=TrustState.VERIFIED, was_encrypted=True, forwarded_keys=False)
    e.timestamp = 0
    a = adapter()
    a._pending_encrypted[e.event_id] = 1.0
    await a._on_room_message(e)
    msg = a.handle_message.await_args.args[0]
    assert inbound_record.display_metadata(msg) == {}   # delivered, but proves nothing



def test_pinned_clock_is_what_the_record_reads():
    assert matrix_record(event(), event().content, pending=True)["date"] == 1797550200
    assert matrix_record(event(), event().content, pending=True, now=NOW - 1000) is None   # explicit now wins


# t_d3f783da: the gateway masks card numbers in inbound user text when security.mask_card_numbers_user_messages
# is on; the Matrix record must never store the unmasked original, and a masked record approves nothing.
CARD_TEXT = f"pay with {VISA} and {MC}"


def test_record_text_masked_and_fails_closed_when_gateway_masks():
    e = event(body=CARD_TEXT)
    with _cfg(mask_card_numbers_user_messages=True):
        rec = matrix_record(e, e.content, pending=True)
    assert VISA not in rec["text"] and MC not in rec["text"]
    assert rec["text"].endswith(MC[-4:]) and "XXXX" in rec["text"]
    assert rec["redacted"] is True and rec["edited"] is True


def test_record_unchanged_when_mask_off_or_nothing_to_mask():
    e = event(body=CARD_TEXT)
    with _cfg(mask_card_numbers_user_messages=False):
        rec = matrix_record(e, e.content, pending=True)
    assert rec["text"] == CARD_TEXT and "redacted" not in rec and rec["edited"] is False
    with _cfg(mask_card_numbers_user_messages=True):
        rec = matrix_record(event(), event().content, pending=True)
    assert rec["text"] == "hello" and "redacted" not in rec and rec["edited"] is False


def _persist(tmp_path, msg):
    """The user row as the turn writes it: content through the gateway's inbound mask (agent/turn_context.py),
    display_metadata straight from the event's record."""
    from agent.redact_cards import mask_user_message_content
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("s1", source="matrix")
    with _cfg(mask_card_numbers_user_messages=True):
        content = mask_user_message_content(msg.text)
    db.append_message("s1", "user", content, display_metadata=inbound_record.display_metadata(msg),
                      platform_message_id=msg.message_id)
    stored = db.get_messages("s1")[0]["display_metadata"]["inbound_record"]
    db.close()
    raw = (tmp_path / "state.db").read_bytes().decode("latin-1")
    for side in tmp_path.glob("state.db-wal"):
        raw += side.read_bytes().decode("latin-1")
    return stored, raw


@pytest.mark.asyncio
async def test_trusted_encrypted_card_message_persists_masked_and_approves_nothing(tmp_path):
    e = sdk_event()
    from mautrix.types import TrustState
    e.content.body = CARD_TEXT
    e["mautrix"] = dict(trust_state=TrustState.VERIFIED, was_encrypted=True, forwarded_keys=False)
    a = adapter()
    a._pending_encrypted[e.event_id] = 1.0
    with _cfg(mask_card_numbers_user_messages=True):
        await a._on_room_message(e)
    msg = a.handle_message.await_args.args[0]
    stored, raw = _persist(tmp_path, msg)
    assert stored["verified_sender"] is True            # identity evidence intact ...
    assert stored["redacted"] is stored["edited"] is True  # ... but the words are not the sender's: no approval
    assert VISA not in stored["text"] and MC not in stored["text"]
    assert "pay with" in raw and VISA not in raw and MC not in raw


@pytest.mark.asyncio
async def test_voice_transcript_with_card_persists_masked(tmp_path):
    a = adapter()
    e = event(msgtype="m.audio", body="clip.ogg", **{"org.matrix.msc3245.voice": {}})
    with _cfg(mask_card_numbers_user_messages=True):
        await a._on_room_message(e)
        msg = a.handle_message.await_args.args[0]
        inbound_record.attach_transcript(msg, ["/tmp/clip.ogg"],
                                         [{"path": "/tmp/clip.ogg", "transcript": CARD_TEXT, "provider": "local"}])
    stored, raw = _persist(tmp_path, msg)
    assert VISA not in stored["transcript"] and stored["redacted"] is stored["edited"] is True
    assert VISA not in raw and MC not in raw
