"""admission: ONE admission predicate for every consumer on every host (t_dc960eab R2; Ace 2026-10-18 13:13 / 14:33 /
15:4x / 15:5x). Imported by placement/allocd (kanban, test-gate, Prism) and by the CI runner allocator (t_5b8758f3
item A). Pure: no I/O except the two small history helpers at the bottom. No slots, no per-worker constant.

    "It asks whether there's room for THIS thing and it ESTIMATES how much that thing will take." (Ace 15:5x)

admit(sample, need, leases) -> Verdict
  sample   one host row of the pushed utilization vector (scripts/host-pressure.py / `fleet-host busy --json`):
           at, os, ncpu, cpu_busy (0..1, /proc/stat or host_statistics delta; never load1), mem_available_gb,
           psi_cpu_some10, psi_mem_some10, psi_io_some10 (Linux; None on darwin), optional psi_mem_some60 (a memory
           stall closes the host until this clears too), procs/maxproc,
           gpu_free_mib, slo_breach (a latency-SLO guard, e.g. the ACE-AI voice hub: True = saturated).
  need     Estimate for THIS job class on THIS host: cpus, ram_gb, gpu_mib (from work_estimate.estimate(), the ONE
           estimator every consumer uses (t_9e395789); never a constant).
  leases   estimates already admitted on this host whose job the sample does not show yet (Lease.at > sample.at -
           settle_s): the lease is the ONLY stand-in for a count (doctrine rule 3/4).
Every axis must have room; the first saturated axis is `binding`. An axis the host's OS cannot measure (PSI on
darwin) is skipped; any other unmeasured required axis REFUSES (fail closed, `unmeasured:<axis>`).

Limits are utilization fractions / pressure percentages per host (Limits), not counts. `cpu_saturable` (ci-box,
ace-ai, ace-media today) makes the CPU axis a score penalty instead of a refusal; memory, PSI mem/io, procs, GPU and
the SLO guard still refuse. PSI cpu is read into the sample and reported, never an axis (t_0b67f5cd, Ace 2026-12-08
23:59 Discord 1580131758643351563: "drop it, it's not necessary"): the cpu line (busy_after > cpu_busy_max) is the
one CPU refusal.

A consumer that runs inside its own cgroup (kanban workers in kanbanw.slice: ci-box MemoryHigh 56G / MemoryMax 60G,
ace-ai / ace-media 24G) passes ``slice_mem`` (read_slice_memory()): the slice is a second memory axis, free =
slice limit - slice memory.current - live leases of the slice's classes - this job, so admission refuses at the cap
the kernel would enforce, not at the (much larger) host MemAvailable bound (Prism 063a212ff63e).

score(sample, need, leases) orders admitted hosts (Ace's (b): spread by free capacity, never by load-vs-cores): the
binding free fraction after this job.
"""
from __future__ import annotations

import dataclasses
import heapq
import json
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterable, List, Mapping, Optional, Sequence

SCHEMA = 1
DEFAULT_SETTLE_S = 90.0     # a lease older than (sample.at - this) is assumed inside the sample (2 x 30 s sampler + slack)
# A sample older than this is stale (equal to placement.DEFAULT_STALE_AFTER_S; a test pins it). ramp_by_sample_age extends a
# ramp by the sample's age only for a sample within it; an older fleet sample is charged as with the switch off
# (Prism e835788ce8dd, t_9eb4886b).
SAMPLE_STALE_AFTER_S = 60.0
DARWIN_UNMEASURABLE = ("psi_cpu_some10", "psi_mem_some10", "psi_io_some10")


@dataclasses.dataclass(frozen=True)
class Estimate:
    cpus: float = 0.0          # CPUs the job keeps busy at its p90 (1.0 = one CPU fully busy)
    ram_gb: float = 0.0
    gpu_mib: float = 0.0
    source: str = "prior"      # work_estimate: "p90:<class>@<host> n=<k>" | "p90:<class>@fleet n=<k>" | "seed"
    cpu_s: Optional[float] = None    # expected cpu-seconds per run (work_estimate; not an admit() axis)
    wall_s: Optional[float] = None   # expected wall seconds per run (work_estimate; not an admit() axis)

    def plus(self, o: "Estimate") -> "Estimate":
        return Estimate(self.cpus + o.cpus, self.ram_gb + o.ram_gb, self.gpu_mib + o.gpu_mib, "sum")


@dataclasses.dataclass(frozen=True)
class Lease:
    host: str
    job_class: str
    need: Estimate
    at: float                  # admit time
    job_id: Optional[str] = None
    holdback: bool = False     # a stand-in for a higher class's QUEUED work (holdback()); job_class is that class
    # t_1e926b86: a delayed VM start's RAM commitment (GiB). None = an ordinary lease. A commitment's RAM is charged
    # by commit_balance() against the sample, whatever the lease's age (a guest may become resident minutes after its
    # claim, long past settle_s), and replaces need.ram_gb so the row is never charged twice.
    commit_gb: Optional[float] = None
    resident: tuple = ()       # ((at, resident_gb), ...) the producer's readings of the guests' resident RAM
    cpu_seen: tuple = ()       # ((at, cpus), ...) the CPU a commitment's owner already uses (cpu_balance, t_e8cdb5f4)
    # t_ffdc1bd8: a CI allocator's published growth obligations (placement GROWTH_CLASS row). () = not a growth row.
    # GrowthReport tuples, oldest first; charged by growth_balance() INSTEAD of need.ram_gb, at any age.
    growth: tuple = ()
    growth_owner: Optional[str] = None   # the authenticated door identity (``ci@<host>``) whose door rows it covers
    # t_1e5701d1 (598bc0706042): the ledger row's consumer. A door row nets a growth item only when it is the owner's.
    consumer: Optional[str] = None
    unit_id: Optional[str] = None        # the door unit this lease let start (the row's unit_id); None = not a door start
    # t_ec66068c (D6-19), the phase rule: from when the job can be in a sample. inf = it has not started, else when it
    # started; None = not known, so the lease keeps the age rule. Read only with ``by_phase`` (counted_from, phase_leases).
    phase_from: Optional[float] = None
    by_phase: bool = False


@dataclasses.dataclass(frozen=True)
class GrowthReport:
    """One CI growth publication (t_ffdc1bd8), every time on the ledger's (allocd's) clock.
    a_hi    an UPPER bound of when the allocator read MemAvailable (its avail_at shifted by recv_at - sent_now, which
            adds the publish transit): the report is applied only to a sample taken at or after it.
    a_lo    a LOWER bound of the same instant (the recv_at of the publication the allocator had already been answered
            before it read; else a_hi - GROWTH_SKEW_S): a door row of the owner authorized after it may be missing from
            the report and is priced as a fresh start.
    total_gb    every obligation the allocator holds (its mem_holds: room promised, not yet in MemAvailable).
    credited_gb the runners' resident bytes it subtracted to get there (charged back only when no report predates the
                sample, see growth_balance).
    per_start_gb    the price the allocator puts on one more runner.
    items   ((door unit id, gb), ...): the part of total_gb that belongs to ONE door unit, proven by the start door's
            own receipt (container id -> unit id); netted only against that unit's own door row."""
    a_lo: float
    a_hi: float
    total_gb: float
    credited_gb: float
    per_start_gb: float
    items: tuple = ()


#: a_hi - this is the lower bound of a report's read time when the publication names no earlier receipt (cold start):
#: two COMMIT_CLOCK_SKEW_S-style bounds (clock offset + transit, both assumed <= 5 s, the fleet's NTP assumption).
GROWTH_SKEW_S = 10.0


def growth_balance(le: "Lease", sample_at: Optional[float], doors: Mapping[str, tuple]) -> float:
    """t_ffdc1bd8: the RAM a CI growth row holds against a sample taken at ``sample_at``.

    ``doors`` = {unit id: (at, ram charged at this sample)} of the owner's live door rows on this host (live_leases
    builds it; a door row's RAM is charged only inside settle_s, as before). The report used is the NEWEST one with
    a_hi <= sample_at (its obligations were read no later than the sample, so the bytes it promised and the bytes the
    sample shows are disjoint up to that read). Then:
      - each item (door unit u, g): max(0, g - door_ram(u)), so u costs max(g, its door charge) in total, never both
        (the overlap is PROVEN: same unit, same authenticated owner);
      - the rest of total_gb in full (unattributed: pending creates, held lanes, reserved pools, unmatched runners);
      - each owner door row not itemized and either authorized after a_lo (at any age) or still unsettled at this
        sample: max(0, per_start_gb - door_ram), so a start the report may not contain is priced at the allocator's
        own per-runner price until a report itemizes it.
    No report predates the sample (cold start, or a sample older than every kept report): the OLDEST report's
    total + credited (its runners at their full targets, resident bytes charged again: conservative, no netting).
    t_91cedcc8: a report read AFTER the sample holds obligations the sample cannot show (a pending create or held
    lane published since), so the unattributed component is never below the largest unitemized total (total - its
    items) of any report newer than the sample; such a report never lowers the charge and none of its items nets
    anything. With no prior report the floor applies to the whole conservative charge.
    Never below the unattributed total; never subtracts a door row of another unit or owner."""
    reps = sorted(le.growth, key=lambda r: r.a_hi)
    if not reps:
        return 0.0
    prior = [r for r in reps if sample_at is not None and _num(sample_at) and r.a_hi <= float(sample_at)]
    newer = reps[len(prior):]
    if prior:
        rep = prior[-1]
        charge, itemized = 0.0, 0.0
        for unit, gb in rep.items:
            itemized += gb
            charge += max(0.0, gb - doors.get(unit, (None, 0.0))[1])
        unattributed = max(0.0, rep.total_gb - itemized)
        for r in newer:
            unattributed = max(unattributed, r.total_gb - sum(gb for _, gb in r.items))
        charge += unattributed
    else:
        rep = reps[0]
        charge = rep.total_gb + rep.credited_gb
    covered = {unit for unit, _ in rep.items}
    for unit, (at, ram) in doors.items():
        # not itemized: authorized after the report's read could have seen it, or still unsettled at this sample (an
        # authorize the allocator's listing had not caught up with yet, e.g. before its in-flight marker): priced as
        # one more runner. Overlap with the unattributed total (a pending create) is charged twice, never netted.
        if unit not in covered and ((_num(at) and at > rep.a_lo) or ram > 0):
            charge += max(0.0, rep.per_start_gb - ram)
    if not prior:
        for r in newer:
            charge = max(charge, r.total_gb - sum(gb for _, gb in r.items))
    return max(0.0, charge)


