"""Buttons under a ``clarify(wait=false)`` question: they outlive the turn and the gateway process.

A "restart" here is a second adapter over the same HERMES_HOME: nothing but the file on disk connects
the tap to the question. The tap goes through the adapter's real ``_build_slash_event``.
"""

import asyncio
import json
import os
import stat
import time
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import plugins.platforms.discord.adapter as discord_adapter
import pytest
from gateway import ask_taps
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.discord import ask_buttons
from tests.waiting import async_wait_until

OWNER, OTHER, THREAD = "42", "77", 555
TAPPED_AT = datetime(2026, 12, 29, 5, 29, tzinfo=timezone.utc)


async def _accept(event):
    event._gateway_accepted = True  # what BasePlatformAdapter.handle_message leaves on an admitted event


def _adapter(**extra):
    adapter = discord_adapter.DiscordAdapter(PlatformConfig(enabled=True, token="t", extra=extra))
    adapter._client = MagicMock()
    adapter._allowed_user_ids = {OWNER, OTHER}
    adapter.handle_message = AsyncMock(side_effect=_accept)
    adapter.channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=9001)))
    adapter._resolve_channel = AsyncMock(return_value=adapter.channel)
    adapter.send = AsyncMock(return_value=discord_adapter.SendResult(success=True, message_id="typed"))
    return adapter


def _source(user_id=OWNER, **kw):
    return SessionSource(platform=Platform.DISCORD, chat_id=str(THREAD), thread_id=str(THREAD), chat_type="thread",
                         user_id=user_id, **kw)


def _question(text="Ship it now?", *, irreversible=False, prefix=""):
    return {"question": text, "choices": ["Yes, ship it", "Wait"], "irreversible": irreversible, "prefix": prefix}


async def _ask(adapter, *questions, source=None):
    source = source or _source()
    await adapter.send_ask(str(THREAD), list(questions), source=source,
                           session_key=adapter._source_session_key(source), metadata=None)
    return [button for call in adapter.channel.send.await_args_list for button in call.kwargs["view"].children]


def _tap(button, user_id=OWNER):
    # Built without __init__: the real discord.Thread needs a guild, a connection state and a payload.
    cls = type("_Thread", (discord_adapter.discord.Thread,), {"parent": None, "topic": None})
    channel = object.__new__(cls)
    channel.id, channel.name, channel.parent_id, channel.guild = THREAD, "t", None, None
    return SimpleNamespace(
        data={"custom_id": button.custom_id}, channel=channel, channel_id=THREAD, guild_id=None, guild=None,
        id=1587000000000000001, created_at=TAPPED_AT,
        user=SimpleNamespace(id=int(user_id), display_name="u"), message=SimpleNamespace(id=9001, edit=AsyncMock()),
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
        delete_original_response=AsyncMock())


def _tap_confirm(first, index, user_id=OWNER):
    """A tap on Confirm (0) or Cancel (1), which the tap ``first`` was shown; ``card`` is the question's own message."""
    shown = first.followup.send.await_args.kwargs
    assert shown["ephemeral"] is True
    tap = _tap(shown["view"].children[index], user_id)
    tap.message = SimpleNamespace(id=9999, edit=AsyncMock())  # the private one
    tap.card = SimpleNamespace(id=9001, edit=AsyncMock())
    tap.channel.get_partial_message = {9001: tap.card}.__getitem__
    return tap


@pytest.mark.asyncio
async def test_tap_after_restart_reaches_the_asking_session_once():
    buttons = await _ask(_adapter(), _question())
    restarted = _adapter()

    first, second = _tap(buttons[0]), _tap(buttons[1])
    await ask_buttons.handle_interaction(restarted, first)
    await ask_buttons.handle_interaction(restarted, second)

    restarted.handle_message.assert_awaited_once()
    event = restarted.handle_message.await_args.args[0]
    assert "Ship it now?" in event.text and event.text.endswith("Yes, ship it")
    assert event.source.user_id == OWNER
    assert restarted._event_session_key(event) == restarted._source_session_key(_source())
    shown = first.message.edit.await_args.kwargs
    assert "Yes, ship it" in shown["content"] and all(b.disabled for b in shown["view"].children)
    second.followup.send.assert_awaited_once()
    assert not list(restarted._asks_dir.glob("*.json"))


@pytest.mark.asyncio
async def test_another_users_tap_is_refused_and_leaves_the_question_open():
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    stranger = _tap(buttons[0], OTHER)
    await ask_buttons.handle_interaction(adapter, stranger)
    adapter.handle_message.assert_not_awaited()
    stranger.message.edit.assert_not_awaited()
    assert stranger.followup.send.await_args.kwargs["ephemeral"] is True

    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_racing_taps_on_one_question_send_one_answer():
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    await asyncio.gather(*(ask_buttons.handle_interaction(adapter, _tap(b)) for b in buttons))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_undelivered_tap_can_be_tapped_again():
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    adapter.handle_message.side_effect = RuntimeError("boom")
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message = AsyncMock(side_effect=_accept)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_awaited_once()


# ── who tapped ──────────────────────────────────────────────────────────────────────────────────

def _taps(adapter):
    return {path.stem: json.loads(path.read_text()) for path in (adapter._asks_dir.parent / "ask-answers").glob("*.json")}


