"""A message steered into a running turn keeps its inbound record (t_b8fbfc54).

Live 2026-11-19 05:39 PST: Ace's Telegram voice note reached a mid-turn Apollo session as an
OUT-OF-BAND steer, and its user row carried no ``display_metadata`` at all, so the chat-buy gate
(hermes-home ``scripts/shopper-codex/chat_gate.py``) refused it. These tests drive the REAL busy
steer entry point, the REAL agent steer buffer and the REAL steer-row builder.
"""

import ast
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from gateway import inbound_record
from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.run_busy import _provenance_lock
from tests.gateway.test_inbound_record import _event, _msg, _voice_event

REPO = Path(__file__).resolve().parents[2]
ACE = "571820863"


def _agent():
    """A real AIAgent's steer surface (no __init__), as tests/agent/test_steer.py builds it."""
    from run_agent import AIAgent
    agent = object.__new__(AIAgent)
    agent._pending_steer = None
    agent._pending_steer_lock = threading.Lock()
    agent._pending_redirect = None
    agent._pending_redirect_lock = threading.Lock()
    agent._model_request_active = threading.Event()
    agent._executing_tools = False
    agent._active_children = []
    agent._active_children_lock = threading.Lock()
    agent.quiet_mode = True
    return agent


def _runner():
    runner = GatewayRunner(config=GatewayConfig())
    runner._should_echo_stt_transcripts = lambda: False
    runner._pending_event_audio_paths = lambda e: list(getattr(e, "media_urls", None) or [])
    return runner


async def _steer(runner, agent, event):
    outcome = await runner._resolve_busy_steer_or_redirect(event, "key", "steer", agent)
    assert outcome.steered, outcome


def _steer_row(agent):
    """The user row the agent writes after its next tool batch (agent_runtime_helpers)."""
    messages = [{"role": "assistant", "tool_calls": [{"id": "a"}]},
                {"role": "tool", "content": "output", "tool_call_id": "a"}]
    agent._apply_pending_steer_to_tool_results(messages, num_tool_msgs=1)
    assert messages[-1]["role"] == "user" and messages[-1].get("display_kind") == "steer", messages[-1]
    return messages[-1]


def _gate_reads(row):
    """chat_gate._telegram's own reading of a user row's record (hermes-home 19284e822a0): the words it
    classifies, or a refusal reason."""
    rec = (row.get("display_metadata") or {}).get(inbound_record.KEY)
    if not isinstance(rec, dict):
        return "telegram-unrecorded"
    ok = (str(rec.get("platform")) == "telegram" and str(rec.get("chat_id")) == ACE
          and rec.get("forwarded") is False and rec.get("merged") is not True)
    if not ok or str(rec.get("from_id")) != ACE:
        return "approval-not-from-ace"
    if rec.get("edited") is not False:
        return "approval-edited"
    if rec.get("kind") == "voice":
        tx = rec.get("transcript")
        return tx if isinstance(tx, str) and not rec.get("text") else ""
    return str(rec.get("text") or "")


@pytest.mark.asyncio
async def test_a_steered_typed_place_it_row_carries_the_record_the_gate_accepts():
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _steer(runner, agent, ev)
    row = _steer_row(agent)
    assert row["display_metadata"][inbound_record.KEY]["message_id"] == "4242"
    assert _gate_reads(row) == "place it"


@pytest.mark.asyncio
async def test_a_steered_voice_place_it_row_carries_the_gateway_transcript():
    runner, agent = _runner(), _agent()
    ev = _voice_event()
    with patch("speech.transcription.transcriber.transcribe_audio",
               lambda *a, **k: {"success": True, "transcript": "Place it.", "provider": "parakeet"}):
        await _steer(runner, agent, ev)
    row = _steer_row(agent)
    rec = row["display_metadata"][inbound_record.KEY]
    assert rec["kind"] == "voice" and rec["transcript_source"] == "parakeet"
    assert _gate_reads(row) == "Place it."


@pytest.mark.asyncio
async def test_two_messages_steered_into_one_row_are_merged_and_approve_nothing():
    runner, agent = _runner(), _agent()
    adapter, first = _event(text="place it")
    second = adapter._build_message_event(_msg("and a second one", message_id=4243), first.message_type)
    await _steer(runner, agent, first)
    await _steer(runner, agent, second)
    row = _steer_row(agent)
    assert row["display_metadata"][inbound_record.KEY]["merged"] is True
    assert _gate_reads(row) == "approval-not-from-ace"


@pytest.mark.asyncio
async def test_a_steer_that_bypassed_the_gateway_merges_the_row():
    """Kanban comment-inject / api_server call ``agent.steer`` directly: their text joins the row with no
    record of its own, so the row is not one platform message any more."""
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _steer(runner, agent, ev)
    agent.steer("a kanban comment")
    assert _steer_row(agent)["display_metadata"][inbound_record.KEY]["merged"] is True


