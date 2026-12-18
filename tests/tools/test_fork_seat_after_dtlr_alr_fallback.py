"""t_39b72ebe COUNTER TEST (measure only): a fork refused ``seat_known`` on claude-alr right after a
claude-dtlr -> claude-alr fallback, while the same session was served on claude-alr seconds earlier.

The six Studio log sequences (12-16 17:52 .. 12-17 07:44 PT) each read:
  1. the previous turn served on claude-alr (claude-opus-5-5, the fallback while Fable was capped);
  2. ``conversation turn: ... model=claude-fable-5-2 provider=claude-dtlr``;
  3. ``capacity 503 on claude-dtlr: budget exhausted after 0s / 3 attempt(s)``;
  4. ``Fallback to claude-alr/claude-opus-5-5: attached fallback credential pool``;
  5. ``boomerang.fork_ineligible reason=seat_known ... lane=claude-alr`` BEFORE that turn's first call;
  6. ``API call #1 ... provider=claude-alr`` served.

Everything that decides the outcome is production code: ``run_conversation`` (dtlr 503 ->
``_try_activate_fallback`` -> alr), the non-streaming dispatcher's pool-header capture and
``_record_successful_api_call`` -> ``note_main_turn_served_by`` (the ONE seat writer), the gateway's
``_run_agent_evict_on_fallback`` predicate, the wake's ``_busy_fork_parent`` cut, and
``_build_child_agent`` -> ``fork_eligible`` -> ``refuse_fork``. Only the wire is replaced: the dtlr
OpenAI client raises the relay's 503 and the Anthropic SDK call answers 200 with the relay's
``x-pool-served-by`` header through the dispatcher's own ``on_response`` callback.

The test PRINTS what ``last_served_by`` reads at each moment, on which object, and which lane and
seat the fork check was asked about.
"""
from __future__ import annotations

import copy
import logging
import threading
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from run_agent import AIAgent
from tools import delegate_tool as dt
from tools import delegate_tool_fork as fork

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

SID = "20261202_071512_3c2cede9"   # one of the four measured parents
DTLR_URL = "http://127.0.0.1:18816/v1"   # the dtlr face in the 07:44:52 log line
ALR_URL = "http://127.0.0.1:18810/anthropic"
SEAT = "sub-vps-16"
FABLE, OPUS = "claude-fable-5-2", "claude-opus-5-5"
CHAIN = [{"provider": "claude-alr", "model": OPUS, "base_url": ALR_URL}]
_TOOLS = [{"type": "function", "function": {"name": n, "description": f"{n} tool",
                                            "parameters": {"type": "object", "properties": {}}}}
          for n in ("read_file", "terminal")]
_503 = ("no eligible sub for the requested model claude-fable-5-2; this model's budget is capped on every "
        "subscription while other models are unaffected")


class DtlrCapacity503(Exception):
    """The SDK error the loop saw at 07:44:52 (relay 503, retry_after=908: lane exhausted at once)."""

    def __init__(self):
        super().__init__(f"Error code: 503 - {{'error': \"{_503}\"}}")
        self.status_code = 503
        self.body = {"error": _503}
        self.response = SimpleNamespace(status_code=503, headers={"retry-after": "908"}, json=lambda: self.body)


def _alr_message(text):
    usage = SimpleNamespace(input_tokens=10, output_tokens=2, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0, cache_creation=None)
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                           stop_sequence=None, model=OPUS, usage=usage, id="msg_test", role="assistant",
                           type="message")


def _new_agent():
    """What the gateway's ``_build_fresh_agent`` constructs for this session: primary dtlr/Fable, alr/Opus chain."""
    with ExitStack() as stack:
        stack.enter_context(patch("model_tools.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
        stack.enter_context(patch("model_tools.check_toolset_requirements", return_value={}))
        stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))
        agent = AIAgent(api_key="dtlr-key", base_url=DTLR_URL, provider="claude-dtlr", model=FABLE,
                        api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
                        session_id=SID, fallback_model=copy.deepcopy(CHAIN))
    agent._disable_streaming = True   # the non-streaming dispatcher (the seat writer is shared with the stream path)
    agent._cache_ttl = "1h"
    agent.save_trajectories = False
    return agent