def commit_balance(le: "Lease", sample_at: Optional[float], fresh_s: float = SAMPLE_STALE_AFTER_S) -> float:
    """The not-yet-resident part of a commitment lease for a sample taken at ``sample_at``: commit_gb minus the
    LATEST resident reading taken in [sample_at - fresh_s, sample_at] (that much is already missing from the sample's
    MemAvailable, so charging it again would double-count it). ``fresh_s`` is the host-sample freshness bound
    (SAMPLE_STALE_AFTER_S, = placement DEFAULT_STALE_AFTER_S): a reading older than that is stale like a sample would
    be, and a reading newer than the sample says nothing about it (no future credit). No such reading (none yet, all
    stale, all newer than the sample, or no sample time) = the full commitment: missing telemetry holds
    conservatively. Residual: a fresh reading is credited for up to fresh_s after the guest last stood at it, so a
    guest that loses memory inside that window is credited at most fresh_s too long (the producer protocol in
    placement.py obliges an immediate reading or release on such a change)."""
    if le.commit_gb is None:
        return float(le.need.ram_gb)
    resident = 0.0
    if sample_at is not None and _num(sample_at):
        lo = float(sample_at) - float(fresh_s)
        seen = [(float(a), float(g)) for a, g in le.resident
                if _num(a) and _num(g) and lo <= a <= float(sample_at)]
        if seen:
            resident = max(seen)[1]
    return max(0.0, float(le.commit_gb) - max(0.0, resident))


def cpu_balance(le: "Lease", sample_at: Optional[float]) -> float:
    """commit_balance's rule on the CPU axis (t_e8cdb5f4): need.cpus minus the LOWEST cpu_seen reading taken in
    [sample_at - SAMPLE_STALE_AFTER_S, sample_at]. A reading newer than the sample is use the sample does not show."""
    seen = [] if sample_at is None else [c for at, c in le.cpu_seen if 0 <= sample_at - at <= SAMPLE_STALE_AFTER_S]
    return max(0.0, le.need.cpus - min(seen, default=0.0))


@dataclasses.dataclass(frozen=True)
class Limits:
    cpu_busy_max: float = 0.90         # fraction of all CPUs busy after this job
    mem_reserve_gb: float = 0.0        # held back for residents (the host table's mem_reserve_gb)
    psi_mem_max: float = 20.0          # 14:33 readback: refuse at PSI mem some > 20 % even at low CPU
    psi_io_max: float = 30.0
    procs_frac_max: float = 0.85       # procs / maxproc
    cpu_saturable: bool = False        # CPU over the line = score penalty, never a refusal
    unmeasurable: tuple = ()           # axes this host's OS cannot report (never required)
    r2c: bool = False                  # scorer v2 flag; no admit() effect since the PSI cpu axes went (t_0b67f5cd).
                                       # Kept: placement and test-gate still pass it (old and new remote agents)
    ramp_cpus: tuple = ()              # ((job_class, cpus), ...): an UNSETTLED lease of that class is charged its
                                       # measured first-settle_s CPU instead of its full estimate (live_leases ramp;
                                       # t_7566ba56). () = every lease at its full estimate (the rule before)
    ramp_by_sample_age: bool = False   # t_aeb2c1f8: the ramp lasts settle_s + the sample's age (live_leases
                                       # by_sample_age), so a lease the sample cannot show yet keeps the ramp.
                                       # False = the ramp ends at settle_s of the lease's own age (the rule before)
    fleet_cap: tuple = ()              # ((axis, N | "P%"), ...), axis in FLEET_CAP_AXES: the host's ONE cap on fleet
                                       # work (config/fleet-hosts.json hosts.<id>.fleet_cap, t_31911eb0). () = no cap
    settle_s: float = DEFAULT_SETTLE_S  # t_19259706 (CPU cutoff only): a lease older than (sample.at - this) ran the whole
                                       # cpu_busy window, so it is in the sample and not charged again
                                       # (config/fleet-hosts.json hosts.<id>.settle_s = that host's sampler window).
                                       # An explicit settle_s argument to admit() wins; DEFAULT_SETTLE_S = the rule before
    ram_settle: tuple = ()             # t_e25aa78b: ((base job class, seconds), ...), the RAM cutoff per class: how much
                                       # newer than a start the sample must be to show that start's RAM (config/
                                       # fleet-hosts.json ram_settle_s, measured). () = DEFAULT_SETTLE_S for every class
    swap_return: bool = False          # t_3ba7e819: charge swap_return_check(sample) on the mem_gb axis, once per verdict
                                       # (config/fleet-hosts.json hosts.<id>.mem_swap_return). False = the rule before


# t_3ba7e819: the sampler rounds swap_return_gb UP to 0.1 GiB and swap_total_gb / swap_used_gb to the nearest 0.1 GiB
# (swap_used_gb = round(round(SwapTotal) - round(SwapFree))). A reading from ONE /proc/meminfo read therefore satisfies
# swap_return_gb <= swap_total_gb + 0.15 and <= swap_used_gb + 0.25; anything above that is not one consistent read.
SWAP_SLACK_TOTAL_GB = 0.15
SWAP_SLACK_USED_GB = 0.25


def swap_return_check(sample: Mapping):
    """t_3ba7e819: (GiB, "") of swapped-out pages that can come back into RAM, or (None, why) when the sample does not
    carry a valid, consistent reading. Read from the SAME /proc/meminfo observation as the sample's mem_available_gb
    (host-pressure.py swap_return_gb = SwapTotal - SwapFree - SwapCached, rounded up; MemAvailable does not count
    swapped-out pages, and a swap-cached page is already resident, so it is not charged on top of the RAM it holds).

    Only an explicit swap_return_gb counts. There is NO fallback to swap_used_gb (an older sampler rounds SwapTotal
    and SwapFree separately to 0.1 GiB, so it can read under the return: 16.0 total, 0.06 free, 0 cached reads 15.9
    for 15.94) and none to swap_total_gb == 0 (the sampler emits an explicit 0 for a host with no swap). Refused:
      absent          no swap_return_gb (an older sampler, a probe without swap fields, a None)
      malformed       not a finite non-negative number (a bool, a string, NaN, a negative)
      inconsistent    no valid swap_total_gb beside it, or the return exceeds what the same read's swap_total_gb /
                      swap_used_gb allows after rounding (SWAP_SLACK_*), or a present swap_used_gb is malformed
    swap_total_gb / swap_used_gb stay raw telemetry for display; they never stand in for the return."""
    if sample.get("swap_return_gb") is None:
        return None, "unmeasured:swap_return_gb (absent)"
    v = sample["swap_return_gb"]
    if not (_num(v) and v >= 0):
        return None, f"unmeasured:swap_return_gb (malformed {v!r})"
    tot, used = sample.get("swap_total_gb"), sample.get("swap_used_gb")
    if not (_num(tot) and tot >= 0):
        return None, f"unmeasured:swap_return_gb (inconsistent: swap_total_gb {tot!r})"
    if v > float(tot) + SWAP_SLACK_TOTAL_GB:
        return None, f"unmeasured:swap_return_gb (inconsistent: {v:g} > swap_total_gb {tot:g})"
    if used is not None:
        if not (_num(used) and used >= 0):
            return None, f"unmeasured:swap_return_gb (inconsistent: swap_used_gb {used!r})"
        if v > float(used) + SWAP_SLACK_USED_GB:
            return None, f"unmeasured:swap_return_gb (inconsistent: {v:g} > swap_used_gb {used:g})"
    return float(v), ""


def swap_return_of(sample: Mapping) -> Optional[float]:
    """swap_return_check's GiB, None when it refuses (display / callers that only need the number)."""
    return swap_return_check(sample)[0]


def _mem_free(sample: Mapping, limits: "Limits", held_gb: float, need_gb: float):
    """(mem_gb free, None) or (None, (axis, reason)): MemAvailable - mem_reserve_gb - [the swap term] - held - need.
    t_3ba7e819: the swap term (limits.swap_return) is charged ONCE per verdict, never per lease. It is not netted
    against the reserve or any lease (a commitment's or a CI growth row's unresident balance may include swapped pages
    of its own owner, but no producer publishes which): unproven overlap is charged twice, which only over-holds, by
    at most the smaller of the two. Switched off, the sample's swap fields are never read and the expression is the
    rule before, term for term and in the same order: float subtraction is not associative, so held and need are two
    charges, never one sum (Prism c056508e25d5: 1.7 - 0 - 0.6 - 1.1 == 0.0 but 1.7 - 0 - (0.6 + 1.1) < 0).
    Switched on, the swap term sits right after the reserve: avail - reserve - swap - held - need."""
    if not limits.swap_return:
        if not _num(sample.get("mem_available_gb")):
            return None, ("mem_available_gb", "unmeasured:mem_available_gb")
        return float(sample["mem_available_gb"]) - limits.mem_reserve_gb - held_gb - need_gb, None
    swap, why = swap_return_check(sample)
    if swap is None:
        return None, ("swap_return_gb", why)
    if not _num(sample.get("mem_available_gb")):
        return None, ("mem_available_gb", "unmeasured:mem_available_gb")
    return float(sample["mem_available_gb"]) - limits.mem_reserve_gb - swap - held_gb - need_gb, None


