"""Buttons under a ``clarify(wait=false)`` question on Telegram: a tap finds its question by the id in its button.

What every platform shares (claims, tap records, refusals of the runner) is tested through Discord in
``test_discord_ask_buttons.py``. A "restart" here is a second adapter over the same HERMES_HOME. Taps enter through the
adapter's real callback dispatch, replies through its real event builder.
"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import MessageType
from gateway.run_turn_runner_clarify_delivery import ask_poster
from gateway.session import SessionSource
from plugins.platforms.telegram import adapter as telegram_adapter

OWNER, OTHER, GROUP = "42", "77", "-100555"


@pytest.fixture(autouse=True)
def keyboard(monkeypatch):
    """Most test lanes run without python-telegram-bot, where these classes are stand-ins that keep nothing."""
    monkeypatch.setattr(telegram_adapter, "InlineKeyboardButton", lambda text, callback_data: SimpleNamespace(
        text=text, callback_data=callback_data))
    monkeypatch.setattr(telegram_adapter, "InlineKeyboardMarkup", lambda rows: SimpleNamespace(inline_keyboard=rows))


async def _accept(event):
    event._gateway_accepted = True  # what BasePlatformAdapter.handle_message leaves on an admitted event


def _adapter(**extra):
    adapter = telegram_adapter.TelegramAdapter(PlatformConfig(enabled=True, token="t", extra=extra))
    adapter._bot, adapter._app = AsyncMock(username="hermes_bot"), MagicMock()
    ids = iter(range(9001, 9100))
    adapter._bot.send_message = AsyncMock(side_effect=lambda **kw: SimpleNamespace(
        message_id=next(ids), chat_id=kw["chat_id"], message_thread_id=kw.get("message_thread_id")))
    adapter.set_authorization_check(lambda user_id, *_a, **_k: user_id in {OWNER, OTHER})
    adapter.handle_message = AsyncMock(side_effect=_accept)
    return adapter


def _source(user_id=OWNER, **kw):
    return SessionSource(**{"platform": Platform.TELEGRAM, "chat_id": OWNER, "chat_type": "dm", "user_id": user_id, **kw})


def _question(text="Ship it now?", *, irreversible=False, prefix="", **kw):
    return {"question": text, "choices": ["Yes, ship it", "Wait"], "irreversible": irreversible, "prefix": prefix, **kw}


async def _ask(adapter, *questions, source=None, metadata=None):
    source = source or _source()
    return await adapter.send_ask(source.chat_id, list(questions), source=source,
                                  session_key=adapter._source_session_key(source), metadata=metadata)


def _posts(adapter):
    return [call.kwargs for call in adapter._bot.send_message.await_args_list]


def _buttons(post):
    markup = post.get("reply_markup")
    return [button for row in markup.inline_keyboard for button in row] if markup else []


def _tap(button, user_id=OWNER, *, message=None):
    user = SimpleNamespace(id=int(user_id), first_name="u", full_name="u", is_bot=False)
    return SimpleNamespace(id="cq1", data=button.callback_data, from_user=user, message=message,
                           inline_message_id=None, answer=AsyncMock())


async def _press(adapter, tap):
    await adapter._handle_callback_query(SimpleNamespace(callback_query=tap, update_id=1), None)
    return tap


def _toast(tap):
    tap.answer.assert_awaited_once()
    return tap.answer.await_args.kwargs["text"]


def _open(adapter):
    return len(list(adapter._asks_dir.glob("*.json")))


@pytest.mark.asyncio
async def test_each_question_is_its_own_message_and_a_tap_answers_that_question():
    adapter = _adapter()
    await _ask(adapter, *(_question(f"Q{i} <b>?", prefix=f"{i}. ") for i in range(1, 6)))
    posts = _posts(adapter)
    assert [post["text"] for post in posts] == [
        f"❓ {i}. Problem: Q{i} &lt;b&gt;?\n  A. Yes, ship it\n  B. Wait\nRec: A" for i in range(1, 6)]
    for post in posts:
        assert [[b.text for b in row] for row in post["reply_markup"].inline_keyboard] == [["A. Yes, ship it"], ["B. Wait"]]
        assert all(len(b.callback_data.encode()) <= 64 for b in _buttons(post))  # Telegram's cap

    for number, choice in ((4, 1), (1, 0)):
        tap = await _press(adapter, _tap(_buttons(posts[number - 1])[choice]))
        pick = ["Yes, ship it", "Wait"][choice]
        assert adapter.handle_message.await_args.args[0].text == f"> Q{number} <b>?\n\n{pick}"
        assert _toast(tap) == f"✅ answered: {pick}"
        shown = adapter._bot.edit_message_text.await_args.kwargs
        assert (shown["chat_id"], shown["message_id"], shown["reply_markup"]) == (42, 9000 + number, None)
        assert shown["text"].startswith(f"❓ {number}. ") and shown["text"].endswith(f"\n✅ answered: {pick}")
    assert _open(adapter) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("questions, silent", [
    ([_question()], [None]),
    ([_question(f"Q{i}?", prefix=f"{i}. ") for i in range(1, 6)], [None, True, True, True, True]),
    # The typed one goes last, through the ordinary send, which "all" and ``notify`` make ping.
    ([_question("Pay?", irreversible=True, prefix="1. "), _question("Q2?", prefix="2. ")], [None, True]),
])
async def test_only_the_first_message_of_a_form_pings(questions, silent):
    adapter = _adapter()
    adapter._notifications_mode = "all"
    await _ask(adapter, *questions, metadata={"notify": True})
    assert [post.get("disable_notification") for post in _posts(adapter)] == silent


@pytest.mark.asyncio
@pytest.mark.parametrize("questions, silent", [
    ([_question("Pay?", irreversible=True)], [None]),
    ([_question()], [None]),
    ([_question("Pay?", irreversible=True, prefix="1. "), _question("Q2?", prefix="2. ")], [None, True]),
])
async def test_a_form_pings_once_in_the_default_mode_with_the_metadata_a_turn_gives_it(questions, silent):
    """Through the turn's own poster: only a typed question goes by the ordinary send, which "important" makes silent."""
    adapter, source = _adapter(), _source()
    assert adapter._notifications_mode == "important"
    ctx = SimpleNamespace(_status_chat_id=source.chat_id, source=source, _status_thread_metadata=None,
                          session_key=adapter._source_session_key(source))
    await ask_poster(SimpleNamespace(_ctx=ctx, _status_adapter_now=lambda: adapter), adapter, questions)()
    assert [post.get("disable_notification") for post in _posts(adapter)] == silent


