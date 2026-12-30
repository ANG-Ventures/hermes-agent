"""``hermes kanban admit <card> --host any`` (t_2474c346): ONE allocator ask over the card's eligible pool hosts.

The fake allocd is the HTTP one the allocd route tests use (the vendored scorer behind ``/admit``), so the plan, the
take, the alloc_client and the dispatcher's ready lane are the real ones; only ssh and the worker launch are not.
"""

from __future__ import annotations

import argparse
import json
import time

import pytest

from tests.hermes_cli.test_kanban_admit import (  # noqa: F401  (fixture)
    GATE, SPAWNS, _browser_spawn, _card, _events, _spawn, _status, board,
)
from tests.hermes_cli.test_kanban_allocd_route import FakeAllocd
from tests.hermes_cli.test_kanban_capability_block_excludes_host import _blocked_on
from hermes_cli import kanban_admit as ka
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_loop_host
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli import studio_agent_pause
from hermes_cli.fleet_placement import alloc_client, placement

HOSTS = ("box-a", "box-b", "box-c")


@pytest.fixture
def pool(request, monkeypatch):
    """Three idle pool hosts, kanban.placement.allocd on, and the agent start line holding every start whose agent loop
    would run here. A card's loop runs on its pool host."""
    request.getfixturevalue("board")
    root = kb.kanban_home()
    (root / "fleet" / kwp.ROLES_FILE).write_text(json.dumps({"schema": 1, "hosts": {
        h: {"roles": {"kanban-worker": {"slots": 4}}, "state": "active"} for h in HOSTS}}))
    (root / "fleet" / kwp.SIDECAR_FILE).write_text(json.dumps({
        "schema": 1, "ssh_user": "ace", "ssh_identity": "/k/worker", "priority": list(HOSTS), "profiles": ["alpha"],
        "hosts": {h: {"enabled": True, "absence": "required"} for h in HOSTS}}))
    table = root / placement.TABLE_REL
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_text(json.dumps({"schema": 1, "footprints": {"kanban": {"ram_gb": 3, "threads": 1}}, "hosts": {
        h: {"cores": 16, "threads": 32, "mem_total_gb": 128, "mem_reserve_gb": 16, "cores_reserve": 4,
            "consumers": {"kanban": {"slots": 4}}, "clock_mhz": 5000} for h in HOSTS}}))
    cfg = {"kanban": {"dispatch_load_gate": dict(GATE), "placement": {"read_signal": True, "allocd": "on"}}}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.kanban_ops._kanban_config", lambda: cfg["kanban"])
    monkeypatch.setenv("KANBAN_UNIFIED_ADMIT", "0")     # allocd's rows decide, not the dispatcher's pre-check
    monkeypatch.setattr(studio_agent_pause, "load_hold", lambda *a, **k: "studio_load (held)")
    monkeypatch.setattr(kanban_loop_host, "wanted", lambda body, host: True)
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: True)

    def probe(host, **kw):
        now = time.time()
        return kwp.HostSample(load1=1.0, ncpu=32, load5=1.0, remote_now=now, pressure_text=json.dumps({
            "at": now, "band": {"kanban": "ok"}, "mem_available_gb": 100.0, "cpu_busy": 0.1, "ncpu": 32, "psi_cpu_some10": 0.0,
            "psi_mem_some10": 0.0, "psi_io_some10": 0.0, "system_pct": 0.0}))
    monkeypatch.setattr(kwp, "probe_host", probe)
    fake = FakeAllocd()
    monkeypatch.setenv("ALLOCD_URL", fake.url)
    SPAWNS.clear()
    yield fake
    fake.close()


def _allocd_sees(mem: dict) -> None:
    """var/fleet-pressure.json, the vector allocd judges: memory available per host."""
    now = time.time()
    p = kb.kanban_home() / alloc_client.PRESSURE_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"schema": 1, "at": now, "stale_after_s": 60.0, "hosts": {
        h: {"status": "fresh", "age_s": 0.0, "at": now, "load1": 1.0, "load5": 1.0, "ncpu": 32, "cpu_busy": 0.1,
            "mem_available_gb": gb, "psi_cpu_some10": 0.0, "psi_mem_some10": 0.0, "psi_io_some10": 0.0,
            "system_pct": 0.0} for h, gb in mem.items()}}))