def _slow_memory_line(sample: Mapping, limits: "Limits", free: Mapping[str, float]) -> dict:
    """t_d6f4796f: enter on avg10, leave on avg60, same line (the doctrine's load1 / load5 rule). avg10 forgets a stall
    within one 30 s sample: ACE-MEDIA took 16 starts 31-61 s after a 74 % avg60. No reading, no line."""
    if "psi_mem_some10" not in free or not _num(sample.get("psi_mem_some60")):
        return {}
    return {"psi_mem_some60": limits.psi_mem_max - float(sample["psi_mem_some60"])}


# ── the fleet-work cap (t_31911eb0; Ace 2026-11-17 Discord 1572247507579314196 / 1572243651352854568) ─────────────
# ONE allocator-level cap per host on the CPU and RAM fleet work may use, apart from contention: a quiet host whose
# fleet work sits at its cap is refused `fleet_cap:<axis>`; a busy host under its cap is refused by contention. Counted:
# the sample's MEASURED fleet use (host-pressure.py `fleet`, published as sample fleet_cpus / fleet_ram_gb) plus the
# leases the sample cannot show yet (live_leases, the same set and ramp the contention axes charge) plus this job.
# A host with a cap and no fleet measurement refuses (fail closed). No other per-host CPU/RAM cap may exist
# (scripts/lints/fleet-cap-lint.py).
FLEET_CAP_AXES = {"cpus": ("fleet_cpus", "ncpu"), "ram_gb": ("fleet_ram_gb", "mem_total_gb")}   # axis -> (use, total)


def fleet_cap_errors(cap) -> List[str]:
    """Validation of one host's ``fleet_cap`` value: {} or {cpus?, ram_gb?}, each a positive number or "P%" with
    0 < P <= 100. -> human errors ([] = valid). Shared by placement.validate(), `fleet-work cap` and the lint."""
    if not isinstance(cap, Mapping):
        return [f"fleet_cap must be an object {{cpus, ram_gb}}, not {type(cap).__name__}"]
    errs = []
    for k, v in cap.items():
        if k not in FLEET_CAP_AXES:
            errs.append(f"fleet_cap.{k}: unknown axis (allowed: {', '.join(FLEET_CAP_AXES)})")
        elif fleet_cap_spec(v) is None:
            errs.append(f"fleet_cap.{k}: {v!r} is not a positive number or a percent \"1%\"..\"100%\"")
    return errs


def fleet_cap_spec(v):
    """A cap value as (kind, number): ("abs", N) or ("pct", P); None = malformed."""
    if _num(v) and v > 0:
        return ("abs", float(v))
    if isinstance(v, str) and v.endswith("%"):
        try:
            p = float(v[:-1])
        except ValueError:
            return None
        if math.isfinite(p) and 0 < p <= 100:
            return ("pct", p)
    return None


def fleet_cap_value(v, total) -> Optional[float]:
    """The cap in CPUs / GB: an absolute as is, a percent of ``total`` (the sample's ncpu / mem_total_gb). None =
    malformed, or a percent with no measured total (the caller refuses unmeasured)."""
    s = fleet_cap_spec(v)
    if s is None:
        return None
    if s[0] == "abs":
        return s[1]
    return float(total) * s[1] / 100.0 if _num(total) and total > 0 else None


def _fleet_caps(sample: Mapping, limits: "Limits") -> dict:
    """{axis: (cap or None, spec)} for every axis the host caps. A total the caller filled from the host table
    (``<total>_from_spec``) is not measured: a percent cap on it resolves to None (refused unmeasured)."""
    def total(ax):
        key = FLEET_CAP_AXES[ax][1]
        return None if sample.get(f"{key}_from_spec") else sample.get(key)
    return {ax: (fleet_cap_value(v, total(ax)), v) for ax, v in limits.fleet_cap if ax in FLEET_CAP_AXES}


@dataclasses.dataclass(frozen=True)
class SliceMem:
    """The consumer's own cgroup memory cap, sampled with the host sample (read_slice_memory())."""
    name: str                          # e.g. "kanbanw.slice"
    limit_gb: float                    # the lower of the finite MemoryHigh / MemoryMax
    current_gb: Optional[float]        # the slice's memory.current at the sample; None = unreadable (admit refuses)
    classes: tuple = ("kanban",)       # job_class prefixes whose leases live inside this slice


@dataclasses.dataclass(frozen=True)
class Verdict:
    ok: bool
    binding: str               # the axis that refused, or the tightest axis when admitted
    reason: str
    free: Mapping[str, float]  # per-axis headroom AFTER leases + this job (fraction or GB/MiB, axis-named)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def counted_from(le: Lease) -> float:
    """The time a lease's settle and ramp clocks count from: its admit time (the age rule), or by phase the time its job
    started, and never while the job has not started."""
    return le.phase_from if le.by_phase and le.phase_from is not None else le.at


def phase_leases(leases: Iterable[Lease]) -> List[Lease]:
    """The same leases under the phase rule. One whose phase is not known (phase_from None) stays under the age rule."""
    return [le if le.phase_from is None else dataclasses.replace(le, by_phase=True) for le in leases]


def live_leases(leases: Iterable[Lease], host: str, sample_at: Optional[float], *,
                settle_s: float = DEFAULT_SETTLE_S, ramp: Optional[Mapping[str, float]] = None,
                now: Optional[float] = None, by_sample_age: bool = False,
                cpu_settle_s: Optional[float] = None, ram_settle: Optional[Mapping[str, float]] = None) -> Estimate:
    """Sum of the leases on ``host`` the sample cannot show yet. A lease admitted before (sample.at - settle_s) is in
    the sample already; counting it again would double-book the job (the load1 double-count of t_bfb88c23).

    ``ramp`` ({job_class: cpus}, Limits.ramp_cpus): a started lease of a listed class is charged that CPU, its measured
    use in its first settle_s, never more than its own estimate (t_7566ba56: a new CI runner is on checkout/setup, and
    the full charge reached busy in 0-7% of 2,144 cpu-line refusals). A holdback lease (queued work, never started)
    keeps its full estimate, and so does memory. The ramp prices a lease's first settle_s by ITS OWN age at decision
    time ``now``, not by the sample's: a stale sample keeps an older lease unsettled while it may already run at its
    full estimate (Prism f13ea302b5d8). No ``now`` = no ramp, the full estimate.

    ``by_sample_age`` (Limits.ramp_by_sample_age, t_aeb2c1f8): the ramp lasts settle_s PLUS the sample's age at ``now``
    (now - sample_at), so a lease keeps its ramp for exactly as long as it is unsettled for this sample. With the lease-age rule a ci lease 90..120 s old against a ~30 s old sample was charged its full estimate
    while the sample could not show it yet (2/3 of ci-box's ci charge at cpu-line refusals, t_36393d80 4b). The
    sample's age is bounded by the caller's freshness check (placement DEFAULT_STALE_AFTER_S 60 s).

    ``cpu_settle_s`` (Limits.settle_s, t_19259706): the CPU cutoff only. A lease admitted before (sample_at -
    cpu_settle_s) ran through the whole cpu_busy window, so its CPU is not charged again; its RAM / GPU and the ramp's
    length keep ``settle_s`` (Prism 0e3b36bf01b8, 7f0d029d8dc5). None = settle_s for every axis (the rule before).

    ``ram_settle`` ({base job class: seconds}, Limits.ram_settle, t_e25aa78b): the RAM cutoff of that class. A class
    without a row keeps ``settle_s``; commitments and growth rows have their own RAM rule and never read it.

    A ``by_phase`` lease (t_ec66068c) counts every one of these times from its job's start instead of its admit time,
    and is charged in full until that start (counted_from)."""
    def owes_ram(le: Lease) -> bool:
        cut = (ram_settle or {}).get(le.job_class.split(":", 1)[0], settle_s)
        return sample_at is None or counted_from(le) > float(sample_at) - cut

    cpu_cut = settle_s if cpu_settle_s is None else float(cpu_settle_s)
    ramp_s = settle_s
    if by_sample_age and _num(now) and sample_at is not None and _num(sample_at):
        ramp_s = settle_s + float(now) - float(sample_at)
    tot = Estimate()
    leases = [le for le in leases if le.host == host]
    # t_ffdc1bd8: a CI growth row nets its itemized units against those units' own door rows (growth_balance), so the
    # owner's door rows' RAM charge at THIS sample is collected first, by the same settle rule as below.
    owners = {le.growth_owner for le in leases if le.growth and le.growth_owner}
    doors: dict = {o: {} for o in owners}
    if owners:
        for le in leases:
            if le.growth or le.commit_gb is not None:
                continue
            if le.unit_id is not None and le.consumer in owners:
                doors[le.consumer][le.unit_id] = (le.at, float(le.need.ram_gb) if owes_ram(le) else 0.0)
    for le in leases:
        since = counted_from(le)
        in_rest = sample_at is None or since > float(sample_at) - settle_s
        in_cpu = sample_at is None or since > float(sample_at) - cpu_cut
        in_ram = owes_ram(le)
        if le.growth:
            # t_ffdc1bd8: RAM = the published obligations at this sample (growth_balance), at any age; no cpu/gpu
            tot = tot.plus(Estimate(ram_gb=growth_balance(le, sample_at, doors.get(le.growth_owner, {}))))
            continue
        if le.commit_gb is not None:
            # t_1e926b86: RAM = the unresident balance at this sample, at any age; cpu/gpu keep the age rule
            tot = tot.plus(Estimate(cpus=cpu_balance(le, sample_at) if in_cpu else 0.0, ram_gb=commit_balance(le, sample_at),
                                    gpu_mib=le.need.gpu_mib if in_rest else 0.0))
            continue
        if in_rest or in_cpu or in_ram:
            need = le.need
            r = (ramp or {}).get(le.job_class)
            if (not le.holdback and math.isfinite(since) and _num(r) and 0 <= r < need.cpus and _num(now)
                    and float(now) - since < ramp_s):
                need = dataclasses.replace(need, cpus=float(r))
            if not in_cpu:
                need = dataclasses.replace(need, cpus=0.0)
            if not in_ram:
                need = dataclasses.replace(need, ram_gb=0.0)
            if not in_rest:
                need = dataclasses.replace(need, gpu_mib=0.0)
            tot = tot.plus(need)
    return tot