@pytest.mark.asyncio
async def test_who_tapped_is_on_disk_before_the_answer_arrives_and_outlives_the_question():
    adapter = _adapter()
    buttons = await _ask(adapter, {**_question(), "ref": "1fa54486"})
    seen = []

    async def deliver(event):
        seen.append(_taps(adapter))
        await _accept(event)

    adapter.handle_message = AsyncMock(side_effect=deliver)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    assert seen == [{"1fa54486": {
        "platform": "discord", "ref": "1fa54486", "ask_id": buttons[0].custom_id.split(":")[1], "question_number": 1,
        "question": "Ship it now?", "choice": "Yes, ship it", "choice_index": 0, "tapped_by": OWNER,
        "tapped_at": TAPPED_AT.timestamp(), "interaction_id": "1587000000000000001", "channel_id": str(THREAD),
        "message_id": "9001", "session_key": adapter._source_session_key(_source())}}]
    assert not list(adapter._asks_dir.glob("*.json"))  # the question is gone
    assert _taps(adapter) == seen[0]
    [path] = (adapter._asks_dir.parent / "ask-answers").glob("*.json")
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["raises", "not accepted"])
async def test_an_undelivered_tap_leaves_no_record_and_the_next_tap_does(refusal):
    adapter = _adapter()
    buttons = await _ask(adapter, {**_question(), "ref": "1fa54486"})
    seen = []

    async def refuse(_event):
        seen.append(_taps(adapter)["1fa54486"]["choice"])
        if refusal == "raises":
            raise RuntimeError("boom")

    adapter.handle_message = AsyncMock(side_effect=refuse)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    assert seen == ["Yes, ship it"] and _taps(adapter) == {}

    adapter.handle_message = AsyncMock(side_effect=_accept)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[1]))
    assert _taps(adapter)["1fa54486"]["choice"] == "Wait"


@pytest.mark.asyncio
async def test_only_the_owners_tap_is_recorded():
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0], OTHER))
    assert _taps(adapter) == {}
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    assert [tap["tapped_by"] for tap in _taps(adapter).values()] == [OWNER]


@pytest.mark.asyncio
async def test_a_tap_that_cannot_be_saved_is_still_delivered_and_an_older_record_does_not_stand_for_it(monkeypatch):
    """The gateway died between saving "Yes" and delivering it; then he taps "Wait" on a full disk."""
    from gateway import ask_store

    adapter = _adapter()
    buttons = await _ask(adapter, {**_question(), "ref": "1fa54486"})
    adapter.handle_message = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    assert _taps(adapter)["1fa54486"]["choice"] == "Yes, ship it"
    ask_taps.IN_FLIGHT.clear()

    monkeypatch.setattr(ask_store, "atomic_json_write", MagicMock(side_effect=OSError("disk full")))
    restarted = _adapter()
    await ask_buttons.handle_interaction(restarted, _tap(buttons[1]))
    restarted.handle_message.assert_awaited_once()
    assert _taps(restarted) == {}


@pytest.mark.asyncio
async def test_a_tap_record_is_kept_a_day_and_dropped_later():
    adapter = _adapter()
    for ref, hours in (("aaaaaaaa", 24), ("bbbbbbbb", 24 * 7)):
        await _ask(adapter, {**_question(), "ref": ref})
        await ask_buttons.handle_interaction(adapter, _tap(adapter.channel.send.await_args.kwargs["view"].children[0]))
        then = time.time() - hours * 3600
        os.utime(adapter._asks_dir.parent / "ask-answers" / f"{ref}.json", (then, then))
    await _ask(adapter, {**_question(), "ref": "cccccccc"})
    await ask_buttons.handle_interaction(adapter, _tap(adapter.channel.send.await_args.kwargs["view"].children[0]))
    assert set(_taps(adapter)) == {"aaaaaaaa", "cccccccc"}


