"""The dispatcher on a home the board moved to (FAST-4c, t_15b94012): it runs no agent loop and no review run of its
own, and a row that therefore cannot start holds no budget back from one that goes to a pool host.

Prism f160eb503808 (a pool placement started the loop on the moved home), e1b0e703ed87 and a0c075562279 (a review that
can never start held the tick's budget and ended the review loop), 45a2d09fc00d (a move to a home without a pool).
"""
from __future__ import annotations

import functools
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_continuation as kcont
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_loop_host as loop_host
from hermes_cli import kanban_move_fit as fitness

from tests.hermes_cli.test_agent_start_line import load  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import _profile, _provider, _switch
from tests.hermes_cli.test_kanban_pause_hold import _manifest, _no_real_spawn, _plan, _set, home  # noqa: F401  (fixtures)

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


def _tick(conn, states=None, **kw):
    """One tick; returns (result, [(card, the pool host it was placed on, whether its loop runs there)]). ``states``:
    what each origin's workspace holds (``kanban_continuation.origin_route``)."""
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement.name if placement else "here",
                        placement is not None and kbd._book_host_loop(task, board, placement)))
        return 4242

    plan = _plan()
    plan.default_remote = True
    if states is not None:
        plan.continuation_states = states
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


def test_a_review_whose_open_origin_lost_its_files_holds_no_budget_on_the_moved_home(moved, monkeypatch):
    """Prism 0d9c9dec0f9c. The launch sends a review whose origin's workspace is empty on as a start on this
    computer; the reservation before it asks the same question, not the origin the card still names."""
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    with kb.connect_closing() as conn:
        review = kb.create_task(conn, title="r", assignee="alpha", body=HOSTED, priority=9)
        _set(conn, review, status="review", origin_host="ace-ai")
        path = conn.execute("SELECT workspace_path FROM tasks WHERE id = ?", (review,)).fetchone()[0]
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn, {("ace-ai", path): "empty"}, max_spawn=1)    # the review outranks the card
        assert [t for t, _host, _stub in spawned] == [hosted], res.placement_waits
        assert res.placement_waits[review].startswith("board_home_not_studio (a review run starts on the board's home; ")


@pytest.mark.parametrize("bound_by", ["origin", "resume pin"])
def test_a_review_bound_to_a_host_that_cannot_run_its_loop_holds_no_budget(moved, monkeypatch, bound_by):
    _switch(moved, monkeypatch, "ace-ai", default="studio")      # of the two pool hosts only ace-ai can run a loop
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    with kb.connect_closing() as conn:
        review = kb.create_task(conn, title="r", assignee="alpha", body=HOSTED, priority=9)
        _set(conn, review, status="review", origin_host="ci-box")
        monkeypatch.setattr(kcont, "origin_route", lambda conn, row, pool, **kw: (
            ("origin", "ci-box") if row["id"] == review else None))
        if bound_by == "resume pin":
            _manifest(moved, "resumed", [{"lane": "kanban", "id": review, "resume": {"new_run_id": None}}])
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn, max_spawn=1)           # one start this tick, and the review outranks the card
        assert spawned == [(hosted, "ace-ai", True)], res.placement_waits
        assert res.placement_waits[review].startswith("board_home_not_studio (its agent loop would run here; ")


def test_a_review_the_fleet_pause_holds_is_bound_to_its_origin_and_its_origin_is_not_probed(moved, monkeypatch):
    """``origin_route`` can clear a lost origin; the pre-filter never hands it a card whose origin host is paused."""
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    asked = []
    monkeypatch.setattr(kcont, "origin_route", lambda conn, row, pool, **kw: asked.append(row["id"]))
    with kb.connect_closing() as conn:
        review = kb.create_task(conn, title="r", assignee="alpha", body=HOSTED)
        _set(conn, review, status="review", origin_host="ci-box")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (review,)).fetchone()
        assert loop_host.origin_bound(conn, row, _plan(), None, {}) is False and asked == [review]   # lost origin
        _manifest(moved, "paused")
        assert loop_host.origin_bound(conn, row, _plan(), None, {}) is True and asked == [review]


