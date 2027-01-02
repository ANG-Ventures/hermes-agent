"""group_sessions.memory_capture: false in a chat of one person that has shared turns in it (a Matrix member count failed, or
somebody was there for a while): no hand-off to a memory provider brings those turns along, and every other turn is kept.

The rig is a real gateway turn (GatewayRunner, AIAgent, MemoryManager) and a provider that records what it gets; only the
model call is faked. Names and ids are invented.
"""

import asyncio
import dataclasses
import importlib
import json
import time

import pytest

from agent.conversation_compression import _pre_compress_memory_context
from agent.memory_manager import MemoryManager
from agent.memory_provider import MemoryProvider
from agent.voice_turn_route import spoken_steer_row
from gateway import inbound_record
from gateway.config import GatewayConfig, Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run_busy import leftover_steer_display_metadata, steer_with_provenance
from gateway.session import SessionSource, build_session_context, build_session_context_prompt
from gateway.session_context import scoped_turn_actor
from tests.gateway.test_automation_notification_category import _native_owner
from tests.gateway.test_captured_turn_names_each_sender import _reply
from tests.gateway.test_queued_followup_turn_clock_and_leftover_steer import _Adapter, _make_runner
from tests.gateway.test_steer_inbound_record import _agent
from tests.plugins.platforms.matrix.test_multi_member_dm_shared import ROOM, _adapter as _matrix_adapter

KEY = "agent:main:telegram:dm:7"
COUNTED = SessionSource(platform=Platform.TELEGRAM, chat_id="7", chat_type="dm", user_id="U1", user_name="Dana")
UNCOUNTED = dataclasses.replace(COUNTED, shared_session=True, shared_unproven=True)
GROUP_DM = dataclasses.replace(COUNTED, shared_session=True)


class _Keeps(MemoryProvider):
    """A third-party provider: it takes the transcript wherever the host offers one."""

    pre_compress_checkpoint_api_version = 1

    def __init__(self):
        self.turns, self.transcripts, self.ends, self.compactions, self.delegations = [], [], [], [], []

    @property
    def name(self):
        return "keeps"

    def initialize(self, session_id="", **kw): pass
    def is_available(self): return True
    def get_tool_schemas(self): return []

    def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None):
        self.turns.append(user_content)
        self.transcripts.append(json.dumps(messages))

    def on_session_end(self, messages): self.ends.append(json.dumps(messages))
    def on_delegation(self, task, result, **kw): self.delegations.append(task)

    def on_pre_compress(self, messages):
        self.compactions.append(json.dumps(messages))
        return ""


def _event(text, source=COUNTED):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id=text)


@pytest.fixture
def chat(monkeypatch, tmp_path):
    """``await chat(turn, ...)`` -> ``(provider, manager, history)``. A turn is an event, or a list of one and what corrects
    it while it runs. Every turn's agent is a new one that reads the history as a restarted gateway does."""
    import run_agent
    real_agent = run_agent.AIAgent
    monkeypatch.setenv("HERMES_TOOL_PROGRESS_MODE", "off")
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: False)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "api_key": "fake", "base_url": "http://127.0.0.1:1/v1", "provider": "openai-compat"})

    async def run(*turns, during=lambda agent: None):
        provider, manager, history, replies = _Keeps(), MemoryManager(), [], []
        manager.add_provider(provider)
        manager.initialize_all("s", platform="telegram", chat_type="dm")
        for turn in turns:
            event, *corrections = turn if isinstance(turn, list) else [turn]
            loop, runner = asyncio.get_running_loop(), _make_runner(_Adapter())

            class Agent(real_agent):
                def __init__(self, *a, **kw):
                    super().__init__(*a, **{**kw, "skip_memory": True, "quiet_mode": True, "skip_context_files": True,
                                            "enabled_toolsets": []})
                    self._memory_manager = manager

                def _interruptible_api_call(self, *_a, **_k):
                    during(self)
                    if corrections:
                        self._model_request_active.set()
                        runner._session_state(KEY).turn.agent = self
                        out = asyncio.run_coroutine_threadsafe(runner._resolve_busy_steer_or_redirect(
                            corrections.pop(0), KEY, "interrupt", self), loop).result(20)
                        assert out.redirected
                        raise InterruptedError("Agent interrupted during API call")
                    replies.append(1)
                    return _reply(f"REPLY{len(replies)}")

                _interruptible_streaming_api_call = _interruptible_api_call

            monkeypatch.setattr(run_agent, "AIAgent", Agent)
            state = runner._session_state(KEY).turn
            state.event, state.started_ts = event, time.time()
            with scoped_turn_actor(event, state):
                result = await runner._run_agent(message=event.text, context_prompt="", history=history,
                                                 source=event.source, session_id="s", session_key=KEY)
            history = json.loads(json.dumps([{k: v for k, v in row.items() if not k.startswith("_")}
                                             for row in result["messages"]]))
        assert manager.flush_pending(timeout=10)
        return provider, manager, history
    return run