@pytest.mark.asyncio
async def test_a_first_question_telegram_refused_leaves_the_ping_to_the_next():
    adapter = _adapter()
    sent = SimpleNamespace(message_id=9002, chat_id=42, message_thread_id=None)
    adapter._bot.send_message = AsyncMock(side_effect=[RuntimeError("Bad Request"), sent, sent])
    await _ask(adapter, _question("Q1?", prefix="1. "), _question("Q2?", prefix="2. "))
    assert [post.get("disable_notification") for post in _posts(adapter)] == [None, None, True]


@pytest.mark.asyncio
async def test_a_tap_after_a_restart_answers_the_asking_session_once_and_is_recorded():
    asked = _adapter()
    await _ask(asked, _question(ref="1fa54486"))
    first, second = _buttons(_posts(asked)[0])

    adapter = _adapter()
    await _press(adapter, _tap(first))  # no message with it: Telegram leaves it out in private topics
    again = await _press(adapter, _tap(second))
    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]
    key = adapter._source_session_key(_source())
    assert adapter._event_session_key(event) == key and event.source.user_id == OWNER
    assert event.message_id is None and event.allow_gateway_control is False
    assert _toast(again) and _open(adapter) == 0
    [path] = (adapter._asks_dir.parent / "ask-answers").glob("*.json")
    tap = json.loads(path.read_text())
    assert (path.stem, tap["platform"], tap["choice"], tap["tapped_by"], tap["channel_id"], tap["message_id"],
            tap["session_key"]) == ("1fa54486", "telegram", "Yes, ship it", OWNER, OWNER, "9001", key)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    _source(thread_id="17"), _source(chat_id=GROUP, chat_type="group", thread_id="17"), _source(chat_id=GROUP, chat_type="group")])
