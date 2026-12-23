"""Control-socket ``wake`` verb (t_0fe12e34).

A detached process starts an agent turn in a chat through the gateway's own
control socket instead of minting a carrier kanban card. Routing must be the
kanban notifier's (``_build_wake_source``): the same live-routing identity
fill and phantom refusal, so a wake lands in the human's real session.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.control_socket import (
    GatewayControlServer,
    wake_gateway_session,
)
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from hermes_state import SessionDB
from run_agent import AIAgent

CHAT = "1535189663533506600"
HUMAN = "117431298246705156"
OTHER = "220000000000000001"


class RecordingAdapter:
    def __init__(self) -> None:
        self.handled: list = []

    async def send(self, chat_id, text, metadata=None):  # pragma: no cover
        return None

    async def handle_message(self, event):
        self.handled.append(event)
        # gateway.wake.admit_internal_event requires this receipt; a handler
        # returning None is not acceptance (same double as the notifier suites).
        event._gateway_accepted = True


class RaisingAdapter(RecordingAdapter):
    async def handle_message(self, event):
        raise RuntimeError("adapter refused")


class NonPushAdapter(RecordingAdapter):
    supports_async_delivery = False


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / ".hermes").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    s = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    s._db = SessionDB(db_path=tmp_path / "state.db")
    return s


def _runner(store, adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.adapters = {Platform.DISCORD: adapter}
    runner.session_store = store
    return runner


def _human_turn(store, user_id=HUMAN):
    return store.get_or_create_session(
        SessionSource(
            platform=Platform.DISCORD, chat_id=CHAT, chat_type="group",
            user_id=user_id,
        )
    )


def _params(**kw):
    p = {"platform": "discord", "chat_id": CHAT, "chat_type": "group",
         "text": "dispatch finished: brief at /tmp/x.md"}
    p.update(kw)
    return p


# -- completion fallback admission (t_4f28d7a7) -------------------------------

@pytest.fixture
def capped_primary_routes(store, tmp_path, monkeypatch):
    """Real profile config/chain and health selector; only provider I/O is fake."""
    from hermes_cli import kanban_provider_health as health
    from hermes_cli import profiles

    home = tmp_path / "route-home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model:\n  provider: zai\n  default: glm-5.1\n"
        "fallback_providers:\n  - provider: deepseek\n    model: deepseek-v4-flash\n"
    )
    monkeypatch.setattr(profiles, "resolve_profile_env", lambda p: str(home))
    monkeypatch.setattr(health, "configured_probes", lambda: {
        "zai": "https://primary.invalid/health", "deepseek": "https://fallback.invalid/health"})
    monkeypatch.setattr(health, "configured_pool_health_urls", lambda: {})
    monkeypatch.setattr(health, "configured_min_eligible", lambda: 1)
    monkeypatch.setattr(health, "configured_box_health", lambda: False)
    available = {"deepseek": True}
    seen = []

    def fetch(url, cache, provider):
        seen.append(provider)
        return {"eligible_count": int(available.get(provider, False))}

    monkeypatch.setattr(health, "_fetch", fetch)
    return available, seen


def test_capped_primary_admits_completion_and_executes_configured_fallback(
    store, tmp_path, monkeypatch, capped_primary_routes,
):
    """Actual wake handler -> admitted event -> real agent loop/fallback activation.

    Do not rewrite the wake's route: execution retains normal provider/context
    resolution and selects the configured rung after the primary's quota error.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from hermes_cli.kanban_wake_gate import WakeGate
    from hermes_cli.config import load_config
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from hermes_cli.profiles import resolve_profile_env

    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *a, **k: 200000)
    token = set_hermes_home_override(resolve_profile_env("default"))
    try:
        chain = get_fallback_chain(load_config())
    finally:
        reset_hermes_home_override(token)
    with (patch("model_tools.get_tool_definitions", return_value=[]),
          patch("model_tools.check_toolset_requirements", return_value={}),
          patch("agent.process_bootstrap.OpenAI", return_value=MagicMock())):
        agent = AIAgent(api_key="fixture-primary", base_url="https://primary.invalid/v1",
                        provider="zai", model="glm-5.1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, fallback_model=chain)
    calls = []

    class QuotaError(Exception):
        status_code = 429
        response = SimpleNamespace(headers={})
        body = {"error": {"message": "rate limit exceeded"}}

    def api_call(kwargs):
        calls.append((agent.provider, agent.model))
        if agent.provider == "zai":
            raise QuotaError("rate limit exceeded")
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="completion synthesized", tool_calls=None),
            finish_reason="stop")], model=agent.model, usage=None)

    client = MagicMock()
    client.api_key = "fixture-fallback"
    client.base_url = "https://fallback.invalid/v1"
    client._custom_headers = client.default_headers = None
    monkeypatch.setattr(agent, "_interruptible_api_call", api_call)
    monkeypatch.setattr(agent, "_persist_session", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_save_trajectory", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_cleanup_task_resources", lambda *a, **k: None)
    monkeypatch.setattr("agent.auxiliary_client.resolve_provider_client", lambda *a, **k: (client, k["model"]))
    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *a, **k: 200000)

    class ExecutingAdapter(RecordingAdapter):
        async def handle_message(self, event):
            await super().handle_message(event)
            self.result = await asyncio.to_thread(agent.run_conversation, event.text)

    adapter = ExecutingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = WakeGate(
        cpu_sampler=lambda prev: (0.1, object()),
        state_file=tmp_path / "wake-gate.json")
    result = asyncio.run(runner._deliver_control_wake(_params(user_id=HUMAN)))
    assert result["delivered"] is True, result
    assert len(adapter.handled) == 1
    assert adapter.result["completed"] is True
    assert adapter.result["final_response"] == "completion synthesized"
    assert calls == [("zai", "glm-5.1"), ("deepseek", "deepseek-v4-flash")]
    assert capped_primary_routes[1] == ["zai", "deepseek"]


