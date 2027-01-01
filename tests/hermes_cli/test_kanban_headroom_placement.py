"""Kanban pool picks through the ONE placement scorer (card t_d6ce856e).

``SpilloverPlan.take()`` asks the vendored ``placement.choose()`` when
``<root>/config/fleet-hosts.json`` is present: headroom gate -> Job overrides
-> ci-box first under its physical cores -> most headroom. The probe seam is a
fake ssh runner answering the real probe command; nothing opens a connection
and the real spawn raises.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import kanban_gate_tick as kgt
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_headroom as kh
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli.fleet_placement import placement
from hermes_cli import allocation_policy as pp

POLICY = pp.PlacementPolicy()
T0 = 1_791_850_000.0
HOSTS = ("ci-box", "ace-ai", "ace-media")


def _dead_pid() -> int:
    """A pid no live process owns. A fixed fake pid (4242) is a real process on some hosts
    (dnsmasq on ace-ai), so ``complete_task`` saw a live worker claim and raised LiveClaimError."""
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


FAKE_PID = _dead_pid()

# The #3945 table, trimmed to what the scorer reads.
TABLE = {
    "schema": 1, "default_first": "ci-box", "saturate_to": 1.0,
    "footprints": {"kanban": {"ram_gb": 3, "threads": 2}},
    "hosts": {
        "ci-box": {"cores": 128, "threads": 256, "mem_total_gb": 220, "mem_reserve_gb": 40,
                   "cores_reserve": 16, "consumers": {"kanban": {"slots": 24}}, "clock_mhz": 3207,
                   "aliases": ["ci"]},
        "ace-media": {"cores": 24, "threads": 32, "mem_total_gb": 94, "mem_reserve_gb": 16,
                      "cores_reserve": 4, "consumers": {"kanban": {"slots": 4}}, "clock_mhz": 6000},
        "ace-ai": {"cores": 16, "threads": 32, "mem_total_gb": 121, "mem_reserve_gb": 24,
                   "cores_reserve": 4, "consumers": {"kanban": {"slots": 4}}, "clock_mhz": 5756},
    },
}


class Fleet:
    """Per-host probe answers: load1/load5, remote clock, host-pressure.json."""

    def __init__(self):
        self.now = {h: T0 for h in HOSTS}
        self.load = {"ci-box": 40.0, "ace-ai": 3.8, "ace-media": 6.6}
        self.mem = {"ci-box": 181.0, "ace-ai": 75.0, "ace-media": 77.0}
        self.age = {h: 5.0 for h in HOSTS}

    def text(self, h):
        return json.dumps({"host": h, "at": self.now[h] - self.age[h], "load_ratio": 0.1, "band": {"kanban": "ok"},
                           "mem_available_gb": self.mem[h], "psi_cpu_some10": 1.0, "psi_mem_some10": 0.0})

    def runner(self, argv, **kw):
        h = argv[-2].split("@", 1)[1]
        out = (f"{self.load[h]:.2f} {self.load[h]:.2f} 1.00 1/100 1\n32\n{int(self.now[h])}\n"
               f"{self.text(h)}\n")
        return SimpleNamespace(returncode=0, stdout=out)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("PLACEMENT_HOME", raising=False)
    monkeypatch.delenv("ALLOCATION_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    monkeypatch.setattr(kbd, "_default_spawn", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("real spawn")))
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    (home / "profiles" / "alpha").mkdir(parents=True)
    fleet = home / "fleet"
    fleet.mkdir()
    (fleet / kwp.ROLES_FILE).write_text(json.dumps({"schema": 1, "hosts": {
        h: {"roles": {"kanban-worker": {"slots": 24}}, "state": "active"} for h in HOSTS}}), encoding="utf-8")
    # The sidecar order deliberately puts ci-box LAST: the scorer must not read it as an order.
    (fleet / kwp.SIDECAR_FILE).write_text(json.dumps({
        "schema": 1, "ssh_user": "ace", "ssh_identity": "/k/worker", "priority": ["ace-ai", "ace-media", "ci-box"],
        "profiles": ["alpha"], "hosts": {h: {"enabled": True, "absence": "optional"} for h in HOSTS}}),
        encoding="utf-8")
    (home / "config").mkdir()
    (home / "config" / "fleet-hosts.json").write_text(json.dumps(TABLE), encoding="utf-8")
    return home


def _plan(home, fleet, *, now=T0):
    gate = SimpleNamespace(band="spilling", spill_reason="load", remote_allowed=True, pool=None, cost=2.0)
    b = kgt.GateTickBuilder(gate, fleet_dir=lambda: home / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=lambda board=None: None,
                            probe=lambda h: kwp.probe_host(h, runner=fleet.runner,
                                                           pressure_path=POLICY.pressure_path))
    plan = b.plan_pool([], {})
    assert plan is not None and plan.signal.placement_table is not None
    plan.signal.clock = lambda: now
    return plan


def _row(plan, name):
    return {r.host: r for r in plan.last_decision.rows}[name]


# -- the five verify cases ---------------------------------------------------

def test_three_hosts_ok_default_first_under_cores_is_taken(home):
    plan = _plan(home, Fleet())
    assert plan.take("alpha").name == "ci-box"
    assert plan.last_decision.rule == "default_first"
    assert all(r.eligible for r in plan.last_decision.rows)


def test_default_first_at_cores_falls_to_most_headroom(home):
    f = Fleet()
    f.load["ci-box"] = 127.0      # 127 + 2 threads > 128 physical cores: past its comfortable ceiling
    f.mem["ci-box"] = 100.0       # still eligible (100 - 40 - 3 = 57 GB) but no longer the best fraction
    plan = _plan(home, f)
    host = plan.take("alpha").name
    d = plan.last_decision
    assert d.rule == "headroom"
    best = max((r for r in d.rows if r.eligible), key=lambda r: r.score)
    assert host == best.host and host != "ci-box"


def test_continuity_beats_the_default(home):
    plan = _plan(home, Fleet())
    assert plan.take("alpha", job=placement.Job(continuity="ace-media")).name == "ace-media"
    assert plan.last_decision.rule == "continuity"


def test_stale_host_is_closed(home):
    f = Fleet()
    f.age["ace-ai"] = 600.0
    plan = _plan(home, f)
    assert plan.slots["ace-ai"] == 0
    # Even asked for by affinity, a stale host is never picked: the gate wins.
    host = plan.take("alpha", job=placement.Job(affinity="ace-ai")).name
    assert host != "ace-ai"
    r = _row(plan, "ace-ai")
    assert not r.eligible and r.reason.startswith("closed:stale")


def test_twenty_takes_in_one_tick_see_twenty_headrooms(home):
    plan = _plan(home, Fleet())
    seen = []
    for _ in range(20):
        assert plan.take("alpha").name == "ci-box"
        seen.append(_row(plan, "ci-box").mem_gb)
    assert len(set(seen)) == 20 and seen == sorted(seen, reverse=True)
    assert seen[0] - seen[-1] == pytest.approx(19 * TABLE["footprints"]["kanban"]["ram_gb"])


# -- wiring: dispatch, reservation ledger, release, the old ladder ----------

def test_sidecar_priority_order_is_not_the_pick(home):
    """ci-box is LAST in the sidecar list and still wins by default_first."""
    plan = _plan(home, Fleet())
    assert list(plan.hosts)[0] != "ci-box"
    assert plan.take("alpha").name == "ci-box"


def test_no_table_keeps_the_band_pick(home):
    (home / "config" / "fleet-hosts.json").unlink()
    gate = SimpleNamespace(band="spilling", spill_reason="load", remote_allowed=True, pool=None, cost=2.0)
    f = Fleet()
    b = kgt.GateTickBuilder(gate, fleet_dir=lambda: home / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=lambda board=None: None,
                            probe=lambda h: kwp.probe_host(h, runner=f.runner, pressure_path=POLICY.pressure_path))
    plan = b.plan_pool([], {})
    assert plan.signal.placement_table is None
    assert plan.take("alpha") is not None and plan.last_decision is None


def test_dispatch_reserves_each_spawn_and_run_end_releases_it(home):
    plan = _plan(home, Fleet(), now=__import__("time").time())
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement.name if placement else None))
        return FAKE_PID

    with kb.connect_closing() as conn:
        ids = [kb.create_task(conn, title=f"c{i}", assignee="alpha") for i in range(3)]
        kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=64, spawn_paused=None, spawn_limit=0,
                          spillover=plan, reconcile_orphans=False)
    assert sorted(spawned) == sorted((i, "ci-box") for i in ids)
    ledger = home / placement.RESERVATIONS_REL
    rows = json.loads(ledger.read_text(encoding="utf-8"))["rows"]
    assert sorted(r["job_id"] for r in rows) == sorted(ids) and {r["host"] for r in rows} == {"ci-box"}
    assert placement.live_reservations(ledger)["ci-box"].ram_gb == 9
    with kb.connect_closing() as conn:
        ev = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'worker_allocated'",
                          (ids[0],)).fetchone()
        payload = json.loads(ev[0])
        assert payload[kh.RESERVATION_KEY] in {r["id"] for r in rows} and payload["rule"] == "default_first"
        assert kb.complete_task(conn, ids[0], summary="done")
    left = json.loads(ledger.read_text(encoding="utf-8"))["rows"]
    assert sorted(r["job_id"] for r in left) == sorted(ids[1:])
    # The next tick's pick subtracts the two live promises.
    plan2 = _plan(home, Fleet(), now=__import__("time").time())
    plan2.take("alpha")
    assert _row(plan2, "ci-box").reserved_gb == 6


def test_continuity_from_previous_placed_run(home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", priority=0)
        kb._append_event(conn, tid, kwp.PLACED_EVENT, {"host": "ace-media"})
        row = conn.execute("SELECT id, priority FROM tasks WHERE id = ?", (tid,)).fetchone()
        job = kh.job_for_row(conn, row)
    assert job.continuity == "ace-media" and job.priority is None
    assert kh.job_priority(100) == 0 and kh.job_priority(95) == 1 and kh.job_priority(80) is None


class UtilFleet(Fleet):
    """Fleet whose host-pressure.json carries the utilization row (scripts/host-pressure.py fields)."""

    def text(self, h):
        doc = json.loads(super().text(h))
        doc.update({"os": "linux", "ncpu": 32, "cpu_busy": 0.30, "psi_io_some10": 0.5})
        return json.dumps(doc)


def test_utilization_take_places_on_a_measured_pool_host(home):
    """Prism a864560114d1 / e65f40aa5a69 / 14062df79154: under ``kanban.admission: utilization`` the probe's
    pressure row reaches the Sample (ncpu, cpu_busy, psi_io_some10, os), so a real take() places remotely
    instead of closing every host ``unmeasured:ncpu``."""
    (home / "config.yaml").write_text("kanban:\n  admission: utilization\n", encoding="utf-8")
    assert placement.admission_mode() == "utilization"
    plan = _plan(home, UtilFleet())
    host = plan.take("alpha")
    rows = {r.host: r for r in plan.last_decision.rows}
    assert host is not None, {h: r.reason for h, r in rows.items()}
    assert all("unmeasured" not in r.reason for r in rows.values()), {h: r.reason for h, r in rows.items()}
    picked = rows[host.name]
    assert picked.eligible and picked.cpu_busy == 0.30 and picked.need is not None
    s = kh.sample_from_detail(plan.detail[host.name])
    assert (s.ncpu, s.cpu_busy, s.psi_io_some10, s.os) == (32, 0.30, 0.5, "linux")


# -- vendored copy stays the canonical scorer -------------------------------

def test_vendored_placement_matches_canonical():
    """Cross-repo contract: the vendored module is a BYTE copy of hermes-home's
    scripts/lib/placement.py at the ref VENDORED.json pins (t_29403e19; fork-side differences live in
    hermes_cli/fleet_placement/__init__.py). PLACEMENT_CANONICAL names that file; CI's tests.yml
    reads it from the runners' hermes-home mirror at the pinned ref (t_77aa2e0e), so every runner
    gives the same verdict and a hermes-home merge cannot redden this repo. Where it cannot,
    PLACEMENT_CANONICAL_SKIP says why and the test skips with that reason; the sha256 pin and its
    max_age_days are checked everywhere (test_fleet_placement_vendored.py)."""
    # The suite's home-io guard forbids reading the real ~/.hermes, so the canonical
    # file is named explicitly: PLACEMENT_CANONICAL=<hermes-home>/scripts/lib/placement.py.
    env = os.environ.get("PLACEMENT_CANONICAL")
    if not env:
        pytest.skip("PLACEMENT_CANONICAL not set: "
                    + (os.environ.get("PLACEMENT_CANONICAL_SKIP") or "no hermes-home checkout to cross-read"))
    ref = os.environ.get("PLACEMENT_CANONICAL_REF") or "the named canonical file"
    assert Path(placement.__file__).read_bytes() == Path(env).read_bytes(), (
        f"hermes_cli/fleet_placement/placement.py differs from hermes-home {ref}: re-vendor and update VENDORED.json")


# -- Prism round 1 on #1941 --------------------------------------------------

def test_pool_alias_maps_back_to_the_pool_host(home):
    """Pool id ``ci`` vs table id ``ci-box`` (alias ``ci``): the pick lands on the
    pool host ``ci`` and decrements ITS slots (Prism 5c776514232a)."""
    roles = json.loads((home / "fleet" / kwp.ROLES_FILE).read_text(encoding="utf-8"))
    roles["hosts"]["ci"] = roles["hosts"].pop("ci-box")
    (home / "fleet" / kwp.ROLES_FILE).write_text(json.dumps(roles), encoding="utf-8")
    side = json.loads((home / "fleet" / kwp.SIDECAR_FILE).read_text(encoding="utf-8"))
    side["priority"] = ["ace-ai", "ace-media", "ci"]
    side["hosts"]["ci"] = side["hosts"].pop("ci-box")
    (home / "fleet" / kwp.SIDECAR_FILE).write_text(json.dumps(side), encoding="utf-8")
    f = Fleet()
    f.runner_orig = f.runner

    def runner(argv, **kw):
        if argv[-2].endswith("@ci"):
            argv = [*argv[:-2], argv[-2] + "-box", argv[-1]]
        return f.runner_orig(argv, **kw)
    f.runner = runner
    plan = _plan(home, f)
    before = plan.slots["ci"]
    assert plan.take("alpha").name == "ci"
    assert plan.last_decision.host == "ci-box" and plan.slots["ci"] == before - 1


def test_alias_and_canonical_reservations_are_summed(home):
    """Ledger rows under ``ci`` and ``ci-box`` both count (Prism e182ebcf98ea)."""
    import time as _t
    now = _t.time()
    ledger = home / placement.RESERVATIONS_REL
    placement.reserve("ci", "kanban", placement.Footprint(10.0, 1.0), ttl_s=600, path=ledger, now=now,
                      admissions_path=ledger.parent / "admissions.jsonl")
    placement.reserve("ci-box", "kanban", placement.Footprint(5.0, 1.0), ttl_s=600, path=ledger, now=now,
                      admissions_path=ledger.parent / "admissions.jsonl")
    plan = _plan(home, Fleet(), now=now)
    plan.take("alpha", job_id="t_x")
    assert _row(plan, "ci-box").reserved_gb == 15


def test_unreadable_ledger_refuses_and_is_never_overwritten(home):
    """A corrupt ledger is not 'no promises' (Prism 5c1d070683d7): take() refuses
    and reserve() leaves the bytes alone."""
    ledger = home / placement.RESERVATIONS_REL
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("{not json", encoding="utf-8")
    plan = _plan(home, Fleet())
    assert plan.take("alpha", job_id="t_x") is None and "LedgerError" in plan.refusal
    assert ledger.read_text(encoding="utf-8") == "{not json"


def test_retired_exclusions_file_neither_closes_a_host_nor_refuses(home):
    """hermes-home #11416 (FWA B5-P3) retired var/placement/exclusions.json: a fleet pause closes a host through its
    fwa fence hold (kanban_pause_hold for this dispatcher). A live row in the old file no longer closes its host,
    and an unreadable file no longer refuses the pick."""
    x = home / "var" / "placement" / "exclusions.json"
    x.parent.mkdir(parents=True, exist_ok=True)
    x.write_text(json.dumps({"hosts": {"ci": {"until": T0 + 600, "reason": "drain"}}}), encoding="utf-8")
    plan = _plan(home, Fleet())
    assert plan.take("alpha").name == "ci-box"
    x.write_text("{oops", encoding="utf-8")
    plan = _plan(home, Fleet())
    assert plan.take("alpha").name == "ci-box"


def test_take_reserves_before_launch_and_a_failed_spawn_refunds(home):
    """take() writes the reservation under the ledger lock BEFORE launch, so a
    second planner (another board) sees it; release() refunds it (Prism
    e35e13b216d4 / 62f48e3043e0)."""
    import time as _t
    now = _t.time()
    a = _plan(home, Fleet(), now=now)
    b = _plan(home, Fleet(), now=now)
    ledger = home / placement.RESERVATIONS_REL
    host = a.take("alpha", job=placement.Job(), job_id="t_a")
    assert host.name == "ci-box" and a.last_reservation
    assert [r["job_id"] for r in json.loads(ledger.read_text(encoding="utf-8"))["rows"]] == ["t_a"]
    b.take("alpha", job=placement.Job(), job_id="t_b")
    assert _row(b, "ci-box").reserved_gb == 3   # b saw a's promise without sharing a's plan
    a.release(host)                              # a's spawn failed: refund
    assert [r["job_id"] for r in json.loads(ledger.read_text(encoding="utf-8"))["rows"]] == ["t_b"]


def test_dry_run_take_never_writes_the_ledger(home):
    plan = _plan(home, Fleet())
    plan.dry_run = True
    for _ in range(3):
        assert plan.take("alpha", job=placement.Job(), job_id="t_x").name == "ci-box"
    assert not (home / placement.RESERVATIONS_REL).exists()
    assert _row(plan, "ci-box").reserved_gb == 6  # in-memory takes still count


@pytest.mark.parametrize("row", [{"host": "ci-box", "until": "9999999999"}, {"until": 9999999999}, "x"])
def test_malformed_ledger_row_refuses_and_survives(home, row):
    """A row placement.live_reservations would silently drop (non-numeric until,
    no host) refuses the pick and is never pruned (Prism r2 17b487c4d74d)."""
    ledger = home / placement.RESERVATIONS_REL
    ledger.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"schema": 1, "rows": [row]})
    ledger.write_text(body, encoding="utf-8")
    plan = _plan(home, Fleet())
    assert plan.take("alpha", job_id="t_x") is None and "LedgerError" in plan.refusal
    assert ledger.read_text(encoding="utf-8") == body


# -- Apollo changes-requested on #1941: the kanban-glue P1s ------------------

def _ledger_rows(home):
    p = home / placement.RESERVATIONS_REL
    return json.loads(p.read_text(encoding="utf-8"))["rows"] if p.exists() else []


def test_pinned_take_books_the_ledger_and_the_next_admit_sees_it(home):
    """A pin keeps precedence but its footprint is a ledger row, so the next
    unpinned admit (and other boards) subtract it (Prism 4609a040ad20 /
    b8c13f6c2e7a / 9b1349450aff)."""
    import time as _t
    now = _t.time()
    plan = _plan(home, Fleet(), now=now)
    assert plan.take("alpha", pin="ace-media", job_id="t_pin").name == "ace-media"
    rows = _ledger_rows(home)
    assert [(r["host"], r["job_id"]) for r in rows] == [("ace-media", "t_pin")] and plan.last_reservation == rows[0]["id"]
    plan.take("alpha", job=placement.Job(continuity="ace-media"), job_id="t_next")
    assert _row(plan, "ace-media").reserved_gb == 3   # the pin's 3 GB, read from the ledger
    other = _plan(home, Fleet(), now=now)            # another board's plan
    other.take("alpha", job=placement.Job(continuity="ace-media"), job_id="t_other")
    assert _row(other, "ace-media").reserved_gb == 6


def test_failed_pin_refunds_only_its_own_reservation(home):
    """Unpinned take succeeds on ci-box, then a pinned take on ci-box fails to
    spawn: the refund releases the PIN's row, never the live worker's (Prism
    b711acd04da4)."""
    import time as _t
    plan = _plan(home, Fleet(), now=_t.time())
    host = plan.take("alpha", job=placement.Job(), job_id="t_live")
    assert host.name == "ci-box"
    pinned = plan.take("alpha", pin="ci-box", job_id="t_pin")
    pin_rid = plan.last_reservation
    plan.release(pinned, pin_rid)
    assert [r["job_id"] for r in _ledger_rows(home)] == ["t_live"]
    # Without the id, the newest take on the host is the one refunded.
    plan.take("alpha", pin="ci-box", job_id="t_pin2")
    plan.release(pinned)
    assert [r["job_id"] for r in _ledger_rows(home)] == ["t_live"]


def test_dry_run_copy_does_not_double_count_real_takes(home):
    """A dry-run dispatch over a plan that already admitted for real must not add
    those takes on top of the ledger rows they wrote (Prism 08bbc332020f /
    32dbcfc15ac3)."""
    import dataclasses as _dc
    import time as _t
    plan = _plan(home, Fleet(), now=_t.time())
    plan.take("alpha", job=placement.Job(), job_id="t_a")
    plan.take("alpha", pin="ci-box", job_id="t_b")
    dry = _dc.replace(plan, slots=dict(plan.slots), taken=dict(plan.taken), dry_run=True, _rids={},
                      _simulated=dict(plan._simulated))
    dry.take("alpha", job=placement.Job(), job_id="t_dry")
    assert _row(dry, "ci-box").reserved_gb == 6        # the two real rows, once each
    dry.take("alpha", job=placement.Job(), job_id="t_dry2")
    assert _row(dry, "ci-box").reserved_gb == 9        # + the first simulated take
    assert len(_ledger_rows(home)) == 2


def test_run_end_releases_only_after_commit(home):
    """_end_run inside a transaction that rolls back keeps the reservation; the
    committed end releases it (Prism 441fe743030f)."""
    import time as _t
    from hermes_cli import kanban_db_connect as kdc
    plan = _plan(home, Fleet(), now=_t.time())
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: FAKE_PID, max_spawn=8, spawn_paused=None, spawn_limit=0,
                          spillover=plan, reconcile_orphans=False)
        assert [r["job_id"] for r in _ledger_rows(home)] == [tid]
        with pytest.raises(RuntimeError, match="boom"):
            with kdc.write_txn(conn):
                kb._end_run(conn, tid, outcome="completed")
                raise RuntimeError("boom")
        assert [r["job_id"] for r in _ledger_rows(home)] == [tid]   # rolled back: promise kept
        assert conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0] is not None
        with kdc.write_txn(conn):
            kb._end_run(conn, tid, outcome="completed")
            assert [r["job_id"] for r in _ledger_rows(home)] == [tid]  # not before COMMIT
        assert _ledger_rows(home) == []


@pytest.mark.parametrize("bad", [{"ram_gb": -8}, {"threads": "x"}])
def test_negative_or_non_numeric_reservation_quantity_refuses(home, bad):
    """A live -8 GB row would cancel a real 10 GB promise in the sum; a
    non-numeric one must be a PlacementError the take handles, not a crash
    (Prism 67cb39a5da3b)."""
    import time as _t
    now = _t.time()
    good = {"id": "a", "host": "ci-box", "consumer": "kanban", "ram_gb": 10, "threads": 1, "until": now + 600}
    ledger = home / placement.RESERVATIONS_REL
    ledger.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"schema": 1, "rows": [good, {**good, "id": "b", **bad}]})
    ledger.write_text(body, encoding="utf-8")
    plan = _plan(home, Fleet(), now=now)
    assert plan.take("alpha", job_id="t_x") is None and "LedgerError" in plan.refusal
    assert ledger.read_text(encoding="utf-8") == body



def test_refund_with_unknown_reservation_is_a_noop(home):
    """A refund naming a reservation this plan no longer holds (a double
    refund) frees nothing: neither the newest live row nor a slot (Prism
    8b0ce035f2c1)."""
    import time as _t
    plan = _plan(home, Fleet(), now=_t.time())
    first = plan.take("alpha", job=placement.Job(), job_id="t_first")
    first_rid = plan.last_reservation
    plan.take("alpha", job=placement.Job(), job_id="t_live")
    plan.release(first, first_rid)
    assert [r["job_id"] for r in _ledger_rows(home)] == ["t_live"]
    slots = dict(plan.slots)
    plan.release(first, first_rid)                       # the same refund again
    assert [r["job_id"] for r in _ledger_rows(home)] == ["t_live"]
    assert plan.slots == slots
    plan.release(first, "not-a-rid")
    assert [r["job_id"] for r in _ledger_rows(home)] == ["t_live"] and plan.slots == slots


def test_live_run_reservation_is_renewed_past_the_admission_ttl(home):
    """A pool run longer than RESERVE_TTL_S stays counted: the tick renews its
    row while the run is live (Prism 6c6c0c765a1a); an ended run's row is not
    renewed, and a row that lapsed under a live run is reported as a leak."""
    import time as _t
    now = _t.time()
    plan = _plan(home, Fleet(), now=now)
    with kb.connect_closing() as conn:
        ids = [kb.create_task(conn, title=f"c{i}", assignee="alpha") for i in range(2)]
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: FAKE_PID, max_spawn=8, spawn_paused=None, spawn_limit=0,
                          spillover=plan, reconcile_orphans=False)
    ledger = home / placement.RESERVATIONS_REL
    assert sorted(r["job_id"] for r in _ledger_rows(home)) == sorted(ids)
    gate = SimpleNamespace(band="spilling", spill_reason="load", remote_allowed=True, pool=None, cost=2.0)
    b = kgt.GateTickBuilder(gate, fleet_dir=lambda: home / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=lambda board=None: kb.connect(board=board))
    boards = [{"slug": "default"}]
    b._boards = boards
    later = now + kh.RESERVE_TTL_S - 60                  # one minute before the admission TTL
    assert b.renew_reservations(now=later) == {"renewed": 2, "lapsed": 0, "reaped": 0}
    past = now + kh.RESERVE_TTL_S + 600                  # well past the original TTL
    assert set(placement.live_reservations(ledger, now=past)) == {"ci-box"}
    assert placement.live_admissions("kanban", ledger, now=past)["ci-box"] == 2
    assert b.renew_reservations(now=later + 1) is None   # not due yet
    # Without renewal both rows would lapse; a lapsed row of a live run is a leak.
    with kb.connect_closing() as conn:
        assert kb.complete_task(conn, ids[0], summary="done")
    far = later + 2 * kh.RESERVE_TTL_S
    # ... and that lapsed row is pruned on the same pass, ledgered once as ``expired`` (allocation 2.3)
    assert b.renew_reservations(now=far) == {"renewed": 0, "lapsed": 1, "reaped": 0}
    adm = [json.loads(x) for x in (ledger.parent / placement.ADMISSIONS_REL.name).read_text(
        encoding="utf-8").splitlines()]
    assert [r["job_id"] for r in adm if r["decision"] == "expired"] == [ids[1]]
    assert not _ledger_rows(home)


def test_a_held_ledger_lock_does_not_stop_the_tick_from_building(home, monkeypatch, caplog):
    """The renewal ahead of dispatch gives up on a held ledger lock after one bounded wait, whatever the number of
    leases, and says so; it stays due, so the tick's end renews and reaps once the lock is free. The early pass
    never reaps: ``placement.reap`` waits for the lock without a limit (Prism 963c196ad45e)."""
    import threading
    import time as _t
    now = _t.time()
    plan = _plan(home, Fleet(), now=now)
    with kb.connect_closing() as conn:
        for i in range(3):
            kb.create_task(conn, title=f"c{i}", assignee="alpha")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: FAKE_PID, max_spawn=8, spawn_paused=None, spawn_limit=0,
                          spillover=plan, reconcile_orphans=False)
    monkeypatch.setattr(kgt, "PRE_DISPATCH_GIVE_UP_S", 0.2, raising=False)
    b = kgt.GateTickBuilder(SimpleNamespace(), fleet_dir=lambda: home / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=lambda board=None: kb.connect(board=board))
    built = threading.Event()
    monkeypatch.setattr(b, "build", lambda boards: built.set())
    tick = threading.Thread(target=b.open_tick, args=([{"slug": "default"}],), daemon=True)
    with placement._locked(home / placement.RESERVATIONS_REL):
        tick.start()
        ran_under_the_held_lock = built.wait(10)
    tick.join(30)
    assert ran_under_the_held_lock
    assert caplog.text.count("held past") == 1 and "renewal before dispatch skipped" in caplog.text   # one row tried
    assert b.renew_reservations() == {"renewed": 3, "lapsed": 0, "reaped": 0}


def test_an_early_renewal_leaves_the_reaping_to_the_ticks_end(home, monkeypatch):
    b = kgt.GateTickBuilder(SimpleNamespace(), fleet_dir=lambda: home / "fleet", kanban_cfg=lambda: {},
                            ledger=lambda boards: {}, connect=lambda board=None: kb.connect(board=board))
    monkeypatch.setattr(b, "build", lambda boards: None)
    reaps: list = []
    monkeypatch.setattr(placement, "reap", lambda **kw: reaps.append(kw) or 4)
    b.open_tick([{"slug": "default"}])
    assert reaps == []
    assert b.renew_reservations() == {"renewed": 0, "lapsed": 0, "reaped": 4}
    assert b.renew_reservations() is None                # neither is due again yet


def test_diagnostics_slot_count_reads_the_ledger_with_a_fixed_live_snapshot(home):
    """With placement_live set (pick_rung's snapshot) the slot cap still counts
    the ledger's live rows, so --placement agrees with admit() (Prism
    404998a66d0e)."""
    import time as _t
    now = _t.time()
    table = json.loads(json.dumps(TABLE))
    table["hosts"]["ci-box"]["consumers"]["kanban"]["slots"] = 1
    (home / "config" / "fleet-hosts.json").write_text(json.dumps(table), encoding="utf-8")
    placement.reserve("ci-box", "kanban", placement.Footprint(3, 2), ttl_s=600,
                      path=home / placement.RESERVATIONS_REL, now=now)
    plan = _plan(home, Fleet(), now=now)
    plan.signal.placement_live = {}                      # a snapshot taken before that row
    plan.dry_run = True
    plan.take("alpha", job=placement.Job())
    assert not _row(plan, "ci-box").eligible


def test_on_commit_never_outlives_an_unmanaged_transaction(home):
    """A callback queued inside a transaction write_txn did not open (ended by
    conn.rollback()) never fires on a later, unrelated commit (Prism
    907d56fc45e5)."""
    from hermes_cli import kanban_db_connect as kdc
    fired = []
    with kb.connect_closing() as conn:
        conn.execute("BEGIN")
        with kdc.write_txn(conn, allow_nested=True):
            kdc.on_commit(conn, lambda: fired.append("stale"))
        conn.rollback()
        with kdc.write_txn(conn):
            kdc.on_commit(conn, lambda: fired.append("ok"))
        assert fired == ["ok"]
        assert id(conn) not in kdc._POST_COMMIT


# -- Prism 83b0c929b421: a non-finite clock never reaches the ledger ---------

_BAD_CLOCKS = [float("nan"), float("inf"), float("-inf")]


@pytest.mark.parametrize("bad", _BAD_CLOCKS)
@pytest.mark.parametrize("call", ["release", "renew", "reserve", "live_reservations", "live_admissions"])
def test_non_finite_now_is_refused_and_the_ledger_survives(tmp_path, monkeypatch, call, bad):
    """``release(now=nan)`` read every row as expired and rewrote the ledger
    EMPTY, even for an unknown id; the same clock made live rows vanish from
    every reader. Any non-finite ``now`` is refused before the ledger is read,
    and the file is byte-identical afterwards."""
    monkeypatch.setenv("ALLOCATION_HOME", str(tmp_path))   # a ledger lives under its fleet root (hermes-home #9789)
    led = tmp_path / "r.json"
    rid = placement.reserve("ci-box", "kanban", placement.Footprint(3, 2), ttl_s=600, path=led, now=T0,
                            admissions_path=tmp_path / "a.jsonl")
    before = led.read_bytes()
    calls = {
        "release": lambda: placement.release("unknown", path=led, now=bad),
        "renew": lambda: placement.renew(rid, ttl_s=600, path=led, now=bad),
        "reserve": lambda: placement.reserve("ci-box", "kanban", placement.Footprint(3, 2), ttl_s=600,
                                             path=led, now=bad, admissions_path=tmp_path / "a.jsonl"),
        "live_reservations": lambda: placement.live_reservations(led, now=bad),
        "live_admissions": lambda: placement.live_admissions("kanban", led, now=bad),
    }
    with pytest.raises(placement.PlacementError, match="now must be a finite"):
        calls[call]()
    assert led.read_bytes() == before
    assert placement.live_admissions("kanban", led, now=T0 + 1) == {"ci-box": 1}


@pytest.mark.parametrize("bad", _BAD_CLOCKS)
def test_non_finite_now_or_stale_after_is_refused_by_choose(tmp_path, bad):
    """``until > nan`` is False: a non-finite clock fails open, so choose() refuses it (same class)."""
    (tmp_path / "hosts.json").write_text(json.dumps(TABLE), encoding="utf-8")
    table = placement.load_hosts(tmp_path / "hosts.json")
    with pytest.raises(placement.PlacementError, match="now must be a finite"):
        placement.choose(table, "kanban", {}, now=bad)
    with pytest.raises(placement.PlacementError, match="stale_after_s"):
        placement.choose(table, "kanban", {}, now=T0, stale_after_s=bad)


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_clock_never_reads_a_stale_sample_as_fresh(bad):
    """``age > stale`` is False for a NaN age or a NaN threshold: a 10-minute-old
    pressure row came back ``fresh`` (same class: a non-finite clock fails open)."""
    doc = {"at": T0 - 600, "hosts": {"ci-box": {"at": T0 - 600, "age_s": 0, "load1": 1.0, "load5": 1.0,
                                                "mem_available_gb": 100.0, "psi_cpu_some10": 0.0,
                                                "psi_mem_some10": 0.0, "system_pct": 1.0}}}
    assert placement.samples_from_pressure(doc, now=T0)["ci-box"].status == "stale"
    with pytest.raises(placement.PlacementError, match="now must be a finite"):
        placement.samples_from_pressure(doc, now=bad)
    with pytest.raises(placement.PlacementError, match="stale_after_s"):
        placement.samples_from_pressure(doc, now=T0, stale_after_s=bad)
    with pytest.raises(placement.PlacementError, match="now must be a finite"):
        placement.sample_from_probe(1.0, 100.0, now=bad)


# -- per-profile kanban classes (t_edc220cc) ---------------------------------

def test_dispatch_books_the_assignees_profile_class(home):
    """``job_for_row`` carries the assignee, so a profile with a measured row in
    ``footprints.kanban.profiles`` is admitted and booked at ITS class; a profile
    without a row keeps the pooled kanban class."""
    table = json.loads((home / "config" / "fleet-hosts.json").read_text(encoding="utf-8"))
    table["footprints"]["kanban"]["profiles"] = {
        "alpha": {"ram_gb": 7.5, "threads": 1, "scratch_gb": 1, "gpu_mb": 0}}
    (home / "config" / "fleet-hosts.json").write_text(json.dumps(table), encoding="utf-8")
    plan = _plan(home, Fleet(), now=__import__("time").time())
    with kb.connect_closing() as conn:
        a = kb.create_task(conn, title="a", assignee="alpha")
        b = kb.create_task(conn, title="b", assignee="beta")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (a,)).fetchone()
        assert kh.job_for_row(conn, row).profile == "alpha"
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: FAKE_PID, max_spawn=64, spawn_paused=None, spawn_limit=0,
                          spillover=plan, reconcile_orphans=False)
    rows = json.loads((home / placement.RESERVATIONS_REL).read_text(encoding="utf-8"))["rows"]
    booked = {r["job_id"]: r["ram_gb"] for r in rows}
    assert booked.get(a) == 7.5
    assert b not in booked or booked[b] == TABLE["footprints"]["kanban"]["ram_gb"]


# -- Prism post-merge on #2101 (t_bc197d33) ---------------------------------

@pytest.mark.parametrize("text", [
    "kanban:\n  admission: utilization\n",
    "kanban:\n    admission: utilization\n",                       # 4-space indent (Prism 7ca95688be5a)
    "kanban: {admission: utilization}\n",                        # flow style
    "kanban: {dispatch_load_gate: {enabled: true}, admission: 'utilization'}  # c\n",
])
def test_admission_mode_reads_any_yaml_layout(tmp_path, text):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    assert placement.admission_mode(cfg) == "utilization"


def test_admission_mode_unknown_value_is_legacy_quietly(tmp_path, capsys):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("kanban:\n  admission: turbo\n", encoding="utf-8")
    assert placement.admission_mode(cfg) == "legacy"
    assert capsys.readouterr().err == ""


def test_admission_mode_parse_failure_is_legacy_and_loud(tmp_path, capsys):
    """Prism 7ca95688be5a: a config.yaml that does not parse reads legacy, and says so on stderr."""
    pytest.importorskip("yaml")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("kanban:\n  admission: utilization\n bad: [\n", encoding="utf-8")
    assert placement.admission_mode(cfg) == "legacy"
    err = capsys.readouterr().err
    assert "kanban.admission" in err and "does not parse" in err and str(cfg) in err


_USAGE_ROW = {"id": "r1", "host": "ace-ai", "consumer": "kanban", "threads": 2, "ram_gb": 4, "gpu_mb": 0,
              "job_id": "t_1"}


@pytest.mark.parametrize("row, actual", [
    (_USAGE_ROW, {"ram_gb": 12}),                                  # Prism dd0cbea04139: cpus unmeasured
    (_USAGE_ROW, {"cpus": 1.5}),                                   # ram unmeasured
    (dict(_USAGE_ROW, gpu_mb=8000), {"cpus": 1.5, "ram_gb": 12}),  # the lease estimates gpu; gpu unmeasured
])
def test_partial_actual_leaves_class_history_unchanged(tmp_path, capsys, row, actual):
    usage = tmp_path / "class-usage.jsonl"
    assert placement.record_usage(row, actual, now=T0, path=usage) is None
    assert not usage.exists()
    assert "class usage not recorded for r1" in capsys.readouterr().err


def test_full_actual_is_recorded(tmp_path):
    usage = tmp_path / "class-usage.jsonl"
    row = dict(_USAGE_ROW, gpu_mb=8000)
    got = placement.record_usage(row, {"cpus": 1.5, "ram_gb": 12, "gpu_mib": 6000}, now=T0, path=usage)
    assert got is not None and (got["cpus"], got["ram_gb"], got["gpu_mib"]) == (1.5, 12.0, 6000.0)
    assert len(usage.read_text(encoding="utf-8").splitlines()) == 1


# -- D6-18: a launched worker reports its start (allocd /started -> the row's phase) ----------------------------------

@pytest.fixture
def allocd_started(home, monkeypatch):
    """The fake allocd plus ``/started`` (scripts/allocd.py do_started) over the vendored ledger; also the
    ``(reservation, start_ref, consumer)`` of every report."""
    from tests.hermes_cli.test_kanban_allocd_route import FakeAllocd
    from hermes_cli.fleet_placement import alloc_client

    class WithStarted(FakeAllocd):
        def route(self, path, req):
            if path != "/started":
                return super().route(path, req)
            out = placement.started(req["reservation_id"], req["start_ref"])
            return (410, {"gone": True}) if out is None else (200, out)

    fake, real = WithStarted(), alloc_client.started
    fake.told = []

    def started(rid, ref, **kw):
        fake.told.append((rid, ref, kw["consumer"]))
        return real(rid, ref, **kw)

    monkeypatch.setattr(alloc_client, "started", started)
    monkeypatch.setenv("ALLOCD_URL", fake.url)
    yield fake
    fake.close()


def _join_reports():
    from tests.hermes_cli.test_kanban_allocd_route import _join_start_reports
    _join_start_reports()


def _start(conn, home, *, pool, n=1):
    """``n`` cards through the real dispatch tick -> their ``<task>:<run>`` refs."""
    import time as _t
    if not pool:
        table = json.loads(json.dumps(TABLE))
        table["hosts"]["ci-box"]["aliases"].append("local")        # this host has a ledger row too
        (home / "config" / "fleet-hosts.json").write_text(json.dumps(table), encoding="utf-8")
    ids = [kb.create_task(conn, title=f"c{i}", assignee="alpha") for i in range(n)]
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: FAKE_PID, max_spawn=64, spawn_paused=None, spawn_limit=0 if pool else None,
                      spillover=_plan(home, Fleet(), now=_t.time()) if pool else None, reconcile_orphans=False)
    return [f"{t}:{conn.execute('SELECT current_run_id FROM tasks WHERE id=?', (t,)).fetchone()[0]}" for t in ids]


@pytest.mark.parametrize("pool", [False, True], ids=["local", "pool"])
def test_a_launched_workers_row_reads_started_with_its_run(home, allocd_started, pool):
    with kb.connect_closing() as conn:
        (ref,) = _start(conn, home, pool=pool)
        _join_reports()
        (row,) = _ledger_rows(home)
        assert (row["phase"], row["start_ref"]) == ("started", ref)
        kind = "worker_allocated" if pool else kh.LOCAL_ADMITTED_EVENT
        assert conn.execute("SELECT count(*) FROM task_events WHERE kind = ?", (kind,)).fetchone()[0] == 1


def test_a_door_start_is_reported_as_the_doors_owner(home, allocd_started):
    """The door retags the row to kanban@<host> and run_reservation leaves it alone, so the receipt names both."""
    from tests.hermes_cli import test_kanban_allocd_route as route
    route._door_on(home)
    conn, tid, run_id, rid, host, _target = route._dispatch_on(home, door_on=True)
    conn.close()
    _join_reports()
    (row,) = _ledger_rows(home)
    assert rid is None and allocd_started.told == [(row["id"], f"{tid}:{run_id}", f"kanban@{host}")]
    assert (row["phase"], row["start_ref"]) == ("started", f"{tid}:{run_id}")


@pytest.fixture
def two_hosts(home, allocd_started, monkeypatch, tmp_path):
    """allocd on another host: its requests are served from a fleet root, and so a ledger, of their own."""
    import contextvars
    import shutil
    far, serving = tmp_path / "studio", contextvars.ContextVar("serving", default=False)
    far.mkdir()
    near_root, near_route = placement.fleet_root, allocd_started.route

    def route(path, req):
        serving.set(True)           # each request has its own thread
        for d in ("config", "fleet", "var/fleet-pressure.json", "var/alloc/tokens"):
            src, dst = home / d, far / d
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(src, dst)
        return near_route(path, req)

    monkeypatch.setattr(allocd_started, "route", route)
    monkeypatch.setattr(placement, "fleet_root",
                        lambda root=None: far if root is None and serving.get() else near_root(root))
    return far


def _start_kind(home, kind):
    """One card started the ``kind`` way through the real tick -> its ``<task>:<run>``."""
    from tests.hermes_cli import test_kanban_allocd_route as route
    if kind in ("local", "pool-routing-off"):
        with kb.connect_closing() as conn:
            (ref,) = _start(conn, home, pool=kind != "local")
        return ref
    if kind == "pin":
        conn, tid, run_id = route._dispatch_pinned(home)
    else:
        if kind == "door":
            route._door_on(home)
        conn, tid, run_id, *_ = route._dispatch_on(home, door_on=kind == "door")
    conn.close()
    return f"{tid}:{run_id}"


@pytest.mark.parametrize("hosts", [1, 2], ids=["one-host", "two-hosts"])
@pytest.mark.parametrize("kind", ["local", "pin", "pool-routing-off", "allocator", "door"])
def test_a_start_is_reported_to_the_ledger_that_booked_it(home, allocd_started, request, kind, hosts):
    """Prism c409369712f5: allocd answers 410 for a row booked in the dispatcher's own file on another host."""
    far = request.getfixturevalue("two_hosts") if hosts == 2 else home
    ref = _start_kind(home, kind)
    _join_reports()
    own = kind not in ("allocator", "door")
    (row,) = _ledger_rows(home if own else far)
    assert (row["phase"], row["start_ref"]) == ("started", ref)
    assert far == home or _ledger_rows(far if own else home) == []      # the two ledgers really are apart
    assert len(allocd_started.told) == (0 if own else 1)


