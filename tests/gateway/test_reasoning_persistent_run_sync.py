"""`/reasoning persistent` through the production gateway turn entry point, ``TurnRunner.run_sync`` (t_470c9456).

The slash commands go through the real ``GatewayRunner._handle_message``; each turn runs ``TurnRunner.run_sync``,
which resolves the session's route, builds the real ``AIAgent`` and registers the session's gateway approval
notifier itself. The agent drives the real ``CodexAppServerClient`` against the scripted app-server subprocess
of ``test_codex_app_server_persistent`` (controlled transport: no codex, no network, no inference).
Nothing injects an approval callback. A codex exec request in a persistent turn is declined outright, even with
an approval bypass active: no prompt reaches the chat and codex gets ``decline`` (operator ruling run 111047,
Prism 3de9b834e40a).
"""

from __future__ import annotations

import asyncio
import json
from contextvars import copy_context
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from agent import persistent_reasoning as pr
from agent.primary_auth_fallback import take_pending_fallback
from tests.agent.transports.test_codex_app_server_persistent import _wire, fake_codex  # noqa: F401 - fixture

CODEX_URL = "https://chatgpt.com/backend-api/codex"


def _owner_for(runner):
    """The turn owner ``run_sync`` talks to: the real runner's route, reasoning and turn-config resolution;
    the rest of the gateway surface (caches, hooks, prompt pieces) stubbed as in test_pre_agent_fallback_notice."""
    owner = MagicMock()
    owner.config = SimpleNamespace(streaming=None)
    owner._provider_routing = {}
    owner._agent_cache_lock = None
    owner._agent_cache = {}
    owner._session_db = owner._prefill_messages = None
    owner._pending_model_notes = owner._pending_skills_reload_notes = {}
    owner.session_store._entries = {}
    owner._get_system_prompt_for_channel.return_value = None
    owner._resolve_session_service_tier.return_value = None
    owner._agent_config_signature.return_value = ("sig",)
    owner._extract_cache_busting_config.return_value = {}
    owner._refresh_fallback_model.return_value = None
    owner._idle_compact_after_for_source.return_value = 0
    owner._consume_pending_native_image_paths.return_value = []
    owner._consume_pending_turn_sidecar_notes.return_value = []
    for lane in ("_is_telegram_topic_lane", "_is_discord_auto_thread_lane", "_is_relay_discord_channel_lane"):
        getattr(owner, lane).return_value = False
    owner._resolve_session_agent_runtime = runner._resolve_session_agent_runtime
    owner._resolve_session_reasoning_config = runner._resolve_session_reasoning_config
    owner._resolve_turn_agent_config = runner._resolve_turn_agent_config
    owner._resolve_session_key_or_none = runner._resolve_session_key_or_none
    owner._peek_session_state = runner._peek_session_state
    return owner


def _ctx(runner, src, key, message, loop, user_config):
    import run_agent
    from gateway.turn_context import TurnContext

    adapter = runner.adapters[src.platform]
    return TurnContext(
        source=src, message=message, history=[], session_id=f"sid-{key[-6:]}", session_key=key, user_config=user_config,
        AIAgent=run_agent.AIAgent, resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
        _hooks_ref=SimpleNamespace(loaded_hooks=False), _status_adapter_pinned=adapter, _status_chat_id=src.chat_id,
        _loop_for_step=loop,
    )


