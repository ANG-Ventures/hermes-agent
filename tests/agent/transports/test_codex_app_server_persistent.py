"""Persistent reasoning through the official Codex App Server (t_470c9456).

Protocol fixtures follow codex-rs rust-v0.177.4 (``app-server-protocol``): ``initialize.userAgent``,
``account/read`` -> ``{account: {type: chatgpt|apiKey, ...}}``, ``thread/start`` -> ``{model, modelProvider,
reasoningEffort}``, ``model/list`` -> ``{data: [{model, supportedReasoningEfforts: [{reasoningEffort}]}],
nextCursor}``, ``turn/start.effort``. No live codex, no inference: a fake client and a controlled
subprocess that speaks the same newline JSON-RPC.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import textwrap
import threading
import time
from types import SimpleNamespace
from typing import Any, Optional

import pytest

import agent.transports.codex_app_server_session as session_mod
from agent import persistent_reasoning as pr
from agent.transports.codex_app_server import CodexAppServerClient
from agent.transports.codex_app_server_session import CodexAppServerSession

ASTRA = "gpt-6.3-astra"
UA_OK = "codex_cli_rs/0.177.4 (Ubuntu 24.4.0; x86_64) hermes"
CODEX_URL = "https://chatgpt.com/backend-api/codex"
#: ``config/read`` of a codex with no endpoint override (real codex 0.177.1 capture, t_470c9456 cfgread_probe).
CLEAN_CONFIG = {"config": {"chatgpt_base_url": "https://chatgpt.com/backend-api/", "model_providers": {}}, "origins": {}}
#: Synthetic credential sentinels: a refusal must never carry any of these substrings (Prism 756ffe23241e /
#: 7c887bfdc925).
SENTINEL_SECRET = "SENTINELSENTINEL"
SENTINEL_URL = f"https://sentinel-user:{SENTINEL_SECRET}@relay.example/v1?token={SENTINEL_SECRET}"


def assert_no_sentinel(text: Any) -> None:
    for needle in (SENTINEL_SECRET, "sentinel-user", "relay.example", "token=", "://"):
        assert needle not in str(text), (needle, text)


def catalog(*, model: str = ASTRA, efforts=("low", "medium", "high", "persistent"), default="medium"):
    return {"data": [{"id": model, "model": model, "supportedReasoningEfforts": [
        {"reasoningEffort": e, "description": e} for e in efforts], "defaultReasoningEffort": default}],
        "nextCursor": None}


class ProtoClient:
    """Fake CodexAppServerClient answering the v2 protocol from fixtures; records every request."""

    def __init__(self, *, user_agent: str = UA_OK, account: Any = None, provider: str = "openai",
                 thread_effort: Optional[str] = "medium", models: Any = None, config: Any = None, **_: Any) -> None:
        self.config = CLEAN_CONFIG if config is None else config
        self.user_agent = user_agent
        self.account = {"type": "chatgpt", "email": None, "planType": "pro", "workspaceName": None} \
            if account is None else account
        self.provider = provider
        self.thread_effort = thread_effort
        self.models = models if models is not None else [catalog()]
        self.requests: list[tuple[str, dict]] = []
        self.responses: list[tuple[Any, dict]] = []
        self.error_responses: list[tuple[Any, int, str]] = []
        self.notes: list[dict] = []
        self.server_requests: list[dict] = []
        self.on_turn_start = None  # callable(params) -> None, queues the turn's notifications
        self.closed = False
        self.turns = 0

    def initialize(self, **_: Any) -> dict:
        return {"userAgent": self.user_agent, "codexHome": "/tmp/ch", "platformFamily": "unix", "platformOs": "linux"}

    def request(self, method: str, params: Optional[dict] = None, timeout: float = 30.0) -> dict:
        params = params or {}
        self.requests.append((method, params))
        if method == "thread/start":
            return {"thread": {"id": "th-1"}, "model": "gpt-6.2-sol", "modelProvider": self.provider,
                    "reasoningEffort": self.thread_effort}
        if method == "config/read":
            return self.config
        if method == "account/read":
            return {"account": self.account if self.account != "none" else None, "requiresOpenaiAuth": True}
        if method == "model/list":
            index = 0 if not params.get("cursor") else int(params["cursor"])
            return self.models[index]
        if method == "turn/start":
            self.turns += 1
            turn_id = f"tu-{self.turns}"
            if self.on_turn_start is not None:
                self.on_turn_start(turn_id, params)
            return {"turn": {"id": turn_id, "status": "inProgress", "items": []}}
        return {}

    def notify(self, *_: Any, **__: Any) -> None:
        pass

    def respond(self, rid: Any, result: dict) -> None:
        self.responses.append((rid, result))

    def respond_error(self, rid: Any, code: int, message: str, data: Any = None) -> None:
        self.error_responses.append((rid, code, message))

    def take_notification(self, timeout: float = 0.0):
        return self.notes.pop(0) if self.notes else None

    def take_server_request(self, timeout: float = 0.0):
        return self.server_requests.pop(0) if self.server_requests else None

    def close(self) -> None:
        self.closed = True

    def is_alive(self) -> bool:
        return not self.closed

    def stderr_tail(self, n: int = 20) -> list:
        return []

    # helpers
    def finish(self, turn_id: str, text: str = "done") -> None:
        self.notes += [
            {"method": "item/completed", "params": {"threadId": "th-1", "turnId": turn_id,
                                                    "item": {"type": "agentMessage", "id": "m", "text": text}}},
            {"method": "turn/completed", "params": {"threadId": "th-1",
                                                    "turn": {"id": turn_id, "status": "completed", "error": None}}},
        ]

    def methods(self) -> list[str]:
        return [m for m, _ in self.requests]

    def turn_starts(self) -> list[dict]:
        return [p for m, p in self.requests if m == "turn/start"]


def session_for(client: ProtoClient, **kw: Any) -> CodexAppServerSession:
    return CodexAppServerSession(cwd="/tmp", client_factory=lambda **_: client, **kw)


def auto_finish(client: ProtoClient, text: str = "done") -> None:
    client.on_turn_start = lambda turn_id, _params: client.finish(turn_id, text)


# ---- adapter: preflight, turn/start shape, refusal ----------------------------------------------

def test_persistent_turn_sends_official_effort_after_chatgpt_preflight():
    client = ProtoClient()
    auto_finish(client, "persistent answer")
    turn = session_for(client).run_turn("think hard", effort="persistent", model=ASTRA)
    assert turn.error is None and not turn.refused
    assert turn.final_text == "persistent answer"
    assert client.methods() == ["thread/start", "config/read", "account/read", "model/list", "turn/start"]
    start = client.turn_starts()[0]
    assert start["effort"] == "persistent" and start["model"] == ASTRA
    assert "reasoning" not in start and "experimental" not in json.dumps(start)  # no hand-made API flag


@pytest.mark.parametrize("account,needle", [
    ({"type": "apiKey"}, "signed in with `apiKey`"),
    ("none", "not signed in"),
    ({"type": "amazonBedrock", "usesCodexManagedCredentials": False}, "signed in with `amazonBedrock`"),
])
def test_non_chatgpt_auth_is_refused_before_turn_start(account, needle):
    client = ProtoClient(account=account)
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and needle in turn.error and "paid API" in turn.error
    assert "turn/start" not in client.methods()


def test_old_codex_client_is_refused_before_any_account_call():
    client = ProtoClient(user_agent="codex_cli_rs/0.176.9 (Linux)")
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and "0.176.9" in turn.error and ">= 0.177.1" in turn.error
    assert client.methods() == ["thread/start"]


def test_unparseable_client_version_is_refused():
    client = ProtoClient(user_agent="something-else")
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and "unknown" in turn.error and "turn/start" not in client.methods()


def test_custom_codex_provider_is_refused():
    client = ProtoClient(provider="my-proxy")
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and "another model provider" in turn.error and "turn/start" not in client.methods()
    assert "my-proxy" not in turn.error  # configured values are never echoed (Prism 7c887bfdc925)


def test_catalog_without_persistent_is_refused():
    client = ProtoClient(models=[catalog(efforts=("low", "medium", "high"))])
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and "does not offer `persistent`" in turn.error and "offers: high, low, medium" in turn.error
    assert "turn/start" not in client.methods()


def test_unsupported_model_is_refused_by_catalog():
    client = ProtoClient()
    turn = session_for(client).run_turn("x", effort="persistent", model="gpt-6.2-astra")
    assert turn.refused and "does not list `gpt-6.2-astra`" in turn.error
    assert "turn/start" not in client.methods()


def test_catalog_pagination_finds_the_model_on_a_later_page():
    first = catalog(model="gpt-6.2-sol")
    first["nextCursor"] = "1"
    client = ProtoClient(models=[first, catalog()])
    auto_finish(client)
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.error is None
    lists = [p for m, p in client.requests if m == "model/list"]
    assert lists == [{"includeHidden": True}, {"includeHidden": True, "cursor": "1"}]


def test_preflight_rpc_failure_refuses():
    client = ProtoClient()
    real = client.request

    def boom(method, params=None, timeout=30.0):
        if method == "account/read":
            raise TimeoutError(f"account/read timed out at {SENTINEL_URL}")
        return real(method, params, timeout)

    client.request = boom
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and "preflight did not answer" in turn.error
    assert_no_sentinel(turn.error)  # no exception echo (Prism 756ffe23241e)


def test_unknown_per_turn_effort_raises():
    client = ProtoClient()
    with pytest.raises(ValueError):
        session_for(client).run_turn("x", effort="max")


# ---- switching back ------------------------------------------------------------------------------

def test_never_persistent_session_sends_todays_turn_start_shape():
    client = ProtoClient()
    auto_finish(client)
    session_for(client).run_turn("hi", restore_effort="high")
    assert set(client.turn_starts()[0]) == {"threadId", "input"}
    assert "account/read" not in client.methods()


def test_back_to_medium_resets_effort_and_model_once():
    client = ProtoClient()
    auto_finish(client)
    session = session_for(client)
    session.run_turn("a", effort="persistent", model=ASTRA)
    session.run_turn("b", restore_effort="medium")
    session.run_turn("c", restore_effort="medium")
    starts = client.turn_starts()
    assert starts[0]["effort"] == "persistent"
    assert starts[1]["effort"] == "medium" and starts[1]["model"] == "gpt-6.2-sol"
    assert "effort" not in starts[2] and "model" not in starts[2]


def test_reset_falls_back_to_thread_then_catalog_default():
    client = ProtoClient(thread_effort=None, models=[catalog(default="high")])
    auto_finish(client)
    session = session_for(client)
    session.run_turn("a", effort="persistent", model=ASTRA)
    session.run_turn("b")  # /reasoning reset: no Hermes effort
    assert client.turn_starts()[1]["effort"] == "high"


def test_resumed_persistent_thread_is_reset_on_a_normal_turn():
    client = ProtoClient(thread_effort="persistent")
    auto_finish(client)
    session_for(client).run_turn("b")
    assert client.turn_starts()[0]["effort"] == "medium"


def test_resumed_persistent_thread_restores_the_session_model_not_astra():
    # Prism 0fbb08c8c052: a thread resumed while left persistent reports the trial's model and effort, so
    # neither is the pre-trial one; the Hermes session's own model is the authoritative way back.
    client = ProtoClient(thread_effort="persistent")
    real = client.request

    def resumed(method, params=None, timeout=30.0):
        out = real(method, params, timeout)
        return {**out, "model": ASTRA} if method == "thread/start" else out

    client.request = resumed
    auto_finish(client)
    session = session_for(client)
    session.run_turn("b", restore_effort="medium", restore_model="openai-codex/gpt-6.2-sol")
    session.run_turn("c", restore_effort="medium", restore_model="openai-codex/gpt-6.2-sol")
    starts = client.turn_starts()
    assert starts[0]["effort"] == "medium" and starts[0]["model"] == "gpt-6.2-sol"
    assert "effort" not in starts[1] and "model" not in starts[1]


# ---- fail closed on tool requests, interrupt, single deadline ------------------------------------

def test_unsupported_tool_requests_fail_closed_during_a_persistent_turn():
    client = ProtoClient()

    def on_start(turn_id, _params):
        client.server_requests += [
            {"id": 7, "method": "item/tool/call", "params": {"threadId": "th-1", "turnId": turn_id, "tool": "x"}},
            {"id": 8, "method": "item/tool/requestUserInput", "params": {"threadId": "th-1", "turnId": turn_id}},
            {"id": 9, "method": "item/commandExecution/requestApproval",
             "params": {"threadId": "th-1", "turnId": turn_id, "command": "rm -rf /", "cwd": "/"}},
            {"id": 10, "method": "item/permissions/requestApproval", "params": {"threadId": "th-1", "turnId": turn_id}},
        ]

    # Like codex, the turn only completes after every request was answered.
    real_respond, real_error = client.respond, client.respond_error

    def answered() -> None:
        if len(client.responses) + len(client.error_responses) == 4:
            client.finish("tu-1")

    client.respond = lambda rid, res: (real_respond(rid, res), answered())
    client.respond_error = lambda rid, code, message, data=None: (real_error(rid, code, message), answered())
    client.on_turn_start = on_start
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)  # no approval callback wired
    assert turn.error is None
    assert {rid for rid, _code, _msg in client.error_responses} == {7, 8}
    assert dict(client.responses) == {9: {"decision": "decline"}, 10: {"permissions": {}, "scope": "turn"}}
    # Prism 35e449a232b2: the permissions reply is a protocol-valid PermissionsRequestApprovalResponse (an
    # empty grant for this turn), not the exec-shaped ``{"decision": ...}`` codex cannot deserialize.
    from tests.fakes.providers.codex_app_server import SERVER_REQUEST_RESULTS, validate
    assert validate(SERVER_REQUEST_RESULTS["item/permissions/requestApproval"], dict(client.responses)[10]) == (None, [])
    assert validate(SERVER_REQUEST_RESULTS["item/permissions/requestApproval"], {"decision": "decline"})[0]


def test_interrupt_during_persistent_turn_sends_turn_interrupt():
    client = ProtoClient()
    session = session_for(client)
    polls = {"n": 0}
    real_take = client.take_notification

    def take(timeout=0.0):
        polls["n"] += 1
        if polls["n"] == 3:
            session.request_interrupt()
        return real_take(timeout)

    client.take_notification = take
    turn = session.run_turn("x", effort="persistent", model=ASTRA)
    assert turn.interrupted
    assert ("turn/interrupt", {"threadId": "th-1", "turnId": "tu-1"}) in client.requests


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_one_deadline_bounds_the_whole_persistent_turn_across_tool_calls(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(session_mod.time, "monotonic", clock)
    client = ProtoClient()
    ticks: list[float] = []
    real_take = client.take_notification

    def take(timeout=0.0):
        clock.now += 3600.0  # every poll: one simulated hour of model work
        if client.turns and len(ticks) % 5 == 0:  # a tool round trip now and then: must not reset the deadline
            client.notes.append({"method": "item/completed", "params": {"threadId": "th-1", "turnId": "tu-1",
                                 "item": {"type": "sleep", "id": f"s{len(ticks)}"}}})
        return real_take(timeout)

    client.take_notification = take
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA,
                                        turn_timeout=float(pr.PERSISTENT_REQUEST_TIMEOUT_S), wait_tick=ticks.append)
    assert turn.interrupted and turn.should_retire
    assert "timed out after 87300.0s" in turn.error
    assert ("turn/interrupt", {"threadId": "th-1", "turnId": "tu-1"}) in client.requests
    assert ticks == sorted(ticks, reverse=True) and ticks[0] <= pr.PERSISTENT_REQUEST_TIMEOUT_S
    assert 20 <= len(ticks) <= 26  # ~24 simulated hours, not reset by the tool items


def test_wait_ticker_refreshes_liveness_at_most_once_a_minute():
    from agent.codex_runtime import _persistent_wait_ticker

    clock = FakeClock()
    touches: list[tuple[str, dict]] = []
    agent = SimpleNamespace(_touch_activity=lambda desc, **kw: touches.append((desc, kw)))
    tick = _persistent_wait_ticker(agent, clock=clock)
    for _ in range(10):
        tick(5000.0)
        clock.now += 15.0
    assert len(touches) == 3  # t=0, 60, 120 within 150 s
    assert all(kw == {"progress": False} for _, kw in touches)
    assert "24h deadline" in touches[0][0]


# ---- runtime wiring (agent.codex_runtime.run_codex_app_server_turn) ------------------------------

def _agent(**kw: Any) -> SimpleNamespace:
    base = dict(provider="openai-codex", model=ASTRA, api_mode="codex_app_server", base_url=CODEX_URL,
                reasoning_config=pr.persistent_config(), compression_checkpoint_required=False,
                _touch_activity=lambda *a, **k: None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_runtime_refuses_cpa_before_spawning(monkeypatch):
    import agent.codex_runtime as rt

    monkeypatch.setattr(rt, "_ensure_codex_session", lambda *a: pytest.fail("spawned codex for a refused route"))
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    agent = _agent(provider="cpa", model="astra", api_mode="chat_completions")
    out = rt.run_codex_app_server_turn(agent, user_message="x", original_user_message="x", messages=[],
                                       effective_task_id="t")
    assert out["api_calls"] == 0 and not out["completed"]
    assert "Persistent reasoning refused" in out["final_response"]


def test_runtime_passes_persistent_effort_deadline_and_ticker(monkeypatch):
    import agent.codex_runtime as rt

    seen: dict = {}

    class Sess:
        def run_turn(self, **kw):
            seen.update(kw)
            return SimpleNamespace(refused=True, error="Persistent reasoning refused: test. Nothing was sent.")

    agent = _agent(_codex_session=None)
    monkeypatch.setattr(rt, "_ensure_codex_session", lambda agent, *a: setattr(agent, "_codex_session", Sess()))
    monkeypatch.setattr(rt, "_start_codex_thread", lambda *a: None)
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    out = rt.run_codex_app_server_turn(agent, user_message="x", original_user_message="x", messages=[],
                                       effective_task_id="t")
    assert seen["effort"] == "persistent" and seen["model"] == ASTRA
    assert seen["turn_timeout"] == float(pr.PERSISTENT_REQUEST_TIMEOUT_S) and callable(seen["wait_tick"])
    assert out["api_calls"] == 0 and out["final_response"].startswith("Persistent reasoning refused")


def test_runtime_normal_turn_carries_the_session_selection_and_the_restore_effort(monkeypatch):
    import agent.codex_runtime as rt

    seen: dict = {}

    class Sess:
        def run_turn(self, **kw):
            seen.update(kw)
            raise RuntimeError("stop here")

    agent = _agent(reasoning_config={"enabled": True, "effort": "medium"}, _codex_session=Sess())
    monkeypatch.setattr(rt, "_ensure_codex_session", lambda *a: None)
    monkeypatch.setattr(rt, "_start_codex_thread", lambda *a: None)
    monkeypatch.setattr(rt, "_close_codex_session", lambda *a: None)
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    rt.run_codex_app_server_turn(agent, user_message="x", original_user_message="x", messages=[], effective_task_id="t")
    # model / reasoning_effort / service_tier: upstream v0.21.6 sends the session's selection every turn.
    assert seen == {"user_input": "x", "restore_effort": "medium", "restore_model": agent.model,
                    "model": agent.model, "reasoning_effort": "medium", "service_tier": None}


# ---- route verdicts ------------------------------------------------------------------------------

def test_route_verdicts_for_the_subscription_paths():
    ok = pr.route_verdict(provider="openai-codex", model=ASTRA, api_mode="codex_app_server", base_url=CODEX_URL)
    assert ok.supported and "Codex App Server" in ok.reason
    assert not pr.route_verdict(provider="openai-codex", model="gpt-6.2-astra", api_mode="codex_app_server", base_url=CODEX_URL).supported
    assert not pr.route_verdict(provider="openai", model=ASTRA, api_mode="codex_app_server", base_url=CODEX_URL).supported
    direct = pr.route_verdict(provider="openai-codex", model=ASTRA, api_mode="codex_responses", base_url=CODEX_URL)
    assert not direct.supported and "--provider openai-codex" in direct.reason
    cpa = pr.route_verdict(provider="cpa", model=ASTRA, api_mode="chat_completions")
    assert not cpa.supported and "--provider openai-codex" in cpa.reason and "/codex-runtime" not in cpa.reason


def test_selection_needs_no_runtime_config():
    """Session only: an openai-codex session is accepted without ``model.openai_runtime``."""
    assert pr.selection_verdict("openai-codex", ASTRA, api_mode="codex_responses", base_url=CODEX_URL).supported
    assert not pr.selection_verdict("cpa", "astra", api_mode="chat_completions").supported


# ---- controlled subprocess: the real JSON-RPC client against a scripted app-server ---------------

FAKE_SERVER = textwrap.dedent(r'''
    import json, os, sys, time
    log = open(os.environ["FAKE_LOG"], "a")
    account = json.loads(os.environ.get("FAKE_ACCOUNT", '{"type": "chatgpt", "planType": "pro"}'))
    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()
    turn = 0
    after_reply = {}  # server-request id -> the turn's remaining notifications (codex waits for the answer)
    for line in sys.stdin:
        msg = json.loads(line)
        log.write(json.dumps(msg) + "\n"); log.flush()
        method, rid = msg.get("method"), msg.get("id")
        if method is None and rid in after_reply:
            decision = str((msg.get("result") or {}).get("decision") or "error")
            for note in after_reply.pop(rid):
                send(json.loads(json.dumps(note).replace("{decision}", decision)))
            continue
        if rid is None or method is None:
            continue
        if method == "initialize":
            send({"id": rid, "result": {"userAgent": "codex_cli_rs/0.177.4 (Linux; x86_64)", "codexHome": "/tmp",
                                        "platformFamily": "unix", "platformOs": "linux"}})
        elif method == "thread/start":
            send({"id": rid, "result": {"thread": {"id": "th-1"}, "model": "gpt-6.2-sol",
                                        "modelProvider": "openai", "reasoningEffort": "medium"}})
        elif method == "config/read":
            send({"id": rid, "result": json.loads(os.environ.get("FAKE_CONFIG") or json.dumps(
                {"config": {"chatgpt_base_url": "https://chatgpt.com/backend-api/", "model_providers": {}}, "origins": {}}))})
        elif method == "account/read":
            if os.environ.get("FAKE_PREFLIGHT_SLEEP"):
                time.sleep(float(os.environ["FAKE_PREFLIGHT_SLEEP"]))
            elif os.path.exists(os.environ.get("FAKE_PREFLIGHT_SLEEP_FILE") or "/nonexistent"):
                time.sleep(1.5)
            send({"id": rid, "result": {"account": account, "requiresOpenaiAuth": True}})
        elif method == "model/list":
            send({"id": rid, "result": {"data": [{"id": "gpt-6.3-astra", "model": "gpt-6.3-astra",
                  "supportedReasoningEfforts": [{"reasoningEffort": e, "description": e}
                                                for e in ("medium", "persistent")],
                  "defaultReasoningEffort": "medium"}], "nextCursor": None}})
        elif method == "turn/start":
            turn += 1
            tid = "tu-%d" % turn
            send({"id": rid, "result": {"turn": {"id": tid, "status": "inProgress", "items": []}}})
            if os.environ.get("FAKE_HANG") or os.path.exists(os.environ.get("FAKE_HANG_FILE") or "/nonexistent"):
                continue
            approval = os.environ.get("FAKE_TOOL") == "approval"
            text = "effort=" + str(msg["params"].get("effort")) + (" decision={decision}" if approval else "")
            after_reply[900 + turn] = [
                {"method": "item/completed", "params": {"threadId": "th-1", "turnId": tid,
                 "item": {"type": "agentMessage", "id": "m", "text": text}}},
                {"method": "turn/completed", "params": {"threadId": "th-1",
                 "turn": {"id": tid, "status": "completed", "error": None}}}]
            if approval:  # a tool round trip through Hermes's approval gate
                send({"method": "item/commandExecution/requestApproval", "id": 900 + turn,
                      "params": {"threadId": "th-1", "turnId": tid, "itemId": "c%d" % turn, "command": "echo hi",
                                 "cwd": "/tmp", "reason": "test"}})
            else:
                send({"method": "item/tool/call", "id": 900 + turn,
                      "params": {"threadId": "th-1", "turnId": tid, "tool": "local_thing", "arguments": {}}})
        elif method == "turn/interrupt":
            send({"id": rid, "result": {}})
            p = msg["params"]
            send({"method": "turn/completed", "params": {"threadId": p["threadId"],
                  "turn": {"id": p["turnId"], "status": "interrupted", "error": None}}})
        else:
            send({"id": rid, "error": {"code": -32601, "message": "unknown " + method}})
''')


def _stop_when_turn_active(get_session, *, hold_s: float) -> threading.Thread:
    """/stop stand-in: wait until a turn is in flight, let it run ``hold_s``, then interrupt (load-proof)."""
    def run() -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            sess = get_session()
            if sess is not None and getattr(sess, "_active_turn_id", None):
                time.sleep(hold_s)
                sess.request_interrupt()
                return
            time.sleep(0.02)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


@pytest.fixture
def fake_codex(tmp_path):
    script = tmp_path / "fake_app_server.py"
    script.write_text(FAKE_SERVER)
    launcher = tmp_path / "codex"
    # Quoted: an interpreter or tmp path with a space or shell metacharacter must not split (Prism d9c271d9777a).
    launcher.write_text(f"#!/bin/sh\nshift\nexec {shlex.quote(sys.executable)} -P {shlex.quote(str(script))}\n")
    launcher.chmod(0o755)
    log = tmp_path / "wire.jsonl"
    return SimpleNamespace(bin=str(launcher), log=log)


def _wire(log) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_subprocess_persistent_round_trip_then_back_to_medium(fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    session = CodexAppServerSession(cwd="/tmp", codex_bin=fake_codex.bin, client_factory=CodexAppServerClient)
    try:
        first = session.run_turn("go", effort="persistent", model=ASTRA, turn_timeout=20)
        second = session.run_turn("again", restore_effort="medium", turn_timeout=20)
    finally:
        session.close()
    assert first.error is None and first.final_text == "effort=persistent"
    assert second.error is None and second.final_text == "effort=medium"
    wire = _wire(fake_codex.log)
    methods = [m.get("method") for m in wire if m.get("method")]
    assert methods[:7] == ["initialize", "initialized", "thread/start", "config/read", "account/read", "model/list",
                           "turn/start"]
    tool_errors = [m for m in wire if m.get("id") in (901, 902) and "error" in m]
    assert len(tool_errors) == 2  # the unsupported tool call was answered with an error, never run


def test_subprocess_api_key_is_refused_with_no_turn_start(fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_ACCOUNT", json.dumps({"type": "apiKey"}))
    session = CodexAppServerSession(cwd="/tmp", codex_bin=fake_codex.bin, client_factory=CodexAppServerClient)
    try:
        turn = session.run_turn("go", effort="persistent", model=ASTRA, turn_timeout=20)
    finally:
        session.close()
    assert turn.refused and "apiKey" in turn.error
    assert "turn/start" not in [m.get("method") for m in _wire(fake_codex.log)]


def test_subprocess_interrupt_is_propagated(fake_codex, monkeypatch):
    """Bounded (Prism 3a5024a26bf9): a 60 s deadline instead of 24 h, so a lost /stop fails in a minute, and the
    result must be the /stop's (confirmed, well before the deadline), never the deadline's timeout path."""
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_HANG", "1")
    session = CodexAppServerSession(cwd="/tmp", codex_bin=fake_codex.bin, client_factory=CodexAppServerClient)
    stopper = _stop_when_turn_active(lambda: session, hold_s=0.5)
    started = time.monotonic()
    try:
        turn = session.run_turn("go", effort="persistent", model=ASTRA, turn_timeout=60.0)
    finally:
        stopper.join(timeout=5)
        session.close()
    elapsed = time.monotonic() - started
    assert turn.interrupted and turn.interrupt_confirmed is True
    assert elapsed < 30.0, elapsed  # the /stop ended it, not the 60 s deadline
    assert "timed out" not in (turn.error or "") and not turn.should_retire
    interrupts = [m for m in _wire(fake_codex.log) if m.get("method") == "turn/interrupt"]
    assert len(interrupts) == 1 and interrupts[0]["params"] == {"threadId": "th-1", "turnId": "tu-1"}


def test_aiagent_end_to_end_persistent_then_medium_through_the_subprocess(fake_codex, monkeypatch, tmp_path):
    """Real AIAgent.run_conversation -> codex runtime -> session -> client -> scripted app-server."""
    import run_agent

    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(pr, "PERSISTENT_REQUEST_TIMEOUT_S", 60)  # a lost completion fails in a minute, not 24 h
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda cfg: fake_codex.bin)
    agent = run_agent.AIAgent(api_key="stub", base_url="https://chatgpt.com/backend-api/codex", provider="openai-codex",
                              model=ASTRA, api_mode="codex_app_server", quiet_mode=True, skip_context_files=True,
                              skip_memory=True, reasoning_config=pr.persistent_config())
    agent.session_cwd = str(tmp_path)
    touches: list[str] = []
    real_touch = agent._touch_activity
    monkeypatch.setattr(agent, "_touch_activity", lambda desc, **kw: (touches.append(desc), real_touch(desc, **kw)))
    try:
        with monkeypatch.context() as m:
            m.setattr(agent, "_spawn_background_review", lambda **kw: None)
            first = agent.run_conversation("go")
            agent.reasoning_config = {"enabled": True, "effort": "medium"}
            second = agent.run_conversation("again")
    finally:
        run_agent_close = getattr(agent, "_codex_session", None)
        if run_agent_close is not None:
            run_agent_close.close()
    assert first["final_response"] == "effort=persistent" and first["completed"]
    assert second["final_response"] == "effort=medium" and second["completed"]
    assert any("codex persistent turn: waiting" in t for t in touches)
    starts = [m["params"] for m in _wire(fake_codex.log) if m.get("method") == "turn/start"]
    assert starts[0]["effort"] == "persistent" and starts[0]["model"] == ASTRA
    assert starts[1]["effort"] == "medium" and starts[1]["model"] == ASTRA  # the session's own model


@pytest.mark.parametrize("persistent", [True, False])
def test_gateway_inactivity_watchdog_spares_only_the_persistent_turn(fake_codex, monkeypatch, tmp_path, persistent):
    """The real gateway watchdog (scaled: 2.5 s timeout, 0.1 s tick) against a silent App Server turn.
    Persistent: the wait tick keeps the turn alive until /stop; normal: the watchdog fires as today."""
    import run_agent
    from gateway import run as gateway_run

    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_HANG", "1")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)  # no board heartbeat bridge from a test
    monkeypatch.setattr(pr, "PERSISTENT_WAIT_TICK_S", 0.1)
    monkeypatch.setattr(pr, "PERSISTENT_REQUEST_TIMEOUT_S", 60)  # a lost /stop fails in a minute, not 24 h
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda cfg: fake_codex.bin)
    fired: list[float] = []
    monkeypatch.setattr(gateway_run, "_abandon_timed_out_gateway_turn", lambda **kw: fired.append(time.monotonic()))
    rc = pr.persistent_config() if persistent else {"enabled": True, "effort": "medium"}
    agent = run_agent.AIAgent(api_key="stub", base_url="https://chatgpt.com/backend-api/codex", provider="openai-codex",
                              model=ASTRA, api_mode="codex_app_server", quiet_mode=True, skip_context_files=True,
                              skip_memory=True, reasoning_config=rc)
    agent.session_cwd = str(tmp_path)
    done = threading.Event()
    watcher = threading.Thread(target=gateway_run._watch_gateway_turn_inactivity, kwargs=dict(
        agent_holder=[agent], task_id="t", process_baseline=set(), timeout=2.5, worker_done=done,
        timeout_fired=threading.Event(), cleanup_lock=threading.Lock(), poll_interval=0.05), daemon=True)

    def arm_when_accepted() -> None:
        """Prism 0be1cc74dc21: the 2.5 s watchdog measures the silent ACTIVE turn, not subprocess startup and
        preflight. It is armed, with a fresh inactivity baseline, once the fake server has accepted the turn."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not done.is_set():
            if getattr(getattr(agent, "_codex_session", None), "_active_turn_id", None):
                agent._touch_activity("turn accepted")
                watcher.start()
                return
            time.sleep(0.02)

    arm = threading.Thread(target=arm_when_accepted, daemon=True)
    arm.start()
    stop = _stop_when_turn_active(lambda: getattr(agent, "_codex_session", None), hold_s=5.0)
    try:
        with monkeypatch.context() as m:
            m.setattr(agent, "_spawn_background_review", lambda **kw: None)
            agent.run_conversation("go")
    finally:
        done.set()
        arm.join(timeout=5)
        stop.join(timeout=5)
        if watcher.is_alive():
            watcher.join(timeout=2)
        if getattr(agent, "_codex_session", None) is not None:
            agent._codex_session.close()
    assert watcher.ident is not None, "the watchdog was armed on the accepted turn"
    if persistent:
        assert fired == []
        interrupts = [m for m in _wire(fake_codex.log) if m.get("method") == "turn/interrupt"]
        assert interrupts, "the /stop interrupt reached the app-server"
    else:
        assert fired  # the watchdog saw a silent normal turn as idle (it fires before the 5 s /stop)