def _asks(fake) -> list:
    return [req["candidates"] for path, req in fake.requests if path == "/admit"]


def test_any_starts_on_the_one_host_that_admits_in_one_ask(pool):
    _allocd_sees({"box-a": 1.0, "box-b": 100.0, "box-c": 1.0})
    tid = _card()
    res = ka.admit(tid, "any", "ruling", spawn_fn=_spawn)
    assert res["host"] == "box-b" and SPAWNS == [(tid, "box-b")] and _status(tid) == "running"
    assert _asks(pool) == [list(HOSTS)]
    [ev] = _events(tid)
    assert (ev["host"], ev["asked"], ev["reason"]) == ("box-b", "any", "ruling")


def test_any_names_every_hosts_own_refusal_and_asks_once(pool, capsys):
    _allocd_sees({"box-a": 1.0, "box-b": 2.0})          # box-c: allocd has no sample
    tid = _card()
    assert ka.cmd_admit(argparse.Namespace(task_id=tid, host="any", reason="ruling", studio_loop=False)) == 1
    head, *lines = capsys.readouterr().err.strip().splitlines()
    assert head.startswith(f"kanban admit: REFUSED {tid}: no eligible pool host admits it")
    assert [line.split(":")[0].strip() for line in lines] == list(HOSTS)
    assert "mem" in lines[0] and "mem" in lines[1] and "mem" not in lines[2]
    assert len(_asks(pool)) == 1
    assert SPAWNS == [] and _status(tid) == "ready" and not _events(tid)


def test_any_does_not_start_a_loop_on_the_studio_while_the_start_line_holds(pool, monkeypatch):
    """t_80e24f69: the pick is a pool host, but the card's agent loop would run on the Studio."""
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: False)
    _allocd_sees({"box-a": 1.0, "box-b": 100.0, "box-c": 1.0})
    tid = _card()
    with pytest.raises(ka.AdmitRefused, match="box-b was picked, then not started: .*would run on the Studio; "
                                              "no pool host eligible for this card can run its loop"):
        ka.admit(tid, "any", "ruling", spawn_fn=_spawn)
    assert SPAWNS == [] and _status(tid) == "ready" and not _events(tid)
    assert ka.admit(tid, "any", "ruling", spawn_fn=_spawn, studio_loop=True)["host"] == "box-b"


def test_any_in_a_hold_asks_only_for_hosts_that_can_run_the_loop(pool, monkeypatch):
    """Prism 595135f21f78: the allocator prefers box-a, whose loop would run on the Studio; box-c can run it, so the
    card starts there as a stub. With nothing holding, or with the override, the allocator's own choice stands."""
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: host.name == "box-c")
    stubs = []

    def _booked(task, workspace, host_loop=False, **kw):
        stubs.append(kbd._book_host_loop(task, None, kw["placement"]))
        return _spawn(task, workspace, **kw)
    _allocd_sees({"box-a": 120.0, "box-b": 1.0, "box-c": 60.0})
    assert ka.admit(_card(), "any", "ruling", spawn_fn=_booked)["host"] == "box-c"
    assert ka.admit(_card(), "any", "ruling", spawn_fn=_booked, studio_loop=True)["host"] == "box-a"
    monkeypatch.setattr(studio_agent_pause, "load_hold", lambda *a, **k: None)
    assert ka.admit(_card(), "any", "ruling", spawn_fn=_booked)["host"] == "box-a"
    assert _asks(pool) == [["box-c"], list(HOSTS), list(HOSTS)] and stubs == [True, False, False]


