"""A route that refuses a request far below its believed window hands the turn over once (t_8a1c8709).

Measured 2026-12-30: claude-duet answered 400 context_length_exceeded to a ~242k-token request against a
believed 1M window on 17 turns in a row. Every turn ran one 30-60 s compression that removed nothing and
then ended with "rejected this request as too large", with nine fallbacks configured and none tried.

Every test drives ``run_conversation``; only the wire, the compressor and the client factory are stubs.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from agent import context_ceilings
from run_agent import AIAgent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

WINDOW = 1_000_000
PRIMARY = ("prov-a", "big-model")
BACKUP = ("prov-b", "other-model")
CHAIN = [{"provider": BACKUP[0], "model": BACKUP[1]}]
EXPLICIT = {"type": "invalid_request_error", "code": "context_length_exceeded", "message": "prompt is too long"}
REFUSAL_LINE = "prov-a/big-model refused this conversation as too large; prov-b/other-model answered."
VAGUE = {"type": "invalid_request_error", "message": "prompt is too long"}


@pytest.fixture(autouse=True)
def _fresh_memory():
    context_ceilings.clear()
    yield
    context_ceilings.clear()


def _history(tokens: int) -> list:
    """Alternating rows the rough estimator prices at about ``tokens``."""
    text = "word " * (tokens * 35 // 10 // 5 // 10)
    return [{"role": role, "content": text} for _ in range(5) for role in ("user", "assistant")]


class Rig:
    """The wire (``refuses`` decides per route and message count) and the compressor, with a call log."""

    def __init__(self, refuses, *, error=EXPLICIT, compress=None, reply="served by {}"):
        self.refuses, self.error, self.calls, self.reply = refuses, error, [], reply
        self.windows = {}  # model -> known context window; WINDOW when absent
        self.compress = MagicMock(side_effect=compress or (lambda msgs, sysmsg, **_: (msgs, sysmsg)))

    def serve(self, agent, kwargs):
        route = (agent.provider, agent.model)
        self.calls.append(route)
        refused = self.refuses(route, len(kwargs["messages"]))
        if refused:
            error = refused if isinstance(refused, dict) else self.error
            request = httpx.Request("POST", "https://relay.example/v1/chat/completions")
            raise openai.BadRequestError(
                f"Error code: 400 - {{'error': {error}}}", body=error,
                response=httpx.Response(400, request=request, json={"error": error}))
        message = SimpleNamespace(content=self.reply.replace("{}", route[0]), tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               model=route[1], usage=None)

    def agent(self, chain=CHAIN, session_id="s-refused"):
        with patch("tools.schemas.get_tool_definitions", return_value=[]), \
             patch("run_agent.check_toolset_requirements", return_value={}), \
             patch("agent.context_compressor.get_model_context_length", return_value=WINDOW), \
             patch("run_agent.OpenAI", return_value=MagicMock()):
            agent = AIAgent(
                api_key="k-abcdef123456", base_url="https://prov-a.example/v1", provider=PRIMARY[0], model=PRIMARY[1],
                quiet_mode=True, skip_context_files=True, skip_memory=True, session_id=session_id,
                fallback_model=[dict(entry) for entry in chain])
        agent.client = MagicMock()
        return agent

    def turn(self, agent, history):
        def _resolve(provider, model=None, **_):
            client = MagicMock(api_key="k-abcdef123456", _custom_headers=None, default_headers=None)
            client.base_url = f"https://{provider}.example/v1"
            return client, model

        with patch.object(agent, "_interruptible_api_call", side_effect=lambda kw: self.serve(agent, kw)), \
             patch.object(agent, "_interruptible_streaming_api_call", side_effect=lambda kw, **_: self.serve(agent, kw)), \
             patch.object(agent, "_compress_context", self.compress), \
             patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"), \
             patch.object(agent, "_cleanup_task_resources"), \
             patch("run_agent.OpenAI", return_value=MagicMock()), \
             patch("agent.turn_interrupt_exit.COMPRESSION_RETRY_PAUSE_S", 0.0), \
             patch("agent.auxiliary_client.resolve_provider_client", side_effect=_resolve), \
             patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m), \
             patch("agent.model_metadata.get_model_context_length",
                   side_effect=lambda model, *_, **__: self.windows.get(model, WINDOW)):
            return agent.run_conversation("next question", conversation_history=history)


def _primary_refuses(route, _count):
    return route == PRIMARY


@pytest.mark.parametrize("error", [EXPLICIT, VAGUE], ids=["explicit-code", "wording-only"])
def test_the_turn_is_answered_by_the_fallback_after_one_compression(error):
    rig = Rig(_primary_refuses, error=error)
    result = rig.turn(rig.agent(), _history(250_000))
    assert result["final_response"] == f"served by prov-b\n\n{REFUSAL_LINE}"
    assert rig.calls == [PRIMARY, BACKUP]
    assert rig.compress.call_count == 1
    assert result["messages"][-1]["content"] == "served by prov-b"  # the line is delivery text, not history


@pytest.mark.parametrize("platform,reply", [("subagent", "served"), ("discord", "NO_REPLY"), ("discord", "ok\n[SILENT]")])
def test_the_line_is_not_added_to_a_machine_read_or_silent_reply(platform, reply):
    from agent.fallback_notice import name_context_refusal

    agent = SimpleNamespace(platform=platform, provider=BACKUP[0], model=BACKUP[1], _context_refusal_route=PRIMARY)
    result = {"completed": True, "final_response": reply}
    name_context_refusal(agent, result)
    assert result["final_response"] == reply


def test_a_compression_that_shrinks_but_is_refused_again_also_falls_back():
    rig = Rig(_primary_refuses, compress=lambda msgs, sysmsg, **_: (msgs[4:], sysmsg))
    result = rig.turn(rig.agent(), _history(250_000))
    assert result["final_response"].startswith("served by prov-b")
    assert rig.calls == [PRIMARY, PRIMARY, BACKUP] and rig.compress.call_count == 1


@pytest.mark.parametrize("rebuilt", [False, True], ids=["cached-agent", "rebuilt-agent"])
def test_the_next_turn_goes_straight_to_the_fallback(rebuilt):
    rig = Rig(_primary_refuses)
    agent = rig.agent()
    rig.turn(agent, _history(250_000))
    rig.calls.clear()
    rig.compress.reset_mock()
    result = rig.turn(rig.agent() if rebuilt else agent, _history(250_000))
    assert result["final_response"] == "served by prov-b"
    assert rig.calls == [BACKUP]
    rig.compress.assert_not_called()


def test_the_memory_is_per_conversation_and_ends_with_a_model_pick():
    from agent.fallback_wiring import close_episodes_for_user_route

    rig = Rig(_primary_refuses)
    rig.turn(rig.agent(), _history(250_000))
    rig.refuses = lambda *_: False
    assert rig.turn(rig.agent(session_id="s-other"), _history(1_000))["final_response"] == "served by prov-a"
    assert rig.turn(rig.agent(), _history(1_000))["final_response"] == "served by prov-b"
    close_episodes_for_user_route("s-refused")  # what /model runs
    assert rig.turn(rig.agent(), _history(1_000))["final_response"] == "served by prov-a"


@pytest.mark.parametrize("kept_rows,refused", [(10, True), (4, False)], ids=["removed-nothing", "shrank"])
def test_only_a_compaction_that_shrinks_reopens_the_pinned_route(kept_rows, refused):
    agent = Rig(_primary_refuses).agent()
    context_ceilings.remember_refusal("s-refused", *PRIMARY)
    with patch("agent.conversation_compression.compress_context",
               side_effect=lambda _agent, msgs, sysmsg, **_: (list(msgs[-kept_rows:]), sysmsg)), \
         patch("agent.conversation_compression.resolve_context_compression_timeouts", return_value=(0, 0)):
        agent._compress_context(_history(1_000), "sys")
    assert context_ceilings.refused("s-refused", *PRIMARY) is refused


def test_a_real_overflow_still_compresses_and_retries_the_same_route():
    rig = Rig(lambda route, count: route == PRIMARY and count > 8,
              compress=lambda msgs, sysmsg, **_: (msgs[-3:], sysmsg))
    agent = rig.agent()
    agent.context_compressor.threshold_tokens = 2 * WINDOW  # the provider, not the preflight, finds it
    with patch("agent.turn_context_compaction.run_turn_start_compaction", side_effect=_no_turn_start_compaction):
        result = rig.turn(agent, _history(1_050_000))
    assert result["final_response"] == "served by prov-a"
    assert rig.calls == [PRIMARY, PRIMARY] and rig.compress.call_count == 1


def _no_turn_start_compaction(_agent, **kw):
    from agent.turn_context_compaction import CompactionOutcome

    return CompactionOutcome(**{k: kw[k] for k in (
        "messages", "active_system_prompt", "conversation_history", "current_turn_user_idx")})


@pytest.mark.parametrize("error", [EXPLICIT, VAGUE], ids=["explicit-code", "wording-only"])
def test_without_a_fallback_the_turn_ends_after_one_compression(error):
    rig = Rig(_primary_refuses, error=error, compress=lambda msgs, sysmsg, **_: (msgs[2:], sysmsg))
    result = rig.turn(rig.agent(chain=[]), _history(250_000))
    text = result["final_response"]
    assert rig.compress.call_count == 1 and result["failed"] is True
    assert "real limit is lower than the 1,000,000-token window" in text
    assert "/model" in text and "/compress" in text and "/retry" not in text
    assert "compression_exhausted" not in result  # the gateway would reset the session


def test_one_compression_per_turn_when_the_fallback_refuses_too():
    rig = Rig(lambda *_: True)
    result = rig.turn(rig.agent(), _history(250_000))
    assert result["failed"] is True and rig.calls == [PRIMARY, BACKUP]
    assert rig.compress.call_count == 1


def test_a_chain_walked_to_its_end_is_open_again_on_the_next_turn():
    """The pinned route is held off with no expiry, so the next turn may not start with a spent chain."""
    last = {"provider": "prov-c", "model": "third-model"}
    rig = Rig(lambda route, _: route in (PRIMARY, BACKUP))
    agent = rig.agent(chain=[*CHAIN, last])
    assert rig.turn(agent, _history(250_000))["final_response"].startswith("served by prov-c")
    rig.refuses = lambda route, _: route != BACKUP
    assert rig.turn(agent, _history(1_000))["final_response"] == "served by prov-b"
    assert PRIMARY not in rig.calls[3:]


MEASURED = {"type": "invalid_request_error", "code": "context_length_exceeded",
            "message": "prompt is too long: 250000 tokens > 128000 maximum"}


@pytest.mark.parametrize("third,expected", [(True, "served by prov-c"), (False, None)], ids=["next-serves", "none-left"])
def test_a_fallback_that_is_really_too_small_never_resets_the_session(third, expected):
    chain = [*CHAIN, {"provider": "prov-c", "model": "third-model"}] if third else CHAIN
    rig = Rig(lambda route, _: route == PRIMARY or (route == BACKUP and MEASURED))
    result = rig.turn(rig.agent(chain=chain), _history(250_000))
    assert "compression_exhausted" not in result
    if expected:
        assert result["final_response"].startswith(expected)
        # The backup is asked twice: once more after its quoted 128,000 limit is learned.
        assert rig.calls == [PRIMARY, BACKUP, BACKUP, ("prov-c", "third-model")]


THIRD = ("prov-c", "third-model")
RECEIVED = {"type": "invalid_request_error", "code": "context_length_exceeded",
            "message": "prompt is too long (received 250000 input tokens)"}


@pytest.mark.parametrize("shrinks", [False, True], ids=["removed-nothing", "shrank"])
@pytest.mark.parametrize("third", [True, False], ids=["next-serves", "none-left"])
@pytest.mark.parametrize("agent_is", ["cached", "rebuilt", "restarted"])
def test_an_overflow_on_a_resumed_fallback_never_resets_the_session(agent_is, third, shrinks):
    """The handoff was made in an EARLIER turn; the fallback states its own count, so the refusal is explained."""
    chain = [*CHAIN, {"provider": THIRD[0], "model": THIRD[1]}] if third else CHAIN
    rig = Rig(_primary_refuses)
    agent = rig.agent(chain=chain)
    assert rig.turn(agent, _history(200_000))["final_response"].startswith("served by prov-b")
    rig.calls.clear()
    rig.refuses = lambda route, _: route == PRIMARY or (route == BACKUP and RECEIVED)

    def _shrinking_pass(msgs, sysmsg, **_):
        context_ceilings.forget_refusals("s-refused")  # what the real facade does on a token cut
        return msgs[2:], sysmsg

    if shrinks:
        rig.compress.side_effect = _shrinking_pass
    if agent_is == "restarted":  # a new process: the memory is gone, so the turn starts on the pinned route
        context_ceilings.clear()
    result = rig.turn(agent if agent_is == "cached" else rig.agent(chain=chain), _history(250_000))
    assert "compression_exhausted" not in result, result  # the gateway would reset the session
    assert rig.calls[0] == (PRIMARY if agent_is == "restarted" else BACKUP)
    if third:
        assert result["final_response"].startswith("served by prov-c") and rig.calls[-1] == THIRD
    else:
        assert result["failed"] is True and "real limit is lower than" in result["final_response"]


def _resumed_on_a_small_backup(third, agent_is="cached", third_window=WINDOW):
    """Turn 1 left the pinned route for a 128k backup that answered; the rig is ready for a larger turn 2."""
    chain = [*CHAIN, {"provider": THIRD[0], "model": THIRD[1]}] if third else CHAIN
    rig = Rig(_primary_refuses)
    rig.windows = {BACKUP[1]: 128_000, THIRD[1]: third_window}
    agent = rig.agent(chain=chain)
    assert rig.turn(agent, _history(40_000))["final_response"].startswith("served by prov-b")
    rig.calls.clear()
    rig.compress.reset_mock()
    agent = agent if agent_is == "cached" else rig.agent(chain=chain)
    # Real usage was read on the earlier turn, so the local estimate is trusted, not deferred.
    agent.context_compressor.should_defer_preflight_to_real_usage = lambda _tokens: False
    return rig, agent


def _timed_out_pass(agent):
    from agent.conversation_compression import mark_context_compression_timed_out

    def _pass(msgs, sysmsg, **_):
        mark_context_compression_timed_out(agent)
        return msgs, sysmsg
    return _pass


def _assert_kept(result):
    """What the gateway reads: no session reset, and the user's message is not dropped as an overflow."""
    from gateway.run_turn_context_overflow import is_context_overflow_failure_result

    assert result["failed"] is True and "compression_exhausted" not in result, result
    assert not is_context_overflow_failure_result(result, 10)
    assert "your history is kept" in result["final_response"]


