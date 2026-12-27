"""``HERMES_ONLY_MODEL_ENDPOINT`` refuses a model client for any other address as it is built.

The incident (t_24237b5b): a rig's fake-model URL had one wrong path, so the primary was unusable and the
profile's ``fallback_providers`` answered on a prepaid lane that checks no key, 60 times.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent import only_model_endpoint as fence
from agent.only_model_endpoint import ModelEndpointForbidden

FAKE = "127.0.0.1:45999"
LANE = "http://127.0.0.1:18821/v1"


@pytest.fixture
def switch(monkeypatch):
    monkeypatch.setenv(fence.ONLY_MODEL_ENDPOINT_ENV, FAKE)
    monkeypatch.delenv(fence.MODEL_TEST_RIG_ENV, raising=False)


@pytest.mark.parametrize("only,url,allowed", [
    (None, LANE, True),
    (FAKE, "http://127.0.0.1:45999/any/path", True),
    (FAKE, "http://localhost:45999/v1", True),
    ("http://127.0.0.1:45999/v1", "http://127.0.0.1:45999", True),
    ("127.0.0.1:1, 127.0.0.1:45999", "http://127.0.0.1:45999", True),
    ("model.test:443", "https://model.test/v1", True),
    (FAKE, LANE, False),
    (FAKE, "http://127.0.0.1:45999@api.openai.com/v1", False),
    (FAKE, "acp://copilot", False),
    (FAKE, "", False),
    # Set but naming nothing: the rig's fake never came up, so nothing may be called.
    ("", LANE, False),
    ("127.0.0.1:", "http://127.0.0.1/v1", False),
    ("127.0.0.1:notaport", LANE, False),
])
def test_which_addresses_the_switch_allows(monkeypatch, only, url, allowed):
    if only is None:
        monkeypatch.delenv(fence.ONLY_MODEL_ENDPOINT_ENV, raising=False)
    else:
        monkeypatch.setenv(fence.ONLY_MODEL_ENDPOINT_ENV, only)
    assert fence.model_endpoint_allowed(url) is allowed


def _openai(url):
    from agent import process_bootstrap
    return process_bootstrap.OpenAI(api_key="k", base_url=url)


def _auxiliary(url):
    from agent.auxiliary_client import _create_openai_client
    return _create_openai_client(api_key="k", base_url=url)


def _auxiliary_async(url):
    from agent.auxiliary_client import _to_async_client
    return _to_async_client(SimpleNamespace(api_key="k", base_url=url), "m")


def _anthropic(url):
    pytest.importorskip("anthropic")
    from agent.anthropic_adapter import build_anthropic_client
    return build_anthropic_client("k", base_url=url)


def _bedrock(url):
    pytest.importorskip("botocore")
    from agent.bedrock_adapter import _new_client
    client = SimpleNamespace(meta=SimpleNamespace(endpoint_url=url))
    return _new_client(SimpleNamespace(client=lambda *_a, **_k: client), "bedrock-runtime", "us-east-1", None)


def _provider_plugin(url):
    from agent.agent_runtime_helpers import _provider_supplied_client
    import providers
    from providers.base import ProviderProfile

    class Rig(ProviderProfile):
        def create_client(self, **kwargs):
            return SimpleNamespace(base_url=url)

    profile = Rig(name="rig-plugin", auth_type="external_process", base_url="rig://x")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(providers, "get_provider_profile", lambda _name: profile)
        return _provider_supplied_client(SimpleNamespace(provider="rig-plugin"), {})


@pytest.mark.parametrize("build", [_openai, _auxiliary, _auxiliary_async, _anthropic, _bedrock, _provider_plugin])
def test_every_factory_refuses_a_real_lane_and_builds_the_named_one(switch, build):
    assert build(f"http://{FAKE}/v1") is not None
    with pytest.raises(ModelEndpointForbidden, match="HERMES_ONLY_MODEL_ENDPOINT=.*127.0.0.1:18821"):
        build(LANE)


def test_a_codex_app_server_is_never_spawned(switch, monkeypatch):
    from agent.transports import codex_app_server
    monkeypatch.setattr(codex_app_server.subprocess, "Popen", lambda *_a, **_k: pytest.fail("spawned"))
    with pytest.raises(ModelEndpointForbidden, match="codex app-server"):
        codex_app_server.CodexAppServerClient()


def _embedding(url):
    from plugins.context_engine.lcm.embedding_provider import _default_http_transport
    _default_http_transport(url=url, payload={}, headers={}, timeout=5)


def _memory_capture(url):
    from plugins.memory.mem0 import capture_router
    owner = next(c for c in vars(capture_router).values() if "_default_http" in getattr(c, "__dict__", {}))
    owner._default_http(url, b"{}", {}, 5)


def _image(url):
    from plugins.image_gen._common import post_json
    post_json(url, headers={}, payload={}, timeout=5, label="x")


def _speech(url):
    from speech.synthesis.providers import _post_json
    _post_json(url, {}, {})


def _x_search(url):
    from plugins.web.xai.x_search import _post_with_retries
    _post_with_retries(url, {}, {})


@pytest.mark.parametrize("call", [_embedding, _memory_capture, _image, _speech, _x_search])
def test_a_raw_http_model_call_never_connects(switch, lane, call):
    with pytest.raises(ModelEndpointForbidden):
        call(f"http://127.0.0.1:{lane.server_port}/v1")
    assert lane.connections == 0


def test_the_refusal_never_prints_a_credential_in_the_url(switch):
    with pytest.raises(ModelEndpointForbidden) as refused:
        fence.require_model_endpoint("https://user:hunter2@lane.test/v1?key=hunter2")
    assert "lane.test:443" in str(refused.value) and "hunter2" not in str(refused.value)


class _Lane(BaseHTTPRequestHandler):
    """A paid lane that, like the real one, answers whatever key it is shown."""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps({"id": "x", "object": "chat.completion", "model": "m", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "billed"}, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send_error(404)

    def log_message(self, *_args):
        pass


class _CountingServer(ThreadingHTTPServer):
    connections = 0

    def get_request(self):
        type(self).connections += 1
        return super().get_request()


@pytest.fixture
def lane():
    server = type("Counting", (_CountingServer,), {})(("127.0.0.1", 0), _Lane)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _turn(lane):
    """The incident's shape: the primary is a dead address, the chain names a lane that answers any key."""
    from run_agent import AIAgent
    agent = AIAgent(
        api_key="sk-rig-000000000000", base_url="http://127.0.0.1:1/unrouted", provider="custom", model="m",
        fallback_model=[{"provider": "custom", "model": "m", "base_url": f"http://127.0.0.1:{lane.server_port}/v1",
                         "api_key": "sk-rig-000000000000"}],
        enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent._api_max_retries = 1
    return agent.run_conversation("hi")


def test_a_dead_primary_never_reaches_the_fallback_lane(switch, lane):
    with pytest.raises(Exception, match="HERMES_ONLY_MODEL_ENDPOINT"):
        _turn(lane)
    assert lane.connections == 0


def test_without_the_switch_the_same_rig_is_served_by_the_lane(monkeypatch, lane):
    from agent import fallback_wiring
    monkeypatch.delenv(fence.ONLY_MODEL_ENDPOINT_ENV, raising=False)
    monkeypatch.setattr(fallback_wiring, "local_relay_restart_wait_s", lambda: 0.0)  # the dead primary stays dead
    _turn(lane)
    assert lane.connections > 0


def test_a_side_call_never_reaches_a_lane(switch, lane):
    from agent.auxiliary_client import call_llm
    with pytest.raises(Exception):  # noqa: B017 -- each side call wraps the refusal its own way
        call_llm(task="compression", provider="custom", model="m", api_key="sk-rig-000000000000",
                 base_url=f"http://127.0.0.1:{lane.server_port}/v1", messages=[{"role": "user", "content": "x"}])
    assert lane.connections == 0


def test_children_inherit_the_switch(switch):
    from tools.code_execution_env import _scrub_child_env
    from hermes_cli.kanban_loop_stub import _SPAWN_NAMES
    names = {fence.ONLY_MODEL_ENDPOINT_ENV, fence.MODEL_TEST_RIG_ENV}
    assert _scrub_child_env(dict(os.environ))[fence.ONLY_MODEL_ENDPOINT_ENV] == FAKE  # execute_code
    assert names <= set(_SPAWN_NAMES)  # a kanban worker's loop on another host
    code = f"from agent.process_bootstrap import OpenAI; OpenAI(api_key='k', base_url={LANE!r})"
    child = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False)
    assert child.returncode == 1 and "ModelEndpointForbidden" in child.stderr


