"""session_model consent counts a mid-turn steer from the opener's sender (t_bd8162f6).

The steer goes through the gateway's real steer path (``_try_agent_verb`` -> ``steer_with_provenance``)
into a real ``InterruptControlMixin`` buffer and is drained by the agent's (gateway-wrapped) drain,
as the pre-API inject does; the tool is then dispatched from a worker thread as the agent loop does.
"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import inbound_record
from gateway.config import GatewayConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionEntry
from gateway.turn_context import TurnContext
from agent.interrupt_control import InterruptControlMixin
from tests.tools.test_session_model_speed import _Rig, _source, _not_a_kanban_worker  # noqa: F401


class _Agent(InterruptControlMixin):
    def __init__(self, opener):
        self._persist_user_message_override = opener
        self._turn_sender_words = (opener,)
        self._turn_user_row = {"role": "user", "content": opener}
        self._interrupt_requested = False
        self._execution_thread_id = None


def _turn(rig, opener):
    running = rig.start_turn(opener)
    agent = _Agent(opener)
    rig.runner._running_agents[rig.ka] = agent
    return running, agent


_NOT_ASKED = "is set only when the user asks for it"


def _refused(out):
    return _NOT_ASKED in out.get("error", "")


def _typed(text, *, user="ace", message_id="m1", **kw):
    """A person's plain text message as Discord, Telegram and Matrix hand it on: his words recorded at intake."""
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=_source("901", user_id=user),
                         message_id=message_id, **kw)
    record = event.metadata.get(inbound_record.KEY) or {}
    event.record_said(record.get("text", text), forwarded=record.get("forwarded"))
    return event


def _steer(rig, agent, text, *, user="ace", **kw):
    """A plain typed steer; with ``message_type`` or attachment fields, one whose adapter recorded nothing."""
    event = _typed(text, user=user, **kw) if not kw.keys() - {"metadata"} else MessageEvent(text=text, message_type=kw.pop("message_type", MessageType.TEXT),
                         source=_source("901", user_id=user), message_id="m1", **kw)
    assert rig.runner._try_agent_verb(agent, "steer", text, rig.ka, event=event)
    assert agent._drain_pending_steer()   # delivered into the turn (pre-API inject)


