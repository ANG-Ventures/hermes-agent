"""final_author battery (design r3, card t_b6c1adf0; build t_e0499ad8).

End-to-end cases run ``tests/agent/final_author_driver.py`` in a subprocess: the mutator latch is
process-lifetime and has no reset, so a case that may set it gets its own interpreter. Each case is a real
``AIAgent`` turn over raw Responses SSE event fixtures, the real gateway decision, the real
``message.complete`` emit and the real ``message.authorship`` RPC. The in-process tests below never set
the real latch (mint/decision units use a fresh latch object, see ``clean_latch``).
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent import final_author_proof as fap

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _drive(tmp_path, *names, env=None):
    run_env = {**os.environ, "HERMES_HOME": str(tmp_path), **(env or {})}
    run_env.pop("HERMES_SAFE_MODE", None)
    proc = subprocess.run([sys.executable, "-m", "tests.agent.final_author_driver", *names], cwd=ROOT,
                          env=run_env, capture_output=True, text=True, timeout=600)
    out = {}
    for line in proc.stdout.splitlines():
        if "FA_RESULT " in line:  # the agent may print without a trailing newline before it
            data = json.loads(line.split("FA_RESULT ", 1)[1])
            out[data["scenario"]] = data
    assert set(out) == set(names), f"driver rc={proc.returncode}\n{proc.stdout[-4000:]}\n{proc.stderr[-4000:]}"
    for name, data in out.items():
        assert "exception" not in data, f"{name}: {data.get('traceback')}"
    return out


# ── shared-process group: nothing here can set the latch; a clean Sol turn runs first AND last ──
_GROUP = [
    "clean_sol", "clean_sol_switch_off", "tool_round_then_sealed_answer", "commentary_and_reasoning_present",
    "retry_transport_error_then_sealed", "tool_result_as_final_text", "eof_without_completed", "refusal_delta",
    "refusal_part", "deltas_disagree_with_item", "completed_frame_status_not_completed",
    "length_stitch_equal_value", "failover_route_astra", "failover_between_dispatch_and_mint",
    "codex_studio_chat_completions_route", "chat_completions_route", "http_origin_not_https",
    "interrupt_mid_stream", "stall_then_tool_then_empty_recovery", "stale_seq_and_old_boot_id",
    "strict_seq_typing", "payload_text_changed_after_mint", "interrupted_result_status", "forked_child_refuses",
]


@pytest.fixture(scope="module")
def group(tmp_path_factory):
    return _drive(tmp_path_factory.mktemp("fa-group"), *_GROUP)


@pytest.mark.parametrize("name", ["clean_sol", "tool_round_then_sealed_answer", "commentary_and_reasoning_present",
                                  "retry_transport_error_then_sealed", "tool_result_as_final_text"])
def test_positive_controls_are_model(group, name):
    case = group[name]
    assert case["final_response"] in ("The lamp is on.", '{"ok": true}')
    assert case["proof"] is True and case["label"] == "model", case


@pytest.mark.parametrize("name", [
    "clean_sol_switch_off", "eof_without_completed", "refusal_delta", "refusal_part", "deltas_disagree_with_item",
    "completed_frame_status_not_completed", "length_stitch_equal_value", "failover_route_astra",
    "failover_between_dispatch_and_mint", "codex_studio_chat_completions_route", "chat_completions_route",
    "http_origin_not_https", "interrupt_mid_stream", "stall_then_tool_then_empty_recovery",
    "payload_text_changed_after_mint", "interrupted_result_status",
])
def test_negatives_are_runtime(group, name):
    case = group[name]
    assert case["label"] == "runtime", case


def test_failover_reason_is_route(group):
    assert group["failover_between_dispatch_and_mint"]["mint_reasons"] == ["route"]
    assert group["failover_between_dispatch_and_mint"]["final_response"] == "The lamp is on."


def test_partial_stream_has_no_seal(group):
    assert group["eof_without_completed"]["mint_reasons"] == ["no_seal"]
    assert group["eof_without_completed"]["final_response"] == "The lamp is on."


def test_lookup_keys(group):
    case = group["stale_seq_and_old_boot_id"]
    assert (case["first"], case["second"]) == ("model", "model")
    assert case["stale"] == "runtime"  # an older frame never borrows the newer record
    assert case["wrong_boot"] == "runtime"
    assert case["other_sid_error"] == 4001


def test_strict_seq_typing(group):
    case = group["strict_seq_typing"]
    assert (case["bool"], case["str"], case["float"]) == (-32602, -32602, -32602)
    assert case["int"]["final_author"] == "model"


def test_forked_child_answers_runtime(group):
    assert group["forked_child_refuses"] == {**group["forked_child_refuses"], "parent": "model", "child": "runtime"}


# ── one interpreter each: these set the latch, or Relay process state ──────────────────────────
@pytest.mark.parametrize("name,site", [
    ("post_api_request_equal_bytes_then_reload", "PluginContext._track_callback"),
    ("raw_hooks_append_dispatch_latch", "invoke_hook"),
    ("transform_llm_output_equal_bytes", "PluginContext._track_callback"),
    ("llm_execution_middleware", "PluginContext._track_callback"),
    ("latch_is_process_lifetime", None),
])
def test_answer_reaching_callbacks_latch_to_runtime(tmp_path, name, site):
    case = _drive(tmp_path, name)[name]
    assert case["final_response"] == "The lamp is on."
    assert case["proof"] is False and case["label"] == "runtime", case
    assert case["mint_reasons"] == ["mutator_latch"], case
    if site is not None and "latch" in case:
        assert case["latch"]["set"] is True and f"site={site}" in case["latch"]["reason"]


def test_equal_bytes_rewrite_then_reload_witness(tmp_path):
    case = _drive(tmp_path, "post_api_request_equal_bytes_then_reload")["post_api_request_equal_bytes_then_reload"]
    assert case["hook_ran"] and case["reloaded"]
    assert case["registry_post_api_request"] is False  # the registry at mint is clean: only the latch catches it
    assert case["label"] == "runtime"


def test_raw_append_is_caught_at_dispatch(tmp_path):
    case = _drive(tmp_path, "raw_hooks_append_dispatch_latch")["raw_hooks_append_dispatch_latch"]
    assert case["latch_before"] is False
    assert case["latch"]["set"] is True and "site=invoke_hook" in case["latch"]["reason"]


def test_latch_vetoes_already_minted_at_delivery_and_lookup(tmp_path):
    case = _drive(tmp_path, "latch_after_mint_vetoes_delivery_and_lookup")[
        "latch_after_mint_vetoes_delivery_and_lookup"]
    assert case == {**case, "minted_first": True, "before": "model", "after_lookup": "runtime",
                    "at_delivery": "runtime"}


def test_metrics_on_is_runtime_documented_limit(tmp_path):
    """Owner ruling A (2026-12-16 00:58): a managed-execution consumer labels every reply runtime."""
    out = _drive(tmp_path, "metrics_on_real_subscriber")["metrics_on_real_subscriber"]
    assert out["metrics_enabled"] is True and out["managed"] is True
    assert out["final_response"] == "The lamp is on." and out["label"] == "runtime"
    assert out["mint_reasons"] == ["no_seal"]


def test_managed_relay_replacement_is_runtime(tmp_path):
    out = _drive(tmp_path, "metrics_on_managed_execution")["metrics_on_managed_execution"]
    assert out["managed"] is True and out["label"] == "runtime"


def test_clanker_configuration_is_model(tmp_path):
    """Positive control on Clanker's real configuration: no metrics subscriber, no post_api_request."""
    out = _drive(tmp_path, "clanker_config_no_metrics")["clanker_config_no_metrics"]
    assert out["metrics_enabled"] is False and out["managed"] is False
    assert out["lifecycle_post_api_request"] is False
    assert out["latch"]["set"] is False
    assert out["proof"] is True and out["label"] == "model"


