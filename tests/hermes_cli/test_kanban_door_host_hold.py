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


# A measured capacity fact: only then does the publisher send publish_demand (Prism f229a77ce7cb).
_MEASURED = {POOL: priority.door_verdict(True, "cpu", {}, 16)}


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
        priority.publish_waiting(conn, {POOL: [{"id": tid, "asap": False}]}, verdicts=_MEASURED)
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


# -- t_c2702888 (Prism 35486eaf83ed): the hold applies before host selection on EVERY placement path ---------------

POOL2 = "ace-media"


def _two_pool_hosts(fleet):
    """Add a second pool host to the door fleet's table, with its pair token."""
    import json
    p = fleet.root / "config" / "fleet-hosts.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["hosts"][POOL2] = {**doc["hosts"][POOL], "aliases": []}
    p.write_text(json.dumps(doc), encoding="utf-8")
    (fleet.root / alloc_client.TOKENS_REL / f"kanban@{POOL2}").write_text("pair-token\n", encoding="utf-8")


def _plan2(signal=None):
    """Legacy plan: two pool hosts ordered [ace-ai, ace-media], both free, both serving the assignee."""
    from hermes_cli import kanban_worker_pool as kwp
    hosts = [kwp.PoolHost(name=n, ssh_host=n, ssh_user=kwp.SSH_USER, slots=4, capacity_pct=0.8,
                          absence="required", profiles=("default",), state="active", enabled=True, priority=0)
             for n in (POOL, POOL2)]
    cfg = kwp.PoolConfig(hosts=(POOL, POOL2), profiles=("default",), pool_hosts=tuple(hosts))
    p = kwp.plan(hosts, {}, probe=lambda h: (1.0, 16), config=cfg)
    p.band, p.spill_reason, p.default_remote = "admitting", None, True
    return p


def test_legacy_placement_skips_the_held_host_and_the_card_starts_on_the_next(door_fleet):
    """Prism 35486eaf83ed. Legacy mode (no placement table, no unified admission): the first pool host has no pair
    token. RED before t_c2702888: the picker chose ace-ai every tick, start() returned the claim, nothing started."""
    _two_pool_hosts(door_fleet)
    _drop_pair(door_fleet, POOL)
    tid, spawned = _card(), []
    for _ in range(2):
        _tick(spawned, _plan2(), local_full=True)
        if spawned:
            break
    assert spawned == [(tid, POOL2)], spawned
    assert faults.latched() is None


def test_every_take_path_skips_the_held_host(door_fleet):
    """The pool's own take(): the no-signal picker, the signal-without-table picker and a pin all refuse the held
    host before selection; the healthy host is chosen instead."""
    from hermes_cli import kanban_worker_pool as kwp
    _two_pool_hosts(door_fleet)
    _drop_pair(door_fleet, POOL)
    p = _plan2()
    assert p.take("default").name == POOL2                  # signal None: first-fit loop
    p = _plan2()
    p.signal = kwp.TargetSignal(policy=None, ledger_dir=door_fleet.root / "var" / "placement")
    for n in (POOL, POOL2):
        p.detail.setdefault(n, {})["band"] = kwp.BAND_OK   # both cool: ace-ai would win on order alone
    assert p.take("default").name == POOL2                  # signal, no table: the band picker
    p = _plan2()
    assert p.take("default", pin=POOL) is None
    assert POOL in str(p.refusal) and "kanban@" in str(p.refusal), p.refusal
    assert p.take("default", pin=POOL2).name == POOL2


def test_spawn_only_never_reads_pair_tokens_for_placement(door_fleet):
    """The hold is the door's: with the door off (spawn-only) a tokenless host is placeable as before."""
    door_fleet.registry("spawn-only")
    _two_pool_hosts(door_fleet)
    _drop_pair(door_fleet, POOL)
    assert _plan2().take("default").name == POOL


# -- t_c2702888 (Prism 8d81179389d7): a card moving off a host whose token went missing holds that unit only -------