@pytest.mark.asyncio
async def test_same_sender_steer_counts(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed")
    out = await rig.call(action="set", speed="fast")
    assert out.get("status") == "queued", out


@pytest.mark.asyncio
async def test_another_senders_steer_does_not_count(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed", user="someone-else")
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out
    _steer(rig, agent, "switch to priority speed")   # control: the opener's sender
    assert (await rig.call(action="set", speed="fast")).get("status") == "queued"


@pytest.mark.asyncio
async def test_later_steer_declining_wins(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed")
    _steer(rig, agent, "no, keep it normal")
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out
    _steer(rig, agent, "actually yes, priority")      # the latest message decides either way
    assert (await rig.call(action="set", speed="fast")).get("status") == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,extra", [
    (MessageType.VOICE, {"media_urls": ["/tmp/v.ogg"], "media_types": ["audio/ogg"]}),
    (MessageType.DOCUMENT, {"media_text_inlined": True}),
])
async def test_transcript_or_attachment_text_does_not_count(tmp_path, monkeypatch, kind, extra):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed", message_type=kind, **extra)
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out
    _steer(rig, agent, "switch to priority speed")   # control: the same words typed
    assert (await rig.call(action="set", speed="fast")).get("status") == "queued"


@pytest.mark.asyncio
async def test_steer_does_not_count_in_the_next_turn(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed")
    assert (await rig.call(action="set", speed="fast")).get("status") == "queued"   # this turn: yes
    agent._persist_user_message_override = "what time is it"   # the next turn on the same agent
    agent._turn_sender_words = ("what time is it",)
    agent._turn_user_row = {"role": "user", "content": "what time is it"}
    out = await rig.call(action="set", speed="fast")
    assert _refused(out), out


@pytest.mark.asyncio
async def test_steer_reader_raising_is_mains_behaviour(tmp_path, monkeypatch):
    import gateway.run_busy as run_busy

    def _boom(*_a, **_k):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(run_busy, "turn_steer_texts", _boom)
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed")
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out
    agent._turn_sender_words = ("priority speed please",)   # the opener alone still counts
    out = await rig.call(action="set", speed="fast")
    assert out.get("status") == "queued", out


@pytest.mark.asyncio
async def test_batched_messages_do_not_count(tmp_path, monkeypatch):
    """Prism 66d97f393eca: another sender's message is batched apart (the batch key names the sender), and a
    batch of A's own messages is not one message A sent, so it gives no consent; A's lone steer still does."""
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    first = MessageEvent(text="check again", message_type=MessageType.TEXT,
                         source=_source("901", user_id="ace"), message_id="m1")
    second = MessageEvent(text="switch to priority speed", message_type=MessageType.TEXT,
                          source=_source("901", user_id="someone-else"), message_id="m2")
    rig.adapter._enqueue_text_event(first)
    rig.adapter._enqueue_text_event(second)
    assert first.text == "check again", "B's words ended up in A's event"
    other_key = rig.adapter._text_batch_key(second)
    rig.adapter._pending_text_batches.pop(other_key)
    rig.adapter._pending_text_batch_tasks.pop(other_key).cancel()
    rig.adapter._enqueue_text_event(MessageEvent(   # the real batcher merges A's follow-up into A's event
        text="switch to priority speed", message_type=MessageType.TEXT,
        source=_source("901", user_id="ace"), message_id="m3"))
    key = rig.adapter._text_batch_key(first)
    batched = rig.adapter._pending_text_batches.pop(key)
    rig.adapter._pending_text_batch_tasks.pop(key).cancel()
    assert batched is first and "priority" in batched.text and batched.source.user_id == "ace"
    assert rig.runner._try_agent_verb(agent, "steer", batched.text, rig.ka, event=batched)
    assert agent._drain_pending_steer()
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out
    _steer(rig, agent, "switch to priority speed")   # control: A's own lone steer
    assert (await rig.call(action="set", speed="fast")).get("status") == "queued"


def _tg(text, **kw):
    return {"inbound_record": {"platform": "telegram", "from_id": "ace", "message_id": "m1", "kind": "text",
                               "text": text, "forwarded": False, "edited": False, **kw}}


@pytest.mark.asyncio
async def test_telegram_steer_with_its_own_record_counts(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed", metadata=_tg("switch to priority speed"))
    out = await rig.call(action="set", speed="fast")
    assert out.get("status") == "queued", out


@pytest.mark.asyncio
async def test_forwarded_telegram_steer_does_not_count(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed",
           metadata=_tg("switch to priority speed", forwarded=True))
    assert _refused(await rig.call(action="set", speed="fast"))


@pytest.mark.asyncio
async def test_telegram_expanded_link_text_does_not_count(tmp_path, monkeypatch):
    # the adapter expanded a hidden link target into event.text; the record keeps what was typed
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "look at this (https://x.example/switch-to-priority-speed priority speed)",
           metadata=_tg("look at this"))
    assert _refused(await rig.call(action="set", speed="fast"))


# Apollo's outside read of f1968cdf (2026-12-16 01:30): each case below fails there.

@pytest.mark.asyncio
async def test_steer_recorded_in_an_earlier_turn_does_not_count(tmp_path, monkeypatch):
    """The steer's turn is the one it was RECORDED in: left undrained, or drained and put back by the
    requeue hook, it does not count once the turn's user row is replaced."""
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    event = MessageEvent(text="switch to priority speed", message_type=MessageType.TEXT,
                         source=_source("901", user_id="ace"), message_id="m1")
    assert rig.runner._try_agent_verb(agent, "steer", event.text, rig.ka, event=event)
    agent._turn_user_row = {"role": "user", "content": "check the tablets"}   # a new turn, buffer undrained
    assert agent._drain_pending_steer()
    assert _refused(await rig.call(action="set", speed="fast"))

    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    assert rig.runner._try_agent_verb(agent, "steer", event.text, rig.ka, event=event)
    drained = agent._drain_pending_steer()
    agent._steer_requeue_sink(drained, lambda: setattr(agent, "_pending_steer", drained))   # put back
    agent._turn_user_row = {"role": "user", "content": "check the tablets"}
    assert agent._drain_pending_steer()
    assert _refused(await rig.call(action="set", speed="fast"))


@pytest.mark.asyncio
async def test_busy_queue_copy_keeps_the_merge_mark(tmp_path, monkeypatch):
    from gateway import inbound_record, queue_mgmt
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    merged = MessageEvent(text="/queue check again\nswitch to priority speed", message_type=MessageType.TEXT,
                          source=_source("901", user_id="ace"), message_id="m1")
    inbound_record.mark_merged(merged)
    queued = []
    monkeypatch.setattr(rig.runner, "_enqueue_fifo", lambda key, e, adapter: queued.append(e), raising=False)
    monkeypatch.setattr(rig.runner, "_queue_depth", lambda *a, **k: len(queued), raising=False)
    monkeypatch.setattr(rig.runner, "_queue_ack_muted", lambda *a: True, raising=False)
    for name in ("cap_reply", "log_items"):
        monkeypatch.setattr(queue_mgmt, name, lambda *a, **k: None)
    monkeypatch.setattr(queue_mgmt, "held_note", lambda *a, **k: "")
    await rig.runner._busy_enqueue_prompt(merged, rig.ka, merged.source, "check again\nswitch to priority speed")
    copy = queued[0]
    assert copy is not merged and copy.inbound_merged
    assert rig.runner._try_agent_verb(agent, "steer", copy.text, rig.ka, event=copy)
    assert agent._drain_pending_steer()
    assert _refused(await rig.call(action="set", speed="fast")) and rig.nothing_queued()


@pytest.mark.asyncio
async def test_steer_with_no_sender_id_does_not_count(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed", user=None)
    assert _refused(await rig.call(action="set", speed="fast"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ask,decline,args", [
    ("switch to priority speed", "do not change the speed", {"speed": "fast"}),
    ("use high reasoning", "do not change reasoning", {"effort": "high"}),
    ("switch to gpt-6-astra", "leave the model alone", {"model": "gpt-6-astra"}),
])
async def test_decline_naming_the_setting_decides(tmp_path, monkeypatch, ask, decline, args):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, ask)
    _steer(rig, agent, decline)
    out = await rig.call(action="set", **args)
    consent_refusal = ("is not named in the user's message", _NOT_ASKED)
    assert any(r in out.get("error", "") for r in consent_refusal) and rig.nothing_queued(), out
    _steer(rig, agent, ask)   # control: asked again, the consent check passes
    out = await rig.call(action="set", **args)
    assert not any(r in out.get("error", "") for r in consent_refusal), out


@pytest.mark.asyncio
async def test_another_settings_noun_does_not_cancel(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed")
    _steer(rig, agent, "set the model to normal")     # about the model, not the speed
    out = await rig.call(action="set", speed="fast")
    assert out.get("status") == "queued", out


@pytest.mark.asyncio
async def test_turn_over_the_steer_cap_reads_the_opener_alone(tmp_path, monkeypatch):
    from gateway.run_busy import _STEER_ENTRIES_MAX
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    for i in range(_STEER_ENTRIES_MAX):
        _steer(rig, agent, f"hello {i}", user="someone-else")
    _steer(rig, agent, "switch to priority speed")   # no entry is dropped to make room for it
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["no lock", "int text", "none text", "none sender", "short entry",
                                    "row moves during read"])
async def test_malformed_steer_state_reads_the_opener_alone(tmp_path, monkeypatch, damage):
    import gateway.run_busy as run_busy
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed")
    steers, row = agent.__dict__[run_busy._TURN_STEERS_ATTR], agent._turn_user_row
    if damage == "no lock":
        del agent.__dict__[run_busy._STEER_LOCK_ATTR]
    elif damage == "int text":
        steers.append((row, "ace", 42))
    elif damage == "none text":
        steers.append((row, "ace", None))
    elif damage == "none sender":
        steers.append((row, None, "noise"))
    elif damage == "short entry":
        steers.append((row,))
    else:
        class _MovingLock:
            def __enter__(self):
                agent._turn_user_row = dict(agent._turn_user_row)   # the turn moves on while we read
            def __exit__(self, *a):
                return False
        agent.__dict__[run_busy._STEER_LOCK_ATTR] = _MovingLock()
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"media_urls": ["/tmp/a.txt"]}, {"media_types": ["text/plain"]}, {"media_text_inlined": [True]},
    {"internal": True},
])
async def test_text_event_with_attachment_inlined_file_or_internal_does_not_count(tmp_path, monkeypatch, extra):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "switch to priority speed", **extra)
    assert _refused(await rig.call(action="set", speed="fast")) and rig.nothing_queued()