def test_any_with_the_override_during_a_recording_still_starts_only_a_stub(pool, monkeypatch):
    """Prism 2ddd717c38f6: --studio-loop overrides the load hold, so a recording still narrows the ask to box-c."""
    monkeypatch.setattr(studio_agent_pause, "wait_reason", lambda: "studio_agent_pause (by ace: filming)")
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: host.name == "box-c")
    _allocd_sees({"box-a": 120.0, "box-b": 1.0, "box-c": 60.0})
    assert ka.admit(_card(), "any", "ruling", spawn_fn=_spawn, studio_loop=True)["host"] == "box-c"
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: False)
    tid = _card()
    with pytest.raises(ka.AdmitRefused, match="filming.*no pool host eligible for this card can run its loop"):
        ka.admit(tid, "any", "ruling", spawn_fn=_spawn, studio_loop=True)
    assert _status(tid) == "ready"


def test_any_in_an_agent_pause_at_normal_load_asks_only_for_hosts_that_can_run_the_loop(pool, monkeypatch):
    """Prism 108a02394ffa: no load hold and no flag; the pause alone narrows the ask to box-c."""
    monkeypatch.setattr(studio_agent_pause, "load_hold", lambda *a, **k: None)
    monkeypatch.setattr(studio_agent_pause, "wait_reason", lambda: "studio_agent_pause (by ace: filming)")
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: host.name == "box-c")
    _allocd_sees({"box-a": 120.0, "box-b": 1.0, "box-c": 60.0})
    assert ka.admit(_card(), "any", "ruling", spawn_fn=_spawn)["host"] == "box-c"
    assert _asks(pool) == [["box-c"]]


def test_any_in_a_hold_keeps_to_the_cards_eligible_hosts(pool, monkeypatch):
    """box-a can run the loop but is excluded for this card: the hold must not bring it back."""
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: host.name == "box-a")
    _allocd_sees(dict.fromkeys(HOSTS, 100.0))
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "box-a")
    with pytest.raises(ka.AdmitRefused, match="no pool host eligible for this card can run its loop"):
        ka.admit(tid, "any", "ruling", spawn_fn=_spawn)
    assert _asks(pool) == [["box-b", "box-c"]] and SPAWNS == [] and _status(tid) == "ready"


def test_any_refuses_a_card_no_pool_host_may_run_without_asking(pool):
    _allocd_sees(dict.fromkeys(HOSTS, 100.0))
    tid = _card(body="host: studio\n")
    with pytest.raises(ka.AdmitRefused, match="no pool host is eligible for this card .*eligible: studio"):
        ka.admit(tid, "any", "ruling", spawn_fn=_spawn)
    assert _asks(pool) == [] and SPAWNS == [] and _status(tid) == "ready"


def test_any_never_starts_outside_the_cards_eligible_hosts(pool):
    """A pinned card's eligible set is its pin: any starts it there, or nowhere."""
    _allocd_sees(dict.fromkeys(HOSTS, 100.0))
    tid = _card(body="host: box-c\n")
    assert ka.admit(tid, "any", "ruling", spawn_fn=_spawn)["host"] == "box-c"
    held = _card(body="host: box-z\n")
    with pytest.raises(ka.AdmitRefused):
        ka.admit(held, "any", "ruling", spawn_fn=_spawn)
    assert SPAWNS == [(tid, "box-c")] and _status(held) == "ready"


def test_any_names_the_host_when_the_start_door_refuses_the_pick(pool):
    from hermes_cli.kanban_priority_door import DoorHeld

    def held(*a, **k):
        raise DoorHeld("queued_behind")
    _allocd_sees({"box-a": 1.0, "box-b": 100.0, "box-c": 1.0})
    tid = _card()
    with pytest.raises(ka.AdmitRefused, match="box-b was picked, then not started: held: queued_behind"):
        ka.admit(tid, "any", "ruling", spawn_fn=lambda task, ws, *, board=None, placement=None: held())
    assert len(_asks(pool)) == 1 and _status(tid) == "ready"


