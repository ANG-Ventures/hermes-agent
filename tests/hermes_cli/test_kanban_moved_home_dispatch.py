"""The dispatcher on a home the board moved to (FAST-4c, t_15b94012): it runs no agent loop and no review run of its
own, and a row that therefore cannot start holds no budget back from one that goes to a pool host.

Prism f160eb503808 (a pool placement started the loop on the moved home), e1b0e703ed87 and a0c075562279 (a review that
can never start held the tick's budget and ended the review loop), 45a2d09fc00d (a move to a home without a pool).
"""
from __future__ import annotations

import socket

import pytest

from hermes_cli import kanban_continuation as kcont
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_loop_host as loop_host

from tests.hermes_cli.test_agent_start_line import load  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import _switch
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, _plan, _set, home  # noqa: F401  (fixtures)

pytestmark = pytest.mark.platforms("linux", "macos")

HOSTED = "do it\nloop: host\n"


@pytest.fixture
def first_home(request):
    """``home`` and a quiet ``load``, under a name this module does not import (the health check reads those as F811)."""
    request.getfixturevalue("load")
    return request.getfixturevalue("home")


@pytest.fixture
def moved(first_home, monkeypatch):
    """A kanban home that has the board by a move from ``the-studio``, with a pool whose hosts can run a loop."""
    _switch(first_home, monkeypatch, "ci-box", "ace-ai", default="studio")
    monkeypatch.setattr(kb._kwh, "prepare_remote_workspace", lambda host, workspace, **kw: None)   # no ssh to a pool host
    kco.write_pointer(first_home, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    return first_home


def _tick(conn, **kw):
    """One tick; returns (result, [(card, the pool host it was placed on, whether its loop runs there)])."""
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement.name if placement else "here",
                        placement is not None and kbd._book_host_loop(task, board, placement)))
        return 4242

    plan = _plan()
    plan.default_remote = True
    res = kbd.dispatch_once(conn, spawn_fn=spawn, spillover=plan, reconcile_orphans=False, **{"max_spawn": 64, **kw})
    return res, spawned


def test_a_card_whose_loop_would_run_on_the_moved_home_waits_and_a_host_loop_starts(moved):
    with kb.connect_closing() as conn:
        plain = kb.create_task(conn, title="p", assignee="alpha", body="do it")
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn)
        assert [(t, stub) for t, _host, stub in spawned] == [(hosted, True)] and spawned[0][1] != "here"
        assert res.placement_waits[plain].startswith("board_home_not_studio (its agent loop would run here; ")
        assert kb.get_task(conn, plain).status == "ready"
        # back on the computer the board first lived on, the same card is placed with its loop there, as before
        kco.write_pointer(moved, kco.Pointer(kco.HERE, socket.gethostname(), epoch=2, origin=socket.gethostname()))
        assert [(t, stub) for t, _host, stub in _tick(conn)[1]] == [(plain, False)]


def test_admit_starts_no_loop_on_the_moved_home_either(moved):
    with kb.connect_closing() as conn:
        plain = kb.create_task(conn, title="p", assignee="alpha", body="do it")
        spawned = []
        res = kbd.admit_once(conn, plain, "ci-box", studio_loop=True, spillover=_plan(),
                             spawn_fn=lambda task, workspace, **kw: spawned.append(task.id) or 4242)
        assert spawned == [] and kb.get_task(conn, plain).status == "ready"
        assert "board_home_not_studio (its agent loop would run here; " in res.placement_waits[plain]


def test_a_review_that_cannot_start_on_the_moved_home_holds_no_budget(moved):
    with kb.connect_closing() as conn:
        review = kb.create_task(conn, title="r", assignee="alpha", body="review it", priority=9)
        _set(conn, review, status="review")
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn, max_spawn=1)           # one start this tick, and the review outranks the card
        assert [t for t, _host, _stub in spawned] == [hosted]
        assert res.placement_waits[review].startswith("board_home_not_studio (a review run starts on the board's home; ")