async def _until(predicate, *, timeout: float = 30.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


@pytest.mark.asyncio
async def test_run_sync_drives_persistent_approval_stop_preflight_stop_and_back_to_medium(fake_codex, monkeypatch,
                                                                                         tmp_path):
    import gateway.run as gateway_run
    from gateway.run_turn_runner import TurnRunner
    from tests.gateway.test_slash_access_dispatch import _make_event, _make_runner, _make_source
    from approval import gate as approval

    home = tmp_path / "hermes"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text("model:\n  provider: openai-codex\n  default: gpt-6.3-astra\nagent:\n  reasoning_effort: medium\n",
                   encoding="utf-8")
    before = cfg.read_bytes()
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_current_max_iterations", lambda: 30)
    codex_route = dict(provider="openai-codex", api_mode="codex_responses", base_url=CODEX_URL, api_key="stub")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(codex_route))  # credentials only
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.setenv("FAKE_TOOL", "approval")
    hang = tmp_path / "hang-next-turn"
    monkeypatch.setenv("FAKE_HANG_FILE", str(hang))
    slow_preflight = tmp_path / "slow-preflight"
    monkeypatch.setenv("FAKE_PREFLIGHT_SLEEP_FILE", str(slow_preflight))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_YOLO_MODE", "1")  # an approval bypass grants nothing in a persistent turn
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda c: fake_codex.bin)
    # Prism 815807135cc9: the executor worker outlives an asyncio timeout, so its turn gets its own short
    # deadline instead of the production 24 h + 15 min.
    monkeypatch.setattr(pr, "PERSISTENT_REQUEST_TIMEOUT_S", 60)

    runner = _make_runner()
    runner.session_store.get_model_override.return_value = None
    src_a, src_b = _make_source(chat_id="a"), _make_source(chat_id="b", user_id="user2")
    key_a, key_b = runner._session_key_for_source(src_a), runner._session_key_for_source(src_b)
    adapter = runner.adapters[src_a.platform]
    loop = asyncio.get_running_loop()
    owner = _owner_for(runner)

    reply = await runner._handle_message(_make_event("/reasoning persistent", src_a))
    assert "persistent" in reply and "Codex App Server" in reply, reply

    contexts: list = []

    def start(message: str):
        """As ``_hmwa_prepare_turn`` + ``_run_in_executor_with_context``: bind the session's contextvars on the
        loop task, then run ``run_sync`` in the pool with that context copied. The context is tracked as soon as
        the turn is submitted, so cleanup reaches its agent whatever the test reached."""
        ctx = _ctx(runner, src_a, key_a, message, loop, yaml.safe_load(before))
        contexts.append(ctx)
        tokens = runner._set_session_vars_for_source(source=src_a, session_key=key_a, session_id=ctx.session_id,
                                                     message_id=None)
        try:
            return ctx, loop.run_in_executor(None, copy_context().run, TurnRunner(owner, ctx).run_sync)
        finally:
            runner._clear_session_env(tokens)

    try:
        # 1. persistent turn with a codex exec request: declined with no prompt and no bypass grant.
        adapter.send.reset_mock()
        ctx1, turn1 = start("go")
        sent = lambda: " ".join(str(c) for c in adapter.send.call_args_list)  # noqa: E731
        first = await asyncio.wait_for(turn1, timeout=30)
        assert first["final_response"] == "effort=persistent decision=decline", first
        assert "echo hi" not in sent() and not approval.has_blocking_approval(key_a)
        assert ctx1.agent_holder[0].api_mode == "codex_app_server"

        # 2. persistent turn stopped by /stop while it runs.
        hang.write_text("1")
        ctx2, turn2 = start("long one")
        await _until(lambda: getattr(getattr(ctx2.agent_holder[0], "_codex_session", None), "_active_turn_id", None))
        runner._running_agents[key_a] = ctx2.agent_holder[0]
        await runner._handle_message(_make_event("/stop", src_a))
        second = await asyncio.wait_for(turn2, timeout=30)
        runner._running_agents.pop(key_a, None)
        hang.unlink()

        # 3. /stop while the preflight RPCs block: zero turn/start.
        starts_before = sum(1 for m in _wire(fake_codex.log) if m.get("method") == "turn/start")
        slow_preflight.write_text("1")
        reads_before = fake_codex.log.read_text().count('"account/read"')
        ctx3, turn3 = start("third")
        await _until(lambda: fake_codex.log.read_text().count('"account/read"') > reads_before)
        runner._running_agents[key_a] = ctx3.agent_holder[0]
        await runner._handle_message(_make_event("/stop", src_a))
        await asyncio.wait_for(turn3, timeout=30)
        runner._running_agents.pop(key_a, None)
        slow_preflight.unlink()
        starts_after = sum(1 for m in _wire(fake_codex.log) if m.get("method") == "turn/start")

        # 4. back to medium: the next turn leaves the App Server; control session B never moved.
        await runner._handle_message(_make_event("/reasoning medium", src_a))
        model, rk = runner._resolve_session_agent_runtime(source=src_a, session_key=key_a)
        rc = runner._resolve_session_reasoning_config(source=src_a, session_key=key_a, model=model)
        back = runner._resolve_turn_agent_config("x", model, rk, reasoning_config=rc)
        model_b, rk_b = runner._resolve_session_agent_runtime(source=src_b, session_key=key_b)
        rc_b = runner._resolve_session_reasoning_config(source=src_b, session_key=key_b, model=model_b)
        route_b = runner._resolve_turn_agent_config("x", model_b, rk_b, reasoning_config=rc_b)
    finally:
        if approval.has_blocking_approval(key_a):  # never leave a turn thread parked on a failed assertion
            approval.resolve_gateway_approval(key_a, "deny")
        for ctx in contexts:
            agent = (ctx.agent_holder or [None])[0]
            if getattr(agent, "_codex_session", None) is not None:
                agent._codex_session.close()

    print("run_sync E2E:", json.dumps({"first": first["final_response"],
                                       "second": {k: second.get(k) for k in ("interrupted", "completed")},
                                       "starts_before_preflight_stop": starts_before,
                                       "starts_after_preflight_stop": starts_after}))
    assert second.get("interrupted") is True and not second.get("completed"), second
    wire = _wire(fake_codex.log)
    # Each run_sync builds its own agent (no cache here), so turn 2 runs on a fresh app-server (turn ids restart):
    # the one turn/interrupt follows the second turn/start, and is the /stop's.
    order = [m.get("method") for m in wire if m.get("method") in ("turn/start", "turn/interrupt")]
    assert order == ["turn/start", "turn/start", "turn/interrupt"], order
    assert starts_after == starts_before == 2  # the preflight /stop sent no turn/start
    starts = [m["params"] for m in wire if m.get("method") == "turn/start"]
    assert [s["effort"] for s in starts] == ["persistent", "persistent"]
    approvals = [m for m in wire if m.get("id") == 901 and "result" in m]
    assert approvals and approvals[0]["result"]["decision"] == "decline"
    assert rc == {"enabled": True, "effort": "medium"} and back["runtime"]["api_mode"] == "codex_responses"
    assert route_b["runtime"]["api_mode"] == "codex_responses" and not pr.is_persistent_config(rc_b)
    assert key_b not in runner._session_reasoning_overrides
    assert cfg.read_bytes() == before