def _found(text, *words):
    return [word for word in words if word in text]


WORDS = ("ALPHA", "REPLY1", "BRAVO", "REPLY2", "CHARLIE", "REPLY3")
PRIVATE = ["ALPHA", "REPLY1", "CHARLIE", "REPLY3"]


@pytest.mark.asyncio
@pytest.mark.parametrize("away", [UNCOUNTED, GROUP_DM], ids=["uncounted", "shared for a while"])
async def test_no_hand_off_brings_an_excluded_turn_along(chat, away):
    provider, manager, history = await chat(_event("ALPHA"), _event("BRAVO", away), _event("CHARLIE"))
    assert provider.turns == ["ALPHA", "CHARLIE"]
    assert _found(provider.transcripts[-1], *WORDS) == PRIVATE
    manager.on_session_end(history)
    manager.on_pre_compress(history)
    assert [_found(t, *WORDS) for t in provider.ends + provider.compactions] == [PRIVATE, PRIVATE]


@pytest.mark.asyncio
async def test_an_uncounted_last_turn_does_not_cost_the_session_its_end(chat):
    provider, manager, history = await chat(_event("ALPHA"), _event("BRAVO", UNCOUNTED))
    manager.on_session_end(history)
    manager.on_pre_compress(history)
    assert [_found(t, *WORDS) for t in provider.ends + provider.compactions] == [["ALPHA", "REPLY1"]] * 2


@pytest.mark.asyncio
async def test_a_group_dm_hands_nothing_over_at_its_end(chat):
    """Also not the rows from before the marks existed."""
    provider, manager, history = await chat(_event("BRAVO", GROUP_DM))
    manager.on_session_end([{"role": "user", "content": "an old row"}, *history])
    assert provider.ends == provider.turns == []
    only_shared = [row for row in history if row["role"] != "system"]
    manager.note_turn(shared=False, uncounted=False)
    manager.on_session_end(only_shared)
    assert provider.ends == [] and manager.on_pre_compress(only_shared) == "" and provider.compactions == []


@pytest.mark.asyncio
async def test_capture_on_hands_everything_over(chat, monkeypatch):
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: True)
    provider, manager, history = await chat(_event("ALPHA"), _event("BRAVO", UNCOUNTED), _event("CHARLIE"))
    manager.on_session_end(history)
    assert [_found(t, *WORDS) for t in (provider.transcripts[-1], provider.ends[0])] == [list(WORDS)] * 2
    assert "shared_turn" not in json.dumps(history) + provider.transcripts[-1] + provider.ends[0]


@pytest.mark.asyncio
async def test_a_chat_of_one_person_gets_no_marks(chat):
    *_, history = await chat(_event("ALPHA"), _event("CHARLIE"))
    assert "shared_turn" not in json.dumps(history)


@pytest.mark.asyncio
async def test_a_checkpoint_providers_evidence_leaves_the_turn_out(chat):
    """The evidence drops tool rows and summaries, one of which may carry the mark."""
    provider, manager, history = await chat(_event("ALPHA"), _event("BRAVO", UNCOUNTED), _event("CHARLIE"))
    provider.pre_compress_checkpoint_api_version = 2
    at = next(n for n, row in enumerate(history) if row["content"] == "BRAVO")
    history[at] = {**history[at], "_compressed_summary": True}
    agent = type("A", (), {"_memory_manager": manager})()
    _pre_compress_memory_context(agent, history, False)
    assert _found(provider.compactions[0], *WORDS) == PRIVATE