def test_first_party_metrics_observer_does_not_latch(tmp_path):
    out = _drive(tmp_path, "metrics_observer_on_no_plugins_latch")["metrics_observer_on_no_plugins_latch"]
    assert out["lifecycle_has_hook"] is True and out["post_api_request_callbacks"] == 0
    assert (out["latch_before"], out["latch_after"]) == (False, False)


def test_restart_with_reused_session_id_and_seq(tmp_path):
    first = _drive(tmp_path, "restart_reused_session_and_seq",
                   env={"FA_RESTART_KIND": "runtime"})["restart_reused_session_and_seq"]
    assert first["label"] == "runtime"
    second = _drive(tmp_path, "restart_reused_session_and_seq",
                    env={"FA_RESTART_KIND": "model", "FA_OLD_EPOCH": first["epoch"]})["restart_reused_session_and_seq"]
    assert second["epoch"] != first["epoch"] and second["seq"] == first["seq"]
    assert second["label"] == "model"  # process 2's own frame
    assert second["old_key_answer"] == "runtime"  # (E1, S, n) against process 2


# ── in-process units (never set the latch) ───────────────────────────────────────────────────
@pytest.fixture()
def clean_latch(monkeypatch):
    """In-process mint/decision units see a fresh, unset latch object. The interpreter's real latch is
    never cleared (other suites in this worker may have set it); the real latch is exercised only by
    the subprocess cases above."""
    import threading
    monkeypatch.setattr(fap, "MUTATOR_LATCH", threading.Event())


