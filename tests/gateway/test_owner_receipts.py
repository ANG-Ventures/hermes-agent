"""Signed receipts of the owner's messages: written only from a platform's own raw event, checkable with ssh-keygen."""

import base64
import hashlib
import json
import shutil
import subprocess
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from gateway import owner_receipts
from gateway.config import Platform
from gateway.owner_receipts import OwnerReceipts, Signer
from gateway.platforms.base_owner_intake import OwnerIntakeMixin
from plugins.platforms.discord.adapter_owner_intake import discord_receipts
from plugins.platforms.matrix.adapter_sync import matrix_receipts
from plugins.platforms.telegram.telegram_intake import telegram_receipts

HIM = {"discord": "117431298246705156", "telegram": "571820863", "matrix": "@ace:x"}
SENT = datetime(2026, 12, 29, 12, 0, 5, tzinfo=timezone.utc)


def _key(folder, host="host-a"):
    private = Ed25519PrivateKey.generate()
    folder.mkdir(exist_ok=True)
    key = folder / "signing.key"
    key.write_bytes(private.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()))
    public = private.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
    (folder / "signing.key.pub").write_text(f"{public} {host}\n")
    return key


@pytest.fixture
def book(tmp_path, monkeypatch):
    receipts = OwnerReceipts(Signer(_key(tmp_path / "etc")), tmp_path / "state/ledger.jsonl", "default",
                             {k: frozenset({v}) for k, v in HIM.items()})
    monkeypatch.setattr(owner_receipts, "_active", receipts)
    monkeypatch.setattr(owner_receipts, "_failed", set())
    return receipts


def _adapter(platform, profile=None):
    adapter = OwnerIntakeMixin()
    adapter.platform = Platform(platform)
    if profile:
        adapter._hermes_profile_name = profile
    return adapter


def _rows(book):
    book.flush()
    if not book.ledger.exists():
        return []
    return [json.loads(json.loads(line)["body"]) for line in book.ledger.read_text().splitlines()]


def _events(book):
    return [(r["event"], r["message_id"]) for r in _rows(book)]


def _discord(event="MESSAGE_CREATE", **over):
    data = {"id": "1587494507790729327", "channel_id": "1480524732964270000", "type": 0, "content": "restart it",
            "author": {"id": HIM["discord"], "username": "ace"}, **over}
    return json.dumps({"t": event, "s": 1, "op": 0, "d": {k: v for k, v in data.items() if v is not None}})


def _telegram(field="message", **over):
    message = SimpleNamespace(**{
        "from_user": SimpleNamespace(id=int(HIM["telegram"])), "chat": SimpleNamespace(id=int(HIM["telegram"])),
        "message_id": 4649, "date": SENT, "text": "yes rewrite it", "sender_chat": None, "via_bot": None, **over})
    update = {"message": None, "edited_message": None, "callback_query": None, field: message}
    return SimpleNamespace(**update, effective_message=message, effective_user=message.from_user)


def _matrix(*events):
    events = [{"type": "m.room.message", "sender": HIM["matrix"], "event_id": "$1", "origin_server_ts": 1798550000000,
               "content": {"msgtype": "m.text", "body": "restart"}, **e} for e in events]
    return {"rooms": {"join": {"!r:x": {"timeline": {"events": events}}}}}


def test_a_receipt_says_who_where_when_and_only_a_hash_of_the_words(book):
    _adapter("telegram", "chiron").read_receipts(telegram_receipts, _telegram())
    row, = _rows(book)
    at = row.pop("at")
    assert abs(at - time.time()) < 60
    assert row == {
        "v": 1, "host": "host-a", "profile": "chiron", "platform": "telegram", "event": "message",
        "chat_id": HIM["telegram"], "message_id": "4649", "sender_id": HIM["telegram"], "sent_at": SENT.timestamp(),
        "kind": "text", "forwarded": False, "edited": False,
        "text_sha256": hashlib.sha256(b"yes rewrite it").hexdigest()}
    assert "rewrite" not in book.ledger.read_text()
    assert book.ledger.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs OpenSSH")
