"""A mid-turn message that mentions model, effort or speed runs as its own turn (t_8a0c19d5).

Owner ruling 2026-12-15 (Discord 1582609533413625928, design C): such a message from a person is
not steered into the running turn. The gateway queues it, so it opens the next turn and
session_model's existing opener-consent check reads it as that turn's message, from its sender.
Ordinary follow-ups, bots and internal events keep today's path.
"""
from __future__ import annotations

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.route_setting_mention import mentions_route_setting
from gateway.run import GatewayRunner
from gateway.session import SessionSource

SK = "agent:main:discord:dm:chat-1"


class _Agent:
    _supports_active_turn_redirect = True

    def __init__(self):
        self.steered: list[str] = []
        self.redirected: list[str] = []
        self.interrupted: list = []

    def steer(self, text):
        self.steered.append(text)
        return True

    def redirect(self, text):
        self.redirected.append(text)
        return True

    def interrupt(self, text=None):
        self.interrupted.append(text)


class _Adapter:
    def __init__(self):
        self._pending_messages: dict = {}


def _event(text: str, *, user: str = "ace", mid: str = "m1", bot: bool = False) -> MessageEvent:
    source = SessionSource(platform=Platform.DISCORD, chat_id="chat-1", chat_type="dm", user_id=user,
                           is_bot=bot)
    return MessageEvent(text=text, source=source, message_id=mid, message_type=MessageType.TEXT)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    runner = GatewayRunner(config=GatewayConfig())
    adapter = _Adapter()
    runner.adapters = {Platform.DISCORD: adapter}
    agent = _Agent()
    runner._session_state(SK).turn.agent = agent
    return runner, adapter, agent


async def _busy(runner, event, mode, agent):
    """run_busy._handle_active_session_busy_message's steer-or-queue step, as it calls it."""
    outcome = await runner._resolve_busy_steer_or_redirect(event, SK, mode, agent)
    if not outcome.steered and not outcome.redirected:
        if outcome.effective_mode == "queue" and mode == "steer":
            runner._mark_steer_when_live(event)
        runner._queue_or_replace_pending_event(SK, event)
    return outcome


def _queued(runner, adapter):
    from gateway import queue_mgmt
    return queue_mgmt.active_items(runner, SK, adapter)


@pytest.mark.asyncio
async def test_speed_request_mid_turn_is_queued_as_its_own_turn_and_consent_reads_it(rig):
    runner, adapter, agent = rig
    event = _event("switch to priority speed")
    outcome = await _busy(runner, event, "steer", agent)
    assert outcome.steered is False and outcome.effective_mode == "queue"
    assert agent.steered == []                       # the running turn never sees the request
    assert _queued(runner, adapter) == [event]       # it opens the next turn
    assert not getattr(event, runner._STEER_WHEN_LIVE_ATTR, False)   # never steered by reference
    # The next turn: its opening message is this one, so the unchanged opener check accepts fast.
    from tools.session_model_tool import _current_user_text, normalize_speed
    next_agent = type("A", (), {"_persist_user_message_override": event.text})()
    runner._running_agents = {SK: next_agent}
    assert normalize_speed("fast", _current_user_text(runner, SK)) == ("fast", None)


@pytest.mark.asyncio
async def test_queued_reference_steer_skips_a_settings_message(rig):
    """A follow-up queued while the agent was starting is steered by reference once it is live;
    a settings message is not, and nothing behind it overtakes it."""
    runner, adapter, agent = rig
    event = _event("use opus please")
    setattr(event, runner._STEER_WHEN_LIVE_ATTR, True)
    runner._queue_or_replace_pending_event(SK, event)
    agent.steer_ref = lambda commit: True
    assert await runner._ref_queued_followup(event, SK, agent) == "unsteerable"
    assert not getattr(event, runner._STEER_WHEN_LIVE_ATTR, False)
    assert _queued(runner, adapter) == [event]


@pytest.mark.asyncio
async def test_ordinary_mid_turn_message_is_still_steered(rig):
    runner, adapter, agent = rig
    outcome = await _busy(runner, _event("also check the logs"), "steer", agent)
    assert outcome.steered is True
    assert len(agent.steered) == 1 and agent.steered[0].endswith("also check the logs")
    assert _queued(runner, adapter) == []


@pytest.mark.asyncio
async def test_another_participants_settings_message_runs_as_that_participant(rig):
    runner, adapter, agent = rig
    event = _event("go fast", user="bob", mid="m2")
    await _busy(runner, event, "steer", agent)
    assert agent.steered == []
    queued = _queued(runner, adapter)
    assert queued == [event] and queued[0].source.user_id == "bob"


