"""Exercise real agent retries, route mutation, and gateway delivery together."""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import openai
import pytest

import hermes_time
from agent.auxiliary_client import clear_runtime_main
from agent.error_classifier import FailoverReason
from gateway.config import Platform
from gateway.run import GatewayRunner, TurnRunner
from gateway.run_turn import RouteOrigin
from gateway.session import SessionSource
from gateway.turn_context import TurnContext
from run_agent import AIAgent


@pytest.fixture(autouse=True)
def isolate_auxiliary_route():
    clear_runtime_main()
    try:
        yield
    finally:
        clear_runtime_main()


class RecordingAdapter:
    def __init__(self):
        self.messages = []

    async def send(self, chat_id, content, metadata=None):
        self.messages.append((chat_id, content, metadata))
        return SimpleNamespace(success=True, message_id=str(len(self.messages)))

    async def send_model_picker(self, *, on_model_selected, **kwargs):
        self.picker_callback = on_model_selected
        return SimpleNamespace(success=True)

    async def send_or_update_status(self, *args, **kwargs):
        raise AssertionError(
            "Route changes must not use an overwriteable status bubble"
        )


def make_agent(monkeypatch):
    monkeypatch.setattr("tools.schemas.get_tool_definitions", lambda **kw: [])
    monkeypatch.setattr("run_agent.check_toolset_requirements", lambda *a, **kw: {})
    monkeypatch.setattr("run_agent.OpenAI", MagicMock())
    monkeypatch.setattr(
        "hermes_cli.config.read_raw_config",
        lambda: {
            "model": {"announce_route_change": True, "announce_recovery": True},
        },
    )
    # The retry loop now lives in agent/turn_recovery.py and resolves its
    # backoff helpers lazily from agent.retry_utils, so patch the source
    # module (patching the conversation_loop facade no longer intercepts).
    monkeypatch.setattr(
        "agent.retry_utils.jittered_backoff", lambda *a, **kw: 0.0
    )
    # Pool-capacity 503s wait via capacity_retry_wait, not jittered_backoff
    # (~6s real sleep per 503). Keep its give-up decision (None), zero the wait.
    import agent.retry_utils as _ru

    _capacity_wait = _ru.capacity_retry_wait
    monkeypatch.setattr(
        _ru,
        "capacity_retry_wait",
        lambda **kw: None if _capacity_wait(**kw) is None else 0.0,
    )
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length", lambda *a, **kw: 200000
    )
    monkeypatch.setattr(
        "agent.context_compressor.get_model_context_length", lambda *a, **kw: 200000
    )
    monkeypatch.setattr(
        "hermes_cli.model_normalize.normalize_model_for_provider",
        lambda model, provider: model,
    )

    def resolve(provider, model, **kwargs):
        return SimpleNamespace(
            api_key="test-key",
            base_url="https://fallback.example/v1",
            _custom_headers=None,
            default_headers=None,
        ), model

    monkeypatch.setattr("agent.auxiliary_client.resolve_provider_client", resolve)
    agent = AIAgent(
        api_key="test-key",
        base_url="https://primary.example/v1",
        provider="openrouter",
        model="primary/model",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        fallback_model=[
            {"provider": "openrouter", "model": "fallback/one"},
            {"provider": "openrouter", "model": "fallback/two"},
        ],
    )
    agent._api_max_retries = 3
    for name in ("_persist_session", "_save_trajectory", "_cleanup_task_resources"):
        monkeypatch.setattr(agent, name, lambda *a, **kw: None)
    monkeypatch.setattr(agent, "_try_recover_primary_transport", lambda *a, **kw: False)
    return agent


def response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Recovered", tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


async def _drain_scheduled_sends():
    """Let sends the worker thread already scheduled on this loop run to completion.

    fork (parity 2026-10-01 CI): one ``sleep(0)`` was not always enough on a loaded Blacksmith slice
    (run 37113322684: 0 == 1 messages for 3 parametrizations that pass everywhere else).
    """
    for _ in range(20):
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)


