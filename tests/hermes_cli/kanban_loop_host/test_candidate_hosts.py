"""The pool hosts ``kanban_loop_host.candidate_hosts`` asks the allocator for, through one real dispatcher tick."""

from __future__ import annotations

import dataclasses

import pytest

from hermes_cli import kanban_db as kb

from tests.hermes_cli.test_kanban_loop_host import _held_dispatch, _hosts, _profile, _provider, _switch
from tests.hermes_cli.test_kanban_pause_hold import _plan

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