@pytest.mark.parametrize("door", [False, True], ids=["local", "door"])
def test_a_worker_that_registers_itself_reports_its_start(home, allocd_started, monkeypatch, door):
    """Prism 0f6218d2e255: its launcher died before it wrote the pid, so nobody else would report the start. All 13
    such runs of a week (2026-12-31) held a door receipt."""
    class LauncherDied(BaseException):
        pass

    def die(*a, **k):
        raise LauncherDied

    with monkeypatch.context() as m:
        m.setattr(kbd, "_set_worker_pid", die)
        with pytest.raises(LauncherDied):
            _start_kind(home, "door" if door else "local")
    (row,) = _ledger_rows(home)
    assert row["phase"] == "booked"
    with kb.connect_closing() as conn:
        tid, run_id = conn.execute("SELECT id, current_run_id FROM tasks").fetchone()
        assert kbd.adopt_worker_pid(conn, tid, run_id, os.getpid())
        _join_reports()
        (row,) = _ledger_rows(home)
        assert (row["phase"], row["start_ref"]) == ("started", f"{tid}:{run_id}")
        if not door:        # a launcher that was only slow says it again: nothing changes
            assert kbd._set_worker_pid(conn, tid, os.getpid(), run_id=run_id)
            _join_reports()
            assert _ledger_rows(home) == [row]