def group_charge(n: int, mean_gb: float, sd_gb: float, today_gb: float, k: float) -> float:
    """t_41191d93: the RAM ``n`` unsettled leases of one class need together: n average runs plus ``k`` standard
    deviations of their sum (independent runs: sd * sqrt(n)), never more than ``today_gb``, their live_leases() sum.
    A p90 per lease is right for one job; summed over 10 to 30 it assumes nearly all of them are large. No verdict
    reads this: allocd records it beside a memory refusal (shadow)."""
    return min(float(today_gb), n * float(mean_gb) + float(k) * float(sd_gb) * math.sqrt(n))


def ceilings(sample: Mapping, limits: Limits = Limits()) -> dict:
    """The most admit() can EVER accept for one job on this host: the host fully idle (mem_available <= mem_total,
    cpu_busy 0, nothing held). A need above it on an axis is static impossibility (unschedulable:resource-fit), not a
    wait. placement.choose() names a class refused by every host from this same function (t_d0c8e8f0)."""
    out = {}
    if _num(sample.get("mem_total_gb")):
        out["ram_gb"] = float(sample["mem_total_gb"]) - limits.mem_reserve_gb
    if _num(sample.get("ncpu")) and sample["ncpu"] > 0 and not limits.cpu_saturable:
        out["cpus"] = float(sample["ncpu"]) * limits.cpu_busy_max
    for ax, (cap, _spec) in _fleet_caps(sample, limits).items():   # a job larger than the fleet cap never fits here
        if cap is not None:
            out[ax] = min(out.get(ax, cap), cap)
    return out


def admit(sample: Mapping, need: Estimate, leases: Iterable[Lease] = (), *, host: Optional[str] = None,
          limits: Limits = Limits(), settle_s: Optional[float] = None,
          slice_mem: Optional[SliceMem] = None, now: Optional[float] = None) -> Verdict:
    cpu_settle = limits.settle_s if settle_s is None else settle_s   # the host's sampler window: CPU cutoff only
    ram_settle = dict(limits.ram_settle) if settle_s is None else {}
    settle_s = DEFAULT_SETTLE_S if settle_s is None else settle_s
    host = host or str(sample.get("host") or "")
    if not host:                           # no host: no lease can match, so every in-flight lease would be ignored
        return Verdict(False, "host", "unmeasured:host", {})      # fail closed (Prism 5702b20dda6c)
    unmeasurable = set(limits.unmeasurable) | (set(DARWIN_UNMEASURABLE) if sample.get("os") == "darwin" else set())
    # Static impossibility is distinct from a transient busy-host wait. Never underbook
    # a measured estimate to make it fit; name both the need and this host's ceiling.
    for ax, ceiling in ceilings(sample, limits).items():
        if getattr(need, ax) > ceiling:
            capped = _fleet_caps(sample, limits).get(ax, (None,))[0]
            kind = "fleet_cap" if capped is not None and capped <= ceiling else "resource-fit"
            return Verdict(False, ax, f"unschedulable:{kind} {host} need {ax}={getattr(need, ax):g} "
                           f"ceiling={ceiling:g}", {ax: ceiling - getattr(need, ax)})
    leases = list(leases)
    at = sample.get("at")
    ramp = dict(limits.ramp_cpus)
    held = live_leases(leases, host, at, settle_s=settle_s, ramp=ramp, now=now, by_sample_age=limits.ramp_by_sample_age,
                      cpu_settle_s=cpu_settle, ram_settle=ram_settle)
    free: dict = {}
    # an unmeasured axis is noted and the rest still computed: a MEASURED saturation names the refusal ahead of it,
    # so the band reads hot, not unknown, when memory refuses and cpu_busy is missing (t_f64c6d34, Prism d60feae165ed)
    unmeasured: list = []
    if slice_mem is not None:
        if not (_num(slice_mem.limit_gb) and _num(slice_mem.current_gb)):
            unmeasured.append(("slice_mem_gb", f"unmeasured:slice_mem_gb ({slice_mem.name})"))
        else:
            inside = [le for le in leases if any(le.job_class.startswith(c) for c in slice_mem.classes)]
            held_slice = live_leases(inside, host, sample.get("at"), settle_s=settle_s, ram_settle=ram_settle)
            free["slice_mem_gb"] = (float(slice_mem.limit_gb) - float(slice_mem.current_gb)
                                    - held_slice.ram_gb - need.ram_gb)

    def missing(axis):
        unmeasured.append((axis, f"unmeasured:{axis}"))

    # memory: available - residents' reserve - swap that can return (t_3ba7e819, when switched on) - live leases - job
    mem, gap = _mem_free(sample, limits, held.ram_gb, need.ram_gb)
    if gap:
        unmeasured.append(gap)
    else:
        free["mem_gb"] = mem
    # cpu: measured busy fraction + leases + this job, over all CPUs (never load1, never a core count)
    ncpu = sample.get("ncpu")
    if not _num(ncpu) or ncpu <= 0:
        missing("ncpu")
    elif not _num(sample.get("cpu_busy")):
        missing("cpu_busy")
    else:
        busy_after = float(sample["cpu_busy"]) + (held.cpus + need.cpus) / float(ncpu)
        free["cpu"] = limits.cpu_busy_max - busy_after
    for axis, lim in (("psi_mem_some10", limits.psi_mem_max), ("psi_io_some10", limits.psi_io_max)):
        if axis in unmeasurable:
            continue
        if not _num(sample.get(axis)):
            missing(axis)
            continue
        free[axis] = lim - float(sample[axis])
    free.update(_slow_memory_line(sample, limits, free))
    if _num(sample.get("procs")) and _num(sample.get("maxproc")) and sample["maxproc"] > 0:
        free["procs"] = limits.procs_frac_max - float(sample["procs"]) / float(sample["maxproc"])
    if need.gpu_mib > 0:
        if not _num(sample.get("gpu_free_mib")):
            missing("gpu_free_mib")
        else:
            free["gpu_mib"] = float(sample["gpu_free_mib"]) - held.gpu_mib - need.gpu_mib
    # Fleet use may come from a different reading than live contention. Without a separate
    # timestamp (e.g. remote samples), use the same held leases as the contention check.
    cap_terms: dict = {}
    caps = _fleet_caps(sample, limits)
    held_fleet = held
    if caps:
        fleet_at = sample.get("fleet_at")
        if _num(fleet_at) and fleet_at != at:
            # fleet_at never passed placement's freshness check: extend the ramp only for a fresh one (Prism e835788ce8dd)
            fresh = _num(now) and float(now) - float(fleet_at) <= SAMPLE_STALE_AFTER_S
            held_fleet = live_leases(leases, host, fleet_at, settle_s=settle_s, ramp=ramp, now=now,
                                     by_sample_age=limits.ramp_by_sample_age and fresh, cpu_settle_s=cpu_settle,
                                     ram_settle=ram_settle)
    for ax, (cap, spec) in caps.items():
        key, used = f"fleet_cap_{ax}", sample.get(FLEET_CAP_AXES[ax][0])
        if cap is None or not _num(used):
            unmeasured.append((key, f"unmeasured:{key} (cap {spec!r} set, "
                               + ("no fleet measurement in the sample)" if not _num(used) else "no host total)")))
            continue
        young, n = getattr(held_fleet, ax), getattr(need, ax)
        free[key] = cap - float(used) - young - n
        cap_terms[key] = (ax, float(used), young, n, cap, spec)

    if sample.get("slo_breach") is True:
        return Verdict(False, "slo", "saturated:slo (latency guard breached)", free)
    order = ("slice_mem_gb", "mem_gb", "psi_mem_some10", "psi_mem_some60", "psi_io_some10", "procs", "gpu_mib", "cpu")
    for axis in order:
        if axis not in free or free[axis] >= 0:
            continue
        if axis == "cpu" and limits.cpu_saturable:
            continue                       # a score penalty on a saturable host (score() reads it), never a refusal
        return Verdict(False, axis, f"saturated:{axis} {free[axis]:+.2f}", free)
    for key, (ax, used, young, n, cap, spec) in cap_terms.items():   # after contention: a busy box names contention
        if free[key] < 0:
            of = f" ({spec} of {sample.get(FLEET_CAP_AXES[ax][1]):g})" if isinstance(spec, str) else ""
            return Verdict(False, key, f"fleet_cap:{ax} used {used:.2f} + young {young:.2f} + need {n:.2f} "
                           f"> cap {cap:.2f}{of}", free)
    if unmeasured:                         # nothing measured refuses: fail closed on the first unmeasured axis
        return Verdict(False, unmeasured[0][0], unmeasured[0][1], free)
    binding = min(_fractions(free, sample, limits), key=lambda kv: kv[1])[0]
    return Verdict(True, binding, "", free)