async def test_a_tap_in_a_topic_or_group_goes_to_the_session_that_asked(source):
    """The tapped message is too old: Telegram names its chat and id only."""
    asked = _adapter()
    await _ask(asked, _question(), source=source, metadata={"thread_id": source.thread_id} if source.thread_id else None)
    [post] = _posts(asked)
    assert post.get("message_thread_id") == (17 if source.thread_id else None)
    adapter = _adapter()
    old = SimpleNamespace(chat=SimpleNamespace(id=int(source.chat_id), type="private"), chat_id=int(source.chat_id),
                          message_id=9001, date=0)
    await _press(adapter, _tap(_buttons(post)[0], message=old))
    event = adapter.handle_message.await_args.args[0]
    assert adapter._event_session_key(event) == asked._source_session_key(source)
    assert event.reply_to_message_id == "9001"  # the anchor an answer in a private topic needs


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id, topic", [(OWNER, None), (GROUP, None), (GROUP, 17), (OWNER, 17)])
async def test_a_tap_brings_the_same_channel_inputs_as_a_typed_answer(chat_id, topic):
    """They become the session's pinned prompt, so a difference would change the agent's instructions and cache."""
    adapter = _adapter(
        channel_prompts={chat_id: "House rules."},
        group_topics=[{"chat_id": GROUP, "topics": [{"name": "Sales", "thread_id": 17, "skill": "sales"}]}])
    adapter._dm_topics_config = [{"chat_id": OWNER, "topics": [{"name": "Sales", "thread_id": 17, "skill": "sales"}]}]
    adapter._dm_topics = {f"{OWNER}:Sales": 17}
    typed = _reply(adapter, to=None, chat_id=int(chat_id), topic=topic)
    await _ask(adapter, _question(), source=typed.source)
    await _press(adapter, _tap(_buttons(_posts(adapter)[0])[0]))
    tapped = adapter.handle_message.await_args.args[0]

    def inputs(event):
        return event.channel_prompt, event.auto_skill, event.source.chat_topic, adapter._event_session_key(event)

    assert inputs(tapped) == inputs(typed)
    assert tapped.channel_prompt.startswith("House rules.") and ("@hermes_bot" in tapped.channel_prompt) == (chat_id == GROUP)
    assert (tapped.auto_skill, tapped.source.chat_topic) == (("sales", "Sales") if topic else (None, None))


@pytest.mark.asyncio
async def test_only_the_person_asked_can_tap_while_he_and_the_chat_are_allowed():
    group = _source(chat_id=GROUP, chat_type="group")
    adapter = _adapter()
    await _ask(adapter, _question(), source=group)
    button = _buttons(_posts(adapter)[0])[0]
    assert _toast(await _press(adapter, _tap(button, OTHER)))
    adapter.set_authorization_check(lambda *_a, **_k: False)
    assert _toast(await _press(adapter, _tap(button)))
    adapter.handle_message.assert_not_awaited()
    left = _adapter(allowed_chats="-100999")
    assert _toast(await _press(left, _tap(button)))
    left.handle_message.assert_not_awaited()
    adapter._bot.edit_message_text.assert_not_awaited()

    back = _adapter()
    await _press(back, _tap(button))
    back.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_undelivered_tap_is_told_and_can_be_tapped_again():
    adapter = _adapter()
    await _ask(adapter, _question())
    button = _buttons(_posts(adapter)[0])[0]
    adapter.handle_message = AsyncMock(side_effect=RuntimeError("boom"))
    assert "not delivered" in _toast(await _press(adapter, _tap(button)))
    adapter._bot.edit_message_text.assert_not_awaited()
    adapter.handle_message = AsyncMock(side_effect=_accept)
    await _press(adapter, _tap(button))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_tap_is_refused_while_the_chat_opens_another_session_than_the_one_that_asked():
    """Through the adapter's own intake, after a restart with other session rules."""
    asked = _adapter(group_sessions_per_user=True)
    await _ask(asked, _question(), source=_source(chat_id=GROUP, chat_type="group"))
    button = _buttons(_posts(asked)[0])[0]

    async def press(per_user):
        adapter = _adapter(group_sessions_per_user=per_user)
        del adapter.handle_message
        adapter._message_handler = AsyncMock()
        adapter._start_session_processing = MagicMock(return_value=True)
        return adapter, _toast(await _press(adapter, _tap(button)))

    shared, toast = await press(per_user=False)
    shared._start_session_processing.assert_not_called()
    assert "not delivered" in toast and _open(shared) == 1

    same, toast = await press(per_user=True)
    same._start_session_processing.assert_called_once()
    assert "answered" in toast and _open(same) == 0


@pytest.mark.asyncio
async def test_a_failed_toast_or_redraw_does_not_undo_a_delivered_answer():
    adapter = _adapter()
    await _ask(adapter, _question())
    tap = _tap(_buttons(_posts(adapter)[0])[0])
    tap.answer.side_effect = adapter._bot.edit_message_text.side_effect = RuntimeError("network")
    await _press(adapter, tap)
    adapter.handle_message.assert_awaited_once()
    assert _open(adapter) == 0