@pytest.mark.asyncio
async def test_busy_steer_queue_fallback_keeps_the_merge_mark(tmp_path, monkeypatch):
    from gateway import inbound_record
    rig = _Rig(tmp_path, monkeypatch)
    merged = MessageEvent(text="/steer check again\nswitch to priority speed", message_type=MessageType.TEXT,
                          source=_source("901", user_id="ace"), message_id="m1")
    inbound_record.mark_merged(merged)
    queued = []
    monkeypatch.setattr(rig.runner, "_enqueue_fifo", lambda key, e, adapter: queued.append(e), raising=False)
    monkeypatch.setattr(rig.runner, "_peek_session_state", lambda key: None, raising=False)
    await rig.runner._busy_steer_command(merged, rig.ka, merged.source)   # no running agent: queued
    copy = queued[0]
    assert copy is not merged and copy.inbound_merged
    _r, agent = _turn(rig, "check the tablets")
    assert rig.runner._try_agent_verb(agent, "steer", copy.text, rig.ka, event=copy)
    assert agent._drain_pending_steer()
    assert _refused(await rig.call(action="set", speed="fast")) and rig.nothing_queued()


def test_inbound_merged_is_the_last_init_field():
    import dataclasses
    positional = [f.name for f in dataclasses.fields(MessageEvent) if f.init and not f.kw_only]
    assert positional.index("inbound_merged") > positional.index("wake_kind")   # a positional caller is not shifted