@pytest.mark.parametrize("fallback", [False, None])
def test_all_configured_routes_capped_defers_without_execution(store, tmp_path, capped_primary_routes, fallback):
    from hermes_cli.kanban_wake_gate import WakeGate
    from hermes_cli.profiles import resolve_profile_env
    capped_primary_routes[0]["deepseek"] = False
    if fallback is None:
        (Path(resolve_profile_env("default")) / "config.yaml").write_text(
            "model:\n  provider: zai\n  default: glm-5.1\nfallback_providers: []\n")
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = WakeGate(
        cpu_sampler=lambda prev: (0.1, object()), state_file=tmp_path / "gate.json")
    for _ in range(2):
        result = asyncio.run(runner._deliver_control_wake(_params(user_id=HUMAN)))
        assert result["delivered"] is False
        assert "capped" in result["downgraded"]
    assert adapter.handled == []


def test_saturation_still_defers_with_healthy_fallback(store, tmp_path, capped_primary_routes):
    from hermes_cli.kanban_wake_gate import WakeGate
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = WakeGate(
        cpu_sampler=lambda prev: (0.99, object()),
        dispatcher_state=lambda: {"state": "proc_paused"},
        state_file=tmp_path / "saturated.json")
    result = asyncio.run(runner._deliver_control_wake(_params(user_id=HUMAN, human_owner=True)))
    assert result["delivered"] is False
    assert result["downgraded"] == "dispatcher proc_paused"
    assert adapter.handled == []
    assert capped_primary_routes[1] == []  # host gate short-circuits before route probes


# -- routing through the shared helper ---------------------------------------

def test_wake_lands_in_the_humans_own_session(store):
    human = _human_turn(store)
    adapter = RecordingAdapter()
    result = asyncio.run(_runner(store, adapter)._deliver_control_wake(_params()))

    assert result["delivered"] is True, result
    assert len(adapter.handled) == 1
    event = adapter.handled[0]
    assert event.internal is True
    assert event.text == "dispatch finished: brief at /tmp/x.md"
    assert event.source.user_id == HUMAN
    woken = store.get_or_create_session(event.source)
    assert woken.session_key == human.session_key
    assert woken.session_id == human.session_id