async def bind_delivery(agent, adapter):
    source = SimpleNamespace(platform=Platform.DISCORD, chat_id="test-chat")
    ctx = TurnContext(
        source=source,
        _run_still_current=lambda: True,
        _loop_for_step=asyncio.get_running_loop(),
        _status_adapter_resolver=lambda: adapter,
        _status_chat_id=source.chat_id,
        _status_thread_metadata={"thread_id": "test-thread"},
    )
    runner = TurnRunner(SimpleNamespace(), ctx)
    agent.status_callback = runner._status_callback_sync


@pytest.mark.parametrize("reason", list(FailoverReason))
def test_every_cause_announces_route_change_in_same_turn(monkeypatch, reason):
    """Mutation: remove _emit_fallback_announce in try_activate_fallback -> RED."""
    agent = make_agent(monkeypatch)
    if reason is FailoverReason.relay_draining:
        # Provider-wide: same-provider entries are skipped by design
        # (t_4349cf26), so the contract runs on a cross-provider entry.
        agent._fallback_chain = [{"provider": "openai-codex", "model": "fallback/one"}]
    adapter = RecordingAdapter()

    async def scenario():
        await bind_delivery(agent, adapter)
        agent._current_turn_id = "test-turn"
        assert await asyncio.to_thread(agent._try_activate_fallback, reason=reason)
        # Drain all sends scheduled before activation returned, on this same loop.
        await _drain_scheduled_sends()
        assert len(adapter.messages) == 1
        assert agent._last_fallback_event["turn_id"] == "test-turn"

    asyncio.run(scenario())
    chat, text, metadata = adapter.messages[0]
    assert chat == "test-chat" and metadata == {"thread_id": "test-thread"}
    fb_route = ("openai-codex/fallback/one" if reason is FailoverReason.relay_draining
                else "openrouter/fallback/one")
    assert "openrouter/primary/model" in text and fb_route in text
    assert "Model fallback" in text


@pytest.mark.parametrize("announce_recovery", [True, False])
def test_pool_exhaustion_then_429_delivers_each_hop_before_final(
    monkeypatch, announce_recovery, capsys
):
    agent = make_agent(monkeypatch)
    adapter = RecordingAdapter()
    attempts = []
    request = httpx.Request("POST", "https://primary.example/v1/chat/completions")
    errors = [
        openai.InternalServerError(
            "no eligible sub",
            response=httpx.Response(503, request=request),
            body={"error": "no eligible sub"},
        )
        for _ in range(3)
    ]
    errors.append(
        openai.RateLimitError(
            "rate limited",
            response=httpx.Response(429, request=request),
            body={"error": "rate limited"},
        )
    )

    def call(*args, **kwargs):
        attempts.append(agent.model)
        if errors:
            raise errors.pop(0)
        return response()

    monkeypatch.setattr(agent, "_interruptible_api_call", call)
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", call)

    async def scenario():
        await bind_delivery(agent, adapter)
        result = await asyncio.to_thread(agent.run_conversation, "hello")
        await _drain_scheduled_sends()
        assert result["final_response"] == "Recovered"
        assert result["completed"] is True
        assert len(adapter.messages) == 2
        assert all(chat == "test-chat" for chat, _, _ in adapter.messages)
        # A bare no-eligible refusal proves no quota or occupied-slot cause.
        assert "relay unavailable" in adapter.messages[0][1]
        assert "cause not stated" in adapter.messages[0][1]
        assert "rate limit" in adapter.messages[1][1]
        # Actual restore method, not a direct call to the formatter.
        monkeypatch.setattr(
            "hermes_cli.config.read_raw_config",
            lambda: {
                "model": {"announce_recovery": announce_recovery},
            },
        )
        agent._rate_limited_until = 0
        # Phase 2 (fallback spec §4.2): the primary's pool-wide quota_model
        # armed a sticky episode, so the next turn boundary stays put ...
        await asyncio.to_thread(agent._restore_primary_runtime)
        await _drain_scheduled_sends()
        assert len(adapter.messages) == 2
        # ... until the §4.3 gate opens (until passed, fallback idle > 60 min).
        from agent import fallback_sticky_store as fss
        from agent import fallback_wiring as fw

        key = fw.key_for(agent)
        state = fss.get(key)
        assert state is not None and state.active and state.cls == "quota_model"
        now = time.time()
        state.until_epoch = now - 1
        state.last_fallback_call_epoch = now - 61 * 60
        fss.default_store().put(key, state, now)
        await asyncio.to_thread(agent._restore_primary_runtime)
        await _drain_scheduled_sends()
        assert len(adapter.messages) == 2 + int(announce_recovery)
        if announce_recovery:
            assert "Model recovery" in adapter.messages[-1][1]
            assert "fallback idle 61m" in adapter.messages[-1][1]

    asyncio.run(scenario())
    assert attempts == ["primary/model"] * 3 + ["fallback/one", "fallback/two"]
    console = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("🔄 Model")
    ]
    assert console == [text for _, text, _ in adapter.messages]