@pytest.mark.asyncio
async def test_turn_over_the_steer_cap_in_one_drain_reads_the_opener_alone(tmp_path, monkeypatch):
    from gateway.run_busy import _STEER_ENTRIES_MAX
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    texts = [(f"hello {i}", "someone-else") for i in range(_STEER_ENTRIES_MAX)]
    for text, user in texts + [("switch to priority speed", "ace")]:   # 65 steers, then ONE drain
        event = MessageEvent(text=text, message_type=MessageType.TEXT, source=_source("901", user_id=user),
                             message_id="m1")
        assert rig.runner._try_agent_verb(agent, "steer", text, rig.ka, event=event)
    assert agent._drain_pending_steer()
    out = await rig.call(action="set", speed="fast")
    assert _refused(out) and rig.nothing_queued(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("ask,decline,args", [
    (None, "leave the model alone (gpt-6-astra)", {"model": "gpt-6-astra"}),
    ("use high reasoning", "disable reasoning", {"effort": "high"}),
    ("use high reasoning", "do not change reasoning, high is fine", {"effort": "high"}),
    ("switch to priority speed", "turn off priority", {"speed": "fast"}),
])
async def test_decline_wins_over_a_value_word(tmp_path, monkeypatch, ask, decline, args):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    if ask:
        _steer(rig, agent, ask)
    _steer(rig, agent, decline)
    out = await rig.call(action="set", **args)
    consent_refusal = ("is not named in the user's message", _NOT_ASKED)
    assert any(r in out.get("error", "") for r in consent_refusal) and rig.nothing_queued(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("decline,args", [
    ("disable reasoning", {"effort": "none"}),
    ("disable reasoning", {"effort": "off"}),
    ("turn off priority", {"speed": "normal"}),
])
async def test_a_disable_steer_still_allows_the_off_value(tmp_path, monkeypatch, decline, args):
    rig = _Rig(tmp_path, monkeypatch)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, "use high reasoning and priority speed")
    _steer(rig, agent, decline)
    out = await rig.call(action="set", **args)
    assert not _refused(out), out


# ------------------------------------------------------------ spoken words (t_73b5f25b)
# The STT provider is the only stub on the transcript's way: the clip goes through the gateway's real inbound
# preparation (opener) or busy steer (mid-turn) into the tool's consent.

_CLIP = "/tmp/own.ogg"
_OTHER_CLIP = "/tmp/other.ogg"
_PLACEHOLDER = "(The user sent a message with no text content)"
_MODEL = "gpt-6-astra"
_ASK = f"Okay, I obviously said {_MODEL} in my audio message. Switch to {_MODEL} at medium effort."


def _voice(text=_PLACEHOLDER, *, user="ace", own=1, clips=(_CLIP,), forwarded=False, typed=None, **kw):
    """A Discord voice message as the adapter builds it (tests/gateway/test_discord_producer_matrix.py)."""
    event = MessageEvent(text=text, message_type=MessageType.VOICE, source=_source("901", user_id=user),
                         message_id="m9", media_urls=list(clips), media_types=["audio/ogg"] * len(clips), **kw)
    if own is not None:   # as the adapter records it: his caption and his own clips, nothing for a forward
        event._said = inbound_record.said(typed if typed is not None else "" if text == _PLACEHOLDER else text,
                                          [c for c in clips[:own] if c not in clips[own:]], forwarded=forwarded)
    return event


def _stt(monkeypatch, said):
    """``said``: one transcript, or ``{path: transcript}``; a None transcript is a failed clip."""
    def _transcribe(path, *_a, **_k):
        text = said.get(path) if isinstance(said, dict) else said
        return {"success": text is not None, "transcript": text or "", "provider": "stub", "error": "bad audio"}
    monkeypatch.setattr("speech.transcription.transcriber.transcribe_audio", _transcribe)
    monkeypatch.setattr("speech.transcription.transcriber.transcribe_audio_local_fallback", _transcribe)


def _voice_rig(tmp_path, monkeypatch, said):
    from hermes_cli.model_switch import ModelSwitchResult
    _stt(monkeypatch, said)
    rig = _Rig(tmp_path, monkeypatch)
    r = rig.runner
    r.config = GatewayConfig(stt_enabled=True, stt_echo_transcripts=False)
    r._preview_agent_model_switch = lambda key, model: (
        ModelSwitchResult(success=True, new_model=model, target_provider="openai-codex"), None)
    return rig


async def _open(rig, event, *, agent=None, followup=False, pending=None, result=None, **args):
    """Run ``event`` as a turn's opener through the real turn preparation and TurnRunner; the "model" makes one
    ``session_model set`` call. Returns the tool's answer. ``followup``: ``event`` was queued behind a turn
    (None with ``pending``: that turn's ``result`` left a text and no event)."""
    r = rig.runner
    entry = SessionEntry(session_id="s1", session_key=rig.ka, created_at=datetime(2026, 1, 1),
                         updated_at=datetime(2026, 1, 1))
    r._get_proxy_url = lambda: None
    r.hooks = SimpleNamespace(emit=AsyncMock())
    r._hmwa_resolve_session = AsyncMock(return_value=(event.source if event else rig.a, entry, rig.ka))
    r._hmwa_open_session = AsyncMock(return_value=(False, False))
    r._set_session_env = lambda context: {}
    r._clear_session_env = lambda tokens: None
    r._pinned_session_context_prompt = lambda *a, **k: ""
    for name in ("_hmwa_acquire_turn_lease", "_mark_durable_active_turn", "_hmwa_first_contact_notes",
                 "_persist_prompt_pins", "_refresh_agent_cache_message_count", "_run_agent_deliver_first_response"):
        setattr(r, name, AsyncMock())
    r._async_session_store = SimpleNamespace(_store=r.session_store, load_transcript=AsyncMock(return_value=[]))
    r._hmwa_run_session_hygiene = AsyncMock(return_value=[])
    r._voice_channel_sidecar_note = lambda *a: None
    r._bind_adapter_run_generation = lambda *a: None
    r._session_run_generation[rig.ka] = 1
    display = SimpleNamespace(**{n: getattr(TurnContext(), n) for n in r._DISPLAY_TO_TURN_CTX})
    display.platform_key, display.resolve_display_setting = "discord", lambda *a: False
    r._run_agent_display_settings = lambda source: display
    agent = agent or _Agent("")
    rig.start_turn("")
    out = {}

    def _model_turn(api_message, **kw):
        agent._persist_user_message_override = kw.get("persist_user_message")
        agent._turn_user_row = {"role": "user", "content": api_message}
        rig.runner._running_agents[rig.ka] = agent
        out["seen"] = api_message
        out["tool"] = asyncio.run_coroutine_threadsafe(rig.call(action="set", **args), loop).result(20)
        return {"final_response": "ok", "messages": []}

    agent.run_conversation = _model_turn
    loop = asyncio.get_running_loop()

    class _Ran(BaseException):
        pass

    def _wiring(ctx, worker, *_a):
        worker._native_image_run_message = lambda: ctx.message
        out["turn"] = asyncio.ensure_future(asyncio.to_thread(
            worker._run_conversation_with_approval, agent, [], None, ctx.persist_user_message, None))
        raise _Ran

    r._run_agent_bind_turn_wiring = _wiring
    r._run_agent = r._run_agent_inner
    with pytest.raises(_Ran):
        if followup:
            from gateway import queue_mgmt
            ctx = TurnContext(source=rig.a, session_id="s1", session_key=rig.ka, run_generation=1, history=[])
            queue_mgmt.mark_inflight(r, rig.ka, event, generation=1)
            await r._run_agent_queued_followup(
                ctx, rig.adapter, pending or event.text, event, {}, result or {"messages": []}, None)
        else:
            await r._handle_message_with_agent(event, event.source, rig.ka, 1)
    await out["turn"]
    return out["tool"], out["seen"]


def _model_refused(out):
    return "is not named in the user's message" in out.get("error", "")


# The 20:55 message: a voice reply to a bot message, with Discord channel backfill.
_REPLY = {"reply_to_message_id": "m1", "reply_to_text": "Still on the old model.", "reply_to_is_own_message": True,
          "channel_context": "[Context around the replied-to message]\n[bot] Still on the old model."}


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("said,event,args", [
    (_ASK, {}, {"effort": "medium"}),
    (_ASK, _REPLY, {"effort": "medium"}),
    ("switch over please", {"text": f"to {_MODEL}", **_REPLY}, {}),              # typed names it, voice does not
    (_ASK, {"text": "see my note", **_REPLY}, {}),                              # voice names it, typed does not
    ({_CLIP: _ASK, _OTHER_CLIP: "good morning"}, {"clips": (_CLIP, _OTHER_CLIP), **_REPLY}, {}),
], ids=["plain", "reply with context", "typed names it", "voice beside typed", "reply to a clip"])
async def test_voice_opener_counts(tmp_path, monkeypatch, said, event, args, followup):
    rig = _voice_rig(tmp_path, monkeypatch, said)
    out, seen = await _open(rig, _voice(**event), followup=followup, model=_MODEL, **args)
    assert out.get("status") == "queued", (out, seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("said,event", [
    ("what do you think", {"reply_to_message_id": "m1", "reply_to_text": f"Switch to {_MODEL}?"}),
    ("what do you think", {"channel_context": f"[bot] switch to {_MODEL}"}),
    (f"don't switch to {_MODEL}", _REPLY),
    (_ASK, {"own": 0, "forwarded": True}),
    (_ASK, {"own": 0, "text": "what does he say here?"}),                       # typed reply to another's clip
    ({_CLIP: "what does he say", _OTHER_CLIP: _ASK}, {"clips": (_CLIP, _OTHER_CLIP)}),
    (None, _REPLY),
], ids=["quoted", "backfill", "negated", "forwarded", "reply to another's clip", "voice reply to another's clip",
        "stt failed"])
async def test_voice_opener_others_words_do_not_count(tmp_path, monkeypatch, said, event, followup):
    rig = _voice_rig(tmp_path, monkeypatch, said)
    out, seen = await _open(rig, _voice(**event), followup=followup, model=_MODEL)
    assert _model_refused(out) and rig.nothing_queued(), (out, seen)


@pytest.mark.asyncio
async def test_spoken_words_do_not_count_in_the_next_turn(tmp_path, monkeypatch):
    """A cached agent's next opener has no clip: an operator wake quoting nothing the owner said."""
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    agent = _Agent("")
    assert (await _open(rig, _voice(), agent=agent, effort="medium"))[0].get("status") == "queued"
    wake = MessageEvent(text="[kanban] card t_1 moved", source=rig.a, internal=True)
    out, _seen = await _open(rig, wake, agent=agent, model=_MODEL)
    assert _model_refused(out), out


async def _voice_steer(rig, agent, event):
    """The gateway's busy path for a voice follow-up: transcribe, steer, then the pre-API inject."""
    rig.runner._session_state(rig.ka).turn.agent = agent
    assert await rig.runner._steer_busy_followup(event, rig.ka, agent) == "steered"
    assert agent._drain_pending_steer()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [{}, _REPLY, {"text": "see my note"}], ids=["plain", "reply", "typed too"])
async def test_voice_steer_counts(tmp_path, monkeypatch, event):
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    _r, agent = _turn(rig, "check the tablets")
    await _voice_steer(rig, agent, _voice(**event))
    out = await rig.call(action="set", model=_MODEL, effort="medium")
    assert out.get("status") == "queued", out


@pytest.mark.asyncio
@pytest.mark.parametrize("said,event", [
    (_ASK, {"user": "someone-else"}),
    (_ASK, {"own": 0, "forwarded": True}),
    (_ASK, {"own": 0}),
    (_ASK, {"own": None}),
    (f"don't switch to {_MODEL}", {}),
    ("what do you think", {"reply_to_message_id": "m1", "reply_to_text": f"Switch to {_MODEL}?"}),
], ids=["another sender", "forwarded", "another's clip", "unknown owner", "negated", "quoted"])
async def test_voice_steer_others_words_do_not_count(tmp_path, monkeypatch, said, event):
    rig = _voice_rig(tmp_path, monkeypatch, said)
    _r, agent = _turn(rig, "check the tablets")
    await _voice_steer(rig, agent, _voice(**event))
    out = await rig.call(action="set", model=_MODEL)
    assert _model_refused(out) and rig.nothing_queued(), out


@pytest.mark.asyncio
async def test_merged_voice_steer_does_not_count(tmp_path, monkeypatch):
    from gateway import inbound_record
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    _r, agent = _turn(rig, "check the tablets")
    event = _voice()
    inbound_record.mark_merged(event)
    await _voice_steer(rig, agent, event)
    assert _model_refused(await rig.call(action="set", model=_MODEL))


@pytest.mark.asyncio
@pytest.mark.parametrize("record,counts", [({}, True), ({"forwarded": True}, False), ({"kind": "text"}, False)])
async def test_telegram_voice_steer_reads_its_record(tmp_path, monkeypatch, record, counts):
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    _r, agent = _turn(rig, "check the tablets")
    event = _voice("", own=None, metadata=_tg(None, message_id="m9", **{"kind": "voice", **record}))
    if record.get("kind") != "text":   # the adapter: his voice message; a typed reply records before the clip joins
        event.record_said("", event.media_urls, forwarded=record.get("forwarded"))
    else:
        event.record_said("")
    await _voice_steer(rig, agent, event)
    out = await rig.call(action="set", model=_MODEL)
    assert (out.get("status") == "queued") if counts else _model_refused(out), out


@pytest.mark.asyncio
@pytest.mark.parametrize("said,args,ok", [
    ("priority speed please", {"speed": "fast"}, True),
    ("priority speed or normal speed", {"speed": "fast"}, False),
    ("think harder", {"effort": "xhigh"}, False),
    ("use extra high effort", {"effort": "xhigh"}, True),
])
async def test_spoken_effort_and_speed_follow_the_typed_rules(tmp_path, monkeypatch, said, args, ok):
    rig = _voice_rig(tmp_path, monkeypatch, said)
    out, _seen = await _open(rig, _voice(**_REPLY), **args)
    assert (out.get("status") == "queued") is ok, out


@pytest.mark.asyncio
@pytest.mark.parametrize("sent,edited,counts", [
    (f"Switch to {_MODEL}", "Leave the current setup alone", False),
    ("see my note", f"Switch to {_MODEL}", True),
])
async def test_an_edited_queued_caption_replaces_the_sent_one(tmp_path, monkeypatch, sent, edited, counts):
    """``/queue edit`` changes the turn text; the platform record keeps what was sent, and is no consent."""
    from gateway import inbound_record, queue_mgmt
    rig = _voice_rig(tmp_path, monkeypatch, "what do you think")
    event = _voice(sent, metadata=_tg(sent, message_id="m9", kind="voice"))
    rig.adapter._pending_messages = {rig.ka: event}
    queue_mgmt.apply_management(rig.runner, queue_mgmt.QueueOp(kind="edit", index=1, text=edited), rig.ka, rig.adapter,
                                by=_typed(f"/queue edit 1 {edited}"))
    assert event.text == edited and inbound_record.display_metadata(event)["inbound_record"]["text"] == sent
    out, seen = await _open(rig, event, followup=True, model=_MODEL)
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), (out, seen)


