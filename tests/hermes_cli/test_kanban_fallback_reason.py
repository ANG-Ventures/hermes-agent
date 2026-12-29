"""Every ``dispatch_provider_fallback`` event says why the card left its route (t_b51d9a1a).

198 of 440 events in 14 days had no ``reason``: only the pool-shed case copied it. One case per
reason the admission gate can hand over, through the real dispatcher and board.
"""
from __future__ import annotations

import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_provider_health as ph
from tests.hermes_cli.test_kanban_fallback_credential_cooldown import (
    _cap_bpr, _config, _dispatch, _profile, _refusal,
)
from tests.hermes_cli.test_kanban_pin_fable_reserved_t_7aee352b import _card, _reserved
from tests.hermes_cli.test_kanban_pool_ratelimit_gates import (  # noqa: F401  (fixtures)
    _events, _rl_burst, _urls, bpr, home,
)
from tests.hermes_cli.test_kanban_relay_capacity import relay  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_sub_pin_optin import (  # noqa: F401  (fixtures)
    _spawner, kanban_home, registry,
)

CODEX = ("openai-codex", "gpt-6-sol-900k")


def _capped(conn, pool):
    pool.eligible = 0


def _cooling(conn, pool):
    _refusal(conn, "claude-bpr")


def _circuit(conn, pool):
    now = int(time.time())
    _rl_burst(conn, [now - s for s in (400, 300, 200, 100, 60)], provider="claude-bpr")


def _assert_fell_back(conn, reason, lane="ready"):
    tid = kb.create_task(conn, title="x", assignee="d")
    conn.execute("UPDATE tasks SET status=? WHERE id=?", (lane, tid))
    conn.commit()
    seen: list = []
    _dispatch(conn, seen)
    assert seen == [(tid, *CODEX)]
    event = _events(conn, tid, "dispatch_provider_fallback")[-1]
    assert (event["from_provider"], event["to_provider"], event["to_model"]) == ("claude-bpr", *CODEX)
    assert event.get("reason") == reason


@pytest.mark.parametrize("lane", ["ready", "review"])
@pytest.mark.parametrize("arrange,reason", [
    (_capped, "provider_capped"),
    (_cap_bpr, "pool_budget"),
    (_cooling, "credential_cooldown"),
    (_circuit, "rate_limit_circuit"),
])
def test_fallback_event_carries_the_admission_reason(home, bpr, arrange, reason, lane):  # health: allow F811 -- pytest fixture
    _config(home, pool_health_urls=_urls(bpr_url=bpr.url), rate_limit_trip=5)
    _profile(home, [CODEX])
    with kb.connect_closing() as conn:
        arrange(conn, bpr)
        _assert_fell_back(conn, reason, lane)


def test_full_relay_fallback_carries_relay_capacity(home, relay):  # health: allow F811 -- pytest fixture
    full = relay(1, 4, 4)
    _config(home, pool_health_urls=_urls(bpr_url=full.url))
    _profile(home, [CODEX])
    with kb.connect_closing() as conn:
        _assert_fell_back(conn, "relay_capacity")


def test_a_verdict_without_a_reason_is_recorded_as_unknown(home, bpr, monkeypatch):  # health: allow F811 -- pytest fixture
    _config(home, pool_health_urls=_urls(bpr_url=bpr.url))
    _profile(home, [CODEX])
    monkeypatch.setattr(ph, "capped_provider", lambda task, *a, **k: (
        {"provider": "claude-bpr"} if ph.effective_provider(task) == "claude-bpr" else None))
    with kb.connect_closing() as conn:
        _assert_fell_back(conn, "unknown")


@pytest.mark.usefixtures("lane_names")
@pytest.mark.parametrize("pool_capped,to_provider", [(False, "claude-bpr"), (True, "openai-codex")],
                         ids=["family-pool", "profile-ladder"])
def test_reserved_pin_fallback_carries_fable_reserved(kanban_home, monkeypatch, pool_capped, to_provider):  # health: allow F811 -- pytest fixture
    _reserved(monkeypatch, pool_capped=pool_capped)
    with kb.connect_closing() as conn:
        tid = _card(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawner([]))
        event = _events(conn, tid, "dispatch_provider_fallback")[-1]
    assert event["to_provider"] == to_provider
    assert event.get("reason") == "fable_reserved"
