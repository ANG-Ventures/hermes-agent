"""Two named provider entries on one base URL, told apart only by a header (two lanes of one relay, often one
key): every request of a lane carries that lane's ``extra_headers`` and never the sibling's."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

URL = "http://127.0.0.1:9/v1"
KEY = "relay-key-AAAA1111"
LANES = ("tui-lane", "sdk-lane")
pytestmark = pytest.mark.parametrize("first", LANES)


@pytest.fixture
def lanes(tmp_path, monkeypatch, first):
    """``write(main, mode)`` a config listing *first* first, so address matching picks the sibling half the time."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_BASE_URL", "CUSTOM_BASE_URL", "OPENROUTER_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    from agent import auxiliary_client as aux, model_metadata_auth
    from tools import registry
    aux.clear_runtime_main()
    monkeypatch.setattr(aux, "_client_cache", {})
    monkeypatch.setattr(model_metadata_auth, "_resolved", {})
    # An agent built here caches tool-availability verdicts, and a daemon thread asks them again 30 s later, in the
    # middle of another test: the vision check then probes this test's endpoint on the configured main's lane.
    monkeypatch.setattr(registry, "_ensure_check_fn_refresher", lambda: True)

    def write(main="tui-lane", mode="chat_completions", **extra):
        order = (first, *(lane for lane in LANES if lane != first))
        entries = {lane: {"base_url": URL, "api_key": KEY, "api_mode": mode, "default_model": "m",
                          "extra_headers": {"X-Lane": lane, "anthropic-beta": f"beta-{lane}"}} for lane in order}
        (home / "config.yaml").write_text(json.dumps(
            {"model": {"provider": main, "default": "m"}, "providers": {**entries, **extra}}), encoding="utf-8")
    write()
    yield write
    aux.clear_runtime_main()


def _runtime(lane):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    return {**resolve_runtime_provider(requested=lane), "model": "m"}


def _agent(lane):
    from run_agent import AIAgent
    rt = _runtime(lane)
    return AIAgent(model="m", provider=rt["provider"], base_url=rt["base_url"], api_key=rt["api_key"],
                   api_mode=rt["api_mode"], requested_provider=rt["requested_provider"],
                   credential_pool=rt.get("credential_pool"), quiet_mode=True, skip_context_files=True, skip_memory=True)


def _lane(client):
    return dict(client.default_headers).get("X-Lane")


def _auto_lane(runtime):
    """The lane an ``auto`` auxiliary call given *runtime* sends on, with no turn runtime to fall back on."""
    from agent import auxiliary_client as aux
    aux.clear_runtime_main()
    return _lane(aux.resolve_provider_client("auto", "m", main_runtime=runtime)[0])


@pytest.mark.parametrize("lane", LANES)
def test_main_and_auxiliary_clients_send_their_own_lanes_header(lanes, lane):
    from agent import auxiliary_client as aux

    assert _agent(lane)._client_kwargs["default_headers"]["X-Lane"] == lane
    runtime = _runtime(lane)
    assert (runtime["provider"], runtime["requested_provider"]) == ("custom", lane)  # the name is only here
    assert _lane(aux.resolve_provider_client(lane, "m")[0]) == lane
    assert _lane(aux.resolve_provider_client("auto", "m", main_runtime=runtime)[0]) == lane
    rung = aux.resolve_auto_chain_entry({"provider": "auto"}, runtime)
    assert _lane(aux._resolve_fallback_entry(rung)[0]) == lane


@pytest.mark.parametrize("provider", ["auto", "custom", "main"])
def test_two_sessions_on_sibling_lanes_do_not_share_a_cached_auxiliary_client(lanes, provider):
    from agent import auxiliary_client as aux

    for lane in (*LANES, *LANES):
        rt = _runtime(lane)
        aux.set_runtime_main(rt["provider"], "m", requested_provider=lane, base_url=URL, api_key=KEY, api_mode=rt["api_mode"])
        endpoint = {"base_url": URL, "api_key": KEY} if provider == "custom" else {}
        assert _lane(aux._get_cached_client(provider, "m", main_runtime=rt, **endpoint)[0]) == lane


