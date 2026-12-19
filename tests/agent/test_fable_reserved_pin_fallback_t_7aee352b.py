"""t_7aee352b R1 (Ace 2026-12-19): a non-Fable request pinned to a seat inside its Fable reservation
"works like normal, as if the subscription seat was in the pool": the caller moves on to the next
entry of its own fallback chain at once. A Fable or Mythos request on the same pin is served.

The refusal below is byte-for-byte what claude-pool emits for it (claude_pool_relay
PIN_FABLE_RESERVED, error-class-v2 negotiated): 503, ``pinned sub unavailable: fable_reserved``,
``x-pool-pin-refused: fable_reserved``, Retry-After at the seat's weekly reset (81.1 h on seat 0's
2026-12-17 20:51Z replay), class ``pool_pressure`` decided at the relay hop.
"""
from __future__ import annotations

import pytest

from agent.fork_ext import relay_headers as rh
from hermes_cli import kanban_worker_route as kwr
from tests.agent.test_relay_error_class import RelayError
from tests.agent.test_relay_quota_retry_handoff import make_agent, run

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

RELAY = "http://127.0.0.1:18810/anthropic"     # claude-apx-0 dials the apr relay with the pin header
PIN = "claude-apx-0"


def fable_reserved_v2():
    return RelayError(503, {"error": "pinned sub unavailable: fable_reserved; a pinned request is never re-routed"},
                      {"retry-after": "292122", "x-pool-pin-refused": "fable_reserved",
                       "x-relay-error-class": "pool_pressure", "x-relay-error-hop": "relay",
                       "x-relay-seat": "local", "x-relay-seats-tried": "0", "x-relay-eligible": "1"})


def fable_reserved_v1():
    """A caller that did not negotiate error-class-v2 gets the body and the refusal header only."""
    return RelayError(503, {"error": "pinned sub unavailable: fable_reserved; a pinned request is never re-routed"},
                      {"x-pool-pin-refused": "fable_reserved"})


def drained():
    return RelayError(503, {"error": "pinned sub unavailable: drain; a pinned request is never re-routed"},
                      {"x-pool-pin-refused": "drain"})


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    urls = {"claude-apr": RELAY, PIN: RELAY}
    monkeypatch.setattr(rh, "_provider_base_url", lambda name: urls.get(name))
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _agent(model="claude-opus-5-5"):
    agent = make_agent([], provider=PIN)
    agent.model = model
    agent._primary_runtime["model"] = model
    agent.base_url = agent._anthropic_base_url = RELAY
    return agent


@pytest.mark.parametrize("error", [fable_reserved_v2, fable_reserved_v1], ids=["v2", "v1"])
def test_non_fable_pin_on_reserved_seat_lands_on_next_fallback_entry(error):
    agent = _agent()
    sleeps = []
    result, activate, _call, attempts = run(agent, error(), sleeps)
    assert sum(sleeps) == 0, sleeps                        # within seconds: no wait for the reset
    assert result["completed"] is True
    assert activate.called
    assert [p for p, _ in attempts] == [PIN, "claude-dtlr"]


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-mythos-5-2"])
def test_fable_class_request_on_the_same_pin_is_served(model):
    """The relay serves Fable and Mythos on the reserved seat (claude-pool side); the harness then
    stays on the pin."""
    agent = _agent(model)
    attempts = []

    def served(*_a, **_k):
        attempts.append(agent.provider)
        from tests.agent.test_relay_quota_retry_handoff import _response
        return _response("served", agent.model)

    from unittest.mock import patch
    agent._disable_streaming = True
    with (patch("agent.chat_completion_helpers.should_use_direct_api_call", return_value=True),
          patch.object(agent, "_interruptible_api_call", side_effect=served),
          patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"),
          patch.object(agent, "_cleanup_task_resources"),
          patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
          patch("agent.model_metadata.get_model_context_length", return_value=200000)):
        result = agent.run_conversation("hello")
    assert result["completed"] is True
    assert attempts == [PIN]


# ---- a CARD-pinned kanban worker (--pin-sub claude-apx-0) follows the same rule ----------------

@pytest.fixture
def card_pinned(monkeypatch):
    monkeypatch.setattr(kwr, "card_pinned_route", lambda: ("claude-opus-5-5", PIN))


@pytest.mark.usefixtures("card_pinned")
def test_card_pinned_worker_moves_on_from_a_fable_reservation():
    agent = _agent()
    sleeps = []
    result, _activate, _call, attempts = run(agent, fable_reserved_v2(), sleeps)
    assert sum(sleeps) == 0, sleeps
    assert result["completed"] is True
    assert [p for p, _ in attempts] == [PIN, "claude-dtlr"]
    assert getattr(agent, "_kanban_pin_refused_failover", None) is None


@pytest.mark.usefixtures("card_pinned")
def test_card_pinned_worker_still_holds_its_pin_for_other_refusals():
    """Only the reservation moves a card-pinned worker; a drained seat keeps t_ed0289e3's rule."""
    agent = _agent()
    _result, _activate, _call, attempts = run(agent, drained(), [])
    assert "claude-dtlr" not in [p for p, _ in attempts]
    assert isinstance(agent._kanban_pin_refused_failover, dict)