# ---- Prism round 2 -------------------------------------------------------------------------------

def test_restore_never_sends_persistent_without_preflight():
    """Prism 15a5c0c13a90: a config effort of ``persistent`` on a thread left persistent resets, never re-arms."""
    client = ProtoClient(thread_effort="persistent", account={"type": "apiKey"})
    auto_finish(client)
    session = session_for(client)
    turn = session.run_turn("x", restore_effort="persistent")
    assert turn.error is None
    assert client.turn_starts()[-1]["effort"] == "medium"
    assert "account/read" not in client.methods()


def test_runtime_never_passes_a_persistent_config_effort_as_restore(monkeypatch):
    import agent.codex_runtime as rt

    seen: dict = {}

    class Sess:
        def run_turn(self, **kw):
            seen.update(kw)
            raise RuntimeError("stop here")

    agent = _agent(reasoning_config={"enabled": True, "effort": "persistent"}, _codex_session=Sess())
    monkeypatch.setattr(rt, "_ensure_codex_session", lambda *a: None)
    monkeypatch.setattr(rt, "_start_codex_thread", lambda *a: None)
    monkeypatch.setattr(rt, "_close_codex_session", lambda *a: None)
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    rt.run_codex_app_server_turn(agent, user_message="x", original_user_message="x", messages=[], effective_task_id="t")
    assert "restore_effort" not in seen and seen["user_input"] == "x"