def _busy(adapter, monkeypatch, *, mode="interrupt", text_mode="interrupt", agent=None):
    """The adapter's real intake in front of the runner's real busy path, a turn already running."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner.adapters = {Platform.DISCORD: adapter}
    runner._draining = runner._restart_requested = False
    runner._is_user_authorized_for_source = lambda _source: True
    runner._admit_bot_message_for_source = lambda _source: True
    runner._effective_busy_input_mode = lambda _source: mode
    runner._effective_busy_text_mode = lambda _source: text_mode
    monkeypatch.setenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", "false")
    key = adapter._source_session_key(_source())
    runner._session_state(key).turn.agent = agent
    adapter._active_sessions[key] = asyncio.Event()
    adapter._heal_stale_session_lock = lambda _key: False
    adapter._busy_text_mode = text_mode
    adapter.set_message_handler(AsyncMock())
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
    adapter._client.get_channel.return_value = None  # keep the tap's own chat type
    del adapter.handle_message  # the mock; the class's own method answers now
    return runner, key


@pytest.mark.asyncio
async def test_tap_refused_by_a_full_queue_can_be_tapped_again(monkeypatch):
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    agent = MagicMock()
    runner, key = _busy(adapter, monkeypatch, agent=agent)
    runner._resolve_busy_steer_or_redirect = AsyncMock(
        return_value=SimpleNamespace(effective_mode="interrupt", steered=False, redirected=False))
    runner._BUSY_QUEUE_MAX_PENDING = 0
    refused = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, refused)
    refused.message.edit.assert_not_awaited()
    refused.followup.send.assert_awaited_once()
    assert refused.followup.send.await_args.kwargs["ephemeral"] is True
    agent.interrupt.assert_not_called()

    del runner._BUSY_QUEUE_MAX_PENDING  # room again
    again = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, again)
    again.message.edit.assert_awaited_once()
    assert adapter._pending_messages[key].text.endswith("Yes, ship it")
    agent.interrupt.assert_called_once()


@pytest.mark.asyncio
async def test_tap_while_paused_can_be_tapped_again_after_the_resume(monkeypatch):
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    monkeypatch.setattr("agent.estop.paused_reply", lambda: "paused")
    paused = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, paused)
    adapter.handle_message.assert_not_awaited()
    paused.message.edit.assert_not_awaited()
    paused.followup.send.assert_awaited_once_with("paused", ephemeral=True)

    monkeypatch.setattr("agent.estop.paused_reply", lambda: None)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot, paused_profile, refused", [
    (None, "work", True), (None, "intake", False), ("intake", "intake", False), ("intake", "work", True)])
async def test_tap_checks_the_pause_in_the_home_the_runner_checks(bot, paused_profile, refused):
    """The channel is routed to ``work``, through the primary bot or through the bot ``intake`` owns."""
    from agent.estop import paused_reply
    from gateway.profile_routing import parse_profile_routes
    from gateway.run import GatewayRunner
    from hermes_constants import get_hermes_home

    profiles = get_hermes_home() / "profiles"
    for name in ("work", "intake"):
        (profiles / name).mkdir(parents=True)
        (profiles / name / "config.yaml").touch()
    adapter = _adapter()
    adapter.set_owner_profile(bot)
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True, profile_routes=parse_profile_routes(
        [{"name": "work", "platform": "discord", "chat_id": str(THREAD), "profile": "work", "bot_profile": bot}]))
    own = {Platform.DISCORD: adapter}
    runner.adapters, runner._profile_adapters = ({}, {bot: own}) if bot else (own, {})
    runner._primary_profile_name = "default"
    adapter.gateway_runner = runner
    buttons = await _ask(adapter, _question())

    sentinel = profiles / paused_profile / "ESTOP"
    sentinel.touch()  # `hermes -p <profile> pause`
    tap = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, tap)
    assert adapter.handle_message.await_count == (0 if refused else 1)
    assert tap.message.edit.await_count == (0 if refused else 1)
    assert tap.followup.send.await_count == (1 if refused else 0)
    if refused:
        sentinel.unlink()
        await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
        adapter.handle_message.assert_awaited_once()
        sentinel.touch()
    event = adapter.handle_message.await_args.args[0]
    assert event.source.profile == "work"

    # The runner's own handler reaches its pause gate in a scope that gives the same decision.
    async def gate(_event):
        return paused_reply()

    runner._handle_message = gate
    handler = runner._make_profile_message_handler(bot) if bot else runner._make_default_profile_message_handler()
    assert (await handler(event) is not None) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, text_mode", [("steer", "interrupt"), ("interrupt", "interrupt"), ("queue", "queue")])
async def test_tap_the_running_turn_took_is_settled(monkeypatch, mode, text_mode):
    """Steered, redirected or held in the text debounce: delivered, so a second tap must not repeat it."""
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    runner, key = _busy(adapter, monkeypatch, mode=mode, text_mode=text_mode)
    outcome = SimpleNamespace(effective_mode=mode, steered=mode == "steer", redirected=mode == "interrupt")
    runner._resolve_busy_steer_or_redirect = AsyncMock(return_value=outcome)
    tap = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, tap)
    tap.message.edit.assert_awaited_once()
    tap.followup.send.assert_not_awaited()
    assert key not in adapter._pending_messages
    adapter._discard_text_debounce(key)


@pytest.mark.asyncio
async def test_a_tap_behind_a_running_turn_is_taken_during_a_drain(monkeypatch):
    """A drain refuses new turns only; the running one still takes what is said to it."""
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    runner, _key = _busy(adapter, monkeypatch, mode="steer", agent=MagicMock())
    runner._resolve_busy_steer_or_redirect = AsyncMock(
        return_value=SimpleNamespace(effective_mode="steer", steered=True, redirected=False))
    adapter.gateway_runner, runner._external_drain_active = runner, True
    tap = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, tap)
    tap.message.edit.assert_awaited_once()
    assert len(_taps(adapter)) == 1


@pytest.mark.asyncio
async def test_failed_tap_stays_open_when_the_other_question_settles_first():
    adapter = _adapter()
    buttons = await _ask(adapter, _question("Q1?", prefix="1. "), _question("Q2?", prefix="2. "))
    first_done = asyncio.Event()

    async def deliver(event):
        if "Q2?" in event.text:
            await first_done.wait()
            raise RuntimeError("boom")
        await _accept(event)

    adapter.handle_message = AsyncMock(side_effect=deliver)
    failing = asyncio.create_task(ask_buttons.handle_interaction(adapter, _tap(buttons[2])))
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    first_done.set()
    await failing
    adapter.handle_message = AsyncMock(side_effect=_accept)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[2]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_former_owner_cannot_tap_after_the_owner_changed():
    buttons = await _ask(_adapter(ask_owner_id=OWNER), _question())
    adapter = _adapter(ask_owner_id=OTHER)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_tap_is_refused_in_a_channel_ignored_since_the_ask():
    buttons = await _ask(_adapter(), _question())
    adapter = _adapter(ignored_channels=str(THREAD))
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_not_awaited()

    reopened = _adapter()
    await ask_buttons.handle_interaction(reopened, _tap(buttons[0]))
    reopened.handle_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("roles, delivered", [([9], True), ([], False)])
async def test_role_only_member_is_admitted_by_the_role_held_now(roles, delivered):
    adapter = _adapter()
    adapter._allowed_user_ids, adapter._allowed_role_ids = set(), {9}
    buttons = await _ask(adapter, _question())
    tap = _tap(buttons[0])
    tap.guild = SimpleNamespace(id=1, get_member=lambda _uid: None)
    tap.user.guild, tap.user.roles = tap.guild, [SimpleNamespace(id=r) for r in roles]
    await ask_buttons.handle_interaction(adapter, tap)
    assert adapter.handle_message.await_count == int(delivered)
    if delivered:
        assert adapter.handle_message.await_args.args[0].source.role_authorized is True


@pytest.mark.asyncio
async def test_tap_does_not_answer_a_newer_prompt_the_session_waits_on(monkeypatch):
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    monkeypatch.setattr("approval.clarify_gateway.get_pending_for_session", lambda *_a, **_k: object())
    adapter._dispatch_inline_reply = AsyncMock()  # hands the text to the waiting prompt
    adapter._busy_session_handler = AsyncMock(return_value=True)
    adapter.handle_message = lambda event: adapter._handle_message_while_active(event, "busy")
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter._dispatch_inline_reply.assert_not_awaited()
    adapter._busy_session_handler.assert_awaited_once()


def _posts(adapter):
    return [call.kwargs for call in adapter.channel.send.await_args_list]


@pytest.mark.asyncio
async def test_each_question_is_posted_with_its_own_choices_under_it():
    """Discord draws a message's text above all of its buttons, so a shared message splits them (t_a2163c53)."""
    adapter = _adapter()
    await _ask(adapter, *(_question(f"Q{i}?", prefix=f"{i}. ") for i in range(1, 6)))
    posts = _posts(adapter)
    assert [post["content"] for post in posts] == [
        f"❓ {i}. Problem: Q{i}?\n  A. Yes, ship it\n  B. Wait\nRec: A" for i in range(1, 6)]
    for post in posts:
        assert [(b.label, b.row, b.disabled) for b in post["view"].children] == [
            ("A. Yes, ship it", 0, False), ("B. Wait", 0, False)]

    tap = _tap(posts[3]["view"].children[1])
    await ask_buttons.handle_interaction(adapter, tap)
    assert "Q4?" in adapter.handle_message.await_args.args[0].text
    shown = tap.message.edit.await_args.kwargs
    assert shown["content"] == "❓ 4. Problem: Q4?\n  A. Yes, ship it\n  B. Wait\nRec: A\n✅ answered: Wait"
    await ask_buttons.handle_interaction(adapter, _tap(posts[0]["view"].children[0]))
    assert adapter.handle_message.await_count == 2


