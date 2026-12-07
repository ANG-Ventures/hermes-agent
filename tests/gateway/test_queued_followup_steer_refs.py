"""Queued follow-ups steered into a live turn BY REFERENCE (t_e74ebaf9, design cut on #709).

One rule: a queued item stays in the queue, unchanged, until the model has actually been given its
text. At go-live the agent gets a reference; when it injects steers into the model input it commits
the reference, which takes that exact item off the queue only if it is unchanged and still has
nobody ahead of it. A reference not committed when the turn ends, for any reason, leaves the item
where it was.

Cases 1-9 are the independent read's probe (read-hermes-agent-709.md @ 87d36560), rewritten for the
reference model: in-process fakes, the real GatewayRunner busy path, the real _run_agent_track_agent,
real queue_mgmt and the real InterruptControlMixin steer buffer. The rest kill the mutants that
survived the read and change the queue while an item is being prepared.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from agent.agent_runtime_helpers import apply_pending_steer_to_tool_results, commit_steer_refs_at_injection
from agent.interrupt_control import InterruptControlMixin
from gateway import queue_mgmt
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL
from gateway.session import SessionSource
from gateway.turn_context import TurnContext
from hermes_cli.queue_verbs import parse_queue_payload

SK = "agent:main:discord:dm:chat-1"


class _Adapter:
    def __init__(self):
        self._pending_messages: dict = {}


class _Agent(InterruptControlMixin):
    """__init__-less stub on the REAL steer buffer and steer references. ``steers`` = the texts
    that reached the buffer; ``inject()`` is an injection site with a current-turn tool result."""

    def __init__(self, accept: bool = True):
        self._pending_steer = None
        self._steer_closed = not accept
        self._execution_thread_id = None
        self._interrupt_requested = False
        self._pending_redirect = None
        self.interrupts: list = []
        self.steers: list[str] = []

    def steer(self, text: str) -> bool:
        accepted = InterruptControlMixin.steer(self, text)
        if accepted:
            self.steers.append(text)
        return accepted

    def interrupt(self, message=None, **_kw):   # /stop's gateway side; the loop then aborts
        self.interrupts.append(message)
        return True

    def hard_interrupt(self, message=None, **_kw):
        self.interrupts.append(("hard", message))

    def inject(self):
        commit_steer_refs_at_injection(self, True)
        return self._drain_pending_steer()


def _source(user: str = "ace") -> SessionSource:
    return SessionSource(platform=Platform.DISCORD, chat_id="chat-1", chat_type="dm", user_id=user)


def _text(text: str, mid: str) -> MessageEvent:
    return MessageEvent(text=text, source=_source(), message_id=mid, message_type=MessageType.TEXT)


def _voice(mid: str, caption: str = "") -> MessageEvent:
    return MessageEvent(text=caption, source=_source(), message_id=mid, message_type=MessageType.VOICE,
                        media_urls=[f"/tmp/{mid}.ogg"], media_types=["audio/ogg"])


def _body(steer: str) -> str:
    return steer.split("\n\n", 1)[1] if steer.startswith("Gateway message origin") else steer


def _bodies(agent) -> list:
    return [_body(s) for s in agent.steers]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    monkeypatch.setenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", "false")
    runner = GatewayRunner(config=GatewayConfig())
    adapter = _Adapter()
    runner.adapters = {Platform.DISCORD: adapter}
    runner._is_user_authorized_for_source = lambda _s: True
    runner._admit_bot_message_for_source = lambda _s: True
    runner._route_plaintext_approval_while_busy = AsyncMock(return_value=False)
    mode = {"value": "steer"}
    runner._effective_busy_input_mode = lambda _s: mode["value"]
    runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL
    stt_delay = {"s": 0.0}
    stt_calls: list = []

    async def _stt(event, adapter_, source, text, log_context=""):
        stt_calls.append((event.message_id, text))
        if stt_delay["s"]:
            await asyncio.sleep(stt_delay["s"])
        return (f"[voice {event.message_id}] {text}".strip(), [f"tx-{event.message_id}"])

    monkeypatch.setattr(runner, "_transcribe_and_echo_pending_voice", _stt)
    return runner, adapter, mode, stt_delay, stt_calls


async def _arrive(runner, event):
    assert await runner._handle_active_session_busy_message(event, SK) is True


def _ctx(holder, generation=None):
    return TurnContext(session_key=SK, run_generation=generation, agent_holder=holder, source=_source())


def _queued(runner, adapter):
    return queue_mgmt.active_items(runner, SK, adapter)


# --- case 1: owner's sequence, real timeline; the commit runs from the agent's own thread --------
@pytest.mark.asyncio
async def test_c1_text_during_slow_stt_stays_queued_until_the_agent_injects_it(rig):
    runner, adapter, *_ = rig
    holder = [None]
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx(holder)))
    await asyncio.sleep(0.2)                       # the voice note's own STT is running
    await _arrive(runner, _text("and check the logs", "m2"))
    await asyncio.sleep(0.3)
    agent = _Agent()
    holder[0] = agent                               # agent built after STT
    await asyncio.wait_for(track, 2)
    assert agent.steers == [] and [e.text for e in _queued(runner, adapter)] == ["and check the logs"]
    drained = await asyncio.to_thread(agent.inject)   # the agent loop's thread, as in production
    assert _bodies(agent) == ["and check the logs"] and "and check the logs" in drained
    assert _queued(runner, adapter) == []


def test_c1b_no_commit_without_a_current_turn_tool_result():
    """Agent side, real code: the post-batch site commits only when it injects now."""
    agent = _Agent()
    calls: list = []
    agent.steer_ref(lambda: calls.append(1) or agent.steer("queued text"))
    agent._persist_user_message_idx = 0
    messages = [{"role": "user", "content": "voice transcript"}, {"role": "assistant", "content": "ok"}]
    apply_pending_steer_to_tool_results(agent, messages, 1)
    assert calls == [] and len(messages) == 2 and len(agent.__dict__["_steer_refs"]) == 1
    messages = [{"role": "user", "content": "voice transcript"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                       "function": {"name": "x", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "done"}]
    apply_pending_steer_to_tool_results(agent, messages, 1)
    assert calls == [1] and messages[-1]["role"] == "user" and "queued text" in messages[-1]["content"]
    # A no-tool turn end drops what was never committed; the surface still has the item.
    agent.steer_ref(lambda: calls.append(2) or True)
    assert agent._drain_pending_steer_and_close() is None and agent._commit_steer_refs() == 0


# --- case 2: /stop --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_c2a_stop_before_launch_keeps_followups(rig):
    runner, adapter, *_ = rig
    await _arrive(runner, _text("one", "m2"))
    await _arrive(runner, _text("two", "m3"))
    gen = runner._session_state(SK).persistent.run_generation
    await runner._busy_stop_command(_text("/stop", "m9"), SK, _source())
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent], gen))
    agent.inject()
    listing = queue_mgmt.format_list(runner, SK, adapter)
    assert agent.steers == [] and "one" in listing and "two" in listing


@pytest.mark.parametrize("abort_clears_refs", [True, False])
@pytest.mark.asyncio
async def test_c2c_stop_after_live_before_the_model_reads_keeps_it(rig, abort_clears_refs):
    runner, adapter, *_ = rig
    await _arrive(runner, _text("do not lose me", "m2"))
    gen = runner._session_state(SK).persistent.run_generation
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent], gen))
    await runner._busy_stop_command(_text("/stop", "m9"), SK, _source())
    if abort_clears_refs:
        agent.clear_interrupt(hard_cancel=True)       # agent loop: abort_turn_on_interrupt
    agent.inject()                                     # an injection racing the stop commits nothing
    assert agent.steers == []
    assert "do not lose me" in queue_mgmt.format_list(runner, SK, adapter)


# --- case 3: /queue edit ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_c3a_edit_before_go_live(rig):
    runner, adapter, *_ = rig
    await _arrive(runner, _text("first draft", "m2"))
    queue_mgmt.apply_management(runner, parse_queue_payload("edit 1 edited text"), SK, adapter)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    assert _bodies(agent) == ["edited text"]


@pytest.mark.asyncio
async def test_c3b_edit_during_queued_voice_stt_is_not_answered_with_the_old_text(rig):
    runner, adapter, _mode, stt_delay, _calls = rig
    await _arrive(runner, _voice("v2", caption="old caption"))
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)                        # drain is transcribing v2
    queue_mgmt.apply_management(runner, parse_queue_payload("edit 1 NEW CAPTION"), SK, adapter)
    await asyncio.wait_for(track, 3)
    agent.inject()
    assert not any("old caption" in s for s in agent.steers), agent.steers
    assert [e.text for e in _queued(runner, adapter)] == ["NEW CAPTION"]   # runs in its own turn


@pytest.mark.asyncio
async def test_c3c_edit_after_go_live_before_injection_is_not_committed(rig):
    runner, adapter, *_ = rig
    await _arrive(runner, _text("first draft", "m2"))
    await _arrive(runner, _text("behind it", "m3"))
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    queue_mgmt.apply_management(runner, parse_queue_payload("edit 1 second draft"), SK, adapter)
    agent.inject()
    assert agent.steers == []                       # nothing overtakes the edited item either
    assert [e.text for e in _queued(runner, adapter)] == ["second draft", "behind it"]


# --- case 4: WAV + MP4 ----------------------------------------------------------------------
@pytest.mark.parametrize("mtype", [
    MessageType.VIDEO, MessageType.AUDIO,
    pytest.param(MessageType.VOICE, marks=pytest.mark.xfail(
        strict=True, reason="documented (4'): a VOICE-typed event's attachments are all STT input")),
])
@pytest.mark.asyncio
async def test_c4_wav_plus_mp4_keeps_video(rig, mtype):
    runner, adapter, *_ = rig
    mixed = MessageEvent(text="look", source=_source(), message_id="m2", message_type=mtype,
                         media_urls=["/tmp/a.wav", "/tmp/b.mp4"], media_types=["audio/wav", "video/mp4"])
    await _arrive(runner, mixed)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    queued = _queued(runner, adapter)
    assert ("/tmp/b.mp4" in " ".join(agent.steers)) or (
        queued and queued[0] is mixed and "/tmp/b.mp4" in queued[0].media_urls)


# --- case 5: turn ends / refused / first held --------------------------------------------------
@pytest.mark.asyncio
async def test_c5a_turn_ends_during_head_stt_nothing_moves(rig):
    runner, adapter, _mode, stt_delay, _calls = rig
    v2, t3 = _voice("v2"), _text("three", "m3")
    await _arrive(runner, v2)
    await _arrive(runner, t3)
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)
    runner._session_state(SK).turn.agent = None      # turn ended meanwhile
    await asyncio.wait_for(track, 3)
    agent.inject()
    assert agent.steers == [] and _queued(runner, adapter) == [v2, t3]


@pytest.mark.asyncio
async def test_c5b_closed_agent_leaves_the_queue_exactly(rig):
    runner, adapter, *_ = rig
    wake = MessageEvent(text="[kanban] w", source=_source(), message_id="w", message_type=MessageType.TEXT,
                        internal=True, wake_kind="kanban", metadata={"kanban_card_id": "t_1"})
    runner._queue_or_replace_pending_event(SK, wake)
    a, b = _text("a", "m2"), _text("b", "m3")
    await _arrive(runner, a)
    await _arrive(runner, b)
    before = list(_queued(runner, adapter))
    slot = adapter._pending_messages.get(SK)
    agent = _Agent(accept=False)
    await runner._run_agent_track_agent(_ctx([agent]))
    after = _queued(runner, adapter)
    assert after == before and adapter._pending_messages.get(SK) is slot
    assert len({id(e) for e in after}) == len(after)


@pytest.mark.asyncio
async def test_c5b2_steer_refused_at_commit_puts_the_item_back_exactly(rig):
    runner, adapter, *_ = rig
    a, b = _text("a", "m2"), _text("b", "m3")
    await _arrive(runner, a)
    await _arrive(runner, b)
    slot = adapter._pending_messages.get(SK)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent._steer_closed = True                        # steer() refuses when the commit steers
    agent.inject()
    assert agent.steers == [] and _queued(runner, adapter) == [a, b]
    assert adapter._pending_messages.get(SK) is slot


@pytest.mark.asyncio
async def test_c5c_first_unsteerable_second_does_not_jump(rig):
    runner, adapter, *_ = rig
    mixed = MessageEvent(text="clip", source=_source(), message_id="m2", message_type=MessageType.VIDEO,
                         media_urls=["/tmp/a.wav", "/tmp/b.mp4"], media_types=["audio/wav", "video/mp4"])
    await _arrive(runner, mixed)
    await _arrive(runner, _text("second", "m3"))
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    assert agent.steers == []
    assert [e.message_id for e in _queued(runner, adapter)] == ["m2", "m3"]


# --- case 6: slash / wake / absorbed wake -----------------------------------------------------
@pytest.mark.asyncio
async def test_c6a_slash_and_wake_keep_own_turn(rig):
    runner, adapter, *_ = rig
    wake = MessageEvent(text="[cron] tick", source=_source(), message_id="w", message_type=MessageType.TEXT,
                        internal=True, wake_kind="cron")
    runner._queue_or_replace_pending_event(SK, wake)
    await _arrive(runner, _text("/status", "m2"))
    await _arrive(runner, _text("after", "m3"))
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    steered = " ".join(_bodies(agent))
    assert "/status" not in steered and "[cron] tick" not in steered
    assert wake in _queued(runner, adapter)


def test_c6a2_slash_commands_and_wakes_are_never_marked(rig):
    runner, *_ = rig
    wake = MessageEvent(text="[cron] tick", source=_source(), message_id="w", message_type=MessageType.TEXT,
                        internal=True, wake_kind="cron")
    slash = _text("/status", "m2")
    person = _text("plain", "m3")
    for event in (wake, slash, person):
        runner._mark_steer_when_live(event)
    marked = runner._STEER_WHEN_LIVE_ATTR
    assert not getattr(wake, marked, False) and not getattr(slash, marked, False)
    assert getattr(person, marked, False) is True


@pytest.mark.asyncio
async def test_c6b_wake_that_absorbed_a_person_is_not_overtaken(rig):
    runner, adapter, *_ = rig
    wake = MessageEvent(text="[kanban] w\nEARLIER PERSON TEXT", source=_source(), message_id="w",
                        message_type=MessageType.TEXT, internal=True, wake_kind="kanban",
                        metadata={"kanban_card_id": "t_1"})
    wake._absorbed_person_input = True
    runner._queue_or_replace_pending_event(SK, wake)
    later = _text("LATER TEXT", "m3")
    await _arrive(runner, later)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    assert agent.steers == [], f"later text steered ahead of an earlier person's absorbed text: {agent.steers!r}"
    adapter_ = runner._delivery_adapter_for(later.source)
    assert runner._queued_followup_ahead(SK, adapter_, later) is True   # the ahead check counts it too


# --- case 7: never live / failed turn ---------------------------------------------------------
@pytest.mark.asyncio
async def test_c7a_turn_never_live_queue_intact_next_turn_takes_the_rest(rig):
    runner, adapter, *_ = rig
    t1, t2 = _text("one", "m2"), _text("two", "m3")
    await _arrive(runner, t1)
    await _arrive(runner, t2)
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([None])))
    await asyncio.sleep(0.15)
    track.cancel()                                    # agent build failed; turn torn down
    with pytest.raises(asyncio.CancelledError):
        await track
    assert _queued(runner, adapter) == [t1, t2]
    head = queue_mgmt.active_items(runner, SK, adapter)[0]
    queue_mgmt.rewrite_active(runner, SK, adapter, _queued(runner, adapter)[1:], arm=True)
    assert head is t1
    runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    assert _bodies(agent) == ["two"] and _queued(runner, adapter) == []


@pytest.mark.asyncio
async def test_c7b_failed_turn_exit_leaves_the_followup_queued_at_its_place(rig):
    """Agent live, reference taken, the turn exits on a path that skips finalize_turn (retry
    exhaustion, content-policy, end_turn): nothing was given to the model, so it is still queued
    and armed to run next."""
    runner, adapter, *_ = rig
    follow = _text("follow-up", "m2")
    await _arrive(runner, follow)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent._close_steer()                              # conversation_loop's finally on that exit
    agent._open_steer()                               # the cached agent's next turn
    agent.inject()
    assert agent.steers == [] and agent._pending_steer is None
    assert _queued(runner, adapter) == [follow] and adapter._pending_messages.get(SK) is follow


# --- case 8: concurrency --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_c8_new_inbound_during_drain_keeps_arrival_order(rig):
    runner, adapter, _mode, stt_delay, _calls = rig
    await _arrive(runner, _voice("v2"))
    await _arrive(runner, _text("three", "m3"))
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)                         # v2 being transcribed under the order lock
    arrive = asyncio.create_task(_arrive(runner, _text("four", "m4")))
    await asyncio.wait_for(asyncio.gather(track, arrive), 3)
    agent.inject()
    order = _bodies(agent) + [e.text for e in _queued(runner, adapter)]
    assert order == ["[voice v2]", "three", "four"], order
    assert _queued(runner, adapter) == []            # "four" joined the references behind "three"


# --- case 9: empty queue --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_c9_empty_queue_no_steer_call_no_latency(rig, monkeypatch):
    runner, adapter, *_ = rig
    calls = []
    orig = runner._ref_queued_followup

    async def _spy(*a, **k):
        calls.append(a)
        return await orig(*a, **k)

    monkeypatch.setattr(runner, "_ref_queued_followup", _spy)
    agent = _Agent()
    t0 = time.perf_counter()
    for _ in range(200):
        runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL
        await runner._run_agent_track_agent(_ctx([agent]))
    per = (time.perf_counter() - t0) / 200
    assert calls == [] and per < 0.01, per


# --- the queue changes while an item is being prepared -----------------------------------------
@pytest.mark.asyncio
async def test_rm_during_prep_leaves_the_rest_and_commits_nothing(rig):
    runner, adapter, _mode, stt_delay, _calls = rig
    v2, t3 = _voice("v2", caption="gone"), _text("three", "m3")
    await _arrive(runner, v2)
    await _arrive(runner, t3)
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)
    queue_mgmt.apply_management(runner, parse_queue_payload("rm 1"), SK, adapter)
    await asyncio.wait_for(track, 3)                  # no StopIteration out of the drain
    agent.inject()
    assert agent.steers == [] and _queued(runner, adapter) == [t3]


@pytest.mark.asyncio
async def test_move_during_prep_is_not_overtaken(rig):
    runner, adapter, _mode, stt_delay, _calls = rig
    v2 = _voice("v2")
    await _arrive(runner, v2)
    explicit = _text("queued with /queue", "m3")      # unmarked: its own turn
    runner._enqueue_fifo(SK, explicit, adapter)
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)
    queue_mgmt.apply_management(runner, parse_queue_payload("move 2 1"), SK, adapter)
    await asyncio.wait_for(track, 3)
    agent.inject()
    assert agent.steers == []
    assert _queued(runner, adapter) == [explicit, v2]


@pytest.mark.asyncio
async def test_edit_and_rm_of_other_items_during_prep(rig):
    runner, adapter, _mode, stt_delay, _calls = rig
    v2, t3, t4 = _voice("v2"), _text("three", "m3"), _text("four", "m4")
    for e in (v2, t3, t4):
        await _arrive(runner, e)
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)                          # v2 transcribing
    queue_mgmt.apply_management(runner, parse_queue_payload("edit 2 THREE EDITED"), SK, adapter)
    queue_mgmt.apply_management(runner, parse_queue_payload("rm 3"), SK, adapter)
    await asyncio.wait_for(track, 3)
    agent.inject()
    assert _bodies(agent) == ["[voice v2]", "THREE EDITED"] and _queued(runner, adapter) == []


# --- surviving mutants of the read ------------------------------------------------------------
@pytest.mark.asyncio
async def test_commit_clears_ahead_of_steer_marks_on_the_items_behind(rig):
    runner, adapter, *_ = rig
    a = _text("a", "m2")
    await _arrive(runner, a)
    b = _text("queued with /queue", "m3")             # unmarked, behind a
    runner._enqueue_fifo(SK, b, adapter)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    assert _bodies(agent) == ["a"] and _queued(runner, adapter) == [b]
    # b arrived after a: an unread leftover of a's steer goes ahead of b.
    assert not getattr(b, queue_mgmt._AHEAD_OF_STEER, False)
    assert queue_mgmt.leftover_steer_index(runner, SK, _queued(runner, adapter)) == 0


@pytest.mark.asyncio
async def test_commit_keeps_an_unarmed_slot_unarmed(rig):
    runner, adapter, *_ = rig
    a, b = _text("a", "m2"), _text("b", "m3")
    await _arrive(runner, a)
    await _arrive(runner, b)
    queue_mgmt.rewrite_active(runner, SK, adapter, [a, b], arm=False)   # nothing armed to run next
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    refs = list(agent.__dict__.get("_steer_refs") or [])
    assert len(refs) == 2
    assert refs[0]() is True                          # commit a only
    assert adapter._pending_messages.get(SK) is None and _queued(runner, adapter) == [b]


@pytest.mark.asyncio
async def test_ahead_check_holds_behind_an_unreferenced_person_item(rig):
    runner, adapter, *_ = rig
    a = _text("a", "m2")
    await _arrive(runner, a)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    first = _text("arrived first, re-queued by a retry", "m0")
    items = _queued(runner, adapter)
    queue_mgmt.rewrite_active(runner, SK, adapter, [first] + items, arm=True)
    adapter_ = runner._delivery_adapter_for(a.source)
    assert runner._queued_followup_ahead(SK, adapter_, a, agent) is True
    agent.inject()
    assert agent.steers == [] and _queued(runner, adapter) == [first, a]


@pytest.mark.asyncio
async def test_followup_after_go_live_behind_references_joins_them_in_order(rig):
    runner, adapter, *_ = rig
    await _arrive(runner, _text("one", "m2"))
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    await _arrive(runner, _text("two", "m3"))         # held behind "one", referenced behind it
    assert agent.steers == [] and [e.text for e in _queued(runner, adapter)] == ["one", "two"]
    agent.inject()
    assert _bodies(agent) == ["one", "two"] and _queued(runner, adapter) == []


@pytest.mark.asyncio
async def test_goal_continuation_ahead_is_passed_over_like_a_wake(rig):
    """is_person_item, not ``internal``, picks the drain's head: a queued /goal continuation is a
    system item, so the person's follow-up behind it still joins the live turn."""
    runner, adapter, *_ = rig
    goal = _text("[Continuing toward your standing goal]\nGoal: ship it", "g1")
    runner._queue_or_replace_pending_event(SK, goal)
    await _arrive(runner, _text("person text", "m2"))
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    agent.inject()
    assert _bodies(agent) == ["person text"] and _queued(runner, adapter) == [goal]