@pytest.mark.asyncio
async def test_bot_settings_message_keeps_todays_steer(rig):
    runner, adapter, agent = rig
    outcome = await _busy(runner, _event("switch to priority speed", user="bot1", bot=True), "steer", agent)
    assert outcome.steered is True and len(agent.steered) == 1


@pytest.mark.asyncio
async def test_interrupt_mode_settings_message_is_not_redirected_into_the_turn(rig):
    runner, adapter, agent = rig
    event = _event("reasoning effort high from now on")
    outcome = await _busy(runner, event, "interrupt", agent)
    assert outcome.redirected is False and agent.redirected == []
    assert _queued(runner, adapter) == [event]


@pytest.mark.asyncio
async def test_interrupt_mode_ordinary_message_still_redirects(rig):
    runner, adapter, agent = rig
    outcome = await _busy(runner, _event("look at the other file"), "interrupt", agent)
    assert outcome.redirected is True and len(agent.redirected) == 1


def test_voice_note_asking_for_a_model_keeps_todays_path(rig):
    """Attachments are never classified: a transcript is not the person's authored text."""
    runner, _adapter, _agent = rig
    voice = MessageEvent(text="", source=_event("").source, message_id="v1", message_type=MessageType.VOICE,
                         media_urls=["/tmp/note.ogg"], media_types=["audio/ogg"])
    voice._gateway_pending_stt_text = "switch yourself to opus"
    voice._gateway_pending_stt_transcripts = ["switch yourself to opus"]
    assert runner._route_setting_own_turn(voice, SK) is False


@pytest.mark.asyncio
async def test_runner_interrupt_path_queues_a_settings_message_and_never_redirects(rig):
    """gateway/run_inbound.py's busy-interrupt path: queued, then the turn is interrupted, so the
    queue drains it as its own turn (Prism 0fefa35704c4)."""
    runner, adapter, agent = rig
    event = _event("switch to priority speed")
    await runner._hm_busy_interrupt(event, event.source, agent, SK)
    assert agent.redirected == []
    assert _queued(runner, adapter) == [event]
    assert len(agent.interrupted) == 1


@pytest.mark.asyncio
async def test_runner_interrupt_path_still_redirects_an_ordinary_message(rig):
    runner, adapter, agent = rig
    await runner._hm_busy_interrupt(_event("look at the other file"), _event("").source, agent, SK)
    assert len(agent.redirected) == 1 and agent.interrupted == []


def _photo(caption: str, *, user: str, mid: str) -> MessageEvent:
    return MessageEvent(text=caption, source=_event("", user=user).source, message_id=mid,
                        message_type=MessageType.PHOTO, media_urls=["/tmp/shot.png"], media_types=["image/png"])


@pytest.mark.asyncio
async def test_other_senders_photo_never_merges_into_a_queued_settings_request(rig):
    """Prism a07f261cf740: runner interrupt path, then the runner's photo path. Bob's caption must
    not join Alice's settings turn, which would run under Alice's id."""
    runner, adapter, agent = rig
    runner._effective_busy_input_mode = lambda _source: "interrupt"
    alice = _event("What model is active?", user="alice", mid="m1")
    await runner._hm_busy_interrupt(alice, alice.source, agent, SK)
    bob = _photo("switch to opus", user="bob", mid="m2")
    handled, _ = await runner._hm_busy_slash_or_photo(bob, bob.source, SK)
    assert handled is True
    assert alice.text == "What model is active?" and alice.media_urls == []
    assert _queued(runner, adapter) == [alice, bob]
    assert _queued(runner, adapter)[0].source.user_id == "alice"


@pytest.mark.asyncio
async def test_same_senders_photo_never_merges_into_a_queued_settings_request(rig):
    """Prism bfef4bd1c545: a merged photo would put its generated description into the opener."""
    runner, adapter, agent = rig
    head = _event("What model is active?", mid="m1")
    await _busy(runner, head, "steer", agent)
    photo = _photo("", user="ace", mid="m2")
    runner._queue_or_replace_pending_event(SK, photo)
    assert head.media_urls == [] and head.message_type == MessageType.TEXT
    assert _queued(runner, adapter) == [head, photo]


def test_settings_request_never_merges_into_a_queued_photo(rig):
    runner, adapter, _agent = rig
    photo = _photo("look", user="ace", mid="m1")
    runner._queue_or_replace_pending_event(SK, photo)
    request = _event("use opus", mid="m2")
    assert runner._route_setting_own_turn(request, SK) is True
    runner._hm_merge_pending_for_source(request.source, SK, request, merge_text=True)
    assert photo.text == "look"
    assert _queued(runner, adapter) == [photo, request]