def test_effort_only_fallback_and_restore_are_each_delivered(monkeypatch, capsys):
    """Mutation: drop effort from the fallback identity tuples -> silent/RED."""
    agent = make_agent(monkeypatch)
    agent.reasoning_config = {"effort": "high"}
    agent._primary_runtime["reasoning_config"] = dict(agent.reasoning_config)
    agent._fallback_chain = [
        {
            "provider": agent.provider,
            "model": agent.model,
            "base_url": "https://fallback.example/v1",
            "reasoning_effort": "medium",
        }
    ]
    adapter = RecordingAdapter()

    async def scenario():
        await bind_delivery(agent, adapter)
        assert await asyncio.to_thread(
            agent._try_activate_fallback, reason=FailoverReason.overloaded
        )
        await _drain_scheduled_sends()
        assert agent.reasoning_config["effort"] == "medium"
        assert len(adapter.messages) == 1
        assert "(high)" in adapter.messages[0][1]
        assert "(medium)" in adapter.messages[0][1]
        assert await asyncio.to_thread(agent._restore_primary_runtime)
        await _drain_scheduled_sends()
        assert agent.reasoning_config["effort"] == "high"
        assert len(adapter.messages) == 2
        assert "Model recovery" in adapter.messages[-1][1]
        assert "(medium)" in adapter.messages[-1][1]
        assert "(high)" in adapter.messages[-1][1]

    asyncio.run(scenario())
    console = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("🔄 Model")
    ]
    assert console == [text for _, text, _ in adapter.messages]


@pytest.mark.parametrize(
    "prior",
    [
        {"provider": "other", "model": "old-model", "effort": "high"},
        {"provider": "openrouter", "model": "primary/model", "effort": "high"},
    ],
)
@pytest.mark.parametrize("cached", [False, True])
def test_reinit_route_or_effort_change_is_delivered_by_real_turn_runner(
    monkeypatch, prior, cached
):
    """Removing the pre-run re-init announcement call must turn this RED."""
    agent = make_agent(monkeypatch)
    agent.reasoning_config = {"effort": "high"}
    monkeypatch.setattr(agent, "_interruptible_api_call", lambda *a, **kw: response())
    monkeypatch.setattr(
        agent, "_interruptible_streaming_api_call", lambda *a, **kw: response()
    )
    adapter = RecordingAdapter()
    owner = make_turn_owner(agent, prior, cached=cached)

    async def scenario():
        await run_turn(owner, agent, adapter)
        assert len(adapter.messages) == 1
        text = adapter.messages[0][1]
        if not cached:
            assert f"{prior['provider']}/{prior['model']}" in text
        assert "openrouter/primary/model" in text
        assert "high" in text and "medium" in text

    asyncio.run(scenario())