def _fractions(free: Mapping[str, float], sample: Mapping, limits: Limits):
    """Every axis's headroom on one 0..1-ish scale, so the tightest one names `binding` and drives score()."""
    out = [("cpu", free["cpu"])]
    tot = sample.get("mem_total_gb")
    out.append(("mem_gb", free["mem_gb"] / float(tot) if _num(tot) and tot > 0 else free["mem_gb"] / 100.0))
    for axis, lim in (("psi_mem_some10", limits.psi_mem_max), ("psi_io_some10", limits.psi_io_max)):
        if axis in free and lim > 0:
            out.append((axis, free[axis] / lim))
    if "procs" in free:
        out.append(("procs", free["procs"]))
    if "slice_mem_gb" in free:
        out.append(("slice_mem_gb", free["slice_mem_gb"] / 100.0))
    for ax, (cap, _spec) in _fleet_caps(sample, limits).items():
        if f"fleet_cap_{ax}" in free and cap:
            out.append((f"fleet_cap_{ax}", free[f"fleet_cap_{ax}"] / cap))
    return out


def score(sample: Mapping, need: Estimate, leases: Iterable[Lease] = (), *, host: Optional[str] = None,
          limits: Limits = Limits(), settle_s: Optional[float] = None,
          slice_mem: Optional[SliceMem] = None, now: Optional[float] = None) -> Optional[float]:
    """Higher = more room left after this job (the binding fraction). None = not admitted. On a saturable host a
    negative CPU fraction stays in the min(), so an oversubscribed box ranks below every host with room."""
    v = admit(sample, need, leases, host=host, limits=limits, settle_s=settle_s, slice_mem=slice_mem, now=now)
    if not v.ok:
        return None
    return min(f for _, f in _fractions(v.free, sample, limits))


# ── ONE rule for every workload class: one line, priority by demand (t_e5124426; Ace 2026-10-27 02:5x) ───────────
# "It shouldn't just be one admission rule for both. It should be one admission rule for everything ... also combine
# workers as well and any other kind of workers." Every class (CI runner, Prism review, kanban worker, test-gate run,
# batch) is admitted by admit_class() on the SAME measured axes against the SAME host line; no class gets a private
# metric (load1, procs_running x yield) or a cpu_saturable escape. Higher-priority DEMAND, not a reserved lane or a
# floor (Ace 10-25/10-26), is what holds lower classes back: while a higher class has queued work for this host, each
# lower class sees that queue's next few units as a lease, so it stops short of the line and leaves them room.
HOST_LINE = 0.90             # Ace standing ruling: no host above 90 % busy, whatever the mix
DEFAULT_ORDER = ("main", "prism", "interactive", "kanban", "ci", "test-gate", "batch")
# t_e25aa78b (owner rulings 2026-12-27, Discord 1586760592147095604 and 1586827855076270189): may a worker start pass an
# EARLIER waiting start of another workload (CI, Prism) on a host? fcfs: no. room-for-waiting: only when the host has
# room for both. resources-only: whenever the worker itself fits, so the waiting start waits. An asap start is never passed.
WORKER_ORDERS = ("fcfs", "room-for-waiting", "resources-only")
WORKER_WORKLOAD = "kanban"
DEFAULT_HOLDBACK_UNITS = 2   # "a few units": per higher class with queued demand, at most this many of its units


@dataclasses.dataclass(frozen=True)
class Priority:
    order: tuple = DEFAULT_ORDER       # highest first; a class not named here ranks below every named one
    line: float = HOST_LINE            # cpu_busy_max for every class
    holdback_units: int = DEFAULT_HOLDBACK_UNITS
    priority_mode: str = "spawn-only"
    demand_max_age_s: float = 120.0
    door_window_units: int = 2
    door_hold_max_s: float = 900.0
    verdict_trust_cpu: float = 2.0
    asap_max_units_per_host: int = 2
    preempt_budget_per_tick: int = 0
    worker_order: str = "fcfs"         # one of WORKER_ORDERS (t_e25aa78b)
    classes: Mapping = dataclasses.field(default_factory=dict)

    def rank(self, workload: str) -> int:
        try:
            return self.order.index(workload)
        except ValueError:
            return len(self.order)


@dataclasses.dataclass(frozen=True)
class WaitingUnit:
    at: float
    need: Estimate
    asap: bool = False
    id: str = ""
    ordered: bool = False      # not interchangeable with its workload's other units (admission_demand.unit_ordered)


@dataclasses.dataclass(frozen=True)
class DoorVerdict:
    admittable: int
    binding: str
    deficit_cpu: float
    at: float


@dataclasses.dataclass(frozen=True)
class Plan:
    start: int
    shed: int
    reason: str
    stuck: tuple = ()  # caller logs each (workload, arrival) once; decision remains pure


@dataclasses.dataclass(frozen=True)
class Demand:
    """Queued (not yet started) work of one class that could run on this host, and one unit's estimate there."""
    workload: str
    queued: int
    unit: Estimate
    waiting: tuple = ()
    verdict: Optional[DoorVerdict] = None
    at: Optional[float] = None
    hosts: int = 1     # how many hosts this class-wide queue was published for; its units start on only one of them


def worker_passes(workload: str, d: Demand, u: WaitingUnit, registry: Priority, fits_beside: Callable[[Estimate], bool]) -> bool:
    """Whether a start of ``workload`` may go ahead of ``u``, a waiting start of ``d``'s workload (WORKER_ORDERS).
    ``fits_beside(need)``: the host has room for this start and for ``need`` too. A unit that states no memory is
    counted at its class's published estimate."""
    if workload != WORKER_WORKLOAD or u.asap or registry.worker_order == "fcfs":
        return False
    if registry.worker_order == "resources-only":
        return True
    return fits_beside(u.need if u.need.ram_gb > 0 else dataclasses.replace(u.need, ram_gb=d.unit.ram_gb))


def plan(workload: str, host: str, sample: Mapping, my_units: int, door: Iterable[Demand],
         registry: Priority, leases: Iterable[Lease] = (), *, need: Estimate, now: float,
         own_cpu: float = 0.0, limits: Limits = Limits(), slice_mem: Optional[SliceMem] = None,
         asap: bool = False, settle_s: Optional[float] = None, own_unit: Optional[WaitingUnit] = None) -> Plan:
    """Pure host-door decision. my_units is requested STARTS, own_cpu is current consumer CPU.

    own_unit (t_2a7a47d6, an ordered door unit): this workload's place against other workloads is that unit's own
    first arrival, even past door_hold_max_s. Only the requester's own place: other workloads' plans still drop it.

    No consumer-side arrival/rank logic is needed. spawn-only preserves admit_class, including
    its refusal reason. growth is the per-class opt-out. Returned stuck identities are log events.
    """
    if not isinstance(my_units, int) or isinstance(my_units, bool) or my_units < 0:
        raise ValueError("my_units must be a nonnegative integer")
    if not _num(own_cpu) or own_cpu < 0 or not _num(now):
        raise ValueError("finite now and nonnegative own_cpu required")
    door, leases = list(door), list(leases)
    mode = registry.priority_mode
    if registry.classes.get(workload, {}).get("yield_on") == "growth":
        mode = "spawn-only"
    held, earlier, stuck = [], [], []
    if mode in ("fcfs", "classes"):
        candidates = []
        for d in door:
            if d.at is None or not _num(d.at) or abs(now - d.at) > registry.demand_max_age_s:
                continue
            v = d.verdict
            if v is None or not _num(v.at) or abs(now - v.at) > registry.demand_max_age_s:
                continue
            for u in sorted(d.waiting, key=lambda u: (not u.asap, u.at, u.id))[:registry.door_window_units]:
                at = min(u.at, now)
                if now - at > 7 * 86400:
                    continue
                if now - at > registry.door_hold_max_s:
                    stuck.append((d.workload, at))
                    continue
                candidates.append((d, dataclasses.replace(u, at=at)))
        def key(d, u):
            urgent = u.asap
            rank = registry.rank(d.workload)
            if mode == "classes":
                step = registry.classes.get(d.workload, {}).get("age_step_s", 0)
                if step and now - u.at >= step:
                    rank = max(0, rank - 1)
                return (0 if urgent else 1, rank, u.at, u.id, d.workload)
            return (0 if urgent else 1, u.at, rank, u.id, d.workload)

        def fits_beside(other: Estimate) -> bool:
            return admit_class(sample, workload, need.plus(other), leases, priority=registry, limits=limits, host=host,
                               slice_mem=slice_mem, settle_s=settle_s, now=now).ok

        candidates = [(d, u) for d, u in candidates if d.workload == workload
                      or not worker_passes(workload, d, u, registry, fits_beside)]
        mine = [key(d, u) for d, u in candidates if d.workload == workload]
        if own_unit is not None:
            mine = [key(Demand(workload, 0, need), dataclasses.replace(own_unit, at=min(own_unit.at, now)))]
        if not mine:
            urgent = asap
            mine = [(0 if urgent else 1, now, registry.rank(workload), "", workload) if mode == "fcfs"
                    else (0 if urgent else 1, registry.rank(workload), now, "", workload)]
        for d, u in candidates:
            if d.workload == workload or key(d, u) >= min(mine):
                continue
            if not (d.verdict.admittable >= 1 or d.verdict.binding in CPU_AXES):
                continue
            earlier.append((d, u))
            held.append(Lease(host, d.workload, u.need, math.inf, holdback=True))
    if earlier:
        return Plan(0, 0, f"door:{earlier[0][0].workload} unit waiting since {earlier[0][1].at}", tuple(stuck))
    limit = my_units
    if mode in ("fcfs", "classes"):
        # A batch never jumps a competitor that arrived between this workload's units (t_430834ff): start only
        # this workload's door units that precede the next competing unit the door would hold for.
        rivals = [key(d, u) for d, u in candidates if d.workload != workload
                  and (d.verdict.admittable >= 1 or d.verdict.binding in CPU_AXES)]
        own = [key(d, u) for d, u in candidates if d.workload == workload]
        if rivals and own:
            limit = min(my_units, max(1, sum(1 for k in own if k < min(rivals))))
    start, reason = 0, ""
    for i in range(1, limit + 1):
        total = Estimate(need.cpus * i, need.ram_gb * i, need.gpu_mib * i)
        v = admit_class(sample, workload, total, leases, demand=door if mode == "spawn-only" else (),
                        priority=registry, limits=limits, host=host, slice_mem=slice_mem, settle_s=settle_s, now=now)
        reason = v.reason
        if not v.ok:
            break
        start = i
    return Plan(start, 0, reason, tuple(stuck))