def test_persistent_turn_failure_never_activates_a_fallback():
    """Prism 6fa643d770d7: a rate-limited subscription turn must not move to metered fallback inference."""
    from agent.turn_recovery import activate_codex_app_server_fallback

    tried: list = []
    agent = _agent(_has_pending_fallback=lambda: True, _try_activate_fallback=lambda **kw: tried.append(kw) or True,
                   _buffer_diagnostic_status=lambda *a: None, log_prefix="")
    assert activate_codex_app_server_fallback(agent, {"error": "rate limit exceeded"}) is False
    assert tried == []
    agent.reasoning_config = {"enabled": True, "effort": "medium"}
    activate_codex_app_server_fallback(agent, {"error": "rate limit exceeded"})
    assert tried  # an ordinary turn keeps today's fallback


def test_fallback_chain_never_activates_for_a_persistent_session():
    """Prism r1 71bd4718f2cd / 8d4381b11763: no fallback rung (and its effort override) replaces the mode."""
    from agent.chat_completion_helpers import try_activate_fallback

    agent = _agent(_fallback_chain=[{"provider": "openai", "model": "gpt-6.2-sol", "reasoning_effort": "medium"}])
    assert try_activate_fallback(agent) is False
    assert agent.provider == "openai-codex" and pr.is_persistent_config(agent.reasoning_config)