def make_turn_owner(agent, prior, *, cached=True, effort="medium"):
    owner = MagicMock()
    owner.config = SimpleNamespace(streaming=None)
    owner._provider_routing = {}
    owner._agent_cache_lock = None
    owner._agent_cache = {}
    if cached:
        owner._agent_cache_lock = threading.RLock()
        owner._agent_cache["test-session-key"] = (agent, ("test-signature",))
    owner._session_db = None
    owner._prefill_messages = None
    owner._pending_model_notes = {}
    owner._pending_skills_reload_notes = {}
    owner._override_target_just_changed = {}
    # Upstream (parity 2026-10-01): run_sync counts consecutive transcript-lag turns here;
    # on a MagicMock owner the getattr default never fires, so give it the real dict.
    owner._transcript_lag_streaks = {}
    owner.session_store._lock = None
    entry = SimpleNamespace(
        last_served_identity=prior, model_override_identity=None, resume_pending=False
    )
    owner.session_store._entries = {"test-session-key": entry}
    owner._get_system_prompt_for_channel.return_value = None
    owner._resolve_session_agent_runtime.return_value = (agent.model, {}, RouteOrigin())
    owner._resolve_session_reasoning_config.return_value = {"effort": effort}
    owner._resolve_session_service_tier.return_value = None
    owner._resolve_turn_agent_config.return_value = {
        "model": agent.model,
        "runtime": {},
    }
    owner._agent_config_signature.return_value = ("test-signature",)
    owner._extract_cache_busting_config.return_value = {}
    owner._refresh_fallback_model.return_value = None
    owner._idle_compact_after_for_source.return_value = 0
    owner._consume_pending_native_image_paths.return_value = []
    owner._consume_pending_turn_sidecar_notes.return_value = []
    owner._is_telegram_topic_lane.return_value = False
    owner._is_discord_auto_thread_lane.return_value = False
    owner._is_relay_discord_channel_lane.return_value = False
    owner._announce_reinit_recovery = GatewayRunner._announce_reinit_recovery.__get__(
        owner
    )
    owner._announce_and_persist_served_route = (
        GatewayRunner._announce_and_persist_served_route.__get__(owner)
    )
    owner._switch_announce_enabled = GatewayRunner._switch_announce_enabled
    return owner


async def run_turn(owner, agent, adapter, user_config=None, history=()):
    ctx = TurnContext(
        source=SessionSource(
            platform=Platform.DISCORD, chat_id="test-chat", user_id="test-user"
        ),
        message="hello",
        history=list(history),
        session_id=agent.session_id,
        session_key="test-session-key",
        user_config=user_config or {},
        AIAgent=lambda **kw: agent,
        resolve_display_setting=lambda *a: False,
        _run_still_current=lambda: True,
        _hooks_ref=SimpleNamespace(loaded_hooks=False),
        _status_adapter_resolver=lambda: adapter,
        _status_chat_id="test-chat",
        _loop_for_step=asyncio.get_running_loop(),
    )
    runner = TurnRunner(owner, ctx)
    ctx._status_callback_sync = runner._status_callback_sync
    result = await asyncio.to_thread(runner.run_sync)
    await _drain_scheduled_sends()
    assert result["final_response"] == "Recovered"
    return result


def test_cross_session_pin_mismatch_announces_on_emitted_turn(monkeypatch, tmp_path):
    """Mutation: remove run_sync's chat-pin check -> no durable notice -> RED."""
    from gateway.chat_model_pins import ChatModelPins
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    agent = make_agent(monkeypatch)
    monkeypatch.setattr(agent, "_interruptible_api_call", lambda *a, **kw: response())
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", lambda *a, **kw: response())
    owner = make_turn_owner(agent, None)
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    store._db = None
    owner.session_store = store
    ChatModelPins(tmp_path).set("main", "discord", "test-chat", {
        "model": "user-pinned/model", "provider": "openrouter",
    })
    adapter = RecordingAdapter()

    async def scenario():
        result = await run_turn(owner, agent, adapter)
        assert result["final_response"] == "Recovered"
        notices = [text for _, text, _ in adapter.messages if "this chat is pinned to" in text]
        assert len(notices) == 1
        assert notices[0].startswith("⚠️ replying on openrouter/primary/model")
        assert "openrouter/user-pinned/model" in notices[0]

    asyncio.run(scenario())


