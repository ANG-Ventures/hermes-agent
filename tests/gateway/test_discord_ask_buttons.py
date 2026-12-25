"""Buttons under a ``clarify(wait=false)`` question: they outlive the turn and the gateway process.

A "restart" here is a second adapter over the same HERMES_HOME: nothing but the file on disk connects
the tap to the question. The tap goes through the adapter's real ``_build_slash_event``.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import plugins.platforms.discord.adapter as discord_adapter
import pytest
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionSource
from plugins.platforms.discord import ask_buttons

OWNER, OTHER, THREAD = "42", "77", 555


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
    if not adapter.channel.send.await_args:
        return []
    return adapter.channel.send.await_args.kwargs["view"].children


def _tap(button, user_id=OWNER):
    # Built without __init__: the real discord.Thread needs a guild, a connection state and a payload.
    cls = type("_Thread", (discord_adapter.discord.Thread,), {"parent": None, "topic": None})
    channel = object.__new__(cls)
    channel.id, channel.name, channel.parent_id, channel.guild = THREAD, "t", None, None
    return SimpleNamespace(
        data={"custom_id": button.custom_id}, channel=channel, channel_id=THREAD, guild_id=None, guild=None,
        user=SimpleNamespace(id=int(user_id), display_name="u"), message=SimpleNamespace(edit=AsyncMock()),
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))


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


@pytest.mark.asyncio
async def test_five_questions_are_answered_one_by_one():
    adapter = _adapter()
    buttons = await _ask(adapter, *(_question(f"Q{i}?", prefix=f"{i}. ") for i in range(1, 6)))
    assert sorted({b.row for b in buttons}) == [0, 1, 2, 3, 4]
    tap = _tap(next(b for b in buttons if b.row == 3))
    await ask_buttons.handle_interaction(adapter, tap)
    assert "Q4?" in adapter.handle_message.await_args.args[0].text
    after = tap.message.edit.await_args.kwargs["view"].children
    assert {b.row for b in after if b.disabled} == {3}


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
async def test_irreversible_question_has_no_button():
    adapter = _adapter()
    buttons = await _ask(adapter, _question(prefix="1. "), _question("Pay $400?", irreversible=True, prefix="2. "))
    assert {b.row for b in buttons} == {0}
    assert "Pay" not in adapter.channel.send.await_args.kwargs["content"]
    assert "2. Pay $400?" in adapter.send.await_args.kwargs["content"]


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