@pytest.mark.asyncio
@pytest.mark.parametrize("uncounted, delegated", [(False, ["count parrots"]), (True, [])])
async def test_a_delegation_of_an_excluded_turn_is_not_handed_over(chat, uncounted, delegated):
    provider, *_ = await chat(_event("ALPHA", UNCOUNTED if uncounted else COUNTED),
                              during=lambda agent: agent._memory_manager.on_delegation("count parrots", "two"))
    assert provider.delegations == delegated


# ---- a message whose count failed, inside a counted turn

@pytest.mark.asyncio
@pytest.mark.parametrize("source, turns", [(COUNTED, 2), (UNCOUNTED, 1), (GROUP_DM, 1)])
async def test_a_turn_an_uncounted_message_corrects_is_left_out(chat, source, turns):
    provider, manager, history = await chat([_event("ALPHA"), _event("BRAVO", source)], _event("CHARLIE"))
    assert len(provider.turns) == turns and provider.turns[-1] == "CHARLIE"
    manager.on_session_end(history)
    for text in (provider.transcripts[-1], provider.ends[0]):
        assert _found(text, "ALPHA", "BRAVO", "REPLY1", "CHARLIE") == (
            ["ALPHA", "BRAVO", "REPLY1", "CHARLIE"] if turns == 2 else ["CHARLIE"])


@pytest.mark.parametrize("source, uncounted", [(COUNTED, None), (UNCOUNTED, True)])
def test_a_read_steer_marks_its_row_and_its_turn(source, uncounted):
    agent = _agent()
    agent._marks_shared_turns = True   # as a turn that starts with capture off
    assert steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=_event("BRAVO", source))
    row = spoken_steer_row(agent, agent._drain_pending_steer())
    assert (row.get("display_metadata") or {}).get("shared_turn") is uncounted
    assert vars(agent).get("_turn_uncounted") is uncounted


@pytest.mark.parametrize("source, delegated", [(COUNTED, ["count parrots"]), (UNCOUNTED, [])])
def test_what_the_turn_delegates_after_an_uncounted_steer_is_not_handed_over(monkeypatch, source, delegated):
    """The turn is not over, so the manager has to hear of the steer now."""
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: False)
    agent, provider, agent._memory_manager = _agent(), _Keeps(), MemoryManager()
    agent._memory_manager.add_provider(provider)
    steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=_event("BRAVO", source))
    spoken_steer_row(agent, agent._drain_pending_steer())
    agent._memory_manager.on_delegation("count parrots", "two")
    assert agent._memory_manager.flush_pending(timeout=10) and provider.delegations == delegated


def test_a_steer_put_back_and_read_later_still_counts():
    from agent.interrupt_control import requeue_drained_steer
    agent = _agent()
    steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=_event("BRAVO", UNCOUNTED))
    requeue_drained_steer(agent, agent._drain_pending_steer())
    spoken_steer_row(agent, agent._drain_pending_steer())
    assert agent._turn_uncounted is True


@pytest.mark.parametrize("source, flags", [(COUNTED, (False, False)), (UNCOUNTED, (True, True))])
def test_an_unread_uncounted_steer_runs_as_an_uncounted_turn(source, flags):
    from gateway.run_turn import GatewayTurnMixin
    agent = _agent()
    steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=_event("BRAVO", source))
    meta = leftover_steer_display_metadata(agent, agent._drain_pending_steer())
    event = GatewayTurnMixin._leftover_steer_event("BRAVO", meta, COUNTED, None)
    assert (event.source.shared_session, event.source.shared_unproven) == flags
    assert inbound_record.leftover_source(meta, GROUP_DM) is GROUP_DM


def _left_over(source):
    """``(agent, result)`` of a turn that ended before it read BRAVO, as the gateway notes it at the turn's end."""
    agent = _agent()
    assert steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=_event("BRAVO", source))
    text = agent._drain_pending_steer()
    return agent, {"messages": [], "pending_steer": text,
                   inbound_record.LEFTOVER_STEER_META: leftover_steer_display_metadata(agent, text)}


def _slot_runner():
    adapter = _Adapter()
    runner = _make_runner(adapter)
    runner._delivery_adapter_for = lambda source: adapter
    return runner, adapter


def _flags(event):
    return event.text, event.source.shared_session, event.source.shared_unproven, bool(getattr(event, "_senders", None))


LEFT_OVER = pytest.mark.parametrize("source, flags", [
    (COUNTED, ("BRAVO", False, False, False)), (UNCOUNTED, ("BRAVO", True, True, True))], ids=["counted", "uncounted"])