class _AgentBuilt(Exception):
    """Raised by the recording AIAgent stand-in: the turn got past route resolution."""


@pytest.mark.asyncio
async def test_run_sync_refuses_a_persistent_turn_whose_primary_falls_back(fake_codex, monkeypatch, tmp_path):
    """Review of ee2a68e1: primary-only routing holds on every persistent turn, not only at selection. The session
    opts in on a healthy openai-codex primary; the primary then fails and the chain resolves an ELIGIBLE fallback
    (openai-codex / gpt-6.3-astra, the ``_fallback_notice`` route ``_resolve_runtime_agent_kwargs`` hands back).
    ``run_sync`` refuses before submission: no agent, no app-server, no title call, no fallback notice, and neither
    the session's reasoning nor its route moves. Control: a non-persistent session still takes the fallback."""
    import gateway.run as gateway_run
    from agent import title_generator as tg
    from gateway.run_turn_runner import TurnRunner
    from tests.gateway.test_slash_access_dispatch import _make_event, _make_runner, _make_source

    home = tmp_path / "hermes"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text("model:\n  provider: openai-codex\n  default: gpt-6.3-astra\nagent:\n  reasoning_effort: medium\n",
                   encoding="utf-8")
    before = cfg.read_bytes()
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_current_max_iterations", lambda: 30)
    codex_route = dict(provider="openai-codex", api_mode="codex_responses", base_url=CODEX_URL, api_key="stub")
    route = {"kwargs": dict(codex_route)}
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(route["kwargs"]))
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda c: fake_codex.bin)
    titles: list = []
    monkeypatch.setattr(tg, "auto_title_session", lambda *a, **k: titles.append(a))
    monkeypatch.setattr(tg, "call_llm", lambda *a, **k: titles.append(a), raising=False)

    runner = _make_runner()
    runner.session_store.get_model_override.return_value = None
    src_a, src_b = _make_source(chat_id="a"), _make_source(chat_id="b", user_id="user2")
    key_a, key_b = runner._session_key_for_source(src_a), runner._session_key_for_source(src_b)
    loop = asyncio.get_running_loop()
    owner = _owner_for(runner)

    reply = await runner._handle_message(_make_event("/reasoning persistent", src_a))
    assert "persistent" in reply and "Codex App Server" in reply, reply  # opt-in on the healthy primary

    # The primary now fails; the configured chain hands back an eligible openai-codex/gpt-6.3-astra fallback.
    route["kwargs"] = dict(codex_route, model="gpt-6.3-astra", _fallback_notice="primary down; using fallback")
    built: list = []

    def recording_agent(*a, **kw):
        built.append(kw)
        raise _AgentBuilt(kw.get("model"))

    def run(src, key):
        ctx = _ctx(runner, src, key, "go", loop, yaml.safe_load(before))
        ctx.AIAgent = recording_agent
        tokens = runner._set_session_vars_for_source(source=src, session_key=key, session_id=ctx.session_id,
                                                     message_id=None)
        try:
            return loop.run_in_executor(None, copy_context().run, TurnRunner(owner, ctx).run_sync)
        finally:
            runner._clear_session_env(tokens)

    state_a = runner._peek_session_state(key_a)
    last_model_before = state_a.conversation.last_resolved_model if state_a else None
    result = await asyncio.wait_for(run(src_a, key_a), timeout=30)

    assert result["api_calls"] == 0 and result["messages"] == [], result
    assert "primary route is unavailable" in result["final_response"], result
    assert built == []  # no AIAgent: nothing was submitted on any route
    assert not fake_codex.log.exists() or not _wire(fake_codex.log)  # no app-server was started
    assert titles == []
    assert take_pending_fallback() == (None, None)
    assert runner._session_reasoning_overrides[key_a] == pr.persistent_config()  # opt-in kept, not degraded
    assert key_a not in runner._session_model_overrides
    state_a = runner._peek_session_state(key_a)
    assert (state_a.conversation.last_resolved_model if state_a else None) == last_model_before
    assert cfg.read_bytes() == before

    # Control: an ordinary session on the same failing primary still runs on the fallback, with its notice.
    with pytest.raises(_AgentBuilt):
        await asyncio.wait_for(run(src_b, key_b), timeout=30)
    assert len(built) == 1 and built[0]["model"] == "gpt-6.3-astra" and built[0]["api_mode"] == "codex_responses"


