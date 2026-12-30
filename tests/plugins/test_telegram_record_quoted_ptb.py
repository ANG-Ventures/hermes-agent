"""``inbound_record.telegram_record``'s ``quoted``, read off messages the real python-telegram-bot parsed (t_8c269c7b)."""

import pytest

pytest.importorskip("telegram", reason="python-telegram-bot not installed")
from telegram import Message  # noqa: E402

from gateway import inbound_record  # noqa: E402

_BOT = {"id": 7, "is_bot": True, "first_name": "Apollo"}
_REPLY = {"reply_to_message": {"message_id": 9, "date": 1, "chat": {"id": 5, "type": "private"}, "from": _BOT,
                               "text": "Restart it?"}}


def _span(kind):
    return [{"type": kind, "offset": 0, "length": 3}]


@pytest.mark.parametrize("fields,quoted", [
    ({"text": "yes"}, False),
    ({"text": "yes", "entities": _span("bold")}, False),
    ({"text": "yes", **_REPLY}, False),   # a reply that quotes nothing: every word is his
    ({"caption": "yes"}, False),
    ({"text": "yes", **_REPLY, "quote": {"text": "Restart", "position": 0, "is_manual": True}}, True),
    ({"text": "yes", "quote": {"text": "Restart", "position": 0}}, True),   # the replied-to message is in another chat
    ({"text": "yes", "forward_origin": {"type": "hidden_user", "sender_user_name": "x", "date": 1}}, True),
    ({"text": "yes", "is_automatic_forward": True}, True),
    ({"text": "yes", "entities": _span("blockquote")}, True),
    ({"text": "yes", "entities": _span("expandable_blockquote")}, True),
    ({"caption": "yes", "caption_entities": _span("blockquote")}, True),
    ({"text": "yes", "via_bot": _BOT}, True),   # an inline bot wrote the words
    ({"rich_message": {"blocks": [{"type": "blockquote", "text": "yes"}]}}, None),   # words the record does not hold
    ({}, None),
], ids=["typed", "bold", "plain reply", "caption", "reply quote", "quote from another chat", "forward",
        "automatic forward", "blockquote", "expandable blockquote", "caption blockquote", "inline bot", "rich message",
        "no text"])
def test_the_record_says_whether_the_message_holds_a_quote(fields, quoted):
    """t_8c269c7b: hermes-home approves by a typed Telegram message only on ``quoted: false``. Built from the update's
    JSON by the real library, so the shapes are Telegram's."""
    message = Message.de_json({"message_id": 1, "date": 1, "chat": {"id": 5, "type": "private"},
                               "from": {"id": 5, "is_bot": False, "first_name": "Ace"}, **fields}, None)
    assert inbound_record.telegram_record(message)["quoted"] is quoted