@pytest.mark.parametrize("lane", LANES)
def test_per_request_anthropic_beta_keeps_only_the_own_lanes_beta(lanes, lane, monkeypatch):
    pytest.importorskip("anthropic")
    import agent.preserved_thinking as preserved

    lanes(mode="anthropic_messages")
    monkeypatch.setattr(preserved, "resolve_preserve_thinking", lambda *route: (True, "latest", None))
    agent = _agent(lane)
    assert agent._anthropic_client._custom_headers["X-Lane"] == lane
    agent.model, agent.reasoning_config = "claude-opus-4-8", {"enabled": True, "effort": "high"}
    betas = agent._build_api_kwargs([{"role": "user", "content": "hi"}])["extra_headers"]["anthropic-beta"].split(",")
    assert [b for b in betas if b.startswith("beta-")] == [f"beta-{lane}"]


@pytest.mark.parametrize("lane", LANES)
def test_metadata_probe_of_the_main_endpoint_uses_the_main_lanes_entry(lanes, lane):
    from agent.model_metadata_auth import probe_headers

    lanes(main=lane)
    assert probe_headers("", URL)["X-Lane"] == lane


def test_a_name_without_an_entry_at_the_url_gets_no_siblings_headers(lanes, first):
    """An unnamed custom endpoint still matches by address."""
    from hermes_cli.config import get_custom_provider_extra_headers as headers

    lanes(far={"base_url": "http://127.0.0.1:1/v1", "api_key": "far-key-CCCC3333"})
    assert headers(URL, provider_name="far") == {}
    assert headers(URL, provider_name="custom:removed") == {}
    assert headers(URL)["X-Lane"] == headers(URL, provider_name="custom")["X-Lane"] == first


@pytest.mark.parametrize("lane", LANES)
def test_the_runtime_snapshots_of_a_session_name_its_lane(lanes, lane, monkeypatch):
    """Compression, micro-compaction, auto-title and one-shots pass their own snapshot, which replaces the turn's."""
    from agent import auxiliary_client as aux, title_generator, turn_context
    from tui_gateway.session_registry import _main_runtime_from_agent

    agent = _agent(lane)
    sent = {}
    monkeypatch.setattr(aux, "call_llm", lambda **kw: sent.update(kw) or (_ for _ in ()).throw(RuntimeError("stop")))
    agent.context_compressor._micro_summarize_one("user: hi")
    titled = {}
    monkeypatch.setattr(title_generator, "maybe_auto_title", lambda *a, **kw: titled.update(kw))
    agent._session_db, agent._session_db_created, agent.session_id = object(), True, "s1"
    turn_context._maybe_title_session_at_turn_start(agent, [{"role": "user", "content": "hello"}])
    snapshots = {"compression": agent.context_compressor._summary_main_runtime(), "micro": sent["main_runtime"],
                 "title": titled["main_runtime"], "agent": agent._current_main_runtime(),
                 "oneshot": _main_runtime_from_agent(agent)}
    assert {name: _auto_lane(runtime) for name, runtime in snapshots.items()} == dict.fromkeys(snapshots, lane)


@pytest.mark.parametrize("lane", LANES)
def test_a_detached_compressor_summarises_on_the_lane_it_was_given(lanes, lane):
    """``/compress`` on a cold session and ``/merge`` build a compressor with no agent."""
    from agent.context_compressor import ContextCompressor

    rt = _runtime(lane)
    route = {k: rt[k] for k in ("provider", "requested_provider", "base_url", "api_key", "api_mode")}
    assert _auto_lane(ContextCompressor("m", quiet_mode=True, **route)._summary_main_runtime()) == lane


@pytest.mark.parametrize("lane", LANES)
def test_a_named_entry_whose_url_implies_the_messages_wire_keeps_its_headers(lanes, lane, monkeypatch):
    pytest.importorskip("anthropic")
    from agent import auxiliary_client as aux

    monkeypatch.setitem(globals(), "URL", "http://127.0.0.1:9/anthropic")
    lanes(mode=None)
    client = aux.resolve_provider_client(lane, "m")[0]
    assert isinstance(client, aux.AnthropicAuxiliaryClient)
    assert client._real_client._custom_headers["X-Lane"] == lane


def _bind_turn(lane):
    """What a turn on *lane* binds for auxiliary calls."""
    from agent import auxiliary_client as aux
    rt = _runtime(lane)
    aux.set_runtime_main(rt["provider"], "m", requested_provider=lane, base_url=rt["base_url"], api_key=rt["api_key"],
                         api_mode=rt["api_mode"])