def _door_7002_only_on_one_host(moved, monkeypatch) -> None:
    """Both pool hosts can run a loop; the relay door alpha's provider calls answers on ace-ai only."""
    _switch(moved, monkeypatch, "ci-box", "ace-ai", default="studio", also="Also answers: 7002 (cpa) on ace-ai\n")
    _profile(moved, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"))


def test_a_review_bound_to_a_host_without_its_providers_door_holds_no_budget(moved, monkeypatch):
    _door_7002_only_on_one_host(moved, monkeypatch)
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    with kb.connect_closing() as conn:
        review = kb.create_task(conn, title="r", assignee="alpha", body=HOSTED, priority=9)
        _set(conn, review, status="review", origin_host="ci-box")
        monkeypatch.setattr(kcont, "origin_route", lambda conn, row, pool, **kw: (
            ("origin", "ci-box") if row["id"] == review else None))
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn, max_spawn=1)           # one start this tick, and the review outranks the card
        assert spawned == [(hosted, "ace-ai", True)], res.placement_waits
        assert res.placement_waits[review].startswith("board_home_not_studio (its agent loop would run here; ")


def test_a_review_holds_budget_for_a_host_exactly_when_its_launch_there_runs_the_loop(moved, monkeypatch):
    """The reservation (``review_start_wait``, the pre-filter's one rule) and the launch check
    (``passes_start_line``) for one card and the host it is bound to, on a home the board moved to."""
    _door_7002_only_on_one_host(moved, monkeypatch)
    seen = []
    with kb.connect_closing() as conn:
        host_loop = functools.partial(loop_host.passes_start_line, conn, lane_of=lambda assignee: None, now=0, capped=False)
        rows = [conn.execute("SELECT * FROM tasks WHERE id = ?", (kb.create_task(conn, title="r", assignee="alpha", body=body),)
                             ).fetchone() for body in (HOSTED, "review it", "review it\nloop: studio\n")]
        for this_computer in ("", "ace-ai"):
            if this_computer:
                _this_computer_is_pool_host(moved, this_computer)
            for row in rows:
                for host in ("ace-ai", "ci-box", "red-1", "studio-local"):
                    launches = host_loop(row, SimpleNamespace(name=host), "alpha")
                    held = loop_host.review_start_wait(conn, row, host, _plan(), host_loop, {})
                    assert (held is None) is launches, (row["body"], host, held)
                    seen.append((this_computer, host, launches))
    assert ("", "ace-ai", True) in seen and ("ace-ai", "ace-ai", True) not in seen and ("", "ci-box", True) not in seen


def _this_computer_is_pool_host(root, host, key="") -> None:
    """The fleet's files under ``root`` name one pool host, ``host``, and say it is this computer."""
    (root / "fleet").mkdir(exist_ok=True)
    (root / "fleet" / "fleet-roles.json").write_text(json.dumps(
        {"schema": 1, "hosts": {host: {"roles": {"kanban-worker": {}}, "state": "active"}}}))
    (root / "fleet" / "kanban-pool.json").write_text(json.dumps(
        {"schema": 1, "ssh_user": "ace", "ssh_identity": key, "capacity_pct": 0.8, "priority": [host],
         "profiles": ["alpha"], "hosts": {host: {"enabled": True, "absence": "optional"}}}))
    (root / "fleet" / "ci-hosts.json").write_text(json.dumps({"hosts": {host: {"host_label": socket.gethostname()}}}))


