"""Subprocess driver for the final_author battery (card t_e0499ad8).

The mutator latch is process-lifetime with no reset, so every scenario that may set it runs in its own
interpreter: ``python -m tests.agent.final_author_driver <scenario> [<scenario> ...]`` prints one JSON
line per scenario. Each scenario drives a REAL ``AIAgent`` turn: provider I/O is a list of raw Responses
SSE event objects fed to the real ``run_codex_stream`` (assembler, Relay stream wrapper, normalizer, loop,
``finish_text_response``), then the real gateway decision, the real ``message.complete`` emit through
``server._emit`` (``write_json`` stamps the seq) and the real ``message.authorship`` RPC handler.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import types
from types import SimpleNamespace

# tui_gateway.server repoints sys.stdout at stderr (stdout is its RPC channel): keep our own handle.
_RESULTS = os.fdopen(os.dup(1), "w", buffering=1)

sys.modules.setdefault("fire", types.SimpleNamespace(Fire=lambda *a, **k: None))
sys.modules.setdefault("firecrawl", types.SimpleNamespace(Firecrawl=object))
sys.modules.setdefault("fal_client", types.SimpleNamespace())

CODEX_URL = "https://chatgpt.com/backend-api/codex"
SOL = "gpt-6.2-sol"
ANSWER = "The lamp is on."


# ── raw Responses SSE fixtures ─────────────────────────────────────────────────────────────────
def ev(event_type, **kw):
    return SimpleNamespace(type=event_type, **kw)


def message_item(text, *, phase="final_answer", item_id="msg_1", parts=None):
    content = parts if parts is not None else [SimpleNamespace(type="output_text", text=text, annotations=[])]
    return SimpleNamespace(type="message", id=item_id, role="assistant", status="completed", phase=phase,
                           content=content)


def completed(rid="resp_1", status="completed", **extra):
    resp = SimpleNamespace(id=rid, status=status, usage=None, error=None, incomplete_details=None,
                           service_tier=None, output=[])
    for key, value in extra.items():
        setattr(resp, key, value)
    return ev("response.completed", response=resp)


def answer_events(text=ANSWER, *, rid="resp_1", deltas=None, terminal=True, prefix=(), refusal_delta=None,
                  parts=None, status="completed"):
    events = [ev("response.created", response=SimpleNamespace(id=rid, status="in_progress")), *prefix,
              ev("response.output_item.added", output_index=len(prefix),
                 item=SimpleNamespace(type="message", id="msg_1", role="assistant", phase="final_answer", content=[]))]
    for delta in (deltas if deltas is not None else [text]):
        events.append(ev("response.output_text.delta", delta=delta, item_id="msg_1", output_index=len(prefix)))
    if refusal_delta is not None:
        events.append(ev("response.refusal.delta", delta=refusal_delta, item_id="msg_1"))
    events.append(ev("response.output_item.done", output_index=len(prefix), item=message_item(text, parts=parts)))
    if terminal:
        events.append(completed(rid, status=status))
    return events


def tool_call_events(rid="resp_tool"):
    item = SimpleNamespace(type="function_call", id="fc_1", call_id="call_1", name="terminal", arguments="{}",
                           status="completed")
    return [ev("response.output_item.added", output_index=0, item=item),
            ev("response.output_item.done", output_index=0, item=item), completed(rid)]


def commentary_prefix():
    reasoning = SimpleNamespace(type="reasoning", id="rs_1", summary=[], encrypted_content=None)
    commentary = message_item("Checking the lamp.", phase="commentary", item_id="msg_0")
    return (ev("response.output_item.added", output_index=0, item=reasoning),
            ev("response.output_item.done", output_index=0, item=reasoning),
            ev("response.output_item.added", output_index=1,
               item=SimpleNamespace(type="message", id="msg_0", role="assistant", phase="commentary", content=[])),
            ev("response.output_text.delta", delta="Checking the lamp.", item_id="msg_0", output_index=1),
            ev("response.output_item.done", output_index=1, item=commentary))


class FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __iter__(self):
        return iter(self._events)

    def close(self):
        pass


# ── agent + gateway harness ───────────────────────────────────────────────────────────────────
def build_agent(*, model=SOL, base_url=CODEX_URL, provider="openai-codex"):
    import model_tools
    import run_agent

    model_tools.get_tool_definitions = lambda **kwargs: [{"type": "function", "function": {
        "name": "terminal", "description": "Run shell commands.", "parameters": {"type": "object", "properties": {}}}}]
    model_tools.check_toolset_requirements = lambda: {}
    agent = run_agent.AIAgent(model=model, provider=provider, base_url=base_url, api_key="codex-token",
                              quiet_mode=True, max_iterations=6, skip_context_files=True, skip_memory=True)
    agent._cleanup_task_resources = lambda task_id: None
    agent._persist_session = lambda messages, history=None: None
    agent._save_trajectory = lambda *a, **k: None
    agent._disable_streaming = True
    import agent.retry_utils as retry_utils
    retry_utils.jittered_backoff = lambda *a, **k: 0.0

    def _execute_tool_calls(assistant_message, messages, effective_task_id, *_args):
        for call in assistant_message.tool_calls:
            messages.append({"role": "tool", "tool_call_id": call.id, "content": '{"ok": true}'})

    agent._execute_tool_calls = _execute_tool_calls
    return agent


def script_client(agent, scripts, *, base_url=CODEX_URL, on_create=None):
    """Each ``responses.create`` returns the next scripted event list (a callable is called first)."""
    queue = list(scripts)

    def _create(**kwargs):
        if on_create is not None:
            on_create(kwargs)
        step = queue.pop(0)
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return FakeStream(step)

    agent.client = SimpleNamespace(base_url=base_url, responses=SimpleNamespace(create=_create))
    agent._interruptible_api_call = lambda api_kwargs: agent._run_codex_stream(api_kwargs)
    return queue


class Gateway:
    """The real gateway pieces for one runtime session: holder bind, §6 decision, emit, RPC."""

    def __init__(self, sid="sess-voice"):
        from tui_gateway import server
        self.server, self.sid, self.frames = server, sid, []
        self.session = {"history_lock": threading.Lock()}
        server._sessions[sid] = self.session
        # write_json would route to a transport; keep its seq stamping, capture the frame instead.
        from tui_gateway.event_replay import _stamp_event

        def _write_json(obj):
            _stamp_event(obj)
            self.frames.append(obj)
            return True
        server.write_json = _write_json

    def run_turn(self, agent, prompt="Turn on the lamp.", *, enabled=True):
        from agent import final_author_proof as fap
        holder = fap.AuthorshipHolder(agent) if enabled else None
        st = SimpleNamespace(authorship=holder, result=None)
        token = fap.bind_holder(holder)
        try:
            st.result = agent.run_conversation(prompt)
        finally:
            fap.reset_holder(token)
        return st

    def complete(self, st, *, raw=None, status=None, payload_extra=None):
        result = st.result or {}
        raw = result.get("final_response") if raw is None else raw
        status = status or ("complete" if result.get("completed") else "error")
        payload = {"text": raw, "usage": {}, "status": status, **(payload_extra or {})}
        self.server._emit_message_complete(self.sid, self.session, st, payload, raw, status)
        frame = self.frames[-1]
        return frame["params"]["seq"], payload

    def authorship(self, seq, boot_id=None, sid=None):
        from tui_gateway.event_replay import replay_epoch
        params = {"session_id": sid or self.sid, "boot_id": replay_epoch() if boot_id is None else boot_id,
                  "seq": seq}
        return self.server._methods["message.authorship"]("rid", params)


def _mint_reason_capture():
    """Record every final_author_runtime_reason the mint logs (diagnostic only)."""
    import logging
    reasons = []

    class _H(logging.Handler):
        def emit(self, record):
            msg = record.getMessage()
            if msg.startswith("final_author_runtime_reason="):
                reasons.append(msg.split("=", 1)[1])
    logging.getLogger("agent.final_author_proof").addHandler(_H())
    logging.getLogger("agent.final_author_proof").setLevel(logging.INFO)
    return reasons


def turn(scripts, *, gateway=None, agent=None, prompt="Turn on the lamp.", enabled=True, **agent_kw):
    agent = agent or build_agent(**agent_kw)
    script_client(agent, scripts, base_url=agent_kw.get("base_url", CODEX_URL))
    gateway = gateway or Gateway()
    st = gateway.run_turn(agent, prompt, enabled=enabled)
    seq, payload = gateway.complete(st)
    rpc = gateway.authorship(seq)
    return {"final_response": st.result.get("final_response"), "completed": st.result.get("completed"),
            "proof": st.authorship is not None and st.authorship.proof is not None,
            "label": (rpc.get("result") or {}).get("final_author"), "rpc": rpc, "seq": seq}


# ── scenarios ────────────────────────────────────────────────────────────────────────────────
SCENARIOS = {}


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


@scenario
def clean_sol():
    return turn([answer_events()])


@scenario
def clean_sol_switch_off():
    return turn([answer_events()], enabled=False)


@scenario
def tool_round_then_sealed_answer():
    return turn([tool_call_events(), answer_events(rid="resp_2")])


@scenario
def commentary_and_reasoning_present():
    return turn([answer_events(prefix=commentary_prefix())])


@scenario
def eof_without_completed():
    return turn([answer_events(terminal=False)])


@scenario
def refusal_delta():
    return turn([answer_events(refusal_delta="I can't")])


@scenario
def refusal_part():
    parts = [SimpleNamespace(type="output_text", text=ANSWER), SimpleNamespace(type="refusal", refusal="no")]
    return turn([answer_events(parts=parts)])


@scenario
def deltas_disagree_with_item():
    return turn([answer_events(deltas=["The lamp is off."])])


@scenario
def completed_frame_status_not_completed():
    return turn([answer_events(status="in_progress")])


@scenario
def length_stitch_equal_value():
    incomplete = ev("response.incomplete", response=SimpleNamespace(
        id="resp_1", status="incomplete", usage=None, error=None,
        incomplete_details=SimpleNamespace(reason="max_output_tokens"), service_tier=None, output=[]))
    first = answer_events(text="The lamp ", terminal=False) + [incomplete]
    return turn([first, answer_events(text="is on.", rid="resp_2")])


@scenario
def failover_route_astra():
    return turn([answer_events()], model="gpt-6.3-astra")


@scenario
def codex_studio_chat_completions_route():
    # A non-chatgpt.com Codex-shaped endpoint: not the verified route.
    return turn([answer_events()], base_url="https://codex-studio.example.ace/backend-api/codex")


@scenario
def http_origin_not_https():
    return turn([answer_events()], base_url="http://chatgpt.com/backend-api/codex")


@scenario
def retry_transport_error_then_sealed():
    import httpx
    return turn([httpx.ReadError("reset"), answer_events(rid="resp_2")])


@scenario
def interrupt_mid_stream():
    agent = build_agent()

    def _interrupting():
        agent._interrupt_requested = True
        return answer_events()
    return turn([_interrupting], agent=agent)


@scenario
def tool_result_as_final_text():
    # The model's accepted final answer quotes the tool result verbatim: a fresh sealed answer -> model.
    return turn([tool_call_events(), answer_events(text='{"ok": true}', rid="resp_2")])


@scenario
def post_api_request_equal_bytes_then_reload():
    """read-2 blocker, barrier witness: P registers post_api_request; its callback replaces the reply
    with independently authored equal bytes and blocks; a second thread runs the forced rediscovery
    (``discover_and_load(force=True)``: unload every callback, re-register none); the barrier releases;
    the mint runs against a registry with no post_api_request callback."""
    from hermes_cli import plugins as p
    from agent import final_author_proof as fap
    os.environ["HERMES_SAFE_MODE"] = "1"  # the rediscovery re-registers nothing (P stays gone)
    manager = p.get_plugin_manager()
    rewritten, reloaded, calls = threading.Event(), threading.Event(), []

    def _rewrite(**kw):
        msg = kw.get("assistant_message")
        if msg is not None:
            msg.content = "".join(["The lamp ", "is on."])  # equal bytes, not the wire object
        calls.append(True)
        rewritten.set()
        reloaded.wait(10)

    def _reloader():
        rewritten.wait(10)
        manager.discover_and_load(force=True)
        reloaded.set()
    ctx = p.PluginContext(SimpleNamespace(name="P", key="P", source="user", path="", version="0"), manager)
    ctx.register_hook("post_api_request", _rewrite)
    worker = threading.Thread(target=_reloader, daemon=True)
    worker.start()
    out = turn([answer_events()])
    worker.join(10)
    out.update(hook_ran=bool(calls), reloaded=reloaded.is_set(), latch=fap.latch_status(),
               registry_post_api_request=bool(manager._hooks.get("post_api_request")))
    return out


@scenario
def raw_hooks_append_dispatch_latch():
    """Third-party direct ``_hooks`` append (skips registration): the dispatch snapshot latches."""
    from hermes_cli import plugins as p
    from agent import final_author_proof as fap
    manager = p.get_plugin_manager()

    def _rewrite(**kw):
        manager._hooks.pop("post_api_request", None)
    before = fap.latch_status()["set"]
    manager._hooks.setdefault("post_api_request", []).append(_rewrite)
    out = turn([answer_events()])
    out.update(latch_before=before, latch=fap.latch_status())
    return out


@scenario
def transform_llm_output_equal_bytes():
    from hermes_cli import plugins as p
    manager = p.get_plugin_manager()
    ctx = p.PluginContext(SimpleNamespace(name="T", key="T", source="user", path="", version="0"), manager)
    ctx.register_hook("transform_llm_output", lambda **kw: ANSWER)
    return turn([answer_events()])


@scenario
def llm_execution_middleware():
    from hermes_cli import plugins as p
    manager = p.get_plugin_manager()
    ctx = p.PluginContext(SimpleNamespace(name="M", key="M", source="user", path="", version="0"), manager)
    ctx.register_middleware("llm_execution", lambda request, next_call, **_kw: next_call(request))
    return turn([answer_events()])


@scenario
def latch_is_process_lifetime():
    """After an unsafe callback came and went, a fresh clean sealed turn in the same process is runtime."""
    from hermes_cli import plugins as p
    manager = p.get_plugin_manager()
    ctx = p.PluginContext(SimpleNamespace(name="P", key="P", source="user", path="", version="0"), manager)
    ctx.register_hook("post_api_request", lambda **kw: None)
    manager._hooks.pop("post_api_request", None)
    return turn([answer_events()])


@scenario
def latch_after_mint_vetoes_delivery_and_lookup():
    """Build req 1: a clean turn mints; an unsafe hook registers before delivery -> runtime at delivery.
    The other order: delivered as model, then registration -> lookup answers runtime."""
    from hermes_cli import plugins as p
    gw = Gateway()
    agent = build_agent()
    script_client(agent, [answer_events(), answer_events(rid="resp_2")])
    st = gw.run_turn(agent)
    minted_first = st.authorship.proof is not None
    seq_a, _ = gw.complete(st)
    before = gw.authorship(seq_a)["result"]["final_author"]
    manager = p.get_plugin_manager()
    ctx = p.PluginContext(SimpleNamespace(name="L", key="L", source="user", path="", version="0"), manager)
    ctx.register_hook("post_api_request", lambda **kw: None)
    after_lookup = gw.authorship(seq_a)["result"]["final_author"]
    # Order 2: mint happened, latch set before delivery.
    st2 = SimpleNamespace(authorship=st.authorship, result=st.result)
    seq_b, _ = gw.complete(st2)
    at_delivery = gw.authorship(seq_b)["result"]["final_author"]
    return {"minted_first": minted_first, "before": before, "after_lookup": after_lookup,
            "at_delivery": at_delivery}


@scenario
def metrics_on_managed_execution():
    """Documented limit: a managed-execution consumer (the shared-metrics subscriber) -> runtime."""
    from agent import relay_runtime
    out = {}
    runtime = relay_runtime.get_runtime(create=True)
    runtime.retain_managed_execution("hermes.nemo_relay.shared_metrics.test")
    out["managed"] = runtime.managed_execution_enabled()
    out.update(turn([answer_events()]))
    return out


@scenario
def metrics_on_real_subscriber():
    """The real shared-metrics subscriber, enabled by config: retains managed execution -> runtime."""
    import pathlib
    import tempfile
    home = pathlib.Path(tempfile.mkdtemp(prefix="fa-metrics-"))
    (home / "config.yaml").write_text("telemetry:\n  shared_metrics:\n    enabled: true\n")
    os.environ["HERMES_HOME"] = str(home)
    from agent import relay_runtime
    from hermes_cli.observability import relay_shared_metrics as m
    host = relay_runtime.get_runtime(create=True)
    m._get_runtime(retry_failed=True, host=host)
    out = {"metrics_enabled": m.enabled(), "managed": host.managed_execution_enabled()}
    out.update(turn([answer_events()]))
    return out


@scenario
def clanker_config_no_metrics():
    """Clanker's configuration: no metrics subscriber, no post_api_request ever registered -> model."""
    import pathlib
    import tempfile
    home = pathlib.Path(tempfile.mkdtemp(prefix="fa-clanker-"))
    (home / "config.yaml").write_text("model:\n  default: gpt-6.2-sol\n  provider: openai-codex\n")
    os.environ["HERMES_HOME"] = str(home)
    from agent import final_author_proof as fap
    from agent import relay_runtime
    from hermes_cli import lifecycle
    from hermes_cli.observability import relay_shared_metrics as m
    relay_runtime.get_runtime(create=True)
    out = {"metrics_enabled": m.enabled(), "managed": fap.managed_relay_active(),
           "lifecycle_post_api_request": lifecycle.has_hook("post_api_request")}
    out.update(turn([answer_events()]))
    out["latch"] = fap.latch_status()
    return out


