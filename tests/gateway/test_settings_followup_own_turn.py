"""A person's mid-reply model/effort/speed request runs as its own turn (t_7ee57106, design cut of #1039).

Owner ruling 2026-12-15 (Discord 1582609533413625928): the request is admitted at ONE point, called
first by both busy entry points (``_hm_handle_running_session_message`` and
``_handle_active_session_busy_message``), before grace batching, steer, redirect, interrupt, queue or
photo handling. An admitted event goes on a per-session list (cap 4), gets one acknowledgement, and
runs at the turn-end drain as its own turn, under its own sender, with its raw words as the text
``session_model``'s consent check reads. Everything else takes main's path, byte for byte.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import queue_mgmt, settings_followup
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tools.session_model_tool import _current_user_text, _model_words, normalize_speed, user_asked_for

MODES = ("steer", "interrupt", "queue")
ENTRIES = ("inbound", "adapter")


class _Agent:
    _supports_active_turn_redirect = True

    def __init__(self):
        self.steered: list = []
        self.redirected: list = []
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
        self.get_pending_message = lambda key: self._pending_messages.pop(key, None)


class _Rig(SimpleNamespace):
    pass


def _source(platform, user="alice", name=None, chat_type="dm"):
    return SessionSource(platform=platform, chat_id="chat-1", chat_type=chat_type, user_id=user,
                         user_name=name or user)


def _make_rig(tmp_path, monkeypatch, mode, *, platform=Platform.DISCORD, chat_type="dm"):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    # A group chat shares one session among its members (the case where a sender prefix exists).
    runner = GatewayRunner(config=GatewayConfig(group_sessions_per_user=chat_type != "group"))
    adapter = _Adapter()
    runner.adapters = {platform: adapter}
    runner._is_user_authorized_for_source = lambda _s: True
    runner._admit_bot_message_for_source = lambda _s: True
    runner._route_plaintext_approval_while_busy = AsyncMock(return_value=False)
    runner._effective_busy_input_mode = lambda _s: mode
    runner._session_has_compression_in_flight = AsyncMock(return_value=False)
    sent: list = []

    async def _send(event, _adapter, content, **_kw):
        sent.append((event.message_id, content))
    runner._send_busy_reply = _send
    stt = AsyncMock(return_value=("a voice transcript", ["a voice transcript"]))
    monkeypatch.setattr(runner, "_transcribe_and_echo_pending_voice", stt)

    async def _vision(image_url, user_prompt=None, **_kw):
        return json.dumps({"success": True, "analysis": "a picture"})
    monkeypatch.setattr("tools.vision_tools.vision_analyze_tool", _vision)
    sk = runner._session_key_for_source(_source(platform, chat_type=chat_type))
    agent = _Agent()
    state = runner._session_state(sk)
    state.turn.agent = agent
    state.turn.started_ts = time.time() - (0.5 if platform == Platform.TELEGRAM else 60.0)
    return _Rig(runner=runner, adapter=adapter, agent=agent, sent=sent, sk=sk, platform=platform,
                chat_type=chat_type, tmp_path=tmp_path)


def _text(rig, text, mid, user="alice", name=None):
    return MessageEvent(text=text, message_type=MessageType.TEXT, message_id=mid,
                        source=_source(rig.platform, user, name, rig.chat_type))


def _photo(rig, caption, mid, user="bob"):
    path = rig.tmp_path / f"{mid}.png"
    path.write_bytes(b"\x89PNG fake")
    return MessageEvent(text=caption, message_type=MessageType.PHOTO, message_id=mid,
                        source=_source(rig.platform, user, chat_type=rig.chat_type),
                        media_urls=[str(path)], media_types=["image/png"])


def _voice(rig, mid, user="bob"):
    return MessageEvent(text="", message_type=MessageType.VOICE, message_id=mid,
                        source=_source(rig.platform, user, chat_type=rig.chat_type),
                        media_urls=[f"/tmp/{mid}.ogg"], media_types=["audio/ogg"])


async def _arrive(rig, event, entry):
    """The event through one of the two real busy entry points. Returns what the entry returned."""
    if entry == "inbound":
        return await rig.runner._hm_handle_running_session_message(event, event.source, rig.sk)
    return await rig.runner._handle_active_session_busy_message(event, rig.sk)


def _queued(rig):
    return queue_mgmt.active_items(rig.runner, rig.sk, rig.adapter)


def _followups(rig):
    return list(rig.runner._session_state(rig.sk).conversation.settings_followups)


def _trace(rig, returned):
    """Everything main's busy path can touch, as comparable data."""
    return {
        "returned": returned if not isinstance(returned, MessageEvent) else returned.message_id,
        "steered": list(rig.agent.steered), "redirected": list(rig.agent.redirected),
        "interrupted": list(rig.agent.interrupted),
        "queue": [(e.message_id, e.message_type, e.text, e.source.user_id) for e in _queued(rig)],
        "followups": [e.message_id for e in _followups(rig)],
        "sent": list(rig.sent),
        "turn_agent_is_running_agent": rig.runner._session_state(rig.sk).turn.agent is rig.agent,
    }