def test_openssh_accepts_the_signature_and_refuses_a_changed_body(book, tmp_path):
    _adapter("discord").read_receipts(discord_receipts, _discord())
    book.flush()
    line = json.loads(book.ledger.read_text())
    kind, blob, host = (tmp_path / "etc/signing.key.pub").read_text().split()
    (tmp_path / "allowed").write_text(f"{host} {kind} {blob}\n")
    (tmp_path / "sig").write_text("-----BEGIN SSH SIGNATURE-----\n" + "\n".join(
        line["sig"][i:i + 70] for i in range(0, len(line["sig"]), 70)) + "\n-----END SSH SIGNATURE-----\n")

    def verify(body):
        return subprocess.run(["ssh-keygen", "-Y", "verify", "-f", tmp_path / "allowed", "-I", host, "-n",
                               "hermes-owner-receipt", "-s", tmp_path / "sig"], input=body.encode(),
                              capture_output=True).returncode
    assert verify(line["body"]) == 0
    assert verify(line["body"].replace('"edited": false', '"edited": true')) != 0


@pytest.mark.parametrize("raw", [
    _discord(author={"id": "999999999999999999"}, content=f"<@{HIM['discord']}> yes, restart"),
    _discord(webhook_id="1", author={"id": HIM["discord"]}),
    _discord(author={"id": HIM["discord"], "bot": True}),
    _discord(type=6),
    _discord(type=20),
    json.dumps({"t": "INTERACTION_CREATE", "d": {"member": {"user": {"id": HIM["discord"]}}, "x": "\"MESSAGE_CREATE\""}}),
])
def test_discord_signs_only_what_he_wrote_himself(book, raw):
    _adapter("discord").read_receipts(discord_receipts, raw)
    assert _rows(book) == []


def test_a_discord_forward_and_a_voice_note_say_so(book):
    adapter = _adapter("discord")
    adapter.read_receipts(discord_receipts, _discord(id="1587494507790729001", message_reference={"type": 1}))
    adapter.read_receipts(discord_receipts, _discord(id="1587494507790729002", message_snapshots=[{}]))
    adapter.read_receipts(discord_receipts, _discord(id="1587494507790729003", flags=1 << 13, content=""))
    adapter.read_receipts(discord_receipts, _discord(id="1587494507790729004", type=19, message_reference={"type": 0}))
    assert [(r["forwarded"], r["kind"]) for r in _rows(book)] == [
        (True, "text"), (True, "text"), (False, "voice"), (False, "text")]


def test_discord_edits_and_deletions_follow_a_signed_message(book):
    adapter = _adapter("discord")
    gone = {"content": None, "author": None, "type": None}
    adapter.read_receipts(discord_receipts, _discord("MESSAGE_DELETE", **gone))  # never signed: nothing to take back
    adapter.read_receipts(discord_receipts, _discord())
    adapter.read_receipts(discord_receipts, _discord())  # the same frame again
    adapter.read_receipts(discord_receipts, _discord("MESSAGE_UPDATE", embeds=[{}]))  # a link unfurled
    adapter.read_receipts(discord_receipts, _discord("MESSAGE_UPDATE", author=None, edited_timestamp="2026-12-29T00:00:00"))
    adapter.read_receipts(discord_receipts, _discord("MESSAGE_DELETE_BULK", id=None, ids=["5", "1587494507790729327"], **gone))
    mid = "1587494507790729327"
    assert _events(book) == [("message", mid), ("edited", mid), ("retracted", mid)]


@pytest.mark.parametrize("update", [
    _telegram(from_user=SimpleNamespace(id=999)),
    _telegram(sender_chat=SimpleNamespace(id=-100)),
    _telegram("channel_post"),
    _telegram("business_message"),
    # he pressed a button under the bot's own message
    SimpleNamespace(message=None, edited_message=None, callback_query=object(), effective_user=SimpleNamespace(id=571820863),
                    effective_message=_telegram().message),
])
def test_telegram_signs_only_what_he_wrote_to_the_bot(book, update):
    _adapter("telegram").read_receipts(telegram_receipts, update)
    assert _rows(book) == []


def test_a_telegram_forward_an_inline_bots_text_and_an_edit_say_so(book):
    adapter = _adapter("telegram")
    adapter.read_receipts(telegram_receipts, _telegram(message_id=1, forward_origin=object()))
    adapter.read_receipts(telegram_receipts, _telegram(message_id=2, via_bot=SimpleNamespace(id=7)))
    adapter.read_receipts(telegram_receipts, _telegram("edited_message", message_id=3, edit_date=SENT))
    assert [(r["event"], r["forwarded"], r["edited"]) for r in _rows(book)] == [
        ("message", True, False), ("message", True, False), ("edited", False, True)]


def test_two_bots_of_one_gateway_can_hold_the_same_message_id(book):
    for profile in (None, "chiron", "chiron"):
        _adapter("telegram", profile).read_receipts(telegram_receipts, _telegram())
    assert [r["profile"] for r in _rows(book)] == ["default", "chiron"]