@pytest.mark.asyncio
async def test_form_saved_before_each_question_had_its_own_message_still_takes_taps():
    from gateway import ask_store

    adapter = _adapter()
    record = ask_store.new_record([_question("Q1?", prefix="1. "), _question("Q2?", prefix="2. ")], user_id=OWNER,
                                  session_key=adapter._source_session_key(_source()))
    ask_store.write(adapter._asks_dir / f"{record['id']}.json", record)
    tap = _tap(SimpleNamespace(custom_id=f"ask:{record['id']}:1:0"))
    await ask_buttons.handle_interaction(adapter, tap)
    shown = tap.message.edit.await_args.kwargs
    assert [(b.label[:2], b.row, b.disabled) for b in shown["view"].children] == [
        ("1:", 0, False), ("1:", 0, False), ("2:", 1, True), ("2:", 1, True)]


@pytest.mark.asyncio
async def test_a_question_whose_buttons_fail_is_typed_and_the_others_keep_theirs():
    adapter = _adapter()
    adapter.channel.send.side_effect = [RuntimeError("boom"), SimpleNamespace(id=9002)]
    await _ask(adapter, _question("Q1?", prefix="1. "), _question("Q2?", prefix="2. "))
    typed = adapter.send.await_args.kwargs["content"]
    assert "Q1?" in typed and "Q2?" not in typed
    assert len(list(adapter._asks_dir.glob("*.json"))) == 1


# ── answered in words: the buttons go ─────────────────────────────────────────────────────────

def _edits(adapter):
    """The edits the question messages get, by message id."""
    edits = {}
    adapter.channel.get_partial_message = lambda message_id: SimpleNamespace(
        edit=AsyncMock(side_effect=lambda **kw: edits.__setitem__(message_id, kw)))
    return edits


def _live(adapter, monkeypatch, tmp_path):
    """The adapter's own intake in front of the real runner; only the agent run is a mock."""
    from tests.gateway.test_gateway_silence_tokens import _runner

    runner = _runner(monkeypatch, tmp_path)
    runner.adapters = {Platform.DISCORD: adapter}
    entry = runner.session_store.get_or_create_session.return_value
    entry.session_key, entry.platform, entry.chat_type = adapter._source_session_key(_source()), Platform.DISCORD, "thread"
    runner._run_agent = AsyncMock(return_value={
        "final_response": "ok", "messages": [{"role": "assistant", "content": "ok"}], "tools": [], "history_offset": 0,
        "last_prompt_tokens": 0, "api_calls": 1, "failed": False})
    del adapter.handle_message
    adapter._client.get_channel.return_value = None
    adapter._keep_typing = AsyncMock()
    adapter.set_message_handler(runner._handle_message)
    return runner