async def _drain(rig, result=None):
    return await rig.runner._run_agent_drain_pending(result or {"final_response": "ok"}, rig.adapter,
                                                     _source(rig.platform, chat_type=rig.chat_type), rig.sk)


async def _run_followup(rig, pending_event, pending, *, prepared=None):
    """The real follow-up step (``_run_agent_queued_followup``) with ``_run_agent`` captured: the
    recursive turn's kwargs are what the next turn runs under."""
    runner = rig.runner
    runner._run_agent = AsyncMock(return_value={"final_response": "done", "messages": []})
    runner._run_agent_deliver_first_response = AsyncMock()
    runner._refresh_agent_cache_message_count = AsyncMock()
    runner._persist_prompt_pins = AsyncMock()
    if prepared is not None:
        runner._prepare_profile_scoped_inbound_message_text = AsyncMock(return_value=prepared)
    turn_ctx = SimpleNamespace(
        source=_source(rig.platform, "alice", chat_type=rig.chat_type), session_id="sid", session_key=rig.sk,
        run_generation=None, _interrupt_depth=0, history=[], _status_thread_metadata=None,
        context_prompt=None, channel_prompt=None, result_holder=[None])
    await GatewayRunner._run_agent_queued_followup(
        runner, turn_ctx, adapter=rig.adapter, pending=pending, pending_event=pending_event,
        response="resp", result={"final_response": "resp", "messages": []}, stream_task=None)
    return runner._run_agent.await_args.kwargs


def _consent_text(rig, persist):
    """What session_model's opener-consent check reads for a turn persisted with ``persist``."""
    rig.runner._running_agents = {rig.sk: SimpleNamespace(_persist_user_message_override=persist)}
    return _current_user_text(rig.runner, rig.sk)


# ── An admitted request: no agent verb, shared queue and running turn untouched, one own turn ──

@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("mode", MODES)
async def test_admitted_request_reaches_no_agent_verb_and_becomes_its_own_turn(tmp_path, monkeypatch, entry, mode):
    rig = _make_rig(tmp_path, monkeypatch, mode)
    before = _text(rig, "also check the logs", "q1")
    rig.runner._queue_or_replace_pending_event(rig.sk, before)      # something already in the shared queue
    request = _text(rig, "switch to priority speed", "r1", user="bob")
    returned = await _arrive(rig, request, entry)

    assert rig.agent.steered == rig.agent.redirected == rig.agent.interrupted == []
    assert [e.message_id for e in _queued(rig)] == ["q1"]           # shared queue untouched
    assert rig.runner._session_state(rig.sk).turn.agent is rig.agent  # running turn untouched
    assert _followups(rig) == [request]
    ack = settings_followup_ack()
    assert (returned == ack and rig.sent == []) if entry == "inbound" else (returned is True and rig.sent == [("r1", ack)])

    event, pending = await _drain(rig)                               # turn ends: the request runs first
    assert event is request and pending == "switch to priority speed"
    kwargs = await _run_followup(rig, event, pending)
    assert kwargs["source"].user_id == "bob"
    assert kwargs["persist_user_message"] == "switch to priority speed"
    assert kwargs["persist_user_display_metadata"]["settings_followup"] is True
    assert normalize_speed("fast", _consent_text(rig, kwargs["persist_user_message"])) == ("fast", None)
    queue_mgmt.claim_inflight(rig.runner, rig.sk, event)
    nxt, _ = await _drain(rig)                                      # then main's queue, unchanged
    assert nxt is before and _followups(rig) == []


