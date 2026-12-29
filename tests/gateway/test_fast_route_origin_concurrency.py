"""Two sessions on ONE shared runner never trade route origin or session tier (t_73729dda, HOLD 8b7f94ec).

Session ``fb`` resolves on a pre-agent fallback rung (its primary's credentials fail; the rung is
``cpa``/``sol`` with ``service_tier: normal``) while its own session tier is Ultrafast. Session ``ok``
resolves its healthy primary (also ``cpa``/``sol``, so the rung is the same identity) with Ultrafast.
Each turn runs the real ``TurnRunner.run_sync`` on its own thread. A barrier holds both turns after
route resolution and after session-tier resolution, so the second session's resolution always lands
between the first session's resolution and its consumption, in both orders. The request each turn
sends is read from a real OpenAI client over ``httpx.MockTransport`` (no network, no live spend).

The same-identity fallback is also refused by ``/fast`` before anything is saved.
"""

from __future__ import annotations

import threading
import types

import pytest

import gateway.run as gateway_run
from tests.gateway import test_pre_agent_rung_tier as rung
from tests.gateway.test_fast_command import _make_event
from tests.gateway.test_fast_session_cpa_endpoint import _session
from unittest.mock import patch

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

PRIMARY = {"provider": "cpa", "default": "sol"}
HEALTHY = dict(rung.RUNG_RUNTIME)
TIERS = {"fb": "ultrafast", "ok": "ultrafast", "plain": None}
# session -> tier expected on its serialized request
EXPECTED = {"fb": None, "ok": "ultrafast", "plain": None}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(rung.model_registry, "slot_view", lambda: {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"})
    real = rung.providers.get_provider_profile
    monkeypatch.setattr(rung.providers, "get_provider_profile", lambda n: rung._CPA if n == "cpa" else real(n))


def _shared_runner(order):
    """The real resolver and route builder bound on one runner; both turns pause at a barrier after
    resolving their route and again before building it (after both stored their session tier on the
    runner), entering in *order*."""
    runner = rung._gateway_runner(None)
    runner._resolve_session_key_or_none.side_effect = lambda _src, key: key
    gate = threading.Barrier(2, timeout=20)
    at_build = {who: threading.Event() for who in order}
    turn_of = {who: threading.Event() for who in order}
    turn_of[order[0]].set()

    def _after(who):
        nxt = order.index(who) + 1
        if nxt < len(order):
            turn_of[order[nxt]].set()

    real_resolve = runner._resolve_session_agent_runtime

    def resolve(**kw):
        who = kw["session_key"]
        assert turn_of[who].wait(20)
        try:
            return real_resolve(**kw)
        finally:
            _after(who)
            gate.wait()  # the other session resolves before this one consumes its result
            if who == order[1]:
                assert at_build[order[0]].wait(20)  # the first session consumes first


    def session_tier(*, source=None, session_key=None):
        if session_key == order[1]:
            # The production caller stores this value on the shared runner after it returns: the
            # second session's store lands after the first session's, before either builds its route.
            assert at_build[order[0]].wait(20)
        return TIERS[session_key]

    real_build = runner._resolve_turn_agent_config

    def build_route(*a, **kw):
        at_build[threading.current_thread().name].set()
        gate.wait()  # both sessions have stored their tier on the runner
        return real_build(*a, **kw)

    runner._resolve_session_agent_runtime = resolve
    runner._resolve_session_service_tier = session_tier
    runner._resolve_turn_agent_config = build_route
    return runner


def _per_session_runtime():
    calls = {}

    def resolve_runtime_provider(**_kw):
        who = threading.current_thread().name
        calls[who] = calls.get(who, 0) + 1
        if who == "fb" and calls[who] == 1:
            raise rung.AuthError("expired")  # fb's primary fails; its rung (same cpa/sol) resolves
        return dict(HEALTHY)
    return resolve_runtime_provider


def _turn(runner, who, seen, errors):
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import Platform, SessionSource
    from gateway.turn_context import TurnContext

    def build(**kwargs):
        agent = rung._build_agent(**kwargs)  # the test thread holds rung._agent_stubs() around both turns

        def run_conversation(_message, **_kw):
            rung.fast_mode.begin_turn(agent, [])
            seen[who] = rung._wire_body(agent)
            seen[who]["agent"] = agent
            return {"final_response": "ok", "messages": []}

        agent.run_conversation = run_conversation
        return agent

    ctx = TurnContext(
        source=SessionSource(platform=Platform.LOCAL, chat_id=who, user_id="u"),
        message="hi", history=[], session_id=f"sid-{who}", session_key=who, user_config={},
        AIAgent=build, resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
        _hooks_ref=types.SimpleNamespace(loaded_hooks=False),
    )
    try:
        assert TurnRunner(runner, ctx).run_sync()["final_response"] == "ok"
    except BaseException as exc:  # surfaced by the test thread
        errors.append((who, exc))


@pytest.mark.parametrize("partner", ["fb", "plain"])
@pytest.mark.parametrize("first", ["partner", "ok"])
def test_two_sessions_on_one_runner_keep_their_own_origin_and_tier(partner, first):
    order = [partner, "ok"] if first == "partner" else ["ok", partner]
    runner = _shared_runner(order)
    seen, errors = {}, []
    with rung._agent_stubs(), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=_per_session_runtime()), \
         patch("hermes_cli.runtime_provider._get_model_config", return_value=dict(PRIMARY)), \
         patch("gateway.run._load_gateway_config", return_value={"fallback_providers": rung._chain("normal")}), \
         patch("gateway.run._resolve_gateway_model", return_value="sol"), \
         patch("gateway.run._get_channel_override", return_value=None):
        threads = [threading.Thread(target=_turn, args=(runner, who, seen, errors), name=who) for who in order]
        for th in threads:
            th.start()
        for th in threads:
            th.join()  # no deadline: a late turn must not build with the stubs gone; the file timeout bounds a hang
    assert not errors, errors
    for who in order:
        wire = seen[who]
        assert wire["url"].startswith(rung.CPA_URL)
        assert (wire["agent"].provider, wire["agent"].model) == ("cpa", "gpt-6.2-sol")
        if EXPECTED[who] is None:
            assert "service_tier" not in wire["body"], (who, wire["body"])
        else:
            assert wire["body"]["service_tier"] == EXPECTED[who], (who, wire["body"])


@pytest.mark.asyncio
async def test_fast_refuses_a_same_identity_fallback_before_saving(monkeypatch, tmp_path):
    """The session route resolves on a fallback rung whose provider, model and endpoint equal the
    primary's: ``/fast`` must not save or claim success (session and ``--global``)."""
    from unittest.mock import MagicMock
    from hermes_cli import models

    cfg = {"model": dict(PRIMARY)}
    monkeypatch.setattr(models, "_get_model_config_dict", lambda: dict(PRIMARY))
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: cfg)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr("gateway.slash_commands_model.t", MagicMock(side_effect=lambda k, **_kw: k))
    runner, event, key = _session(None)
    saved = []
    runner._save_gateway_config_key = lambda k, v: saved.append((k, v)) or True
    runner._persist_session_service_tier = lambda *a, **_kw: saved.append(a) or True
    same_identity_rung = {**rung.RUNG_RUNTIME, "api_key": "k", "model": "sol",
                          "_fallback_notice": "primary cpa/sol failed; using cpa/sol"}
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(same_identity_rung))
    for text in ("/fast ultrafast", "/fast fast", "/fast ultrafast --global"):
        assert await runner._handle_fast_command(_make_event(text)) == "gateway.fast.route_unavailable", text
    assert saved == []
    assert runner._resolve_session_service_tier(source=event.source, session_key=key) is None

    # Control: the same route resolved WITHOUT a fallback is accepted.
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs",
                        lambda: {k: v for k, v in same_identity_rung.items() if k not in ("model", "_fallback_notice")})
    assert await runner._handle_fast_command(_make_event("/fast ultrafast")) == "gateway.fast.route_saved"
