"""Kanban pool picks through the ONE placement scorer (card t_d6ce856e).

``SpilloverPlan.take()`` used to pick an unpinned host by the sidecar ``priority``
list (first OK-band host, then least ``projected()`` with priority as the tie).
With ``<root>/config/fleet-hosts.json`` present it now asks
``placement.choose()`` (vendored from hermes-home, #3945): headroom gate ->
Job overrides (affinity / continuity / priority) -> the default_first host first while under
its physical cores -> most headroom. The order of ``kanban-pool.json``
``priority`` is no longer read on that path; the list only enumerates hosts.

What stays BEFORE the scorer (hard, unchanged): pins, the reach matrix and
capability ``only`` set, the assignee's profile list, slots, ``state``, and the
pressure band (stale / unreadable / hot-streaked = 0 slots, A1 #3922). Those
hosts reach ``choose()`` as exclusions or closed samples, so the decision rows
still name them.

Samples come from the per-tick probe (``/proc/loadavg`` + the host's
``host-pressure.json`` in one ssh round-trip, age = remote clock - ``at``).
Every take, pinned or scored, is a ledger row for ``RESERVE_TTL_S`` written
BEFORE launch (``placement.admit`` / ``book_pin``), renewed by the tick every
``RENEW_EVERY_S`` while its run is live (``renew_running``), and released after
the run end COMMITS (``_end_run`` -> ``on_commit``); an orphan (holder gone, no
release) is reaped at TTL by the same tick. Every admit, refusal, release and
reap is a row in ``var/placement/admissions.jsonl`` (allocation 2.3). A dry run writes nothing and adds
only its own simulated takes, so N picks see N headrooms there too.

No table (hermes-home not yet deployed) = the previous pick, logged once.

Router Core Card B1 (t_4187c8f1): ``kanban.placement.allocd`` (off | shadow |
on, default off, read per tick) routes the UNPINNED scorer take through allocd
(``alloc_client``, vendored). off = the path above, unchanged, allocd never
consulted. shadow = allocd scores the same row first (``shadow: true``, nothing
booked), the old path acts, and one line per decision lands in
``<root>/var/alloc/shadow/kanban.jsonl``. on = ``alloc_client.admit`` decides
and books; release / renew of that reservation go through ``alloc_client``.
allocd is given the candidates AFTER pins, reach / capability ``only``, board
roots and the assignee's profile list, and after the pool's structural limits
(host state, reachability, pool slots); the local pressure band is allocd's to
decide. A dry run never consults allocd.
"""

from __future__ import annotations

import atexit
import contextvars
import dataclasses
import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from hermes_cli.fleet_placement import admission, placement
from hermes_cli.kanban_board_ref import BoardRef, swept

_log = logging.getLogger(__name__)

CONSUMER = "kanban"
# Expected run length of a pool worker: measured over 244 ended worker_placed
# runs on the default board 2026-10-12 (p50 11 min, p75 34, p90 73).
RESERVE_TTL_S = 30 * 60
# A live run's reservation is renewed to now + RESERVE_TTL_S at most this often
# (renew_running), so it never lapses while the run is live.
RENEW_EVERY_S = 5 * 60
# Card priority (higher = more urgent; P0 lanes run at >= 100) -> Job.priority
# (placement: 0/1 claim the fastest eligible core class).
JOB_PRIORITY_BANDS = ((100, 0), (90, 1))
RESERVATION_KEY = "placement_reservation"
# The axes the kanban probe reads (/proc/loadavg + host-pressure.json). The
# collector's file carries no %system, so that axis is declared unavailable
# rather than closing every host as unmeasured (placement.REQUIRED_AXES).
PROBE_AXES = tuple(a for a in placement.REQUIRED_AXES if a != "system_pct")
# kanban.placement.allocd (t_4187c8f1).
ALLOCD_OFF, ALLOCD_SHADOW, ALLOCD_ON = "off", "shadow", "on"
ALLOCD_MODES = (ALLOCD_OFF, ALLOCD_SHADOW, ALLOCD_ON)
# worker_placed key naming who booked the reservation; absent = the in-process ledger.
RESERVATION_VIA_KEY = "placement_reservation_via"
VIA_ALLOC_CLIENT = "alloc_client"
# Run event: alloc_client renewed a run's reservation by RE-ADMITTING it under a new
# id (``{"from": old, "to": new}``). Its alias map is process-local, so the run's
# reservation id after the replacement lives here, read back by run_reservation /
# running_reservations after a restart (Prism 43f676a1839e).
RESERVATION_REPLACED_EVENT = "placement_reservation_replaced"
# Run events of a run-end release allocd did not run (``{placement_reservation, actual}``) and of its later end.
RELEASE_OWED_EVENT = "placement_release_owed"
RELEASE_SETTLED_EVENT = "placement_release_settled"
# Run event of a LOCAL (this host) start that booked its lease on the shared ledger (t_02aa6d86, doctrine rule 15):
# ``{"host", placement_reservation}``. Deliberately not worker_placed: "no worker_placed" still means "ran here".
LOCAL_ADMITTED_EVENT = "local_admitted"
# The run events that carry a ledger reservation the run owns (release at run end, renew while live).
RESERVATION_EVENTS = ("worker_allocated", LOCAL_ADMITTED_EVENT)
# Every name a reservation row is READ under (rename wave 3, t_7be48220): worker_placed and worker_allocated.
RESERVATION_READ_KINDS = ("worker_placed", "worker_allocated", LOCAL_ADMITTED_EVENT)
_PLACED_READ_KINDS = ("worker_placed", "worker_allocated")
LOCAL_HOST_ALIAS = "local"
SHADOW_REL = Path("var") / "alloc" / "shadow" / f"{CONSUMER}.jsonl"


def table_path(root: Path) -> Path:
    return Path(root) / placement.TABLE_REL


def load_table(root: Path) -> Optional[placement.HostTable]:
    """The host table, or None (absent/invalid: the caller keeps the old pick)."""
    p = table_path(root)
    if not p.is_file():
        return None
    try:
        return placement.load_hosts(p)
    except placement.PlacementError as exc:
        _log.warning("kanban pool: placement table refused, old pick kept: %s", exc)
        return None


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


# host-pressure.json fields the scorer reads beyond the v1 axes: D-state netting (#4696) and scorer v2's
# occupancy / PSI avg60 (t_f8a3b6c3). Absent from a probe = None, which the scorer treats as unmeasured.
V2_FIELDS = ("d_threads", "runnable_ewma", "procs_running", "psi_cpu_some60")
# kanban.admission: utilization axes (admission.admit; Prism a864560114d1). Absent = None = ``unmeasured:<axis>``.
# ``ncpu`` is carried only when the pressure row has it: it is the denominator of that row's ``cpu_busy`` and,
# when absent, the probe's own getconf count already in the detail row stands (never overwritten with None).
# ``psi_mem_some60`` is the exception: absent = no slow memory line, avg10 alone decides (t_ea06b721).
UTIL_FIELDS = ("cpu_busy", "psi_mem_some60", "psi_io_some10", "gpu_free_mib",   # gpu_free_mib: a GPU card is measured, not unmeasured (85f2492e610e)
               "procs", "maxproc")   # the process-table guard admit_class applies (Prism ce581503f8d8)
# t_3ba7e819 swap telemetry (placement.SWAP_FIELDS), carried RAW as placement's pressure-row path does: a malformed
# value stays malformed, since None means absent. No verdict charges them (hermes-home t_6ae6345d).
SWAP_FIELDS = placement.SWAP_FIELDS


def sample_fields(load5: Optional[float], remote_now: Optional[float], text: str, *,
                  stale_after_s: float, local_now: Optional[float] = None) -> Dict[str, Any]:
    """The placement inputs one probe carries, for the plan's ``detail`` row.

    ``sample_at`` is on the PLANNER's clock (``local_now`` - the age the remote
    clock measured), never the remote host's ``at``: admit() re-checks sample
    age against its own clock at decision time."""
    out: Dict[str, Any] = {"load5": load5, "mem_available_gb": None, "psi_cpu_some10": None,
                           "psi_mem_some10": None, "system_pct": None, "sample_at": None,
                           "sample_status": "absent"}
    out.update({k: None for k in V2_FIELDS + UTIL_FIELDS + SWAP_FIELDS})
    try:
        doc = json.loads(text) if text else None
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        return out
    for k in ("mem_available_gb", "psi_cpu_some10", "psi_mem_some10", "system_pct") + V2_FIELDS + UTIL_FIELDS:
        out[k] = _num(doc.get(k))
    out.update({k: doc.get(k) for k in SWAP_FIELDS})
    # the latency-SLO guard (a voice service): True refuses in admit_class; only a real bool is carried
    if isinstance(doc.get("slo_breach"), bool):
        out["slo_breach"] = doc["slo_breach"]
    # t_163921b8 serving gate (Prism 0e8402372c2d): the linux sampler's ``serving``. Dropped here, every
    # closed_while_serving host read "closed:serving unmeasured" on every probe, idle or not. Real bool only.
    if isinstance(doc.get("serving"), bool):
        out["serving"] = doc["serving"]
    if _num(doc.get("ncpu")) is not None and doc["ncpu"] > 0:
        out["ncpu"] = _num(doc["ncpu"])
    if isinstance(doc.get("os"), str) and doc["os"]:
        out["os"] = doc["os"]
    # the darwin sampler's power block, for a power_policy ac_only host (Prism 24ab4994fb91): dropped here, every
    # such host read "power unmeasured" and was closed. Malformed = None (unmeasured), placement._power_fields' rule.
    out.update(placement._power_fields(doc.get("power")))
    # t_31911eb0 fleet_cap inputs (Prism ae0dcf2b0566): the sampler's ``fleet`` block and the MEASURED mem_total_gb
    # (a percent RAM cap refuses a total filled from the host table). Dropped here, a capped host read
    # ``unmeasured:fleet_cap_*`` on every probe. Malformed = None, placement._fleet_fields' rule.
    out.update(placement._fleet_fields(doc.get("fleet")))
    out["mem_total_gb"] = _num(doc.get("mem_total_gb"))
    # t_89e21f3d reach gate (Prism 6b2431641c99): the member loop's ``operator_reach`` block. Dropped here, a fresh
    # probe's ok:false never reached reach_refusal() and a host with no way to the operator kept taking workers.
    out.update(placement._reach_fields(doc.get("operator_reach")))
    at = _num(doc.get("at"))
    if at is None or remote_now is None or not math.isfinite(remote_now):
        out["sample_status"] = "stale"
        return out
    age = remote_now - at
    out["sample_at"] = (local_now - age) if _num(local_now) is not None else at
    out["sample_status"] = "stale" if age > stale_after_s else "fresh"
    return out