def settings_followup_ack():
    from agent.i18n import t
    return t("gateway.busy.queued_head") + t("gateway.busy.queued_tail")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_telegram_grace_window_admits_before_batching(tmp_path, monkeypatch, mode):
    """Inside Telegram's post-start grace window main merges texts into one opener; the request is
    admitted first and never merged."""
    rig = _make_rig(tmp_path, monkeypatch, mode, platform=Platform.TELEGRAM)
    first = _text(rig, "and look at the tests", "a1")
    assert await _arrive(rig, first, "inbound") is None              # main's grace batching
    request = _text(rig, "go fast", "r1", user="bob")
    assert await _arrive(rig, request, "inbound") == settings_followup_ack()
    assert rig.agent.steered == rig.agent.redirected == rig.agent.interrupted == []
    assert _followups(rig) == [request]
    assert all("go fast" not in (e.text or "") for e in _queued(rig))
    assert [e.message_id for e in _queued(rig)] == ["a1"]


# ── Alice's opener, then Bob's request, photo and voice ───────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("mode", MODES)
async def test_bobs_request_runs_under_bob_with_only_his_words(tmp_path, monkeypatch, entry, mode):
    rig = _make_rig(tmp_path, monkeypatch, mode, chat_type="group")
    request = _text(rig, "go fast", "b1", user="bob")
    photo = _photo(rig, "go fast", "b2")
    voice = _voice(rig, "b3")
    for event in (request, photo, voice):
        await _arrive(rig, event, entry)
    assert _followups(rig) == [request]                              # photo and voice never admitted
    assert all(getattr(e, settings_followup.ATTR, False) is False for e in (photo, voice))

    event, pending = await _drain(rig)
    assert event is request
    kwargs = await _run_followup(rig, event, pending, prepared="[Alice] What model is active?\n\n[bob] go fast")
    assert kwargs["source"].user_id == "bob"
    assert kwargs["persist_user_message"] == "go fast"
    consent = _consent_text(rig, kwargs["persist_user_message"])
    assert consent == "go fast" and "Alice" not in consent and "What model" not in consent


# ── Display names never reach the text consent reads ─────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ENTRIES)
async def test_display_name_fast_or_opus_is_not_in_consent_text(tmp_path, monkeypatch, entry):
    rig = _make_rig(tmp_path, monkeypatch, "steer", chat_type="group")
    monkeypatch.setattr("gateway.session._discord_tools_loaded", lambda: True)
    fast_named = _text(rig, "use opus please", "f1", user="u-fast", name="Fast")
    opus_named = _text(rig, "go fast", "o1", user="u-opus", name="Opus")
    for event in (fast_named, opus_named):
        await _arrive(rig, event, entry)
    assert _followups(rig) == [fast_named, opus_named]
    for expected, refused in ((fast_named, "fast"), (opus_named, "opus")):
        event, pending = await _drain(rig)
        assert event is expected
        kwargs = await _run_followup(rig, event, pending)            # the REAL inbound preparation
        queue_mgmt.claim_inflight(rig.runner, rig.sk, event)
        consent = _consent_text(rig, kwargs["persist_user_message"])
        assert expected.source.user_name in kwargs["message"]       # the real wrapper names the sender
        assert consent == expected.text
        assert "Fast" not in consent and "Opus" not in consent
        if refused == "fast":
            assert normalize_speed("fast", consent)[0] is None
        else:
            assert not user_asked_for(_model_words("opus"), consent)


# ── Not admitted: list full, classifier exception, questions — main's trace exactly ──────────