@pytest.mark.asyncio
async def test_run_sync_route_resolution_failure_logs_and_replies_only_the_category(fake_codex, monkeypatch, tmp_path,
                                                                                    caplog):
    """Operator HOLD 1adca6ff9d: when route resolution raises in ``run_sync``, neither the DEBUG/WARNING log nor
    the reply carries the exception text (synthetic credential sentinel), and no traceback is logged."""
    import logging

    import gateway.run as gateway_run
    from gateway.run_turn_runner import TurnRunner
    from tests.agent.transports.test_codex_app_server_persistent import SENTINEL_URL, assert_no_sentinel
    from tests.gateway.test_slash_access_dispatch import _make_event, _make_runner, _make_source

    home = tmp_path / "hermes"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text("model:\n  provider: openai-codex\n  default: gpt-6.3-astra\nagent:\n  reasoning_effort: medium\n",
                   encoding="utf-8")
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_current_max_iterations", lambda: 30)
    route = {"fail": False}

    def resolve():
        if route["fail"]:
            raise RuntimeError(f"credential refresh failed at {SENTINEL_URL}")
        return dict(provider="openai-codex", api_mode="codex_responses", base_url=CODEX_URL, api_key="stub")

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", resolve)
    monkeypatch.setenv("FAKE_LOG", str(fake_codex.log))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda c: fake_codex.bin)

    runner = _make_runner()
    runner.session_store.get_model_override.return_value = None
    src = _make_source(chat_id="a")
    key = runner._session_key_for_source(src)
    loop = asyncio.get_running_loop()
    owner = _owner_for(runner)
    reply = await runner._handle_message(_make_event("/reasoning persistent", src))
    assert "persistent" in reply, reply

    route["fail"] = True
    ctx = _ctx(runner, src, key, "go", loop, yaml.safe_load(cfg.read_bytes()))
    tokens = runner._set_session_vars_for_source(source=src, session_key=key, session_id=ctx.session_id,
                                                 message_id=None)
    try:
        with caplog.at_level(logging.DEBUG):
            result = await asyncio.wait_for(
                loop.run_in_executor(None, copy_context().run, TurnRunner(owner, ctx).run_sync), timeout=30)
    finally:
        runner._clear_session_env(tokens)
    assert result["api_calls"] == 0 and result["messages"] == [], result
    assert_no_sentinel(result["final_response"])
    assert "credential refresh failed" not in caplog.text and "RuntimeError" in caplog.text
    assert_no_sentinel(caplog.text)
    assert all(r.exc_info is None for r in caplog.records)
    assert not fake_codex.log.exists() or not _wire(fake_codex.log)
