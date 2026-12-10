"""A soft origin affinity never holds a card (t_05d03cc4).

12-08 18:01Z: 28 cards sat in ``allocation_wait pause_hold (ci-box:20261208T175234Z-ci-box-8cce063c)`` for up to
6 h. The legacy fleet-pause manifest arm held every card whose ``origin_host`` was ci-box (where its last run
went), though none of the 28 named ci-box (no ``host:`` pin, no ``--continues``, no ``--workspace-of``). With a
live fwa hold fencing the host as a destination, such a card is now routed at once; a card that names the host
keeps the hold and its reason says what it needs. ``KANBAN_PAUSE_HOLD_SOFT=0`` restores the old holds.
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_pause_hold as kph

from tests.hermes_cli.test_kanban_pause_hold import (  # noqa: F401  (fixtures + helpers of the base suite)
    MID, _manifest, _no_real_spawn, _plan, _runs, _set, _tick, home,
)
from tests.hermes_cli.test_kanban_pause_hold_fwa import _hold, _neutral_local_host  # noqa: F401


def _card(conn, body="do the thing", status="ready"):
    tid = kb.create_task(conn, title="card", assignee="alpha", body=body)
    _set(conn, tid, status=status, origin_host="ci-box")
    return tid


def _ran_on(conn, tid, host):
    """``tid``'s last run was placed on ``host`` (where its directory lives: kanban_db_workspace.bind_host)."""
    from hermes_cli import kanban_placement_reasons as pr
    with kb.write_txn(conn):
        run_id = conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at) "
                              "VALUES (?, 'alpha', 'done', 1)", (tid,)).lastrowid
        kb._append_event(conn, tid, pr.WORKER_PLACED_EVENT, {"host": host}, run_id=run_id)


def _paused(home):
    """The 12-08 shape: fleet-pause wrote BOTH the legacy manifest and the fwa hold for ci-box."""
    _manifest(home)
    _hold(home)


def _pause_waits(conn, tid):
    return [json.loads(p) for (p,) in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='allocation_wait' "
        "AND json_extract(payload,'$.code')='pause_hold'", (tid,))]


def test_paused_hint_host_moves_the_card_not_holds_it(home):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        _paused(home)
        plan = _plan()
        plan.default_remote = True
        res, spawned = _tick(conn, plan)
        assert (tid, "ace-ai") in spawned, (spawned, res.placement_waits.get(tid))
        assert _pause_waits(conn, tid) == []


def test_pinned_card_keeps_the_hold_and_names_its_need(home):
    with kb.connect_closing() as conn:
        tid = _card(conn, "host: ci-box\ndo the thing")
        _paused(home)
        res, spawned = _tick(conn, _plan())
        assert tid not in {t for t, _ in spawned}
        assert res.placement_waits[tid] == f"pause_hold (ci-box:{MID} needs the host: pin ci-box)"
        assert _runs(conn, tid) == 0


@pytest.mark.parametrize("state", ["continues", "workspace_of"])
def test_card_carrying_state_on_the_host_keeps_the_hold(home, state):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alpha", body="x")
        tid = _card(conn)
        if state == "continues":
            with kb.write_txn(conn):
                kb._append_event(conn, tid, "continues", {"parent": parent, "host": "ci-box"})
            want = f"needs the state of {parent} (--continues))"
        else:
            _ran_on(conn, parent, "ci-box")
            _set(conn, tid, workspace_of=parent)
            want = f"needs the workspace of {parent})"
        _paused(home)
        res, spawned = _tick(conn, _plan())
        assert tid not in {t for t, _ in spawned}
        assert res.placement_waits[tid].endswith(want), res.placement_waits[tid]


def test_continues_from_another_host_is_soft(home):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "continues", {"parent": "t_00000000", "host": "nas-fleet"})
        _paused(home)
        assert kph.decide("ci-box", tid, {}, body="do the thing", conn=conn) is None


def test_fwa_only_hold_also_names_the_need(home):
    with kb.connect_closing() as conn:
        tid = _card(conn, "host: ci-box\nx")
        _hold(home)
        verdict = kph.decide("ci-box", tid, {}, body="host: ci-box\nx", conn=conn)
        assert verdict[0] == "wait" and verdict[1].endswith(" needs the host: pin ci-box)"), verdict


def test_manifest_only_pause_keeps_the_origin_hold(home):
    """No fwa hold = no destination fence on the host: releasing would let the allocator pick the paused host."""
    with kb.connect_closing() as conn:
        tid = _card(conn)
        _manifest(home)
        _res, spawned = _tick(conn, _plan())
        assert tid not in {t for t, _ in spawned}
        assert _pause_waits(conn, tid)


