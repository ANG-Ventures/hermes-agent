"""session_model speed: the agent sets ITS OWN gateway session's /fast tier when the user asks for
it in chat, through the user's own /fast handler at the next turn boundary (t_21ecfff0).

The end-to-end tests drive the real path: registry dispatch of the tool from a worker thread (as
the agent loop calls it), the runner's preview + queue on the live event loop, the adapter's own
post-delivery hook firing the real ``_handle_fast_command``, then the next turn's route
(``_resolve_session_service_tier`` + ``_resolve_turn_agent_config``). Only the route identity
(which model/provider the session is on) is stubbed, as in tests/gateway/test_fast_command.py.
"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import hermes_yaml as yaml

import gateway.run as gateway_run
from agent import execution
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.session import SessionSource
from tools import session_model_tool as smt
from tools.registry import registry

ASTRA = ("gpt-6-astra", "openai-codex", "codex_responses")  # priority + ultrafast
SOL = ("gpt-5.6-sol", "openai-codex", "codex_responses")       # no fast tier at all
_RUNTIME = {"api_key": "***", "base_url": "https://chatgpt.com/backend-api/codex", "provider": "openai-codex",
            "api_mode": "codex_responses", "command": None, "args": [], "credential_pool": None}


def _source(chat_id, user_id="ace"):
    return SessionSource(platform=Platform.DISCORD, chat_id=chat_id, chat_type="thread", user_id=user_id,
                         thread_id=chat_id, parent_chat_id="100")


class _Adapter(BasePlatformAdapter):
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        return SendResult(success=True, message_id="1")

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


class _Rig:
    """A runner with two Discord thread sessions, A (turn running) and B (idle)."""

    def __init__(self, tmp_path, monkeypatch, route=ASTRA, config=None):
        home = tmp_path / ".hermes"
        home.mkdir(exist_ok=True)
        cfg = config if config is not None else {"model": {"default": route[0], "provider": route[1]}}
        (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        self.config_bytes = (home / "config.yaml").read_bytes()
        self.home = home
        monkeypatch.setattr(gateway_run, "_hermes_home", home)
        monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda *a, **k: dict(cfg))
        r = object.__new__(gateway_run.GatewayRunner)
        r.adapters, r._voice_mode, r._session_model_overrides = {}, {}, {}
        r._service_tier, r._agent_cache, r._agent_cache_lock = None, {}, threading.Lock()
        r._running_agents = {}
        r.config = SimpleNamespace(multiplex_profiles=False, streaming=None)
        self.a, self.b = _source("901"), _source("902")
        self.ka, self.kb = r._session_key_for_source(self.a), r._session_key_for_source(self.b)
        origins = {self.ka: self.a, self.kb: self.b}
        r.session_store = SimpleNamespace(
            entry_for=lambda k: SimpleNamespace(origin=origins[k]) if k in origins else None)
        self.route = route
        r._resolve_configured_session_route_identity = lambda **_k: self.route
        r._check_slash_access = lambda source, cmd: None
        r._send_model_switch_followup = AsyncMock()
        self.adapter = _Adapter(PlatformConfig(enabled=True), Platform.DISCORD)
        r._delivery_adapter_for = lambda source: self.adapter
        self.runner = r

    def start_turn(self, user_text, key=None, generation=5, words=None):
        """``words``: what the adapter recorded of the sender; by default all of ``user_text``, a plain message."""
        key = key or self.ka
        running = asyncio.Event()
        running._hermes_run_generation = generation
        self.adapter._active_sessions[self.adapter._source_session_key(self.a)] = running
        self.runner._running_agents[key] = SimpleNamespace(
            _persist_user_message_override=user_text, _turn_sender_words=(user_text,) if words is None else words)
        return running

    async def call(self, **args):
        """Dispatch the tool from a worker thread, bound to session A, as the agent loop does."""
        from gateway.session_context import clear_session_vars, set_session_vars

        self.runner._gateway_loop = asyncio.get_running_loop()

        def _in_thread():
            tokens = set_session_vars(session_key=self.ka, cron_session="", user_id="ace")
            try:
                with patch("gateway.run._gateway_runner_ref", return_value=self.runner):
                    return json.loads(registry.dispatch("session_model", args))
            finally:
                clear_session_vars(tokens)

        return await asyncio.to_thread(_in_thread)

    async def deliver(self, running):
        """The adapter's own post-delivery step after the turn's reply is sent."""
        await self.adapter._fire_post_delivery_callback(
            self.adapter._source_session_key(self.a), running._hermes_run_generation)

    def next_turn_overrides(self, key):
        tier = self.runner._resolve_session_service_tier(session_key=key)
        route = self.runner._resolve_turn_agent_config("hi", self.route[0], dict(_RUNTIME), service_tier=tier)
        return tier, route["request_overrides"]

    def nothing_queued(self):
        return (not self.adapter._post_delivery_callbacks
                and not (self.runner.__dict__.get("_agent_route_requests") or {}))


@pytest.fixture(autouse=True)
def _not_a_kanban_worker(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)


# ---------------------------------------------------------------- end to end, real handlers

@pytest.mark.asyncio
@pytest.mark.parametrize("said,speed,tier,wire", [
    ("switch yourself to priority speed please", "priority", "priority", {"service_tier": "priority"}),
    ("go ultra fast for this thread", "ultra fast", "ultrafast", {"service_tier": "ultrafast"}),
])
async def test_speed_lands_through_fast_and_the_next_turn_sends_it(tmp_path, monkeypatch, said, speed, tier, wire):
    rig = _Rig(tmp_path, monkeypatch)
    running = rig.start_turn(said)
    out = await rig.call(action="set", speed=speed)
    assert out["status"] == "queued", out
    assert rig.runner._agent_route_status(rig.ka)["queued_for_next_turn"] == [f"/fast {out['speed']['tier']}"]
    # Mid-turn nothing changed: this turn keeps its tier.
    assert rig.next_turn_overrides(rig.ka) == (None, {})

    await rig.deliver(running)

    assert rig.next_turn_overrides(rig.ka) == (tier, wire)
    confirmation = rig.runner._send_model_switch_followup.await_args_list[-1].args[1]
    assert confirmation.startswith("⚡ ✓"), confirmation
    status = rig.runner._agent_route_status(rig.ka)
    assert status["speed"]["source"] == "session override (/fast)"
    assert "queued_for_next_turn" not in status
    # Session isolation: B still resolves the config default and sends no tier.
    assert rig.next_turn_overrides(rig.kb) == (None, {})
    assert rig.runner._agent_route_status(rig.kb)["speed"] == {"speed": "normal", "source": "config (agent.service_tier)"}
    # No global change: config.yaml is byte-identical; the tier lives in the session-tier file only.
    assert (rig.home / "config.yaml").read_bytes() == rig.config_bytes
    saved = yaml.safe_load(rig.runner._session_service_tiers_path().read_text(encoding="utf-8"))
    assert saved["session_service_tiers"] == {rig.ka: tier}


@pytest.mark.asyncio
async def test_normal_turns_a_session_tier_back_off(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    rig.runner._set_session_service_tier_override(rig.ka, "priority")
    running = rig.start_turn("turn off fast mode")
    out = await rig.call(action="set", speed="normal")
    assert out["speed"] == {"requested": "normal", "tier": "normal"}, out
    await rig.deliver(running)
    assert rig.next_turn_overrides(rig.ka) == (None, {})


@pytest.mark.asyncio
async def test_model_effort_and_speed_land_in_order_on_the_new_route(tmp_path, monkeypatch):
    """Combined request: /model first so /fast gates on the route it switches to."""
    from hermes_cli.model_switch import ModelSwitchResult

    rig = _Rig(tmp_path, monkeypatch, route=SOL)
    ran = []

    def _preview(key, model):
        return ModelSwitchResult(success=True, new_model=ASTRA[0], target_provider=ASTRA[1], api_mode=ASTRA[2]), None

    async def _model(event):
        ran.append(event.text)
        rig.route = ASTRA  # what the real /model commit does to the session route
        rig.runner._session_model_overrides[rig.ka] = {"model": ASTRA[0], "provider": ASTRA[1]}  # ...and the override
        rig.runner._session_state(rig.ka).conversation.model_pick_count += 1
        return "Switched to gpt-6-astra"

    async def _reasoning(event):
        ran.append(event.text)
        return "Reasoning: high"

    rig.runner._preview_agent_model_switch = _preview
    rig.runner._handle_model_command = _model
    rig.runner._handle_reasoning_command = _reasoning
    running = rig.start_turn("switch to gpt-6-astra, high effort, priority speed")
    out = await rig.call(action="set", model="gpt-6-astra", effort="high", speed="fast")
    assert out["status"] == "queued", out
    await rig.deliver(running)
    assert ran == ["/model gpt-6-astra --session", "/reasoning high"]
    assert rig.next_turn_overrides(rig.ka) == ("priority", {"service_tier": "priority"})


@pytest.mark.asyncio
async def test_get_reports_speed_beside_model_and_effort(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    rig.runner._load_reasoning_config = lambda model="": None
    rig.runner._resident_agent_for = lambda k: SimpleNamespace(
        model=ASTRA[0], provider=ASTRA[1], reasoning_config=None, service_tier="priority",
        request_overrides={"service_tier": "priority", "extra_body": {"x": 1}})
    rig.start_turn("what speed are you on?")
    out = await rig.call(action="get")
    assert out["speed"]["serving_now"] == {"speed": "fast", "request_overrides": {"service_tier": "priority"}}
    assert {"model", "effort", "speed"} <= set(out)


# ---------------------------------------------------------------- negative controls: nothing queued

@pytest.mark.asyncio
async def test_unsupported_tier_is_refused_with_the_fast_text(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch, route=SOL)
    rig.start_turn("priority speed please")
    out = await rig.call(action="set", speed="fast")
    assert out["error"].startswith("⚡ Fast unavailable"), out
    assert rig.nothing_queued()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [("gpt-6.3-astra", "openai-codex", "codex_responses"),
                                   ("claude-opus-4-8", "anthropic", "anthropic_messages")])
async def test_ultrafast_never_falls_back_to_fast(tmp_path, monkeypatch, route):
    """On a route with Priority but no Ultrafast, 'ultra fast' is refused, not downgraded."""
    from hermes_cli.models import resolve_fast_mode_capability

    assert resolve_fast_mode_capability(model=route[0], provider=route[1], api_mode=route[2]).supported
    rig = _Rig(tmp_path, monkeypatch, route=route)
    rig.start_turn("go ultra fast")
    out = await rig.call(action="set", speed="ultrafast")
    assert "Fast unavailable" in out["error"], out
    # ...and the agent cannot satisfy it with plain fast either: the user did not ask for it.
    out = await rig.call(action="set", speed="fast")
    assert "only when the user asks" in out["error"], out
    assert rig.nothing_queued()


@pytest.mark.asyncio
async def test_combined_request_is_refused_whole_when_the_new_route_lacks_the_tier(tmp_path, monkeypatch):
    from hermes_cli.model_switch import ModelSwitchResult

    rig = _Rig(tmp_path, monkeypatch, route=ASTRA)  # current route has fast; the target does not
    rig.runner._preview_agent_model_switch = lambda key, model: (
        ModelSwitchResult(success=True, new_model=SOL[0], target_provider=SOL[1], api_mode=SOL[2]), None)
    rig.start_turn("switch to gpt-5.6-sol on priority, high effort")
    out = await rig.call(action="set", model="gpt-5.6-sol", effort="high", speed="priority")
    assert "Fast unavailable" in out["error"], out
    assert rig.nothing_queued()  # neither the model nor the effort landed alone


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [
    "don't use fast mode",                 # negated
    "what's the weather?",                 # not asked
    "fast or ultra fast, which is better?",  # ambiguous: two tiers
    '[Replying to: "go priority"]\n\nthanks',  # quoted words are not the sender's
])
async def test_speed_needs_the_senders_own_unambiguous_words(tmp_path, monkeypatch, said):
    rig = _Rig(tmp_path, monkeypatch)
    rig.start_turn(said, words=("thanks",) if said.startswith("[Replying") else None)
    out = await rig.call(action="set", speed="fast")
    assert "error" in out and rig.nothing_queued(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("speed", ["cold", "fast --global", "turbo", "flex"])
async def test_tiers_the_tool_does_not_offer_are_refused(tmp_path, monkeypatch, speed):
    rig = _Rig(tmp_path, monkeypatch)
    rig.start_turn(f"use {speed}")
    out = await rig.call(action="set", speed=speed)
    assert "is not offered" in out["error"] and rig.nothing_queued()
    assert (rig.home / "config.yaml").read_bytes() == rig.config_bytes


@pytest.mark.asyncio
async def test_sender_denied_fast_is_denied_through_the_tool(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    seen = []
    rig.runner._check_slash_access = lambda source, cmd: seen.append((source.user_id, cmd)) or (
        "admin only" if cmd == "fast" else None)
    rig.start_turn("priority speed")
    out = await rig.call(action="set", speed="fast")
    assert out["error"] == "admin only" and seen == [("ace", "fast")]
    assert rig.nothing_queued()


def test_refused_for_kanban_workers_and_cron_before_any_speed_check(monkeypatch):
    from gateway.session_context import clear_session_vars, set_session_vars

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())  # as every entry point does at start
    with patch("gateway.run._gateway_runner_ref", return_value=object()):
        assert "kanban workers" in json.loads(registry.dispatch("session_model", {"action": "set", "speed": "fast"}))["error"]
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())  # as every entry point does at start
    tokens = set_session_vars(session_key="k", cron_session="1")
    try:
        with patch("gateway.run._gateway_runner_ref", return_value=object()):
            assert "cron jobs" in json.loads(registry.dispatch("session_model", {"action": "set", "speed": "fast"}))["error"]
    finally:
        clear_session_vars(tokens)


# ---------------------------------------------------------------- consent words

@pytest.mark.parametrize("speed,said,tier", [
    ("priority", "use priority processing", "fast"), ("fast", "go fast", "fast"),
    ("ultra fast", "ultra fast please", "ultrafast"), ("ultrafast", "go ultra-fast", "ultrafast"),
    ("normal", "back to normal speed", "normal"), ("off", "turn off fast mode", "normal"),
    ("normal", "switch fast mode off", "normal"), ("auto", "set speed to auto", "auto"),
])
def test_speed_aliases_and_the_users_words(speed, said, tier):
    assert smt.normalize_speed(speed, said) == (tier, None)


@pytest.mark.parametrize("speed,said", [
    ("fast", "go ultra fast"), ("fast", "turn off fast mode"), ("fast", "disable fast"),
    ("fast", "never fast"), ("ultrafast", "go fast"),
])
def test_one_tier_is_not_consent_to_another(speed, said):
    assert smt.normalize_speed(speed, said)[0] is None


def test_speed_words_are_not_effort_consent():
    """'ultra fast' names the speed tier, not effort ultra; 'fast mode off' is not minimal."""
    assert smt.normalize_effort("ultra", "go ultra fast")[0] is None
    assert smt.normalize_effort("minimal", "turn off fast mode")[0] is None
    assert smt.normalize_effort("minimal", "switch fast mode off")[0] is None
    assert smt.normalize_effort("ultra", "ultra effort please") == ("ultra", None)
    assert smt.normalize_effort("minimal", "reasoning off") == ("minimal", None)


# ---------------------------------------------------------------- Prism round 1 (9299957a22ef)

@pytest.mark.asyncio
async def test_bundle_stops_when_the_model_switch_waits_for_confirmation(tmp_path, monkeypatch):
    """Prism 146a58803a97: /model answered with a cost confirmation (nothing committed), so the
    queued /reasoning and /fast must not change the OLD route."""
    from hermes_cli.model_switch import ModelSwitchResult

    rig = _Rig(tmp_path, monkeypatch, route=ASTRA)
    rig.runner._set_session_service_tier_override(rig.ka, "priority")
    ran = []

    async def _model(event):
        ran.append(event.text)
        return "⚠️ Expensive model. Reply /approve to switch or /cancel"  # no commit

    async def _other(event):
        ran.append(event.text)
        return "ok"

    rig.runner._preview_agent_model_switch = lambda key, model: (
        ModelSwitchResult(success=True, new_model=ASTRA[0], target_provider=ASTRA[1], api_mode=ASTRA[2]), None)
    rig.runner._handle_model_command = _model
    rig.runner._handle_reasoning_command = _other
    running = rig.start_turn("switch to gpt-6-astra at normal speed, high effort")
    out = await rig.call(action="set", model="gpt-6-astra", effort="high", speed="normal")
    assert out["status"] == "queued", out
    await rig.deliver(running)
    assert ran == ["/model gpt-6-astra --session"]
    assert rig.next_turn_overrides(rig.ka)[0] == "priority"  # the old tier is untouched
    sent = [c.args[1] for c in rig.runner._send_model_switch_followup.await_args_list]
    assert any("Not applied: /reasoning, /fast" in m for m in sent), sent


@pytest.mark.asyncio
async def test_get_reports_the_tier_an_open_auto_window_sends(tmp_path, monkeypatch):
    """Prism 4ff6975a141b: Auto adds the tier per request; the readback shows what goes out."""
    import time

    rig = _Rig(tmp_path, monkeypatch)
    rig.runner._load_reasoning_config = lambda model="": None
    rig.runner._resident_agent_for = lambda k: SimpleNamespace(
        model=ASTRA[0], provider=ASTRA[1], api_mode=ASTRA[2], base_url=_RUNTIME["base_url"],
        reasoning_config=None, service_tier="auto", _fast_until=time.monotonic() + 60, request_overrides={})
    rig.start_turn("what speed are you on?")
    out = await rig.call(action="get")
    assert out["speed"]["serving_now"]["request_overrides"] == {"service_tier": "priority"}, out


@pytest.mark.asyncio
async def test_attached_file_text_is_not_the_senders_consent(tmp_path, monkeypatch):
    """Prism 4d8b7c0420b7: a tier named only in an expanded @file is not the sender's words."""
    rig = _Rig(tmp_path, monkeypatch)
    rig.start_turn("Summarize @file:notes.txt\n\n--- Attached Context ---\n\n📄 @file:notes.txt\npriority speed",
                   words=("Summarize @file:notes.txt",))
    out = await rig.call(action="set", speed="fast")
    assert "only when the user asks" in out["error"] and rig.nothing_queued(), out


