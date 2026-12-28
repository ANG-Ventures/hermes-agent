"""session_model: the agent switches ITS OWN gateway session's model/effort through the user's
/model + /reasoning handlers, at the next turn boundary (t_1a8131d4)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import hermes_yaml as yaml

from agent import execution
from gateway.config import ChannelOverride, GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tools import session_model_tool as smt
from tools.registry import registry

SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="dm")


def _runner(tmp_path, monkeypatch):
    from gateway.run import GatewayRunner
    import gateway.run as gateway_run

    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump({"model": {"default": "claude-opus-5-5", "provider": "claude-apr"}}), encoding="utf-8")
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner._voice_mode = {}
    runner._session_model_overrides = {}
    key = runner._session_key_for_source(SOURCE)
    runner.session_store = SimpleNamespace(entry_for=lambda k: SimpleNamespace(origin=SOURCE) if k == key else None)
    return runner, key


# ---------------------------------------------------------------- alias resolution parity with /model

_ROUTES = {
    "neon": ("gemini-bridge", "gemini-3.5-pro"),
    "opus": ("claude-apr", "claude-opus-5-5"),
    "claude-bpr:claude-fable-5-1": ("claude-bpr", "claude-fable-5-1"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["neon", "opus", "claude-bpr:claude-fable-5-1", "no-such-model-xyz"])
async def test_preview_calls_the_resolver_exactly_as_typed_model_does(tmp_path, monkeypatch, target):
    """The tool's resolution is /model's: same resolver, same inputs, same refusal line."""
    from hermes_cli.model_switch import ModelSwitchResult

    runner, key = _runner(tmp_path, monkeypatch)
    calls = []

    def _fake_switch(**kwargs):
        calls.append(kwargs)
        # Fail every call so the typed handler stops after resolving (its commit needs a full runner).
        return ModelSwitchResult(success=False, error_message=f"refused {kwargs['raw_input']}")

    monkeypatch.setattr("hermes_cli.model_switch.switch_model", _fake_switch)
    typed = await runner._handle_model_command(
        MessageEvent(text=f"/model {target} --session", message_type=MessageType.TEXT, source=SOURCE))
    result, refusal = await asyncio.to_thread(runner._preview_agent_model_switch, key, f"{target} --session")

    assert result is None
    assert refusal == typed  # the exact /model refusal text
    assert len(calls) == 2 and calls[0] == calls[1], calls


@pytest.mark.asyncio
async def test_preview_and_typed_model_resolve_from_the_same_channel_route(tmp_path, monkeypatch):
    """Prism 97a261bf288d repro shape: global provider A, this chat's channel_overrides provider B,
    no session override. The live typed /model (gateway/slash_commands.py, which the runner's MRO
    resolves) layers the channel override exactly as the preview does: both call the resolver
    with current_provider=B."""
    from hermes_cli.model_switch import ModelSwitchResult

    runner, key = _runner(tmp_path, monkeypatch)
    override = ChannelOverride(provider="nous")
    runner.config = GatewayConfig(platforms={
        SOURCE.platform: PlatformConfig(enabled=True, channel_overrides={SOURCE.chat_id: override})})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider",
                        lambda provider, **_kw: {"provider": provider, "base_url": "", "api_key": ""})
    calls = []

    def _fake_switch(**kwargs):
        calls.append(kwargs)
        return ModelSwitchResult(success=False, error_message="stop")

    monkeypatch.setattr("hermes_cli.model_switch.switch_model", _fake_switch)
    await runner._handle_model_command(
        MessageEvent(text="/model deepseek/deepseek-v4-pro --session", message_type=MessageType.TEXT, source=SOURCE))
    await asyncio.to_thread(runner._preview_agent_model_switch, key, "deepseek/deepseek-v4-pro --session")

    assert len(calls) == 2 and calls[0] == calls[1], calls
    assert calls[0]["current_provider"] == "nous"


@pytest.mark.parametrize("target", sorted(_ROUTES))
def test_preview_returns_the_resolved_route(tmp_path, monkeypatch, target):
    from hermes_cli.model_switch import ModelSwitchResult

    runner, key = _runner(tmp_path, monkeypatch)

    def _fake_switch(**kwargs):
        provider, model = _ROUTES[kwargs["raw_input"]]
        return ModelSwitchResult(success=True, new_model=model, target_provider=provider)

    monkeypatch.setattr("hermes_cli.model_switch.switch_model", _fake_switch)
    result, refusal = runner._preview_agent_model_switch(key, target)
    assert refusal is None
    assert (result.target_provider, result.new_model) == _ROUTES[target]


def test_preview_refuses_a_bad_flag_with_the_model_parser_text(tmp_path, monkeypatch):
    runner, key = _runner(tmp_path, monkeypatch)
    _result, refusal = runner._preview_agent_model_switch(key, "opus --reasoning bogus")
    assert refusal and refusal.startswith("❌")


# ---------------------------------------------------------------- effort parity with /reasoning

@pytest.mark.parametrize("value", ["minimal", "low", "medium", "high", "min", "med", "mid"])
def test_effort_maps_to_the_level_reasoning_applies(value):
    from hermes_constants import parse_reasoning_effort

    level, refusal = smt.normalize_effort(value, f"{value} reasoning please")
    assert refusal is None
    assert parse_reasoning_effort(level) == parse_reasoning_effort(value)


def test_none_maps_to_minimal():
    assert smt.normalize_effort("none", "no reasoning, none at all") == ("minimal", None)


def test_unknown_effort_gets_the_reasoning_refusal_text():
    from agent.i18n import t

    assert smt.normalize_effort("hgih", "") == (None, t("gateway.reasoning.unknown_arg", arg="hgih"))


@pytest.mark.parametrize("value,declined", [
    ("max", "Do not use max"), ("high", "don't go high"), ("xhigh", "never extra high effort"),
])
def test_a_negated_level_is_not_consent(value, declined):
    level, refusal = smt.normalize_effort(value, declined)
    assert level is None and "only when the user asks" in refusal


def test_an_effort_the_user_did_not_name_is_refused():
    level, refusal = smt.normalize_effort("high", "switch to neon")
    assert level is None and "only when the user asks" in refusal


@pytest.mark.parametrize("value,asked", [
    ("xhigh", "switch to neon, extra high effort"), ("x-high", "use x-high"),
    ("max", "go max reasoning"), ("ultra", "ultra effort please"),
])
def test_top_efforts_need_the_users_words(value, asked):
    level, refusal = smt.normalize_effort(value, "switch to neon, high effort")
    assert level is None and "only when the user asks" in refusal
    level, refusal = smt.normalize_effort(value, asked)
    assert refusal is None and level in {"xhigh", "max", "ultra"}


# ---------------------------------------------------------------- next-turn-boundary semantics

class _Adapter:
    def __init__(self, key, generation=7):
        self.callbacks = []
        self._active_sessions = {key: SimpleNamespace(_hermes_run_generation=generation)}

    def _source_session_key(self, source):
        return next(iter(self._active_sessions))

    def register_post_delivery_callback(self, key, cb, *, generation=None):
        self.callbacks.append((key, cb, generation))


@pytest.mark.asyncio
async def test_queue_runs_nothing_until_the_turn_boundary(tmp_path, monkeypatch):
    runner, key = _runner(tmp_path, monkeypatch)
    adapter = _Adapter(key)
    runner._delivery_adapter_for = lambda source: adapter
    runner._check_slash_access = lambda source, cmd: None
    seen = []

    async def _model(event):
        seen.append(event.text)
        runner._session_model_overrides[key] = {"model": "neon"}  # a real commit writes a fresh override
        return "Switched to neon"

    async def _reasoning(event):
        seen.append(event.text)
        return "Reasoning set to high"

    runner._handle_model_command = _model
    runner._handle_reasoning_command = _reasoning
    runner._send_model_switch_followup = AsyncMock()

    assert runner._queue_agent_route_request(key, ["/model opus --session", "/reasoning low"]) is None
    # A second call in the same turn replaces the request and does not register a second hook.
    assert runner._queue_agent_route_request(key, ["/model neon --session", "/reasoning high"]) is None
    await asyncio.sleep(0.05)  # let anything scheduled eagerly run: nothing may apply mid-turn
    assert seen == [] and len(adapter.callbacks) == 1
    assert runner._agent_route_status(key)["queued_for_next_turn"] == ["/model neon --session", "/reasoning high"]

    _key, callback, generation = adapter.callbacks[0]
    assert (_key, generation) == (key, 7)
    await callback()  # the adapter fires it after the reply is delivered

    assert seen == ["/model neon --session", "/reasoning high"]
    assert [c.args[1] for c in runner._send_model_switch_followup.await_args_list] == [
        "Switched to neon", "Reasoning set to high"]
    assert "queued_for_next_turn" not in runner._agent_route_status(key)


def test_queue_applies_the_slash_access_policy_to_the_turns_sender(tmp_path, monkeypatch):
    """A sender denied /reasoning when typed is denied it through the tool too."""
    runner, key = _runner(tmp_path, monkeypatch)
    adapter = _Adapter(key)
    runner._delivery_adapter_for = lambda source: adapter
    checked = []

    def _access(source, cmd):
        checked.append((source.user_id, cmd))
        return "admin only" if source.user_id == "not-admin" else None

    runner._check_slash_access = _access
    assert runner._queue_agent_route_request(key, ["/reasoning high"], user_id="not-admin") == "admin only"
    assert adapter.callbacks == [] and checked == [("not-admin", "reasoning")]
    assert runner._queue_agent_route_request(key, ["/model neon --session", "/reasoning high"], user_id="admin") is None
    assert checked[1:] == [("admin", "model"), ("admin", "reasoning")]


def test_queue_authorizes_against_the_receiving_bot_identity(tmp_path, monkeypatch):
    """Prism 24327f74f012: the sender swap must keep the receiving bot's pinned identity, or
    policy_for_runner_source falls back to source.profile (the runtime profile) and a satellite with
    no slash policy reads as open."""
    import dataclasses
    from pathlib import Path

    from gateway.session_identity import RoutingIdentity, identity_of

    runner, key = _runner(tmp_path, monkeypatch)
    origin = dataclasses.replace(SOURCE, user_id="admin")
    pinned = RoutingIdentity(transport_profile="default", runtime_profile="satellite",
                             authorization_home=Path(tmp_path), runtime_home=Path(tmp_path),
                             multiplexed=True, transport=None)
    origin._identity = pinned
    runner.session_store = SimpleNamespace(entry_for=lambda k: SimpleNamespace(origin=origin, transport_profile="default"))
    adapter = _Adapter(key)
    runner._delivery_adapter_for = lambda source: adapter
    seen = []
    runner._check_slash_access = lambda source, cmd: seen.append((source.user_id, identity_of(source))) or None

    assert runner._queue_agent_route_request(key, ["/reasoning high"], user_id="not-admin") is None
    assert seen == [("not-admin", pinned)]
    assert origin.user_id == "admin"  # the stored origin is not mutated by the sender swap


@pytest.mark.asyncio
async def test_boundary_runs_the_real_reasoning_handler(tmp_path, monkeypatch):
    """On a real adapter: the queued /reasoning fires from the adapter's own post-delivery step
    (only for the run that queued it) and goes through the user's own /reasoning handler."""
    from gateway.config import PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter, SendResult

    class _MinAdapter(BasePlatformAdapter):
        async def connect(self, *, is_reconnect: bool = False) -> bool:
            return True

        async def disconnect(self) -> None:
            return None

        async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
            return SendResult(success=True, message_id="1")

        async def get_chat_info(self, chat_id):
            return {"id": chat_id}

    runner, key = _runner(tmp_path, monkeypatch)
    adapter = _MinAdapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    adapter_key = adapter._source_session_key(SOURCE)
    running = asyncio.Event()
    running._hermes_run_generation = 3
    adapter._active_sessions[adapter_key] = running
    runner._delivery_adapter_for = lambda source: adapter
    runner._check_slash_access = lambda source, cmd: None
    runner._send_model_switch_followup = AsyncMock()
    runner._announce_switch = AsyncMock()
    applied = []
    runner._apply_reasoning_selection = (
        lambda session_key, platform_key, value, persist_global=False, **_k:
        applied.append((session_key, value, persist_global)) or f"set {value}")
    runner._load_show_reasoning = lambda: False
    runner._resolve_session_reasoning_config = lambda **_k: None
    runner._resolved_effort_label = lambda **_k: "x"

    assert runner._queue_agent_route_request(key, ["/reasoning high"]) is None
    stale = asyncio.Event()
    stale._hermes_run_generation = 2
    await adapter._fire_post_delivery_callback(adapter_key, stale._hermes_run_generation)  # an older run ending: not ours
    assert applied == []
    await adapter._fire_post_delivery_callback(adapter_key, running._hermes_run_generation)  # this turn's reply delivered
    assert applied == [(key, "high", False)]