@pytest.mark.asyncio
async def test_a_leftover_steer_carries_the_record_into_the_next_turn():
    from gateway.run_busy import leftover_steer_display_metadata, leftover_steer_is_internal
    from gateway.run_turn import _LEFTOVER_STEER_META, _leftover_steer_meta
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _steer(runner, agent, ev)
    leftover = agent._drain_pending_steer()   # turn_finalizer: arrived after the last tool batch
    meta = leftover_steer_display_metadata(agent, leftover)
    assert leftover_steer_is_internal(agent, leftover) is False
    result = {"pending_steer": leftover, _LEFTOVER_STEER_META: meta}
    assert _gate_reads({"display_metadata": _leftover_steer_meta(result, leftover)}) == "place it"
    assert _leftover_steer_meta(result, "an interrupt message") == {}
    # A follow-up already owns the next turn: the leftover is queued as an event that keeps the record.
    runner._queue_leftover_steer(leftover, ev.source, "key", display_metadata=meta)
    queued = runner._session_state("key").conversation.queued_events[-1]
    assert _gate_reads({"display_metadata": inbound_record.display_metadata(queued)}) == "place it"
    # ...and its platform message id, which the row's platform_message_id (restart dedup, telegram:<id>) reads.
    assert queued.message_id == str(ev.message_id)


def test_a_merged_leftover_steer_carries_no_platform_message_id():
    from gateway.run_turn import _leftover_steer_message_id
    rec = {"message_id": "4242", "from_id": "571820863"}
    assert _leftover_steer_message_id({inbound_record.KEY: rec}) == "4242"
    assert _leftover_steer_message_id({inbound_record.KEY: {**rec, "merged": True}}) is None
    assert _leftover_steer_message_id({}) is None


def test_an_internal_or_unrecorded_steer_row_has_no_record():
    agent = _agent()
    agent.steer("plain cli steer")
    assert "display_metadata" not in _steer_row(agent)


# -- t_a93e8c07: a correction while the model writes, and a message a command turns into a turn of its own ----------

async def _redirect(runner, agent, event):
    agent._supports_active_turn_redirect = True
    agent._interrupt_requested, agent._interrupt_message = False, None
    agent._model_request_active.set()
    outcome = await runner._resolve_busy_steer_or_redirect(event, "key", "interrupt", agent)
    assert outcome.redirected, outcome


def _correction_row(agent):
    """The user row the agent writes when it applies the redirect (``begin_iteration``)."""
    from agent.conversation_loop import _apply_active_turn_redirect
    agent._strip_think_blocks = lambda text: text
    messages = [{"role": "user", "content": "go"}]
    _apply_active_turn_redirect(agent, messages, agent._drain_pending_redirect())
    assert messages[-1]["role"] == "user" and "display_kind" not in messages[-1], messages[-1]
    return messages[-1]


@pytest.mark.asyncio
async def test_a_redirect_while_the_model_writes_keeps_the_record():
    """Live 2026-12-29 05:21, ACE-AI: "you have my approval for the restart" (msg 4617) was stored without one."""
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _redirect(runner, agent, ev)
    row = _correction_row(agent)
    assert row["display_metadata"][inbound_record.KEY]["message_id"] == "4242"
    assert _gate_reads(row) == "place it"


@pytest.mark.asyncio
async def test_two_redirects_in_one_correction_row_are_merged_and_approve_nothing():
    runner, agent = _runner(), _agent()
    adapter, first = _event(text="place it")
    await _redirect(runner, agent, first)
    second = adapter._build_message_event(_msg("and a second one", message_id=4243), first.message_type)
    assert runner._try_agent_verb(agent, "redirect", second.text, "key", event=second)
    assert _gate_reads(_correction_row(agent)) == "approval-not-from-ace"


@pytest.mark.asyncio
async def test_text_that_joins_a_redirect_past_the_gateway_merges_it_and_alone_has_no_record():
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _redirect(runner, agent, ev)
    assert agent.redirect("place it")   # no platform message: a client, a kanban comment
    assert _gate_reads(_correction_row(agent)) == "approval-not-from-ace"
    agent._interrupt_requested = False
    assert agent.redirect("place it")
    assert "display_metadata" not in _correction_row(agent)