def test_a_served_non_launch_profile_is_refused(tmp_path):
    """Prism f176b9ec73e3: the App Server inherits the launch process's CODEX_HOME sign-in, so a routed profile
    would run on another profile's ChatGPT account; refused at selection and execution."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    assert pr.route_verdict(provider="openai-codex", model=ASTRA, api_mode="codex_app_server", base_url=CODEX_URL).supported
    token = set_hermes_home_override(tmp_path / "other-profile")
    try:
        verdict = pr.route_verdict(provider="openai-codex", model=ASTRA, api_mode="codex_app_server", base_url=CODEX_URL)
        assert not verdict.supported and "launch profile" in verdict.reason
        assert not pr.selection_verdict("openai-codex", ASTRA, api_mode="codex_responses", base_url=CODEX_URL).supported
        with pytest.raises(pr.PersistentReasoningUnsupported):
            pr.require_supported(_agent())
    finally:
        reset_hermes_home_override(token)


@pytest.mark.parametrize("persistent", [True, False])
def test_persistent_session_never_resumes_a_stored_thread(monkeypatch, persistent):
    """Prism 39ef2d5565a5: medium turns between two persistent stretches ran on Responses and never reached the
    stored codex thread, so a persistent session starts a fresh thread seeded with the whole transcript."""
    import agent.codex_runtime as rt

    built: dict = {}

    class Rec:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setattr(session_mod, "CodexAppServerSession", Rec)
    monkeypatch.setattr(rt, "_codex_developer_instructions", lambda agent: "PROMPT")
    monkeypatch.setattr(rt, "_stored_codex_thread_id", lambda agent: "th-old")
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda cfg: "codex")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {})
    rc = pr.persistent_config() if persistent else {"enabled": True, "effort": "medium"}
    agent = _agent(reasoning_config=rc, session_id="s1", session_cwd="/tmp", _codex_session=None)
    history = [{"role": "user", "content": "the fact is 42"}, {"role": "assistant", "content": "noted"},
               {"role": "user", "content": "what is the fact?"}]
    rt._ensure_codex_session(agent, history)
    assert built["resume_thread_id"] == (None if persistent else "th-old")
    if persistent:
        assert "42" in (built["history_seed"] or "")


def test_refusal_names_only_a_way_back_the_cli_accepts():
    """Prism 2d37865cc2b7: the CLI has no `/reasoning reset`, so refusals point at `/reasoning medium` only."""
    with pytest.raises(pr.PersistentReasoningUnsupported) as exc:
        pr.raise_unless(pr.Verdict(False, "x"))
    assert "/reasoning medium" in str(exc.value) and "reset" not in str(exc.value)


# ---- gateway end to end: slash parser -> session route -> App Server turn -> /stop -> medium -----------

@pytest.mark.asyncio
async def test_gateway_slash_selection_drives_a_session_only_app_server_trial(fake_codex, monkeypatch, tmp_path):
    """The real ``GatewayRunner._handle_message`` dispatch for /reasoning and /stop, the runner's own route
    resolution, a real AIAgent and CodexAppServerClient against the scripted app-server. Session A: persistent
    turn with an exec approval round trip, then a persistent turn stopped by /stop, then /reasoning medium.
    Session B (control) never moves. config.yaml is byte-identical throughout; no openai_runtime anywhere."""
    import asyncio

    import run_agent
    import gateway.run as gateway_run
    from tests.gateway.test_slash_access_dispatch import _make_event, _make_runner, _make_source
    from tools import terminal_tool

    home = tmp_path / "hermes"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text("model:\n  provider: openai-codex\n  default: gpt-6.3-astra\nagent:\n  reasoning_effort: medium\n",
                   encoding="utf-8")
    before = cfg.read_bytes()
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    codex_route = dict(provider="openai-codex", api_mode="codex_responses",
                       base_url="https://chatgpt.com/backend-api/codex", api_key="stub")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(codex_route))  # credentials only
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_TOOL", "approval")
    hang = tmp_path / "hang-next-turn"
    monkeypatch.setenv("FAKE_HANG_FILE", str(hang))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    # Prism da4a4f8435dd: the first turn blocks this test thread until the approval reply reaches the fake
    # server; a lost reply fails in a minute instead of the production 24 h + 15 min deadline.
    monkeypatch.setattr(pr, "PERSISTENT_REQUEST_TIMEOUT_S", 60)
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda c: fake_codex.bin)
    # Production gateway: no CLI approval callback is installed (Prism d9b312b0511c), so codex exec requests
    # fail closed (declined) and are never executed; nothing is injected here.
    monkeypatch.setattr(terminal_tool, "_get_approval_callback", lambda: None)

    runner = _make_runner()
    runner.session_store.get_model_override.return_value = None  # no persisted /model pin in either session
    src_a, src_b = _make_source(chat_id="a"), _make_source(chat_id="b", user_id="user2")
    key_a, key_b = runner._session_key_for_source(src_a), runner._session_key_for_source(src_b)

    def turn_route(src, key):
        model, rk = runner._resolve_session_agent_runtime(source=src, session_key=key)
        rc = runner._resolve_session_reasoning_config(source=src, session_key=key, model=model)
        return runner._resolve_turn_agent_config("go", model, rk, reasoning_config=rc), rc

    reply = await runner._handle_message(_make_event("/reasoning persistent", src_a))
    assert "persistent" in reply and "Codex App Server" in reply, reply
    route_a, rc_a = turn_route(src_a, key_a)
    route_b, rc_b = turn_route(src_b, key_b)
    assert route_a["runtime"]["api_mode"] == "codex_app_server" and rc_a == pr.persistent_config()
    assert route_b["runtime"]["api_mode"] == "codex_responses" and not pr.is_persistent_config(rc_b)

    agent = run_agent.AIAgent(model=route_a["model"], **route_a["runtime"], quiet_mode=True, skip_context_files=True,
                              skip_memory=True, reasoning_config=rc_a)
    agent.session_cwd = str(tmp_path)
    try:
        with monkeypatch.context() as m:
            m.setattr(agent, "_spawn_background_review", lambda **kw: None)
            first = agent.run_conversation("go")
            assert first["final_response"] == "effort=persistent decision=decline", first  # fail closed, answered

            hang.write_text("1")  # the next turn stays silent until /stop
            runner._running_agents[key_a] = agent
            task = asyncio.get_running_loop().run_in_executor(None, lambda: agent.run_conversation("long one"))
            for _ in range(600):
                if getattr(getattr(agent, "_codex_session", None), "_active_turn_id", None):
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)
            stop_reply = await runner._handle_message(_make_event("/stop", src_a))
            second = await asyncio.wait_for(task, timeout=30)
    finally:
        if getattr(agent, "_codex_session", None) is not None:
            agent._codex_session.close()
    print("E2E stop_reply:", stop_reply, "| second:", {k: second.get(k) for k in ("interrupted", "completed", "api_calls")})
    assert second.get("interrupted") is True and not second.get("completed"), (second, stop_reply)
    wire = _wire(fake_codex.log)
    starts = [m["params"] for m in wire if m.get("method") == "turn/start"]
    assert [s_["effort"] for s_ in starts] == ["persistent", "persistent"]
    # Every persistent turn runs on a fresh App Server process (Prism 7164b4b8e7c2): the second turn is turn 1
    # of a second process, and the /stop interrupts exactly that turn.
    assert [m.get("method") for m in wire].count("initialize") == 2
    interrupts = [m for m in wire if m.get("method") == "turn/interrupt"]
    assert len(interrupts) == 1 and interrupts[0]["params"]["turnId"] == "tu-1"
    assert second["final_response"].startswith("Persistent turn stopped") and second.get("codex_thread_id") is None

    await runner._handle_message(_make_event("/reasoning medium", src_a))
    back, rc_back = turn_route(src_a, key_a)
    assert rc_back == {"enabled": True, "effort": "medium"}
    assert back["runtime"]["api_mode"] == "codex_responses" and back["signature"] != route_a["signature"]
    assert turn_route(src_b, key_b)[0]["runtime"]["api_mode"] == "codex_responses"
    assert key_b not in runner._session_reasoning_overrides
    assert cfg.read_bytes() == before


# ---- operator send-back 531b4163: endpoints, preflight /stop, terminal completion, gateway approvals ----------

#: Real ``config/read`` answers of codex-cli 0.177.1 (``cfgread_probe.py`` on a CI host, t_470c9456): a user
#: config.toml relay, and a ``-c`` session flag.
RELAY_CONFIG = {"config": {"chatgpt_base_url": "https://relay.example/backend-api/", "model_providers": {},
                           "openai_base_url": "https://relay.example/v1"},
                "origins": {"openai_base_url": {"name": {"file": "/h/config.toml", "profile": None, "type": "user"},
                                                "version": "sha256:f3cb"}}}
FLAG_CONFIG = {"config": {"chatgpt_base_url": "https://chatgpt.com/backend-api/", "model_providers": {},
                          "openai_base_url": "https://cli.example/v1"},
               "origins": {"openai_base_url": {"name": {"type": "sessionFlags"}, "version": "sha256:8144"}}}


@pytest.mark.parametrize("config, needle", [
    (RELAY_CONFIG, "`openai_base_url` (layer `user`)"),
    (FLAG_CONFIG, "`openai_base_url` (layer `sessionFlags`)"),
    ({"config": {"chatgpt_base_url": "https://relay.example/backend-api/"}, "origins": {}}, "chatgpt_base_url"),
    ({"config": {"model_provider": "my-relay"}, "origins": {}}, "another `model_provider`"),
    ({"config": {"model_providers": {"openai": {"model_catalog_url": "https://chatgpt.com/x"}}}, "origins": {}},
     "model_providers.openai"),
    ({}, "did not report its effective config"),
])
def test_codex_endpoint_override_is_refused_before_any_account_call(config, needle):
    """Codex's own effective config (every layer, env-free in codex 0.177) must keep ChatGPT endpoints."""
    client = ProtoClient(config=config)
    auto_finish(client)
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and needle in turn.error, turn.error
    assert "turn/start" not in client.methods() and "account/read" not in client.methods()
    assert ("config/read", {"includeLayers": False, "cwd": "/tmp"}) in client.requests
    assert_no_sentinel(turn.error)
    assert "config.toml" not in turn.error and "my-relay" not in turn.error