@pytest.mark.parametrize("timed_out", [False, True], ids=["removed-nothing", "timed-out"])
@pytest.mark.parametrize("third", ["serves", "too-small", None])
@pytest.mark.parametrize("agent_is", ["cached", "rebuilt"])
def test_a_turn_too_large_for_the_resumed_fallback_is_moved_before_any_call(agent_is, third, timed_out):
    """The turn-start check stops the request locally: the route's known window is smaller than the request."""
    rig, agent = _resumed_on_a_small_backup(third, agent_is, WINDOW if third == "serves" else 130_000)
    if timed_out:
        rig.compress.side_effect = _timed_out_pass(agent)
    result = rig.turn(agent, _history(250_000))
    assert rig.compress.call_count == 1
    if third == "serves":
        assert result["final_response"].startswith("served by prov-c") and rig.calls == [THIRD]
    else:
        _assert_kept(result)
        assert rig.calls == []


@pytest.mark.parametrize("third", [True, False], ids=["next-serves", "none-left"])
@pytest.mark.parametrize("end", ["timed-out", "attempts-spent"])
def test_the_check_before_a_later_call_also_moves_or_keeps(end, third):
    """The same stop inside the loop (tool results grew the turn), where the turn-start check did not fire."""
    from agent.turn_preflight import run_preflight_compression

    rig, agent = _resumed_on_a_small_backup(third)
    if end == "timed-out":
        rig.compress.side_effect = _timed_out_pass(agent)

    def _gate(agent_, v, **kw):
        if end == "attempts-spent" and agent_.provider == BACKUP[0]:  # a provider-proven overflow
            v.compression_attempts, kw["provider_overflow_preflight"] = kw["max_compression_attempts"], True
        return run_preflight_compression(agent_, v, **kw)

    with patch("agent.turn_context_compaction.run_turn_start_compaction", side_effect=_no_turn_start_compaction), \
         patch("agent.turn_preflight_gate.run_preflight_compression", side_effect=_gate):
        result = rig.turn(agent, _history(250_000))
    if third:
        assert result["final_response"].startswith("served by prov-c") and rig.calls == [THIRD]
    else:
        _assert_kept(result)
        assert rig.calls == []


