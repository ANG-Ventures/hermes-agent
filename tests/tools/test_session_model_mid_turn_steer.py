"""session_model consent counts a mid-turn steer from the opener's sender (t_bd8162f6).

The steer goes through the gateway's real steer path (``_try_agent_verb`` -> ``steer_with_provenance``)
into a real ``InterruptControlMixin`` buffer and is drained by the agent's (gateway-wrapped) drain,
as the pre-API inject does; the tool is then dispatched from a worker thread as the agent loop does.
"""

import asyncio

import pytest

from gateway.platforms.event import MessageEvent, MessageType
from agent.interrupt_control import InterruptControlMixin
from tests.tools.test_session_model_speed import _Rig, _source, _not_a_kanban_worker  # noqa: F401


class _Agent(InterruptControlMixin):
    def __init__(self, opener):
        self._persist_user_message_override = opener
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


def _steer(rig, agent, text, *, user="ace", **kw):
    event = MessageEvent(text=text, message_type=kw.pop("message_type", MessageType.TEXT),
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
    agent._persist_user_message_override = "priority speed please"   # the opener alone still counts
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