def test_started_says_the_launcher_has_a_pid_and_ends_with_it(home, allocd_started, monkeypatch):
    """Prism 0978ea0a44d1: a pool start reads ``started`` though nothing ran on the pool host (FAKE_PID is dead). That
    is what the phase means; it is harmless because the dead launcher's run is swept and its row released."""
    monkeypatch.setattr(kh, "measure_run_footprint", lambda fp: (_ for _ in ()).throw(RuntimeError("never ran")))
    with kb.connect_closing() as conn:
        (ref,) = _start(conn, home, pool=True)
        _join_reports()
        assert [r["phase"] for r in _ledger_rows(home)] == ["started"]
        monkeypatch.setattr(kb, "DEFAULT_CRASH_GRACE_SECONDS", 0)
        assert kbd.detect_crashed_workers(conn) == [ref.split(":")[0]]
    assert _ledger_rows(home) == []


def test_a_held_ledger_lock_does_not_hold_the_tick(home, allocd_started, monkeypatch):
    import fcntl
    import time as _t
    with kb.connect_closing() as conn:
        with monkeypatch.context() as m:
            m.setattr(kh, "report_started", lambda *a: None)
            (ref,) = _start(conn, home, pool=False)
        tid, run_id = ref.split(":")
        rows = home / placement.RESERVATIONS_REL
        with rows.with_name(rows.name + ".lock").open("a+") as lock:       # another process holds the ledger
            fcntl.flock(lock, fcntl.LOCK_EX)
            began = _t.monotonic()
            kh.report_started(conn, tid, int(run_id))
            assert _t.monotonic() - began < 1
            assert [r["phase"] for r in _ledger_rows(home)] == ["booked"]
        _join_reports()
    assert [(r["phase"], r["start_ref"]) for r in _ledger_rows(home)] == [("started", ref)]


