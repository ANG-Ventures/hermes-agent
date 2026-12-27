"""t_7aee352b R1 (Ace 2026-12-19): a ``--pin-sub`` card whose seat is held for its Fable reservation
works "as if the subscription seat was in the pool": it is never parked waiting for the weekly reset.

Before: ``_pinned_sub_capped`` read only the family relay's ``exhausted`` / ``capped_quota`` lists, so
a reserved seat was admitted; the worker's pinned requests were refused by the relay and, with the
card pin, the run retried the refused pin and requeued (pin_sub_fallback default ``wait``).
Now: the relay's ``fable_enforced_keys`` names the seat -> ``fable_reserved`` for a non-Fable card
(Fable and Mythos cards still run on the seat, R2) -> the card rides its family pool when that pool is
admissible, else its profile ladder; ``pin_sub_fallback`` keeps its meaning for real caps.
"""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_provider_health as ph
from tests.hermes_cli.test_kanban_sub_pin_optin import (  # noqa: F401  (fixtures)
    OPUS,
    _spawner,
    kanban_home,
    registry,
)

pytestmark = pytest.mark.usefixtures("lane_names")

SUB = "sub-vps-24"
PINNED = "claude-bpx-24"


def _health(enforced=(SUB,), families=("claude-fable", "claude-mythos")):
    return {"eligible_count": 4, "max_inflight": 8, "active_turns": 0,
            "exhausted": [], "capped_quota": [],
            "fable_enforced_keys": list(enforced),
            "fable_reserve": {"fable_model_prefix": "claude-fable",
                              "fable_class_families": list(families)}}


@pytest.mark.parametrize("model,want", [
    (OPUS, "fable_reserved"),
    ("opus", "fable_reserved"),
    ("claude-fable-5-2", None),
    ("claude-mythos-5-2", None),          # R2: Mythos is Fable-class
])
def test_pinned_sub_reads_the_relays_fable_reservation(monkeypatch, model, want):
    monkeypatch.setattr(ph, "_fetch", lambda url, cache, provider: _health())
    got = ph._pinned_sub_capped(PINNED, SUB, "http://127.0.0.1:18811/health", {}, False, model=model)
    assert (got or {}).get("reason") == want, got


def test_older_relay_without_families_still_treats_mythos_as_fable(monkeypatch):
    h = _health()
    del h["fable_reserve"]["fable_class_families"]
    monkeypatch.setattr(ph, "_fetch", lambda url, cache, provider: h)
    assert ph._pinned_sub_capped(PINNED, SUB, "http://x/health", {}, False,
                                 model="claude-mythos-5-2") is None


def test_unreserved_seat_is_not_held(monkeypatch):
    monkeypatch.setattr(ph, "_fetch", lambda url, cache, provider: _health(enforced=()))
    assert ph._pinned_sub_capped(PINNED, SUB, "http://x/health", {}, False, model=OPUS) is None


def _card(conn, *, fallback=False):
    return kb.create_task(conn, title="pinned", assignee="a", model_override=OPUS,
                          provider_override=PINNED, reasoning_effort="xhigh",
                          pin_sub_reason="acceptance", pin_sub_fallback=fallback)


def _reserved(monkeypatch, *, pool_capped=False, profile_rung=("gpt-5.6", "openai-codex")):
    def capped(task, *a, **k):
        if task.provider_override == PINNED:
            return {"reason": "fable_reserved", "provider": PINNED, "sub": SUB, "reset_at": None}
        if pool_capped and task.provider_override == "claude-bpr":
            return {"reason": "provider_capped", "provider": "claude-bpr"}
        return None

    monkeypatch.setattr(ph, "capped_provider", capped)
    monkeypatch.setattr(ph, "available_profile_fallback", lambda *a, **k: profile_rung)
    monkeypatch.setattr(ph, "_fetch", lambda url, cache, provider: _health())


@pytest.mark.parametrize("fallback", [False, True], ids=["default-wait", "pin-sub-fallback"])
def test_reserved_pin_rides_its_family_pool_never_waits(kanban_home, monkeypatch, fallback):
    _reserved(monkeypatch)
    with kb.connect_closing() as conn:
        tid = _card(conn, fallback=fallback)
        seen = []
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(seen))
    assert seen == [(tid, "claude-bpr", OPUS, "xhigh")]
    assert (tid, "fable_reserved") not in res.respawn_guarded


def test_reserved_pin_with_its_pool_blocked_takes_the_profile_ladder(kanban_home, monkeypatch):
    _reserved(monkeypatch, pool_capped=True)
    with kb.connect_closing() as conn:
        tid = _card(conn)
        seen = []
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(seen))
    assert seen == [(tid, "openai-codex", "gpt-5.6", "xhigh")]
    assert (tid, "fable_reserved") not in res.respawn_guarded


def test_reserved_pin_with_no_healthy_rung_defers_with_the_reason(kanban_home, monkeypatch):
    _reserved(monkeypatch, pool_capped=True, profile_rung=None)
    with kb.connect_closing() as conn:
        tid = _card(conn)
        seen = []
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(seen))
        events = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='deferred'", (tid,))]
    assert seen == []
    assert (tid, "fable_reserved") in res.respawn_guarded
    assert events and events[-1]["pin_fallback"] == "profile"


def test_reservation_check_reads_the_model_the_worker_runs(monkeypatch):
    """Prism 64500228eca7: the assignee's own aliases decide (an Opus pin its profile maps to
    Fable runs Fable, so the reserved seat serves it); the raw pin alone is held."""
    from types import SimpleNamespace

    from hermes_cli import model_policy

    monkeypatch.setattr(ph, "_fetch", lambda url, cache, provider: _health())
    task = SimpleNamespace(id="t_x", assignee="a", model_override=OPUS, provider_override=PINNED)
    pool_urls = {ph.pool_route(PINNED)[0]: "http://127.0.0.1:18811/health"}
    monkeypatch.setattr(model_policy, "assignee_pinned_model", lambda a, m: m)
    assert (ph.capped_provider(task, {}, {}, pool_urls=pool_urls, box_health=False)
            or {}).get("reason") == "fable_reserved"
    monkeypatch.setattr(model_policy, "assignee_pinned_model", lambda a, m: "claude-fable-5-2")
    assert ph.capped_provider(task, {}, {}, pool_urls=pool_urls, box_health=False) is None


def test_profile_rung_is_judged_as_the_assignee_runs_it(kanban_home, monkeypatch):
    """Prism 25ab7b0858e4: the pool is blocked and the first healthy rung is ``claude-apr/rescue``,
    an assignee-only alias of Fable. With no ``flagship override:`` comment nothing spawns."""
    from hermes_cli import model_policy

    _reserved(monkeypatch, pool_capped=True, profile_rung=("rescue", "claude-apr"))
    real = model_policy.assignee_pinned_model
    monkeypatch.setattr(model_policy, "assignee_pinned_model",
                        lambda a, m: "claude-fable-5-2" if m == "rescue" else real(a, m))
    with kb.connect_closing() as conn:
        _card(conn)
        seen = []
        kbd.dispatch_once(conn, spawn_fn=_spawner(seen))
    assert seen == []