FOURTH = ("prov-d", "fourth-model")


@pytest.mark.parametrize("end", ["timed-out", "attempts-spent"])
def test_a_move_inside_the_loop_skips_a_fallback_the_request_does_not_fit(end):
    """The compression budget is spent, so the next iteration would send 250k to a 130k route unchecked."""
    from agent.turn_preflight import run_preflight_compression

    rig = Rig(_primary_refuses)
    rig.windows = {BACKUP[1]: 128_000, THIRD[1]: 130_000}
    agent = rig.agent(chain=[*CHAIN, *({"provider": p, "model": m} for p, m in (THIRD, FOURTH))])
    agent.max_compression_attempts = 1
    assert rig.turn(agent, _history(40_000))["final_response"].startswith("served by prov-b")
    rig.calls.clear()
    agent.context_compressor.should_defer_preflight_to_real_usage = lambda _tokens: False
    if end == "timed-out":
        rig.compress.side_effect = _timed_out_pass(agent)

    def _gate(agent_, v, **kw):
        if end == "attempts-spent" and agent_.provider == BACKUP[0]:
            v.compression_attempts, kw["provider_overflow_preflight"] = kw["max_compression_attempts"], True
        return run_preflight_compression(agent_, v, **kw)

    with patch("agent.turn_context_compaction.run_turn_start_compaction", side_effect=_no_turn_start_compaction), \
         patch("agent.turn_preflight_gate.run_preflight_compression", side_effect=_gate):
        result = rig.turn(agent, _history(250_000))
    assert rig.calls == [FOURTH] and result["final_response"].startswith("served by prov-d")