@pytest.mark.parametrize("freed", [False, True], ids=["lock-stays-held", "lock-freed-in-time"])
def test_a_one_shot_command_exits_whoever_holds_the_ledger(home, allocd_started, monkeypatch, freed):
    """Prism b474c0c00479, 3db9359b2436: the process that reported the start ends; only a report it could not send in
    time is lost, and then the row is as the booking left it."""
    import fcntl
    import select
    import subprocess
    import sys
    with kb.connect_closing() as conn, monkeypatch.context() as m:
        m.setattr(kh, "report_started", lambda *a: None)
        (ref,) = _start(conn, home, pool=False)
    (booked,) = _ledger_rows(home)
    (receipt,) = home.parent.glob(".placement-root-receipt-*")      # conftest hands it over in this process only
    monkeypatch.setenv("PLACEMENT_ROOT_RECEIPT", str(receipt))
    tid, run_id = ref.split(":")
    one_shot = ("import sys; from hermes_cli import kanban_db as kb, kanban_headroom as kh\n"
                "kh.START_REPORT_EXIT_WAIT_S = float(sys.argv[3])\n"
                "with kb.connect_closing() as conn: kh.report_started(conn, sys.argv[1], int(sys.argv[2]))\n"
                "print('reported', flush=True)\n")
    rows = home / placement.RESERVATIONS_REL
    with rows.with_name(rows.name + ".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen([sys.executable, "-c", one_shot, tid, run_id, "60" if freed else "0.2"],
                                stdout=subprocess.PIPE, text=True)
        try:
            assert select.select([proc.stdout], [], [], 30)[0], "the report holds the command while the ledger is locked"
            assert proc.stdout.readline() == "reported\n"
            if freed:
                fcntl.flock(lock, fcntl.LOCK_UN)
            assert proc.wait(30) == 0
        finally:
            proc.kill()
            proc.communicate()
    (row,) = _ledger_rows(home)
    if freed:
        assert (row["phase"], row["start_ref"]) == ("started", ref)
    else:
        assert row == booked and row["phase"] == "booked"