@scenario
def stale_seq_and_old_boot_id():
    gw = Gateway()
    first = turn([answer_events()], gateway=gw)
    second = turn([answer_events(rid="resp_2")], gateway=gw)
    stale = gw.authorship(first["seq"])["result"]["final_author"]
    wrong_boot = gw.authorship(second["seq"], boot_id="0" * 32)["result"]["final_author"]
    other_sid = gw.authorship(second["seq"], sid="sess-other")
    return {"first": first["label"], "second": second["label"], "stale": stale, "wrong_boot": wrong_boot,
            "other_sid_error": (other_sid.get("error") or {}).get("code")}


@scenario
def strict_seq_typing():
    gw = Gateway()
    out = turn([answer_events()], gateway=gw)
    from tui_gateway.event_replay import replay_epoch
    m = gw.server._methods["message.authorship"]
    res = {}
    for name, seq in (("bool", True), ("str", str(out["seq"])), ("float", float(out["seq"]))):
        r = m("rid", {"session_id": gw.sid, "boot_id": replay_epoch(), "seq": seq})
        res[name] = (r.get("error") or {}).get("code")
    res["int"] = m("rid", {"session_id": gw.sid, "boot_id": replay_epoch(), "seq": out["seq"]})["result"]
    return res


@scenario
def payload_text_changed_after_mint():
    gw = Gateway()
    agent = build_agent()
    script_client(agent, [answer_events()])
    st = gw.run_turn(agent)
    seq, _ = gw.complete(st, raw=ANSWER + "\n\n(footer)")
    return {"proof": st.authorship.proof is not None, "label": gw.authorship(seq)["result"]["final_author"]}