def test_named_user_is_authoritative_over_live_evidence(store):
    _human_turn(store)
    adapter = RecordingAdapter()
    result = asyncio.run(
        _runner(store, adapter)._deliver_control_wake(_params(user_id=OTHER))
    )
    assert result["delivered"] is True
    assert adapter.handled[0].source.user_id == OTHER


def test_two_humans_refuse_to_pick_a_participant(store):
    _human_turn(store, HUMAN)
    _human_turn(store, OTHER)
    adapter = RecordingAdapter()
    result = asyncio.run(_runner(store, adapter)._deliver_control_wake(_params()))
    assert result["delivered"] is True
    assert adapter.handled[0].source.user_id is None


def test_thread_id_and_profile_reach_the_source(store):
    adapter = RecordingAdapter()
    result = asyncio.run(
        _runner(store, adapter)._deliver_control_wake(
            _params(chat_type="thread", thread_id="999", user_id=HUMAN)
        )
    )
    assert result["delivered"] is True
    src = adapter.handled[0].source
    assert src.thread_id == "999"
    assert src.chat_type == "thread"


@pytest.mark.parametrize("missing", ["platform", "chat_id", "text", "chat_type"])
def test_missing_required_field_is_refused_without_delivery(store, missing):
    adapter = RecordingAdapter()
    params = _params()
    params[missing] = ""
    result = asyncio.run(_runner(store, adapter)._deliver_control_wake(params))
    assert result["delivered"] is False
    assert result["error"]
    assert adapter.handled == []


def test_unknown_platform_and_missing_adapter_fail(store):
    runner = _runner(store, RecordingAdapter())
    r1 = asyncio.run(runner._deliver_control_wake(_params(platform="nope")))
    assert r1["delivered"] is False and "unknown platform" in r1["error"]
    r2 = asyncio.run(runner._deliver_control_wake(_params(platform="telegram")))
    assert r2["delivered"] is False and "no connected telegram adapter" in r2["error"]


def test_non_push_adapter_is_refused(store):
    adapter = NonPushAdapter()
    result = asyncio.run(_runner(store, adapter)._deliver_control_wake(_params()))
    assert result["delivered"] is False
    assert adapter.handled == []


def test_adapter_exception_reports_failed(store):
    result = asyncio.run(
        _runner(store, RaisingAdapter())._deliver_control_wake(_params(user_id=HUMAN))
    )
    assert result["delivered"] is False
    assert "adapter refused" in result["error"]


# -- the verb on the socket ---------------------------------------------------

def test_request_handler_receives_params(tmp_path):
    seen = []
    server = GatewayControlServer(
        home=tmp_path,
        request_handlers={"wake": lambda p: seen.append(p) or {"delivered": True}},
    )
    raw = json.dumps({"verb": "wake", "id": 3, "params": {"a": 1}}).encode()
    response = json.loads(server.handle_request_line(raw).decode())
    assert response == {"ok": True, "protocol": 1, "result": {"delivered": True}, "id": 3}
    assert seen == [{"a": 1}]


def test_non_object_params_is_an_error(tmp_path):
    server = GatewayControlServer(
        home=tmp_path, request_handlers={"wake": lambda p: {"delivered": True}},
    )
    raw = json.dumps({"verb": "wake", "params": [1]}).encode()
    response = json.loads(server.handle_request_line(raw).decode())
    assert response["ok"] is False


def test_unknown_verb_lists_wake(tmp_path):
    server = GatewayControlServer(
        home=tmp_path, request_handlers={"wake": lambda p: {}},
    )
    response = json.loads(server.handle_request_line(b'{"verb": "x"}').decode())
    assert "wake" in response["supported_verbs"]
    assert "identify" in response["supported_verbs"]