@pytest.mark.parametrize("speed,said", [
    ("fast", "use ultra  fast"), ("fast", "go ultra\nfast"),       # 51bc25fccd58: any whitespace
    ("normal", "turn off reasoning"), ("normal", "switch off the lights"),  # f150919d2de9
    ("fast", "Fast mode is not wanted in this session."),           # 7b762eacb884
    ("fast", "fast isn't needed"), ("fast", "priority would never be wanted"),
])
def test_prism_round1_consent_refusals(speed, said):
    assert smt.normalize_speed(speed, said)[0] is None


@pytest.mark.parametrize("speed,said,tier", [
    ("ultrafast", "use ultra  fast", "ultrafast"), ("normal", "turn off fast", "normal"),
    ("fast", "go fast, not ultra fast", "fast"),
])
def test_prism_round1_consent_still_accepts(speed, said, tier):
    assert smt.normalize_speed(speed, said) == (tier, None)


def test_ultra_fast_with_any_whitespace_is_not_effort_ultra():
    assert smt.normalize_effort("ultra", "go ultra  fast")[0] is None


@pytest.mark.parametrize("speed,said", [
    ("fast", "Use fast or auto depending on whether or not the provider charges extra."),  # 4fbcdf825f6e
    ("ultrafast", "turn off ultra fast"), ("ultrafast", "switch off ultra-fast mode"),     # 116ed177c2ff
    ("ultrafast", "disable ultra fast"), ("ultrafast", "turn ultra fast off"),
])
def test_prism_round2_consent_refusals(speed, said):
    assert smt.normalize_speed(speed, said)[0] is None