def sample_from_detail(d: Mapping) -> Optional[placement.Sample]:
    status = d.get("sample_status")
    if status is None:
        return None
    return placement.Sample(
        mem_available_gb=_num(d.get("mem_available_gb")), load1=_num(d.get("load1")),
        load5=_num(d.get("load5")), psi_cpu_some10=_num(d.get("psi_cpu_some10")),
        psi_mem_some10=_num(d.get("psi_mem_some10")), system_pct=_num(d.get("system_pct")),
        at=_num(d.get("sample_at")), status=str(status),
        note="" if status == "fresh" else str(d.get("pressure") or ""),
        ncpu=_num(d.get("ncpu")), os=d.get("os") if isinstance(d.get("os"), str) else None,
        slo_breach=d.get("slo_breach") if isinstance(d.get("slo_breach"), bool) else None,
        power_source=d.get("power_source") if d.get("power_source") in ("ac", "battery", "ups") else None,
        sleep_disabled=d.get("sleep_disabled") if isinstance(d.get("sleep_disabled"), bool) else None,
        serving=d.get("serving") if isinstance(d.get("serving"), bool) else None,
        fleet_cpus=_num(d.get("fleet_cpus")), fleet_ram_gb=_num(d.get("fleet_ram_gb")),
        mem_total_gb=_num(d.get("mem_total_gb")),
        operator_reach=d.get("operator_reach") if isinstance(d.get("operator_reach"), bool) else None,
        operator_endpoint=d.get("operator_endpoint") if isinstance(d.get("operator_endpoint"), str) else None,
        **{k: _num(d.get(k)) for k in V2_FIELDS + UTIL_FIELDS},
        **{k: d.get(k) for k in SWAP_FIELDS})


def job_priority(card_priority) -> Optional[int]:
    p = _num(card_priority)
    if p is None:
        return None
    for floor, level in JOB_PRIORITY_BANDS:
        if p >= floor:
            return level
    return None


def previous_host(conn, task_id: str) -> Optional[str]:
    """The pool host this card's latest placed run ran on (continuity)."""
    from hermes_cli import kanban_placement_reasons as _pr
    from hermes_cli import kanban_run_workers as _krw
    try:
        named = _krw.last_pool_host(conn, task_id)
        if named is not None:
            return named
        row = conn.execute(
            f"SELECT payload FROM task_events WHERE task_id = ? AND kind IN ({_pr.kind_marks(_pr.WORKER_PLACED_EVENT)}) "
            "ORDER BY id DESC LIMIT 1", (task_id, *_pr.kind_names(_pr.WORKER_PLACED_EVENT))).fetchone()
        host = json.loads(row[0] or "{}").get("host") if row else None
    except Exception:
        return None
    host = host if isinstance(host, str) and host else None
    _krw.compare_pool_host(conn, task_id, host)
    return host


def job_for_row(conn, row, *, affinity_targets: Optional[Mapping[str, str]] = None) -> placement.Job:
    """``Job`` for a ready row: affinity = the one remote host a skill manifest
    targets (``host_affinity: <host>``), continuity = the previous placed run's
    host, priority = the card priority band, profile = the assignee (its
    measured per-profile kanban class when the table has one, t_edc220cc)."""
    try:
        prio = row["priority"]
    except (IndexError, KeyError):
        prio = None
    targets = {h.lower() for h in (affinity_targets or {}).values() if h}
    try:
        body = row["body"]
    except (IndexError, KeyError):
        body = None
    try:
        profile = row["assignee"] or None
    except (IndexError, KeyError):
        profile = None
    # A card may override the kanban class footprint with a body line
    # ``footprint: ram_gb=8 threads=4`` (allocation 2.3); a malformed one is
    # refused by the scorer, never read as the default.
    return placement.Job(affinity=next(iter(targets)) if len(targets) == 1 else None,
                         continuity=previous_host(conn, row["id"]), priority=job_priority(prio),
                         footprint=placement.footprint_from_text(body), profile=profile)


def _add(acc: Dict[str, placement.Footprint], key: str, fp: placement.Footprint) -> None:
    prev = acc.get(key)
    acc[key] = fp if prev is None else placement.Footprint(prev.ram_gb + fp.ram_gb, prev.threads + fp.threads)


def _inputs(plan, names):
    sig = plan.signal
    table = sig.placement_table
    canon = {n: table.resolve(n) or n for n in names}
    samples: Dict[str, Optional[placement.Sample]] = {}
    exclusions: Dict[str, str] = {}
    for n in names:
        d = plan.detail.get(n) or {}
        s = sample_from_detail(d)
        samples[canon[n]] = s
        if plan.slots.get(n, 0) <= 0 and (s is None or s.status == "fresh"):
            exclusions[canon[n]] = str(d.get("pressure") or "no free slot")
    # No exclusions_path: hermes-home #11416 (FWA B5-P3) retired var/placement/exclusions.json; a fleet pause closes a
    # host through its fwa fence hold, which kanban_pause_hold reads for this dispatcher.
    kw = dict(candidates=[canon[n] for n in names],
              previous=table.resolve(plan.last_pick) if plan.last_pick else None,
              exclusions=exclusions, require_axes=PROBE_AXES, stale_after_s=sig.policy.stale_after_s)
    return table, samples, kw


def choose(plan, names, job: Optional[placement.Job]) -> placement.Decision:
    """``placement.choose`` over ``names`` with NO write (dry run, diagnostics):
    the live ledger plus this plan's SIMULATED takes only. A take that wrote a
    ledger row is already in the ledger read; adding it again would double-count
    it (Prism 08bbc332020f / 32dbcfc15ac3). Keys are the TABLE's canonical ids.
    A corrupt ledger / exclusions file raises PlacementError."""
    table, samples, kw = _inputs(plan, names)
    sig = plan.signal
    now = sig.clock()
    fp = table.footprint(CONSUMER)
    resv: Dict[str, placement.Footprint] = {}
    for h, f in dict(plan.placement_reserved()).items():
        _add(resv, table.resolve(h) or h, f)
    used: Dict[str, float] = {}
    # Slot use is read even when the footprints come from a fixed placement_live
    # snapshot, so --placement never shows eligible where admit() refuses (Prism 404998a66d0e).
    if sig.placement_reservations is not None:
        for h, k in placement.live_admissions(CONSUMER, sig.placement_reservations, now=now, table=table).items():
            used[h] = used.get(h, 0.0) + k
    for n, k in plan._simulated.items():
        if k:
            c = table.resolve(n) or n
            _add(resv, c, placement.Footprint(k * fp.ram_gb, k * fp.threads))
            used[c] = used.get(c, 0.0) + k
    return placement.choose(table, CONSUMER, samples, job=job, reservations=resv, admitted=used,
                            now=now, **kw)


def admit(plan, names, job: Optional[placement.Job], job_id: Optional[str]):
    """ONE locked read-choose-reserve (``placement.admit``) BEFORE launch, so two
    dispatchers on different boards cannot both spend the same headroom (Prism
    e35e13b216d4 / 62f48e3043e0). Every earlier take of this tick, pinned ones
    included, is already a ledger row. Returns ``(Decision, reservation id or
    None)``; a failed claim or spawn refunds through ``SpilloverPlan.release``."""
    refuse_own_ledger(plan)
    sig = plan.signal
    table, samples, kw = _inputs(plan, names)
    rpath = Path(sig.placement_reservations)
    # The production clock is time.time: leave ``now`` unset so placement takes it
    # AFTER the ledger lock (Prism 7859db6445fc). An injected clock is honoured.
    now = None if sig.clock is time.time else sig.clock()
    return placement.admit(table, CONSUMER, samples, ttl_s=RESERVE_TTL_S, job_id=job_id, path=rpath, now=now,
                           admissions_path=rpath.parent / placement.ADMISSIONS_REL.name, job=job, **kw)


class ClassRefusal(placement.PlacementError):
    """The ONE rule (may_start) refused a take on the locked ledger (Prism c8d0343d7fb6)."""