def test_a_local_review_does_not_end_the_review_loop_for_one_bound_to_a_pool_host(moved, monkeypatch):
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    with kb.connect_closing() as conn:
        ids = {name: kb.create_task(conn, title=name, assignee="alpha", body=HOSTED, priority=priority)
               for name, priority in (("no origin", 9), ("origin lost its files", 8), ("origin", 7))}
        _set(conn, ids["no origin"], status="review")
        _set(conn, ids["origin lost its files"], status="review", origin_host="ace-ai")
        _set(conn, ids["origin"], status="review", origin_host="ci-box")
        # an origin whose workspace is empty is no origin: that review would start here (kanban_continuation)
        monkeypatch.setattr(kcont, "origin_route", lambda conn, row, pool, **kw: (
            ("origin", "ci-box") if row["id"] == ids["origin"] else None))
        res, spawned = _tick(conn)
        assert spawned == [(ids["origin"], "ci-box", True)]
        for name in ("no origin", "origin lost its files"):
            assert res.placement_waits[ids[name]].startswith("board_home_not_studio (a review run"), name


def test_a_card_is_placed_on_a_pool_host_that_can_run_its_loop_not_on_the_allocators_first(moved, monkeypatch):
    _switch(moved, monkeypatch, "ace-ai", default="studio")      # of the two pool hosts only ace-ai can run a loop
    with kb.connect_closing() as conn:
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        for _ in range(2):                                      # the same pick every tick would be the same wait
            res, spawned = _tick(conn)
            if spawned:
                break
        assert spawned == [(hosted, "ace-ai", True)], res.placement_waits


def test_a_review_whose_loop_would_run_on_the_moved_home_holds_no_budget_for_its_open_origin(moved, monkeypatch):
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    with kb.connect_closing() as conn:
        review = kb.create_task(conn, title="r", assignee="alpha", body="review it\nloop: studio\n", priority=9)
        _set(conn, review, status="review", origin_host="ci-box")
        monkeypatch.setattr(kcont, "origin_route", lambda conn, row, pool, **kw: ("origin", "ci-box"))
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn, max_spawn=1)
        assert [t for t, _host, _stub in spawned] == [hosted]
        assert res.placement_waits[review].startswith("board_home_not_studio (its agent loop would run here; ")


def test_at_the_stub_cap_a_moved_home_still_starts_a_loop_that_runs_on_its_pool_host(moved, monkeypatch):
    _switch(moved, monkeypatch, "ci-box", "ace-ai", default="host", cap=0)
    with kb.connect_closing() as conn:
        card = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _tick(conn)
        assert [(t, stub) for t, _host, stub in spawned] == [(card, True)], res.placement_waits


def test_on_the_boards_first_home_a_used_allowance_still_ends_the_review_loop(first_home):
    assert loop_host.local_full(1, 1) and not loop_host.local_full(1, 0) and not loop_host.local_full(None, 5)
    assert loop_host.local_wait({}) is None and loop_host.start_hold(False, False, {}) is None
    kco.write_pointer(first_home, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    assert not loop_host.local_full(0, 0)               # each row says why it waits instead
    assert "the-studio" in loop_host.local_wait({}) and "the-studio" in loop_host.start_hold(False, True, {})


def test_a_move_to_a_home_without_a_pool_is_refused_unless_it_is_the_boards_first_home():
    old = {"host": "linux-1", "commit": "1" * 40, "pool_hosts": 0}
    bare = {"host": "linux-2", "commit": "1" * 40, "pool_hosts": 0, "pool_off": "", "problems": []}
    with pytest.raises(kco.MoveRefused, match="nothing was changed: its dispatcher would start no card.*name none there"):
        kco._refuse_unfit(old, bare)                                # a first move, to a computer with no pool
    with pytest.raises(kco.MoveRefused, match="would start no card.*name none there"):
        kco._refuse_unfit(old, bare, "the-studio")                  # between two homes that are not the first
    off = {**bare, "pool_hosts": 3, "pool_off": "kanban.worker_pool.enabled is false"}
    with pytest.raises(kco.MoveRefused, match=r"would start no card.*\(kanban.worker_pool.enabled is false\)"):
        kco._refuse_unfit(old, off, "the-studio")
    kco._refuse_unfit(old, {**bare, "pool_hosts": 3}, "the-studio")  # a pool: cards start there
    kco._refuse_unfit(old, bare, "linux-2")                         # back to the first home: it starts its own cards