async def _replay(tmp_path, monkeypatch, mode, entry, *, prefill, event_text, main, break_classifier=False):
    rig = _make_rig(tmp_path, monkeypatch, mode)
    for i in range(prefill):
        rig.runner._session_state(rig.sk).conversation.settings_followups.append(_text(rig, "go fast", f"p{i}"))
    rig.runner._queue_or_replace_pending_event(rig.sk, _text(rig, "earlier", "q0"))
    with monkeypatch.context() as m:
        if main:
            m.setattr(settings_followup, "admit", lambda *_a: (False, None))
        if break_classifier:
            m.setattr(settings_followup, "is_settings_request", MagicMock(side_effect=RuntimeError("boom")))
        returned = await _arrive(rig, _text(rig, event_text, "x1", user="bob"), entry)
        return _trace(rig, returned)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", ["list_full", "classifier_exception", "question", "plain"])
async def test_not_admitted_traffic_traces_exactly_as_main(tmp_path, monkeypatch, entry, mode, case, caplog):
    kw = {"list_full": dict(prefill=4, event_text="switch to opus"),
          "classifier_exception": dict(prefill=0, event_text="switch to opus", break_classifier=True),
          "question": dict(prefill=0, event_text="how fast did the build finish?"),
          "plain": dict(prefill=0, event_text="also check the logs")}[case]
    caplog.set_level("INFO", logger="gateway.settings_followup")
    head = await _replay(tmp_path / "head", monkeypatch, mode, entry, main=False, **kw)
    base = await _replay(tmp_path / "main", monkeypatch, mode, entry, main=True, **kw)
    assert head == base
    assert "x1" not in head["followups"]
    if case != "plain" and case != "question":                       # the reason is logged, never silent
        assert ("list full" if case == "list_full" else "admission failed") in caplog.text
        landed = (head["steered"] or head["redirected"] or head["interrupted"]
                  or any(q[0] == "x1" for q in head["queue"]))
        assert landed                                                # main's path took it: nothing dropped


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("mode", MODES)
async def test_ordinary_message_after_an_admitted_request_is_handled_as_on_main(tmp_path, monkeypatch, entry, mode):
    """#1039's read, property 4: there, an ordinary message sent after a held request queued behind
    it instead of steering. Here the request is off the shared queue, so the ordinary message gets
    exactly main's handling."""
    head = _make_rig(tmp_path / "head", monkeypatch, mode)
    await _arrive(head, _text(head, "go fast", "r1", user="bob"), entry)
    sent_before = list(head.sent)
    returned = await _arrive(head, _text(head, "also check the logs", "o1", user="bob"), entry)
    got = _trace(head, returned)
    got["sent"] = got["sent"][len(sent_before):]
    got["followups"] = []
    with monkeypatch.context() as m:
        base = _make_rig(tmp_path / "main", monkeypatch, mode)
        m.setattr(settings_followup, "admit", lambda *_a: (False, None))
        want = _trace(base, await _arrive(base, _text(base, "also check the logs", "o1", user="bob"), entry))
    assert got == want


# ── /stop, /new and reset clear the list and say what they dropped ───────────────────────────

@pytest.mark.parametrize("reason", ["stop_command_handler", "new_command"])
def test_stop_and_new_drop_the_list_and_log_it(tmp_path, monkeypatch, reason, caplog):
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    rig.runner._session_state(rig.sk).conversation.settings_followups.append(_text(rig, "go fast", "d1"))
    rig.runner._release_running_agent_state = MagicMock()
    caplog.set_level("INFO", logger="gateway.settings_followup")
    import asyncio
    asyncio.run(rig.runner._interrupt_and_clear_session(
        rig.sk, _source(rig.platform), interrupt_reason="Stop requested", invalidation_reason=reason,
        release_running_state=False))
    assert _followups(rig) == []
    assert f"dropped 1 on {reason}" in caplog.text and "d1" in caplog.text


def test_person_reset_drops_and_automatic_reset_carries(tmp_path, monkeypatch, caplog):
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    caplog.set_level("INFO", logger="gateway.settings_followup")
    event = _text(rig, "go fast", "d1")
    rig.runner._session_state(rig.sk).conversation.settings_followups.append(event)
    rig.runner._clear_conversation_scope(rig.sk, reason="auto_reset")
    assert _followups(rig) == [event]
    rig.runner._clear_conversation_scope(rig.sk, reason="session_reset")
    assert _followups(rig) == [] and "dropped 1 on reset:session_reset" in caplog.text