def book_pin(plan, name: str, job_id: Optional[str], job: Optional[placement.Job] = None, *,
             check: bool = False) -> str:
    """Book a PINNED take's footprint in the ledger (no scorer: a pin keeps its
    precedence), so the next unpinned admit() and other boards' dispatchers see
    it (Prism 4609a040ad20 / b8c13f6c2e7a / 9b1349450aff). Returns the id.
    ``check`` (KANBAN_UNIFIED_ADMIT, not skip_admission): may_start runs UNDER the
    ledger lock against the locked ledger, refusal = ClassRefusal and nothing
    booked (Prism c8d0343d7fb6), and the row books the LEARNED estimate may_start
    admitted on, not the declared footprint (Prism 8e0e895ec5d4), as admit() does."""
    sig = plan.signal
    table = sig.placement_table
    refuse_own_ledger(plan)
    if plan_allocd_mode(plan) == ALLOCD_ON and _moved_off_the_allocator(table):
        return _book_pin_allocd(plan, name, job_id, job, check=check)
    rpath = Path(sig.placement_reservations)
    fp = table.footprint(CONSUMER, job.footprint if job is not None else None,
                         profile=job.profile if job is not None else None)
    aps = rpath.parent / placement.ADMISSIONS_REL.name
    hid = table.resolve(name) or name
    if not check:
        return placement.reserve(hid, CONSUMER, fp, ttl_s=RESERVE_TTL_S, job_id=job_id, path=rpath,
                                 now=None if sig.clock is time.time else sig.clock(), admissions_path=aps)
    with placement._locked(rpath):
        now = sig.clock()                            # after the lock, as reserve() takes it
        ok, why = _class_verdict(plan, name, job, now=now)   # reads the locked ledger itself
        if not ok:
            raise ClassRefusal(why)
        ctx = placement.admit_context(CONSUMER, fp, now=now, job=job, table=table, root=rpath.parents[2])
        need = ctx.need(hid)                         # the same call may_start made: the number it admitted on
        booked = placement.Footprint(ram_gb=need.ram_gb, threads=need.cpus, scratch_gb=fp.scratch_gb,
                                     gpu_mb=need.gpu_mib)
        return placement._reserve_unlocked(rpath, hid, CONSUMER, booked, ttl_s=RESERVE_TTL_S, job_id=job_id,
                                           now=now, admissions_path=aps, decision=None, job_class=ctx.job_class)


def _moved_off_the_allocator(table) -> bool:
    """Whether this is a home the board moved to that is not the allocator's computer. A home that never moved
    books a pin in its own file whatever its host name is: there the pin's placement is what it was before any
    board could move."""
    from hermes_cli.fleet_placement import alloc_client
    from hermes_cli.kanban_coordinator import guest_home
    return bool(guest_home()) and not alloc_client.ledger_is_local(table)


def refuse_own_ledger(plan) -> None:
    """PlacementError when a take of ``plan`` would be booked in this computer's own ledger file and nobody else
    reads that file: a home the board moved to, off the allocator's computer, whose dispatcher runs with
    ``kanban.placement.allocd`` not on. The tick line judges the board home's config; a gateway started under a
    named profile takes by that profile's (Prism cb940110b94f)."""
    if plan_allocd_mode(plan) != ALLOCD_ON and _moved_off_the_allocator(plan.signal.placement_table):
        raise placement.PlacementError(
            f"kanban.placement.allocd is {plan_allocd_mode(plan)} for this dispatcher on a home the board moved to: "
            "the take would be booked in a ledger file nobody else reads")


def _book_pin_allocd(plan, name: str, job_id: Optional[str], job: Optional[placement.Job], *, check: bool) -> str:
    """A pinned take on a home the board moved to that is not the allocator's computer (t_91a5a276): the ledger file under this root is read by nobody, so the pin is booked by allocd with the pin as
    its one candidate. The row is then the allocator's like any unpinned take's, renewed and released through it.
    With ``check`` it is admitted by the allocator's rule, as on the allocator's own computer; without it
    (``kanban admit --host``, Prism 2a978c0bd86d) the allocator books the declared footprint and judges nothing.
    Refusal = ClassRefusal; no answer = PlacementError (both fail closed)."""
    hid = plan.signal.placement_table.resolve(name) or name
    unjudged = {} if check else {"book": {"host": hid, "check": False, "declared": True}}
    try:
        r = allocd_admit(plan, [name], job, job_id, **unjudged)
    except Exception as exc:        # alloc_client.Refused / Unreachable
        raise placement.PlacementError(f"allocd {type(exc).__name__}: {exc}") from exc
    rid = getattr(r, "reservation_id", None)
    if not getattr(r, "host", None) or not rid:
        raise ClassRefusal(f"allocd: {getattr(r, 'reason', None) or 'no host'}")
    why = f"allocd picked {r.host}, not the pin"
    if pool_key(plan.signal.placement_table, [name], r.host):
        why = confirm_class(plan, name, job, rid, via_alloc=True, decision=r) if check else None
    if why:
        release_alloc(rid)
        raise ClassRefusal(why)
    plan._alloc[rid] = True         # the take counts the pin on its host itself; release() undoes that and asks allocd
    return rid


def confirm_class(plan, name: str, job: Optional[placement.Job], rid: Optional[str], *,
                  via_alloc: bool = False, decision: Any = None) -> Optional[str]:
    """Prism c8d0343d7fb6: the class rule for a take whose row ``rid`` the old locked rule (placement.admit, or
    allocd) just booked, re-run UNDER the ledger lock against the locked ledger with that row left out (the take as
    it would be admitted now). Refused -> the row is dropped in the SAME lock section and the refusal returned; None
    = admitted. Every competing take confirms serially under one lock, and a refused one leaves before the next
    confirms, so two takes where only one fits admit exactly one. Inert (None) without the one rule or a ledger.
    An unreadable ledger raises PlacementError (the caller fails closed).
    ``via_alloc``: allocd booked ``rid`` (``decision`` = its AdmitResult). Off the router host
    (``alloc_client.ledger_is_local()`` false) the row is in allocd's ledger, never this dispatcher's file, so there is
    nothing local to confirm against (Prism 72e85daf44a6 / d618d0a51436). The take stands only on the ROUTER's class
    verdict: allocd ran admit_class on its ledger for this row and said so with ``unified: true`` (hermes-home
    allocd, asked by allocd_admit). A grant without it came from placement.admit()'s older rule, and unified_filter's
    local pre-check cannot see allocd's ledger, so it is refused and released (Prism 11efd32500fc).
    On the router host the two ledgers are one file and the check below runs."""
    sig = plan.signal
    if not rid or not unified_active(plan) or getattr(sig, "placement_reservations", None) is None:
        return None
    table = sig.placement_table
    if via_alloc:
        from hermes_cli.fleet_placement import alloc_client
        if not alloc_client.ledger_is_local(table):
            detail = getattr(decision, "detail", None)
            if getattr(decision, "source", None) == "allocd" and isinstance(detail, Mapping) \
                    and detail.get("unified") is True:
                return None
            return f"closed:allocd grant {rid} carries no router-side class verdict (unified: true)"
    rpath = Path(sig.placement_reservations)
    with placement._locked(rpath):
        now = sig.clock()
        doc = placement._read_ledger(rpath)
        own = next((r for r in doc["rows"] if r.get("id") == rid), None)
        if own is None or not placement._row_live(own, now):
            return f"closed:reservation {rid} not live in the ledger at the class check"
        hid = table.resolve(own["host"]) or own["host"]
        # this take's own lease, by its UNIQUE reservation id (Prism d1bd26bd688c): ledger_leases yields one lease per
        # live row in ledger order, read here under the same lock, so the row's position among the live rows is its
        # lease's. Never by (host, job_id, at): two rows can share those and the wrong one would be left out.
        live = [r for r in doc["rows"] if placement._row_live(r, now)]
        leases = placement.ledger_leases(rpath, now=now, table=table)
        if len(leases) != len(live):
            raise placement.PlacementError(f"ledger changed under the lock ({len(live)} live rows, {len(leases)} leases)")
        del leases[next(i for i, r in enumerate(live) if r.get("id") == rid)]
        admitted = placement.live_admissions(CONSUMER, rpath, now=now, table=table).get(hid, 0)
        admitted -= 1 if own.get("consumer") == CONSUMER else 0
        ok, why = _class_verdict(plan, name, job, now=now, leases=leases, admitted=admitted)
        if ok:
            return None
        placement._write_ledger(rpath, {"schema": doc.get("schema", placement.SCHEMA),
                                        "rows": [r for r in doc["rows"] if r.get("id") != rid]})
        placement._append_admissions(rpath.parent / placement.ADMISSIONS_REL.name, [placement._ledger_line(
            at=now, host=own["host"], consumer=own["consumer"], job_id=own.get("job_id"),
            fp=placement._row_footprint(own), decision="released", reservation=rid,
            reason=f"unified_admission: {why}")])
        return why


def ledger_root() -> Path:
    """THE root of the shared reservation ledger (Prism 681e7446f5d8): the fleet root every other consumer reads
    (allocd, Prism, test-gate, LoadGate.shared_leases), never the board home. Booking, renewal and release all use it."""
    return placement.fleet_root()


def book_local(job_id: Optional[str], job: Optional[placement.Job] = None, *, root: Optional[Path] = None,
               now: Optional[float] = None) -> Optional[str]:
    """Book a LOCAL start (this host, the ``local`` alias of the table) on the shared ledger BEFORE launch (t_02aa6d86,
    doctrine rule 15): the LoadGate still decides WHETHER this host has room; the start books the lease every other
    consumer's admission on this host reads (Prism, test-gate, allocd). The row books the measured estimate the
    admitter uses (as book_pin(check=True) does). Returns the reservation id, or None when there is no table or the
    table names no ``local`` host (nothing to book against, the pre-table behaviour). An unreadable ledger raises
    PlacementError: the caller does not start the worker (fail closed)."""
    root = Path(root) if root is not None else ledger_root()
    table = load_table(root)
    hid = table.resolve(LOCAL_HOST_ALIAS) if table is not None else None
    if hid is None:
        return None
    rpath = root / placement.RESERVATIONS_REL
    fp = table.footprint(CONSUMER, job.footprint if job is not None else None,
                         profile=job.profile if job is not None else None)
    with placement._locked(rpath):
        t = time.time() if now is None else float(now)       # after the lock, as reserve() takes it
        try:
            ctx = placement.admit_context(CONSUMER, fp, now=t, job=job, table=table, root=root)
            need, klass = ctx.need(hid), ctx.job_class
        except placement.PlacementError:                     # no estimate inputs: the declared footprint, never nothing
            need, klass = placement.need_of(fp), placement.job_class_for(CONSUMER, job)
        booked = placement.Footprint(ram_gb=need.ram_gb, threads=need.cpus, scratch_gb=fp.scratch_gb,
                                     gpu_mb=need.gpu_mib)
        return placement._reserve_unlocked(rpath, hid, CONSUMER, booked, ttl_s=RESERVE_TTL_S, job_id=job_id, now=t,
                                           admissions_path=rpath.parent / placement.ADMISSIONS_REL.name,
                                           decision=None, job_class=klass)