def test_client_returns_none_without_a_gateway(tmp_path):
    assert wake_gateway_session(
        tmp_path, platform="discord", chat_id=CHAT, chat_type="group", text="hi",
        timeout=0.5,
    ) is None


@pytest.mark.skipif(sys.platform == "win32", reason="unix socket transport")
def test_wake_roundtrip_over_real_socket_into_runner(tmp_path, store):
    """client -> real unix socket -> executor-thread handler -> loop coroutine
    -> runner._deliver_control_wake -> adapter.handle_message, the same
    marshalling gateway/run.py wires."""
    human = _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)

    async def scenario():
        loop = asyncio.get_running_loop()

        def handler(params):
            fut = asyncio.run_coroutine_threadsafe(
                runner._deliver_control_wake(params), loop
            )
            return fut.result(timeout=10)

        server = GatewayControlServer(
            home=tmp_path / "gw", request_handlers={"wake": handler}
        )
        (tmp_path / "gw").mkdir()
        assert await server.start()
        try:
            return await loop.run_in_executor(
                None,
                lambda: wake_gateway_session(
                    tmp_path / "gw", platform="discord", chat_id=CHAT,
                    chat_type="group", text="woken over the socket", timeout=10,
                ),
            )
        finally:
            await server.stop()

    result = asyncio.run(scenario())
    assert result is not None and result["delivered"] is True, result
    assert adapter.handled[0].text == "woken over the socket"
    woken = store.get_or_create_session(adapter.handled[0].source)
    assert woken.session_id == human.session_id


def test_query_without_params_is_unchanged_for_observation_verbs(tmp_path):
    server = GatewayControlServer(home=tmp_path, verb_handlers={"status": lambda: {"x": 1}})
    raw = json.dumps({"verb": "status"}).encode()
    assert json.loads(server.handle_request_line(raw).decode())["result"] == {"x": 1}


# -- t_51b6e95f (Prism round 1 on #1675) --------------------------------------

def _mux_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / ".hermes").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    s = SessionStore(sessions_dir=tmp_path / "sessions",
                     config=GatewayConfig(multiplex_profiles=True))
    s._db = SessionDB(db_path=tmp_path / "state.db")
    monkeypatch.setattr(SessionStore, "_active_profile_name",
                        staticmethod(lambda: "default"))
    return s


def _profile_turn(store, user_id, profile=None):
    return store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id=CHAT, chat_type="group",
                      user_id=user_id, profile=profile)
    )


def _mux_runner(store, adapter):
    runner = _runner(store, RecordingAdapter())
    runner._profile_adapters = {"coder": {Platform.DISCORD: adapter}}
    runner._active_profile_name = lambda: "default"
    return runner


def test_wake_identity_ignores_other_profiles_participants(tmp_path, monkeypatch):
    """Two profiles, two humans, one channel: the coder wake adopts coder's human."""
    store = _mux_store(tmp_path, monkeypatch)
    _profile_turn(store, OTHER)                     # default profile's human
    coder = _profile_turn(store, HUMAN, "coder")
    assert coder.session_key.startswith("agent:coder:")
    adapter = RecordingAdapter()
    result = asyncio.run(
        _mux_runner(store, adapter)._deliver_control_wake(_params(profile="coder"))
    )
    assert result["delivered"] is True, result
    src = adapter.handled[0].source
    assert src.user_id == HUMAN
    assert store.get_or_create_session(src).session_key == coder.session_key


def test_wake_never_adopts_another_profiles_participant(tmp_path, monkeypatch):
    store = _mux_store(tmp_path, monkeypatch)
    _profile_turn(store, OTHER)                     # only default has evidence
    adapter = RecordingAdapter()
    result = asyncio.run(
        _mux_runner(store, adapter)._deliver_control_wake(_params(profile="coder"))
    )
    assert result["delivered"] is True, result
    assert adapter.handled[0].source.user_id is None


