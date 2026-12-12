"""One host's missing door credential holds THAT host, never the fleet (t_6ff42ed1).

2026-12-11 21:14-22:05 PST: eight kanban pool hosts had no ``kanban@<host>`` pair token; the first door verb aimed
at one of them latched the whole door ("door publish refused: provisioned demand publisher token required") and 78
cards sat ready with nothing running for 50 min. A pair token is a per-host credential: its absence says nothing
about any other host, so it holds that host (no door call there, no placement there, the per-tick credential finding
names it) and every other host keeps starting. Faults that really are fleet-wide (host table, registry, the owner
token, root provisioning, a server-side auth refusal with the credential file present) still latch.

Real dispatch_once, real alloc_client, real host table; allocd is the stateful loopback stand-in from round 5.
"""
from __future__ import annotations

import pytest

from tests.hermes_cli.test_kanban_door_dispatch import fleet  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_door_round5 import POOL, _card, _plan, _tick, door_fleet  # noqa: F401
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_priority as priority
from hermes_cli import kanban_priority_door as door
from hermes_cli import kanban_priority_faults as faults
from hermes_cli.fleet_placement import alloc_client


def _drop_pair(fleet, host):
    (fleet.root / alloc_client.TOKENS_REL / f"kanban@{host}").unlink()


def _status(tid):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, tid)


def test_a_tokenless_pool_host_holds_only_itself_and_a_local_card_still_starts(door_fleet):
    """The incident shape: one card waits for a pool host with no pair token, another is placeable on the Studio.
    RED before t_6ff42ed1: the publish to the tokenless host latched the door and neither card started."""
    _drop_pair(door_fleet, POOL)
    remote = _card()                                  # portable + default remote: routed to the pool host
    spawned = []
    _tick(spawned, _plan())                           # local has room: the second card below starts here
    assert faults.latched() is None, faults.latched()
    assert faults.hold_reason() is None
    assert not any(b.get("host") == POOL for _, b in door_fleet.allocd.calls), "no door call aimed at the held host"
    local = _card("Local card: placeable on the Studio.")
    _tick(spawned, _plan(remote=False))
    assert faults.latched() is None, faults.latched()
    assert (local, "local") in spawned or (remote, "local") in spawned, spawned
    assert not any(h == POOL for _, h in spawned), "nothing is placed on the held host"
    assert _status(remote).status in ("ready", "running") and _status(remote).block_kind is None


def test_a_held_host_start_is_a_hold_not_a_block_and_minting_releases_it(door_fleet):
    """A start aimed at the tokenless host returns the claim without penalty (no capability block, no latch, no
    door call); minting the token makes the same card start there on the next tick."""
    _drop_pair(door_fleet, POOL)
    tid, spawned = _card(), []
    _tick(spawned, _plan(), local_full=True)          # only the pool host can take it
    assert spawned == []
    assert faults.latched() is None
    task = _status(tid)
    assert task.status == "ready" and task.block_kind is None
    assert not any(b.get("host") == POOL for _, b in door_fleet.allocd.calls)
    (door_fleet.root / alloc_client.TOKENS_REL / f"kanban@{POOL}").write_text("pair-token\n", encoding="utf-8")
    _tick(spawned, _plan(), local_full=True)
    assert spawned == [(tid, POOL)]


def test_the_held_host_is_named_by_the_credential_finding_once(door_fleet):
    _drop_pair(door_fleet, POOL)
    bad = faults.check_credentials()
    assert any(p.endswith(f"kanban@{POOL}") for p in bad)
    faults.check_credentials()
    pages = [p for p in door_fleet.pages if f"kanban@{POOL}" in p]
    assert len(pages) == 1 and "holds only that host" in pages[0], pages
    assert faults.host_hold(POOL) and faults.host_hold("mac-studio") is None