def release_local(rid: Optional[str], root: Optional[Path] = None) -> None:
    """Refund a :func:`book_local` row whose start never launched (TTL bounds a failed refund)."""
    if rid:
        release_reservation(rid, root)


def release_id(sig, rid: Optional[str]) -> None:
    if not rid or sig is None or getattr(sig, "placement_reservations", None) is None:
        return
    try:
        placement.release(rid, path=sig.placement_reservations)
    except placement.PlacementError as exc:
        _log.warning("kanban pool: refund of reservation %s failed (TTL bounds it): %s", rid, exc)


# -- kanban.placement.allocd (Router Core Card B1, t_4187c8f1) ---------------

def allocd_mode(kanban_cfg: Any) -> str:
    """``kanban.placement.allocd``: off | shadow | on (default off). YAML's bare
    ``off`` / ``on`` arrive as booleans and mean the same; anything else is off."""
    pl = kanban_cfg.get("placement") if isinstance(kanban_cfg, Mapping) else None
    v = pl.get("allocd", ALLOCD_OFF) if isinstance(pl, Mapping) else ALLOCD_OFF
    if v is False or v is None:
        return ALLOCD_OFF
    if v is True:
        return ALLOCD_ON
    if isinstance(v, str) and v.strip().lower() in ALLOCD_MODES:
        return v.strip().lower()
    _log.warning("kanban pool: kanban.placement.allocd=%r is not off|shadow|on; off", v)
    return ALLOCD_OFF


def plan_allocd_mode(plan) -> str:
    """The mode THIS take runs under: a dry run never consults allocd."""
    if plan.dry_run or plan.signal is None or plan.signal.placement_table is None:
        return ALLOCD_OFF
    return getattr(plan.signal, "allocd", ALLOCD_OFF)


def structural_free(plan, name: str) -> int:
    """Pool slots left on ``name`` from the pool's STRUCTURAL limits only (enabled,
    ``state`` active, the probe answered, slots - running - this tick's takes).
    The local pressure band and memory cap are not applied: on the allocd path
    they are allocd's decision."""
    h = plan.hosts.get(name)
    d = plan.detail.get(name) or {}
    if h is None or not (h.enabled and h.state == "active") or d.get("load1") is None:
        return 0
    # The per-host count is legacy configuration, not an allocd admission budget.
    from hermes_cli.kanban_worker_pool import UNCOUNTED_TICK_FREE
    return max(0, UNCOUNTED_TICK_FREE - plan.taken.get(name, 0))


def _job_kw(job: Optional[placement.Job]) -> Dict[str, Any]:
    return {} if job is None else {k: v for k, v in dataclasses.asdict(job).items() if v is not None}


def unified_filter(plan, names, job: Optional[placement.Job]) -> Tuple[List[str], Dict[str, str]]:
    """Inventory D7 (t_3694ab3c, KANBAN_UNIFIED_ADMIT): every unpinned candidate must pass the ONE rule,
    ``placement.may_start(host, "kanban")`` (admit_class over the plan's own probe sample, the measured estimate,
    the ledger's leases, the fleet line and the queued demand of every class above kanban), BEFORE the scorer or
    allocd picks among them. Read-only: the take still books through placement.admit / alloc_client.
    -> (names that may start, {name: refusal}). ``KANBAN_UNIFIED_ADMIT=0`` = every name, unchanged. Only on the
    utilization path (``kanban.admission: utilization``, the live mode): may_start reads cpu_busy, which a legacy
    probe row need not carry, so ``legacy`` keeps today's scorer unchanged.
    A pre-check only: a take is admitted by the same verdict UNDER the ledger lock (book_pin(check=True) for a pin,
    confirm_class() after the old rule books), never on this read (Prism c8d0343d7fb6)."""
    plan.class_ask = (tuple(names), {})
    if not unified_active(plan):
        return list(names), {}
    now = plan.signal.clock()
    keep: List[str] = []
    refused: Dict[str, str] = {}
    for n in names:
        ok, why = _class_verdict(plan, n, job, now=now)
        if ok:
            keep.append(n)
        else:
            refused[n] = why
    plan.class_ask = (tuple(names), refused)
    return keep, refused


def unified_active(plan) -> bool:
    """The ONE rule decides this plan's takes: KANBAN_UNIFIED_ADMIT on, a placement table, utilization admission."""
    from hermes_cli import kanban_load_gate as _klg

    sig = plan.signal
    return not (sig is None or sig.placement_table is None or not _klg.unified_admit()
                or placement.admission_mode() != "utilization")


def _door_host_hold(plan, hid: str) -> Optional[str]:
    """The door's per-host credential hold for ``hid`` (kanban_priority_faults.host_hold), only while the door is
    armed (fcfs/classes); spawn-only never reads pair tokens. Memoised per plan (one tick); never raises."""
    memo = getattr(plan, "__dict__", {}).setdefault("_door_host_holds", {})
    if hid not in memo:
        try:
            from hermes_cli import kanban_priority_door as door
            from hermes_cli import kanban_priority_faults as faults
            memo[hid] = faults.host_hold(hid) if door.enabled() else None
        except Exception as exc:                    # a read fault here must not close every host: the door decides
            _log.debug("kanban door host hold check failed for %s: %s", hid, exc)
            memo[hid] = None
    return memo[hid]


def door_held(plan, n: str) -> Optional[str]:
    """The door hold for pool host ``n`` on ANY placement path (t_c2702888, Prism 35486eaf83ed): legacy admission
    and the no-signal pickers never reach _class_verdict, so take() asks this before it selects a host. The host id
    comes from the plan's table, else the door's own table, else ``n``. Memoised per plan; never raises."""
    memo = getattr(plan, "__dict__", {}).setdefault("_door_held_names", {})
    if n not in memo:
        try:
            from hermes_cli import kanban_priority_door as door
            if not door.enabled():               # spawn-only never reads pair tokens
                memo[n] = None
                return None
            table = getattr(getattr(plan, "signal", None), "placement_table", None)
            hid = (table.resolve(n) if table is not None else None) or door.canonical_host(n)
        except Exception as exc:
            # No canonical id (host table unreadable, or it does not name ``n``): that is the door's class-2 config
            # fault, which publish/start report and latch. Never diagnose it as a missing token under the raw
            # alias (Prism ad6c0c1078a2).
            _log.debug("kanban door hold: %s has no canonical door host: %s", n, exc)
            memo[n] = None
            return None
        memo[n] = _door_host_hold(plan, hid)
    return memo[n]


def _class_verdict(plan, n: str, job: Optional[placement.Job], *, now: float, leases=None,
                   admitted: Optional[float] = None) -> Tuple[bool, str]:
    """``placement.may_start(host, "kanban")`` over the plan's probe sample. ``leases`` / ``admitted`` default to the
    ledger's own (read by may_start); confirm_class() passes them with the take's own row left out."""
    sig = plan.signal
    table = sig.placement_table
    root = Path(sig.placement_reservations).parents[2] if sig.placement_reservations else None
    hid = table.resolve(n) or n
    held = _door_host_hold(plan, hid)
    if held:
        return False, f"closed:{held}"            # t_6ff42ed1: no placement on a host the door cannot authorize
    s = sample_from_detail(plan.detail.get(n) or {})
    stale_after = float(sig.policy.stale_after_s)
    # t_1e097d62: the plan's sample is stamped when plan_pool ran; a take minutes later (2026-11-02 Studio: plan ->
    # dispatch p90 119 s, max 278 s) must not refuse closed:stale on THAT age alone. When it aged out, may_start reads
    # the collector's var/fleet-pressure.json (samples=None), re-sampled every period; a stale collector still refuses.
    if s is not None and s.status == "fresh" and s.at is not None and now - float(s.at) > stale_after:
        s = None
        fallback = True
    else:
        fallback = False
    try:
        if leases is None:
            leases, admitted = _with_simulated(plan, hid, job, now=now, root=root)
        # the freshness bound the scorer uses (choose(stale_after_s=...) above), never a shared default:
        # a 60-120 s-old push the kanban policy calls fresh must not read closed:stale here (Prism 5113510bdb9a)
        return placement.may_start(hid, CONSUMER, job=job, table=table, now=now, root=root,
                                   samples=None if fallback else ({hid: s} if s is not None else {}),
                                   stale_after_s=stale_after, leases=leases, admitted=admitted)
    except placement.PlacementError as exc:      # corrupt ledger / table row: fail closed for that host
        return False, f"closed:{type(exc).__name__}: {exc}"


def sim_lease(plan, name: str, job: Optional[placement.Job]) -> "admission.Lease":
    """The lease a dry-run take on ``name`` stands for: the estimate and class may_start admitted THIS job on
    (Prism fd6bd8070eee). An unreadable estimate input falls back to the declared footprint, never to nothing."""
    sig = plan.signal
    table = sig.placement_table
    hid = table.resolve(name) or name
    now = sig.clock()
    fp = table.footprint(CONSUMER, job.footprint if job is not None else None,
                         profile=job.profile if job is not None else None)
    root = Path(sig.placement_reservations).parents[2] if sig.placement_reservations else None
    try:
        ctx = placement.admit_context(CONSUMER, fp, now=now, job=job, table=table, root=root)
        need, klass = ctx.need(hid), ctx.job_class
    except placement.PlacementError:
        need, klass = placement.need_of(fp), placement.job_class_for(CONSUMER)
    return admission.Lease(host=hid, job_class=klass, need=need, at=now)