def test_a_card_moved_off_a_tokenless_host_holds_only_its_unit_never_the_fleet(door_fleet):
    """The card's unit waits on ace-ai; ace-ai's pair token then goes missing and the card moves to the Studio. The
    withdrawal on ace-ai cannot be sent, so allocd answers the Studio enqueue 409 invalid (one live id on two hosts).
    RED before t_c2702888: that answer latched the whole door. Now only that unit is held (publish error, start
    returns the claim without penalty), another card still publishes and starts, and minting the token completes
    the move."""
    moved, other = _card(), _card("Local card: placeable on the Studio.")
    with kbc.connect_closing() as conn:
        assert priority.publish_waiting(conn, {POOL: [{"id": moved, "asap": False}]}) == {}
    uid = _uid_now(moved)
    assert uid in door_fleet.allocd.waiting(POOL)
    _drop_pair(door_fleet, POOL)
    with kbc.connect_closing() as conn:
        errors = priority.publish_waiting(conn, {"mac-studio": [{"id": moved, "asap": False},
                                                                {"id": other, "asap": False}]})
    assert faults.latched() is None, faults.latched()
    assert ("mac-studio", uid) in errors and POOL in errors[("mac-studio", uid)], errors
    with kbc.connect_closing() as conn:
        assert door.unit_id(conn, other) in door_fleet.allocd.waiting("mac-studio")
    spawned = []
    _tick(spawned, _plan(remote=False))
    assert faults.latched() is None, faults.latched()
    assert (other, "local") in spawned and (moved, "local") not in spawned, spawned
    task = _status(moved)
    assert task.status == "ready" and task.block_kind is None
    (door_fleet.root / alloc_client.TOKENS_REL / f"kanban@{POOL}").write_text("pair-token\n", encoding="utf-8")
    _tick(spawned, _plan(remote=False))
    assert (moved, "local") in spawned, spawned
    assert uid not in door_fleet.allocd.waiting(POOL)


def _uid_now(tid):
    with kbc.connect_closing() as conn:
        return door.unit_id(conn, tid)


# -- t_c2702888 (Prism 964b534f2a16): only a real allocd answer clears transport state ---------------------------

def _expired_publish_backoff():
    """A publish transport fault whose backoff has run out: the next tick publishes again."""
    faults.note_transport("allocd timed out", "publish")
    with faults._state() as doc:
        doc["transport"]["publish"]["next_at"] = 0.0
    assert faults.hold_reason() is None


def _transport_verbs():
    with faults._state() as doc:
        return set((doc.get("transport") or {}).keys())


def test_a_locally_refused_publish_does_not_clear_transport_state(door_fleet, monkeypatch):
    """The pair token goes missing between the host-hold check and the call: alloc_client refuses before any request
    reaches allocd. RED before t_c2702888: the non-empty plan counted as a success and cleared the publish backoff."""
    _expired_publish_backoff()
    assert "publish" in _transport_verbs()
    real = faults.host_hold
    seen = []

    def racing_hold(hid):
        seen.append(hid)
        if len(seen) == 1:
            return None                              # the pre-check sees a token; it is gone by the call
        return real(hid)
    monkeypatch.setattr(faults, "host_hold", racing_hold)
    calls = len(door_fleet.allocd.calls)
    _drop_pair(door_fleet, POOL)
    tid = _card()
    with kbc.connect_closing() as conn:
        errors = priority.publish_waiting(conn, {POOL: [{"id": tid, "asap": False}]}, verdicts=_MEASURED)
    assert (POOL, None) in errors, errors
    assert len(door_fleet.allocd.calls) == calls, "no request reached allocd"
    assert faults.latched() is None
    assert "publish" in _transport_verbs(), "a local refusal is no answer: the publish backoff stays"


def test_a_real_publish_answer_clears_transport_state(door_fleet):
    _expired_publish_backoff()
    tid = _card()
    with kbc.connect_closing() as conn:
        assert priority.publish_waiting(conn, {POOL: [{"id": tid, "asap": False}]}) == {}
    assert "publish" not in _transport_verbs()


# -- t_c2702888 (Prism 8f685a28da5d): a fallback card keeps its FCFS position while it waits ----------------------