class _PipeTransport:
    def __init__(self) -> None:
        self.written: list = []
        self.closed = asyncio.Event()

    def write(self, data):
        self.written.append(data)

    def is_closing(self):
        return self.closed.is_set()

    def close(self):
        self.closed.set()


def test_windows_pipe_runs_request_handlers_off_the_loop():
    """The pipe protocol must not call a (possibly blocking) handler on the loop.

    The handler is the wake shape: it schedules a coroutine on the gateway
    loop and blocks for its result. Inline on the loop thread that deadlocks
    and freezes the loop until the timeout.
    """
    import threading
    from gateway.control_socket import _PipeControlProtocol

    async def main():
        loop = asyncio.get_running_loop()
        seen = {}

        async def on_loop():
            return "ran"

        def handler(params):
            seen["thread"] = threading.get_ident()
            fut = asyncio.run_coroutine_threadsafe(on_loop(), loop)
            return {"delivered": fut.result(timeout=2)}

        server = GatewayControlServer(Path("/nonexistent"), request_handlers={"wake": handler})
        proto = _PipeControlProtocol(server)
        transport = _PipeTransport()
        proto.connection_made(transport)
        proto.data_received(json.dumps({"verb": "wake", "params": {}}).encode() + b"\n")
        await asyncio.wait_for(transport.closed.wait(), 5)
        return seen, transport.written, threading.get_ident()

    seen, written, loop_thread = asyncio.run(main())
    assert seen["thread"] != loop_thread
    assert json.loads(written[0])["result"] == {"delivered": "ran"}


# -- t_51b6e95f (Prism round 2 on #1675) --------------------------------------

def test_profile_route_resolved_before_participant_lookup(tmp_path, monkeypatch):
    """No profile in the request, chat routed to coder: the lookup must search
    coder's namespace and stamp coder, so the wake continues coder's human."""
    store = _mux_store(tmp_path, monkeypatch)
    coder = _profile_turn(store, HUMAN, "coder")
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._active_profile_name = lambda: "default"
    runner._profile_name_for_source = (
        lambda src: "coder" if src.chat_id == CHAT else None
    )
    result = asyncio.run(runner._deliver_control_wake(_params()))
    assert result["delivered"] is True, result
    src = adapter.handled[0].source
    assert src.profile == "coder"
    assert src.user_id == HUMAN
    assert store.get_or_create_session(src).session_key == coder.session_key


def test_rejected_profile_route_fails_the_wake(store):
    from gateway.profile_routing import ProfileRouteRejected

    adapter = RecordingAdapter()
    runner = _runner(store, adapter)

    def _reject(src):
        raise ProfileRouteRejected("r")

    runner._profile_name_for_source = _reject
    result = asyncio.run(runner._deliver_control_wake(_params()))
    assert result["delivered"] is False
    assert adapter.handled == []


def test_handlers_never_run_on_the_loops_default_executor(tmp_path):
    """A blocked handler must not occupy the default pool its coroutine needs.

    Shrink the loop's default executor to ONE thread. The handler blocks on a
    loop coroutine that itself does asyncio.to_thread (as handle_message can).
    On the shared default pool that deadlocks until the handler's timeout.
    """
    import concurrent.futures as cf
    import threading

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(cf.ThreadPoolExecutor(max_workers=1))
        names = {}

        async def needs_default_pool():
            return await asyncio.to_thread(lambda: "pooled")

        def handler(params):
            names["handler"] = threading.current_thread().name
            fut = asyncio.run_coroutine_threadsafe(needs_default_pool(), loop)
            return {"v": fut.result(timeout=3)}

        server = GatewayControlServer(home=tmp_path / "gw", request_handlers={"wake": handler})
        (tmp_path / "gw").mkdir()
        assert await server.start()
        try:
            from gateway.control_socket import query_gateway_control
            reply = await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
                cf.ThreadPoolExecutor(max_workers=1),
                lambda: query_gateway_control(tmp_path / "gw", "wake", params={}, timeout=8),
            ), 10)
        finally:
            await server.stop()
        return reply, names

    reply, names = asyncio.run(scenario())
    assert names["handler"].startswith("gw-control")
    assert reply == {"v": "pooled"}, reply