@pytest.mark.usefixtures("card_pinned")
@pytest.mark.parametrize("authorized,refused", [(False, True), (True, False)])
def test_card_pinned_reservation_move_keeps_the_flagship_gate(monkeypatch, authorized, refused):
    """Prism 01fb733b86d9: the R1 move onto a flagship rung needs the card's ``flagship override:``
    comment, the same gate the dispatcher applies to a fallback rung."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import model_policy

    monkeypatch.setattr(model_policy, "is_firepower_model", lambda m, c=None: m == "gpt-6.2-astra")
    monkeypatch.setattr(kb, "_card_flagship_authorized", lambda conn, tid: authorized)
    monkeypatch.setattr(kb, "connect", lambda *a, **k: type("C", (), {"close": lambda s: None})())
    agent = _agent()
    agent._pending_fallback_error = {"body": fable_reserved_v2().body}
    assert kwr.refuse_runtime_failover(agent, "openai-codex", "gpt-6.2-astra") is refused
    assert kwr.refuse_runtime_failover(agent, "claude-dtlr", "claude-opus-5-5") is False


def test_unauthorized_flagship_rung_is_refused_even_when_an_alias_moved_the_model(monkeypatch):
    """Prism f22d09a8acd9: the stored pin is claude-opus-5-5 but the assignee alias serves
    claude-opus-4-8, so the ordinary pin rules drop the model constraint. A same-provider Fable rung
    with no ``flagship override:`` comment must still be refused after ``fable_reserved``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import model_policy

    monkeypatch.setattr(kwr, "card_pinned_route", lambda: ("claude-opus-5-5", "claude-bpx-24"))
    monkeypatch.setattr(model_policy, "is_firepower_model", lambda m, c=None: "fable" in str(m))
    monkeypatch.setattr(kb, "_card_flagship_authorized", lambda conn, tid: False)
    monkeypatch.setattr(kb, "connect", lambda *a, **k: type("C", (), {"close": lambda s: None})())
    agent = _agent("claude-opus-4-8")
    agent.provider = "claude-bpx-24"
    agent._primary_runtime["provider"] = "claude-bpx-24"
    agent._pending_fallback_error = {"body": fable_reserved_v2().body}
    assert kwr.refuse_runtime_failover(agent, "claude-bpx-24", "claude-fable-5-2") is True
    assert isinstance(agent._kanban_pin_refused_failover, dict)


def test_reservation_move_reads_the_dispatchers_ban_list(monkeypatch):
    """Prism b97e65832d64: the worker's profile config does not ban ``sol``, the host root config
    (the dispatcher's) does. With no override comment the R1 move onto a sol rung is refused."""
    from hermes_cli import config as cfg
    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kwr, "card_pinned_route", lambda: ("claude-opus-5-5", PIN))
    monkeypatch.setattr(cfg, "load_config", lambda: {"kanban": {}})
    monkeypatch.setattr(cfg, "read_host_root_config",
                        lambda: {"kanban": {"banned_worker_model_substrings": ["fable", "astra", "mythos", "sol"]}})
    monkeypatch.setattr(kb, "_card_flagship_authorized", lambda conn, tid: False)
    monkeypatch.setattr(kb, "connect", lambda *a, **k: type("C", (), {"close": lambda s: None})())
    agent = _agent()
    agent._pending_fallback_error = {"body": fable_reserved_v2().body}
    assert kwr.refuse_runtime_failover(agent, "openai-codex", "gpt-6.2-sol") is True
    assert kwr.refuse_runtime_failover(agent, "claude-dtlr", "claude-opus-5-5") is False


def test_unreadable_host_policy_fails_closed(monkeypatch, tmp_path):
    """Prism b97e65832d64 (round 2): a host config.yaml that exists but reads as nothing is not
    permission; the R1 move is refused instead of trusting the profile's ban list alone."""
    import hermes_constants
    from hermes_cli import config as cfg

    (tmp_path / "config.yaml").write_text(": not yaml :\n")
    monkeypatch.setattr(kwr, "card_pinned_route", lambda: ("claude-opus-5-5", PIN))
    monkeypatch.setattr(cfg, "load_config", lambda: {"kanban": {}})
    monkeypatch.setattr(cfg, "read_host_root_config", lambda: {})
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda **k: tmp_path)
    agent = _agent()
    agent._pending_fallback_error = {"body": fable_reserved_v2().body}
    assert kwr.refuse_runtime_failover(agent, "openai-codex", "gpt-6.2-sol") is True


def test_walk_keeps_going_after_leaving_a_reserved_pin(monkeypatch):
    """Prism f22d09a8acd9 (round 2): R1 moved the run to claude-dtlr; dtlr then fails with an
    ordinary error. The next rung on another provider is allowed: the run already left the pin."""
    monkeypatch.setattr(kwr, "card_pinned_route", lambda: ("claude-opus-5-5", PIN))
    monkeypatch.setattr(kwr, "_fallback_flagship_unauthorized", lambda m: False)
    agent = _agent()
    agent._pending_fallback_error = {"body": fable_reserved_v2().body}
    assert kwr.refuse_runtime_failover(agent, "claude-dtlr", "claude-opus-5-5") is False
    agent.provider = "claude-dtlr"                      # the move; _primary_runtime still says PIN
    agent._pending_fallback_error = {"body": {"error": "rate limited"}}
    assert kwr.refuse_runtime_failover(agent, "openai-codex", "gpt-6.2-mini") is False
    agent.provider = PIN                                # a later turn back on the pin: rule holds
    assert kwr.refuse_runtime_failover(agent, "openai-codex", "gpt-6.2-mini") is True