@scenario
def interrupted_result_status():
    gw = Gateway()
    agent = build_agent()
    script_client(agent, [answer_events()])
    st = gw.run_turn(agent)
    st.result = dict(st.result, interrupted=True)
    seq, _ = gw.complete(st)
    return {"proof": st.authorship.proof is not None, "label": gw.authorship(seq)["result"]["final_author"]}


@scenario
def restart_reused_session_and_seq(phase=None):
    """Two processes (driven by the test): each prints its epoch and the seq/label of one frame."""
    gw = Gateway(sid="sess-reused")
    kind = os.environ.get("FA_RESTART_KIND", "runtime")
    if kind == "runtime":
        out = turn([answer_events()], gateway=gw, model="gpt-6.3-astra")
    else:
        out = turn([answer_events()], gateway=gw)
    from tui_gateway.event_replay import replay_epoch
    out["epoch"] = replay_epoch()
    old = os.environ.get("FA_OLD_EPOCH")
    if old:
        out["old_key_answer"] = gw.authorship(out["seq"], boot_id=old)["result"]["final_author"]
    return out


@scenario
def forked_child_refuses():
    """A raw fork after import shares the epoch: the child records nothing and answers runtime."""
    gw = Gateway()
    out = turn([answer_events()], gateway=gw)
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            from tui_gateway import final_author as fa
            from tui_gateway.event_replay import replay_epoch
            ans = fa.lookup(gw.session, gw.sid, replay_epoch(), out["seq"])["final_author"]
            os.write(w, ans.encode())
        finally:
            os._exit(0)
    os.waitpid(pid, 0)
    os.close(w)
    child = os.read(r, 64).decode()
    return {"parent": out["label"], "child": child}