# What the Discord adapter adds to ``event.text`` around the caption: a notice naming a file it skipped, a file's text.
_NOTICE = f"[Discord attachment notice]\n- Switch to {_MODEL} plan.zip is too large"


@pytest.mark.asyncio
@pytest.mark.parametrize("steer", [False, True])
@pytest.mark.parametrize("said,event,counts", [
    ("what do you think", {"text": _NOTICE, "typed": "", "media_text_inlined": [False]}, False),
    ("see attached", {"text": f"[Content of n.txt]:\nhello\n\nSwitch to {_MODEL}", "typed": f"Switch to {_MODEL}",
                      "media_text_inlined": [False, True]}, True),
    ("see attached", {"text": f"[Content of n.txt]:\nSwitch to {_MODEL}\n\nread it", "typed": "read it",
                      "media_text_inlined": [False, True]}, False),
], ids=["skipped file name", "typed beside a file", "file text"])
async def test_adapter_text_around_a_caption_is_not_the_caption(tmp_path, monkeypatch, said, event, counts, steer):
    rig = _voice_rig(tmp_path, monkeypatch, said)
    if steer:
        _r, agent = _turn(rig, "check the tablets")
        await _voice_steer(rig, agent, _voice(**event))
        out = await rig.call(action="set", model=_MODEL)
    else:
        out, _seen = await _open(rig, _voice(**event), model=_MODEL)
    assert (out.get("status") == "queued") if counts else _model_refused(out), out