def test_every_valid_hook_is_classified_once():
    from hermes_cli.plugins import VALID_HOOKS
    assert fap.ANSWER_SAFE_HOOKS.isdisjoint(fap.ANSWER_REACHING_HOOKS)
    assert fap.ANSWER_SAFE_HOOKS | fap.ANSWER_REACHING_HOOKS == VALID_HOOKS


def test_every_valid_middleware_is_classified_once():
    from hermes_cli.middleware import VALID_MIDDLEWARE
    assert fap.ANSWER_SAFE_MIDDLEWARE.isdisjoint(fap.ANSWER_REACHING_MIDDLEWARE)
    assert fap.ANSWER_SAFE_MIDDLEWARE | fap.ANSWER_REACHING_MIDDLEWARE == VALID_MIDDLEWARE


def test_unknown_names_are_answer_reaching():
    assert fap.answer_reaching("hook", "some_new_hook") and fap.answer_reaching("middleware", "x")
    assert not fap.answer_reaching("hook", "pre_tool_call")


@pytest.mark.parametrize("url,ok", [
    ("https://chatgpt.com/backend-api/codex", True), ("https://chatgpt.com/backend-api/codex/", True),
    ("https://chatgpt.com:443/backend-api/codex", True), ("https://chatgpt.com:8443/backend-api/codex", False),
    ("http://chatgpt.com/backend-api/codex", False), ("https://u:p@chatgpt.com/backend-api/codex", False),
    ("https://chatgpt.com/backend-api/codex?x=1", False), ("https://evil.example/backend-api/codex", False),
])
def test_route_key_requires_https_default_port(url, ok):
    key = fap.route_key("openai-codex", "codex_responses", url, "gpt-6.2-sol")
    assert (key in fap.VERIFIED_ROUTES) is ok


def _facts(**over):
    base = dict(items=(("message", "assistant", "final_answer", (("output_text", "Hi."),)),), text_deltas=("Hi.",),
                refusal_seen=False, has_tool_calls=False, pending_tool_calls=False, exited_on_completed=True,
                completed_frame_present=True, frame_status="completed", frame_error=None, frame_incomplete=None,
                response_id="resp_1")
    base.update(over)
    return fap.WireFacts(**base)


def _sealable(**stream_over):
    final = SimpleNamespace(output=[], _hermes_wire_facts=_facts())
    stream = SimpleNamespace(**{"managed": False, "final_response": None, "output_modified": False, **stream_over})
    agent = SimpleNamespace(provider="openai-codex", api_mode="codex_responses", _interrupt_requested=False,
                            _is_codex_backend=lambda: True)
    return final, stream, agent


@pytest.mark.parametrize("over,sealed", [
    ({}, True), ({"managed": True}, False), ({"output_modified": True}, False),
    ({"final_response": object()}, False),
])
def test_seal_requires_unmanaged_unmodified_stream(over, sealed):
    final, stream, agent = _sealable(**{k: v for k, v in over.items()})
    seal = fap.build_wire_seal(final, agent=agent, event_stream=stream, base_url="https://chatgpt.com/backend-api/codex",
                               model="gpt-6.2-sol", api_request_id="t:api:1", wire_attempt_id="w",
                               request_current=True, writer_current=True)
    assert (seal is not None) is sealed