@pytest.mark.parametrize("env,refused", [
    ({}, False),
    ({fence.ONLY_MODEL_ENDPOINT_ENV: FAKE}, True),
    ({fence.ONLY_MODEL_ENDPOINT_ENV: ""}, True),
    ({fence.ONLY_MODEL_ENDPOINT_ENV: FAKE, fence.MODEL_TEST_RIG_ENV: "1"}, False),
    ({fence.MODEL_TEST_RIG_ENV: "1"}, False),
])
def test_when_a_real_process_refuses_to_start(monkeypatch, env, refused):
    for name in (fence.ONLY_MODEL_ENDPOINT_ENV, fence.MODEL_TEST_RIG_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    refusal = fence.real_start_refusal("gateway")
    assert (refusal is not None) is refused
    if refusal:
        assert fence.ONLY_MODEL_ENDPOINT_ENV in refusal and f"{fence.MODEL_TEST_RIG_ENV}=1" in refusal


def test_the_gateway_refuses_before_it_touches_a_running_one(switch, monkeypatch, capsys):
    import hermes_cli.gateway as gateway_cli
    from gateway import run_bootstrap
    monkeypatch.setattr(gateway_cli, "_guard_shadow_cwd", lambda: None)
    monkeypatch.setattr(gateway_cli, "_attach_to_host_gateway_or_guard", lambda **_k: pytest.fail("reached the host gateway"))
    with pytest.raises(SystemExit) as cli_exit:
        gateway_cli.run_gateway(replace=True)
    monkeypatch.setattr(run_bootstrap, "_start_gateway_runtime", lambda *_a: pytest.fail("started"))
    with pytest.raises(SystemExit) as direct_exit:  # ``python -m gateway.run``
        asyncio.run(run_bootstrap.start_gateway())
    assert cli_exit.value.code == direct_exit.value.code == 78  # EX_CONFIG: supervisors park, never respawn
    assert "Refusing to start the gateway: HERMES_ONLY_MODEL_ENDPOINT" in capsys.readouterr().err


@pytest.mark.parametrize("owned", ["t_fixture", ""])
def test_a_real_kanban_worker_refuses_and_a_nested_rig_starts(switch, monkeypatch, capsys, owned):
    from agent import delegation_context
    from hermes_cli.cli_single_query import _refuse_model_test_rig
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_fixture")
    monkeypatch.setattr(delegation_context, "owned_kanban_task", lambda: owned)
    if not owned:
        return _refuse_model_test_rig()
    with pytest.raises(SystemExit) as stopped:
        _refuse_model_test_rig()
    assert stopped.value.code == 78  # the dispatcher blocks the card on this first run
    assert "Refusing to start the kanban worker" in capsys.readouterr().err