def _turn(agent, text, history, *, before_first_alr_call=None):
    """One real ``run_conversation`` turn: dtlr answers 503, the fallback alr answers 200 + x-pool-served-by.

    ``before_first_alr_call(agent)`` runs when the turn's first alr request is on the wire and not yet
    answered (log step 5 sits between steps 4 and 6)."""
    alr_calls = []

    def dtlr_client(*_a, **_k):
        client = MagicMock()
        client.chat.completions.create.side_effect = DtlrCapacity503()
        client.chat.completions.with_raw_response.create.side_effect = DtlrCapacity503()
        return client

    def alr_wire(client, api_kwargs, *, on_response=None, **_kw):
        alr_calls.append(agent.provider)
        if len(alr_calls) == 1 and before_first_alr_call is not None:
            before_first_alr_call(agent)
        req = httpx.Request("POST", ALR_URL + "/v1/messages")
        if on_response is not None:
            on_response(httpx.Response(200, headers={"x-pool-served-by": SEAT}, request=req))
        return _alr_message(f"reply to {text[:20]}")

    fb_client = MagicMock()
    fb_client.api_key, fb_client.base_url = "alr-key", ALR_URL
    fb_client._custom_headers = fb_client.default_headers = None
    with ExitStack() as stack:
        stack.enter_context(patch("model_tools.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
        stack.enter_context(patch("model_tools.check_toolset_requirements", return_value={}))
        stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))
        stack.enter_context(patch.object(agent, "_create_request_openai_client", side_effect=dtlr_client))
        stack.enter_context(patch("agent.anthropic_adapter.create_anthropic_message", side_effect=alr_wire))
        stack.enter_context(patch("agent.auxiliary_client.resolve_provider_client",
                                  side_effect=lambda provider, model=None, **kw: (fb_client, model)))
        stack.enter_context(patch("hermes_cli.model_normalize.normalize_model_for_provider",
                                  side_effect=lambda m, _p: m))
        stack.enter_context(patch("agent.model_metadata.get_model_context_length", return_value=200000))
        stack.enter_context(patch("agent.retry_utils.jittered_backoff", return_value=0.0))
        stack.enter_context(patch.object(agent, "_persist_session"))
        stack.enter_context(patch.object(agent, "_save_trajectory"))
        stack.enter_context(patch.object(agent, "_cleanup_task_resources"))
        result = agent.run_conversation(text, conversation_history=history)
    return result, alr_calls


def _gateway_evicts_after(agent):
    """The gateway's own post-turn predicate (``_run_agent_evict_on_fallback``) for this agent."""
    from gateway.run import GatewayRunner

    evicted = []
    runner = SimpleNamespace(_evict_cached_agent=evicted.append, _session_model_override=lambda _k: None)
    runner._is_intentional_model_switch = GatewayRunner._is_intentional_model_switch.__get__(runner)
    turn_ctx = SimpleNamespace(session_key="agent:main:discord:thread:1", agent_holder=[agent],
                               result_holder=[{"final_response": "ok"}])
    with patch("gateway.run._resolve_gateway_model", return_value=FABLE):
        GatewayRunner._run_agent_evict_on_fallback(runner, turn_ctx)
    return bool(evicted)