# ── Drain order and interrupted turns ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_followups_drain_first_in_first_out_each_its_own_turn(tmp_path, monkeypatch):
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    first, second = _text(rig, "go fast", "r1", user="bob"), _text(rig, "use opus", "r2", user="carol")
    for event in (first, second):
        await _arrive(rig, event, "adapter")
    got = []
    for _ in range(3):
        event, pending = await _drain(rig)
        if event is None:
            break
        got.append((event.message_id, pending, event.source.user_id))
        queue_mgmt.claim_inflight(rig.runner, rig.sk, event)
    assert got == [("r1", "go fast", "bob"), ("r2", "use opus", "carol")]


@pytest.mark.asyncio
async def test_interrupted_turn_runs_mains_interrupt_text_first(tmp_path, monkeypatch):
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    request = _text(rig, "go fast", "r1", user="bob")
    await _arrive(rig, request, "adapter")
    event, pending = await _drain(rig, {"interrupted": True, "interrupt_message": "do the other thing"})
    assert event is None and pending == "do the other thing"
    assert _followups(rig) == [request]


def test_request_admitted_after_the_in_band_drain_runs_at_the_adapter_idle_exit(tmp_path, monkeypatch):
    """Admitted while the finished turn delivers its reply (its in-band drain already ran): the
    adapter's idle exit starts it as its own turn, before a kept /fast X; never while draining."""
    from gateway.platforms.base import BasePlatformAdapter
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    request = _text(rig, "go fast", "r1", user="bob")
    assert settings_followup.admit(rig.runner, request, rig.sk)[0]
    adapter = SimpleNamespace(gateway_runner=rig.runner)
    rig.runner._draining = True
    assert BasePlatformAdapter._take_deferred_setting(adapter, rig.sk) is None
    rig.runner._draining = False
    assert BasePlatformAdapter._take_deferred_setting(adapter, rig.sk) is request
    assert BasePlatformAdapter._take_deferred_setting(adapter, rig.sk) is None


@pytest.mark.parametrize("followup", [True, False])
def test_interrupted_history_keeps_a_followups_raw_words(tmp_path, monkeypatch, followup):
    """A history ending in a tool row makes the runner persist the prepared text (main). A settings
    follow-up keeps its raw words there, so no sender prefix or routing note reaches consent."""
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext
    rig = _make_rig(tmp_path, monkeypatch, "steer", chat_type="group")
    prepared = "[Triggering message id: `f1`]\n\n[Fast] use opus please"
    ctx = TurnContext(message=prepared, persist_user_message="use opus please", session_key=rig.sk,
                      source=_source(rig.platform, "u-fast", "Fast", "group"),
                      history=[{"role": "tool", "content": "x", "timestamp": time.time()}],
                      persist_user_display_metadata={"settings_followup": True} if followup else None)
    persist, _ts = TurnRunner(rig.runner, ctx)._prepare_turn_message(ctx.history)
    assert persist == ("use opus please" if followup else prepared)   # main's rule for everything else


# ── The classifier is narrow ──────────────────────────────────────────────────────────────────
# Exact lists from the operator's read of #1041 @ 7f176de7 (2026-12-15 22:20): the old verb +
# four-word-gap pattern admitted 18 of ORDINARY.

ORDINARY = [
    "use the model routing skill for that dispatch", "change the model class in models.py to a dataclass",
    "set the speed limit to 10 in the config", "go ahead, that's fast", "change the font back to normal",
    "use the reasoning from the earlier doc", "switch the thinking on that, the tablet is the problem not the wifi",
    "set the effort estimate on the card to two hours", "use opus for the worker, not for you",
    "go with the standard", "change it so the camera opens fast", "use the fast lane for the review",
    "set priority to 100 on that card", "enable the reasoning column on the dashboard",
    "disable the model picker on the tablet", "go back to the kitchen tablet and check the speed",
    "use the same model as the kitchen sensor, the Shelly one", "switch to the theater tablet, that one is priority",
    "change the wall tablet idle mode back to normal", "set the sand table speed to slow",
    "use sol for the outside read", "go check if the download finished, it should be fast",
    "back to the eureka thing, any reply?", "turn the kitchen lights off", "turn off the fast charging on the tablet",
    "set it to standard", "that model is wrong", "how fast did the build finish?", "use the fast path in the parser",
    "delegate it and use high effort for the reviewer",
]
REQUESTS = [
    "switch to opus", "switch to priority speed", "go fast", "go to priority speed", "use fable",
    "set effort to high", "set reasoning to xhigh", "turn fast mode on", "turn fast mode off",
    "back to normal speed", "change model to opus", "switch this chat to fable with high effort", "/model opus",
    "/fast fast", "please switch to opus", "can you switch to priority speed", "disable reasoning", "use high effort",
]