def test_a_moved_home_that_is_in_its_own_pool_runs_no_loop_through_that_entry(moved, monkeypatch):
    _this_computer_is_pool_host(moved, "ci-box")            # the allocator's first pick is this computer
    with kb.connect_closing() as conn:
        hosted = kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)
        assert _tick(conn)[1] == [(hosted, "ace-ai", True)]
        _switch(moved, monkeypatch, "ci-box", default="studio")     # and when no other host can run a loop
        waits = kb.create_task(conn, title="w", assignee="alpha", body=HOSTED)
        res, spawned = _tick(conn)
        assert spawned == [] and res.placement_waits[waits].startswith("board_home_not_studio (")


def test_the_move_does_not_count_the_new_home_itself_among_its_pool_hosts(tmp_path, monkeypatch):
    key = tmp_path / "worker-key"
    key.write_text("k")
    monkeypatch.setattr(kco, "_run", lambda argv, **kw: SimpleNamespace(returncode=0))      # no ssh to a pool host
    _this_computer_is_pool_host(tmp_path, "h1", str(key))
    assert fitness.fit(tmp_path)["pool_hosts"] == 0
    (tmp_path / "fleet" / "ci-hosts.json").unlink()         # h1 is another computer
    assert fitness.fit(tmp_path)["pool_hosts"] == 1


def test_a_native_lane_that_runs_on_its_pool_host_still_starts_from_a_moved_home(moved, monkeypatch):
    from hermes_cli.profiles import resolve_profile_env
    lane = "foreign_lane:\n  worker_command: [/bin/true]\n"
    config = Path(resolve_profile_env("alpha")) / "config.yaml"
    config.write_text(lane + "  pool_host: true\n")
    _this_computer_is_pool_host(moved, "ci-box")            # the allocator's first pick is this computer
    with kb.connect_closing() as conn:
        card = kb.create_task(conn, title="n", assignee="alpha", body="do it")
        res, spawned = _tick(conn)
        assert spawned == [(card, "ace-ai", True)], res.placement_waits      # on the other machine, counted as a stub
        config.write_text(lane)                             # without the switch the lane runs here: it waits
        local = kb.create_task(conn, title="l", assignee="alpha", body="do it")
        res, spawned = _tick(conn)
        assert spawned == [] and res.placement_waits[local].startswith("board_home_not_studio ("), res.placement_waits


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
        fitness.refuse_unfit(old, bare)                                # a first move, to a computer with no pool
    with pytest.raises(kco.MoveRefused, match="would start no card.*name none there"):
        fitness.refuse_unfit(old, bare, "the-studio")                  # between two homes that are not the first
    off = {**bare, "pool_hosts": 3, "pool_off": "kanban.worker_pool.enabled is false"}
    with pytest.raises(kco.MoveRefused, match=r"would start no card.*\(kanban.worker_pool.enabled is false\)"):
        fitness.refuse_unfit(old, off, "the-studio")
    fitness.refuse_unfit(old, {**bare, "pool_hosts": 3}, "the-studio")  # a pool: cards start there
    fitness.refuse_unfit(old, bare, "linux-2")                         # back to the first home: it starts its own cards
    pooled = {**old, "pool_hosts": 1}                               # the home it returns from places cards on a pool host
    fitness.refuse_unfit(pooled, bare, "linux-2")                      # and the first home's only pool entry is itself
    with pytest.raises(kco.MoveRefused, match="name none there"):
        fitness.refuse_unfit(pooled, bare, "the-studio")


def test_a_moved_home_that_waits_for_the_first_homes_files_blocks_no_card_for_its_origin(moved, monkeypatch):
    """Prism 1e218084ec7a. Such a home reads its pool as refused, so the tick has no plan; under ``continuation:
    enforce`` a tick without a plan refuses an origin its registry does not name, and this home's registry is
    empty only until the first home answers again."""
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    with kb.connect_closing() as conn:
        card = kb.create_task(conn, title="c", assignee="alpha", body=HOSTED)
        _set(conn, card, origin_host="ci-box")
        spawned = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, **kw: spawned.append(task.id) or 4242,
                          reconcile_orphans=False, max_spawn=64)
        assert spawned == [] and kb.get_task(conn, card).status == "ready"