def test_display_name_prefix_is_not_consent(rig):
    """Prism c21fc09d5ade: a sender named 'Fast' in a shared chat asks an ordinary question."""
    runner, _adapter, _agent = rig
    from gateway.session_context import clear_session_vars, set_session_vars
    from tools.session_model_tool import _current_user_text, normalize_speed
    source = SessionSource(platform=Platform.DISCORD, chat_id="chat-1", chat_type="group", user_id="u9",
                           user_name="Fast")
    event = MessageEvent(text="What model is active?", source=source, message_id="m1",
                         message_type=MessageType.TEXT)
    runner.config.group_sessions_per_user = False
    opener = runner._prefix_inbound_sender_context(event, source, event.text)
    assert opener == "[Fast] What model is active?"
    runner._running_agents = {SK: type("A", (), {"_persist_user_message_override": opener})()}
    tokens = set_session_vars(user_name="Fast")
    try:
        assert _current_user_text(runner, SK) == "What model is active?"
        assert normalize_speed("fast", _current_user_text(runner, SK))[0] is None
        runner._running_agents[SK]._persist_user_message_override = "[Fast] go fast"
        assert normalize_speed("fast", _current_user_text(runner, SK)) == ("fast", None)
    finally:
        clear_session_vars(tokens)


@pytest.mark.asyncio
async def test_refused_at_cap_behind_a_settings_request_says_so(rig, monkeypatch):
    """Prism f7964be8d547: a photo that cannot merge into a settings request and finds the queue
    full gets the queue-full notice, not a 'queued' acknowledgement."""
    runner, adapter, agent = rig
    head = _event("What model is active?", mid="m1")
    await _busy(runner, head, "steer", agent)
    cap = 32
    monkeypatch.setattr(runner, "_queue_budget", lambda *_a: (cap, cap))
    monkeypatch.setattr(runner, "_is_user_authorized_for_source", lambda _s: True)
    monkeypatch.setattr(runner, "_admit_bot_message_for_source", lambda _s: True)
    monkeypatch.setattr(runner, "_effective_busy_input_mode", lambda _s: "steer")
    sent = []

    async def _reply(_event, _adapter, message):
        sent.append(message)

    monkeypatch.setattr(runner, "_send_busy_ack_reply", _reply)
    photo = _photo("", user="bob", mid="m2")
    assert await runner._handle_active_session_busy_message(photo, SK) is True
    assert head.media_urls == [] and photo._gateway_accepted is False
    from agent.i18n import t
    assert sent == [t("gateway.queue.cap_reached", cap=cap)]


def test_same_senders_photo_still_merges(rig):
    runner, adapter, _agent = rig
    head = _event("look at this", user="alice", mid="m1")
    runner._queue_or_replace_pending_event(SK, head)
    runner._queue_or_replace_pending_event(SK, _photo("and this", user="alice", mid="m2"))
    assert _queued(runner, adapter) == [head] and head.media_urls == ["/tmp/shot.png"]


def test_photo_with_a_settings_caption_keeps_todays_steer(rig):
    """Prism 822adc917896: its own turn would carry a generated image description."""
    runner, _adapter, _agent = rig
    assert runner._route_setting_own_turn(_photo("switch to priority speed", user="ace", mid="p1"), SK) is False


def test_failed_transcription_note_is_not_the_persons_words(rig):
    """Prism bf8198c7b880: only successful transcripts and the text are matched."""
    runner, _adapter, _agent = rig
    voice = MessageEvent(text="also check the logs", source=_event("").source, message_id="v2",
                         message_type=MessageType.VOICE, media_urls=["/tmp/fast.ogg"], media_types=["audio/ogg"])
    voice._gateway_pending_stt_text = "also check the logs\n[voice note /tmp/fast.ogg could not be transcribed]"
    voice._gateway_pending_stt_transcripts = []
    assert runner._route_setting_own_turn(voice, SK) is False


@pytest.mark.parametrize("text", [
    "switch to priority speed", "go fast", "/fast fast", "use opus", "high effort", "more reasoning",
    "Please leave speed_tier alone", "try claude-opus-4-5", "change the model", "ULTRAFAST",
])
def test_mentions(text):
    assert mentions_route_setting(text)


@pytest.mark.parametrize("text", [
    "", "also check the logs", "breakfast is ready", "the speedometer", "steadfast", "remodel it",
])
def test_no_mention(text):
    assert not mentions_route_setting(text)
