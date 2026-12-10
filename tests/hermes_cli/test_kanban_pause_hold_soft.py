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
        assert res.placement_waits[tid] == f"pause_hold (ci-box:{MID} needs host: pin ci-box)"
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
        assert verdict[0] == "wait" and verdict[1].endswith(" needs host: pin ci-box)"), verdict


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


def test_soft_review_card_is_not_pause_held(home):
    with kb.connect_closing() as conn:
        tid = _card(conn, status="review")
        _paused(home)
        res, _spawned = _tick(conn, _plan())
        assert not res.placement_waits.get(tid, "").startswith(f"pause_hold (ci-box:{MID}"), res.placement_waits
        assert not res.placement_waits.get(tid, "").startswith("pause_hold (ci-box:fwa:"), res.placement_waits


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