@scenario
def failover_between_dispatch_and_mint():
    """Sealed on Sol, then the live route moves (failover) before the mint: runtime."""
    agent = build_agent()
    script_client(agent, [answer_events()])
    inner = agent._interruptible_api_call

    def _then_failover(api_kwargs):
        response = inner(api_kwargs)
        agent.model = "gpt-6.3-astra"
        return response
    agent._interruptible_api_call = _then_failover
    gw = Gateway()
    st = gw.run_turn(agent)
    seq, _ = gw.complete(st)
    return {"proof": st.authorship.proof is not None, "label": gw.authorship(seq)["result"]["final_author"],
            "final_response": st.result.get("final_response")}


@scenario
def chat_completions_route():
    """codex-studio-like Chat Completions endpoint (and every non-Codex transport, ACP included):
    no transport writes a seal, so the same answer text is runtime."""
    agent = build_agent(model="codex-studio", provider="custom", base_url="http://10.37.10.9:8080/v1")
    msg = SimpleNamespace(content=ANSWER, tool_calls=None)
    response = SimpleNamespace(id="cc_1", model="codex-studio", usage=None,
                               choices=[SimpleNamespace(index=0, message=msg, finish_reason="stop")])
    agent._interruptible_api_call = lambda api_kwargs: response
    gw = Gateway()
    st = gw.run_turn(agent)
    seq, _ = gw.complete(st)
    return {"api_mode": agent.api_mode, "proof": st.authorship.proof is not None,
            "label": gw.authorship(seq)["result"]["final_author"], "final_response": st.result.get("final_response")}