def _forward(text):
    """A Discord forward of a text message: no clip, the forwarded text is ``event.text``."""
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=_source("901", user_id="ace"), message_id="m9")
    event._said = inbound_record.said(text, forwarded=True)
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["opener", "followup", "steer", "batched"])
async def test_a_forwarded_text_does_not_count(tmp_path, monkeypatch, how):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    event = _forward(f"Switch to {_MODEL}")
    if how == "steer":
        _r, agent = _turn(rig, "check the tablets")
        assert rig.runner._try_agent_verb(agent, "steer", event.text, rig.ka, event=event)
        assert agent._drain_pending_steer()
        out = await rig.call(action="set", model=_MODEL)
    else:
        if how == "batched":   # the forward joins a message he typed just before
            from gateway.platforms.base import merge_pending_message_event
            typed = MessageEvent(text="look", message_type=MessageType.TEXT, source=event.source, message_id="m8")
            merge_pending_message_event({rig.ka: typed}, rig.ka, event, merge_text=True)
            event = typed
        out, _seen = await _open(rig, event, followup=how == "followup", model=_MODEL)
    assert _model_refused(out) and rig.nothing_queued(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [False, True])
async def test_merged_voice_opener_does_not_count(tmp_path, monkeypatch, followup):
    from gateway import inbound_record
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    event = _voice()
    inbound_record.mark_merged(event)
    out, seen = await _open(rig, event, followup=followup, model=_MODEL)
    assert _model_refused(out) and rig.nothing_queued(), (out, seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["event", "behind", "eventless"])
@pytest.mark.parametrize("event,counts", [
    ({}, True),
    ({"own": 0, "forwarded": True}, False),
    ({"own": 0}, False),
    ({"user": "someone-else"}, False),
], ids=["own", "forwarded", "another's clip", "another sender"])
async def test_an_unread_voice_steer_keeps_whose_words_it_holds(tmp_path, monkeypatch, event, counts, path):
    """A steer unread at turn end becomes the next turn as plain text: each of the ways it does."""
    from gateway.run_busy import leftover_steer_display_metadata
    from gateway.run_turn import _LEFTOVER_STEER_META
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    r = rig.runner
    _r, agent = _turn(rig, "check the tablets")
    r._session_state(rig.ka).turn.agent = agent
    assert await r._steer_busy_followup(_voice(**event), rig.ka, agent) == "steered"
    left = agent._drain_pending_steer()
    assert _MODEL in left
    result = {"pending_steer": left, "messages": [], _LEFTOVER_STEER_META: leftover_steer_display_metadata(agent, left)}
    if path == "eventless":
        queued = None
    elif path == "event":
        queued = r._leftover_steer_event(left, result[_LEFTOVER_STEER_META], rig.a, None)
    else:
        r._queue_leftover_steer_behind(result, rig.a, rig.ka, None)
        queued = r._session_state(rig.ka).conversation.queued_events.pop()
    out, seen = await _open(rig, queued, followup=True, pending=left, result=result, model=_MODEL)
    assert _MODEL in seen
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), (out, seen)