def _with_simulated(plan, hid: str, job: Optional[placement.Job], *, now: float, root) -> Tuple[Any, Optional[float]]:
    """(leases, admitted) for may_start: (None, None) = the ledger's own, unless this plan holds SIMULATED takes on
    ``hid`` (a dry run books nothing). Then the ledger's leases plus each simulated take's OWN lease (sim_lease, its
    estimate and class at take time; Prism 9eecf7c2e1ee / fd6bd8070eee), so a dry run's verdict counts exactly the
    work it already granted. ``job`` is the take being judged and is not needed here."""
    sig = plan.signal
    table = sig.placement_table
    sim = [le for n, ls in plan._sim_leases.items() if (table.resolve(n) or n) == hid for le in ls]
    if not sim:
        return None, None
    rpath = Path(sig.placement_reservations) if sig.placement_reservations is not None else None
    leases = placement.ledger_leases(rpath, now=now, table=table) if rpath is not None else []
    admitted = (placement.live_admissions(CONSUMER, rpath, now=now, table=table).get(hid, 0)
                if rpath is not None else 0) + len(sim)
    return leases + sim, admitted


def allocd_request(plan, names, job: Optional[placement.Job]) -> Dict[str, Any]:
    """The admit fields every allocd ask carries (on and shadow alike): the
    filtered candidates as table ids, the Job overrides, the hysteresis pick."""
    table = plan.signal.placement_table
    return {"candidates": [table.resolve(n) or n for n in names], "job": _job_kw(job),
            "previous": table.resolve(plan.last_pick) if plan.last_pick else None}


def allocd_admit(plan, names, job: Optional[placement.Job], job_id: Optional[str], *,
                 book: Optional[Dict[str, Any]] = None):
    """``alloc_client.admit`` for an unpinned take (mode on). Returns AdmitResult;
    raises alloc_client.Refused on a terminal answer (never bypassed). ``book``: book that host, no scorer."""
    from hermes_cli.fleet_placement import alloc_client
    unified = book is None and unified_active(plan)
    key = _deferred_key(job_id) or admission_key(job_id)
    r = alloc_client.admit(CONSUMER, job_id=key, ttl_s=RESERVE_TTL_S,
                           unified=unified, stale_after_s=float(plan.signal.policy.stale_after_s) if unified else None,
                           **allocd_request(plan, names, job), **({"book": book} if book else {}))
    unanswered = getattr(r, "source", None) == "deferred" or getattr(r, "reason", None) == "allocd_unreachable_remote"
    if job_id is not None and unanswered and getattr(r, "job_id", None):
        _DEFERRED[job_id] = (r.job_id, time.time())
    elif job_id is not None and getattr(r, "reservation_id", None):
        _DEFERRED.pop(job_id, None)            # granted under the key: the only terminal end of a deferral
    return r


# Prism 6e478f43c7ea: a deferred admit (allocd slow, still healthy) may commit later. The card's next tick retries
# with the SAME key, so allocd's reuse_job hands back that row instead of booking a second lease. {card job_id:
# (admission key, when deferred)}; an entry older than the reservation TTL is dropped (its row has expired).
# The key is kept across non-grant answers (409, fallback refusal, allocd_wedged_lock, a raise): none proves allocd
# did not commit the deferred request late, so only a grant under the key clears it (Prism pr325-direct P2).
# An ask with no answer (allocd_unreachable_remote) keeps its key too: allocd may have booked it before the reply
# was lost (Prism 987baa50e8d8).
_DEFERRED: Dict[str, Tuple[str, float]] = {}


def _deferred_key(job_id: Optional[str]) -> Optional[str]:
    """The key of this card's last DEFERRED admit (kept until a grant under it, or TTL), or None."""
    if job_id is None:
        return None
    now = time.time()
    for k in [k for k, (_, at) in _DEFERRED.items() if now - at > RESERVE_TTL_S]:
        del _DEFERRED[k]
    hit = _DEFERRED.get(job_id)
    return hit[0] if hit else None


def admission_key(job_id: Optional[str]) -> Optional[str]:
    """The idempotency key for ONE admission: ``<card id>#<nonce>`` (Prism 2de4f2d22204).
    alloc_client and allocd ``reuse_job`` on it, so it must be stable across that one
    admission's allocd -> fallback replay (one ``alloc_client.admit`` call) and fresh
    per take: a retried card must never be handed the previous run's live row."""
    return None if job_id is None else f"{job_id}#{uuid.uuid4().hex[:12]}"


def release_alloc(rid: str, actual: Optional[Mapping] = None, *, strict: bool = False) -> bool:
    """Release a reservation alloc_client booked through allocd. ``actual``: the run's measured use
    (:func:`measure_run_footprint`), sent as ``actual_source`` :data:`FOOTPRINT_SOURCE`. ``strict``: a release that
    did not run raises, so False only means the row is gone."""
    from hermes_cli.fleet_placement import alloc_client
    try:
        if actual is None:
            return alloc_client.release(rid, consumer=CONSUMER, strict=strict)
        return alloc_client.release(rid, consumer=CONSUMER, actual=actual, actual_source=FOOTPRINT_SOURCE,
                                    strict=strict)
    except Exception as exc:  # Refused / an unreadable ledger: the TTL bounds the row
        if (actual is not None and isinstance(exc, alloc_client.Refused)
                and str(exc).startswith("actual refused after lease release")):
            # allocd ended the lease and refused only the measurement (e.g. host-bound mismatch)
            _log.warning("kanban pool: release of %s: actual not recorded: %s", rid, exc)
            return True
        if strict:
            raise
        _log.warning("kanban pool: alloc_client release of %s failed (TTL bounds it): %s", rid, exc)
        return False


def _renew_alloc(rid: str) -> bool:
    """Renew a reservation alloc_client booked; a terminal refusal is a failed renewal."""
    from hermes_cli.fleet_placement import alloc_client
    try:
        # strict: an allocd that did not answer raises; False only means the row is gone
        return alloc_client.renew(rid, ttl_s=RESERVE_TTL_S, consumer=CONSUMER, strict=True)
    except Exception as exc:  # Refused / an unreadable ledger
        raise placement.PlacementError(f"alloc_client renew: {exc}") from exc


def _alloc_current(rid: str) -> str:
    """The id alloc_client now tracks for ``rid`` (its process-local re-admit alias)."""
    from hermes_cli.fleet_placement import alloc_client
    return alloc_client._current(rid)


def _persist_replacement(connect, ref: BoardRef, task_id: str, old: str, new: str) -> None:
    conn = None
    try:
        conn = connect(board=ref)
        record_replacement(conn, task_id, old, new)
    except Exception as exc:
        _log.warning("kanban pool: reservation replacement %s -> %s (%s on board %s) not recorded: %s",
                     old, new, task_id, ref.slug, exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def shadow_ask(plan, names, job: Optional[placement.Job], job_id: Optional[str]) -> Dict[str, Any]:
    """What allocd WOULD answer for this take (mode shadow), asked BEFORE the old
    path books: ``/admit`` with ``shadow: true`` (scored, nothing reserved) over the
    candidates mode on would send. Never the in-process fallback, never a write."""
    from hermes_cli.fleet_placement import alloc_client
    cands = [n for n in names if structural_free(plan, n) > 0]
    req = allocd_request(plan, cands, job)
    out: Dict[str, Any] = {"candidates": req["candidates"], "answered": False, "new_host": None,
                           "new_rule": None, "new_reason": ""}
    if not cands:
        out.update(answered=True, new_reason="no_candidates")
        return out
    body = {"consumer": CONSUMER, "job_id": job_id or "shadow", "ttl_s": RESERVE_TTL_S, "class": None,
            "footprint": None, "shadow": True, **req}
    try:
        if (placement.fleet_root() / alloc_client.ROUTER_OFF_REL).exists():
            raise alloc_client.Unreachable("router-off file present")
        code, ans = alloc_client._call("/admit", body, timeout=alloc_client.TIMEOUT_S)
    except alloc_client.Unreachable as exc:
        out["new_reason"] = f"allocd_unreachable: {exc}"
        return out
    except alloc_client.Refused as exc:
        out["new_reason"] = f"allocd_refused: {exc}"
        return out
    if code != 200 or not isinstance(ans, dict) or ans.get("shadow") is not True:
        out["new_reason"] = f"allocd_unexpected_reply: {code}"
        return out
    out.update(answered=True, new_host=ans.get("host") or None, new_rule=ans.get("rule") or None,
               new_reason=ans.get("reason") or "")
    return out


def shadow_record(plan, ask: Mapping[str, Any], host, job_id: Optional[str]) -> Dict[str, Any]:
    """Append one decision to ``<root>/var/alloc/shadow/kanban.jsonl``:
    ``{at, consumer, job_id, old_host, new_host, agree, reason, old_rule, new_rule, candidates}``.
    ``agree`` is null when allocd gave no answer (not a comparison: never counted
    toward the n >= 50 promotion gate). Hosts are table ids."""
    sig = plan.signal
    table = sig.placement_table
    old = (table.resolve(host.name) or host.name) if host is not None else None
    new = ask.get("new_host")
    d = plan.last_decision
    old_rule = getattr(d, "rule", None) if host is not None else None
    if not ask.get("answered"):
        agree, reason = None, ask.get("new_reason") or "allocd gave no answer"
    else:
        agree = old == new
        reason = "agree" if agree else (
            f"old {old or 'refused: ' + (plan.refusal or '?')} vs new {new or 'refused: ' + (ask.get('new_reason') or '?')}")
    line = {"at": time.time(), "consumer": CONSUMER, "job_id": job_id, "old_host": old, "new_host": new,
            "agree": agree, "reason": reason, "old_rule": old_rule or None, "new_rule": ask.get("new_rule"),
            "candidates": list(ask.get("candidates") or ())}
    p = Path(sig.placement_reservations).parents[2] / SHADOW_REL
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, sort_keys=True) + "\n")
    except OSError as exc:
        _log.warning("kanban pool: shadow line not written (%s): %s", p, exc)
    return line