@pytest.mark.parametrize("build", ["_build_fail_open_fallback_compressor", "_get_host_fallback_compressor"])
@pytest.mark.parametrize("lane", LANES)
def test_the_compressor_lcm_falls_back_to_summarises_on_the_sessions_lane(lanes, lane, build, tmp_path):
    """LCM builds it from ``update_model``'s route, which carries no entry name."""
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine

    rt = _runtime(lane)
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    try:
        engine.update_model("m", 100_000, **{k: rt[k] for k in ("base_url", "api_key", "provider", "api_mode")})
        _bind_turn(lane)
        assert _auto_lane(getattr(engine, build)()._summary_main_runtime()) == lane
    finally:
        engine.shutdown()


def test_a_compressor_on_another_account_does_not_take_the_turns_entry_name(lanes):
    from agent.context_compressor import ContextCompressor

    _bind_turn("sdk-lane")
    for route in ({"base_url": URL, "api_key": "other-key-BBBB2222"}, {"base_url": "http://127.0.0.1:1/v1", "api_key": KEY}):
        compressor = ContextCompressor("m", quiet_mode=True, provider="custom", **route)
        assert compressor._summary_main_runtime()["requested_provider"] == ""


@pytest.mark.parametrize("lane", LANES)
def test_out_of_turn_compaction_runs_a_plugin_engines_calls_on_the_sessions_lane(lanes, lane, monkeypatch):
    from agent import auxiliary_client as aux, conversation_compression

    agent, sent = _agent(lane), []

    def compress(_agent, messages, system_message, **_kwargs):
        sent.append(_lane(aux.resolve_provider_client("auto", "m")[0]))
        return messages, system_message
    monkeypatch.setattr(conversation_compression, "compress_context", compress)
    agent._compress_context([{"role": "user", "content": "hi"}], "", force=True)
    assert sent == [lane]
    assert aux._runtime_main_value("provider") == ""  # unbound again


@pytest.mark.parametrize("resident", [True, False], ids=["resident", "cold"])
@pytest.mark.parametrize("lane", LANES)
def test_gateway_compress_runs_a_plugin_engines_calls_on_the_sessions_lane(lanes, lane, resident, monkeypatch):
    from agent import agent_init, auxiliary_client as aux
    from gateway import session_mutation_compress, session_persistence, session_policy

    sent = []

    class Engine:
        def update_model(self, **_kwargs):
            pass

        def on_session_end(self, *_args):
            pass

        def compress(self, messages, **_kwargs):
            sent.append(_lane(aux.resolve_provider_client("auto", "m")[0]))
            raise RuntimeError("stop")

    rows = [SimpleNamespace(as_openai_message=lambda: {"role": "user", "content": "hi"})]
    store = SimpleNamespace(messages=SimpleNamespace(read_conversation=lambda _target: rows))
    policy = SimpleNamespace(config=lambda _authority: {}, safe_mode=False)
    monkeypatch.setattr(session_persistence, "authority_persistence", lambda _authority: store)
    monkeypatch.setattr(session_policy, "restore_policy", lambda _policy: policy)
    monkeypatch.setattr(session_policy, "policy_scope", lambda *_a, **_kw: contextlib.nullcontext())
    monkeypatch.setattr(agent_init, "_select_context_engine", lambda _config: Engine())
    agent = SimpleNamespace(context_compressor=Engine(), session_id="s1", _memory_manager=None) if resident else None
    authority = SimpleNamespace(runner=SimpleNamespace(
        _resolve_session_agent_runtime=lambda **_kw: ("m", _runtime(lane)), _cached_agent_for=lambda _route: agent))
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(session_mutation_compress.prepare_compress(
            authority, SimpleNamespace(source=None, route="r"), {}, {"snapshot": {"receipt": {"policy": {}}, "target": "s1"}}))
    assert sent == [lane]