@pytest.mark.asyncio
async def test_an_irreversible_question_is_typed_and_the_others_keep_their_buttons():
    adapter = _adapter()
    adapter.send = AsyncMock(return_value=telegram_adapter.SendResult(success=True, message_id="typed"))
    await _ask(adapter, _question("Q1?", prefix="1. "), _question("Pay $400?", irreversible=True, prefix="2. "))
    [post] = _posts(adapter)
    assert "Q1?" in post["text"] and _buttons(post)
    typed = adapter.send.await_args.kwargs["content"]
    assert "Pay $400?" in typed and "Q1?" not in typed
    assert _open(adapter) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, source", [
    ({"ask_buttons": False}, _source()),                 # kill switch
    ({}, _source("system:cron")),                        # nobody to own the tap
    ({"ask_owner_id": OWNER}, _source(OTHER)),           # not the owner's question
    ({}, _source(chat_id=GROUP, chat_type="group", user_id_alt="other-key")),  # keyed by more than a tap can name
])
async def test_typed_form_when_a_tap_could_not_answer(extra, source):
    adapter = _adapter(**extra)
    adapter.send = AsyncMock(return_value=telegram_adapter.SendResult(success=True, message_id="typed"))
    await _ask(adapter, _question(), source=source)
    assert _posts(adapter) == [] and _open(adapter) == 0
    assert "Ship it now?" in adapter.send.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_a_question_telegram_refuses_is_typed():
    adapter = _adapter()
    adapter._bot.send_message = AsyncMock(side_effect=RuntimeError("Bad Request"))
    adapter.send = AsyncMock(return_value=telegram_adapter.SendResult(success=True, message_id="typed"))
    await _ask(adapter, _question())
    assert "Ship it now?" in adapter.send.await_args.kwargs["content"] and _open(adapter) == 0


# ── answered in words: the buttons go ─────────────────────────────────────────────────────────

def _reply(adapter, *, kind=MessageType.TEXT, to=9001, chat_id=int(OWNER), user_id=int(OWNER), topic=None):
    chat = SimpleNamespace(id=chat_id, type="private" if chat_id > 0 else "group", title=None, full_name="u", is_forum=topic is not None)
    question = SimpleNamespace(message_id=to, text="Q1?", caption=None, entities=[], caption_entities=[],
                               from_user=SimpleNamespace(id=1, is_bot=True), chat=chat) if to else None
    message = SimpleNamespace(
        chat=chat, chat_id=chat_id, from_user=SimpleNamespace(id=user_id, full_name="u", first_name="u", username=None, is_bot=False),
        text="yes" if kind is MessageType.TEXT else None, caption=None, entities=[], caption_entities=[], message_id=7001,
        message_thread_id=topic, is_topic_message=topic is not None, reply_to_message=question, quote=None,
        date=datetime(2026, 12, 31, tzinfo=timezone.utc), edit_date=None, sender_chat=None)
    adapter._is_own_message = lambda _message: True
    return adapter._build_message_event(message, kind)


async def _took(adapter, event):
    """The runner's own call, made as a turn takes ``event``."""
    from gateway.platforms.base_asks import reply_reached_turn
    reply_reached_turn(SimpleNamespace(_delivery_adapter_for=lambda _source: adapter), event)
    await asyncio.gather(*adapter._background_tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [MessageType.TEXT, MessageType.VOICE])
async def test_a_typed_or_voice_reply_to_a_question_takes_its_buttons_away_only(kind):
    adapter = _adapter()
    await _ask(adapter, _question("Q1?", prefix="1. "), _question("Q2?", prefix="2. "))
    await _took(adapter, _reply(adapter, kind=kind))
    adapter._bot.edit_message_text.assert_awaited_once()
    shown = adapter._bot.edit_message_text.await_args.kwargs
    assert shown["message_id"] == 9001 and shown["reply_markup"] is None and "Closed" in shown["text"]

    first, second = (_buttons(post)[0] for post in _posts(adapter))
    await _press(adapter, _tap(first))
    adapter.handle_message.assert_not_awaited()
    await _press(adapter, _tap(second))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    {"to": None}, {"to": 1234}, {"user_id": int(OTHER)},
    {"chat_id": int(GROUP)},  # every Telegram chat counts its messages from 1
])
async def test_other_messages_leave_the_buttons_live(reply):
    adapter = _adapter()
    await _ask(adapter, _question())
    await _took(adapter, _reply(adapter, **reply))
    adapter._bot.edit_message_text.assert_not_awaited()
    assert _open(adapter) == 1


@pytest.mark.asyncio
async def test_the_agent_closes_a_question_answered_in_another_message():
    from gateway import ask_store

    adapter = _adapter()
    assert adapter.asks_have_buttons
    await _ask(adapter, _question(ref="aa"))
    _result, changed = ask_store.close(adapter._asks_dir, ["aa"], session_key=adapter._source_session_key(_source()))
    await adapter.redraw_asks(changed)
    assert adapter._bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    await _press(adapter, _tap(_buttons(_posts(adapter)[0])[0]))
    adapter.handle_message.assert_not_awaited()


def test_yaml_keys_reach_the_adapter_config():
    seeded = telegram_adapter._apply_yaml_config({}, {"ask_buttons": False, "ask_owner_id": 42})
    assert seeded["ask_buttons"] is False and seeded["ask_owner_id"] == 42
