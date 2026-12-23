"""Fork canary K15: the dispatcher tick says where its wall time went, and pays the live-root walk once.

``var/gate-ticks.jsonl`` gets one line per gateway tick. Its ``steps_ms`` splits the tick: ``gate_build``
(``_tick_body``), ``board_open`` (``_tick_once_for_board``) and every ``dispatch_once`` phase, collected by the
scope ``_tick_once`` opens. Inside that scope ``kanban_db.kanban_home`` walks the live root once, not per call.

RED: drop the ``step``/``add``/``scope`` call in any of those three functions, stop ``dispatch_once`` folding its
steps into the open scope or adding its lock-window phases, or call ``_refuse_nested_non_profile_home`` directly in
``kanban_home``.
"""
from __future__ import annotations

import json

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_tick_steps as kts
from tests.fork_canaries._kanban_dispatcher_rig import one_dispatcher_tick, temp_kanban_home


def test_tick_line_attributes_the_gate_the_board_open_and_the_dispatch_phases(tmp_path, monkeypatch):
    home = temp_kanban_home(tmp_path, monkeypatch)
    one_dispatcher_tick(monkeypatch)

    (raw,) = (home / "var" / "gate-ticks.jsonl").read_text(encoding="utf-8").splitlines()
    line = json.loads(raw)
    steps = line["steps_ms"]
    assert "gate_build" in steps, f"_tick_body does not time the gate build: {steps}"
    assert "demand_scan" in steps, f"_tick_body does not time the demand scan: {steps}"
    assert "board_open" in steps, f"_tick_once_for_board does not time the board open: {steps}"
    # From dispatch_once only: timed steps, then phases of its lock window. ``demand_scan`` is the gateway's own.
    missing = {"pr_gate_prefetch", "tick_hook", "reap", "reclaim_promote"} - steps.keys()
    assert not missing, f"dispatch_once phases {missing} did not reach the gateway line: {steps}"
    assert steps["unattributed"] < line["tick_ms_wall"], "the steps explain none of the tick"


def test_live_root_walk_runs_once_per_tick(tmp_path, monkeypatch):
    temp_kanban_home(tmp_path, monkeypatch)
    walks, homes = [], []
    real_walk, real_final_check = kb._refuse_nested_non_profile_home, kb._refuse_live_kanban_root_in_isolation

    def walk(root):
        if kts.active():
            walks.append(str(root))
        return real_walk(root)

    def final_check(root, what):  # the last statement of every kanban_home() call
        if kts.active() and what == "kanban_home()":
            homes.append(str(root))
        return real_final_check(root, what)

    monkeypatch.setattr(kb, "_refuse_nested_non_profile_home", walk)
    monkeypatch.setattr(kb, "_refuse_live_kanban_root_in_isolation", final_check)
    one_dispatcher_tick(monkeypatch)

    assert len(homes) > 1, "the tick no longer resolves kanban_home(); this canary measures nothing"
    assert len(walks) == 1, f"{len(walks)} live-root walks for {len(homes)} kanban_home() calls in one tick"