async def _say(adapter, event):
    """Hand ``event`` to the adapter and wait until the gateway is done with it."""
    await adapter.handle_message(event)
    await _settled(adapter)


async def _settled(adapter):
    while pending := [task for task in adapter._background_tasks if not task.done()]:
        await asyncio.wait_for(asyncio.gather(*pending), timeout=30)


def _words(*, forward=False, **fields):
    """A typed or spoken message as intake builds it; a reply and a forward both name the message they are about."""
    return MessageEvent(**{"source": _source(), "native_reply": bool(fields.get("reply_to_message_id")) and not forward,
                           "message_id": "7001", **fields})


async def _two_messages(adapter):
    adapter.channel.send.side_effect = [SimpleNamespace(id=9001), SimpleNamespace(id=9002)]
    return await _ask(adapter, _question("Q1?", prefix="1. "), _question("Q2?", prefix="2. "))


def _open(adapter):
    return len(list(adapter._asks_dir.glob("*.json")))


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    {"text": "Yes restart now"}, {"text": "", "message_type": MessageType.VOICE, "media_urls": ["/a.ogg"]}])
async def test_a_reply_to_the_question_closes_its_buttons_only(words, monkeypatch, tmp_path):
    adapter = _adapter()
    buttons = await _two_messages(adapter)
    edits = _edits(adapter)
    runner = _live(adapter, monkeypatch, tmp_path)
    await _say(adapter, _words(reply_to_message_id="9001", **words))
    runner._run_agent.assert_awaited_once()
    assert list(edits) == [9001]
    assert edits[9001]["content"] .startswith("❓ 1. Problem: Q1?\n")
    assert edits[9001]["content"].endswith("\n☑️ Closed: settled in the chat.")
    assert all(b.disabled for b in edits[9001]["view"].children)

    adapter.handle_message = AsyncMock(side_effect=_accept)
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_not_awaited()
    await ask_buttons.handle_interaction(adapter, _tap(buttons[2]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    dict(text="something else"),                                          # no reply: may be about anything
    dict(text="yes", reply_to_message_id="1234"),                         # a reply to another message
    dict(text="yes", reply_to_message_id="9001", source=_source(OTHER)),  # somebody else
    dict(text="look at this", reply_to_message_id="9001", forward=True),  # the question, forwarded
])
async def test_a_turn_on_another_message_leaves_the_buttons_live(event, monkeypatch, tmp_path):
    adapter = _adapter()
    await _two_messages(adapter)
    edits = _edits(adapter)
    runner = _live(adapter, monkeypatch, tmp_path)
    await _say(adapter, _words(**event))
    runner._run_agent.assert_awaited_once()
    assert edits == {} and _open(adapter) == 2


def _refuse_paused(runner, monkeypatch):
    monkeypatch.setattr("agent.estop.paused_reply", lambda: "paused")


def _refuse_muted(runner, monkeypatch):
    muted = {runner._voice_key_for_source(_source()): {"intervals": [[0, None]]}}
    monkeypatch.setattr("gateway.chat_mute._load_store", lambda: muted)


def _refuse_draining(runner, monkeypatch):
    runner._external_drain_active = True


def _refuse_session_limit(runner, monkeypatch):
    monkeypatch.setattr(runner, "_active_session_limit_message", lambda _key: "too many sessions")


def _refuse_in_setup(runner, monkeypatch):
    monkeypatch.setattr("gateway.run_turn_setup_guard.run_preagent_setup", AsyncMock(return_value=(None, "not now")))


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse", [
    _refuse_paused, _refuse_muted, _refuse_draining, _refuse_session_limit, _refuse_in_setup])
async def test_a_reply_the_runner_refuses_leaves_the_buttons_live(refuse, monkeypatch, tmp_path):
    """The adapter accepts each of these; the runner then starts no turn, so the answer went nowhere."""
    adapter = _adapter()
    await _two_messages(adapter)
    edits = _edits(adapter)
    runner = _live(adapter, monkeypatch, tmp_path)
    with monkeypatch.context() as refusal:
        refuse(runner, refusal)
        await _say(adapter, _words(text="yes", reply_to_message_id="9001"))
    runner._run_agent.assert_not_awaited()
    assert edits == {} and _open(adapter) == 2

    runner._external_drain_active = False
    await _say(adapter, _words(text="yes", reply_to_message_id="9001"))
    runner._run_agent.assert_awaited_once()
    assert list(edits) == [9001]


def _refuse_restarting(runner, monkeypatch):
    monkeypatch.setattr(runner, "_draining", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse", [
    _refuse_paused, _refuse_muted, _refuse_draining, _refuse_restarting, _refuse_session_limit])