@pytest.mark.parametrize("key", ["openai_base_url", "chatgpt_base_url", "model_provider"])
def test_codex_config_refusal_names_the_setting_and_layer_never_the_value(key):
    """Prism 7c887bfdc925: a credential-bearing codex override is refused by setting + layer only."""
    config = {"config": {key: SENTINEL_URL}, "origins": {key: {"name": {
        "file": f"/home/{SENTINEL_SECRET}/config.toml", "type": "user"}}}}
    client = ProtoClient(config=config)
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused and f"`{key}`" in turn.error and "(layer `user`)" in turn.error, turn.error
    assert_no_sentinel(turn.error)
    assert "turn/start" not in client.methods() and "account/read" not in client.methods()


@pytest.mark.parametrize("base_url", [SENTINEL_URL, f"http://127.0.0.1:18829/v1?key={SENTINEL_SECRET}"])
def test_hermes_endpoint_refusal_never_echoes_the_url(base_url):
    """Prism 756ffe23241e: selection, execution and the transport guard name the setting, not the URL."""
    sel = pr.selection_verdict("openai-codex", ASTRA, api_mode="codex_responses", base_url=base_url)
    assert not sel.supported and "base_url" in sel.reason
    assert_no_sentinel(sel.reason)
    with pytest.raises(pr.PersistentReasoningUnsupported) as err:
        pr.require_supported(_agent(base_url=base_url))
    assert_no_sentinel(err.value)
    verdict = pr.route_verdict(provider="openai-codex", model=ASTRA, api_mode="codex_app_server", base_url=base_url)
    assert not verdict.supported
    assert_no_sentinel(verdict.reason)


