"""The pool hosts ``kanban_loop_host.candidate_hosts`` asks the allocator for, through one real dispatcher tick."""

from __future__ import annotations

import dataclasses

import pytest

from hermes_cli import kanban_db as kb

from hermes_cli import kanban_loop_host as loop_host
from hermes_cli import kanban_loop_stub as stub_mod
from hermes_cli import kanban_worker_pool as kwp

from tests.hermes_cli.test_kanban_loop_host import COMMIT, _age_events, _events, _held_dispatch, _hosts, _profile, _provider, _switch
from tests.hermes_cli.test_kanban_pause_hold import _host, _plan

pytestmark = pytest.mark.platforms("linux", "macos")


def _astra(root, monkeypatch, *green, on):
    """The switch on, and card profile ``alpha`` behind relay door 7002, which answers on the hosts ``on``."""
    _switch(root, monkeypatch, *green, also=f"Also answers: 7002 (cpa) on {on}\n")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"))


def _ranked(*names):
    """The plan with a scorer that prefers ``names`` in that order."""
    plan = _plan()
    plan.hosts = {n: plan.hosts[n] for n in names}
    return plan


@pytest.mark.parametrize("first, has_it", [("ci-box", "ace-ai"), ("ace-ai", "ci-box")])
def test_a_host_that_is_not_green_does_not_win_over_one_with_the_door(root, load1, monkeypatch, first, has_it):
    """Prism 88a9d7dd0845: the first pick is not green, so the loop came back here and the held card waited each tick."""
    _astra(root, monkeypatch, has_it, on=has_it)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn, _ranked(first, has_it))
    assert res.placement_waits.get(tid) is None and spawned == [(tid, True)] and _hosts(tid) == [has_it]


@pytest.mark.parametrize("why", ["profile", "board"])
def test_a_door_on_a_host_the_card_cannot_use_leaves_the_other_hosts(root, load1, monkeypatch, why):
    """Prism e055e1067b4d: only ace-ai has the door and it cannot take the card, which waited though ci-box was free."""
    _astra(root, monkeypatch, "ci-box", "ace-ai", on="ace-ai")
    plan = _plan()
    if why == "board":
        plan.detail["ace-ai"] = {"boards": ["other"]}
    else:
        plan.hosts["ace-ai"] = dataclasses.replace(plan.hosts["ace-ai"], profiles=("beta",))
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn, plan, spawn_limit=0)            # no last-resort start in a local slot
    assert res.placement_waits.get(tid) is None and spawned == [(tid, False)] and res.placed == [(tid, "ci-box")]


@pytest.mark.parametrize("ci_box, placed", [
    ({"reachable": False, "load1": None}, "ace-ai"),        # the probe failed: the loop runs here, the work on ace-ai
    ({"reachable": None, "load1": None}, None),             # full, so not probed: the card waits for a slot
    ({"reachable": False, "load1": 1.0}, None),             # it answered, with a stale pressure reading
])
def test_a_loop_host_that_did_not_answer_does_not_keep_the_card_from_a_free_one(root, load1, monkeypatch, ci_box, placed):
    """Prism d097f8400728: ci-box is green in the saved table and dark now, and the card waited though ace-ai was free."""
    _switch(root, monkeypatch, "ci-box")
    plan = _plan()
    plan.slots["ci-box"] = 0
    plan.detail["ci-box"] = ci_box
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn, plan, spawn_limit=0)            # no last-resort start in a local slot
    assert res.placed == ([(tid, placed)] if placed else []) and spawned == ([(tid, False)] if placed else [])
    assert (res.placement_waits.get(tid) is None) == bool(placed)


def _three():
    """The plan of ``_plan``, and a third pool host no readiness table of these tests names."""
    hosts = [_host("ci-box"), _host("ace-ai"), _host("pool-9")]
    cfg = kwp.PoolConfig(hosts=("ci-box", "ace-ai", "pool-9"), profiles=("alpha",), pool_hosts=tuple(hosts))
    plan = kwp.plan(hosts, {}, probe=lambda h: (1.0, 16), config=cfg)
    plan.band, plan.spill_reason = "admitting", None
    return plan