# the psi_cpu names stay readable: a door verdict published by a consumer still on the old admission may bind on them
CPU_AXES = frozenset(("cpu", "psi_cpu_some10", "psi_cpu_some60"))


def holdback(workload: str, demand: Iterable[Demand], priority: Priority, host: str) -> List[Lease]:
    """Leases standing in for the queued work of every class that outranks ``workload``. They never settle (at=inf):
    queued work is not in any sample. An idle higher class (queued 0) holds nothing back.

    Only demand that can start HERE is held for (t_d8103e2f: 92% of 7,566 held_back refusals on 11-13 were 2-4 hosts
    holding 2 units each for one 4-13 card queue). Units the class's dispatcher routed to this host (door ``waiting``)
    are held as they are, never fewer than the class-wide share (Prism e98e931e05d5). A class-wide queue published for
    ``d.hosts`` hosts shares its holdback_units out across them, at least one whole unit per host (a fraction of a unit
    protects no start).

    A worker that may pass every waiting start (worker_order resources-only) has nothing held back from it, as at the
    start door, unless one of them is urgent. spawn-only has no arrival order to pass, so the holdback stays there."""
    mine, out = priority.rank(workload), []
    passes = (workload == WORKER_WORKLOAD and priority.worker_order == "resources-only"
              and priority.priority_mode != "spawn-only")
    for d in demand:
        if d.queued <= 0 or priority.rank(d.workload) >= mine or priority.holdback_units <= 0:
            continue
        if passes and not any(u.asap for u in d.waiting):
            continue
        share = min(int(d.queued), -(-priority.holdback_units // max(1, int(d.hosts))))
        n = min(max(len(d.waiting), share), priority.holdback_units)
        u = d.unit
        # job_class stays the real class, so SliceMem.classes (startswith) still counts it (Prism 44a27d9ae8e6)
        out.append(Lease(host, d.workload,
                         Estimate(u.cpus * n, u.ram_gb * n, u.gpu_mib * n, f"holdback {d.workload} x{n}"),
                         at=math.inf, job_id=f"queued:{d.workload}:{int(d.queued)}", holdback=True))
    return out


def admit_class(sample: Mapping, workload: str, need: Estimate, leases: Iterable[Lease] = (), *,
                demand: Iterable[Demand] = (), priority: Priority = Priority(), limits: Limits = Limits(),
                host: Optional[str] = None, settle_s: Optional[float] = None,
                slice_mem: Optional[SliceMem] = None, now: Optional[float] = None) -> Verdict:
    """THE admission decision for any workload class on any host. ``limits`` supplies the host's own facts
    (mem_reserve_gb, unmeasurable axes); the CPU line is ``priority.line`` and the CPU axis always refuses
    (cpu_saturable is ignored: a class that can run past the line is how one decider starves the others). Every class
    has the same line: the per-class CI line (t_71471192 class_line, admit_ci_cpu_pct) is deleted (t_31911eb0).
    A refusal caused only by higher-priority demand reads ``held_back:<class> ...`` with binding ``priority``."""
    host = host or str(sample.get("host") or "")
    line = priority.line
    lim = dataclasses.replace(limits, cpu_busy_max=line, cpu_saturable=False)
    leases = list(leases)
    demand = list(demand)
    held = holdback(workload, demand, priority, host)
    v = admit(sample, need, leases + held, host=host, limits=lim, settle_s=settle_s, slice_mem=slice_mem, now=now)
    if v.ok or not held:
        return v
    bare = admit(sample, need, leases, host=host, limits=lim, settle_s=settle_s, slice_mem=slice_mem, now=now)
    if not bare.ok:
        return v
    who = ", ".join(f"{d.workload} {d.queued} queued" for d in demand
                    if d.queued > 0 and priority.rank(d.workload) < priority.rank(workload))
    return Verdict(False, "priority", f"held_back:{workload} for {who} ({v.reason})", v.free)


def preempt(workload: str, sample: Mapping, demand: Iterable[Demand], priority: Priority, leases: Iterable[Lease] = (),
            *, limits: Limits = Limits(), host: Optional[str] = None, settle_s: Optional[float] = None) -> int:
    """``priority.preempt_budget_per_tick`` (t_71471192): how many of ``workload``'s units on ``host`` its scheduler
    stops REFILLING this tick, because a class that outranks it has queued units that admit_class refuses here (e.g.
    queued kanban cards on a host that CI keeps at the line). Never a kill: a running unit finishes; only the next
    refill of an exited unit is withheld, at most the budget per tick and at most the refused queue. 0 = today's
    behaviour (the shipped value). Pure."""
    budget = priority.preempt_budget_per_tick
    if type(budget) is not int or budget <= 0:
        return 0
    host = host or str(sample.get("host") or "")
    mine, refused, leases, demand = priority.rank(workload), 0, list(leases), list(demand)
    for d in demand:
        if d.queued <= 0 or priority.rank(d.workload) >= mine:
            continue
        v = admit_class(sample, d.workload, d.unit, leases, demand=demand, priority=priority, limits=limits,
                        host=host, settle_s=settle_s)
        if not v.ok and v.binding != "priority" and not v.reason.startswith("unmeasured"):
            refused += int(d.queued)
    return min(budget, refused)


# ── new agent starts wait while a host's run queue is long (t_5cacdb6f; Ace 2026-12-23, Discord 1585228654604980315) ──
# Every agent loop runs on the Studio, wherever its commands run. admit_start() is the one check each of them asks before
# it starts: kanban workers (pool-placed ones too), delegate_task children and forks, review forks, agent cron jobs and
# detached jobs that launch an agent. The caller keeps its unit queued and asks again.
# The lines and their measurement are fleet/allocation-policy.json `agent_start_line`; a host without a row never holds.
# The signal is load1 as a QUEUE length, not as CPU use: cpu_busy did not follow the harm (the policy row has the numbers).
# Fails OPEN on any error, like the Studio agent pause. Kill switch: touch <fleet root>/state/agent-start-line.off
START_POLICY_REL = Path("fleet") / "allocation-policy.json"
START_STATE_REL = Path("state") / "agent-start-line.json"
START_OFF_REL = Path("state") / "agent-start-line.off"
START_CODE = "studio_load"
START_LOCK_WAIT_S = 1.0
_START_LINES: dict = {}
_START_WARNED: set = set()


def start_line_errors(block) -> list:
    """Structural errors of the policy's `agent_start_line` block ([] = valid)."""
    hosts = block.get("hosts") if isinstance(block, dict) else None
    if not isinstance(hosts, dict):
        return ["agent_start_line.hosts must be an object"]
    errs = []
    for name, row in hosts.items():
        if not isinstance(row, dict) or not isinstance(row.get("hostname"), str) or not row["hostname"]:
            errs.append(f"agent_start_line.hosts.{name}.hostname must name the machine")
            continue
        nums = [row.get(k) for k in ("hold", "release", "start_cost", "ramp_s")]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in nums):
            errs.append(f"agent_start_line.hosts.{name}: hold, release, start_cost and ramp_s must be numbers > 0")
        elif row["release"] >= row["hold"]:
            errs.append(f"agent_start_line.hosts.{name}: release must be below hold")
    return errs


def _start_line(root: Path, hostname: str) -> Optional[Mapping]:
    """This machine's row, or None. Cached per file version."""
    path = Path(root) / START_POLICY_REL
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _START_LINES:
        block = json.loads(path.read_text(encoding="utf-8-sig")).get("agent_start_line")
        errs = start_line_errors(block) if block is not None else []
        if errs:
            raise ValueError(errs[0])
        _START_LINES.clear()
        _START_LINES[key] = (block or {}).get("hosts") or {}
    short = hostname.split(".")[0].lower()
    return next((r for r in _START_LINES[key].values() if r["hostname"].lower() == short), None)


def start_step(load1: float, now: float, state: Mapping, line: Mapping) -> dict:
    """The rule, pure. Next state: {"starts": recent start times, "projected", "held": {"since", "load1", "recent"} | None}.

    A start is charged ``start_cost`` that fades to 0 over ``ramp_s``: load1 is a one-minute average, so it has not shown
    that start yet. A hold begins at ``hold`` and ends under ``release``, both read on the projected load."""
    starts = [t for t in state.get("starts") or () if 0 <= now - t < line["ramp_s"]]
    projected = load1 + sum(line["start_cost"] * (1 - (now - t) / line["ramp_s"]) for t in starts)
    held = state.get("held") or None
    if held and projected < line["release"]:
        held = None
    elif not held and projected >= line["hold"]:
        held = {"since": now, "load1": round(load1, 1), "recent": len(starts)}
    return {"starts": starts, "projected": round(projected, 1), "held": held}


def _start_reason(held: Mapping, line: Mapping) -> str:
    """Constant for the length of one hold, so a queue that records its wait reason records it once. A ``hold`` of 1 or
    less is a closed host, not a load line: it names the row's ``closed_by`` and what starts a card, and no load."""
    since = f"{START_CODE} (held since {time.strftime('%H:%M', time.localtime(held['since']))}: "
    if line["hold"] <= 1:
        by = f" ({line['closed_by']})" if line.get("closed_by") else ""
        return (f"{since}no agent loop starts on this host{by}; a card starts on a pool host that is green in "
                "state/loop-host-readiness.txt and has its provider's door)")
    return (f"{since}load {held['load1']:.0f} "
            f"tasks / {os.cpu_count() or '?'}t "
            f"and {held['recent']} starts in the last {line['ramp_s'] / 60:.0f} min reached {line['hold']:.0f}; "
            f"starts again under {line['release']:.0f})")


def _start_warn(exc: Exception) -> None:
    text = f"{type(exc).__name__}: {exc}"
    if text not in _START_WARNED:
        _START_WARNED.add(text)
        logging.getLogger(__name__).warning("AGENT START LINE IGNORED (%s); agents start whatever the load", text)


def _start_state(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return {"starts": [float(t) for t in doc.get("starts") or ()], "held": doc.get("held")}
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, AttributeError):
        return {}                                    # a damaged file starts over: the next start writes it whole


def admit_start(root, *, book: bool, load1: Optional[float] = None, now: Optional[float] = None,
                hostname: Optional[str] = None) -> Optional[str]:
    """None = one agent may start on this machine now; else the reason it waits. Never raises.

    ``book=True`` counts the start in the same locked step, so callers in different processes cannot all pass on one
    reading. ``book=False`` only asks."""
    try:
        import socket
        root = Path(root)
        line = _start_line(root, hostname or socket.gethostname())
        if line is None or (root / START_OFF_REL).exists():
            return None
        import fcntl                                 # POSIX; the hosts that have a row
        path = root / START_STATE_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a", encoding="utf-8") as fh:
            deadline = time.monotonic() + START_LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("agent-start-line.lock busy") from None
                    time.sleep(0.01)
            t = time.time() if now is None else now
            old = _start_state(path)
            load = os.getloadavg()[0] if load1 is None else load1
            new = start_step(load, t, old, line)
            booked = book and new["held"] is None
            if booked:                               # this start goes; if it takes the load over `hold`, the next one waits
                new = start_step(load, t, {"starts": [*new["starts"], t]}, line)
            if booked or new["held"] != old.get("held"):
                tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps({**new, "at": t}), encoding="utf-8")
                os.replace(tmp, path)
        return _start_reason(new["held"], line) if new["held"] and not booked else None
    except Exception as exc:  # noqa: BLE001 -- a broken check must not stop the fleet
        _start_warn(exc)
        return None