def test_the_next_fallback_is_judged_on_the_request_it_would_get():
    """The small backup is charged for replayed reasoning that the last fallback is never sent."""
    rig, agent = _resumed_on_a_small_backup(True, third_window=128_000)
    history = _history(40_000)
    for row in history[1::2]:
        row["reasoning_content"] = "think " * 25_000
    with patch("agent.turn_context._agent_stale_thinking_on_wire", side_effect=lambda a: a.provider != THIRD[0]):
        result = rig.turn(agent, history)
    assert rig.compress.call_count == 1  # it was too large for the backup
    assert rig.calls == [THIRD] and result["final_response"].startswith("served by prov-c")


@pytest.mark.parametrize("end", ["timed-out", "attempts-spent"])
def test_a_steer_no_model_read_goes_back_to_its_queue_when_the_turn_ends_unsent(end):
    from agent.interrupt_control import SteerPart, reconcile_steer_tickets, stage_steer_row
    from agent.turn_preflight import run_preflight_compression

    rig, agent = _resumed_on_a_small_backup(None)
    if end == "timed-out":
        rig.compress.side_effect = _timed_out_pass(agent)
    row = {"role": "user", "content": "look at the other file"}

    def _gate(agent_, v, **kw):
        agent_._steer_last_drain = (row["content"], [SteerPart("t-1", row["content"])])
        stage_steer_row(agent_, row["content"], row)
        v.messages.append(row)
        if end == "attempts-spent":
            v.compression_attempts, kw["provider_overflow_preflight"] = kw["max_compression_attempts"], True
        return run_preflight_compression(agent_, v, **kw)

    with patch("agent.turn_context_compaction.run_turn_start_compaction", side_effect=_no_turn_start_compaction), \
         patch("agent.turn_preflight_gate.run_preflight_compression", side_effect=_gate):
        result = rig.turn(agent, _history(250_000))
    _assert_kept(result)
    assert rig.calls == [] and row["content"] not in [m["content"] for m in result["messages"]]
    assert reconcile_steer_tickets(agent) == {"t-1": "pending"}