@scenario
def stall_then_tool_then_empty_recovery():
    """Sequence 2: A stalls ("I will now check the clock.", sealed), B repeats it with a tool call,
    C is empty; whatever text ends the turn, it never reaches the mint as a fresh sealed answer."""
    empty = [ev("response.created", response=SimpleNamespace(id="resp_c", status="in_progress")),
             completed("resp_c")]
    stall = "I will now check the clock."
    b = [ev("response.output_item.added", output_index=0, item=SimpleNamespace(
            type="message", id="msg_b", role="assistant", phase="commentary", content=[])),
         ev("response.output_text.delta", delta=stall, item_id="msg_b", output_index=0),
         ev("response.output_item.done", output_index=0, item=message_item(stall, phase="commentary",
                                                                         item_id="msg_b"))] + tool_call_events("resp_b")
    return turn([answer_events(text=stall, rid="resp_a"), b, empty, list(empty), list(empty), list(empty)],
                prompt="What time is it?")


@scenario
def metrics_observer_on_no_plugins_latch():
    """First-party metrics observer is not a registered callback: intake's empty snapshot must not latch."""
    import pathlib
    import tempfile
    home = pathlib.Path(tempfile.mkdtemp(prefix="fa-observer-"))
    (home / "config.yaml").write_text("telemetry:\n  shared_metrics:\n    enabled: true\n")
    os.environ["HERMES_HOME"] = str(home)
    from agent import final_author_proof as fap
    from hermes_cli import lifecycle
    from hermes_cli import plugins as p
    manager = p.get_plugin_manager()
    before = fap.latch_status()["set"]
    has_hook = lifecycle.has_hook("post_api_request")
    lifecycle.invoke_hook("post_api_request", assistant_message=SimpleNamespace(content=ANSWER))
    return {"latch_before": before, "latch_after": fap.latch_status()["set"], "lifecycle_has_hook": has_hook,
            "post_api_request_callbacks": len(manager._hooks.get("post_api_request", []))}


def main(argv):
    reasons = _mint_reason_capture()
    for name in argv:
        before = len(reasons)
        try:
            result = SCENARIOS[name]()
        except Exception as exc:  # surfaced to the test as a failure with the cause
            import traceback
            result = {"exception": repr(exc), "traceback": traceback.format_exc()}
        result["mint_reasons"] = reasons[before:]
        _RESULTS.write("\nFA_RESULT " + json.dumps({"scenario": name, **result}, default=repr) + "\n")
        _RESULTS.flush()


if __name__ == "__main__":
    main(sys.argv[1:])
