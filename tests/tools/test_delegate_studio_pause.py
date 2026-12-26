"""delegate_task children under the Studio agent pause (t_e48a3549): wait for the pool, never fall back here."""

from __future__ import annotations

import json
import threading
import time

import pytest

from tests.tools.test_delegate_late_completion import _Agent, _clean_registry, fleet_home  # noqa: F401
from tests.tools.test_delegate_pool_placement import _HOST, _child_that_reports, pool  # noqa: F401
from hermes_cli import studio_agent_pause as sap
from tools import delegate_pool_placement as dpp


@pytest.fixture
def paused(pool, monkeypatch):
    marker = sap.marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"reason": "hot", "by": "ace", "at": 0, "until": None}))
    monkeypatch.setattr(dpp, "PAUSE_POLL_S", 0.01)
    monkeypatch.setattr(dpp, "_pager", lambda *a: pytest.fail("a waiting child must not page"))
    return marker


def _full(monkeypatch, passes_until_free=None):
    """The pool answers no_capacity, then (after N asks) grants."""
    asks = []

    def admit(cid, hosts, cancelled=None, skip=()):
        asks.append(cid)
        if passes_until_free is not None and len(asks) > passes_until_free:
            return _HOST, f"rid-{cid}"
        return None, dpp.Refusal("no_capacity", "no lease (no_headroom)")

    monkeypatch.setattr(dpp, "_admit", admit)
    return asks


def _start(placement, **kw):
    out = {}
    t = threading.Thread(target=lambda: out.update(r=dpp.acquire("sa-1", placement, **kw)), daemon=True)
    t.start()
    return t, out


@pytest.mark.parametrize("placement", [None, "pool", "typo"])
def test_child_waits_past_a_full_pool_then_takes_its_lease(paused, monkeypatch, placement):
    asks = _full(monkeypatch, passes_until_free=4)
    said = []
    lease, note, outcome = dpp.acquire("sa-1", placement, on_wait=lambda text, report: said.append((text, report)))
    assert lease is not None and outcome.host == "ace-ai" and "ace-ai" in note
    assert len(asks) == 5
    assert {t for t, _ in said} == {"waiting: Studio paused, pool full"}
    assert [r for _t, r in said] == [True, False, False, False]      # one line per PAUSE_REPORT_S, not per pass
    assert not any(k.startswith("fallback") for k in dpp.counters())
    assert not list(paused.parent.glob(f"{sap.WAITING_DIR_NAME}/*.json"))


def test_a_recording_holds_a_child_the_pool_would_take(paused, pool, monkeypatch):
    monkeypatch.setattr(dpp, "_pager", lambda *a: None)     # a placed child reports "placed again"
    paused.write_text(json.dumps({"reason": "filming", "by": "ace", "at": 0, "until": None, "mode": "recording"}))
    said = []
    t, out = _start("pool", on_wait=lambda text, _r: (said.append(text), len(said) == 3 and paused.unlink()))
    t.join(10)
    assert set(said) == {"waiting: the Studio is recording"} and len(said) == 3
    assert out["r"][0] is not None and len(pool["admit"]) == 1      # placed once the recording ended


def test_studio_child_queues_until_the_file_is_removed(paused, pool):
    t, out = _start(dpp.PLACEMENT_STUDIO)
    deadline = time.monotonic() + 10
    while not list(paused.parent.glob(f"{sap.WAITING_DIR_NAME}/*.json")) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert t.is_alive() and pool["admit"] == []
    paused.unlink()
    t.join(10)
    lease, note, outcome = out["r"]
    assert (lease, note) == (None, None) and outcome.requested is False


def test_knob_off_waits_for_the_resume_instead_of_running_here(paused, pool, monkeypatch):
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    said = []
    t, out = _start(None, on_wait=lambda text, _r: (said.append(text), len(said) == 3 and paused.unlink()))
    t.join(10)
    assert out["r"][0] is None and "no pool host (knob_off)" in said[0] and pool["admit"] == []


def test_cancel_ends_the_wait(paused, monkeypatch):
    _full(monkeypatch)
    lease, _note, outcome = dpp.acquire("sa-1", None, cancelled=lambda: True)
    assert lease is None and outcome.reason == "cancelled"


def test_child_of_a_parent_already_on_a_pool_host_is_not_held(paused, monkeypatch):
    monkeypatch.setattr(dpp, "_unplaced_host", lambda: "192.0.2.16")
    assert dpp.acquire("sa-1", None)[:2] == (None, None)


def test_a_recording_holds_the_child_of_a_parent_on_a_pool_host_until_it_ends(paused, pool, monkeypatch):
    """The parent's commands run on a pool host, its loop and its child's loop run here."""
    monkeypatch.setattr(dpp, "_unplaced_host", lambda: "192.0.2.16")
    rec = {"reason": "filming", "by": "ace", "at": 0, "until": None, "mode": "recording"}
    paused.write_text(json.dumps(rec))
    label = dpp.dispatch_label(None)
    said = []

    def on_wait(text, _r):
        said.append(text)
        if len(said) == 3:      # a manual pause takes over: it never holds this child
            paused.write_text(json.dumps({**rec, "mode": "manual"}))

    t, out = _start(None, on_wait=on_wait)
    t.join(10)
    assert said == ["waiting: the Studio is recording"] * 3
    assert out["r"][:2] == (None, None) and pool["admit"] == []
    assert "recording" in label


def test_unreadable_file_starts_the_child_here(paused, pool):
    paused.write_text("{")
    assert dpp.acquire("sa-1", None)[:2] == (None, None) and pool["admit"] == []


def test_run_single_child_keeps_the_waiting_child_alive_and_runs_it_on_the_pool(fleet_home, paused, monkeypatch):
    """The real run path: the child touches its own activity while it waits, so no stale monitor ends it."""
    import agent.subagents.spawn as dt
    marker = sap.marker_path()      # fleet_home may have moved the root
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"reason": "hot", "by": "ace", "at": 0, "until": None}))
    _full(monkeypatch, passes_until_free=2)
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0", parent=parent, behavior=_child_that_reports({}))
    touched = []
    child._touch_activity = lambda desc, **_kw: touched.append(desc)
    entry = dt._run_single_child(0, "goal", child, parent)
    assert entry["status"] == "completed", entry
    assert child._placement_label == "ace-ai (pool)"
    assert touched[:2] == ["waiting: Studio paused, pool full"] * 2


def test_dispatch_labels_say_what_the_child_waits_for(paused):
    assert "waits for a pool host" in dpp.dispatch_label(None)
    assert "starts on resume" in dpp.dispatch_label("studio")
    paused.unlink()
    assert dpp.dispatch_label("studio").endswith("(not requested)")