def pool_key(table, names, host: Optional[str]) -> Optional[str]:
    """The pool host id behind the scorer's canonical ``host`` (Prism 5c776514232a)."""
    if host is None:
        return None
    for n in names:
        if (table.resolve(n) or n) == host:
            return n
    return None


def run_reservation(conn, task_id: str, run_id: Optional[int]) -> Tuple[Optional[str], Optional[str]]:
    """``(reservation id, via)`` of the run, from its ``run_workers`` row (``records.run_workers`` on) or its
    ``worker_placed`` event; ``via`` is ``alloc_client`` for an allocd-path take, else None (the in-process ledger)."""
    if run_id is None:
        return None, None
    # The shared door retags the same row to kanban@host. Its topical
    # lifecycle now owns renew/release, including after a gateway restart.
    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='door_authorized'",
                    (task_id, run_id)).fetchone():
        return None, None
    from hermes_cli import kanban_run_workers as _krw
    named = _krw.run_reservation(conn, task_id, run_id)
    if named is not None:
        return named
    try:
        row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind IN (?, ?, ?) "
            "ORDER BY id DESC LIMIT 1", (task_id, run_id, *RESERVATION_READ_KINDS)).fetchone()
        doc = json.loads(row[0] or "{}") if row else {}
    except Exception as exc:
        _log.warning("kanban pool: placement reservation lookup failed for %s run %s: %s", task_id, run_id, exc)
        return None, None
    rid = doc.get(RESERVATION_KEY)
    if not (isinstance(rid, str) and rid):
        rid = via = None
    else:
        via = VIA_ALLOC_CLIENT if doc.get(RESERVATION_VIA_KEY) == VIA_ALLOC_CLIENT else None
        rid = _replaced_rid(conn, task_id, run_id, rid) if via else rid
    _krw.compare_reservation(conn, task_id, run_id, (rid, via))
    return rid, via


def _replaced_rid(conn, task_id: str, run_id: int, rid: str) -> str:
    """``rid`` after the run's persisted :data:`RESERVATION_REPLACED_EVENT` hops (oldest
    first), so a reservation alloc_client re-admitted under a new id is still the
    run's after a gateway restart (Prism 43f676a1839e)."""
    try:
        rows = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ? ORDER BY id",
            (task_id, run_id, RESERVATION_REPLACED_EVENT)).fetchall()
    except Exception as exc:
        _log.warning("kanban pool: reservation replacement lookup failed for %s run %s: %s", task_id, run_id, exc)
        return rid
    for (payload,) in rows:
        try:
            doc = json.loads(payload or "{}")
        except (TypeError, ValueError):
            continue
        to = doc.get("to") if isinstance(doc, dict) else None
        if doc.get("from") == rid and isinstance(to, str) and to:
            rid = to
    return rid


def record_replacement(conn, task_id: str, old: str, new: str) -> bool:
    """Persist alloc_client's ``old -> new`` re-admission on the card's CURRENT run
    (still running), so run_reservation / running_reservations follow it across a
    restart. False (logged) when the run is gone or the write fails."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli import kanban_db_connect as _kbc
    from hermes_cli import kanban_run_workers as _krw
    try:
        with _kbc.write_txn(conn):
            row = conn.execute("SELECT current_run_id FROM tasks WHERE id = ? AND status = 'running'",
                               (task_id,)).fetchone()
            if not row or row[0] is None:
                return False
            _krw.reservation_replaced(conn, row[0], old, new)   # first: a refused row leaves no journal line
            _kb._append_event(conn, task_id, RESERVATION_REPLACED_EVENT, {"from": old, "to": new}, run_id=row[0])
        return True
    except Exception as exc:
        _log.warning("kanban pool: reservation replacement %s -> %s (%s) not recorded: %s", old, new, task_id, exc)
        return False


def reservation_for_run(conn, task_id: str, run_id: Optional[int]) -> Optional[str]:
    """The headroom reservation id the run's ``worker_placed`` event carries."""
    return run_reservation(conn, task_id, run_id)[0]


#: How long a process that ends waits, in all, for the start reports it has not sent yet.
START_REPORT_EXIT_WAIT_S = 5.0
_START_REPORT_THREAD = "alloc-started-"
_EXIT_WAIT_LOCK = threading.Lock()


def _finish_start_reports() -> None:
    deadline = time.monotonic() + START_REPORT_EXIT_WAIT_S
    for thread in threading.enumerate():
        if thread.name.startswith(_START_REPORT_THREAD):
            thread.join(max(0.0, deadline - time.monotonic()))


def report_started(conn, task_id: str, run_id: Optional[int], door: Optional[Mapping] = None) -> None:
    """Tell the ledger that booked the run that its worker has a pid (D6-18): the row then reads ``started`` with
    ``<task>:<run>``. The route is the one renew and release follow: a row booked in-process (a local start, a pin, a
    pool start with routing off) is marked in this dispatcher's own file, which allocd never sees when it runs on
    another host; an allocator's or a door's row is reported to allocd. ``door`` = the run's door receipt, if it has
    one: that row belongs to kanban@<host>, and :func:`run_reservation` leaves it to the door.

    What ``started`` proves (D6-19 counts a row's settle time from it, placement.STARTS_REPORTED): the LAUNCHER has a
    pid. For a pool start that is the process on this host, not proof that the worker runs on the pool host. A launcher
    that dies ends the run, which releases the row, so a false ``started`` lasts no longer than the launcher.

    Call it outside the board's write transaction. The report runs on its own thread, so neither a dead allocator nor a
    held ledger lock holds the tick. ``placement.started`` waits for that lock without a limit, so the thread is a
    daemon and the exit of a one-shot ``kanban`` command waits :data:`START_REPORT_EXIT_WAIT_S` for it: a report lost
    then leaves the row ``booked`` (the ledger is replaced whole or not at all).
    Saying it twice changes nothing. Never raises: a failure is one debug line, the worker runs."""
    from hermes_cli.fleet_placement import alloc_client
    ref = f"{task_id}:{run_id}"
    try:
        if door is not None:
            rid, via, owner = door["reservation_id"], VIA_ALLOC_CLIENT, door["consumer"]
        else:
            (rid, via), owner = run_reservation(conn, task_id, run_id), CONSUMER
        if rid is None:
            return
        own = None if via == VIA_ALLOC_CLIENT else ledger_root()

        def tell() -> None:
            why = "no answer, or no live row"
            try:
                if own is None:
                    told = alloc_client.started(rid, ref, consumer=owner)
                else:
                    told = placement.started(rid, ref, owner=owner, root=own) is not None
            except Exception as exc:  # health: allow BLE001 -- as release_reservation: the worker runs, the TTL bounds it
                told, why = False, str(exc)
            if not told:
                _log.debug("kanban: the ledger of %s did not record %s as started (reservation %s): %s",
                           own or "allocd", ref, rid, why)

        with _EXIT_WAIT_LOCK:       # registered once, however many starts this process reports, also at the same time
            atexit.unregister(_finish_start_reports)
            atexit.register(_finish_start_reports)
        threading.Thread(target=contextvars.copy_context().run, args=(tell,), name=f"{_START_REPORT_THREAD}{ref}",
                         daemon=True).start()
    except Exception:  # health: allow BLE001 -- a report must never fail the start it reports
        _log.debug("kanban: start of %s not reported", ref, exc_info=True)