def test_publish_to_a_tokenless_host_skips_it_and_still_publishes_the_others(door_fleet):
    _drop_pair(door_fleet, POOL)
    a, b = _card(), _card()
    with kbc.connect_closing() as conn:
        errors = priority.publish_waiting(conn, {POOL: [{"id": a, "asap": False}],
                                                 "mac-studio": [{"id": b, "asap": False}]})
    assert faults.latched() is None, faults.latched()
    assert (POOL, None) in errors and "kanban@" in errors[(POOL, None)]
    with kbc.connect_closing() as conn:
        assert door.unit_id(conn, b) in door_fleet.allocd.waiting("mac-studio")


def test_a_refusal_with_the_pair_token_present_still_latches(door_fleet, monkeypatch):
    """The latch stays for what is not one host's credential: here allocd refuses a verb (a typed auth answer)
    while the pair token file is fine, so the hold cannot be repaired by minting and the door latches as before."""
    def refuse(*a, **k):
        raise alloc_client.AuthorizeRefused("auth", "door refused")
    monkeypatch.setattr(alloc_client, "publish_demand", refuse)
    tid = _card()
    with kbc.connect_closing() as conn:
        priority.publish_waiting(conn, {POOL: [{"id": tid, "asap": False}]})
    assert faults.latched() and "door publish refused" in faults.latched()


def test_a_placement_verdict_refuses_a_held_host(door_fleet, monkeypatch):
    """No placement there: the unified per-host verdict closes a host whose pair credential is bad, before the
    scorer or allocd picks among hosts."""
    from hermes_cli import kanban_headroom as kh
    from hermes_cli.fleet_placement import placement
    _drop_pair(door_fleet, POOL)
    table = placement.load_hosts()
    sig = type("S", (), {"placement_table": table, "placement_reservations": None,
                         "policy": type("Pol", (), {"stale_after_s": 120.0})()})()
    plan = type("P", (), {"signal": sig, "detail": {}, "_sim_leases": {}})()
    monkeypatch.setattr(placement, "may_start", lambda *a, **k: (True, "ok"))
    ok, why = kh._class_verdict(plan, POOL, None, now=0.0)
    assert not ok and "kanban@" in why and POOL in why
    ok, why = kh._class_verdict(plan, "mac-studio", None, now=0.0)
    assert ok, why


def test_a_pair_token_latch_persisted_by_an_older_build_is_retired_on_the_next_read(door_fleet):
    """Prism 24e21d30ba84: a latch saved before this change ("door publish refused: provisioned demand publisher token
    required") keeps its fingerprint across the upgrade, so it would hold every host forever. It is retired; a card
    for a healthy host starts on the next tick and the tokenless host is held instead."""
    _drop_pair(door_fleet, POOL)
    faults.latch("door publish refused: provisioned demand publisher token required")
    with faults._state() as doc:
        assert doc.get("config")
    local = _card("Local card: placeable on the Studio.")
    spawned = []
    _tick(spawned, _plan(remote=False))
    assert faults.latched() is None
    assert (local, "local") in spawned, spawned


def test_a_fleet_wide_latch_is_not_retired(door_fleet):
    faults.latch("door publish: host table unavailable: boom")
    assert faults.latched() and "host table" in faults.latched()


@pytest.mark.parametrize("tail", ["missing for a protected consumer", "empty", "malformed",
                                  "unreadable: [Errno 13] Permission denied"])
def test_a_path_specific_pair_token_latch_is_retired_too(door_fleet, tail):
    """Prism 83af11610b2b: once a pair token was read, alloc_client reports its loss with the path
    (``.../tokens/kanban@<host>: missing for a protected consumer``, or empty / malformed / unreadable). An older
    build persisted that text as the fleet latch; it is that host's hold and is retired the same way."""
    p = door_fleet.root / alloc_client.TOKENS_REL / f"kanban@{POOL}"
    faults.latch(f"door publish refused: {p}: {tail}")
    assert faults.latched() is None


@pytest.mark.parametrize("reason", ["door publish refused: /r/var/alloc/tokens/kanban: missing for a protected consumer",
                                    "door publish refused: /r/var/alloc/tokens/kanban: empty",
                                    "door publish refused: fleet root not provisioned"])
def test_an_owner_token_or_root_latch_is_not_retired(door_fleet, reason):
    faults.latch(reason)
    assert faults.latched() == reason