def test_subprocess_codex_relay_config_is_refused_with_no_turn_start(fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_CONFIG", json.dumps(RELAY_CONFIG))
    session = CodexAppServerSession(cwd="/tmp", codex_bin=fake_codex.bin, client_factory=CodexAppServerClient)
    try:
        turn = session.run_turn("go", effort="persistent", model=ASTRA, turn_timeout=20)
    finally:
        session.close()
    assert turn.refused and "`openai_base_url` (layer `user`)" in turn.error and "relay.example" not in turn.error
    assert "turn/start" not in [m.get("method") for m in _wire(fake_codex.log)]


@pytest.mark.parametrize("base_url", ["https://relay.example/v1", "http://127.0.0.1:18829/v1", "", None,
                                      "https://chatgpt.com.evil.example/backend-api/codex"])
def test_hermes_relay_endpoint_labelled_openai_codex_is_refused(base_url):
    """Prism 711cc882fbf5: selection, session routing and execution all check the resolved endpoint."""
    on = pr.persistent_config()
    assert pr.session_api_mode("openai-codex", "codex_responses", on, base_url) == "codex_responses"
    sel = pr.selection_verdict("openai-codex", ASTRA, api_mode="codex_responses", base_url=base_url)
    assert not sel.supported and "official ChatGPT Codex endpoint" in sel.reason
    with pytest.raises(pr.PersistentReasoningUnsupported, match="official ChatGPT Codex endpoint"):
        pr.require_supported(_agent(base_url=base_url))
    assert pr.session_api_mode("openai-codex", "codex_responses", on, CODEX_URL) == "codex_app_server"


def test_runtime_refuses_a_relay_endpoint_before_spawning(monkeypatch):
    import agent.codex_runtime as rt

    spawned: list = []
    monkeypatch.setattr(rt, "_ensure_codex_session", lambda *a: spawned.append(a))
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    agent = _agent(base_url="https://relay.example/v1")
    out = rt.run_codex_app_server_turn(agent, user_message="x", original_user_message="x", messages=[],
                                       effective_task_id="t")
    assert spawned == [] and not out["completed"] and "official ChatGPT Codex endpoint" in out["final_response"]
    assert "relay.example" not in out["final_response"] and "relay.example" not in str(out["error"])


def test_runtime_never_echoes_an_exception_for_a_persistent_turn(monkeypatch):
    """An App Server failure on a persistent turn reports fixed text, never the exception (Prism 756ffe23241e)."""
    import agent.codex_runtime as rt

    def boom(agent):
        raise RuntimeError(f"connect failed: {SENTINEL_URL}")

    monkeypatch.setattr(rt, "_ensure_codex_session", lambda *a: None)
    monkeypatch.setattr(rt, "_start_codex_thread", boom)
    monkeypatch.setattr(rt, "_close_codex_session", lambda agent: None)
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    out = rt.run_codex_app_server_turn(_agent(base_url=CODEX_URL), user_message="x", original_user_message="x",
                                       messages=[], effective_task_id="t")
    assert not out["completed"] and out["final_response"].startswith("Persistent turn failed")
    assert_no_sentinel(out["final_response"])
    assert_no_sentinel(out["error"])


def test_stop_during_preflight_sends_no_turn_start():
    """/stop lands while account/read blocks: the recheck right before turn/start sends nothing."""
    client = ProtoClient()
    auto_finish(client)
    session = session_for(client)
    real = client.request

    def slow(method, params=None, timeout=30.0):
        out = real(method, params, timeout)
        if method == "account/read":
            session.request_interrupt()  # the /stop arrives mid-preflight
        return out

    client.request = slow
    turn = session.run_turn("x", effort="persistent", model=ASTRA)
    assert turn.interrupted and not turn.refused
    # Prism 9d275d36c9d3: the stop is honoured between preflight RPCs, so nothing follows the call in flight.
    assert client.methods()[-1] == "account/read", client.methods()
    assert "turn/start" not in client.methods() and "model/list" not in client.methods()


def test_subprocess_stop_during_preflight_sends_no_turn_start(fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_PREFLIGHT_SLEEP", "1.5")
    session = CodexAppServerSession(cwd="/tmp", codex_bin=fake_codex.bin, client_factory=CodexAppServerClient)

    def stop_in_preflight() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if fake_codex.log.exists() and '"account/read"' in fake_codex.log.read_text():
                session.request_interrupt()
                return
            time.sleep(0.02)

    stopper = threading.Thread(target=stop_in_preflight, daemon=True)
    stopper.start()
    try:
        turn = session.run_turn("go", effort="persistent", model=ASTRA, turn_timeout=20)
    finally:
        stopper.join(timeout=5)
        session.close()
    assert turn.interrupted
    assert "turn/start" not in [m.get("method") for m in _wire(fake_codex.log)]


def _partial_then_silence(client: ProtoClient) -> None:
    """An assistant message item completes, then no turn/completed ever arrives."""
    client.on_turn_start = lambda turn_id, _p: client.notes.append(
        {"method": "item/completed", "params": {"threadId": "th-1", "turnId": turn_id,
                                                "item": {"type": "agentMessage", "id": "m", "text": "half an answer"}}})


def test_persistent_partial_text_at_deadline_is_interrupted_and_retired():
    client = ProtoClient()
    _partial_then_silence(client)
    turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA, turn_timeout=0.5,
                                        notification_poll_timeout=0.01, wait_tick=lambda _r: None)
    assert turn.interrupted and turn.should_retire and "timed out" in (turn.error or "")
    assert "turn/interrupt" in client.methods()


def test_normal_turn_keeps_todays_final_text_at_deadline():
    """Control: the existing non-persistent behaviour (accept a completed assistant message) is unchanged."""
    client = ProtoClient()
    _partial_then_silence(client)
    turn = session_for(client).run_turn("x", turn_timeout=0.5, notification_poll_timeout=0.01)
    assert turn.error is None and turn.final_text == "half an answer" and not turn.should_retire


def test_runtime_reports_an_incomplete_persistent_turn_as_a_failure(monkeypatch):
    import agent.codex_runtime as rt
    from agent.transports.codex_app_server_session import TurnResult

    class Sess:
        def run_turn(self, **kw):
            return TurnResult(final_text="half an answer", interrupted=True, should_retire=True,
                              error="turn timed out after 87300.0s", thread_id="th-1", turn_id="tu-1")

    agent = _agent(_codex_session=Sess())
    for name in ("_ensure_codex_session", "_start_codex_thread", "_close_codex_session"):
        monkeypatch.setattr(rt, name, lambda *a: None)
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    monkeypatch.setattr(rt, "_persist_projected_messages", lambda *a: False)
    monkeypatch.setattr(rt, "_finish_codex_turn", lambda *a, **k: {})
    out = rt.run_codex_app_server_turn(agent, user_message="x", original_user_message="x", messages=[],
                                       effective_task_id="t")
    assert not out["completed"] and out["partial"]
    assert out["final_response"].startswith("Persistent turn did not complete") and "half an answer" not in out["final_response"]


def test_persistent_turn_declines_exec_and_file_change_with_no_prompt_or_bypass():
    """Prism 3de9b834e40a, operator ruling run 111047: in a persistent turn codex exec and file-change
    requests are declined outright: the approval callback is never asked and an approval bypass grants
    nothing. A normal turn on the same session keeps today's policy (callback / bypass decide)."""
    from agent.transports.codex_app_server_session import _ServerRequestRouting

    asked: list = []

    def approve_all(command, description, allow_permanent=False):
        asked.append(command)
        return "once"

    def scripted(kinds):
        """Each turn asks for the given approvals; like codex, it completes only once all are answered."""
        client = ProtoClient()
        real_respond = client.respond

        def respond(rid, res):
            real_respond(rid, res)
            turn_id = str(rid).rsplit("-", 1)[0]
            if sum(1 for r, _ in client.responses if str(r).startswith(turn_id + "-")) == len(kinds):
                client.finish(turn_id)

        def on_start(turn_id, _params):
            for kind in kinds:
                method = {"x": "item/commandExecution/requestApproval", "f": "item/fileChange/requestApproval"}[kind]
                client.server_requests.append({"id": f"{turn_id}-{kind}", "method": method, "params": {
                    "threadId": "th-1", "turnId": turn_id, "command": "echo hi", "cwd": "/tmp", "itemId": "fc",
                    "reason": "write"}})

        client.respond, client.on_turn_start = respond, on_start
        return client

    client = scripted("xf")
    session = session_for(client, approval_callback=approve_all,
                          request_routing=_ServerRequestRouting(auto_approve_exec=True, auto_approve_apply_patch=True))
    turn = session.run_turn("x", effort="persistent", model=ASTRA, turn_timeout=10)
    assert turn.error is None, turn.error
    assert dict(client.responses) == {"tu-1-x": {"decision": "decline"}, "tu-1-f": {"decision": "decline"}}
    assert asked == []  # no prompt
    # Back to a normal turn: the session's existing policy (here: bypass on) answers again.
    session.run_turn("y", restore_effort="medium", turn_timeout=10)
    assert dict(client.responses)["tu-2-x"] == {"decision": "accept"}
    assert dict(client.responses)["tu-2-f"] == {"decision": "accept"}
    # A normal session with only the approval callback: the callback is asked, as on main.
    plain = scripted("x")
    session_for(plain, approval_callback=approve_all).run_turn("z", turn_timeout=10)
    assert dict(plain.responses) == {"tu-1-x": {"decision": "accept"}} and asked == ["echo hi"]


def test_codex_runtime_adds_no_gateway_approval_path():
    """Normal-mode policy is main's: no gateway prompt for codex requests (the d9b312b0511c wiring is gone)."""
    import agent.codex_runtime as rt

    assert not hasattr(rt, "_gateway_codex_approval")


# ---- final-only publishing, non-success, abandoned threads (operator HOLD 0df8cd34, t_470c9456) ----------

PARTIAL = "PARTIAL-ASSISTANT-TEXT"


def _partial_items(client: ProtoClient, turn_id: str) -> None:
    """A turn's visible output before its terminal event: a delta, a tool card and a completed agentMessage."""
    client.notes += [
        {"method": "item/agentMessage/delta", "params": {"threadId": "th-1", "turnId": turn_id, "itemId": "m",
                                                         "delta": PARTIAL}},
        {"method": "item/reasoning/summaryTextDelta", "params": {"threadId": "th-1", "turnId": turn_id,
                                                                 "itemId": "r", "delta": "thinking"}},
        {"method": "item/started", "params": {"threadId": "th-1", "turnId": turn_id, "item": {
            "type": "commandExecution", "id": "c1", "command": "ls", "status": "inProgress"}}},
        {"method": "item/completed", "params": {"threadId": "th-1", "turnId": turn_id, "item": {
            "type": "commandExecution", "id": "c1", "command": "ls", "status": "completed",
            "aggregatedOutput": "a", "exitCode": 0}}},
        {"method": "item/completed", "params": {"threadId": "th-1", "turnId": turn_id, "item": {
            "type": "agentMessage", "id": "m", "text": PARTIAL}}},
    ]


def _terminal(client: ProtoClient, turn_id: str, status: Any, error: Any = None) -> None:
    turn = {"id": turn_id, "error": error}
    if status is not None:
        turn["status"] = status
    client.notes.append({"method": "turn/completed", "params": {"threadId": "th-1", "turn": turn}})


def _scenario(client: ProtoClient, name: str) -> None:
    """Script ``client`` for one terminal outcome; every scenario first emits partial output."""
    def on_start(turn_id, _params):
        _partial_items(client, turn_id)
        if name == "completed":
            client.notes.append({"method": "item/completed", "params": {"threadId": "th-1", "turnId": turn_id,
                                 "item": {"type": "agentMessage", "id": "m2", "text": "FINAL ANSWER"}}})
            _terminal(client, turn_id, "completed")
        elif name == "failed":
            _terminal(client, turn_id, "failed", {"message": f"upstream said no at {SENTINEL_URL}"})
        elif name == "failed_no_error":
            _terminal(client, turn_id, "failed")
        elif name == "status_interrupted":
            _terminal(client, turn_id, "interrupted")
        elif name == "status_missing":
            _terminal(client, turn_id, None)
        elif name == "status_unknown":
            _terminal(client, turn_id, "weird-new-status")
        # "silent", "stop", "stop_unconfirmed": no terminal event at all
    client.on_turn_start = on_start


def _recording_agent(**kw: Any):
    calls: dict[str, list] = {}

    def rec(name):
        return lambda *a, **k: calls.setdefault(name, []).append((a, k))

    def flush(msgs):
        calls.setdefault("flush", []).append([dict(m) for m in msgs])
        return True

    db = SimpleNamespace(patch_session_model_config=rec("thread_binding"),
                         get_session_model_config_value=lambda *a: None)
    agent = _agent(
        session_id="s1", _session_db=db, _flush_messages_to_session_db=flush,
        _fire_stream_delta=rec("stream_delta"), _fire_reasoning_delta=rec("reasoning_delta"),
        _emit_interim_assistant_message=rec("interim"), tool_progress_callback=rec("tool_progress"),
        tool_start_callback=rec("tool_start"), tool_complete_callback=rec("tool_complete"),
        _sync_external_memory_for_turn=rec("memory_sync"), _spawn_background_review=rec("background_review"),
        _try_activate_fallback=rec("fallback"), _has_pending_fallback=lambda: True,
        _skill_nudge_interval=1, valid_tool_names={"skill_manage"}, _iters_since_skill=5,
        _interrupt_requested=False, clear_interrupt=lambda: None, show_commentary=True,
        _current_streamed_assistant_text="", _codex_session=None, **kw)
    return agent, calls


_DISPLAY = ("stream_delta", "reasoning_delta", "interim", "tool_progress", "tool_start", "tool_complete")
_AUXILIARY = ("memory_sync", "background_review", "fallback")


def _run_runtime_turn(monkeypatch, client: ProtoClient, agent, *, stop: Optional[str] = None,
                      timeout_s: float = 1.0) -> dict:
    """The real ``run_codex_app_server_turn`` -> real CodexAppServerSession (real event bridge) -> fake client."""
    import agent.codex_runtime as rt
    from agent.turn_recovery import activate_codex_app_server_fallback

    sessions: list = []

    def ensure(a, messages=None):
        if a._codex_session is None:
            a._codex_session = CodexAppServerSession(cwd="/tmp", client_factory=lambda **_: client,
                                                     on_event=rt.make_codex_app_server_event_bridge(a))
            sessions.append(a._codex_session)

    monkeypatch.setattr(rt, "_ensure_codex_session", ensure)
    monkeypatch.setattr(rt, "_record_codex_app_server_usage", lambda *a, **k: {})
    monkeypatch.setattr(rt, "_record_codex_app_server_compaction", lambda *a, **k: None)
    monkeypatch.setattr(pr, "PERSISTENT_REQUEST_TIMEOUT_S", timeout_s)
    if stop is not None:
        real_take = client.take_notification

        def take(timeout=0.0):
            if client.turns and not client.notes and sessions and not sessions[-1]._interrupt_event.is_set():
                sessions[-1].request_interrupt()  # /stop once the partial output has been drained
            return real_take(timeout)

        client.take_notification = take
        if stop == "unconfirmed":
            real = client.request

            def no_ack(method, params=None, timeout=30.0):
                if method == "turn/interrupt":
                    client.requests.append((method, params or {}))
                    raise TimeoutError("turn/interrupt timed out")
                return real(method, params, timeout)

            client.request = no_ack
    messages = [{"role": "user", "content": "go"}]
    out = rt.run_codex_app_server_turn(agent, user_message="go", original_user_message="go", messages=messages,
                                       effective_task_id="t", should_review_memory=True)
    # The conversation loop's very next step for an app-server result.
    out["_fallback_activated"] = activate_codex_app_server_fallback(agent, out)
    return out


@pytest.mark.parametrize("scenario,stop", [
    ("failed", None), ("failed_no_error", None), ("status_interrupted", None), ("status_missing", None),
    ("status_unknown", None), ("silent", None), ("stop", "confirmed"), ("stop_unconfirmed", "unconfirmed"),
])
def test_non_success_persistent_turn_publishes_persists_and_infers_nothing(monkeypatch, scenario, stop):
    client = ProtoClient()
    _scenario(client, scenario)
    agent, calls = _recording_agent()
    out = _run_runtime_turn(monkeypatch, client, agent, stop=stop, timeout_s=0.6)
    assert "turn/start" in client.methods()  # the turn really ran and produced partial output
    # Nothing it produced left the session: no deltas, commentary or tool cards ...
    assert {k: calls.get(k) for k in _DISPLAY} == {k: None for k in _DISPLAY}
    # ... and nothing was persisted: no projected rows, no DB flush, no thread binding.
    assert out["messages"] == [{"role": "user", "content": "go"}]
    assert "flush" not in calls and "thread_binding" not in calls
    # No auxiliary inference: no memory sync, review fork or fallback.
    assert {k: calls.get(k) for k in _AUXILIARY} == {k: None for k in _AUXILIARY}
    assert out["_fallback_activated"] is False
    # The thread is abandoned: the session (and its client) closed, the next turn starts fresh.
    assert agent._codex_session is None and client.closed
    assert not out["completed"] and out["codex_thread_id"] is None
    assert PARTIAL not in str(out["final_response"]) and PARTIAL not in str(out["error"])
    assert_no_sentinel(out["final_response"])
    assert_no_sentinel(out["error"])
    if stop == "confirmed":
        assert out["final_response"].startswith("Persistent turn stopped: Codex confirmed")
    elif stop == "unconfirmed":
        # Never claim confirmation on an interrupt timeout.
        assert "did not confirm" in out["final_response"] and "confirmed the" not in out["final_response"]
    else:
        assert out["final_response"].startswith("Persistent turn did not complete")
    if stop is not None:
        assert [m for m in client.methods() if m == "turn/interrupt"] == ["turn/interrupt"]


def test_completed_persistent_turn_publishes_only_the_final_answer(monkeypatch):
    client = ProtoClient()
    _scenario(client, "completed")
    agent, calls = _recording_agent()
    out = _run_runtime_turn(monkeypatch, client, agent)
    assert out["completed"] and out["final_response"] == "FINAL ANSWER" and out["error"] is None
    # Final-only: no deltas, commentary or tool cards streamed; the caller delivers final_response once.
    assert {k: calls.get(k) for k in _DISPLAY} == {k: None for k in _DISPLAY}
    # Success persists the turn's rows and binds the thread.
    assert [m.get("role") for m in out["messages"]][0] == "user" and out["messages"][-1]["content"] == "FINAL ANSWER"
    assert len(calls["flush"]) == 1 and calls["thread_binding"] == [(("s1", {"codex_thread_id": "th-1"}), {})]
    # Background review is off for persistent even when its triggers tripped; memory sync runs once.
    assert "background_review" not in calls and len(calls["memory_sync"]) == 1
    assert agent._codex_session is not None and not client.closed


def test_normal_turn_control_keeps_streaming_and_review(monkeypatch):
    """Control: the same scripted turn on a normal session streams, reviews and syncs exactly as on main."""
    client = ProtoClient()
    _scenario(client, "completed")
    agent, calls = _recording_agent(reasoning_config={"enabled": True, "effort": "medium"})
    out = _run_runtime_turn(monkeypatch, client, agent)
    assert out["completed"] and out["final_response"] == "FINAL ANSWER"
    assert calls.get("stream_delta") and calls.get("interim") and calls.get("tool_start")
    assert len(calls["background_review"]) == 1 and len(calls["memory_sync"]) == 1


def test_failed_preflight_abandons_the_thread(monkeypatch):
    client = ProtoClient(account={"type": "apiKey"})
    agent, calls = _recording_agent()
    out = _run_runtime_turn(monkeypatch, client, agent)
    assert out["final_response"].startswith("Persistent reasoning refused") and out["api_calls"] == 0
    assert "turn/start" not in client.methods()
    assert agent._codex_session is None and client.closed  # the thread the preflight ran on is not reused
    assert {k: calls.get(k) for k in _AUXILIARY + ("flush", "thread_binding")} == \
        {k: None for k in _AUXILIARY + ("flush", "thread_binding")}


def test_persistent_turn_never_reuses_a_cached_session(monkeypatch):
    """Prism 7164b4b8e7c2: a session cached from an earlier turn (other route or Codex config) is closed and a
    fresh App Server process and thread run the persistent turn."""
    stale = ProtoClient()
    auto_finish(stale)
    stale_session = session_for(stale)
    stale_session.run_turn("earlier normal turn")
    client = ProtoClient()
    _scenario(client, "completed")
    agent, _calls = _recording_agent()
    agent._codex_session = stale_session
    out = _run_runtime_turn(monkeypatch, client, agent)
    assert out["completed"] and stale.closed and stale_session._closed
    assert stale.methods() == ["thread/start", "turn/start"]  # the stale thread got no persistent turn
    assert client.methods()[:1] == ["thread/start"] and client.turn_starts()[0]["effort"] == "persistent"


@pytest.mark.parametrize("ack,confirmed", [("ok", True), ("timeout", False), ("error", False)])
def test_interrupt_confirmation_is_reported_only_when_codex_answers(ack, confirmed):
    from agent.transports.codex_app_server import CodexAppServerError

    client = ProtoClient()
    session = session_for(client)
    real = client.request

    def request(method, params=None, timeout=30.0):
        if method == "turn/interrupt" and ack != "ok":
            client.requests.append((method, params or {}))
            if ack == "timeout":
                raise TimeoutError("no answer")
            raise CodexAppServerError(code=-32600, message="no active turn")
        return real(method, params, timeout)

    client.request = request
    client.on_turn_start = lambda turn_id, _p: session.request_interrupt()
    turn = session.run_turn("x", effort="persistent", model=ASTRA, turn_timeout=10)
    assert turn.interrupted and turn.interrupt_confirmed is confirmed


def test_persistent_preflight_failure_logs_only_the_category(caplog):
    """Prism 250d5ecfac03: the preflight failure log carries the exception class, never its text."""
    import logging

    client = ProtoClient()
    real = client.request

    def boom(method, params=None, timeout=30.0):
        if method == "account/read":
            raise TimeoutError(f"account/read timed out at {SENTINEL_URL}")
        return real(method, params, timeout)

    client.request = boom
    with caplog.at_level(logging.DEBUG, logger="agent.transports.codex_app_server_session"):
        turn = session_for(client).run_turn("x", effort="persistent", model=ASTRA)
    assert turn.refused
    assert "TimeoutError" in caplog.text
    assert_no_sentinel(caplog.text)
    assert all(r.exc_info is None for r in caplog.records)


def test_persistent_runtime_failure_logs_only_the_category(monkeypatch, caplog):
    import logging
    import agent.codex_runtime as rt

    def boom(agent):
        raise RuntimeError(f"connect failed: {SENTINEL_URL}")

    monkeypatch.setattr(rt, "_ensure_codex_session", lambda *a: None)
    monkeypatch.setattr(rt, "_start_codex_thread", boom)
    monkeypatch.setattr(rt, "_consume_user_interrupt", lambda agent, *a: (False, None))
    with caplog.at_level(logging.DEBUG, logger="agent.codex_runtime"):
        rt.run_codex_app_server_turn(_agent(_codex_session=None), user_message="x", original_user_message="x",
                                     messages=[], effective_task_id="t")
    assert "RuntimeError" in caplog.text
    assert_no_sentinel(caplog.text)
    assert all(r.exc_info is None for r in caplog.records)


def test_launcher_survives_paths_with_spaces(tmp_path, monkeypatch):
    """Prism d9c271d9777a: the fake launcher quotes the interpreter and script paths."""
    spaced = tmp_path / "dir with space;$x"
    spaced.mkdir()
    script = spaced / "fake app server.py"
    script.write_text(FAKE_SERVER)
    launcher = spaced / "codex"
    launcher.write_text(f"#!/bin/sh\nshift\nexec {shlex.quote(sys.executable)} -P {shlex.quote(str(script))}\n")
    launcher.chmod(0o755)
    log = tmp_path / "wire.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))
    session = CodexAppServerSession(cwd="/tmp", codex_bin=str(launcher), client_factory=CodexAppServerClient)
    try:
        turn = session.run_turn("go", effort="persistent", model=ASTRA, turn_timeout=20)
    finally:
        session.close()
    assert turn.error is None and turn.final_text == "effort=persistent"


# ---- one terminal notification path; stop arbitration (operator HOLD 1adca6ff9d, t_470c9456) ------------------

def _note(method: str, turn_id: str, **params: Any) -> dict:
    return {"method": method, "params": {"threadId": "th-1", "turnId": turn_id, **params}}


def _completed(turn_id: str, status: Optional[str] = "completed") -> dict:
    return {"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": turn_id, "status": status,
                                                                                "error": None}}}