# --- t_36be8631: stale-turn refusal, and the read's three surviving mutants (S5, S7) -------------
@pytest.mark.asyncio
async def test_stale_turn_refusal_drops_references_and_leaves_the_items_queued(rig):
    """The pre-flight stale refusal returns before run_conversation, whose close drops references;
    it drops them itself, so nothing holds a reference to an item of a turn that never ran."""
    from gateway.run_turn_runner import TurnRunner
    runner, adapter, *_ = rig
    a, b = _text("one", "m2"), _text("two", "m3")
    await _arrive(runner, a)
    await _arrive(runner, b)
    agent = _Agent()
    ctx = _ctx([agent])
    await runner._run_agent_track_agent(ctx)
    assert len(agent.__dict__.get("_steer_refs") or []) == 2
    agent.run_conversation = lambda *_a, **_kw: pytest.fail("a stale turn must not run")
    ctx._run_still_current = lambda: False             # generation invalidated during pre-flight
    worker = TurnRunner(runner, ctx)
    worker._native_image_run_message = lambda: "voice transcript"
    result = worker._run_conversation_with_approval(agent, [], None, None, None)
    assert result["stale_run_generation"] is True
    assert not agent.__dict__.get("_steer_refs") and not agent.has_steer_ref(getattr(a, runner._STEER_REF_ATTR))
    assert agent.steer_ref(lambda: True) is False      # closed: no later reference into the dead turn
    assert agent.inject() is None and agent.steers == []
    assert _queued(runner, adapter) == [a, b]