def _wake_fork(live_parent, asked):
    """The boomerang wake on a busy parent (``resolve_parent`` -> ``_busy_fork_parent``), then the child
    build (``_build_child_agent``, inherit_mode=fork). Runs on its own thread like the wake. Returns
    (refusal reason or None, the view the check read)."""
    from gateway.kanban_boomerang_wake import _busy_fork_parent

    out = {}

    def run():
        view = out["view"] = _busy_fork_parent(live_parent)
        try:
            with ExitStack() as stack:
                stack.enter_context(patch("model_tools.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
                stack.enter_context(patch("model_tools.check_toolset_requirements", return_value={}))
                stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))
                stack.enter_context(patch("tools.delegate_tool._load_config",
                                          return_value={"model": "w", "fallback_providers": []}))
                dt._build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                      max_iterations=4, task_count=1, parent_agent=view,
                                      inherit_mode="fork", inherit_parent_route=True)
            out["refused"] = None
        except (fork.ForkRefused, fork.LiveParentForkRefused) as exc:
            out["refused"] = str(exc)
        except Exception as exc:   # a non-refusal failure after eligibility passed: not this question
            out["refused"] = None
            out["other"] = repr(exc)

    real = fork.fork_eligible

    def spy(parent, rt, cfg, **kw):
        res = real(parent, rt, cfg, **kw)
        asked.append({"object": f"{type(parent).__name__}@{id(parent):x}", "lane": getattr(parent, "provider", None),
                      "model": getattr(parent, "model", None), "seat": getattr(parent, "last_served_by", None),
                      "child_lane": rt.get("provider"), "result": res})
        return res

    with patch.object(fork, "fork_eligible", spy):
        th = threading.Thread(target=run, name="wake-fork")
        th.start()
        th.join(60)
    assert not th.is_alive(), "wake fork thread hung"
    return out.get("refused"), out.get("view"), out.get("other")


def _say(label, obj):
    print(f"[t_39b72ebe] {label}: object={type(obj).__name__}@{id(obj):x} provider={getattr(obj, 'provider', None)} "
          f"model={getattr(obj, 'model', None)} last_served_by={getattr(obj, 'last_served_by', None)!r}")


def test_fork_after_dtlr_to_alr_fallback_reads_the_seat(caplog):
    """The six log sequences, end to end. MAIN: refused seat_known (the measured refusal)."""
    caplog.set_level(logging.INFO)

    # Turn N (the previous turn): fresh agent, dtlr 503 -> alr served with a seat.
    prev = _new_agent()
    r1, calls1 = _turn(prev, "previous turn", [])
    assert calls1 and prev.provider == "claude-alr" and prev.model == OPUS
    _say("moment 1, after the previous turn's served alr call (previous turn's agent)", prev)
    history = r1["messages"]

    evicts = _gateway_evicts_after(prev)
    print(f"[t_39b72ebe] gateway _run_agent_evict_on_fallback after the previous turn: evicted={evicts} "
          f"(agent.model={prev.model} != configured {FABLE})")

    # Turn N+1: the agent the gateway serves it with (a fresh build when the previous one was evicted).
    cur = _new_agent() if evicts else prev
    print(f"[t_39b72ebe] turn N+1 agent: {'NEW object (cache evicted)' if cur is not prev else 'SAME object (cache reused)'}")
    asked, seen = [], {}

    def at_step5(agent):
        _say("moment 2, after the dtlr 503 + fallback, before the turn's first alr call (live agent)", agent)
        seen["refused"], seen["view"], seen["other"] = _wake_fork(agent, asked)
        _say("moment 2, the wake's _busy_fork_parent view the check read", seen["view"])

    _turn(cur, "outside-exec result", history, before_first_alr_call=at_step5)
    _say("moment 3, after the turn's first served alr call (live agent)", cur)
    for a in asked:
        print(f"[t_39b72ebe] fork_eligible asked: object={a['object']} lane={a['lane']} model={a['model']} "
              f"seat={a['seat']!r} child_lane={a['child_lane']} -> {a['result']}")
    print(f"[t_39b72ebe] fork outcome: refused={seen.get('refused')!r} other={seen.get('other')}")
    print("[t_39b72ebe] log: " + " | ".join(r.getMessage() for r in caplog.records
                                             if "fork_ineligible" in r.getMessage()))

    assert asked, "the fork check never ran"
    assert asked[0]["lane"] == "claude-alr"
    assert asked[0]["result"] != (False, "seat_known"), (
        f"fork refused seat_known on claude-alr; the check read seat={asked[0]['seat']!r} on {asked[0]['object']}; "
        f"the previous turn's agent holds last_served_by={prev.last_served_by!r}")
