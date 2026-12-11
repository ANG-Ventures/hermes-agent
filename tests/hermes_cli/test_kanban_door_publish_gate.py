"""The kanban door publishes a waiting unit only for a card that passed the tick's card gates (t_f3587344).

Measured on ci-box 2026-12-10 (t_6ded0980): every CI start stall had a kanban door unit at its head that the
dispatcher published before its own per-card gates and then never started. allocd's fcfs door held every later
start on the host behind it until door_hold_max_s (900 s). In the 13:17-13:46 stall, 11 ready cards pinned to a
capped sub were deferred by provider_admission every tick while published.

Through the real dispatch_once; the door client is a recording fake, the provider pool a loopback /health.
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_priority as priority
from hermes_cli import kanban_priority_door as door
from hermes_cli import kanban_priority_faults as faults
from hermes_cli import kanban_provider_health as ph
from tests.hermes_cli.test_kanban_pool_ratelimit_gates import _Pool, _urls


class Client:
    """The door verbs publish_waiting calls, recorded."""

    class Refused(Exception):
        pass

    class Unreachable(Exception):
        pass

    class AuthorizeRefused(Refused):
        reason = "invalid"

    def __init__(self):
        self.calls = []
        self.where = []                           # (verb, host, unit id)

    def enqueue(self, workload, host, uid, *need):
        self.calls.append(("enqueue", uid))
        self.where.append(("enqueue", host, uid))
        return {}

    def withdraw(self, workload, host, uid):
        self.calls.append(("withdraw", uid))
        self.where.append(("withdraw", host, uid))

    def publish_demand(self, *args):
        self.calls.append(("verdict", args[1]))

    def mark_asap(self, *args):
        self.calls.append(("mark_asap", args))


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("ALLOCATION_HOME", str(tmp_path / "fleet-root"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_USAGE_REGISTRY", raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "normal")
    monkeypatch.setattr(kb, "sweep_terminal_workspace_orphans", lambda conn, **kw: {})
    monkeypatch.setattr(kbd, "_DOOR_DEFERRED", {}, raising=False)
    getattr(ph, "_PROBE_STATE", {}).clear()
    pool = _Pool()
    (home / "config.yaml").write_text(json.dumps({"kanban": {"pool_health_urls": _urls(pool.url)}}))
    for name, provider in (("pooled", "claude-apr"), ("plain", "openai-codex")):
        p = home / "profiles" / name
        p.mkdir(parents=True)
        (p / "config.yaml").write_text(json.dumps({"model": {"provider": provider, "default": "m"}}))
    # The door is on (fcfs) and healthy; host resolution and footprint are the door's, not under test here.
    client = Client()
    monkeypatch.setattr(door, "enabled", lambda: True)
    monkeypatch.setattr(door, "_client", lambda: client)
    monkeypatch.setattr(door, "canonical_host", lambda host=None: "mac-studio")
    monkeypatch.setattr(door, "need", lambda: (1, 3))
    monkeypatch.setattr(priority, "_table_hosts", lambda: None)
    for name in ("check_registry", "check_credentials", "note_success"):
        monkeypatch.setattr(faults, name, lambda *a, **k: None)
    monkeypatch.setattr(faults, "hold_reason", lambda: None)

    @contextlib.contextmanager
    def held_start(conn, task, host=None, **kw):
        # Every start waits at the door (queued_behind): the card passed every gate and keeps waiting.
        raise door.DoorHeld("queued_behind")
        yield  # pragma: no cover

    monkeypatch.setattr(door, "start", held_start)
    published = []
    real = priority.publish_waiting

    def capture(conn, waiting, **kw):
        published.append({c["id"] for cards in waiting.values() for c in cards})
        return real(conn, waiting, **kw)

    monkeypatch.setattr(priority, "publish_waiting", capture)
    kb.init_db()
    ns = type("Fleet", (), {})()
    ns.pool, ns.client, ns.published = pool, client, published
    yield ns
    pool.close()
    getattr(ph, "_PROBE_STATE", {}).clear()


def _tick():
    spawned = []
    with kb.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=lambda task, ws, **k: spawned.append(task.id) or 4242)
    assert spawned == [], "every start is held at the door in this file"
    return res


def _card(assignee, priority=0):
    with kb.connect_closing() as conn:
        return kb.create_task(conn, title=assignee, assignee=assignee, priority=priority)


def _uid(tid):
    with kb.connect_closing() as conn:
        return door.unit_id(conn, tid)


def _live():
    """Unit ids live at the door per the board's owner record."""
    with kb.connect_closing() as conn:
        return {uid for _, uid in door.load_published(conn)}


def _last(calls, uid):
    return [c for c in calls if c[1] == uid][-1:]