def test_a_waiting_fallback_card_keeps_its_unit_and_arrival_on_the_healthy_host(door_fleet):
    """Legacy two-host fixture, ace-ai tokenless, authorization holding the card. RED before the fix:
    waiting_by_host assigned the card to the held ace-ai, the publisher skipped that host and withdrew the card's
    unit on ace-media, and the start enqueued it again with a fresh arrival, every tick."""
    _two_pool_hosts(door_fleet)
    _drop_pair(door_fleet, POOL)
    door_fleet.allocd.hold = True
    tid, spawned, seen = _card(), [], []
    for _ in range(2):
        _tick(spawned, _plan2(), local_full=True)
        uid = _uid_now(tid)
        seen.append((door_fleet.allocd.waiting(POOL2).get(uid) or {}).get("at"))
    assert spawned == [] and faults.latched() is None
    assert seen[0] is not None and seen[0] == seen[1], seen      # same arrival: FCFS position kept
    pub = [b for p, b in door_fleet.allocd.calls if p == "/demand/publish"]
    assert not any(b.get("host") == POOL for b in pub), "no door call aimed at the held host"
    assert not any(b.get("op") == "withdraw" and b.get("host") == POOL2 for b in pub), pub
    # Prism f229a77ce7cb: no signal = no measured verdict, so the door keeps its conservative cpu fallback, the one
    # admission.plan orders behind; an "unknown" verdict let every later workload pass the card.
    verdict = door_fleet.allocd.store()["by_host"][POOL2]["verdict"]
    assert verdict["binding"] == "cpu" and verdict["admittable"] is False, verdict


# -- t_c2702888 (operator review of e2856575, Prism f229a77ce7cb): ONE structural-hold predicate for take() and the
#    publisher's host assignment, so a spawn-backoff host does not pull the card's unit off the host it starts on ------

POOL3 = "nas-fleet"


def _three_pool_hosts(fleet):
    import json
    _two_pool_hosts(fleet)
    p = fleet.root / "config" / "fleet-hosts.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["hosts"][POOL3] = {**doc["hosts"][POOL], "aliases": []}
    p.write_text(json.dumps(doc), encoding="utf-8")
    (fleet.root / alloc_client.TOKENS_REL / f"kanban@{POOL3}").write_text("pair-token\n", encoding="utf-8")


def _plan3():
    """Legacy plan ordered A=ace-ai, B=ace-media, C=nas-fleet; every host probes reachable with free slots."""
    from hermes_cli import kanban_worker_pool as kwp
    hosts = [kwp.PoolHost(name=n, ssh_host=n, ssh_user=kwp.SSH_USER, slots=4, capacity_pct=0.8,
                          absence="required", profiles=("default",), state="active", enabled=True, priority=0)
             for n in (POOL, POOL2, POOL3)]
    cfg = kwp.PoolConfig(hosts=(POOL, POOL2, POOL3), profiles=("default",), pool_hosts=tuple(hosts))
    p = kwp.plan(hosts, {}, probe=lambda h: (1.0, 16), config=cfg)
    p.band, p.spill_reason, p.default_remote = "admitting", None, True
    return p


def _kanban_blocks(root, host, own_at, now):
    """The door's own decision for a LATER unit of an equal-rank competitor arriving at ``own_at`` on ``host``."""
    from hermes_cli.fleet_placement import admission, admission_demand
    door_now = admission_demand.read_demand(host, root=root, now=now)
    reg = admission_demand.load_priority(root=root)
    return admission.plan("ci", host, {}, 1, door_now, reg, need=admission.Estimate(1.0, 1.0), now=now,
                          own_unit=admission.WaitingUnit(own_at, admission.Estimate(1.0, 1.0), id="ci-late"))


def test_a_spawn_backoff_host_does_not_reset_the_waiting_cards_arrival(door_fleet, monkeypatch):
    """A held (no pair token), B probed reachable but under the spawn ssh backoff, C healthy; authorization keeps the
    card queued on C. RED on e2856575: waiting_by_host skipped A (door hold) but not B (host_fault), so the publisher
    withdrew the unit on C and enqueued it on B; start() moved it back to C with a fresh arrival, every tick, and a
    later unit passed it. take() and the publisher now ask the same structural_hold predicate."""
    import time
    from hermes_cli import kanban_worker_pool as kwp
    monkeypatch.setattr(kwp, "_host_faults", {})
    _three_pool_hosts(door_fleet)
    _drop_pair(door_fleet, POOL)
    kwp.mark_host_fault(POOL2, "ssh unreachable")
    door_fleet.allocd.hold = True
    tid, spawned, seen = _card(), [], []
    _tick(spawned, _plan3(), local_full=True)
    uid = _uid_now(tid)
    seen.append((door_fleet.allocd.waiting(POOL3).get(uid) or {}).get("at"))
    later = time.time()                              # an equal-priority competitor arrives between the two ticks
    calls = len(door_fleet.allocd.calls)
    _tick(spawned, _plan3(), local_full=True)
    seen.append((door_fleet.allocd.waiting(POOL3).get(uid) or {}).get("at"))
    assert spawned == [] and faults.latched() is None
    assert seen[0] is not None and seen[0] == seen[1], seen      # same arrival on C both ticks
    tick2 = [b for p, b in door_fleet.allocd.calls[calls:] if p == "/demand/publish"]
    assert not any(b.get("host") in (POOL, POOL2) for b in tick2), tick2     # nothing published on A or B
    assert not any(b.get("op") == "withdraw" for b in tick2), tick2          # no withdrawal of C's unit
    # tick 2's enqueues on C are the idempotent refresh of a live unit (store_door keeps its arrival, asserted above);
    # a re-enqueue that resets it needs the withdrawal asserted absent
    assert {b.get("host") for b in tick2 if b.get("op") == "enqueue"} <= {POOL3}, tick2
    assert uid not in door_fleet.allocd.waiting(POOL2)
    # The door now holds the later competitor behind the card on C.
    got = _kanban_blocks(door_fleet.root, POOL3, later, time.time())
    assert got.start == 0 and got.reason.startswith("door:kanban"), got


