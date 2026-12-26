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
    GATE, SPAWNS, _card, _events, _spawn, _status, board,
)
from tests.hermes_cli.test_kanban_allocd_route import FakeAllocd
from hermes_cli import kanban_admit as ka
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli import studio_agent_pause
from hermes_cli.fleet_placement import alloc_client, placement

HOSTS = ("box-a", "box-b", "box-c")


@pytest.fixture
def pool(request, monkeypatch):
    """Three idle pool hosts, kanban.placement.allocd on, and the agent start line holding every start."""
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
    assert ka.cmd_admit(argparse.Namespace(task_id=tid, host="any", reason="ruling")) == 1
    head, *lines = capsys.readouterr().err.strip().splitlines()
    assert head.startswith(f"kanban admit: REFUSED {tid}: no eligible pool host admits it")
    assert [line.split(":")[0].strip() for line in lines] == list(HOSTS)
    assert "mem" in lines[0] and "mem" in lines[1] and "mem" not in lines[2]
    assert len(_asks(pool)) == 1
    assert SPAWNS == [] and _status(tid) == "ready" and not _events(tid)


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