# ── the Studio agent pause, set and cleared by load (t_e48a3549) ─────────────────────────────────────────────────────
# While the pause is on, no new agent starts on the Studio. scripts/studio-agent-pause-watch.py calls this once a minute
# and writes the pause file. The lines are the start line's own `hold` and `release` (one source: raising the start line
# raises these too); `pause_set` / `pause_clear` in the same host row override them. Checked here and not in
# start_line_errors(): a bad override stops the automatic pause, never the start line.
AGENT_PAUSE_READS = 3            # reads in a row above the set line
AGENT_PAUSE_CLEAR_AFTER_S = 600  # seconds below the clear line


def agent_pause_lines(root, hostname: Optional[str] = None) -> Optional[tuple]:
    """(set above, clear below) for this machine, or None when it has no start line row. ValueError on a bad row."""
    import socket
    row = _start_line(Path(root), hostname or socket.gethostname())
    if row is None:
        return None
    lines = (row.get("pause_set", row["hold"]), row.get("pause_clear", row["release"]))
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in lines):
        raise ValueError("agent_start_line: pause_set and pause_clear must be numbers > 0")
    if lines[1] >= lines[0]:
        raise ValueError(f"agent_start_line: the pause clears at {lines[1]:g}, which is not below its set line {lines[0]:g}")
    return lines


def read_load5() -> float:
    """This host's 5-minute load average, for agent_pause_step()."""
    return os.getloadavg()[1]


def agent_pause_step(load5: float, paused: bool, state: Mapping, now: float, lines: tuple) -> tuple:
    """(action, next state) of one read: action is "set", "clear" or None. ``state`` is the previous call's next state:
    {"above": reads in a row} or {"below_since": epoch}. ``lines`` is agent_pause_lines(). A load between the lines holds
    a pause and restarts its wait."""
    set_above, clear_below = lines
    if not paused:
        above = int(state.get("above") or 0) + 1 if load5 > set_above else 0
        return ("set", {}) if above >= AGENT_PAUSE_READS else (None, {"above": above})
    if load5 >= clear_below:
        return None, {}
    since = float(state.get("below_since") or now)
    return ("clear", {}) if now - since >= AGENT_PAUSE_CLEAR_AFTER_S else (None, {"below_since": since})


_GB = float(1 << 30)


def _cg_bytes(path: Path) -> Optional[float]:
    """A cgroup v2 memory file: a byte count, or None for "max" / absent / unreadable."""
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        return float(int(raw))
    except ValueError:
        return None


def read_slice_memory(name: str = "kanbanw.slice", *, cgroup_root="/sys/fs/cgroup",
                      classes: tuple = ("kanban",)) -> Optional[SliceMem]:
    """The slice's memory cap + use from cgroup v2 (the lower finite one of memory.high / memory.max;
    memory.current; Prism 8081ac5d7bce). None when the
    slice does not exist or has no finite cap (no slice axis: the host axis alone applies). A finite cap with an
    unreadable memory.current keeps the axis with ``current_gb=None``, so admit() refuses ``unmeasured:slice_mem_gb``
    instead of dropping the slice (fail closed, Prism b137e9c52918)."""
    d = Path(cgroup_root) / name
    cur = _cg_bytes(d / "memory.current")
    high, mx = _cg_bytes(d / "memory.high"), _cg_bytes(d / "memory.max")
    finite = [x for x in (high, mx) if x is not None]
    limit = min(finite) if finite else None
    if limit is None:
        return None
    return SliceMem(name=name, limit_gb=limit / _GB, current_gb=None if cur is None else cur / _GB,
                    classes=tuple(classes))