@pytest.mark.asyncio
async def test_turn_ending_during_preparation_hands_out_no_reference(rig):
    """Mutant M6 (no live re-check after preparation): the turn ends while the head transcribes and
    the agent still accepts references; none may be handed to it."""
    runner, adapter, _mode, stt_delay, _calls = rig
    v2 = _voice("v2")
    await _arrive(runner, v2)
    stt_delay["s"] = 0.3
    agent = _Agent()
    track = asyncio.create_task(runner._run_agent_track_agent(_ctx([agent])))
    await asyncio.sleep(0.1)                           # v2 transcribing
    runner._session_state(SK).turn.agent = None        # the turn ended meanwhile
    await asyncio.wait_for(track, 3)
    assert not agent.__dict__.get("_steer_refs") and not agent.has_steer_ref(getattr(v2, runner._STEER_REF_ATTR, None))
    assert _queued(runner, adapter) == [v2]


@pytest.mark.asyncio
async def test_commit_refused_once_the_turn_is_no_longer_live(rig):
    """Mutant M14 (no live check at commit): the item is still queued, unchanged, nobody ahead, but
    the referencing agent no longer owns the turn (a next turn's agent does); its commit refuses."""
    runner, adapter, *_ = rig
    a = _text("for the old turn", "m2")
    await _arrive(runner, a)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    assert len(agent.__dict__.get("_steer_refs") or []) == 1
    runner._session_state(SK).turn.agent = _Agent()    # another turn owns the session now
    committed = await asyncio.to_thread(agent._commit_steer_refs)
    assert committed == 0 and agent.steers == [] and agent._drain_pending_steer() is None
    assert _queued(runner, adapter) == [a]


@pytest.mark.asyncio
async def test_abandoned_commit_never_runs_after_the_loop_resumes(rig, monkeypatch):
    """Mutant M20 (abandoned commit still runs): the gateway loop is blocked past the commit bound,
    the agent thread gives up; once the loop resumes the item is still queued and the buffer empty."""
    import threading
    runner, adapter, *_ = rig
    a = _text("keep me", "m2")
    await _arrive(runner, a)
    agent = _Agent()
    await runner._run_agent_track_agent(_ctx([agent]))
    monkeypatch.setattr(type(runner), "_STEER_REF_COMMIT_TIMEOUT_S", 0.05)
    out: dict = {}
    th = threading.Thread(target=lambda: out.setdefault("n", agent._commit_steer_refs()))
    th.start()
    time.sleep(0.3)                                    # blocks the loop past the bound
    th.join(2)
    assert out.get("n") == 0
    await asyncio.sleep(0.05)                          # loop resumes: the abandoned callback is due now
    await asyncio.sleep(0)
    assert agent.steers == [] and agent._drain_pending_steer() is None
    assert _queued(runner, adapter) == [a]