@pytest.mark.parametrize("speed,said,tier", [
    ("fast", "Use fast and do not change the model.", "fast"),                              # 7c7b4625f5f7
    ("fast", "priority speed, don't touch reasoning", "fast"),
    ("normal", "turn off ultra fast", "normal"),                                            # 116ed177c2ff
])
def test_prism_round2_consent_still_accepts(speed, said, tier):
    assert smt.normalize_speed(speed, said) == (tier, None)


@pytest.mark.asyncio
async def test_discord_history_backfill_is_not_the_senders_consent(tmp_path, monkeypatch):
    """Prism f2e6aaaa8ce9: a tier named only in backfilled channel history is someone else's words."""
    rig = _Rig(tmp_path, monkeypatch)
    rig.start_turn("[Recent channel messages]\n[bob] priority speed please\n\n[New message]\n"
                   "[ace] summarize the discussion", words=("summarize the discussion",))
    out = await rig.call(action="set", speed="fast")
    assert "only when the user asks" in out["error"] and rig.nothing_queued(), out


@pytest.mark.asyncio
async def test_discord_backfill_keeps_the_senders_own_request(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, monkeypatch)
    rig.start_turn("[Recent channel messages]\n[bob] keep it normal\n\n[New message]\n[ace] priority speed",
                   words=("priority speed",))
    out = await rig.call(action="set", speed="fast")
    assert out.get("speed", {}).get("tier") == "fast", out