# ── the estimate-vs-actual ledger (the estimator itself is scripts/lib/work_estimate.py, t_9e395789) ──────────────
def record_actual(path, *, job_class: str, host: str, cpus: float, ram_gb: float, gpu_mib: float = 0.0,
                  at: float, job_id: Optional[str] = None, estimated: Optional[Estimate] = None,
                  cpu_s: Optional[float] = None, wall_s: Optional[float] = None,
                  ram_peak_gb: Optional[float] = None) -> dict:
    """Append one measured peak to the history ledger (jsonl). ``estimated`` is kept on the row so the FWA status page
    can show estimate-vs-actual per class (a bad estimate is visible, not silent). ``cpu_s`` / ``wall_s`` (optional:
    the run's cpu-seconds and wall seconds) feed work_estimate's cpu_s / wall_s; absent = not measured, never 0.
    ``ram_peak_gb`` (optional): the raw peak with reclaimable cache, beside ram_gb which leaves it out; no reader."""
    row = {"schema": SCHEMA, "class": job_class, "host": host, "cpus": round(float(cpus), 3),
           "ram_gb": round(float(ram_gb), 3), "gpu_mib": round(float(gpu_mib), 1), "at": float(at), "job_id": job_id}
    for k, v in (("cpu_s", cpu_s), ("wall_s", wall_s), ("ram_peak_gb", ram_peak_gb)):
        if v is not None:
            row[k] = round(float(v), 3)
    if estimated is not None:
        row["estimated"] = {"cpus": estimated.cpus, "ram_gb": estimated.ram_gb, "gpu_mib": estimated.gpu_mib,
                            "source": estimated.source}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("ab+") as fh:
        # a torn last line (a writer died mid-row) must not swallow this row: start on a fresh line (Prism bcbf705a6bab)
        lead = b""
        fh.seek(0, 2)
        if fh.tell() > 0:
            fh.seek(-1, 2)
            if fh.read(1) != b"\n":
                lead = b"\n"
        fh.write(lead + (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
    return row


def read_history(path, *, since: Optional[float] = None) -> List[dict]:
    """Rows of the history ledger; a torn last line or a foreign row is skipped (append-only, never fatal)."""
    out: List[dict] = []
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()   # a BOM-prefixed ledger keeps its 1st row
    except FileNotFoundError:
        return out
    for ln in lines:
        try:
            r = json.loads(ln)
            if not (isinstance(r, dict) and r.get("schema") == SCHEMA):
                continue
            if since is not None and float(r.get("at") or 0) < since:
                continue
        except (ValueError, TypeError):
            continue                       # torn line or a bad `at` (Prism feea7aeecbda): skip the row, never fatal
        out.append(r)
    return out


def _history_row(ln) -> Optional[dict]:
    try:
        r = json.loads(ln)
    except (ValueError, TypeError):
        return None
    return r if isinstance(r, dict) and r.get("schema") == SCHEMA else None


# t_30e2bf1f: the long-lived reader of the class-usage ledger keeps only the rows an estimate can read. work_estimate
# prices a (class, host) from its newest WINDOW rows and falls back to the class's newest WINDOW rows on any host, and
# both are subsets of "the newest ``keep`` rows of every (class, host)". The reader before it kept every row of 15 days
# (379k of 977k on the Studio, 2026-12-23), compared all 290 MB consumed bytes again on every call and handed out a new
# 379k-row tuple per appended row (43 a minute), which every memo downstream then rebuilt from nothing: allocd spent
# most of a core on it and a kanban admit waited past its 2 s budget.
HISTORY_KEEP_S = 15 * 86400.0        # a cold read stops at rows this much older than the newest (readers window at 14 d)
HISTORY_BLOCK = 1 << 22              # a cold read goes backwards from the end of the file in blocks of this size
HISTORY_HEAD = 256
HISTORY_CHECK_S = 60.0               # how often the kept lines are compared with the file again
HISTORY_CHECK_GAP = 1 << 18          # kept lines closer than this are compared in one read
HISTORY_RACY_NS = 100_000_000        # a stat this close to the last write proves nothing (coarse mtimes): compare bytes
_HISTORY_CACHE: dict = {}            # (path, keep) -> _Tail
_HISTORY_LOCK = threading.Lock()
# record_actual writes sorted keys, so a row's key is readable without parsing it; only used to skip a row that is
# older than the ``keep`` kept ones of its key, and a line of any other shape is parsed.
_ROW_HEAD = re.compile(rb'\{"at": ([0-9]+(?:\.[0-9]+)?), "class": "([^"\\]*)", ')
_ROW_HOST = re.compile(rb', "host": "([^"\\]*)", ')


def _lines(buf: bytes) -> List[bytes]:
    """The whole lines of ``buf``, newline kept; a torn tail is left out."""
    return [ln + b"\n" for ln in buf.split(b"\n")[:-1]]


class _Tail:
    """One ledger file's kept rows. The file stays OPEN while cached, so its inode cannot be recycled by an unlink +
    recreate (Prism e2ace455c12a)."""

    def __init__(self, fh, keep: int):
        self.fh, self.keep = fh, keep
        self.reset()

    def reset(self) -> None:
        self.end = 0                 # bytes consumed: whole lines only
        self.head = b""
        self.sig = None              # (mtime_ns, ctime_ns, size) the rows were read at
        self.checked = time.monotonic()   # of the last comparison of the kept lines; the cold read that follows is one
        self.kept: dict = {}         # (class, host) -> min-heap of (at, offset, raw line, read-only row)
        self.rows: tuple = ()
        self.moved = False           # an evicted line was not in the file any more

    def take(self, ln: bytes, off: int) -> Optional[float]:
        """Keep the line at ``off`` if it is among the newest of its key; -> its ``at`` (None: not a usable row)."""
        m = _ROW_HEAD.match(ln)
        host = m and _ROW_HOST.search(ln, m.end())
        if host:
            heap = self.kept.get((m[2].decode("utf-8", "replace"), host[1].decode("utf-8", "replace")))
            if heap is not None and len(heap) >= self.keep and (float(m[1]), off) <= heap[0][:2]:
                return float(m[1])
        r = _history_row(ln.decode("utf-8-sig" if off == 0 else "utf-8", "replace"))   # Prism 5799d4eb7009: a BOM
        at = _row_at(r) if r is not None else None
        if at is None:
            return None
        key = (r.get("class"), r.get("host"))
        heap = self.kept.setdefault(key if all(isinstance(k, str) for k in key) else repr(key), [])
        item = (at, off, ln, MappingProxyType(r))
        if len(heap) < self.keep:
            heapq.heappush(heap, item)
        elif item[:2] > heap[0][:2]:
            _, was, old, _ = heapq.heapreplace(heap, item)
            # no later comparison reads an evicted line, so an append compares it here (3ca362bb4255)
            if self.sig is not None and self.read(was, len(old)) != old:
                self.moved = True
        return at

    def unchanged(self, st) -> bool:
        """The consumed bytes that matter are still there: the head, and once per HISTORY_CHECK_S every kept line (Prism
        001b1324e2a1: a middle row rewritten in place at its old length, then followed by an append, which no stat
        shows). Few large reads: each one gives up the GIL, and one read per kept line (4,166 on the Studio's ledger)
        waited its turn behind every busy thread 4,166 times."""
        if st.st_size < self.end or self.read(0, len(self.head)) != self.head:
            return False
        if time.monotonic() - self.checked < HISTORY_CHECK_S:
            return True
        self.checked = time.monotonic()
        group: list = []
        for off, ln in [*sorted((off, ln) for h in self.kept.values() for _, off, ln, _ in h), (math.inf, b"")]:
            if group and off - group[-1][0] - len(group[-1][1]) > HISTORY_CHECK_GAP:
                base = group[0][0]
                buf = self.read(base, group[-1][0] + len(group[-1][1]) - base)
                if any(buf[o - base:o - base + len(k)] != k for o, k in group):
                    return False
                group = []
            group.append((off, ln))
        return True

    def refresh(self) -> tuple:
        st = os.fstat(self.fh.fileno())
        sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        # a comparison that is due runs on an idle file too: the append after a rewrite may have skipped it (67d87e3bd648)
        if (sig == self.sig and time.time_ns() - st.st_mtime_ns > HISTORY_RACY_NS
                and time.monotonic() - self.checked < HISTORY_CHECK_S):
            return self.rows
        # the same size with a moved mtime is a rewrite in place: an append always grows the file (Prism e63812f5e349)
        if self.sig is not None and st.st_size == self.sig[2]:
            self.checked = -math.inf          # nothing was appended: whatever moved the stat, compare now
        if self.sig is not None and ((st.st_size == self.sig[2] and st.st_mtime_ns != self.sig[0])
                                     or not self.unchanged(st)):
            self.reset()
        was = self.end
        self.cold(st.st_size) if was == 0 else self.append(st.st_size)
        if self.moved:
            self.reset()
            was = 0
            self.cold(st.st_size)
        if self.end != was:
            items = sorted((it for h in self.kept.values() for it in h), key=lambda it: it[:2])
            self.rows = tuple(it[3] for it in items)
            if len(self.head) < HISTORY_HEAD:
                self.head = self.read(0, min(HISTORY_HEAD, self.end))
        self.sig = sig
        return self.rows

    def read(self, off: int, size: int) -> bytes:
        """``size`` bytes at ``off``, fewer only at the end of the file: one unbuffered read may stop short of that."""
        self.fh.seek(off)
        buf = got = self.fh.read(size)
        while got and len(buf) < size:
            got = self.fh.read(size - len(buf))
            buf += got
        return buf

    def append(self, size: int) -> None:
        for ln in _lines(self.read(self.end, size - self.end)):   # a torn tail is read again next call
            self.take(ln, self.end)
            self.end += len(ln)

    def cold(self, size: int) -> None:
        """Backwards from the end: the kept rows are the newest, so almost every older line is skipped unparsed, and
        the read stops at the first block that holds nothing inside HISTORY_KEEP_S."""
        pos, rest, newest = size, b"", None
        while pos > 0:
            pos, stop = max(0, pos - HISTORY_BLOCK), pos
            buf = self.read(pos, stop - pos) + rest
            cut = 0 if pos == 0 else buf.find(b"\n") + 1   # the line the block starts inside belongs to the next one
            if self.end == 0:
                last = buf.rfind(b"\n") + 1
                if last == 0:
                    rest = buf
                    continue
                self.end, buf = pos + last, buf[:last]
            if pos > 0 and cut == 0:
                rest = buf
                continue
            rest, off, ats = buf[:cut], pos + len(buf), []
            for ln in reversed(_lines(buf[cut:])):
                off -= len(ln)
                at = self.take(ln, off)
                if at is not None:
                    ats.append(at)
            if ats:
                newest = max(ats) if newest is None else newest
                if max(ats) < min(newest, time.time()) - HISTORY_KEEP_S:
                    break


def _row_at(r) -> Optional[float]:
    try:
        a = float(r.get("at") or 0)
    except (TypeError, ValueError, OverflowError):   # OverflowError: a huge JSON int (Prism 1020d7737d3e)
        return None
    return a if math.isfinite(a) else None


def read_history_tail(path, keep: int) -> tuple:
    """The newest ``keep`` rows of every (class, host) of an APPEND-ONLY history ledger, in ``at`` order, as read-only
    mappings. While the file does not change every call returns the SAME tuple object, so the identity memos downstream
    (work_estimate.snap_memo) hit across requests. A replaced (new inode), shrunk or rewritten file is read afresh."""
    p = Path(path)
    key = (str(p), keep)
    with _HISTORY_LOCK:
        tail = _HISTORY_CACHE.get(key)
        try:
            st = os.stat(p)
        except FileNotFoundError:
            st = None
        if tail is not None:
            held = os.fstat(tail.fh.fileno())
            if st is None or (st.st_dev, st.st_ino) != (held.st_dev, held.st_ino):
                _HISTORY_CACHE.pop(key).fh.close()
                tail = None
        if tail is None:
            try:
                # unbuffered: a read buffer outlives reset() and hands back bytes rewritten since (Prism 14cd243b036d)
                tail = _HISTORY_CACHE[key] = _Tail(p.open("rb", buffering=0), keep)
            except FileNotFoundError:
                return ()
        return tail.refresh()
