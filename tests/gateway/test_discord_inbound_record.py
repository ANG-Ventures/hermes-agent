"""A Discord message that opens a turn is stored with its sender's id, as a Telegram or Matrix one is (t_dd6ceb09): the
real adapter's intake, the real turn handler, and the text the model gets, which the record does not change. The stored
row of a real gateway is in tests/e2e/core/platforms/test_discord_sender_recorded.py.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from gateway import inbound_record
from gateway.config import Platform
from gateway.platforms.base import merge_pending_message_event
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tests.agent.test_redact_cards import VISA, _cfg
from tests.gateway.test_discord_turn_prompt_parity import _DM, _USER, _Text, _Thread, _adapter
from tests.gateway.test_inbound_record_card_mask import KNOB, _opened_turn_metadata, _spool
from tests.gateway.test_steer_inbound_record import _agent, _runner, _steer, _steer_row

SENT = datetime(2027, 1, 1, 9, tzinfo=UTC)
CHATS = {"dm": _DM(500), "channel": _Text(700), "thread": _Thread(800, _Text(700))}


async def _message(monkeypatch, channel, text="ship the docs", message_id=123, **fields):
    """The event the adapter's own intake hands the gateway for one message of Alice's."""
    adapter = _adapter(monkeypatch, channel.id)
    sent = {"mentions": [], "attachments": [], "reference": None, "guild": getattr(channel, "guild", None), **fields}
    await adapter._handle_message(SimpleNamespace(id=message_id, content=text, created_at=SENT, channel=channel, author=_USER, **sent))
    return adapter.handle_message.await_args.args[0]


def _record(event):
    return inbound_record.display_metadata(event)[inbound_record.KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", CHATS)
async def test_the_row_of_a_turn_names_who_sent_its_message(monkeypatch, chat):
    channel = CHATS[chat]
    event = await _message(monkeypatch, channel)
    stored = json.loads(json.dumps(await _opened_turn_metadata(_runner(), monkeypatch, event)))
    assert stored["inbound_record"] == {
        "platform": "discord", "from_id": str(_USER.id), "chat_id": str(channel.id), "message_id": "123", "date": SENT.timestamp(),
        "kind": "text", "text": "ship the docs", "forwarded": False, "edited": False, "quoted": False}


@pytest.mark.asyncio
async def test_the_record_says_what_is_not_plainly_the_senders(monkeypatch):
    channel = CHATS["thread"]
    edited = _record(await _message(monkeypatch, channel, edited_at=SENT))
    quoting = _record(await _message(monkeypatch, channel, "> drop it\nno"))
    forward = _record(await _message(monkeypatch, channel, "", message_snapshots=[SimpleNamespace(content="drop it", attachments=[])]))
    assert [(r["edited"], r["quoted"], r["forwarded"]) for r in (edited, quoting, forward)] == [
        (True, False, False), (False, True, False), (False, True, True)]
    first, second = await _message(monkeypatch, channel), await _message(monkeypatch, channel, "and the rest", 124)
    merge_pending_message_event(pending := {"k": first}, "k", second, merge_text=True)
    assert _record(pending["k"])["merged"] is True and _record(pending["k"])["message_id"] == "123"


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", CHATS)
async def test_the_model_gets_the_same_text_with_the_record(monkeypatch, tmp_path, chat):
    from gateway.fork_ext import restart_followups
    monkeypatch.setattr("gateway.session._discord_tools_loaded", lambda: True)
    channel, seen = CHATS[chat], []
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / f"spool{len(seen)}")
    for recorded in (True, False):
        event = await _message(monkeypatch, channel, f"<@999> pay {VISA} for order 1234567890123456")
        assert inbound_record.KEY in event.metadata
        if not recorded:
            event.metadata = {}
        runner = _runner()
        with _cfg(**{KNOB: True}):
            after_restart = (await _spool(runner, event, None))[1]
            seen.append([await runner._prepare_inbound_message_text(event=one, source=one.source, history=[]) for one in (event, after_restart)])
    assert seen[0] == seen[1] and "[Triggering message id: `123`" in seen[0][0]


@pytest.mark.asyncio
async def test_a_message_steered_into_a_turn_is_handled_as_before(monkeypatch):
    """Its envelope names the sender. With the record, an unread steer's own turn would get the message id: another text
    for the model (the triggering-message note) and a reply that quotes the message."""
    runner, agent = _runner(), _agent()
    event = await _message(monkeypatch, CHATS["thread"])
    await _steer(runner, agent, event)
    row = _steer_row(agent)
    assert '"user_id": "42"' in row["content"] and not row.get("display_metadata")
    await _steer(runner, agent, event)
    from gateway.run_busy import leftover_steer_display_metadata
    meta = leftover_steer_display_metadata(agent, text := agent._drain_pending_steer())
    assert meta == {} and runner._carry_over_event("key", event.source, text, meta).message_id is None


@pytest.mark.parametrize(("own", "heard", "transcript"), [
    ((), {"bob.ogg": "purple plan"}, None),
    (("a.ogg",), {"a.ogg": "ship it", "bob.ogg": "purple plan"}, "ship it"),
    (("a.ogg",), {"a.ogg": None, "bob.ogg": "purple plan"}, None),
    (("pic.png", "a.ogg", "b.ogg"), {"a.ogg": "ship it", "b.ogg": "today"}, "ship it\ntoday"),
], ids=["typed reply", "spoken reply", "his clip failed", "several files"])
def test_the_transcript_is_of_the_senders_own_clips(own, heard, transcript):
    """A turn also gets the clips of the message its sender replied to (t_ae5e5e2d)."""
    event = MessageEvent(text="", message_id="123", source=SessionSource(platform=Platform.DISCORD, chat_id="9"))
    event.record_sender(from_id="42", chat_id="9", text="", kind="photo" if "pic.png" in own else "voice" if own else "text",
                        forwarded=False, edited=False)
    event.record_said("", [f"/cache/{name}" for name in own])
    clips = [{"path": f"/cache/{name}", "transcript": words, "provider": "fake"} for name, words in heard.items()]
    inbound_record.attach_transcript(event, [clip["path"] for clip in clips], clips)
    assert _record(event)["transcript"] == transcript