@LEFT_OVER
@pytest.mark.parametrize("way", ["evicted", "exhausted", "behind an interrupt text"])
def test_an_uncounted_steer_a_failed_turn_leaves_is_an_uncounted_turn(source, flags, way):
    runner, adapter = _slot_runner()
    if way == "evicted":   # the steer is still in the agent's buffer
        agent = _agent()
        assert steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=_event("BRAVO", source))
        runner._agent_cache = {KEY: (agent, "sig")}
        runner._queue_steer_after_eviction(KEY, COUNTED, runner._take_steer_before_eviction(KEY, COUNTED))
        assert agent._pending_steer is None
    elif way == "exhausted":
        assert runner._defer_past_failed_settlement(
            {"compression_exhausted": True, **_left_over(source)[1]}, adapter, COUNTED, KEY, None)
    else:
        runner._merge_leftover_steer(_left_over(source)[1], adapter, COUNTED, KEY, None, "stop that")
    assert _flags(adapter._pending_messages[KEY]) == flags


@LEFT_OVER
def test_an_uncounted_steer_queued_behind_a_follow_up_is_an_uncounted_turn(source, flags):
    runner, _adapter_ = _slot_runner()
    runner._queue_leftover_steer_behind(_left_over(source)[1], COUNTED, KEY, None)
    [event] = runner._session_state(KEY).conversation.queued_events
    assert _flags(event) == flags


@pytest.mark.asyncio
@LEFT_OVER
async def test_an_uncounted_steer_spooled_for_a_restart_is_an_uncounted_turn(source, flags):
    runner, adapter = _slot_runner()
    runner._draining, spooled = True, []

    async def spool(key, event, text, source, writers=None):
        spooled.append((text, source.shared_session, source.shared_unproven, bool((writers or {}).get("_senders"))))
    runner._preserve_followup_across_restart = spool
    assert await runner._run_agent_drain_pending(_left_over(source)[1], adapter, COUNTED, KEY) == (None, None)
    assert spooled == [flags]


@pytest.mark.asyncio
@LEFT_OVER
@pytest.mark.parametrize("capped", [False, True], ids=["runs next", "at the depth cap"])
async def test_an_uncounted_steer_without_an_event_is_an_uncounted_turn(monkeypatch, tmp_path, source, flags, capped):
    """A leftover the queue did not take (``rewrite_active`` refused) runs from its text alone."""
    import run_agent
    monkeypatch.setenv("HERMES_TOOL_PROGRESS_MODE", "off")
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
    runner, adapter = _slot_runner()
    runner._insert_leftover_steer = lambda *a, **k: False
    if capped:
        runner._MAX_INTERRUPT_DEPTH = 0
    seen = []

    class Agent(type(_agent())):
        def __init__(self, **_kw):
            vars(self).update(vars(_agent()), tools=[], _interrupt_requested=False)

        def run_conversation(self, message, conversation_history=None, task_id=None, turn_author=None, **_kw):
            seen.append((message, self._turn_shared, self._turn_uncounted))
            out = {"final_response": "ok", "messages": [], "api_calls": 1}
            if len(seen) == 1:
                assert steer_with_provenance(self, self.steer, "BRAVO", internal=False, event=_event("BRAVO", source))
                out["pending_steer"] = self._drain_pending_steer()
            return out

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    event, state = _event("ALPHA"), runner._session_state(KEY).turn
    state.event, state.started_ts = event, time.time()
    with scoped_turn_actor(event, state):
        await runner._run_agent(message="ALPHA", context_prompt="", history=[], source=COUNTED, session_id="s", session_key=KEY)
    assert seen[0] == ("ALPHA", False, False)
    if capped:
        assert len(seen) == 1 and _flags(adapter._pending_messages[KEY]) == flags
    else:
        assert seen[1:] == [flags[:3]]