def report_self_registered(conn, task_id: str, run_id: int) -> None:
    """:func:`report_started` from the worker's side (``adopt_worker_pid``): its launcher may have died before it wrote
    the pid, and then nobody else reports the start. A launcher that was only slow says the same again."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_priority_door import EVENT
    try:
        receipt = _kb._latest_event(conn, task_id, EVENT, run_id)
        door = None if receipt is None else json.loads(receipt["payload"])
    except (sqlite3.Error, ValueError):     # the worker is registered and runs, reported or not
        _log.debug("kanban: start of %s:%s not reported", task_id, run_id, exc_info=True)
        return
    report_started(conn, task_id, run_id, door)


def release_run_reservation(conn, task_id: str, run_id: int, rid: str, via: Optional[str],
                            footprint: Optional[Mapping] = None) -> bool:
    """End a run's reservation through whoever booked it. ``footprint`` (:func:`run_footprint_target`, None for a
    run on no pool host): the release carries the use measured on its host as ``actual`` (t_26acfaa2). A release
    allocd did not run is recorded on the run, and :func:`retry_owed_releases` runs it again."""
    actual = None
    if footprint is not None:
        try:
            actual = measure_run_footprint(footprint)
        except Exception as exc:  # never blocks the release: the lease ends unmeasured
            _log.info("kanban pool: release of %s carries no actual (%s run %s): %s",
                      rid, footprint.get("host"), footprint.get("run_id"), exc)
    if via != VIA_ALLOC_CLIENT:
        return release_reservation(rid, actual=actual)
    from hermes_cli.fleet_placement import alloc_client
    try:
        return release_alloc(rid, actual=actual, strict=True)
    except (alloc_client.Unreachable, alloc_client.Refused, placement.PlacementError) as exc:
        _log.warning("kanban pool: release of %s (%s run %s) did not run, retried each tick: %s",
                     rid, task_id, run_id, exc)
        _record_release(conn, task_id, run_id, RELEASE_OWED_EVENT, {RESERVATION_KEY: rid, "actual": actual})
        return False


def _record_release(conn, task_id: str, run_id: int, kind: str, payload: Dict[str, Any]) -> None:
    from hermes_cli import kanban_db as _kb
    from hermes_cli import kanban_db_connect as _kbc
    with _kbc.write_txn(conn):
        _kb._append_event(conn, task_id, kind, payload, run_id=run_id)


def retry_owed_releases(conn, *, now: Optional[float] = None) -> int:
    """Run again, each dispatcher tick, the run-end releases allocd did not run (Prism 12b1f9851818), until allocd
    ends the row or says it is gone. Older ones are dropped: the row has lapsed by then. Returns how many ended."""
    from hermes_cli.fleet_placement import alloc_client
    from hermes_cli.kanban_db_graph import unsettled_run_events
    since = (time.time() if now is None else now) - RESERVE_TTL_S - RENEW_EVERY_S
    ended = 0
    for owed in unsettled_run_events(conn, RELEASE_OWED_EVENT, RELEASE_SETTLED_EVENT, since):
        rid = owed.payload[RESERVATION_KEY]
        try:
            released = release_alloc(rid, actual=owed.payload.get("actual"), strict=True)
        except alloc_client.Unreachable:
            break                          # allocd is still down: one bounded try per tick, not one per row
        except (alloc_client.Refused, placement.PlacementError) as exc:    # this row's fault, the next one may still go
            _log.debug("kanban pool: owed release of %s refused, retried next tick: %s", rid, exc)
            continue
        _record_release(conn, owed.task_id, owed.run_id, RELEASE_SETTLED_EVENT,
                        {RESERVATION_KEY: rid, "released": released})
        ended += 1
    return ended


# t_26acfaa2 (FWA footprints): on the pool host every command of a placed run ran inside a systemd scope: the logind
# session of the ssh master it rode, or, where the worker shell gives fleet work its own slice (t_85df3241), a scope of
# its own under user@<uid>.service/fleetwork.slice. t_af354475: a run has MANY such scopes (a master idle past
# ControlPersist, or dropped by a stalled host, is replaced), and the one alive at release is often a fresh, empty one:
# run 123649 peaked at 41.8 GB in a scope that had ended and was recorded as 0.007 GB. So each command registers its
# scope (terminal_backends.ssh._register_scope) and the release reads every registered one: a live scope from its
# cgroup (memory.peak, cpu.stat), an ended one from the resource record systemd journals when the scope stops.
# A scope that can be read from neither makes the whole run unmeasured: a partial peak is never recorded.
# t_51264630: those peaks count page and inode cache, which the kernel gives back. The need is what the scope's sampler
# saw of the rest (ssh._MEM_SAMPLER_SH); a scope without a complete sample is charged its whole peak.
FOOTPRINT_SOURCE = "cgroup"
FOOTPRINT_TIMEOUT_S = 8
# systemd journals no resource record for a unit that used <= 64 MiB and <= 1 s of CPU (src/core/unit.c,
# MENTIONWORTHY_*), so a scope that ended without one is charged that bound.
_UNLOGGED_PEAK_BYTES = 64 * 2 ** 20
# g = MiB of GPU memory the scope's pids hold, or "-" (unmeasured) when nvidia-smi is absent or fails: its exit
# status is read before awk, so a failed query is never summed into a false 0 (Prism 79ecb88fb021).
_FOOTPRINT_GPU_SH = (
    'g=-; if command -v nvidia-smi >/dev/null 2>&1 && '
    'q=$(nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits 2>/dev/null); then '
    'k=; [ ! -d "$d/cmds" ] || k="$d/loop/cgroup.procs $d/cmds/cgroup.procs"; '   # terminal_backends.loop_oom_order
    'g=$(printf "%s\\n" "$q" | awk -F", *" \'!/,/{a[$1];next} ($1 in a){s+=$2} END{print s+0}\' '
    '"$d/cgroup.procs" $k -) || g=-; fi; ')
# MESSAGE_IDs of systemd's records: a unit's resources; a system unit deactivated successfully; a unit started (a user
# manager logs its scopes' deactivation at debug level, so there "started" is what proves the journal knew the scope).
_MSG_RESOURCES, _MSG_DEACTIVATED, _MSG_STARTED = (
    "ae8f7b866b0347b9af31fe1c80b127c0", "7ad2d189f7e94e70a38c781354912448", "39f53479d3a045ac8e11786248231fbf")
# Prefixed with r=<register name>. Prints "live <file> <peak bytes> <cpu usec> <gpu MiB> <1 = its sampler runs>" or
# "gone <file>" per registered scope (<file> = <boot id>_<unit>), "mem <file>.mem <bytes> <starts without an end>" per
# sampled one, the journal's records of the gone ones as JSON lines, then "run <age s> <systemd version>".
# Registers of runs older than 14 days are dropped here.
_FOOTPRINT_SH = (
    'cd "$HOME/.hermes-run/scopes/$r" 2>/dev/null || { echo "no scope register"; exit 3; }; '
    'find .. -mindepth 1 -maxdepth 1 -type d -mtime +14 -exec rm -rf -- {} + 2>/dev/null; '
    'now=$(date +%s); boot=$(cat /proc/sys/kernel/random/boot_id) && '
    'old=$(stat -c %Y -- *_*.scope | sort -n | head -n 1) && [ -n "$old" ] || exit 4; '
    'j() { journalctl -q -o json --since="@$((old - 60))" --output-fields=UNIT,USER_UNIT,MESSAGE_ID,MEMORY_PEAK,'
    'CPU_USAGE_NSEC _COMM=systemd MESSAGE_ID=' + _MSG_RESOURCES + ' "$@" 2>/dev/null; }; sys=; usr=; '
    'for f in *_*.scope; do [ -s "$f" ] && read -r c < "$f" || continue; u=${f#*_}; d=/sys/fs/cgroup$c; '
    'if [ "${f%%_*}" = "$boot" ] && [ -d "$d" ] && p=$(cat "$d/memory.peak" 2>/dev/null) && '
    'w=$(sed -n "s/^usage_usec //p" "$d/cpu.stat" 2>/dev/null) && [ -n "$w" ]; then '
    + _FOOTPRINT_GPU_SH +
    'h=0; [ ! -e "$f.mem" ] || flock -n "$f.mem" true || h=1; echo "live $f $p $w ${g:--} $h"; else echo "gone $f"; '
    'case "$c" in */user@*) usr="$usr \\"$u\\"";; *) sys="$sys UNIT=$u";; esac; fi; done; '
    'awk \'$1=="s"{o[FILENAME]++;next} $1=="e"{o[FILENAME]--;next} $1+0>m[FILENAME]{m[FILENAME]=$1+0} '
    'END{for(f in m) printf "mem %s %.0f %d\\n",f,m[f],o[f]}\' *.scope.mem 2>/dev/null; '
    '[ -z "$sys" ] || j MESSAGE_ID=' + _MSG_DEACTIVATED + ' _PID=1 $sys; '
    # one scope per command there: naming hundreds of units to journalctl took over 8 s, filtering its output 0.1 s
    '[ -z "$usr" ] || j MESSAGE_ID=' + _MSG_STARTED + ' _UID="$(id -u)" | grep -F -f <(printf "%s\\n" $usr); '
    'echo "run $((now - old)) $(systemctl --version | sed -n "1s/^systemd \\([0-9]*\\).*/\\1/p")"')


def run_footprint_target(conn, task_id: str, run_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """``{host, target, port, run_id}`` from the run's ``worker_placed`` (the pool host it ran on and the ssh
    target its tools used); None for a run that was not placed on a pool host."""
    if run_id is None:
        return None
    try:
        row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind IN (?, ?) "
                           "ORDER BY id DESC LIMIT 1", (task_id, run_id, *_PLACED_READ_KINDS)).fetchone()
        doc = json.loads(row[0] or "{}") if row else {}
    except Exception:
        return None
    host, target = doc.get("host"), doc.get("target")
    if not (isinstance(host, str) and host and isinstance(target, str) and "@" in target):
        return None
    port = doc.get("ssh_port", 22)
    return {"host": host, "target": target, "port": port if isinstance(port, int) else 22, "run_id": int(run_id),
            "task_id": task_id}


def measure_run_footprint(fp: Mapping, *, runner=None) -> Dict[str, Any]:
    """The run's measured use on its pool host (``actual`` for alloc_client.release). Raises on any failure.

    Reads every scope the run registered. ram_gb is the largest of: each ended scope's need, and the sum of the
    live scopes' needs (sibling masters run side by side, Prism c6c346b2d8e2: an upper bound of their joint peak).
    Ended scopes are not added up: a reconnect replaces a scope, and the old one can outlive its successor's start
    by seconds (run 123649: 41.8 and 38.1 GB, 2 s of overlap), so a sum would book memory the run never held at
    once. cpu_s is the sum over all of them, wall_s the time since the run's first command. A scope's need is its
    sampled non-reclaimable peak, else its memory.peak; ram_peak_gb is ram_gb's sum over memory.peak alone."""
    import shlex
    import subprocess
    from terminal_backends.ssh import run_control_scope
    run = runner or subprocess.run
    kw = dict(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=FOOTPRINT_TIMEOUT_S,
              stdin=subprocess.DEVNULL)
    scope = run_control_scope(fp["run_id"], fp.get("task_id"))
    # bash by name: sshd hands the command to the account's login shell, which need not be bash
    script = "bash -c " + shlex.quote(f"r={shlex.quote(scope)}; {_FOOTPRINT_SH}")
    proc = run(_footprint_argv(run, fp, scope, script, kw), **kw)
    lines = (proc.stdout or "").splitlines()
    rows = [line.split() for line in lines if not line.startswith("{")]
    live = [r[1:] for r in rows if len(r) == 6 and r[0] == "live"]
    gone = [r[1] for r in rows if len(r) == 2 and r[0] == "gone"]
    if proc.returncode != 0 or not (live or gone) or len(rows[-1]) != 3 or rows[-1][0] != "run":
        raise RuntimeError(f"footprint read rc={proc.returncode}: {(proc.stdout or proc.stderr or '').strip()[:160]}")
    sampled = {r[1][:-len(".mem")]: (int(r[2]), int(r[3])) for r in rows if len(r) == 4 and r[0] == "mem"}

    def need(scope: str, peak: int, sampling: bool = False) -> int:
        most, unended = sampled.get(scope, (peak, 0))
        return min(peak, most) if unended <= int(sampling) else peak    # a killed sampler missed the rest
    ended = _ended_scopes(gone, [json.loads(line) for line in lines if line.startswith("{")], int(rows[-1][2]))
    raw = max([sum(int(r[1]) for r in live)] + [p for _, p, _ in ended])
    peak = max([sum(need(r[0], int(r[1]), r[4] == "1") for r in live)] + [need(n, p) for n, p, _ in ended])
    cpu_s = (sum(int(r[2]) for r in live) + sum(c for _, _, c in ended)) / 1e6
    wall = int(rows[-1][1])
    if wall <= 0:
        raise RuntimeError(f"run age {wall}s")
    actual: Dict[str, Any] = {"host": fp["host"], "cpus": round(cpu_s / wall, 3), "ram_gb": round(peak / 2 ** 30, 3),
                              "ram_peak_gb": round(raw / 2 ** 30, 3), "cpu_s": round(cpu_s, 3), "wall_s": float(wall)}
    gpus = [float(r[3]) for r in live if r[3] != "-"]
    if gpus:
        actual["gpu_mib"] = sum(gpus)
    return actual