async def test_a_tap_the_runner_would_drop_leaves_no_record_and_the_question_open(refuse, monkeypatch, tmp_path):
    adapter = _adapter()
    buttons = await _ask(adapter, _question())
    runner = adapter.gateway_runner = _live(adapter, monkeypatch, tmp_path)
    with monkeypatch.context() as refusal:
        refuse(runner, refusal)
        tap = _tap(buttons[0])
        await ask_buttons.handle_interaction(adapter, tap)
        await _settled(adapter)
    runner._run_agent.assert_not_awaited()
    tap.message.edit.assert_not_awaited()
    tap.followup.send.assert_awaited_once()
    assert _taps(adapter) == {} and _open(adapter) == 1

    runner._external_drain_active = False
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    await _settled(adapter)
    runner._run_agent.assert_awaited_once()
    assert len(_taps(adapter)) == 1 and _open(adapter) == 0


@pytest.mark.asyncio
async def test_the_question_closes_between_the_last_setup_step_and_the_agent_run(monkeypatch, tmp_path):
    """The admit point. Setup is the last code that can end a turn before the agent runs, so a gate added
    anywhere up to its end still leaves the question open."""
    from gateway import run_turn_setup_guard

    adapter = _adapter()
    await _two_messages(adapter)
    _edits(adapter)
    runner = _live(adapter, monkeypatch, tmp_path)
    steps = []

    def noted(name, call):
        async def run(*args, **kwargs):
            if name == "agent run":
                steps.append(name)
            result = await call(*args, **kwargs)
            if name == "setup done":
                steps.append(name)
            return result
        return run

    monkeypatch.setattr(run_turn_setup_guard, "run_preagent_setup",
                        noted("setup done", run_turn_setup_guard.run_preagent_setup))
    runner._run_agent = noted("agent run", runner._run_agent)
    close = adapter.close_replied_ask
    adapter.close_replied_ask = lambda event: (steps.append("close"), close(event))
    await _say(adapter, _words(text="yes", reply_to_message_id="9001"))
    assert steps == ["setup done", "close", "agent run"]


@pytest.mark.asyncio
async def test_a_reply_steered_into_the_running_turn_closes_the_question():
    """It never starts a turn of its own: the running one takes it in."""
    from gateway.run import GatewayRunner
    from tests.gateway.test_steer_order_behind_queue import _Agent

    adapter = _adapter()
    await _two_messages(adapter)
    edits = _edits(adapter)
    runner = GatewayRunner(config=GatewayConfig())
    runner.adapters = {Platform.DISCORD: adapter}
    key, agent = adapter._source_session_key(_source()), _Agent()
    runner._session_state(key).turn.agent = agent
    outcome = await runner._resolve_busy_steer_or_redirect(
        _words(text="yes", reply_to_message_id="9001"), key, "steer", agent)
    await _settled(adapter)
    assert outcome.steered and list(edits) == [9001]


@pytest.mark.asyncio
async def test_a_reply_queued_behind_a_turn_closes_the_question_when_its_own_turn_starts(monkeypatch, tmp_path):
    from tests.gateway import test_queued_followup_turn_clock_and_leftover_steer as followup

    adapter = _adapter()
    await _two_messages(adapter)
    edits = _edits(adapter)
    open_at_run = []
    monkeypatch.setattr(followup, "MessageEvent", partial(MessageEvent, native_reply=True, reply_to_message_id="9001"))

    def script(index, queue_followup):
        open_at_run.append(_open(adapter))
        if index == 0:
            queue_followup("yes")
        return {"final_response": "ok", "messages": [], "api_calls": 1}

    await followup._drive(monkeypatch, tmp_path, script, followup_source=_source(),
                          prepare=lambda runner: runner.adapters.update({Platform.DISCORD: adapter}))
    await _settled(adapter)
    assert len(open_at_run) == 2 and open_at_run[0] == 2 and list(edits) == [9001]


def test_the_reply_mark_survives_a_merge_and_a_restart():
    from gateway.fork_ext import restart_followups

    reply = _words(text="yes", reply_to_message_id="9001", reply_to_text="Q1?")
    merged = _words(text="and one more thing")
    merged.absorb_reply_context(reply)
    assert merged.native_reply is True
    fields, unsaved = restart_followups.event_fields(reply)
    assert unsaved is None and restart_followups.event_kwargs(fields)["native_reply"] is True