def test_any_starts_a_browser_joined_card_on_the_pool_host_its_lease_is_cut_for(pool, monkeypatch):
    """A pinned card's join is cut for its pin; a portable card's for the Studio, which any never starts on."""
    joined_on = {}
    leased = []

    def gate(conn, rows, result, *a, **k):
        for r in rows:
            result.browser_joins[r["id"]] = {"plans": [{"host": "ci-box"}], "source_host": joined_on[r["id"]]}

    def lease(conn, claimed, join, host):
        leased.append((claimed.id, host.name))
        return {"X": "1"}, None
    monkeypatch.setattr(kbd, "_browser_gate", gate)
    monkeypatch.setattr(kbd, "_browser_join_lease", lease)
    _allocd_sees(dict.fromkeys(HOSTS, 100.0))
    tid, portable = _card(body="host: box-c\n"), _card()
    joined_on.update({tid: "box-c", portable: "studio"})
    assert ka.admit(tid, "any", "ruling", spawn_fn=_browser_spawn)["host"] == "box-c"
    with pytest.raises(ka.AdmitRefused, match="no pool host is eligible .*join cut for studio.*eligible: studio"):
        ka.admit(portable, "any", "ruling", spawn_fn=_browser_spawn)
    assert leased == SPAWNS == [(tid, "box-c")] and _status(portable) == "ready"


def test_any_leads_with_the_dispatchers_own_reason_for_a_narrowed_card(pool):
    """A capability exclusion (a worktree pin takes the same path) is why a host is out: say it first."""
    _allocd_sees({"box-a": 100.0, "box-b": 1.0, "box-c": 1.0})
    with kb.connect_closing() as conn:
        tid = _blocked_on(conn, "box-a")
    with pytest.raises(ka.AdmitRefused) as exc:
        ka.admit(tid, "any", "ruling", spawn_fn=_spawn)
    own, head, *lines = str(exc.value).splitlines()
    assert own.startswith(f"{tid}: held: capability_host_excluded (box-a: run ")
    assert head.startswith("no eligible pool host admits it (")
    assert [line.split(":")[0].strip() for line in lines] == list(HOSTS)
    assert _asks(pool) == [["box-b", "box-c"]] and SPAWNS == [] and _status(tid) == "ready"


def _admit_cli(tid, monkeypatch):
    """The real command; only the worker launch is fake."""
    monkeypatch.setattr(kbd, "_default_spawn", _spawn)
    return ka.cmd_admit(argparse.Namespace(task_id=tid, host="any", reason="ruling", studio_loop=False))


def test_any_records_the_picked_hosts_memory_room_before_this_card(pool, monkeypatch, capsys):
    """t_81402f5c: 298 of 298 `any` admits on 2026-12-27 recorded no memory. 100 GB available - 16 GB reserve."""
    _allocd_sees({"box-a": 1.0, "box-b": 100.0, "box-c": 1.0})
    tid = _card()
    assert _admit_cli(tid, monkeypatch) == 0
    [ev] = _events(tid)
    assert (ev["host"], ev["mem_room_gb"], "room_of" in ev) == ("box-b", 84.0, False) and ev["need_ram_gb"] > 0
    out = capsys.readouterr()
    assert "mem room 84.0 GB" in out.out and "WARNING" not in out.err


@pytest.mark.parametrize("mem, line", [
    (17.0, "box-b has 1 GB room, this card's class books {need:g} GB; started anyway"),
    (10.0, "box-b has -6 GB room, this card's class books {need:g} GB; started anyway"),
    (None, "box-b: memory room is not known (no fresh sample); started anyway"),
])
def test_any_warns_and_still_starts_when_the_room_fell_after_the_pick(pool, monkeypatch, capsys, mem, line):
    """The allocator picks on one sample; the next one, read at the start, shows no room (or is gone)."""
    _allocd_sees({"box-b": 100.0})
    tid = _card()
    read = ka.placed_room

    def later(*a):
        _allocd_sees({} if mem is None else {"box-b": mem})
        return read(*a)
    monkeypatch.setattr(ka, "placed_room", later)
    assert _admit_cli(tid, monkeypatch) == 0
    [ev] = _events(tid)
    assert SPAWNS == [(tid, "box-b")] and ev["mem_room_gb"] == (None if mem is None else mem - 16.0)
    assert f"WARNING {line.format(need=ev['need_ram_gb'])}" in capsys.readouterr().err