def test_matrix_messages_edits_and_redactions(book):
    adapter = _adapter("matrix")
    adapter.read_receipts(matrix_receipts, _matrix(
        {}, {"event_id": "$2", "sender": "@ace:elsewhere"}, {"event_id": "$3", "content": {}},
        {"event_id": "$4", "type": "m.room.encrypted", "content": {"ciphertext": "x"}},
        {"event_id": "$5", "content": {"msgtype": "m.text", "body": "* no", "m.relates_to": {"rel_type": "m.replace", "event_id": "$1"}}},
        {"event_id": "$6", "type": "m.room.redaction", "sender": "@other:x", "redacts": "$1", "content": {}},
        {"event_id": "$7", "type": "m.room.redaction", "redacts": "$never", "content": {}}))
    assert _events(book) == [("message", "$1"), ("edited", "$1"), ("retracted", "$1")]
    assert _rows(book)[0]["sent_at"] == 1798550000.0


def test_a_restarted_gateway_still_knows_what_it_signed(book, tmp_path, monkeypatch):
    _adapter("discord").read_receipts(discord_receipts, _discord())
    book.flush()
    with book.ledger.open("a") as fh:
        fh.write('{"body": "torn')
    again = OwnerReceipts(book.signer, book.ledger, "default", book.owner_ids)
    monkeypatch.setattr(owner_receipts, "_active", again)
    _adapter("discord").read_receipts(discord_receipts, _discord())
    assert again.knows("discord", "default", "1480524732964270000", "1587494507790729327")
    again.flush()
    assert book.ledger.read_text().count("\n") == 1


def test_a_reader_that_fails_costs_only_the_receipt(book, caplog):
    adapter = _adapter("discord")
    adapter.read_receipts(discord_receipts, _discord(id="not a number"))
    adapter.read_receipts(discord_receipts, _discord())
    assert len(_rows(book)) == 1
    assert "restart it" not in caplog.text


@pytest.mark.asyncio
async def test_listen_is_off_without_a_key_and_on_with_one(tmp_path, monkeypatch):
    monkeypatch.setattr(owner_receipts, "_active", None)
    monkeypatch.setattr(owner_receipts, "ledger_path", lambda: tmp_path / "state/ledger.jsonl")
    config = {"gateway": {"owner_reach": {"owner_ids": {"telegram": 571820863}}}}
    monkeypatch.setattr("hermes_cli.config.read_host_root_config", lambda: config)
    monkeypatch.setattr(owner_receipts, "KEY", tmp_path / "etc/signing.key")
    await owner_receipts.listen()
    assert owner_receipts._active is None
    _key(tmp_path / "etc", "ace-ai")
    await owner_receipts.listen()
    assert owner_receipts._active.owner_ids == {"telegram": frozenset({"571820863"})}
    assert owner_receipts._active.signer.host == "ace-ai"
    config["gateway"]["owner_receipts"] = {"owner_ids": {"discord": "1"}}
    await owner_receipts.listen()
    assert owner_receipts._active.owner_ids == {"discord": frozenset({"1"})}
    _key(tmp_path / "other")
    shutil.copy(tmp_path / "other/signing.key.pub", tmp_path / "etc/signing.key.pub")  # another key's name
    await owner_receipts.listen()
    assert owner_receipts._active is None


@pytest.mark.asyncio
async def test_the_discord_socket_and_the_matrix_sync_hand_their_raw_events_over(book, monkeypatch):
    from plugins.platforms.discord.adapter_owner_intake import DiscordOwnerIntakeMixin
    from tests.gateway.test_owner_reach import Clock
    from tests.gateway.test_owner_reach_faults import MatrixWire

    class Discord(DiscordOwnerIntakeMixin, OwnerIntakeMixin):
        platform = Platform.DISCORD

    handlers = {}
    Discord()._register_owner_intake(SimpleNamespace(event=lambda fn: handlers.setdefault(fn.__name__, fn)))
    await handlers["on_socket_raw_receive"](_discord())
    clock = Clock()
    wire = MatrixWire(monkeypatch, clock, "")
    try:
        wire.server += _matrix({})["rooms"]["join"]["!r:x"]["timeline"]["events"]
        await wire.answer()
    finally:
        wire.close()
    assert [r["platform"] for r in _rows(book)] == ["discord", "matrix"]


def test_the_signature_blob_names_the_key_it_was_made_with(book):
    assert book.signer._public in base64.b64decode(book.signer.sign(b"x"))