def _refused(conn, tid, host="ace-ai"):
    with kb.write_txn(conn):
        kb._append_event(conn, tid, stub_mod.REFUSED, {"host": host, "commit": COMMIT, "rc": 96})


def test_a_refused_card_does_not_wait_on_a_loop_host_that_is_silent_this_tick(root, load1, monkeypatch):
    """Prism 096d1d43ef3f: ace-ai refused, ci-box is the only loop host left, silent and full. The allocator was asked for
    ci-box alone, and the card waited there until the refusal was overdue though pool-9 was free."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    plan = _three()
    plan.slots["ci-box"] = 0
    plan.detail["ci-box"] = {"reachable": False, "load1": None}
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        _refused(conn, tid)
        asked = loop_host.candidate_hosts(None, plan, lambda *a: True, {"id": tid, "body": "do it"}, "alpha", None,
                                          route="portable", force_host=None, studio_loop=False, cache={}, conn=conn,
                                          board="default", left_out=str, first=[])
        assert asked is None                                        # the card's full routed list
        plan.slots["ace-ai"] = 0
        res, spawned = _held_dispatch(conn, plan, spawn_limit=0)            # no last-resort start in a local slot
    assert res.placed == [(tid, "pool-9")] and spawned == [(tid, False)] and tid not in res.placement_waits


@pytest.mark.parametrize("load_now", [10.0, 90.0])
def test_an_overdue_card_still_loops_on_a_host_that_has_not_refused_it(root, load1, monkeypatch, load_now):
    """Eleven minutes after ace-ai refused it the card was a loop of this host on every host, so with the start line
    held (loops here are banned) it waited ``studio_load`` beside a free ci-box."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = load_now
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        _refused(conn, tid)
        _age_events(conn, tid, 11 * 60, stub_mod.REFUSED)
        assert loop_host.overdue(conn, tid)
        res, spawned = _held_dispatch(conn, _ranked("ci-box", "ace-ai"), spawn_limit=0)
    assert spawned == [(tid, True)] and _hosts(tid) == ["ci-box"] and tid not in res.placement_waits
    assert _events(tid, loop_host.FALLBACK) == []


def test_an_overdue_card_whose_last_loop_host_is_full_takes_a_free_routed_host(root, load1, monkeypatch):
    """Prism edbae2fa481c: with the start line open the overdue card was asked of ci-box alone, its one loop host left,
    which was full, and waited on every tick beside a free pool-9."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 10.0
    plan = _three()
    plan.slots["ci-box"] = plan.slots["ace-ai"] = 0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        _refused(conn, tid)
        _age_events(conn, tid, 11 * 60, stub_mod.REFUSED)
        res, spawned = _held_dispatch(conn, plan, spawn_limit=0)
    assert res.placed == [(tid, "pool-9")] and spawned == [(tid, False)] and tid not in res.placement_waits


def test_an_overdue_card_whose_last_loop_host_takes_nothing_takes_a_free_routed_host(root, load1, monkeypatch):
    """Prism 71ba93a5c46c: under the one admission rule a busy host keeps its slots and the take refuses it. The overdue
    card was asked of ci-box alone, its one loop host left, and waited on every tick beside a free pool-9."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 10.0
    plan = _three()
    plan.slots["ace-ai"] = 0
    take = plan.take

    def busy(assignee, pin=None, only=None, **kw):
        """ci-box is over the admission line: no ask gets it."""
        return take(assignee, pin=pin, only=[n for n in (plan.hosts if only is None else only) if n != "ci-box"], **kw)

    monkeypatch.setattr(plan, "take", busy)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        _refused(conn, tid)
        _age_events(conn, tid, 11 * 60, stub_mod.REFUSED)
        res, spawned = _held_dispatch(conn, plan, spawn_limit=0)
    assert res.placed == [(tid, "pool-9")] and spawned == [(tid, False)] and tid not in res.placement_waits