def _ended_scopes(gone: List[str], records: List[Mapping], systemd: int) -> List[Tuple[str, int, int]]:
    """``(scope, peak bytes, cpu usec)`` of each ended scope ``<boot id>_<unit>``, from the journal's ``records``."""
    seen = {(r["_BOOT_ID"], r.get("USER_UNIT") or r.get("UNIT"), r["MESSAGE_ID"] == _MSG_RESOURCES): r for r in records}
    out, lost = [], []
    for scope in gone:
        boot, _, unit = scope.partition("_")
        res = seen.get((boot.replace("-", ""), unit, True))
        if res and "MEMORY_PEAK" in res:                      # journaled from systemd 256 on
            out.append((scope, int(res["MEMORY_PEAK"]), int(res.get("CPU_USAGE_NSEC", 0)) // 1000))
        elif res is None and systemd >= 256 and (boot.replace("-", ""), unit, False) in seen:
            out.append((scope, _UNLOGGED_PEAK_BYTES, 0))
        else:
            lost.append(unit)
    if lost:
        raise RuntimeError(f"no recorded peak for {', '.join(lost[:5])} ({len(lost)} scopes): the run's peak is unknown")
    return out


def _footprint_argv(run, fp: Mapping, scope: str, script: str, kw: Mapping) -> List[str]:
    """ssh argv for ``script`` on the run's host: over a master of the run that still answers, else a fresh worker
    login (a finished worker closes its masters; the scopes are read by name, so any session can read them)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_worker_pool as kwp
    from hermes_cli.kanban_tick_steps import tick_memo
    from terminal_backends.ssh import control_socket_path, control_sockets
    user, _, ssh_host = str(fp["target"]).partition("@")
    for sock in control_sockets(control_socket_path(user, ssh_host, int(fp["port"]), scope)):
        base = ["ssh", "-S", str(sock), "-o", "ControlMaster=no", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4"]
        if int(fp["port"]) != 22:
            base += ["-p", str(int(fp["port"]))]
        if sock.exists() and run(base + ["-O", "check", fp["target"]], **kw).returncode == 0:
            return base + [fp["target"], script]
    fleet = kb.kanban_home() / "fleet"  # one read per tick: a tick measures every run that ended since the last
    pool = tick_memo(("footprint_pool", str(fleet)),
                     lambda: kwp.read_pool(fleet, kanban_cfg=kb._board_home_kanban_cfg()))
    host = next((h for h in pool.pool_hosts if h.name == fp["host"] and h.target == fp["target"]), None)
    if host is None:
        raise RuntimeError(f"no live ssh master for run {fp['run_id']} and {fp['target']} is not a pool login")
    return kwp._ssh_argv(host, script)


def release_reservation(rid: str, root: Optional[Path] = None, *, actual: Optional[Mapping] = None) -> bool:
    """Release a reservation booked in-process (a pin, a local start). ``actual`` as in :func:`release_alloc`."""
    try:
        path = placement.reservations_path(None if root is None else Path(root) / placement.RESERVATIONS_REL)
        if actual is not None:
            try:
                return placement.release(rid, path=path, actual=actual, actual_source=FOOTPRINT_SOURCE)
            except placement.ActualRefused as exc:   # raised before the lease ended: end it, unrecorded
                _log.warning("kanban pool: release of %s: actual not recorded: %s", rid, exc)
        return placement.release(rid, path=path)
    except Exception as exc:
        _log.warning("kanban pool: placement release of %s failed (TTL bounds it): %s", rid, exc)
        return False


def release_for_run(conn, task_id: str, run_id: Optional[int], root: Optional[Path] = None) -> bool:
    """Release the reservation the run's ``worker_placed`` event carries, now."""
    rid = reservation_for_run(conn, task_id, run_id)
    return False if rid is None else release_reservation(rid, root)


def running_reservations(conn) -> List[Tuple[str, str, Optional[str]]]:
    """``(task_id, reservation id, via)`` for every RUNNING card whose current run holds a
    headroom reservation (its source and ``via`` as in :func:`run_reservation`)."""
    from hermes_cli import kanban_run_workers as _krw
    out: List[Tuple[str, str, Optional[str]]] = []
    for tid, run_id, payload in conn.execute(
            "SELECT t.id, e.run_id, e.payload FROM task_events e JOIN tasks t ON t.id = e.task_id "
            "WHERE t.status = 'running' AND e.kind IN (?, ?, ?) AND e.run_id IS NOT NULL "
            "AND e.run_id = t.current_run_id", RESERVATION_READ_KINDS).fetchall():
        if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='door_authorized'",
                        (tid, run_id)).fetchone():
            continue
        try:
            doc = json.loads(payload or "{}")
            rid = doc.get(RESERVATION_KEY)
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(rid, str) and rid:
            if doc.get(RESERVATION_VIA_KEY) == VIA_ALLOC_CLIENT:
                out.append((tid, _replaced_rid(conn, tid, run_id, rid), VIA_ALLOC_CLIENT))
            else:
                out.append((tid, rid, None))
    return _krw.running_reservations(conn, out)


def _still_holds(connect, ref: BoardRef, rid: str) -> bool:
    """Whether a running card still names ``rid``: a run that ended after the renewal read its board released
    the row itself. An unreadable board answers True (the leak is reported)."""
    conn = None
    try:
        conn = connect(board=ref)
        return any(held == rid for _tid, held, _via in running_reservations(conn))
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        _log.warning("kanban pool: board %s not re-read, reservation %s is taken as held: %s", ref.slug, rid, exc)
        return True
    finally:
        if conn is not None:
            conn.close()


class RenewalGaveUp(placement.PlacementError):
    """A bounded :func:`renew_running` stopped: its failed renewals had cost the whole ``give_up_s``."""


def renew_running(boards, connect, path, *, now: Optional[float] = None,
                  give_up_s: Optional[float] = None) -> Dict[str, int]:
    """Renew the reservation of every live pool run to ``now + RESERVE_TTL_S``
    (Prism 6c6c0c765a1a): a run longer than the admission TTL stays in the
    scorer's headroom and slot count. A live run whose row already lapsed is a
    LEAK (the scorer under-counted it until now): logged, never resurrected.
    ``give_up_s`` bounds one wait on the ledger lock and the time all failed renewals may cost together
    (a held lock, a silent allocd); past it :class:`RenewalGaveUp`. None waits for the lock as long as it takes.
    Returns ``{"renewed": n, "lapsed": n}``."""
    counts = {"renewed": 0, "lapsed": 0}
    lost_s = 0.0
    for ref in swept(boards or ()):
        conn = None
        try:
            conn = connect(board=ref)
            rows = running_reservations(conn)
        except Exception as exc:
            _log.warning("kanban pool: reservation renewal could not read board %s: %s", ref.slug, exc)
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        for tid, rid, via in rows:
            asked_at = time.monotonic()
            try:
                if via == VIA_ALLOC_CLIENT:
                    try:
                        ok = _renew_alloc(rid)
                    finally:
                        # alloc_client._readmit aliases a LIVE replacement before it can still fail
                        # (renew_not_extended, a Refused out of _extend): persist it on every outcome
                        # (Prism 82b5db46c257), else a restart loses the row the run-end release needs.
                        new = _alloc_current(rid)
                        if new != rid:
                            _persist_replacement(connect, ref, tid, rid, new)
                else:
                    ok = placement.renew(rid, ttl_s=RESERVE_TTL_S, path=path, now=now, lock_timeout_s=give_up_s)
            except placement.PlacementError as exc:
                _log.warning("kanban pool: renewal of reservation %s (%s) failed: %s", rid, tid, exc)
                lost_s += time.monotonic() - asked_at
                if give_up_s is not None and lost_s >= give_up_s:
                    raise RenewalGaveUp(f"{lost_s:.1f}s lost on failed renewals, {counts['renewed']} renewed") from exc
                continue
            if ok:
                counts["renewed"] += 1
            elif _still_holds(connect, ref, _alloc_current(rid) if via == VIA_ALLOC_CLIENT else rid):
                counts["lapsed"] += 1
                _log.warning("kanban pool: headroom reservation LEAK: %s (%s on board %s) expired while its "
                             "run is live; the scorer did not count it", rid, tid, ref.slug)
    return counts
