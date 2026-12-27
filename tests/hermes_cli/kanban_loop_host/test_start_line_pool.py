"""The agent start line holds only a start whose agent loop would run on this host (t_9cdb90d3).

Through one real dispatcher tick with the line held: a card whose loop can go to a pool host is asked of the hosts
that run it and of no other. It used to be asked of every pool host once none of its loop hosts was open; the pick was
booked, given back at the line, and the card said ``studio_load``.
"""

from __future__ import annotations

import dataclasses

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_host as loop_host

from tests.hermes_cli.test_kanban_loop_host import _held_dispatch, _hosts, _profile, _provider, _switch
from tests.hermes_cli.test_kanban_pause_hold import _plan

pytestmark = pytest.mark.platforms("linux", "macos")


def _counted(plan):
    """``plan``, and the list its allocator asks are written to."""
    asked, take = [], plan.take

    def counting(assignee, *args, **kw):
        asked.append(assignee)
        return take(assignee, *args, **kw)

    plan.take = counting
    return plan, asked


def test_studio_bound_cards_ahead_keep_no_start_from_a_card_whose_loop_goes_to_a_pool_host(root, load1, monkeypatch):
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 90.0
    plan, asked = _counted(_plan())
    with kb.connect_closing() as conn:
        bound = [kb.create_task(conn, title=f"s{i}", assignee="alpha", body="do it\nloop: studio\n", priority=9)
                 for i in range(3)]
        card = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn, plan)
    assert spawned == [(card, True)] and asked == ["alpha"]
    assert all(res.placement_waits[t].startswith("studio_load ") for t in bound) and card not in res.placement_waits


def test_a_card_with_no_open_loop_host_books_nothing_and_says_which_host_said_what(root, load1, monkeypatch):
    """Door 7002 answers on ace-ai only, and ace-ai does not serve the cards' profile: ci-box was booked and given back."""
    _switch(root, monkeypatch, "ci-box", "ace-ai", also="Also answers: 7002 (cpa) on ace-ai\n")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"))
    _profile(root, name="gamma")
    load1[0] = 90.0
    plan, asked = _counted(_plan())
    plan.config = dataclasses.replace(plan.config, profiles=("alpha", "gamma"))
    plan.hosts["ci-box"] = dataclasses.replace(plan.hosts["ci-box"], profiles=("alpha", "gamma"))
    plan.hosts["ace-ai"] = dataclasses.replace(plan.hosts["ace-ai"], profiles=("beta",))
    with kb.connect_closing() as conn:
        ahead = [kb.create_task(conn, title=f"a{i}", assignee="alpha", body="do it", priority=9) for i in range(3)]
        card = kb.create_task(conn, title="c", assignee="gamma", body="do it")
        res, spawned = _held_dispatch(conn, plan, spawn_limit=0)            # no last-resort start in a local slot
    assert spawned == [(card, True)] and _hosts(card) == ["ci-box"] and asked == ["gamma"], (res.placement_waits, asked)
    for tid in ahead:
        code, _, said = res.placement_waits[tid].partition(" (")
        assert code == loop_host.NO_LOOP_HOST
        assert "ace-ai: does not serve alpha" in said and "ci-box: its provider's door does not answer there" in said


def test_a_card_the_pool_refused_says_the_pool_s_answer_and_not_this_host_s_line(root, load1, monkeypatch):
    """With a local slot left the refused card came to this host as a last resort, and the line's hold was its wait."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 90.0
    plan = _plan()
    plan.slots = dict.fromkeys(plan.slots, 0)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn, plan)
    assert spawned == [] and res.placement_waits[tid].startswith("pool_"), res.placement_waits