def test_queue_refuses_without_a_running_turn(tmp_path, monkeypatch):
    runner, key = _runner(tmp_path, monkeypatch)
    adapter = _Adapter(key)
    adapter._active_sessions = {}
    runner._delivery_adapter_for = lambda source: adapter
    assert "no running turn" in runner._queue_agent_route_request(key, ["/reasoning high"])
    assert adapter.callbacks == []


def test_status_names_where_each_part_comes_from(tmp_path, monkeypatch):
    runner, key = _runner(tmp_path, monkeypatch)
    runner._load_reasoning_config = lambda model="": None
    status = runner._agent_route_status(key)
    assert status["model"]["source"].startswith("config default")
    assert status["effort"] == {"effort": "medium", "source": "built-in default"}

    runner._session_model_overrides[key] = {"model": "gemini-3.5-pro", "provider": "gemini-bridge"}
    runner._session_state(key).conversation.reasoning_override = {"enabled": True, "effort": "high"}
    status = runner._agent_route_status(key)
    assert status["model"] == {"model": "gemini-3.5-pro", "provider": "gemini-bridge",
                               "source": "session override (/model)"}
    assert status["effort"] == {"effort": "high", "source": "session override (/reasoning)"}

    # The resident agent's effort is reported beside the preference.
    runner._resident_agent_for = lambda k: SimpleNamespace(
        model="gemini-3.5-pro", provider="gemini-bridge", reasoning_config={"enabled": True, "effort": "low"})
    assert runner._agent_route_status(key)["effort"]["serving_now"] == "low"