@pytest.mark.asyncio
async def test_a_posted_question_whose_message_id_cannot_be_saved_still_takes_taps(monkeypatch):
    """The next question is posted too; only closing by a reply is lost."""
    adapter = _adapter()
    monkeypatch.setattr(ask_taps, "save_message", MagicMock(side_effect=OSError("disk full")))
    buttons = await _two_messages(adapter)
    assert len(buttons) == 4
    adapter.send.assert_not_awaited()  # not asked a second time as text
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_agent_closes_what_was_answered_in_another_message():
    """With the "Needs you" list off (the default): the tool result names the ids, the schema is untouched."""
    from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
    from gateway.run_turn_runner import TurnRunner
    from gateway.run_turn_runner_clarify_delivery import close_asks
    from tools.arg_validation import check_tool_args
    from tools.registry import registry

    adapter = _adapter()
    runner = TurnRunner.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(
        session_key=adapter._source_session_key(_source()), run_generation=3, _status_chat_id=str(THREAD),
        _status_thread_metadata=None, _status_adapter=adapter, source=_source(), _loop_for_step=asyncio.get_running_loop())
    agent = SimpleNamespace(clarify_callback=None, ask_callback=runner._ask_callback,
                            ask_close_callback=lambda refs: close_asks(runner, refs))

    def call(args):
        assert check_tool_args(registry.get_entry("clarify"), args)[:2] == (None, [])
        return json.loads(INLINE_TOOL_EXECUTORS["clarify"](agent, args, None))

    asked = [{k: v for k, v in _question(text, irreversible=irreversible).items() if k != "prefix"}
             for text, irreversible in (("Q1?", False), ("Q2?", True))]
    result = call({"wait": False, "questions": asked})
    first, second = result["ids"]
    assert "close=[its id]" in result["notice"]
    adapter.channel.send.side_effect = [SimpleNamespace(id=9001), SimpleNamespace(id=9002)]
    await adapter.pop_post_delivery_callback(runner._ctx.session_key, generation=3)()
    del adapter.handle_message
    edits = _edits(adapter)

    closed = await asyncio.to_thread(call, {"close": [first]})  # the agent runs on its own thread
    assert closed == {"closed": [first], "open": [{"id": second, "question": "Q2?"}]}
    await async_wait_until(lambda: 9001 in edits)
    assert list(edits) == [9001] and all(b.disabled for b in edits[9001]["view"].children)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, source", [
    ({"ask_buttons": False}, _source()),                       # kill switch
    ({}, _source("system:cron")),                              # nobody to own the tap
    ({}, _source(is_bot=True)),
    ({"ask_owner_id": OWNER}, _source(OTHER)),                 # not the owner's question
])
async def test_typed_form_when_no_owner_can_tap(extra, source):
    adapter = _adapter(**extra)
    assert await _ask(adapter, _question(), source=source) == []
    typed = adapter.send.await_args.kwargs["content"]
    assert "Ship it now?" in typed and "Wait" in typed


@pytest.mark.asyncio
async def test_configured_owner_gets_buttons_when_cron_started_the_turn():
    adapter = _adapter(ask_owner_id=int(OWNER))
    buttons = await _ask(adapter, _question(), source=_source("system:cron"))
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_irreversible_question_is_answered_by_the_confirm_only():
    adapter = _adapter()
    buttons = await _ask(adapter, {**_question("Pay $400?", irreversible=True), "ref": "1fa54486"})
    adapter.send.assert_not_awaited()  # buttons, not a typed question
    first = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, first)
    adapter.handle_message.assert_not_awaited()
    first.message.edit.assert_not_awaited()
    assert _taps(adapter) == {} and _open(adapter) == 1
    assert [b.label for b in first.followup.send.await_args.kwargs["view"].children] == ["Confirm A: Yes, ship it", "Cancel"]

    restarted = _adapter()
    confirm = _tap_confirm(first, 0)
    await ask_buttons.handle_interaction(restarted, confirm)
    assert restarted.handle_message.await_args.args[0].text == "> Pay $400?\n\nYes, ship it"
    confirm.delete_original_response.assert_awaited_once()
    confirm.message.edit.assert_not_awaited()
    assert confirm.card.edit.await_args.kwargs["content"].endswith("✅ answered: Yes, ship it")
    assert _taps(restarted)["1fa54486"]["message_id"] == "9001" and _open(restarted) == 0

    again = _tap_confirm(first, 0)
    await ask_buttons.handle_interaction(restarted, again)
    restarted.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_cancelled_or_undelivered_confirm_leaves_the_irreversible_question_open():
    adapter = _adapter()
    buttons = await _ask(adapter, _question("Pay $400?", irreversible=True))
    first = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, first)
    cancel = _tap_confirm(first, 1)
    await ask_buttons.handle_interaction(adapter, cancel)
    cancel.delete_original_response.assert_awaited_once()
    adapter.handle_message.assert_not_awaited()

    second = _tap(buttons[1])  # a changed mind
    await ask_buttons.handle_interaction(adapter, second)
    adapter.handle_message.side_effect = RuntimeError("boom")
    lost = _tap_confirm(second, 0)
    await ask_buttons.handle_interaction(adapter, lost)
    lost.delete_original_response.assert_not_awaited()
    assert _taps(adapter) == {} and _open(adapter) == 1
    adapter.handle_message = AsyncMock(side_effect=_accept)
    await ask_buttons.handle_interaction(adapter, _tap_confirm(second, 0))
    assert adapter.handle_message.await_args.args[0].text.endswith("Wait")


@pytest.mark.asyncio
async def test_only_the_owner_is_asked_to_confirm():
    adapter = _adapter()
    buttons = await _ask(adapter, _question("Pay $400?", irreversible=True))
    stranger = _tap(buttons[0], OTHER)
    await ask_buttons.handle_interaction(adapter, stranger)
    assert "view" not in stranger.followup.send.await_args.kwargs
    first = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, first)
    await ask_buttons.handle_interaction(adapter, _tap_confirm(first, 0, OTHER))
    adapter.handle_message.assert_not_awaited()


def test_yaml_keys_reach_the_adapter_config():
    seeded = discord_adapter._apply_yaml_config({}, {"ask_buttons": False, "ask_owner_id": 42})
    assert seeded["ask_buttons"] is False and seeded["ask_owner_id"] == 42


@pytest.mark.asyncio
async def test_tap_on_a_question_the_agent_closed_is_refused():
    from gateway import ask_store

    adapter = _adapter()
    question = {**_question("Q1?", prefix="1. "), "ref": "aa"}
    buttons = await _ask(adapter, question, {**_question("Q2?", prefix="2. "), "ref": "bb"})
    ask_store.close(adapter._asks_dir, ["aa"], session_key=adapter._source_session_key(_source()))
    await ask_buttons.handle_interaction(adapter, _tap(buttons[0]))
    adapter.handle_message.assert_not_awaited()
    await ask_buttons.handle_interaction(adapter, _tap(buttons[2]))
    adapter.handle_message.assert_awaited_once()
    assert not list(adapter._asks_dir.glob("*.json"))