def test_layer2_admits_a_soft_card_and_refuses_a_pinned_one(home):
    with kb.connect_closing() as conn:
        soft = _card(conn)
        pinned = _card(conn, "host: ci-box\nx")
        _paused(home)
        with pytest.raises(kph.PauseHeld):
            kb.claim_task(conn, pinned)
        assert kb.claim_task(conn, soft) is not None


def test_review_card_stays_origin_keyed(home):
    """Outside read P7: a review run needs the checkout its PR work lives in, so a review card keeps the
    origin-keyed hold (body=None), exactly as main does, and a claim of it is refused."""
    with kb.connect_closing() as conn:
        tid = _card(conn, status="review")
        _paused(home)
        res, _spawned = _tick(conn, _plan())
        assert res.placement_waits[tid] == f"pause_hold (ci-box:{MID})", res.placement_waits
        with pytest.raises(kph.PauseHeld):
            kph.refuse_if_held(conn, tid)


def test_kill_switch_restores_the_origin_keyed_hold(home, monkeypatch):
    monkeypatch.setenv(kph.SOFT_ENV, "0")
    with kb.connect_closing() as conn:
        tid = _card(conn)
        review = _card(conn, status="review")
        _paused(home)
        plan = _plan()
        plan.default_remote = True
        res, spawned = _tick(conn, plan)
        assert tid not in {t for t, _ in spawned}
        assert [p["detail"] for p in _pause_waits(conn, tid)][-1] == f"ci-box:{MID}"
        assert res.placement_waits[review] == f"pause_hold (ci-box:{MID})"
        _set(conn, tid, status="ready", claim_lock=None)
        with pytest.raises(kph.PauseHeld):
            kb.claim_task(conn, tid)


@pytest.mark.parametrize("where", [None, "nas-fleet"])
def test_workspace_of_a_directory_elsewhere_is_soft(home, where):
    """Prism ba0152838c77: --workspace-of binds the card to the directory's host, not to the paused one."""
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alpha", body="x")
        if where:
            _ran_on(conn, parent, where)
        tid = _card(conn)
        _set(conn, tid, workspace_of=parent)
        _paused(home)
        assert kph.decide("ci-box", tid, {}, body="do the thing", conn=conn) is None


def test_pre_route_pass_holds_a_continues_card(home):
    """Prism 37ede440ea93: the pre-route pass reads the state need, so origin_route never sees the held card."""
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "continues", {"parent": "t_00000000", "host": "ci-box"})
        _paused(home)
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        assert tid in kph.held_routes([row], {}, conn)
        assert tid not in kph.held_routes([row], {})          # no conn: only a host: pin holds


def test_layer2_refusal_carries_the_bare_manifest_id(home):
    """Prism aa3d4ed90b2c: the ``needs <what>`` suffix is not part of the manifest id."""
    with kb.connect_closing() as conn:
        tid = _card(conn, "host: ci-box\nx")
        _paused(home)
        with pytest.raises(kph.PauseHeld) as exc:
            kb.claim_task(conn, tid)
        assert exc.value.manifest_id == MID, exc.value.manifest_id


@pytest.mark.parametrize("payload", ["{", "[]"])
def test_one_unreadable_need_holds_that_card_not_the_host(home, payload):
    """Outside read P3: a malformed ``continues`` payload holds that card alone, named; the host cache is untouched,
    so a healthy soft card and a healthy pinned card of the same host, later in the SAME pass, decide as usual."""
    with kb.connect_closing() as conn:
        bad = _card(conn)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'continues', ?, 1)",
                         (bad, payload))
        soft = _card(conn)
        pinned = _card(conn, "host: ci-box\nx")
        _paused(home)
        rows = [conn.execute("SELECT * FROM tasks WHERE id=?", (t,)).fetchone() for t in (bad, soft, pinned)]
        cache: dict = {}
        held = kph.held_routes(rows, cache, conn)
        assert held[bad][1].endswith(" needs an unreadable need ("
                                     + ("JSONDecodeError" if payload == "{" else "AttributeError") + "))"), held
        assert soft not in held, held
        assert held[pinned][1] == f"pause_hold (ci-box:{MID} needs the host: pin ci-box)", held
        assert cache.get("ci-box") is not kph._UNREADABLE


def test_hard_need_is_read_once_per_decision(home, monkeypatch):
    """Outside read P8: the dual-held soft path (legacy wait + live fwa hold) evaluates the need once."""
    calls = []
    real = kph.hard_need

    def counting(*a, **kw):
        calls.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(kph, "hard_need", counting)
    with kb.connect_closing() as conn:
        tid = _card(conn)
        _paused(home)
        assert kph.decide("ci-box", tid, {}, body="do the thing", conn=conn) is None
        assert len(calls) == 1, calls