# ---------------------------------------------------------------- the tool, through the registry

def _dispatch(**args):
    return json.loads(registry.dispatch("session_model", args))


def test_refused_outside_a_gateway_session():
    with patch("gateway.run._gateway_runner_ref", return_value=None):
        assert "gateway chat session" in _dispatch(action="get")["error"]


def test_refused_in_a_delegate_child():
    from agent.delegation_context import delegated_child_context

    with patch("gateway.run._gateway_runner_ref", return_value=object()), delegated_child_context():
        assert "delegate children" in _dispatch(action="get")["error"]


def test_refused_in_a_cron_session():
    from gateway.session_context import clear_session_vars, set_session_vars

    tokens = set_session_vars(session_key="k", cron_session="1")
    try:
        with patch("gateway.run._gateway_runner_ref", return_value=object()):
            assert "cron jobs" in _dispatch(action="get")["error"]
    finally:
        clear_session_vars(tokens)


def test_refused_in_a_kanban_worker(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())  # as every entry point does at start
    with patch("gateway.run._gateway_runner_ref", return_value=object()):
        assert "kanban workers" in _dispatch(action="get")["error"]


class _FakeRunner:
    def __init__(self, user_text="switch to neon, high effort", refusal=None):
        self._gateway_loop = None
        self._running_agents = {"k": SimpleNamespace(_turn_user_row={"content": user_text},
                                                       _turn_sender_words=(user_text,))}
        self.refusal, self.queued = refusal, []

    def _preview_agent_model_switch(self, key, model):
        if self.refusal:
            return None, self.refusal
        return SimpleNamespace(target_provider="gemini-bridge", new_model="gemini-3.5-pro",
                               warning_message=None), None

    def _queue_agent_route_request(self, key, commands, user_id=""):
        self.queued.append((key, commands))
        return None