# ── the text to the owner about a question he has not seen ──────────────────────────────────────

@pytest.fixture
def reach(tmp_path, monkeypatch):
    from gateway import owner_reach
    reach = owner_reach.OwnerReach(tmp_path, tmp_path, {"discord": frozenset({OWNER})})
    monkeypatch.setattr(owner_reach, "_active", reach)
    return reach


async def _posted(adapter, *questions, blocking=None):
    """``questions`` as a turn that a wake started asks them in a thread: its source names no guild."""
    from gateway.run_turn_runner_clarify_delivery import ask_poster
    source = _source(chat_name="Daemonarchy / #apollo / Fleet")
    assert source.guild_id is None
    ctx = SimpleNamespace(_status_chat_id=str(THREAD), source=source, session_key="s", _status_thread_metadata=None)
    runner = SimpleNamespace(_ctx=ctx, _status_adapter_now=lambda: adapter)
    await ask_poster(runner, None, [
        {**q, "blocking": b} for q, b in zip(questions, blocking or [True] * len(questions))])()


@pytest.mark.asyncio
async def test_a_question_of_a_woken_turn_in_a_thread_is_texted_with_the_link_to_its_message(reach):
    adapter = _adapter()
    adapter.channel.id, adapter.channel.guild = THREAD, SimpleNamespace(id=9)
    await _posted(adapter, _question())
    await _posted(adapter, _question(), _question("Pay?", irreversible=True))  # two messages: only the thread is sure
    assert [(q.link, q.where) for q in reach.questions.values()] == [
        ("https://discord.com/channels/9/555/9001", "Discord, Daemonarchy / #apollo / Fleet"),
        ("https://discord.com/channels/9/555", "Chat Daemonarchy / #apollo / Fleet on Discord")]


@pytest.mark.asyncio
@pytest.mark.parametrize("card_fails,blocking,link", [
    (True, (True, False), "https://discord.com/channels/9/555"),  # typed after the second card, whose id comes back
    (False, (True, False), "https://discord.com/channels/9/555/9001"),
    (False, (False, True), "https://discord.com/channels/9/555"),
    (False, (True, True), "https://discord.com/channels/9/555")])
async def test_the_link_is_a_message_only_when_that_message_holds_every_blocking_question(
        reach, monkeypatch, card_fails, blocking, link):
    adapter = _adapter()
    adapter.channel.id, adapter.channel.guild = THREAD, SimpleNamespace(id=9)
    send = ask_buttons.send

    async def first_card_fails(adapter, chat_id, question, **kw):
        return None if card_fails and question["question"] == "Ship?" else await send(adapter, chat_id, question, **kw)

    monkeypatch.setattr(ask_buttons, "send", first_card_fails)
    await _posted(adapter, _question("Ship?"), _question("Pay?"), blocking=blocking)
    assert [q.link for q in reach.questions.values()] == [link]


@pytest.mark.asyncio
async def test_closing_the_first_card_does_not_leave_the_text_linked_to_it(reach):
    adapter = _adapter()
    adapter.channel.id, adapter.channel.guild = THREAD, SimpleNamespace(id=9)
    await _posted(adapter, {**_question(), "ref": "r1"}, {**_question("Pay?"), "ref": "r2"})
    from gateway import owner_reach
    owner_reach.close("s", ["r1"])
    assert [(q.text, q.link) for q in reach.questions.values()] == [("Pay?", "https://discord.com/channels/9/555")]


@pytest.mark.asyncio
@pytest.mark.parametrize("length,messages,link", [
    (20, 1, "https://discord.com/channels/9/555/9001"), (900, 3, "https://discord.com/channels/9/555")])
async def test_typed_questions_link_their_message_only_when_it_holds_them_all(reach, length, messages, link):
    """Five questions without buttons share one text, which the adapter's own ``send`` splits when it is long."""
    adapter = _adapter(ask_buttons=False)
    del adapter.send
    ids = iter(range(9001, 9100))
    adapter.channel = SimpleNamespace(id=THREAD, guild=SimpleNamespace(id=9),
                                      send=AsyncMock(side_effect=lambda **kw: SimpleNamespace(id=next(ids))))
    adapter._resolve_channel.return_value = adapter.channel
    await _posted(adapter, *(_question(f"{n} " + "x" * length) for n in range(5)))
    assert adapter.channel.send.await_count == messages
    assert [q.link for q in reach.questions.values()] == [link]


@pytest.mark.asyncio
async def test_a_failed_link_lookup_keeps_the_question_and_he_can_still_cancel_it(reach):
    adapter = _adapter()

    async def fails(_chat_id):
        raise RuntimeError("Discord is down")

    adapter.chat_link = fails
    await _posted(adapter, _question())
    assert [q.link for q in reach.questions.values()] == [""]
    reach.questions.clear()

    async def he_writes(_chat_id):
        reach.saw("discord", "message")
        return "https://discord.com/channels/9/555"

    adapter.chat_link = he_writes
    await _posted(adapter, _question())
    assert reach.questions == {}
