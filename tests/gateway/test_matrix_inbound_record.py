"""Matrix provenance is SDK evidence, not a claim inside an event body."""
from enum import IntEnum
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import inbound_record
from gateway.config import PlatformConfig
from plugins.platforms.matrix.adapter import MatrixAdapter
from plugins.platforms.matrix.evidence import matrix_record


class Trust(IntEnum):
    UNVERIFIED = 0
    CROSS_SIGNED_TOFU = 100
    CROSS_SIGNED_TRUSTED = 200
    VERIFIED = 300


def event(**content):
    return SimpleNamespace(sender="@alice:example.org", room_id="!room:example.org", event_id="$evt",
                           timestamp=1797550200000, content={"msgtype": "m.text", "body": "hello", **content})


def sdk_event():
    types = pytest.importorskip("mautrix.types")
    from mautrix.client import SyncStream
    ev = types.Event.deserialize(dict(type="m.room.message", sender="@alice:example.org", room_id="!room:example.org",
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