def test_starts_reported_at_once_leave_one_exit_wait(monkeypatch):
    """Prism a96c0662ec36: each exit wait has its own deadline, so a second one doubles the time an exit may take."""
    import threading
    waits, both = [], threading.Barrier(2)

    def unregister(hook):
        waits[:] = [w for w in waits if w != hook]
        try:
            both.wait(1)        # the other start is between its unregister and its register too, if it can be
        except threading.BrokenBarrierError:
            pass

    monkeypatch.setattr(kh, "atexit", SimpleNamespace(register=waits.append, unregister=unregister))
    monkeypatch.setattr(kh, "run_reservation", lambda *a: ("r1", None))
    monkeypatch.setattr(placement, "started", lambda *a, **k: {})
    starts = [threading.Thread(target=kh.report_started, args=(None, "t_1", n)) for n in (1, 2)]
    for start in starts:
        start.start()
    for start in starts:
        start.join(30)
    _join_reports()
    assert waits == [kh._finish_start_reports]


def test_the_replacement_reservation_is_the_one_reported(home, allocd_started):
    with kb.connect_closing() as conn:
        (ref,) = _start(conn, home, pool=True)
        _join_reports()
        tid, run_id = ref.split(":")
        payload = json.loads(conn.execute("SELECT payload FROM task_events WHERE kind='worker_allocated'").fetchone()[0])
        payload[kh.RESERVATION_VIA_KEY] = kh.VIA_ALLOC_CLIENT
        conn.execute("UPDATE task_events SET payload=? WHERE kind='worker_allocated'", (json.dumps(payload),))
        conn.commit()
        assert kh.record_replacement(conn, tid, payload[kh.RESERVATION_KEY], "r-new")
        kh.report_started(conn, tid, int(run_id))
        _join_reports()
    assert allocd_started.told[-1] == ("r-new", ref, "kanban")