@pytest.mark.asyncio
async def test_a_redirect_the_turn_could_not_apply_comes_back_with_its_record():
    from agent.turn_iteration_prep import apply_retry_restarts
    from agent.turn_retry_state import TurnRetryState
    from gateway.run_busy import leftover_steer_display_metadata
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _redirect(runner, agent, ev)
    retry = TurnRetryState()
    retry.restart_with_redirected_messages = True
    verdict = apply_retry_restarts(
        agent, _retry=retry, response=None, interrupted=False, messages=[], conversation_history=[],
        user_message="hi", api_kwargs={}, current_turn_user_idx=0, final_response=None, retry_count=0, max_retries=3,
        api_call_count=1, restart_count=3, length_continue_retries=0, _preflight_compression_blocked=True,
        _turn_exit_reason="unknown")
    assert verdict.action == "break"
    leftover = agent._drain_pending_steer()
    assert _gate_reads({"display_metadata": leftover_steer_display_metadata(agent, leftover)}) == "place it"


def _busy(monkeypatch, runner):
    from types import SimpleNamespace
    adapter = SimpleNamespace(_pending_messages={})
    monkeypatch.setattr(runner, "_delivery_adapter_for", lambda source: adapter)
    monkeypatch.setattr(runner, "_adapter_and_key_for", lambda event: (adapter, "key"))
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("path,text", [("queue", "/queue place it"), ("steer", "/steer place it"),
                                       ("goal", "/goal place it")])
async def test_the_turn_a_command_makes_of_a_message_keeps_the_record(monkeypatch, path, text):
    """Live 2026-12-29 04:27, Studio: "/queue catch up and ang loop" (msg 55503) was stored without one."""
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs
    from gateway.platforms.event import MessageEvent
    runner = _runner()
    adapter = _busy(monkeypatch, runner)
    _, ev = _event(text=text)
    if path == "queue":
        await runner._busy_queue_command(ev, "key", ev.source)
    elif path == "steer":   # no agent to steer yet: it becomes the next turn
        await runner._busy_steer_command(ev, "key", ev.source)
    else:
        runner._enqueue_goal_turn(ev, "place it", label="kickoff", kickoff=True)
    turn = adapter._pending_messages["key"]
    assert turn.text == "place it" and turn.message_id == "4242"
    # ...and once more after a restart, which spools the queued turn.
    fields, bad = event_fields(turn)
    assert bad is None
    for event in (turn, MessageEvent(text=turn.text, source=turn.source, **event_kwargs(fields))):
        assert inbound_record.display_metadata(event) == inbound_record.display_metadata(ev)
        # The words are the message as sent, so a gate that wants exactly "place it" does not read one here.
        assert _gate_reads({"display_metadata": inbound_record.display_metadata(event)}) == text


@pytest.mark.asyncio
async def test_a_queued_forward_or_batch_still_approves_nothing(monkeypatch):
    from types import SimpleNamespace
    runner = _runner()
    adapter = _busy(monkeypatch, runner)
    _, forward = _event(text="/queue place it", forward_origin=SimpleNamespace(type="user"))
    _, batch = _event(text="/queue place it")
    inbound_record.mark_merged(batch, forward)
    for ev in (forward, batch):
        adapter._pending_messages.clear()
        await runner._busy_queue_command(ev, "key", ev.source)
        meta = inbound_record.display_metadata(adapter._pending_messages["key"])
        assert _gate_reads({"display_metadata": meta}) == "approval-not-from-ace"


@pytest.mark.asyncio
async def test_an_unread_steer_a_restart_spools_keeps_the_record():
    """Nothing else is queued, so the draining gateway spools the leftover as bare text, not as an event."""
    from types import SimpleNamespace
    from gateway.fork_ext import restart_followups
    from gateway.run_busy import leftover_steer_display_metadata
    runner, agent = _runner(), _agent()
    _, ev = _event(text="place it")
    await _steer(runner, agent, ev)
    leftover = agent._drain_pending_steer()
    result = {"final_response": "ok", "pending_steer": leftover,
              "_pending_steer_display_metadata": leftover_steer_display_metadata(agent, leftover)}
    adapter = SimpleNamespace(_pending_messages={}, get_pending_message=lambda key: None)
    runner._draining = True
    assert await runner._run_agent_drain_pending(result, adapter, ev.source, "key") == (None, None)
    [record] = restart_followups.take_followups()[0]  # the real spool: what the next boot reads
    replayed = restart_followups.event_kwargs(record["event"])
    from gateway.platforms.event import MessageEvent
    turn = MessageEvent(text=record["text"], source=ev.source, **replayed)
    assert _gate_reads({"display_metadata": inbound_record.display_metadata(turn)}) == "place it"
    assert turn.message_id == "4242"


