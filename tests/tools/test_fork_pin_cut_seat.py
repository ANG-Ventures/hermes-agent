"""t_2ee831e7: a fork's first-call pin names the seat of the call its prefix was cut at.

Measured 2026-12-10 22:38 PT (child 20261210_223837_7212b7): the parent's last FINISHED turn was cached on
sub-vps-12; mid-turn the relay moved the parent to sub-vps-19 for quota, and the fork pinned sub-vps-19
(``parent.last_served_by``), which never held the cut: read 16,364 of 557,419. The pin now names the cut
call's seat; a relay that cannot serve it refuses the fork with the existing ``pin_refused`` reason.
"""
from __future__ import annotations

import logging

from tests.tools.test_fork_pin_kept_until_served import PIN, _TAIL, _run_fork, _status_error

CUT_SEAT, LIVE_SEAT = "sub-vps-12", "sub-vps-19"


def _mid_turn_on_another_seat(parent):
    """Last finished turn served on CUT_SEAT; the turn in flight was moved to LIVE_SEAT."""
    parent._current_turn_id = "turn-live"
    parent._blackbox_last_finished_call = {"ts": 1.0, "provider": "claude-alr", "seat": CUT_SEAT,
                                           "model": parent.model, "cached": 559321}
    parent._blackbox_last_call = {"ts": 2.0, "provider": "claude-alr", "seat": LIVE_SEAT,
                                  "model": parent.model, "cached": 560000}
    parent._blackbox_last_call_turn = "turn-live"
    parent.last_served_by = LIVE_SEAT


def _idle_on_one_seat(parent):
    """Not mid-turn: the cut is the latest call, on the seat that served it last."""
    parent._current_turn_id = "turn-next"
    parent._blackbox_last_call = {"ts": 2.0, "provider": "claude-alr", "seat": LIVE_SEAT,
                                  "model": parent.model, "cached": 560000}
    parent._blackbox_last_call_turn = "turn-done"
    parent.last_served_by = LIVE_SEAT


def test_mid_turn_parent_moved_to_another_seat_pins_the_cut_seat(monkeypatch):
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, ["served"], parent_setup=_mid_turn_on_another_seat)
    assert results[0]["status"] == "completed", results[0]
    assert child._fork_parent["seat"] == CUT_SEAT
    assert [h.get(PIN) for h in requests] == [CUT_SEAT]


def test_cut_seat_refused_by_relay_refuses_the_fork_and_never_runs_cold(monkeypatch, caplog):
    err = _status_error(503, headers={"x-relay-error-class": "quota_model"}, message="pool exhausted for this model")
    with caplog.at_level(logging.INFO, logger="tools.delegate_tool"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [err], parent_setup=_mid_turn_on_another_seat)
    assert results[0]["error"] == ("fork refused: the relay refused the parent's seat for the fork "
                                   "(the parent's seat is out of quota for this model)" + _TAIL)
    assert [h.get(PIN) for h in requests] == [CUT_SEAT]   # one request, pinned; no unpinned or LIVE_SEAT retry
    assert fallbacks == []
    assert "boomerang.fork_ineligible reason=pin_refused:quota_model" in caplog.text


def test_parent_not_mid_turn_pins_last_served_as_main(monkeypatch):
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, ["served"], parent_setup=_idle_on_one_seat)
    assert child._fork_parent["seat"] == LIVE_SEAT == parent.last_served_by
    assert [h.get(PIN) for h in requests] == [parent.last_served_by]


def test_no_recorded_cut_seat_pins_last_served_as_main(monkeypatch):
    """No blackbox record of the cut (fresh parent): the pin is ``parent.last_served_by``, as on main."""
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, ["served"])
    assert (child._fork_parent or {}).get("seat") is None
    assert [h.get(PIN) for h in requests] == [parent.last_served_by]