def test_a_silent_allocator_holds_neither_the_workers_nor_the_tick(home, monkeypatch, caplog):
    """A listener that never answers: four starts would cost four client limits if the tick waited for each."""
    import socket
    import time as _t
    from hermes_cli.fleet_placement import alloc_client
    took = []
    real, route = kh.report_started, kh.run_reservation
    monkeypatch.setattr(kh, "run_reservation", lambda *a: (route(*a)[0], kh.VIA_ALLOC_CLIENT))
    monkeypatch.setattr(kh, "report_started", lambda *a: (took.append(-_t.monotonic()), real(*a),
                                                          took.append(took.pop() + _t.monotonic())))
    with socket.create_server(("127.0.0.1", 0)) as dead, caplog.at_level("DEBUG", logger=kh.__name__):
        monkeypatch.setenv("ALLOCD_URL", f"http://127.0.0.1:{dead.getsockname()[1]}")
        with kb.connect_closing() as conn:
            refs = _start(conn, home, pool=True, n=4)
            assert conn.execute("SELECT count(*) FROM tasks WHERE status='running' AND worker_pid=?",
                                (FAKE_PID,)).fetchone()[0] == 4
        assert len(took) == 4 and sum(took) < alloc_client.STARTED_TIMEOUT_S
        _join_reports()
    said = [r for r in caplog.records if "as started" in r.getMessage()]
    assert sorted(r.levelname for r in said) == ["DEBUG"] * 4 and all(any(x in r.getMessage() for r in said) for x in refs)