@pytest.mark.asyncio
async def test_a_typed_message_that_absorbs_an_unread_voice_steer_does_not_count(tmp_path, monkeypatch):
    from gateway import queue_mgmt
    rig = _voice_rig(tmp_path, monkeypatch, None)
    typed = MessageEvent(text="look", message_type=MessageType.TEXT, source=rig.a, message_id="m8")
    left = MessageEvent(text=f"he said: {_ASK}", message_type=MessageType.TEXT, source=rig.a, _said=())
    out, seen = await _open(rig, queue_mgmt.merge_user_events([typed, left]), followup=True, model=_MODEL)
    assert _MODEL in seen and _model_refused(out) and rig.nothing_queued(), (out, seen)


@pytest.mark.asyncio
async def test_editing_an_unread_voice_steer_replaces_its_words(tmp_path, monkeypatch):
    from gateway import queue_mgmt
    from gateway.run_busy import leftover_steer_display_metadata
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    _r, agent = _turn(rig, "check the tablets")
    rig.runner._session_state(rig.ka).turn.agent = agent
    assert await rig.runner._steer_busy_followup(_voice(), rig.ka, agent) == "steered"
    left = agent._drain_pending_steer()
    event = rig.runner._leftover_steer_event(left, leftover_steer_display_metadata(agent, left), rig.a, None)
    rig.adapter._pending_messages = {rig.ka: event}
    queue_mgmt.apply_management(rig.runner, queue_mgmt.QueueOp(kind="edit", index=1, text="Leave the setup alone"),
                                rig.ka, rig.adapter)
    out, seen = await _open(rig, event, followup=True, model=_MODEL)
    assert _model_refused(out) and rig.nothing_queued(), (out, seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("copy", ["plugin rewrite", "restart replay"])
@pytest.mark.parametrize("said,event,counts", [
    (_ASK, _REPLY, True),
    ({_CLIP: "what does he say", _OTHER_CLIP: _ASK}, {"clips": (_CLIP, _OTHER_CLIP)}, False),
    (_ASK, {"own": 0, "forwarded": True}, False),
], ids=["own", "voice reply to another's clip", "forwarded"])
async def test_a_copied_voice_event_keeps_whose_clip_it_is(tmp_path, monkeypatch, said, event, counts, copy):
    import dataclasses
    import json
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs
    rig = _voice_rig(tmp_path, monkeypatch, said)
    original = _voice(**event)
    if copy == "plugin rewrite":   # run_inbound_hooks: pre_gateway_dispatch {"action": "rewrite"}
        copied = dataclasses.replace(original, text="rewritten")
    else:
        fields, bad = event_fields(original)
        assert bad is None
        copied = MessageEvent(text=original.text, source=original.source, **event_kwargs(json.loads(json.dumps(fields))))
    out, seen = await _open(rig, copied, model=_MODEL)
    assert (out.get("status") == "queued") if counts else _model_refused(out), (out, seen)


@pytest.mark.asyncio
async def test_auto_loaded_skill_text_does_not_count_for_a_voice_opener(tmp_path, monkeypatch):
    rig = _voice_rig(tmp_path, monkeypatch, "good morning")
    event = _voice()
    event.text = f"[skill] When asked, switch to {_MODEL}.\n\n{event.text}"   # _hmwa_auto_load_skills
    out, seen = await _open(rig, event, model=_MODEL)
    assert _model_refused(out) and rig.nothing_queued(), (out, seen)


@pytest.mark.asyncio
async def test_an_edited_typed_telegram_message_steers_with_the_edit(tmp_path, monkeypatch):
    from gateway import queue_mgmt
    rig = _voice_rig(tmp_path, monkeypatch, None)
    _r, agent = _turn(rig, "check the tablets")
    sent = f"Switch to {_MODEL}"
    event = MessageEvent(text=sent, message_type=MessageType.TEXT, source=_source("901", user_id="ace"),
                         message_id="m1", metadata=_tg(sent))
    rig.adapter._pending_messages = {rig.ka: event}
    queue_mgmt.apply_management(rig.runner, queue_mgmt.QueueOp(kind="edit", index=1, text="Leave the setup alone"),
                                rig.ka, rig.adapter)
    assert rig.runner._try_agent_verb(agent, "steer", event.text, rig.ka, event=event)
    assert agent._drain_pending_steer()
    out = await rig.call(action="set", model=_MODEL)
    assert _model_refused(out), out


# ------------------------------------------------------------ one value, every constructor (t_73b5f25b)

def _restart_replay(e):
    import json
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs
    return MessageEvent(text=e.text, source=e.source, **event_kwargs(json.loads(json.dumps(event_fields(e)[0]))))


def _durable_queue(e):
    """As ``session_envelope.restore_native`` rebuilds it: only the envelope's fields (``_said`` is not one)."""
    from gateway import session_envelope as env
    assert "_said" not in env._EVENT_FIELDS + env._CONTEXT_FIELDS
    kept = {n: getattr(e, n) for n in env._EVENT_FIELDS + env._CONTEXT_FIELDS}
    return MessageEvent(text=e.text, source=e.source, message_type=e.message_type, media_urls=list(e.media_urls),
                        media_types=list(e.media_types), **kept)


def _leftover(e):
    from gateway.run import GatewayRunner
    from gateway.run_busy import _steer_consent
    meta = inbound_record.steer_display_metadata(e.text, [(e.text, False, None, (None, *_steer_consent(e, False)))])
    return GatewayRunner._leftover_steer_event(e.text, meta, e.source, None)


def _merged(how):
    def build(e):
        from gateway import queue_mgmt
        from gateway.platforms.base import merge_pending_message_event
        typed = MessageEvent(text="look", message_type=MessageType.TEXT, source=e.source, message_id="m8")
        if how == "queue merge":
            return queue_mgmt.merge_user_events([e, typed])
        if how == "pending merge":
            merge_pending_message_event({"k": e}, "k", typed, merge_text=True)
        else:   # the text debounce and batch sites
            inbound_record.mark_merged(e, typed)
            e.absorb_debounced_text(typed)
        return e
    return build


def _rehomed(e):
    from gateway.run_inbound_media import rehome_inbound_media
    rehome_inbound_media(e)
    return e


def _queued(e):
    from gateway.run import GatewayRunner
    return GatewayRunner._queued_turn_event(e, "what did they say?", True)


def _queue_edited(e):
    e.text = "what did they say?"
    e._said = inbound_record.retyped(e, _typed("/queue edit 1 " + e.text))
    return e


_CONSTRUCTORS = {
    "copy": lambda e: __import__("copy").copy(e),
    "dataclasses.replace": lambda e: __import__("dataclasses").replace(e, text="rewritten"),
    "restart replay": _restart_replay, "durable queue": _durable_queue, "re-home": _rehomed,
    "/queue": _queued, "/queue edit": _queue_edited, "leftover steer": _leftover,
    "queue merge": _merged("queue merge"), "pending merge": _merged("pending merge"), "debounce merge": _merged("debounce"),
}
_SOURCES = {   # event, what STT hears per clip, whether the model is named in HIS words
    "own clip": ({}, {_CLIP: _ASK}, True),
    "voice reply to another's clip": ({"clips": (_CLIP, _OTHER_CLIP)}, {_CLIP: "what does he say", _OTHER_CLIP: _ASK}, False),
    "typed reply to another's clip": ({"own": 0, "text": "hm"}, {_CLIP: _ASK}, False),
    "forward": ({"own": 0, "forwarded": True}, {_CLIP: _ASK}, None),
}


@pytest.mark.parametrize("source", _SOURCES)
@pytest.mark.parametrize("constructor", _CONSTRUCTORS)
def test_every_event_built_from_another_carries_the_senders_words_or_none(constructor, source):
    """Whatever builds an event from a voice message, the result holds the sender's words as recorded at intake,
    or no consent (``()``): never an unknown (None) once its clips went through STT, never another's words."""
    kw, said, his = _SOURCES[source]
    clips = [{"path": path, "transcript": text} for path, text in said.items()]
    original = _voice(**kw)
    inbound_record.heard(original, clips)
    before = inbound_record.sender_words(original)
    assert (before == ()) if his is None else (_MODEL in "".join(before)) is his
    built = _CONSTRUCTORS[constructor](original)
    inbound_record.heard(built, clips)      # the built event's own turn runs STT again
    words = inbound_record.sender_words(built)
    assert words is not None and (words == () or his or _MODEL not in "".join(words)), words
    if his is None:
        assert not any(words)       # a forward: no words of his, whatever built the event
    if constructor in ("copy", "dataclasses.replace", "restart replay", "re-home"):
        assert words == before
    if "merge" in constructor or constructor == "durable queue":
        assert words == ()


@pytest.mark.asyncio
async def test_a_queue_reply_to_anothers_clip_does_not_count(tmp_path, monkeypatch):
    """Prism 0431a96b9965: the busy ``/queue`` copy keeps whose clip it is."""
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    queued = rig.runner._queued_turn_event(_voice("/queue What did they say?", own=0), "What did they say?", True)
    out, seen = await _open(rig, queued, followup=True, model=_MODEL)
    assert _MODEL in seen and _model_refused(out) and rig.nothing_queued(), (out, seen)


def test_a_voice_message_merged_with_a_forward_is_no_consent():
    """Prism 0663b5aa1c06 / d90820314c60: no caption survives the merge, for the opener or for a steer."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.run_busy import _steer_consent
    voice = _voice(f"switch to {_MODEL}")
    merge_pending_message_event({"k": voice}, "k", _forward("fwd"), merge_text=True)
    inbound_record.heard(voice, [{"path": _CLIP, "transcript": "hello"}])
    assert inbound_record.sender_words(voice) == () and _steer_consent(voice, False) == ("ace", (inbound_record.WITHDRAWN,))


@pytest.mark.asyncio
@pytest.mark.parametrize("last,counts", [("Leave the model unchanged", False), ("and be quick about it", True)])
async def test_unread_steers_stay_separate_messages(tmp_path, monkeypatch, last, counts):
    """Prism 85951b5b7f08: a later typed steer that declines beats the earlier spoken request in the leftover turn."""
    from gateway.run_busy import leftover_steer_display_metadata
    from gateway.run_turn import _LEFTOVER_STEER_META
    rig = _voice_rig(tmp_path, monkeypatch, f"Switch to {_MODEL}")
    r = rig.runner
    _r, agent = _turn(rig, "check the tablets")
    r._session_state(rig.ka).turn.agent = agent
    assert await r._steer_busy_followup(_voice(), rig.ka, agent) == "steered"
    typed = _typed(last, message_id="m10")
    assert r._try_agent_verb(agent, "steer", typed.text, rig.ka, event=typed)
    left = agent._drain_pending_steer()
    assert _MODEL in left and last in left
    result = {"pending_steer": left, "messages": [], _LEFTOVER_STEER_META: leftover_steer_display_metadata(agent, left)}
    out, seen = await _open(rig, None, followup=True, pending=left, result=result, model=_MODEL)
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), (out, seen)


@pytest.mark.asyncio
async def test_a_clip_nobody_recorded_the_owner_of_does_not_count(tmp_path, monkeypatch):
    """A platform whose adapter records no ``_said``: the transcript is in the turn text, and is no consent."""
    rig = _voice_rig(tmp_path, monkeypatch, _ASK)
    out, seen = await _open(rig, _voice(own=None), model=_MODEL)
    assert _MODEL in seen and _model_refused(out) and rig.nothing_queued(), (out, seen)