@pytest.mark.parametrize("event, tail", [
    (None, "on fallback from pinned openrouter/user-pinned/model"),
    # t_30f51ad8: the relay refused the pin; the reason reaches the chat, not only the ledger.
    ({"old_provider": "openrouter", "head_label": "pinned seat unavailable", "pin_rider": "pinned seat drained"},
     "pinned seat drained; back to openrouter/user-pinned/model when it is available"),
])
def test_pinned_session_on_its_own_fallback_says_so_once_per_episode(monkeypatch, tmp_path, event, tail):
    """t_40a9186f: the pinned session replying on its own fallback read "emitting
    session uses a different route", on every reply. Mutation: pass
    own_fallback=False from _announce_chat_pin_mismatch -> RED (wording + count)."""
    from gateway.chat_model_pins import ChatModelPins
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    agent = make_agent(monkeypatch)
    agent._last_fallback_event = event
    monkeypatch.setattr(agent, "_interruptible_api_call", lambda *a, **kw: response())
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", lambda *a, **kw: response())
    owner = make_turn_owner(agent, None)
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    store._db = None
    owner.session_store = store
    pin = {"model": "user-pinned/model", "provider": "openrouter"}
    ChatModelPins(tmp_path).set("main", "discord", "test-chat", pin)
    # The emitting session is this chat's own, so its choice IS the pin: this is its own failover.
    monkeypatch.setattr(store, "get_chat_model_pin", lambda key: (True, dict(pin)))
    adapter = RecordingAdapter()

    async def scenario():
        await run_turn(owner, agent, adapter)
        await run_turn(owner, agent, adapter)
        notices = [text for _, text, _ in adapter.messages if "⚠️ replying on" in text]
        assert len(notices) == 1, notices
        assert notices[0] == f"⚠️ replying on openrouter/primary/model — {tail}", notices[0]
        assert "different route" not in notices[0]

    asyncio.run(scenario())


def test_chat_pin_notice_branches():
    from agent.chat_completion_helpers import chat_pin_own_fallback, format_chat_pin_notice

    pin = {"model": "claude-fable-5-1", "provider": "claude-alr"}
    own = format_chat_pin_notice("claude-fable-5-1", "claude-btpr", pin, own_fallback=True,
                                 fallback_label="content-alias refused")
    assert own == ("⚠️ replying on claude-btpr/claude-fable-5-1 (fallback: content-alias refused)"
                   " — pinned route claude-alr/claude-fable-5-1")
    other = format_chat_pin_notice("claude-fable-5-1", "claude-btpr", pin)
    assert other.endswith("emitting session uses a different route")
    agent = SimpleNamespace(_primary_runtime={"model": "claude-fable-5-1", "provider": "claude-alr"},
                            _last_fallback_event={"head_label": "content-alias refused"})
    assert chat_pin_own_fallback(agent, pin) == (True, "content-alias refused")
    agent._primary_runtime = {"model": "claude-fable-5-1", "provider": "claude-dtlr"}
    assert chat_pin_own_fallback(agent, pin) == (False, None)


def test_chat_pin_to_slot_name_matches_the_slots_current_id(monkeypatch):
    """t_13e3c18c: a chat pinned with ``!model opus`` replying on the slot's id is not a fallback."""
    from agent.chat_completion_helpers import chat_pin_own_fallback, format_chat_pin_notice
    from hermes_cli import model_registry

    monkeypatch.setattr(model_registry, "slot_view", lambda: {"opus": "claude-opus-5-5"})
    pin = {"model": "opus", "provider": "claude-alr"}
    agent = SimpleNamespace(_primary_runtime={"model": "claude-opus-5-5", "provider": "claude-alr"},
                            _last_fallback_event=None)
    own, label = chat_pin_own_fallback(agent, pin)
    assert own is True
    assert format_chat_pin_notice("claude-opus-5-5", "claude-alr", pin,
                                  own_fallback=own, fallback_label=label) is None
    # A session override that stores the slot name is the pinned session too.
    assert chat_pin_own_fallback(SimpleNamespace(_primary_runtime=None), pin,
                                 {"model": "opus", "provider": "claude-alr"})[0] is True
    # A real fallback off the slot still warns, naming the slot.
    real = format_chat_pin_notice("claude-fable-5-1", "claude-btpr", pin, own_fallback=True)
    assert real == ("⚠️ replying on claude-btpr/claude-fable-5-1 — on fallback from "
                    "pinned claude-alr/opus")
    assert format_chat_pin_notice("claude-sonnet-5", "claude-alr", pin) is not None
    # A lane-prefixed slot pin matches the live id with the prefix normalized off.
    monkeypatch.setattr(model_registry, "slot_view", lambda: {"sol": "gpt-6.2-sol"})
    cpa = {"model": "cpa/sol", "provider": "cpa"}
    assert format_chat_pin_notice("gpt-6.2-sol", "cpa", cpa) is None
    assert format_chat_pin_notice("cpa/gpt-6.2-sol", "cpa", cpa) is None
    assert format_chat_pin_notice("gpt-6.1", "cpa", cpa) is not None
    # A literal (non-slot) pin compares as before.
    lit = {"model": "claude-opus-5-1", "provider": "claude-alr"}
    assert format_chat_pin_notice("claude-opus-5-1", "claude-alr", lit) is None
    assert format_chat_pin_notice("claude-opus-5-5", "claude-alr", lit) is not None