@pytest.mark.parametrize("host, job_id", [("box-a", "t_other"), ("box-b", None)])
def test_any_counts_leases_on_the_same_ram_and_an_earlier_run_of_the_card(pool, monkeypatch, capsys, host, job_id):
    """Prism 064d4a50d9f9: box-a is a guest on box-b (one machine), so 8 GB booked on either is not room; nor is an
    earlier run of this card that still holds its booking (efc56af38ec5). 25 GB - 16 GB reserve - 8 GB = 1 GB."""
    path = kb.kanban_home() / placement.TABLE_REL
    doc = json.loads(path.read_text())
    doc["hosts"]["box-a"]["pressure_from"] = "box-b"
    path.write_text(json.dumps(doc))
    sidecar = kb.kanban_home() / "fleet" / kwp.SIDECAR_FILE
    cfg = json.loads(sidecar.read_text())
    cfg["hosts"]["box-a"]["enabled"] = cfg["hosts"]["box-c"]["enabled"] = False
    sidecar.write_text(json.dumps(cfg))
    tid = _card()
    placement.reserve(host, "kanban", placement.Footprint(ram_gb=8, threads=1), ttl_s=600, job_id=job_id or tid,
                      path=kb.kanban_home() / placement.RESERVATIONS_REL)
    _allocd_sees({"box-b": 60.0})
    read = ka.placed_room

    def later(*a):
        _allocd_sees({"box-b": 25.0})
        return read(*a)
    monkeypatch.setattr(ka, "placed_room", later)
    assert _admit_cli(tid, monkeypatch) == 0
    [ev] = _events(tid)
    assert (ev["host"], ev["mem_room_gb"], ev["need_ram_gb"]) == ("box-b", 1.0, 3.0)
    assert "WARNING box-b has 1 GB room, this card's class books 3 GB" in capsys.readouterr().err


def test_any_never_takes_an_older_booking_of_the_card_for_the_one_it_holds(pool, monkeypatch, capsys):
    """Prism 064d4a50d9f9: the booking was found by card id. With this start's own booking not in the ledger here (the
    allocator keeps its own), an earlier run's 8 GB row of the same card was quoted as what this start books."""
    ledger = kb.kanban_home() / placement.RESERVATIONS_REL
    tid = _card()
    placement.reserve("box-b", "kanban", placement.Footprint(ram_gb=8, threads=1), ttl_s=600, job_id=tid, path=ledger)
    _allocd_sees({"box-b": 60.0})
    read = ka.placed_room

    def elsewhere(*a):
        kept = ledger.read_text()
        doc = json.loads(kept)
        newest = max((r for r in doc["rows"] if str(r.get("job_id")).split("#")[0] == tid), key=lambda r: r["at"])
        assert newest["ram_gb"] == 3.0
        doc["rows"].remove(newest)
        ledger.write_text(json.dumps(doc))
        try:
            return read(*a)
        finally:
            ledger.write_text(kept)             # the start itself needs its booking
    monkeypatch.setattr(ka, "placed_room", elsewhere)
    assert _admit_cli(tid, monkeypatch) == 0
    [ev] = _events(tid)
    err = capsys.readouterr().err
    assert (ev["host"], ev["mem_room_gb"], ev["need_ram_gb"]) == ("box-b", None, None), ev
    assert "8 GB" not in err and "memory room is not known (this card's booking is not in the ledger here)" in err


def test_any_says_unknown_when_the_booking_is_in_another_hosts_ledger(pool, monkeypatch, capsys):
    """Prism 098d17b0cc1e: off the allocator's host the local ledger lacks its leases, so no number is claimed."""
    _allocd_sees({"box-b": 100.0})
    tid = _card()
    monkeypatch.setattr(placement, "ledger_leases", lambda *a, **k: [])
    assert _admit_cli(tid, monkeypatch) == 0
    [ev] = _events(tid)
    assert ev["mem_room_gb"] is None and SPAWNS == [(tid, "box-b")]
    assert "box-b: memory room is not known (this card's booking is not in the ledger here)" in capsys.readouterr().err