@pytest.mark.parametrize("request_current,writer_current", [(False, True), (True, False)])
def test_retired_or_superseded_writer_gets_no_seal(request_current, writer_current):
    final, stream, agent = _sealable()
    assert fap.build_wire_seal(final, agent=agent, event_stream=stream, base_url="https://chatgpt.com/backend-api/codex",
                               model="gpt-6.2-sol", api_request_id="t:api:1", wire_attempt_id="w",
                               request_current=request_current, writer_current=writer_current) is None


@pytest.mark.parametrize("over", [
    {"frame_status": None}, {"frame_error": {"code": "x"}}, {"frame_incomplete": {"reason": "max_output_tokens"}},
    {"exited_on_completed": False}, {"refusal_seen": True}, {"has_tool_calls": True}, {"response_id": ""},
    {"items": (("message", "assistant", "final_answer", (("output_text", "Hi."), ("refusal", None))),)},
    {"items": (("message", "assistant", "final_answer", (("output_text", "Hi."),)),
               ("message", "assistant", None, (("output_text", "Hi."),)))},
    {"items": (("web_search_call", None, None, ()),
               ("message", "assistant", "final_answer", (("output_text", "Hi."),)))},
    {"items": (("message", "assistant", "<invalid>", (("output_text", "Hi."),)),)},
    {"text_deltas": ("Hi!",)},
])
def test_sealed_final_text_refuses(over):
    assert fap.sealed_final_text(_facts(**over)) is None


def test_sealed_final_text_accepts_narration_items():
    items = (("reasoning", None, None, ()), ("message", "assistant", "commentary", (("output_text", "x"),)),
             ("message", "assistant", "final_answer", (("output_text", "Hi."),)))
    assert fap.sealed_final_text(_facts(items=items)) == "Hi."


def test_managed_execute_strips_seal(monkeypatch):
    from agent import relay_llm
    sealed = SimpleNamespace(output=[], _hermes_wire_seal=object())

    class _Attempt:
        runtime = SimpleNamespace(relay=SimpleNamespace(llm=SimpleNamespace(execute=None)))

        def invoke(self, *a, **k):
            return None

        def run_managed(self, *a, **k):
            return None

        def resolve_failure(self, exc, defer):
            raise exc

        def result(self, managed, defer):
            return sealed

    monkeypatch.setattr(relay_llm._ManagedAttempt, "resolve", classmethod(lambda cls, *a, **k: _Attempt()))
    monkeypatch.setattr(relay_llm, "_run_awaitable", lambda awaitable: {})
    out = relay_llm.execute({}, lambda r: sealed, name="openai-codex", model_name="gpt-6.2-sol")
    assert out is sealed and not hasattr(out, "_hermes_wire_seal")


def _mint_kwargs(seal_text="Hi.", **over):
    seal = fap.WireSeal(route=next(iter(fap.VERIFIED_ROUTES)), api_request_id="t:api:1", wire_attempt_id="w",
                        response_id="resp_1", final_text=seal_text)
    kw = dict(response=SimpleNamespace(_hermes_wire_seal=seal), finish_reason="stop", content="Hi.",
              final_response="Hi.", promoted=None, placeholder_route=None, stitched=False, transformed=False,
              failed=False)
    kw.update(over)
    return kw


def _agent():
    return SimpleNamespace(provider="openai-codex", api_mode="codex_responses", model="gpt-6.2-sol",
                           base_url="https://chatgpt.com/backend-api/codex", _is_codex_backend=lambda: True,
                           _current_api_request_id="t:api:1", _current_turn_id="t", _interrupt_requested=False)


@pytest.mark.parametrize("over,reason", [
    ({}, None), ({"stitched": True}, "length_stitch"), ({"promoted": "thought"}, "promoted"),
    ({"placeholder_route": "notice"}, "placeholder"), ({"transformed": True}, "transformed"),
    ({"content": "Hi!"}, "content_changed"), ({"final_response": "Hi!"}, "final_changed"),
    ({"finish_reason": "length"}, "finish_reason"), ({"failed": True}, "interrupted_or_failed"),
    ({"response": SimpleNamespace()}, "no_seal"),
])
def test_mint_conditions(monkeypatch, clean_latch, over, reason):
    monkeypatch.setattr(fap, "_registry_reason", lambda: None)
    monkeypatch.setattr(fap, "managed_relay_active", lambda: False)
    agent = _agent()
    holder = fap.AuthorshipHolder(agent)
    token = fap.bind_holder(holder)
    try:
        assert fap.mint_if_proven(agent, **_mint_kwargs(**over)) == reason
    finally:
        fap.reset_holder(token)
    assert (holder.proof is not None) is (reason is None)