# -- contention gate (t_74bf5296) ---------------------------------------------

def test_wake_downgraded_under_host_contention(store, tmp_path):
    """Athena/advisor wakes ride this verb: under load the caller gets
    ``downgraded`` and sends a plain notify; no turn runs."""
    from hermes_cli.kanban_wake_gate import WakeGate

    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = WakeGate(
        {"kanban": {"wake_load_gate": {"pause_above": 64, "resume_below": 48, "host_axis": "load1"}}},
        ncpu=32, loadavg=lambda: (71.0, 70.0, 60.0), lane_probe=lambda p: None,
        state_file=tmp_path / "wake_gate.json",
    )
    result = asyncio.run(runner._deliver_control_wake(_params()))
    assert result["delivered"] is False
    assert result["downgraded"] == "host load 71"
    assert adapter.handled == []


def _host_loaded_gate(tmp_path, proc_paused=False):
    from hermes_cli.kanban_wake_gate import WakeGate

    gate = WakeGate(
        {"kanban": {"wake_load_gate": {"pause_above": 64, "resume_below": 48, "host_axis": "load1"}}},
        ncpu=32, loadavg=lambda: (71.0, 70.0, 60.0), lane_probe=lambda p: None,
        state_file=tmp_path / "wake_gate.json",
    )
    gate.dispatcher_proc_paused = lambda: "dispatcher proc_paused" if proc_paused else None
    return gate


def test_human_owner_wake_is_not_downgraded_by_host_load_alone(store, tmp_path):
    """t_b0f092ba: the review deadman wakes a human:* owner's session. Like the
    notifier's human-owned wakes (t_b7b31563), load1 alone does not downgrade
    it; the turn runs."""
    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = _host_loaded_gate(tmp_path)
    result = asyncio.run(runner._deliver_control_wake(_params(human_owner=True)))
    assert result["delivered"] is True, result
    assert len(adapter.handled) == 1


def test_human_owner_wake_still_downgraded_when_dispatcher_proc_paused(store, tmp_path):
    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = _host_loaded_gate(tmp_path, proc_paused=True)
    result = asyncio.run(runner._deliver_control_wake(_params(human_owner=True)))
    assert result["downgraded"] == "dispatcher proc_paused", result
    assert adapter.handled == []


def test_human_owner_must_be_literal_true(store, tmp_path):
    """A truthy non-bool (\"yes\") never relaxes the gate."""
    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_wake_gate = _host_loaded_gate(tmp_path)
    result = asyncio.run(runner._deliver_control_wake(_params(human_owner="yes")))
    assert result["downgraded"] == "host load 71", result
    assert adapter.handled == []


def _lane_gate(tmp_path, capped_profile):
    from hermes_cli.kanban_wake_gate import WakeGate

    probed = []

    def probe(profile):
        probed.append(profile)
        return f"lane prov-{profile} capped" if profile == capped_profile else None

    gate = WakeGate(
        {"kanban": {"wake_load_gate": {"pause_above": 64, "resume_below": 48, "host_axis": "load1"}}},
        ncpu=32, loadavg=lambda: (1.0, 1.0, 1.0), lane_probe=probe,
        state_file=tmp_path / "wake_gate.json",
    )
    return gate, probed


def test_omitted_profile_is_gated_as_the_gateways_active_profile(store, tmp_path):
    """Prism #1679 P1 86be5c93cd27: with no ``profile`` the verb probed the
    literal ``default`` lane. A gateway started with ``-p coder`` serves
    coder, so coder's lane is the one that runs the turn."""
    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._active_profile_name = lambda: "coder"
    runner._kanban_wake_gate, probed = _lane_gate(tmp_path, "coder")
    result = asyncio.run(runner._deliver_control_wake(_params()))
    assert probed == ["coder"], probed
    assert result["downgraded"] == "lane prov-coder capped", result
    assert adapter.handled == []