def test_a_pin_keeps_its_unit_through_a_spawn_backoff(door_fleet, monkeypatch):
    """Pin rule preserved: a pinned card has no other host, so a spawn backoff on its pin does not withdraw its
    unit there (only the door hold, which no door call can reach, skips a pin)."""
    from hermes_cli import kanban_worker_pool as kwp
    monkeypatch.setattr(kwp, "_host_faults", {})
    _three_pool_hosts(door_fleet)
    _drop_pair(door_fleet, POOL)
    kwp.mark_host_fault(POOL2, "ssh unreachable")
    card = {"id": _card(), "asap": False, "assignee": "default"}
    out = priority.waiting_by_host([card], _plan3(), routes={card["id"]: ("pin", POOL2)}, local_host="mac-studio")
    assert out.get(POOL2) == [card], out
    out = priority.waiting_by_host([card], _plan3(), routes={card["id"]: ("pin", POOL)}, local_host="mac-studio")
    assert not out.get(POOL), out                    # a door-held pin: no door call can reach it
    # the same card portable: A door-held, B backed off -> C, the host take() picks
    out = priority.waiting_by_host([card], _plan3(), routes={card["id"]: ("portable", None)},
                                   local_host="mac-studio", local_budget=0)
    assert out.get(POOL3) == [card] and not out.get(POOL2), out


# -- Prism ad6c0c1078a2: a host the door table cannot resolve is the config latch, never a missing-token hold --------

def test_an_unresolvable_pool_host_is_the_config_latch_not_a_token_hold(door_fleet):
    import json
    from hermes_cli import kanban_headroom as _kh
    p = door_fleet.root / "config" / "fleet-hosts.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    del doc["hosts"][POOL]
    p.write_text(json.dumps(doc), encoding="utf-8")
    _drop_pair(door_fleet, POOL)
    assert _kh.door_held(_plan(), POOL) is None
    _card()
    _tick([], _plan(), local_full=True)
    why = faults.latched() or ""
    assert "host table" in why and "kanban@" not in why, why


# -- Prism 7d5cdd86f94b: a real answer received before a late local hold still clears transport state -------------

def test_a_real_answer_before_a_late_host_hold_still_counts(door_fleet, monkeypatch):
    """publish_demand reaches allocd and is answered; the pair token then vanishes before the unit enqueue, which
    alloc_client refuses locally (_HostHeld). RED on e2856575: the earlier answer was discarded and the expired
    publish backoff kept its outage. The negative control (no real answer) is
    test_a_locally_refused_publish_does_not_clear_transport_state."""
    _expired_publish_backoff()
    real = door.enqueue_here

    def late_drop(client, conn, hid, uid):
        _drop_pair(door_fleet, POOL)
        return real(client, conn, hid, uid)
    monkeypatch.setattr(door, "enqueue_here", late_drop)
    calls = len(door_fleet.allocd.calls)
    tid = _card()
    with kbc.connect_closing() as conn:
        errors = priority.publish_waiting(conn, {POOL: [{"id": tid, "asap": False}]}, verdicts=_MEASURED)
    assert len(door_fleet.allocd.calls) == calls + 1, "publish_demand reached allocd, the enqueue did not"
    assert any(h == POOL and u is not None for h, u in errors), errors
    assert faults.latched() is None
    assert "publish" not in _transport_verbs(), "allocd answered: the publish backoff clears"