@pytest.mark.asyncio
@pytest.mark.parametrize("staged", [True, False], ids=["taken-back", "still-buffered"])
@pytest.mark.parametrize("transfer", ["a queued prompt", "place it"], ids=["other-text", "same-text"])
@pytest.mark.parametrize("transfer_first", [False, True])
async def test_a_steer_an_overflow_exit_returns_keeps_its_record_without_the_transfer(
        tmp_path, staged, transfer, transfer_first):
    """The person's steer shared the buffer (or one drained row) with a ticketed transfer. The exit hands back only
    the steer: it is one message again, with its own record, through the restart spool (Prism f0aee470b29a)."""
    from types import SimpleNamespace
    from agent.voice_turn_route import spoken_steer_row
    from gateway.fork_ext import restart_followups
    from gateway.platforms.event import MessageEvent
    from gateway.run_busy import leftover_steer_display_metadata
    from tests.agent.test_steer_interrupted_tool_drain import _agent as _db_agent, _end_on_overflow
    from hermes_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    try:
        runner, agent = _runner(), _db_agent(db)
        _, ev = _event(text="place it")
        if transfer_first:
            _provenance_lock(agent)  # an earlier steer of this agent installed the wrappers
            agent.steer(transfer, ticket="adm-1")
        await _steer(runner, agent, ev)
        if not transfer_first:
            agent.steer(transfer, ticket="adm-1")
        messages = [{"role": "user", "content": "start"}]
        if staged:
            messages.append(spoken_steer_row(agent, agent._drain_pending_steer()))
        result = _end_on_overflow(agent, messages, "summary-cooldown").result
        assert result["pending_steer"].endswith("\n\nplace it") and "queued prompt" not in result["pending_steer"]
        result["_pending_steer_display_metadata"] = leftover_steer_display_metadata(agent, result["pending_steer"])
        adapter = SimpleNamespace(_pending_messages={}, get_pending_message=lambda key: None)
        runner._draining = True
        assert await runner._run_agent_drain_pending(result, adapter, ev.source, "key") == (None, None)
        [record] = restart_followups.take_followups()[0]
        turn = MessageEvent(text=record["text"], source=ev.source, **restart_followups.event_kwargs(record["event"]))
        assert _gate_reads({"display_metadata": inbound_record.display_metadata(turn)}) == "place it"
        assert turn.message_id == "4242"
        assert agent.withdraw_steer("adm-1") is True
    finally:
        db.close()


# -- the choke point: every writer of a steer-derived user row passes the source of the record -------------------

_WRITERS = {  # callee -> the keyword that carries the record; a literal None is allowed only where noted
    "steer_user_row": "agent",
    "_steer_running_agent": "event",
    "steer_with_provenance": "event",
    "_queue_leftover_steer": "display_metadata",
}


_ROOTS = ("agent", "gateway", "plugins", "tools", "tui_gateway", "hermes_cli", "acp_adapter")


def _sources():
    yield from sorted(REPO.glob("*.py"))
    for root in _ROOTS:
        yield from sorted((REPO / root).glob("**/*.py"))


def _naming(name):
    """``(rel, text)`` of each source whose text spells ``name``. Only those are parsed: a call,
    an import or a ``getattr`` literal of ``name`` spells it out (a string assembled from pieces
    does not, and neither scan was written to chase one). Parsing all ~2,300 sources, twice per
    case, ran each case past the 60 s wall under CI load (t_14e8da2e; 40 CPU-s a pass on ci-box)."""
    for path in _sources():
        rel = path.relative_to(REPO).as_posix()
        if "/node_modules/" in rel:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if name in text:
            yield rel, text


def _calls(name):
    import warnings
    for rel, text in _naming(name):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                callee = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if callee == name:
                    yield rel, node


def _imports_and_getattrs(name):
    import warnings
    for rel, text in _naming(name):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.ImportFrom, ast.Import)) and any(
                    a.name == name and a.asname not in (None, name) for a in node.names):
                yield rel, node
            elif (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "getattr" and len(node.args) > 1
                  and isinstance(node.args[1], ast.Constant) and node.args[1].value == name):
                yield rel, node


@pytest.mark.parametrize("callee,keyword", sorted(_WRITERS.items()))
def test_every_steer_row_writer_passes_the_record_source(callee, keyword):
    """A new caller must hand the record's source through (never a literal None in production): the steer
    row is the only user row the agent writes from a platform message on its own (t_b8fbfc54)."""
    found, bad = [], []
    for rel, node in _calls(callee):
        found.append(rel)
        kw = next((k for k in node.keywords if k.arg == keyword), None)
        if kw is None or (isinstance(kw.value, ast.Constant) and kw.value.value is None):
            bad.append(f"{rel}:{node.lineno}")
    assert found, f"no production caller of {callee} found; update _WRITERS"
    # A call through an alias (``import ... as x``) or getattr would escape the name match above.
    aliased = [rel for rel, node in _imports_and_getattrs(callee)]
    assert not aliased, f"{callee} reached through an alias or getattr (the ratchet cannot see it): {aliased}"
    assert not bad, f"{callee} called without {keyword}=<record source>: {bad}"