def prepare_warm_fallback(monkeypatch, same_route):
    agent = make_agent(monkeypatch)
    agent.reasoning_config = {"effort": "medium"}
    agent._primary_runtime["reasoning_config"] = dict(agent.reasoning_config)
    agent._fallback_chain = [{
        "provider": agent.provider,
        "model": agent.model if same_route else "fallback/one",
        "base_url": "https://fallback.example/v1",
        "reasoning_effort": "high",
    }]
    monkeypatch.setattr(agent, "_interruptible_api_call", lambda *a, **kw: response())
    monkeypatch.setattr(
        agent, "_interruptible_streaming_api_call", lambda *a, **kw: response()
    )
    return agent


@pytest.mark.parametrize("same_route", [False, True])
@pytest.mark.parametrize("effort", ["medium", "low"])
@pytest.mark.parametrize("announce_switch", [False, True])
@pytest.mark.parametrize("announce_recovery", [False, True])
def test_warm_cache_recovery_preserves_from_effort_and_announces_once(
    monkeypatch, capsys, same_route, effort, announce_switch, announce_recovery
):
    """Mutation: unconditionally overwrite live effort in run_sync -> RED."""
    agent = prepare_warm_fallback(monkeypatch, same_route)
    adapter = RecordingAdapter()
    owner = make_turn_owner(agent, None, effort=effort)
    config = {"model": {
        "announce_switch": announce_switch, "announce_recovery": announce_recovery,
    }}
    monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: config)

    async def scenario():
        await bind_delivery(agent, adapter)
        assert await asyncio.to_thread(
            agent._try_activate_fallback, reason=FailoverReason.overloaded
        )
        await _drain_scheduled_sends()
        assert len(adapter.messages) == 1
        # Strip the §4.8 cause rider (" — <cause> <hop> <sub>, <time>").
        fallback = adapter.messages[0][1].split(" — ", 1)[0].split(": ", 1)[1]
        assert fallback.endswith("(high)")
        capsys.readouterr()
        adapter.messages.clear()

        result = await run_turn(owner, agent, adapter, config)
        assert agent.model == "primary/model"
        assert result["reasoning_config"] == {"effort": effort}
        assert not agent._fallback_activated
        assert len(adapter.messages) == int(announce_recovery)
        if announce_recovery:
            chat, text, _ = adapter.messages[0]
            assert chat == "test-chat"
            assert "Model recovery (restore)" in text
            before, after = fallback.split(" → ")
            assert text.split(": ", 1)[1] == (
                f"{after} → {before.replace('(medium)', f'({effort})')}"
            )
        console = [line for line in capsys.readouterr().out.splitlines()
                   if line.startswith(("🔄 Model", "🔀 Model"))]
        assert console == [text for _, text, _ in adapter.messages]

    asyncio.run(scenario())


@pytest.mark.parametrize("same_route", [False, True])
def test_warm_cache_blocked_recovery_keeps_fallback_effort(
    monkeypatch, same_route
):
    agent = prepare_warm_fallback(monkeypatch, same_route)
    adapter = RecordingAdapter()
    owner = make_turn_owner(agent, None, effort="low")
    config = {"model": {"announce_switch": True, "announce_recovery": True}}
    monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: config)

    async def scenario():
        await bind_delivery(agent, adapter)
        assert await asyncio.to_thread(
            agent._try_activate_fallback, reason=FailoverReason.overloaded
        )
        await _drain_scheduled_sends()
        old_model = agent.model
        adapter.messages.clear()
        agent._rate_limited_until = hermes_time.deadline_clock() + 3600
        for _ in range(2):
            result = await run_turn(owner, agent, adapter, config)
            assert agent.model == old_model
            assert agent._fallback_activated
            assert result["reasoning_config"]["effort"] == "high"
            assert adapter.messages == []
        agent._rate_limited_until = 0
        result = await run_turn(owner, agent, adapter, config)
        assert result["reasoning_config"] == {"effort": "low"}
        assert len(adapter.messages) == 1
        assert "Model recovery (restore)" in adapter.messages[0][1]
        assert f"openrouter/{old_model} (high) → openrouter/primary/model (low)" in adapter.messages[0][1]

    asyncio.run(scenario())