def test_a_turn_too_large_for_a_route_that_never_refused_still_resets():
    """Fail-closed stays: with no refusal remembered the stop is a real exhaustion, fallback or not."""
    rig = Rig(lambda *_: False)
    agent = rig.agent()
    agent.context_compressor.should_defer_preflight_to_real_usage = lambda _tokens: False
    result = rig.turn(agent, _history(1_200_000))
    assert result["compression_exhausted"] is True and rig.calls == []


@pytest.mark.parametrize("run,footer", [("gateway-finite", False), ("in-process-quiet", False), ("interactive", True)])
def test_a_quiet_command_line_reply_stays_parseable(run, footer, monkeypatch, caplog):
    """``chat --quiet -q``: the owner runs it as a finite admission, a kanban worker in its own process."""
    from gateway.session_finite import finite_turn_scope

    rig = Rig(_primary_refuses, reply='{"ok": true}')
    agent = rig.agent()
    agent.platform = "cli"
    if run == "in-process-quiet":
        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    with finite_turn_scope({"gateway-finite": True, "in-process-quiet": None, "interactive": False}[run]), \
         caplog.at_level("WARNING", logger="agent.turn_overflow"):
        reply = rig.turn(agent, _history(250_000))["final_response"]
    assert reply == ('{"ok": true}' + (f"\n\n{REFUSAL_LINE}" if footer else ""))
    assert "moving to prov-b/other-model" in caplog.text