def test_capped_default_lane_does_not_downgrade_a_coder_gateway(store, tmp_path):
    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._active_profile_name = lambda: "coder"
    runner._kanban_wake_gate, probed = _lane_gate(tmp_path, "default")
    result = asyncio.run(runner._deliver_control_wake(_params()))
    assert "default" not in probed, probed
    assert not result.get("downgraded"), result


def test_omitted_profile_is_gated_as_the_routed_profile(store, tmp_path):
    """``profile_routes`` can send this chat to another profile; the gate
    probes the same profile ``_build_wake_source`` resolves."""
    _human_turn(store)
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._active_profile_name = lambda: "default"
    runner._profile_name_for_source = lambda source: "routed"
    runner._kanban_wake_gate, probed = _lane_gate(tmp_path, "routed")
    result = asyncio.run(runner._deliver_control_wake(_params()))
    assert probed == ["routed"], probed
    assert result["downgraded"] == "lane prov-routed capped", result


# -- a downgraded control wake is deferred, never lost (t_6b639ece) ------------
# 2026-12-22 15:08 + 15:09 PT: two session-to-session wakes were answered
# ``downgraded: host cpu 92%`` and the note reached nobody for 83 minutes.

def _deferring_runner(store, tmp_path, load=71.0):
    from gateway.kanban_wake_defer import PendingWakes
    from hermes_cli.kanban_wake_gate import WakeGate

    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    runner._kanban_defer_ticking = True  # the notifier loop is what drains the rows
    runner._kanban_pending_wakes = PendingWakes(tmp_path / "gateway" / "kanban_pending_wakes.json")
    runner.load = load
    runner._kanban_wake_gate = WakeGate(
        {"kanban": {"wake_load_gate": {"pause_above": 64, "resume_below": 48, "host_axis": "load1",
                                       "sample_seconds": 0}}},
        ncpu=32, loadavg=lambda: (runner.load,) * 3, lane_probe=lambda p: None,
        dispatcher_state=lambda: {"state": "admitting"}, state_file=tmp_path / "wake_gate.json",
    )
    return runner, adapter


def test_downgraded_wake_is_delivered_once_when_the_band_clears(store, tmp_path):
    from gateway import kanban_wake_defer as defer

    _human_turn(store)
    runner, adapter = _deferring_runner(store, tmp_path)

    async def scenario():
        result = await runner._deliver_control_wake(_params(defer=True, idempotency_key="k1"))
        assert result["delivered"] is False and result["deferred"] is True, result
        assert result["downgraded"] == "host load 71"
        assert await defer.tick(runner) == 0
        assert adapter.handled == [], "the t_74bf5296 protection holds while the host is loaded"
        # a repeat of the same key while it waits is the same wake
        again = await runner._deliver_control_wake(_params(defer=True, idempotency_key="k1"))
        assert again["deferred"] is True
        # a restart between the downgrade and the fire loses nothing
        runner._kanban_pending_wakes = defer.PendingWakes(runner._kanban_pending_wakes.path)
        runner.load = 5.0
        assert await defer.tick(runner) == 1
        assert await defer.tick(runner) == 0

    asyncio.run(scenario())
    assert len(adapter.handled) == 1
    event = adapter.handled[0]
    assert event.text.startswith("dispatch finished: brief at /tmp/x.md\n(deferred 0m under host load 71)")
    assert event.source.user_id == HUMAN and event.source.chat_id == CHAT
    assert defer.PendingWakes(runner._kanban_pending_wakes.path).rows == {}


def test_repeat_key_after_the_band_clears_does_not_double_the_waiting_wake(store, tmp_path):
    from gateway import kanban_wake_defer as defer

    _human_turn(store)
    runner, adapter = _deferring_runner(store, tmp_path)

    async def scenario():
        await runner._deliver_control_wake(_params(defer=True, idempotency_key="k1"))
        runner.load = 5.0
        again = await runner._deliver_control_wake(_params(defer=True, idempotency_key="k1"))
        assert again["deferred"] is True
        await defer.tick(runner)

    asyncio.run(scenario())
    assert len(adapter.handled) == 1