@LEFT_OVER
def test_an_uncounted_redirect_the_restart_cap_hands_back_is_still_uncounted(source, flags):
    """The correction leaves the redirect buffer for the steer buffer (agent/turn_iteration_prep.py)."""
    from types import SimpleNamespace
    from agent.turn_iteration_prep import apply_retry_restarts
    agent = _agent()
    agent._interrupt_requested = False
    agent._model_request_active.set()
    assert steer_with_provenance(agent, agent.redirect, "BRAVO", internal=False, event=_event("BRAVO", source))
    assert agent._pending_redirect and not agent._pending_steer
    verdict = apply_retry_restarts(
        agent, _retry=SimpleNamespace(restart_with_redirected_messages=True), response=None, interrupted=False, messages=[],
        conversation_history=[], user_message="ALPHA", api_kwargs={}, current_turn_user_idx=0, final_response=None,
        retry_count=0, max_retries=3, api_call_count=1, restart_count=3, length_continue_retries=0,
        _preflight_compression_blocked=False, _turn_exit_reason=None)
    assert verdict.action == "break"
    meta = leftover_steer_display_metadata(agent, agent._drain_pending_steer())
    assert meta.shared is flags[1]


# ---- display.queue_release_mode: merged

@pytest.mark.asyncio
@pytest.mark.parametrize("second, turns", [(COUNTED, 1), (UNCOUNTED, 0)])
async def test_a_merged_turn_with_an_uncounted_message_is_left_out(chat, second, turns):
    from gateway.queue_mgmt import merge_user_events
    provider, *_ = await chat(merge_user_events([_event("ALPHA"), _event("BRAVO", second)]))
    assert len(provider.turns) == turns


# ---- a count that arrives as a steer (gateway.chat_queue_in_process: false)

@pytest.mark.asyncio
@pytest.mark.parametrize("source, flags", [
    (dict(shared_session=False, shared_unproven=False), (False, False)),
    (dict(shared_session=True, shared_unproven=False), (True, False)),
    (dict(shared_session=True, shared_unproven=True), (True, True))])
async def test_a_count_that_arrives_as_a_steer_ends_the_failed_one(tmp_path, monkeypatch, source, flags):
    dm = dict(chat_id="7", chat_type="dm", user_id="42", user_name="Dana")
    runner, authority, _adapter_, _source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1", dm)
    try:
        [live] = authority.sessions.values()
        live.source = dataclasses.replace(live.source, shared_session=True, shared_unproven=True)
        agent, key = _agent(), metadata["gateway_session_key"]
        runner._session_state(key).turn.agent = agent
        counted_at = None if source["shared_unproven"] else 1.0
        event = MessageEvent(text="again", message_id="human-2", source=dataclasses.replace(
            live.source, message_id="human-2", members_counted_at=counted_at, **source))
        assert (await runner._resolve_busy_steer_or_redirect(event, key, "steer", agent)).steered
        assert (live.source.shared_session, live.source.shared_unproven) == flags
    finally:
        runner.session_store.close_all_db_handles()


# ---- a failed count keeps the last known answer for the prompt

def _shown(source):
    prompt = build_session_context_prompt(build_session_context(source, GatewayConfig()))
    return inbound_record.label_sender(GatewayConfig(), _event("hi", source), source, "hi"), prompt


async def _room_messages(monkeypatch, *counts):
    adapter, sources = _matrix_adapter(None), []
    for number, members in enumerate(counts):
        async def count(_room, members=members):
            return members
        monkeypatch.setattr(adapter, "_get_room_member_count", count)
        adapter._invalidate_room_identities()   # as the cache's age does
        sources.append((await adapter._resolve_message_context(
            ROOM, "@dana:example.org", f"$e{number}", "hi", {"msgtype": "m.text", "body": "hi"}, {}))[5])
    return sources


@pytest.mark.asyncio
@pytest.mark.parametrize("counts, same", [((3, None), True), ((2, None), True), ((3, 2, None), True)])
async def test_a_failed_count_shows_the_model_what_the_last_count_did(monkeypatch, counts, same):
    *_, before, failed = await _room_messages(monkeypatch, *counts)
    assert (_shown(before) == _shown(failed)) is same
    assert failed.shared_session   # fails closed for /yolo and for memory
    assert failed.shared_unproven is (counts[-2] == 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["arrives", "arrives busy"])