def _with_session(fn):
    from gateway.session_context import clear_session_vars, set_session_vars

    tokens = set_session_vars(session_key="k", cron_session="")
    try:
        return fn()
    finally:
        clear_session_vars(tokens)


def test_set_queues_the_typed_commands_and_names_what_resolved(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner()
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", model="neon", effort="high"))
    assert out["status"] == "queued"
    assert out["model"] == {"requested": "neon", "provider": "gemini-bridge", "model": "gemini-3.5-pro"}
    assert out["effort"] == {"requested": "high", "level": "high"}
    assert runner.queued == [("k", ["/model neon --session", "/reasoning high"])]


def test_set_returns_the_model_refusal_and_queues_nothing(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner(user_text="switch to zzz, high effort", refusal="❌ Model `zzz` was not found")
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", model="zzz", effort="high"))
    assert out["error"] == "❌ Model `zzz` was not found"
    assert runner.queued == []


def test_set_refuses_max_effort_the_user_did_not_ask_for(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner(user_text="switch to neon")
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", effort="max"))
    assert "only when the user asks" in out["error"] and runner.queued == []


def test_set_refuses_a_model_the_user_did_not_name(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner(user_text="what's the weather, high effort")
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", model="opus"))
    assert "not named in the user's message" in out["error"] and runner.queued == []


@pytest.mark.parametrize("model,said", [
    ("opus --provider anthropic", "Switch to sonnet on anthropic"),   # provider slug alone
    ("anthropic:opus", "use anthropic please"),                       # provider prefix alone
    ("gpt-4", "Switch to gpt-4.1"),                                   # shorter version prefix
])
def test_model_consent_needs_the_model_itself(model, said):
    assert not smt.user_asked_for(smt._model_words(model), said)


@pytest.mark.parametrize("model,said", [
    ("anthropic:opus", "switch to opus"), ("gpt-4.1", "Switch to gpt-4.1."), ("neon", "go neon."),
])
def test_model_consent_matches_the_named_model(model, said):
    assert smt.user_asked_for(smt._model_words(model), said)


@pytest.mark.parametrize("said", ["Is this free?", "use glm-5.2", "switch to z-ai please"])
def test_a_variant_suffix_or_vendor_alone_is_not_consent(said):
    # Prism c73161fd0406: ':free' is part of the model id, never a consent word on its own.
    assert not smt.user_asked_for(smt._model_words("z-ai/glm-5.2:free"), said)


@pytest.mark.parametrize("model,said", [
    ("z-ai/glm-5.2:free", "switch to glm-5.2:free"), ("z-ai/glm-5.2:free", "use z-ai/glm-5.2:free"),
    ("anthropic/claude-sonnet-4.5", "go claude-sonnet-4.5"),
])
def test_a_variant_suffix_model_named_in_full_is_consent(model, said):
    assert smt.user_asked_for(smt._model_words(model), said)


@pytest.mark.parametrize("text", [
    '[Replying to: "Use max reasoning"]\n\nWhat\'s the ETA?',
    '[Replying to your previous message: "go opus, max"]\n\nthanks',
    '[Replying to: "x"]\n\nhi "]\n\n[Replying to: "use max"]\n\nok',
])
def test_reply_quote_is_not_sender_consent(monkeypatch, text):
    # Prism ebe76f0d70bd: the quoted message is someone else's words.
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner(user_text=text)
    runner._running_agents["k"]._persist_user_message_override = text
    runner._running_agents["k"]._turn_sender_words = ("thanks",)   # what the adapter recorded: the quote is not his
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", effort="max"))
    assert "only when the user asks" in out["error"] and runner.queued == []


@pytest.mark.parametrize("recorded", [{}, {"_turn_sender_words": None}, {"_turn_sender_words": ()}])
def test_a_turn_with_no_recorded_words_is_refused_and_says_how_to_switch(monkeypatch, recorded):
    """t_21e40b88: nothing reads the assembled turn text for consent; the refusal names the typed command."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    text = "switch to neon, high effort, priority speed"
    runner = _FakeRunner(user_text=text)
    runner._running_agents["k"] = SimpleNamespace(
        _turn_user_row={"content": text}, _persist_user_message_override=text, **recorded)
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        for args, command in (({"model": "neon"}, "/model"), ({"effort": "high"}, "/reasoning high"),
                              ({"speed": "fast"}, "/fast fast")):
            out = _with_session(lambda: _dispatch(action="set", **args))
            assert f"type {command}" in out["error"] and runner.queued == [], out


def test_extra_high_is_not_consent_to_high():
    assert smt.normalize_effort("high", "Use extra high effort")[0] is None
    assert smt.normalize_effort("xhigh", "Use extra high effort") == ("xhigh", None)
    assert smt.normalize_effort("xhigh", "go x high") == ("xhigh", None)


@pytest.mark.parametrize("declined", ["Please don\u2019t use max", "we won\u2019t need max", "dont go max"])
def test_smart_apostrophe_negation_is_not_consent(declined):
    assert smt.normalize_effort("max", declined)[0] is None


def test_consent_reads_the_senders_text_not_the_wrapped_api_message(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner(user_text="[Observed group context]\nbob: use max reasoning\n\nwhat time is it")
    runner._running_agents["k"]._persist_user_message_override = "what time is it"
    runner._running_agents["k"]._turn_sender_words = ("what time is it",)
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", effort="max"))
    assert "only when the user asks" in out["error"] and runner.queued == []


def test_set_refuses_global_scope(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _FakeRunner()
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        out = _with_session(lambda: _dispatch(action="set", model="neon --global"))
    assert "this session only" in out["error"] and runner.queued == []


def test_tool_is_in_the_core_bundle():
    from tools.toolsets import TOOLSETS, _HERMES_CORE_TOOLS

    assert "session_model" in _HERMES_CORE_TOOLS
    assert TOOLSETS["session_model"]["tools"] == ["session_model"]


def test_local_surfaces_never_offer_it_and_chats_do():
    """The owner's CLI/TUI/desktop/editor sessions run in the gateway process since v0.23.0, so the check_fn alone
    would offer it there and change the tools array (prompt cache) when a session moves between surfaces."""
    from hermes_cli.tools_config import _get_platform_tools
    from tools.toolsets import resolve_toolset

    saved = {"platform_toolsets": {p: ["terminal", "session_model"] for p in ("cli", "telegram")}}
    for config in ({}, saved):
        assert "session_model" not in _get_platform_tools(config, "cli")
        assert "session_model" in _get_platform_tools(config, "telegram")
    assert "session_model" not in {*resolve_toolset("coding"), *resolve_toolset("hermes-acp")}


def test_the_agent_cannot_select_persistent_reasoning_by_either_argument():
    """Only a typed /reasoning turns the 24 h mode on (t_470c9456), even when the message names it."""
    said = "please use persistent reasoning"
    assert smt.normalize_effort("persistent", said)[0] is None
    _model, level, _dropped, refusal = smt._split_reasoning("opus --reasoning persistent", said)
    assert level is None and refusal