def test_mint_refuses_foreign_agent_and_second_mint(monkeypatch, clean_latch):
    monkeypatch.setattr(fap, "_registry_reason", lambda: None)
    monkeypatch.setattr(fap, "managed_relay_active", lambda: False)
    agent = _agent()
    holder = fap.AuthorshipHolder(agent)
    token = fap.bind_holder(holder)
    try:
        assert fap.mint_if_proven(_agent(), **_mint_kwargs()) == "foreign_agent"  # delegate child / fork
        assert fap.mint_if_proven(agent, **_mint_kwargs()) is None
        assert fap.mint_if_proven(agent, **_mint_kwargs()) == "second_mint"
    finally:
        fap.reset_holder(token)
    assert fap.mint_if_proven(agent, **_mint_kwargs()) == "no_holder"


def test_mint_refuses_another_iterations_seal(monkeypatch, clean_latch):
    monkeypatch.setattr(fap, "_registry_reason", lambda: None)
    monkeypatch.setattr(fap, "managed_relay_active", lambda: False)
    agent = _agent()
    agent._current_api_request_id = "t:api:2"
    holder = fap.AuthorshipHolder(agent)
    token = fap.bind_holder(holder)
    try:
        assert fap.mint_if_proven(agent, **_mint_kwargs()) == "seal_other_iteration"
    finally:
        fap.reset_holder(token)


def _proof_holder(text="Hi."):
    holder = fap.AuthorshipHolder(object())
    holder.mint(fap.FinalProof(run_token=holder.run_token, turn_id="t", api_request_id="a", wire_attempt_id="w",
                               response_id="r", text=text))
    return holder


@pytest.mark.parametrize("result,status,raw_over,label", [
    ({"completed": True}, "complete", None, "model"),
    ({"completed": True, "partial": True}, "complete", None, "runtime"),
    ({"completed": True, "interrupted": True}, "complete", None, "runtime"),
    ({"completed": True, "failed": True}, "complete", None, "runtime"),
    ({"completed": True, "error": "x"}, "complete", None, "runtime"),
    ({"completed": True, "response_transformed": True}, "complete", None, "runtime"),
    ({"completed": False}, "complete", None, "runtime"),
    ({"completed": True}, "interrupted", None, "runtime"),
    ({"completed": True}, "complete", "Hi.\n\n(footer)", "runtime"),
])
def test_decide_label(clean_latch, result, status, raw_over, label):
    raw = raw_over or "Hi."
    assert fap.decide_label(_proof_holder(), result, raw, status, {"text": raw})[0] == label


def test_decide_label_requires_payload_identity_and_holder(clean_latch):
    raw = "Hi."
    assert fap.decide_label(_proof_holder(), {"completed": True}, raw, "complete", {"text": "".join(["H", "i."])})[0] \
        == "runtime"
    assert fap.decide_label(None, {"completed": True}, raw, "complete", {"text": raw})[0] == "runtime"


# ── regression guards (§11) ──────────────────────────────────────────────────────────────────
_PROD_DIRS = ("agent", "hermes_cli", "plugins", "tui_gateway", "gateway", "tools", "hermes_platform")


def _prod_files():
    for d in _PROD_DIRS:
        yield from (ROOT / d).rglob("*.py")
    yield from ROOT.glob("*.py")


def _functions(tree):
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _calls_named(node, name):
    return [c for c in ast.walk(node) if isinstance(c, ast.Call) and (
        (isinstance(c.func, ast.Name) and c.func.id == name)
        or (isinstance(c.func, ast.Attribute) and c.func.attr == name))]


def test_latch_is_never_cleared_or_rebound():
    for path in _prod_files():
        src = path.read_text(encoding="utf-8", errors="replace")
        if "MUTATOR_LATCH" not in src:
            continue
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "clear" and "MUTATOR_LATCH" in ast.unparse(node.value):
                pytest.fail(f"{path}: clears MUTATOR_LATCH")
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any("MUTATOR_LATCH" in ast.unparse(t) for t in targets):
                    assert path.name == "final_author_proof.py" and node.col_offset == 0, f"{path}: rebinds the latch"