def test_a_card_provider_admission_defers_is_not_published(fleet):
    fleet.pool.eligible = 0                       # the pool serving "pooled" is capped: provider_capped
    tid = _card("pooled")
    res = _tick()
    uid = _uid(tid)
    assert (tid, "provider_capped") in res.respawn_guarded
    assert uid not in _live()
    assert _last(fleet.client.calls, uid) == [("withdraw", uid)], "the tick that first defers it withdraws it"
    fleet.client.calls.clear()
    published = len(fleet.published)
    for _ in range(2):                            # still deferred: never at the door again
        _tick()
    assert all(tid not in ids for ids in fleet.published[published:]), fleet.published
    assert ("enqueue", uid) not in fleet.client.calls


def test_a_card_that_passes_every_gate_is_published_as_today(fleet):
    fleet.pool.eligible = 0
    deferred, passing = _card("pooled"), _card("plain")
    _tick()
    assert _live() == {_uid(passing)}
    assert _last(fleet.client.calls, _uid(passing)) == [("enqueue", _uid(passing))]
    assert _last(fleet.client.calls, _uid(deferred)) == [("withdraw", _uid(deferred))]
    _tick()
    assert fleet.published[-1] == {passing}
    assert _live() == {_uid(passing)}


def test_a_card_deferred_on_the_next_tick_is_withdrawn_that_tick(fleet):
    fleet.pool.eligible = 3                       # tick N: admitted, held at the door: waits, published
    tid = _card("pooled")
    _tick()
    uid = _uid(tid)
    assert fleet.published[-1] == {tid}
    assert _live() == {uid}
    assert ("enqueue", uid) in fleet.client.calls
    fleet.client.calls.clear()
    fleet.pool.eligible = 0                       # tick N+1: provider admission defers it
    getattr(ph, "_PROBE_STATE", {}).clear()
    res = _tick()
    assert (tid, "provider_capped") in res.respawn_guarded
    assert uid not in _live()
    assert _last(fleet.client.calls, uid) == [("withdraw", uid)]
    fleet.pool.eligible = 3                       # tick N+2: admitted again, waits at the door, published again
    getattr(ph, "_PROBE_STATE", {}).clear()
    fleet.client.calls.clear()
    _tick()
    assert _live() == {uid}
    assert _last(fleet.client.calls, uid) == [("enqueue", uid)]


def test_a_deferred_card_holds_no_host_slot_a_passing_card_needs(fleet, monkeypatch):
    """Prism 2a90a0524fc6: host selection runs without the deferred card, so its slot goes to the passing one."""
    real = priority.waiting_by_host

    def one_slot(cards, plan, **kw):              # one structural slot on the host, the dispatcher's row order
        out = real(cards, plan, **kw)
        first = [c for cards in out.values() for c in cards][:1]
        return {"local": first}

    monkeypatch.setattr(priority, "waiting_by_host", one_slot)
    fleet.pool.eligible = 0
    capped, passing = _card("pooled", priority=10), _card("plain")
    for _ in range(3):
        _tick()
        assert _live() == {_uid(passing)}, "the capped card's slot goes to the card that passed its gates"
    assert ("enqueue", _uid(capped)) not in fleet.client.calls[-4:]


def test_the_tail_publish_leaves_a_unit_a_start_enqueued_on_its_actual_host(fleet, monkeypatch):
    """Prism 0d2fcf4ca091: a card the start enqueued on another host keeps that unit when another card's verdict
    changes; only the newly deferred card is withdrawn."""
    monkeypatch.setattr(door, "canonical_host", lambda host=None: host if host == "ci-box" else "mac-studio")
    fleet.pool.eligible = 3
    capped, moved = _card("pooled", priority=10), _card("plain")

    @contextlib.contextmanager
    def held_elsewhere(conn, task, host=None, **kw):
        if task.id == moved:                      # the start picked ci-box, enqueued there, then waited
            door.enqueue_here(fleet.client, conn, "ci-box", door.unit_id(conn, task.id, offset=-1))
        raise door.DoorHeld("queued_behind")
        yield  # pragma: no cover

    monkeypatch.setattr(door, "start", held_elsewhere)
    _tick()                                       # tick N: both pass and wait
    fleet.pool.eligible = 0                       # tick N+1: the capped card is newly deferred: the tail runs
    getattr(ph, "_PROBE_STATE", {}).clear()
    fleet.client.where.clear()
    res = _tick()
    assert (capped, "provider_capped") in res.respawn_guarded
    uid = _uid(moved)
    assert [w for w in fleet.client.where if w[2] == uid][-1] == ("enqueue", "ci-box", uid), fleet.client.where
    with kb.connect_closing() as conn:
        assert ("ci-box", uid) in door.load_published(conn)
    assert _uid(capped) not in _live()