def test_a_pass_that_stays_over_the_local_threshold_still_reaches_the_fallback():
    """The shrunk request is over compression.threshold_tokens with the attempt budget spent."""
    rig = Rig(_primary_refuses, compress=lambda msgs, sysmsg, **_: (msgs[1:], sysmsg))
    agent = rig.agent()
    agent.context_compressor.threshold_tokens, agent.max_compression_attempts = 200_000, 1
    with patch("agent.turn_context_compaction.run_turn_start_compaction", side_effect=_no_turn_start_compaction), \
         patch.object(agent.context_compressor, "should_defer_preflight_to_real_usage", return_value=True):
        result = rig.turn(agent, _history(250_000))
    assert result["final_response"].startswith("served by prov-b"), result


def test_a_model_pick_clears_the_memory_with_the_sticky_policy_off():
    from agent.fallback_wiring import decide_rebuild_for_agent

    context_ceilings.remember_refusal("s-refused", *PRIMARY)
    with patch("agent.fallback_wiring.sticky_policy_enabled", return_value=False):
        decide_rebuild_for_agent(Rig(_primary_refuses).agent(), user_route=True)
    assert not context_ceilings.any_refusals()


def test_a_paused_compression_without_a_fallback_names_the_way_out():
    rig = Rig(_primary_refuses)
    agent = rig.agent(chain=[])

    def _paused(msgs, sysmsg, **_):
        agent._compression_blocked_transient = "cooldown:60"
        return msgs, sysmsg

    rig.compress.side_effect = _paused
    assert "/model" in rig.turn(agent, _history(250_000))["final_response"]


def test_a_paused_compression_falls_back_instead_of_deferring_the_turn():
    rig = Rig(_primary_refuses)
    agent = rig.agent()

    def _paused(msgs, sysmsg, **_):
        agent._compression_blocked_transient = "cooldown:60"
        return msgs, sysmsg

    rig.compress.side_effect = _paused
    assert rig.turn(agent, _history(250_000))["final_response"].startswith("served by prov-b")


def test_the_off_switch_ends_the_turn_on_the_refusing_route():
    from hermes_cli.config import get_config_path

    get_config_path().parent.mkdir(parents=True, exist_ok=True)
    get_config_path().write_text("fallback:\n  context_rejection_fallback: false\n", encoding="utf-8")
    rig = Rig(_primary_refuses)
    result = rig.turn(rig.agent(), _history(250_000))
    assert result["failed"] is True and rig.calls == [PRIMARY]