_ADD_METHODS = {"append", "extend", "insert", "setdefault", "__setitem__"}


def test_hook_and_middleware_adds_are_latched_before_publish():
    """Every write that ADDS to a manager's ``_hooks``/``_middleware`` (append/extend/insert/setdefault,
    item or slice assignment) sits in a function that calls ``note_answer_mutator`` before it."""
    offenders = []
    for path in _prod_files():
        src = path.read_text(encoding="utf-8", errors="replace")
        if "_hooks" not in src and "_middleware" not in src:
            continue
        tree = ast.parse(src)
        for fn in _functions(tree):
            notes = [c.lineno for c in _calls_named(fn, "note_answer_mutator")]
            for node in ast.walk(fn):
                target = None
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _ADD_METHODS:
                    target = node.func.value
                elif isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Subscript):
                            target = t.value
                if target is None:
                    continue
                text = ast.unparse(target)
                if not (text.endswith("._hooks") or text.endswith("._middleware") or "_hooks.setdefault" in text
                        or "_middleware.setdefault" in text or text == "hooks"):
                    continue
                if text == "hooks" and "post_llm_call" not in ast.unparse(fn):
                    continue
                if not any(line <= node.lineno for line in notes):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} {fn.name}")
    # PluginManager.__init__ creates empty maps (``self._hooks = {}``): a plain Name/attr assign, not matched.
    assert not offenders, offenders


@pytest.mark.parametrize("path,func", [
    ("hermes_cli/plugins_dispatch.py", "invoke_hook"), ("hermes_cli/plugins_dispatch.py", "ainvoke_hook"),
    ("hermes_cli/plugins_dispatch.py", "iter_hook_callbacks"), ("hermes_cli/plugins_dispatch.py", "invoke_middleware"),
    ("hermes_cli/middleware.py", "_run_execution_chain"), ("hermes_cli/plugins.py", "_track_callback"),
    ("agent/shell_hooks.py", None), ("agent/outbound_webhooks.py", None),
])
def test_dispatch_and_registration_sites_call_the_latch(path, func):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    scope = tree if func is None else next(f for f in _functions(tree) if f.name == func)
    assert _calls_named(scope, "note_answer_mutator"), f"{path}:{func} does not call note_answer_mutator"


def test_seal_and_proof_are_constructed_only_at_their_sites():
    sites = {"WireSeal": set(), "FinalProof": set(), "AuthorshipRecord": set()}
    for path in _prod_files():
        src = path.read_text(encoding="utf-8", errors="replace")
        if not any(name in src for name in sites):
            continue
        for fn in _functions(ast.parse(src)):
            for name in sites:
                if any(isinstance(c.func, ast.Name) and c.func.id == name for c in _calls_named(fn, name)):
                    sites[name].add((str(path.relative_to(ROOT)), fn.name))
    assert sites["WireSeal"] == {("agent/final_author_proof.py", "build_wire_seal")}
    assert sites["FinalProof"] == {("agent/final_author_proof.py", "mint_if_proven")}
    assert sites["AuthorshipRecord"] == {("tui_gateway/final_author.py", "emit_message_complete")}


def test_mint_is_called_only_from_finish_text_response():
    callers = set()
    for path in _prod_files():
        src = path.read_text(encoding="utf-8", errors="replace")
        if "mint_if_proven" not in src:
            continue
        for fn in _functions(ast.parse(src)):
            if _calls_named(fn, "mint_if_proven"):
                callers.add((str(path.relative_to(ROOT)), fn.name))
    assert callers == {("agent/turn_final_response.py", "finish_text_response")}


def test_first_party_observability_never_writes_assistant_message():
    """The first-party post_api_request observer is not a registered callback (the latch cannot see it):
    pin that nothing under observability/ writes to the assistant message (reads are allowed)."""
    for path in (ROOT / "hermes_cli" / "observability").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
                targets = node.args[:1]
            for t in targets:
                assert "assistant_message" not in ast.unparse(t), f"{path}:{node.lineno}"
    relay = (ROOT / "hermes_cli" / "observability" / "relay_shared_metrics.py").read_text(encoding="utf-8")
    assert "assistant_message" not in relay