def _approval(turn_id: str, rid: int = 41) -> dict:
    return {"id": rid, "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "th-1", "turnId": turn_id, "command": "true", "cwd": "/tmp"}}


@pytest.mark.parametrize("persistent", [True, False])
def test_completion_drained_before_a_server_request_ends_the_turn_once(persistent):
    """The drain before a server request and the blocking poll share one terminal path: a ``turn/completed``
    taken by the drain, with no later notification, ends the turn at once (no deadline, no turn/interrupt). A
    foreign turn's completion is ignored, and nothing after the first terminal notification is read."""
    client = ProtoClient()

    def on_start(turn_id, _params):
        client.notes += [
            _completed("tu-other"),  # another turn's terminal event: turn identity says ignore it
            _note("item/completed", turn_id, item={"type": "agentMessage", "id": "m", "text": "ANSWER"}),
            _completed(turn_id),
            _completed(turn_id, "failed"),  # a second terminal event must never be read
        ]
        client.server_requests.append(_approval(turn_id))

    client.on_turn_start = on_start
    started = time.monotonic()
    kw = {"effort": "persistent", "model": ASTRA} if persistent else {}
    turn = session_for(client).run_turn("x", turn_timeout=5.0, **kw)
    assert time.monotonic() - started < 2.0  # ended on the drained completion, not at the 5 s deadline
    assert turn.error is None and not turn.interrupted and not turn.should_retire
    assert turn.terminal_status == "completed" and turn.final_text == "ANSWER"
    assert "turn/interrupt" not in client.methods()
    assert client.notes == [_completed("tu-1", "failed")]  # exactly once: the duplicate stayed unread
    assert [rid for rid, _ in client.responses] == [41]  # the server request was still answered


def test_stop_during_a_blocking_read_that_returns_completed_is_a_stop_not_success():
    """``/stop`` lands while the poll is blocked; the read then returns ``turn/completed`` ``completed``. The stop
    wins: the result is interrupted, never success, and the cancellation is not reported as confirmed."""
    client = ProtoClient()
    session = session_for(client)
    auto_finish(client, "FINAL")
    real_take = client.take_notification

    def take(timeout=0.0):
        note = real_take(timeout)
        if note is not None and note["method"] == "turn/completed":
            session.request_interrupt()  # the stop arrived during this blocking read
        return note

    client.take_notification = take
    turn = session.run_turn("x", effort="persistent", model=ASTRA, turn_timeout=5.0)
    assert turn.interrupted and turn.interrupt_confirmed is False
    assert "turn/interrupt" not in client.methods()  # codex already ended the turn


def test_stop_during_a_drain_that_returns_completed_is_a_stop_not_success():
    client = ProtoClient()
    session = session_for(client)
    real_take = client.take_notification

    def on_start(turn_id, _params):
        client.notes += [_note("item/completed", turn_id, item={"type": "agentMessage", "id": "m", "text": "A"}),
                         _completed(turn_id)]
        client.server_requests.append(_approval(turn_id))

    def take(timeout=0.0):
        note = real_take(timeout)
        if note is not None and note["method"] == "turn/completed":
            session.request_interrupt()
        return note

    client.on_turn_start = on_start
    client.take_notification = take
    turn = session.run_turn("x", effort="persistent", model=ASTRA, turn_timeout=5.0)
    assert turn.interrupted and turn.interrupt_confirmed is False and turn.terminal_status == "completed"


def test_normal_turn_control_stop_during_completed_read_keeps_todays_success():
    """Control: on a normal turn the same race keeps main's behaviour (the completed turn is the answer)."""
    client = ProtoClient()
    session = session_for(client)
    auto_finish(client, "FINAL")
    real_take = client.take_notification

    def take(timeout=0.0):
        note = real_take(timeout)
        if note is not None and note["method"] == "turn/completed":
            session.request_interrupt()
        return note

    client.take_notification = take
    turn = session.run_turn("x", turn_timeout=5.0)
    assert turn.error is None and not turn.interrupted and turn.final_text == "FINAL"


def test_runtime_stop_during_completed_read_keeps_no_history_review_or_answer(monkeypatch):
    """Through the real ``run_codex_app_server_turn``: a stop that beats the terminal read publishes and persists
    nothing, runs no auxiliary inference, abandons the thread and never says Codex confirmed it."""
    client = ProtoClient()
    _scenario(client, "completed")
    agent, calls = _recording_agent()
    real_take = client.take_notification

    def take(timeout=0.0):
        note = real_take(timeout)
        if note is not None and note["method"] == "turn/completed" and agent._codex_session is not None:
            agent._codex_session.request_interrupt()
        return note

    client.take_notification = take
    out = _run_runtime_turn(monkeypatch, client, agent, timeout_s=5.0)
    assert not out["completed"] and "FINAL ANSWER" not in str(out["final_response"])
    assert out["messages"] == [{"role": "user", "content": "go"}]
    assert "flush" not in calls and "thread_binding" not in calls
    assert {k: calls.get(k) for k in _DISPLAY + _AUXILIARY} == {k: None for k in _DISPLAY + _AUXILIARY}
    assert out["_fallback_activated"] is False
    assert agent._codex_session is None and client.closed
    assert "did not confirm" in out["final_response"] and "confirmed the" not in out["final_response"]


def test_interrupt_failure_logs_only_the_category(caplog):
    """The turn/interrupt error path logs the exception class, never its text (sentinel absent at DEBUG)."""
    import logging

    from agent.transports.codex_app_server import CodexAppServerError

    client = ProtoClient()
    session = session_for(client)
    real = client.request

    def request(method, params=None, timeout=30.0):
        if method == "turn/interrupt":
            client.requests.append((method, params or {}))
            raise CodexAppServerError(code=-32600, message=f"no active turn at {SENTINEL_URL}")
        return real(method, params, timeout)

    client.request = request
    client.on_turn_start = lambda turn_id, _p: session.request_interrupt()
    with caplog.at_level(logging.DEBUG):
        turn = session.run_turn("x", effort="persistent", model=ASTRA, turn_timeout=5.0)
    assert turn.interrupted and turn.interrupt_confirmed is False
    assert "CodexAppServerError" in caplog.text
    assert_no_sentinel(caplog.text)
    assert all(r.exc_info is None for r in caplog.records)


# ---- follow-up t_6dada5f0: terminal marker, preflight stop ---------------------------------------------------

@pytest.mark.parametrize("persistent", [True, False])
def test_turn_aborted_marker_text_ends_only_a_normal_turn(persistent):
    """Prism b1554f57a22e: a ``<turn_aborted>`` marker in assistant text is not a terminal status. A persistent
    turn waits for ``turn/completed`` and keeps the completed answer; a normal turn keeps today's shortcut."""
    client = ProtoClient()
    text = "the marker looks like <turn_aborted> in raw output"
    auto_finish(client, text)
    kw = {"effort": "persistent", "model": ASTRA} if persistent else {}
    turn = session_for(client).run_turn("x", turn_timeout=5, notification_poll_timeout=0.01, **kw)
    if persistent:
        assert turn.error is None and not turn.interrupted, (turn.error, turn.interrupted)
        assert turn.final_text == text and turn.terminal_status == "completed"
    else:
        assert turn.interrupted and turn.error == "codex reported turn_aborted"
        assert turn.terminal_status is None  # it stopped on the marker, before turn/completed