@pytest.fixture
def probed(monkeypatch):
    """A live endpoint both lanes point at; yields the lane of every metadata request it got."""
    seen = []

    class Endpoint(BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.headers.get("X-Lane"))
            found = self.path.endswith("/models")
            body = json.dumps({"data": [{"id": m, "context_length": 200_000} for m in ("m", "m2")]} if found else {}).encode()
            self.send_response(200 if found else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _answer

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setitem(globals(), "URL", f"http://127.0.0.1:{server.server_port}/v1")
    yield seen
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.mark.parametrize("lane", LANES)
def test_metadata_probes_of_a_session_use_its_own_lanes_entry(probed, lanes, lane):
    """The configured main lane is ``tui-lane``; the session starts on, or ``/model``-switches to, either one."""
    from agent import model_metadata as metadata
    from agent.model_metadata_auth import probe_headers

    lanes(main="tui-lane")
    agent = _agent(lane)
    assert lane in probed  # tool deferral also asks for the configured model's window, on that model's lane
    sibling = next(other for other in LANES if other != lane)
    metadata._endpoint_model_metadata_cache.clear()
    probed.clear()
    agent.switch_model("m2", f"custom:{sibling}", api_key=KEY, base_url=URL, api_mode="chat_completions")
    assert probed and set(probed) == {sibling}
    assert probe_headers("", URL)["X-Lane"] == "tui-lane"  # no session: the configured main
    _bind_turn(lane)
    assert probe_headers("", URL)["X-Lane"] == lane


@pytest.mark.parametrize("surface", ["gateway reset notice", "tui references", "cli references", "deferred compressor"])
@pytest.mark.parametrize("lane", LANES)
def test_window_lookups_before_a_turn_probe_on_the_sessions_lane(probed, lanes, lane, surface, monkeypatch):
    """No turn has bound the route yet, and the session's provider is the bare ``custom`` transport."""
    from agent import context_references
    from agent.context_compressor import ContextCompressor

    lanes(main=next(other for other in LANES if other != lane))
    rt = _runtime(lane)
    route = {k: rt[k] for k in ("provider", "requested_provider", "base_url", "api_key")}
    blocked = SimpleNamespace(blocked=True, warnings=["stop"], expanded=False, references=[], injected_tokens=0)
    monkeypatch.setattr(context_references, "preprocess_context_references", lambda *_a, **_kw: blocked)
    if surface == "gateway reset notice":
        from gateway.run_turn import GatewayTurnMixin
        runner = SimpleNamespace(_resolve_session_agent_runtime=lambda **_kw: ("m", rt))
        with contextlib.suppress(AttributeError):  # the notice's later lines need a whole runner
            GatewayTurnMixin._format_session_info(runner, session_key="s1")
    elif surface == "tui references":
        from tui_gateway import server
        for name in ("_set_session_context", "_wire_callbacks", "_apply_pending_model_switch", "_sync_agent_model_with_config",
                     "_sync_agent_compression_with_config", "_sync_agent_fallback_with_config", "_sync_bot_capabilities",
                     "_adopt_out_of_band_turns", "_stage_first_contact_onboarding_note", "_stage_onboarding_turn_note", "_emit"):
            monkeypatch.setattr(server, name, lambda *_a, **_kw: [])
        session = {"session_key": "s1", "agent": SimpleNamespace(model="m", **route), "history": [], "history_lock": threading.Lock()}
        turn = server._TurnRun(agent=None, one_turn_restore=None, terminal_callback=None, receipt_committed=False)
        try:
            assert server._prepare_turn_input("sid", session, turn, "see @file:x", []) is None
        finally:
            server._release_turn_scopes("sid", session, turn)
    elif surface == "cli references":
        from hermes_cli.cli_chat_turn_mixin import CLIChatTurnMixin
        CLIChatTurnMixin._chat_expand_context_references(SimpleNamespace(model="m", agent=None, **route), "see @file:x")
    else:
        assert ContextCompressor("m", quiet_mode=True, **route).context_length == 200_000
    assert probed and set(probed) == {lane}


def test_a_keyless_probe_takes_key_and_headers_from_one_entry(lanes, first):
    from agent.model_metadata_auth import probe_headers, probe_route

    lanes(main="tui-lane", third={"base_url": URL, "api_key": "third-key-DDDD4444", "extra_headers": {"X-Lane": "third"}})
    with probe_route("custom", "third"):
        assert probe_headers("", URL) == {"Authorization": "Bearer third-key-DDDD4444", "X-Lane": "third"}
    assert probe_headers("", URL)["Authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("lane", LANES)
def test_the_tui_one_turn_restore_returns_to_the_sessions_lane(lanes, lane):
    """The path without a primary runtime (a rebuilt agent, or a failed primary restore)."""
    from tui_gateway import server

    agent = _agent(lane)
    snapshot = {**server._snapshot_agent_model_runtime(agent), "primary_runtime": None}
    sibling = next(other for other in LANES if other != lane)
    agent.switch_model("m2", f"custom:{sibling}", api_key=KEY, base_url=URL, api_mode="chat_completions")
    server._restore_agent_model_runtime(agent, snapshot)
    assert (agent.model, agent._client_kwargs["default_headers"]["X-Lane"]) == ("m", lane)