# A slice of the runtime catalog (Studio runtime, 2026-12-15: 808 names), so the lists do not depend
# on this host's config.
CATALOG = {"opus", "opus-1", "fable", "fable-0", "sol", "sol-e", "sonnet", "haiku", "astra", "luna", "terra",
           "gpt-5.5", "o3", "kimi", "grok-fast", "writer", "ok3"}


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(settings_followup, "_catalog_names", lambda: set(CATALOG))


@pytest.mark.parametrize("text", REQUESTS)
def test_classifier_admits_change_requests(catalog, text):
    assert settings_followup.is_settings_request(text)


@pytest.mark.parametrize("text", ORDINARY + [
    "also check the logs", "What model is active?", "did you switch to opus?", "go step by step", "",
    "switch to opus " + "please " * 20,
])
def test_classifier_leaves_ordinary_sentences(catalog, text):
    assert not settings_followup.is_settings_request(text)


@pytest.mark.parametrize("alias,text", [("work.v2", "switch to work.v2"), ("o3", "switch to o3")])
def test_classifier_keeps_dotted_and_short_catalog_names(monkeypatch, alias, text):
    monkeypatch.setattr(settings_followup, "_catalog_names", lambda: {"opus", alias})
    assert settings_followup.is_settings_request(text)
    assert settings_followup.is_settings_request(text + ".")


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("variant", ["bot", "internal", "command", "caption_only_photo"])
async def test_ineligible_events_are_never_admitted(tmp_path, monkeypatch, entry, variant):
    rig = _make_rig(tmp_path, monkeypatch, "queue")
    if variant == "caption_only_photo":
        event = _photo(rig, "switch to opus", "x1")
    else:
        event = _text(rig, "/fast fast" if variant == "command" else "switch to opus", "x1", user="bob")
        if variant == "bot":
            event.source.is_bot = True
        if variant == "internal":
            event.internal = True
    admitted, ack = settings_followup.admit(rig.runner, event, rig.sk)
    assert (admitted, ack) == (False, None) and _followups(rig) == []


# ── admit() never raises ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("where", ["get_command", "session_state"])
def test_admit_error_before_the_append_is_not_admitted_and_writes_nothing(tmp_path, monkeypatch, where, caplog):
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    event = _text(rig, "switch to opus", "e1", user="bob")
    caplog.set_level("INFO", logger="gateway.settings_followup")
    if where == "get_command":
        event.get_command = MagicMock(side_effect=RuntimeError("boom"))
        assert settings_followup.admit(rig.runner, event, rig.sk) == (False, None)
        assert _followups(rig) == []
    else:
        real = rig.runner._session_state
        rig.runner._session_state = MagicMock(side_effect=RuntimeError("boom"))
        assert settings_followup.admit(rig.runner, event, rig.sk) == (False, None)
        rig.runner._session_state = real
        assert _followups(rig) == []
    assert "admission failed" in caplog.text
    assert getattr(event, settings_followup.ATTR, False) is False


def test_admit_error_after_the_append_keeps_the_event_admitted(tmp_path, monkeypatch, caplog):
    from gateway import inbox_log
    rig = _make_rig(tmp_path, monkeypatch, "steer")
    event = _text(rig, "switch to opus", "e1", user="bob")
    caplog.set_level("INFO", logger="gateway.settings_followup")
    monkeypatch.setattr(inbox_log, "log_disposition", MagicMock(side_effect=RuntimeError("boom")))
    admitted, ack = settings_followup.admit(rig.runner, event, rig.sk)
    assert admitted is True and ack
    assert _followups(rig) == [event]
    assert "inbox_log failed after admitting" in caplog.text