def test_deferred_wakes_without_a_key_are_separate_and_fire_at_the_ceiling(store, tmp_path):
    import time
    from gateway import kanban_wake_defer as defer

    _human_turn(store)
    runner, adapter = _deferring_runner(store, tmp_path)

    async def scenario():
        await runner._deliver_control_wake(_params(defer=True, text="one"))
        await runner._deliver_control_wake(_params(defer=True, text="two"))
        await defer.tick(runner, now=time.time() + defer.DEFAULT_CEILING_S + 1)

    asyncio.run(scenario())
    assert [e.text.partition("\n")[0] for e in adapter.handled] == ["one", "two"]


def test_failed_deferred_fire_is_kept_and_retried(store, tmp_path):
    import time
    from gateway import kanban_wake_defer as defer

    _human_turn(store)
    runner, adapter = _deferring_runner(store, tmp_path)

    async def scenario():
        await runner._deliver_control_wake(_params(defer=True))
        runner.load = 5.0
        runner.adapters = {Platform.DISCORD: RaisingAdapter()}
        assert await defer.tick(runner) == 0
        runner.adapters = {Platform.DISCORD: adapter}
        assert await defer.tick(runner, now=time.time() + defer.CONTROL_RETRY_S + 1) == 1

    asyncio.run(scenario())
    assert len(adapter.handled) == 1


def test_defer_is_refused_when_nothing_would_drain_it(store, tmp_path, monkeypatch):
    """No notifier loop, an unwritable state file, or a caller that did not ask: a plain
    downgrade, so the caller knows nobody holds the message."""
    _human_turn(store)
    runner, _ = _deferring_runner(store, tmp_path)
    runner._kanban_defer_ticking = False
    assert "deferred" not in asyncio.run(runner._deliver_control_wake(_params(defer=True)))
    runner._kanban_defer_ticking = True
    assert "deferred" not in asyncio.run(runner._deliver_control_wake(_params()))

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(runner._kanban_pending_wakes, "write", boom)
    result = asyncio.run(runner._deliver_control_wake(_params(defer=True)))
    assert result["downgraded"] and "deferred" not in result
    assert runner._kanban_pending_wakes.rows == {}


def test_unroutable_wake_is_refused_not_deferred(store, tmp_path, monkeypatch):
    runner, _ = _deferring_runner(store, tmp_path)

    def refuse(*a, **k):
        raise RuntimeError("route rejected")

    monkeypatch.setattr(runner, "_build_wake_source", refuse, raising=False)
    result = asyncio.run(runner._deliver_control_wake(_params(defer=True)))
    assert result["delivered"] is False and "route rejected" in result["error"]
    assert runner._kanban_pending_wakes.rows == {}


def test_same_key_retry_is_not_told_deferred_while_the_first_write_can_still_fail(store, tmp_path, monkeypatch):
    import threading

    _human_turn(store)
    runner, _ = _deferring_runner(store, tmp_path)
    started, release = threading.Event(), threading.Event()

    def failing_write():
        started.set()
        release.wait(5)
        raise OSError("disk full")

    monkeypatch.setattr(runner._kanban_pending_wakes, "write", failing_write)

    async def scenario():
        params = _params(defer=True, idempotency_key="k1")
        first = asyncio.create_task(runner._deliver_control_wake(params))
        await asyncio.to_thread(started.wait, 5)
        retry = asyncio.create_task(runner._deliver_control_wake(params))
        await asyncio.sleep(0.1)
        assert not retry.done()
        release.set()
        return await asyncio.gather(first, retry)

    assert all("deferred" not in r for r in asyncio.run(scenario()))
    assert runner._kanban_pending_wakes.rows == {}