@pytest.mark.parametrize("announce_switch", [False, True])
def test_cached_config_effort_change_survives_later_fallback(
    monkeypatch, announce_switch
):
    """Mutation: omit primary reasoning snapshot refresh in run_sync -> RED."""
    agent = prepare_warm_fallback(monkeypatch, same_route=False)
    adapter = RecordingAdapter()
    owner = make_turn_owner(agent, None, effort="low")
    config = {"model": {"announce_switch": announce_switch, "announce_recovery": False}}
    monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: config)

    async def scenario():
        result = await run_turn(owner, agent, adapter, config)
        assert result["reasoning_config"] == {"effort": "low"}
        assert len(adapter.messages) == int(announce_switch)
        if announce_switch:
            assert "Model switched" in adapter.messages[0][1]
            assert "effort medium→low" in adapter.messages[0][1]
        await run_turn(owner, agent, adapter, config)
        assert len(adapter.messages) == int(announce_switch)  # no-op is silent
        assert await asyncio.to_thread(
            agent._try_activate_fallback, reason=FailoverReason.overloaded
        )
        await _drain_scheduled_sends()
        adapter.messages.clear()
        # Exercise core restoration too: gateway config refresh must update the
        # snapshot, not leave the next non-gateway restore pointing at old effort.
        assert await asyncio.to_thread(agent._restore_primary_runtime)
        await _drain_scheduled_sends()
        assert agent.reasoning_config == {"effort": "low"}
        assert adapter.messages == []

    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("picker", [False, True])
async def test_manual_model_switch_delivers_once_without_old_turn_callback(
    tmp_path, monkeypatch, picker
):
    from tests.gateway.test_model_command_context_offload import (
        _event,
        _runner_with_store,
    )

    owner = _runner_with_store(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.model_switch.resolve_display_context_length",
        lambda *a, **kw: 200000,
    )
    # Upstream (parity 2026-10-01) extracted the picker listing into model_switch_providers;
    # the gateway reads it from there.
    monkeypatch.setattr(
        "hermes_cli.model_switch_providers.list_picker_providers",
        lambda **kw: [
            {"slug": "openrouter", "name": "OpenRouter", "models": ["gpt-5.5"]},
        ],
    )
    adapter = RecordingAdapter()
    event = _event("/model" if picker else "/model gpt-5.5")
    owner.adapters = {event.source.platform: adapter}
    key = owner._session_key_for_source(event.source)
    prior_turn = []
    agent = SimpleNamespace(
        model="fallback/model",
        provider="fallback-provider",
        reasoning_config={"effort": "medium"},
        context_compressor=SimpleNamespace(context_length=200000),
        _emit_status=prior_turn.append,
    )

    def switch(**kwargs):
        agent.model = kwargs["new_model"]
        agent.provider = kwargs["new_provider"]
        agent.reasoning_config = {"effort": "high"}

    agent.switch_model = switch
    owner._agent_cache = {key: (agent, ("signature",))}
    owner._agent_cache_lock = threading.RLock()
    state_at_send = []
    original_send = adapter.send

    async def send_after_commit(*args, **kwargs):
        override = owner._session_model_overrides.get(key) or {}
        state_at_send.append(override.get("model"))
        return await original_send(*args, **kwargs)

    adapter.send = send_after_commit
    result = await owner._handle_model_command(event)
    if picker:
        assert result is None
        result = await adapter.picker_callback("c1", "gpt-5.5", "openrouter")
    assert result is not None
    assert prior_turn == []
    assert state_at_send == ["gpt-5.5"]
    assert len(adapter.messages) == 1
    assert "fallback-provider/fallback/model" in adapter.messages[0][1]
    assert "openrouter/gpt-5.5" in adapter.messages[0][1]
    assert "medium" in adapter.messages[0][1] and "high" in adapter.messages[0][1]