@pytest.mark.parametrize("stored", [True, False])
async def test_after_a_restart_the_stored_session_has_the_last_count(tmp_path, monkeypatch, way, stored):
    from gateway.run import GatewayRunner
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    try:
        opened = SessionSource(platform=Platform.MATRIX, chat_id="!r:example.org", chat_type="dm", user_id="@dana:example.org",
                               user_name="Dana", shared_session=stored)
        runner.session_store.get_or_create_session(opened)
        source = dataclasses.replace(opened, shared_session=True, shared_unproven=True)
        event = MessageEvent(text="hi", source=source, message_id="$2")

        async def authorized(*_a, **_k):
            return True
        monkeypatch.setattr(runner, "_authorize_source_prepared", authorized)
        if way == "arrives":
            await runner._hm_admit_event(event)
        else:
            monkeypatch.setattr(runner, "_mute_drops", lambda event: True)
            await runner._handle_active_session_busy_message(event, "k")
        assert _shown(source) == _shown(opened)
        assert (source.shared_session, source.shared_unproven) == (True, not stored)
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["arrives", "arrives busy"])
async def test_a_counted_message_that_opens_no_turn_is_the_last_count(tmp_path, monkeypatch, way):
    """Three, then a steer counted at two, then a failed count: the room is no group DM any more."""
    from gateway.run import GatewayRunner
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    try:
        three = SessionSource(platform=Platform.MATRIX, chat_id="!r:example.org", chat_type="dm", user_id="@dana:example.org",
                              user_name="Dana", message_id="$1", shared_session=True, members_counted_at=1.0)
        two = dataclasses.replace(three, message_id="$2", shared_session=False, members_counted_at=2.0)
        failed = dataclasses.replace(three, message_id="$3", shared_unproven=True, members_counted_at=None)
        runner.session_store.get_or_create_session(three)

        async def authorized(*_a, **_k):
            return True
        monkeypatch.setattr(runner, "_authorize_source_prepared", authorized)
        monkeypatch.setattr(runner, "_mute_drops", lambda event: True)
        for source in (two, failed):
            event = MessageEvent(text="hi", source=source, message_id=source.message_id)
            await (runner._hm_admit_event(event) if way == "arrives"
                   else runner._handle_active_session_busy_message(event, "k"))
        assert _shown(failed) == _shown(two) and failed.shared_unproven
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.parametrize("source, capture, mark", [
    (COUNTED, False, None), (UNCOUNTED, False, True), (GROUP_DM, False, True), (UNCOUNTED, True, None), (GROUP_DM, True, None)])
def test_an_input_the_gateway_stores_for_a_turn_that_never_ran_says_whether_it_is_shared(monkeypatch, source, capture, mark):
    from types import SimpleNamespace
    from gateway.run import GatewayRunner
    from session_rules.shared_turns import shared_mark
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: capture)
    prepared = SimpleNamespace(persist_user_message=None, message_text="BRAVO", persist_user_timestamp=None,
                               persist_user_display_kind=None, persistence_owner=None)
    assert shared_mark(GatewayRunner._hmwa_user_transcript_entry(_event("BRAVO", source), prepared, 1.0)) is mark


# ---- the group DM prompt with redaction on, and the label of senders without a name or an id

@pytest.mark.parametrize("name, shown", [("Dana", "Dana"), (None, "user")])
def test_a_group_dm_prompt_with_redaction_names_no_person_and_no_raw_id(name, shown):
    source = SessionSource(platform=Platform.SIGNAL, chat_id="+15550100", chat_type="dm", user_id="+15550101", user_name=name,
                           shared_session=True)
    prompts = [build_session_context_prompt(build_session_context(s, GatewayConfig()), redact_pii=True)
               for s in (source, dataclasses.replace(source, shared_session=False))]
    group, alone = (p.partition("**Source:** ")[2].splitlines()[0] for p in prompts)
    assert "group DM: " in group and "DM with" not in group and f"DM with {shown}" in alone
    assert "Multi-user" in prompts[0] and "Dana" not in prompts[0]
    assert "+1555010" not in "".join(prompts)


@pytest.mark.parametrize("senders, label", [
    ([("U1", "Dana"), ("U2", None)], "[Dana and U2] hi"),
    ([("U1", "Dana"), (None, "Lee")], "[Dana and Lee] hi"),
    ([(None, "Dana"), (None, "Lee")], "[Dana and Lee] hi"),
    ([("U1", "Dana"), (None, None)], "[Dana and an unknown sender] hi")])
def test_the_label_of_a_batch_names_a_sender_without_a_name_or_an_id(senders, label):
    event = _event("hi", GROUP_DM)
    event._senders = tuple(senders)
    assert inbound_record.label_sender(GatewayConfig(), event, GROUP_DM, "hi") == label


