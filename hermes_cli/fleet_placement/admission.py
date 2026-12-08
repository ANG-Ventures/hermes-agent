"""admission: ONE admission predicate for every consumer on every host (t_dc960eab R2; Ace 2026-10-18 13:13 / 14:33 /
15:4x / 15:5x). Imported by placement/allocd (kanban, test-gate, Prism) and by the CI runner allocator (t_5b8758f3
item A). Pure: no I/O except the two small history helpers at the bottom. No slots, no per-worker constant.

    "It asks whether there's room for THIS thing and it ESTIMATES how much that thing will take." (Ace 15:5x)

admit(sample, need, leases) -> Verdict
  sample   one host row of the pushed utilization vector (scripts/host-pressure.py / `fleet-host busy --json`):
           at, os, ncpu, cpu_busy (0..1, /proc/stat or host_statistics delta; never load1), mem_available_gb,
           psi_cpu_some10, psi_mem_some10, psi_io_some10 (Linux; None on darwin), optional procs/maxproc,
           gpu_free_mib, slo_breach (a latency-SLO guard, e.g. the ACE-AI voice hub: True = saturated).
  need     Estimate for THIS job class on THIS host: cpus, ram_gb, gpu_mib (from work_estimate.estimate(), the ONE
           estimator every consumer uses (t_9e395789); never a constant).
  leases   estimates already admitted on this host whose job the sample does not show yet (Lease.at > sample.at -
           settle_s): the lease is the ONLY stand-in for a count (doctrine rule 3/4).
Every axis must have room; the first saturated axis is `binding`. An axis the host's OS cannot measure (PSI on
darwin) is skipped; any other unmeasured required axis REFUSES (fail closed, `unmeasured:<axis>`).

Limits are utilization fractions / pressure percentages per host (Limits), not counts. `cpu_saturable` (ci-box,
ace-ai, ace-media today) makes the CPU axis a score penalty instead of a refusal; memory, PSI mem/io, procs, GPU and
the SLO guard still refuse.

A consumer that runs inside its own cgroup (kanban workers in kanbanw.slice: ci-box MemoryHigh 56G / MemoryMax 60G,
ace-ai / ace-media 24G) passes ``slice_mem`` (read_slice_memory()): the slice is a second memory axis, free =
slice limit - slice memory.current - live leases of the slice's classes - this job, so admission refuses at the cap
the kernel would enforce, not at the (much larger) host MemAvailable bound (Prism 063a212ff63e).

score(sample, need, leases) orders admitted hosts (Ace's (b): spread by free capacity, never by load-vs-cores): the
binding free fraction after this job, PSI cpu as a penalty.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import threading
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, List, Mapping, Optional, Sequence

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


@dataclasses.dataclass(frozen=True)
class Limits:
    cpu_busy_max: float = 0.90         # fraction of all CPUs busy after this job
    mem_reserve_gb: float = 0.0        # held back for residents (the host table's mem_reserve_gb)
    psi_cpu_max: float = 40.0          # PSI some avg10 %, a refusal unless cpu_saturable
    psi_cpu60_max: float = 25.0        # PSI cpu some avg60 % (FWA R2c), a refusal when MEASURED, unless cpu_saturable
    psi_mem_max: float = 20.0          # 14:33 readback: refuse at PSI mem some > 20 % even at low CPU
    psi_io_max: float = 30.0
    procs_frac_max: float = 0.85       # procs / maxproc
    cpu_saturable: bool = False        # CPU over the line = score penalty, never a refusal
    unmeasurable: tuple = ()           # axes this host's OS cannot report (never required)
    r2c: bool = False                  # scorer v2 (FWA R2c) only: the avg60 axis + PSI cpu closing AT its line; False =
                                       # the pre-R2c predicate byte for byte (the v1 kill switch, Prism 78da7ab3e3d9)
    psi_cpu_busy_floor: float = 0.0    # psi_cpu_exempt(): below this cpu_busy PSI cpu neither refuses nor scores.
                                       # 0 = off (every caller but placement._limits, so the CI allocator is unchanged)
    ramp_cpus: tuple = ()              # ((job_class, cpus), ...): an UNSETTLED lease of that class is charged its
                                       # measured first-settle_s CPU instead of its full estimate (live_leases ramp;
                                       # t_7566ba56). () = every lease at its full estimate (the rule before)
    ramp_by_sample_age: bool = False   # t_aeb2c1f8: the ramp lasts settle_s + the sample's age (live_leases
                                       # by_sample_age), so a lease the sample cannot show yet keeps the ramp.
                                       # False = the ramp ends at settle_s of the lease's own age (the rule before)
    fleet_cap: tuple = ()              # ((axis, N | "P%"), ...), axis in FLEET_CAP_AXES: the host's ONE cap on fleet
                                       # work (config/fleet-hosts.json hosts.<id>.fleet_cap, t_31911eb0). () = no cap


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


# t_d7881247 / t_e0fbc8c9: PSI cpu `some` counts a task waiting on its cgroup's cpu.max (CFS quota throttling), so a
# host with idle CPUs reads high PSI cpu (ACE-AI 11-13 05:00: busy 0.31, psi60 78; 1,023 of 1,500 pressure-stall
# refusals at busy < 0.5). Below the floor PSI cpu measures a quota, not host contention. ONE predicate: allocd's start
# check reads it on the sample's cpu_busy (admit() via Limits.psi_cpu_busy_floor); the CI allocator's own
# psi_cpu_exempt(ema) is the same rule on its 60 s busy EMA (test_admission pins the two contracts equal).
PSI_CPU_BUSY_FLOOR = 0.5


def psi_cpu_exempt(busy, floor: float = PSI_CPU_BUSY_FLOOR) -> bool:
    """True = busy (fraction of all CPUs) is measured and under ``floor``: PSI cpu is quota throttling there, not host
    contention. Unmeasured busy is never exempt (fail closed), nor is a busy fraction outside 0..1, which cannot be a
    real reading (t_ceac26cb); floor <= 0 = never (the rule before t_d7881247)."""
    return _num(floor) and floor > 0 and _num(busy) and 0.0 <= float(busy) <= 1.0 and float(busy) < float(floor)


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


def live_leases(leases: Iterable[Lease], host: str, sample_at: Optional[float], *,
                settle_s: float = DEFAULT_SETTLE_S, ramp: Optional[Mapping[str, float]] = None,
                now: Optional[float] = None, by_sample_age: bool = False) -> Estimate:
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
    sample's age is bounded by the caller's freshness check (placement DEFAULT_STALE_AFTER_S 60 s)."""
    ramp_s = settle_s
    if by_sample_age and _num(now) and sample_at is not None and _num(sample_at):
        ramp_s = settle_s + float(now) - float(sample_at)
    tot = Estimate()
    for le in leases:
        if le.host != host:
            continue
        if sample_at is None or le.at > float(sample_at) - settle_s:
            need = le.need
            r = (ramp or {}).get(le.job_class)
            if (not le.holdback and math.isfinite(le.at) and _num(r) and 0 <= r < need.cpus and _num(now)
                    and float(now) - le.at < ramp_s):
                need = dataclasses.replace(need, cpus=float(r))
            tot = tot.plus(need)
    return tot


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
          limits: Limits = Limits(), settle_s: float = DEFAULT_SETTLE_S,
          slice_mem: Optional[SliceMem] = None, now: Optional[float] = None) -> Verdict:
    host = host or str(sample.get("host") or "")
    if not host:                           # no host: no lease can match, so every in-flight lease would be ignored
        return Verdict(False, "host", "unmeasured:host", {})      # fail closed (Prism 5702b20dda6c)
    unmeasurable = set(limits.unmeasurable) | (set(DARWIN_UNMEASURABLE) if sample.get("os") == "darwin" else set())
    if psi_cpu_exempt(sample.get("cpu_busy"), limits.psi_cpu_busy_floor):
        unmeasurable |= {"psi_cpu_some10", "psi_cpu_some60"}     # quota throttling, not contention (t_e0fbc8c9)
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
    held = live_leases(leases, host, at, settle_s=settle_s, ramp=ramp, now=now, by_sample_age=limits.ramp_by_sample_age)
    free: dict = {}
    # an unmeasured axis is noted and the rest still computed: a MEASURED saturation names the refusal ahead of it,
    # so the band reads hot, not unknown, when memory refuses and cpu_busy is missing (t_f64c6d34, Prism d60feae165ed)
    unmeasured: list = []
    if slice_mem is not None:
        if not (_num(slice_mem.limit_gb) and _num(slice_mem.current_gb)):
            unmeasured.append(("slice_mem_gb", f"unmeasured:slice_mem_gb ({slice_mem.name})"))
        else:
            inside = [le for le in leases if any(le.job_class.startswith(c) for c in slice_mem.classes)]
            held_slice = live_leases(inside, host, sample.get("at"), settle_s=settle_s)
            free["slice_mem_gb"] = (float(slice_mem.limit_gb) - float(slice_mem.current_gb)
                                    - held_slice.ram_gb - need.ram_gb)

    def missing(axis):
        unmeasured.append((axis, f"unmeasured:{axis}"))

    # memory: available - residents' reserve - live leases - this job
    if not _num(sample.get("mem_available_gb")):
        missing("mem_available_gb")
    else:
        free["mem_gb"] = float(sample["mem_available_gb"]) - limits.mem_reserve_gb - held.ram_gb - need.ram_gb
    # cpu: measured busy fraction + leases + this job, over all CPUs (never load1, never a core count)
    ncpu = sample.get("ncpu")
    if not _num(ncpu) or ncpu <= 0:
        missing("ncpu")
    elif not _num(sample.get("cpu_busy")):
        missing("cpu_busy")
    else:
        busy_after = float(sample["cpu_busy"]) + (held.cpus + need.cpus) / float(ncpu)
        free["cpu"] = limits.cpu_busy_max - busy_after
    for axis, lim in (("psi_mem_some10", limits.psi_mem_max), ("psi_io_some10", limits.psi_io_max),
                      ("psi_cpu_some10", limits.psi_cpu_max)):
        if axis in unmeasurable:
            continue
        if not _num(sample.get(axis)):
            missing(axis)
            continue
        free[axis] = lim - float(sample[axis])
    # R2c avg60 stall closure (t_d456e9cd): read when the sampler pushed it; a pre-avg60 sample is not refused for it
    if limits.r2c and not {"psi_cpu_some10", "psi_cpu_some60"} & unmeasurable and _num(sample.get("psi_cpu_some60")):
        free["psi_cpu_some60"] = limits.psi_cpu60_max - float(sample["psi_cpu_some60"])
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
                                     by_sample_age=limits.ramp_by_sample_age and fresh)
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
    order = ("slice_mem_gb", "mem_gb", "psi_mem_some10", "psi_io_some10", "procs", "gpu_mib", "psi_cpu_some10",
             "psi_cpu_some60", "cpu")
    at_line = ("psi_cpu_some10", "psi_cpu_some60") if limits.r2c else ()
    for axis in order:
        # R2c only: PSI cpu closes AT its line (avg10 >= 40 OR avg60 >= 25, as closed_when does on the legacy path)
        if axis not in free or free[axis] > 0 or (free[axis] == 0 and axis not in at_line):
            continue
        if axis in ("cpu", "psi_cpu_some10", "psi_cpu_some60") and limits.cpu_saturable:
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
    for axis, lim in (("psi_mem_some10", limits.psi_mem_max), ("psi_io_some10", limits.psi_io_max),
                      ("psi_cpu_some10", limits.psi_cpu_max), ("psi_cpu_some60", limits.psi_cpu60_max)):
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
          limits: Limits = Limits(), settle_s: float = DEFAULT_SETTLE_S,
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


def plan(workload: str, host: str, sample: Mapping, my_units: int, door: Iterable[Demand],
         registry: Priority, leases: Iterable[Lease] = (), *, need: Estimate, now: float,
         own_cpu: float = 0.0, limits: Limits = Limits(), slice_mem: Optional[SliceMem] = None,
         asap: bool = False, settle_s: float = DEFAULT_SETTLE_S, own_unit: Optional[WaitingUnit] = None) -> Plan:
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


CPU_AXES = frozenset(("cpu", "psi_cpu_some10", "psi_cpu_some60"))


def holdback(workload: str, demand: Iterable[Demand], priority: Priority, host: str) -> List[Lease]:
    """Leases standing in for the queued work of every class that outranks ``workload``. They never settle (at=inf):
    queued work is not in any sample. An idle higher class (queued 0) holds nothing back.

    Only demand that can start HERE is held for (t_d8103e2f: 92% of 7,566 held_back refusals on 11-13 were 2-4 hosts
    holding 2 units each for one 4-13 card queue). Units the class's dispatcher routed to this host (door ``waiting``)
    are held as they are, never fewer than the class-wide share (Prism e98e931e05d5). A class-wide queue published for
    ``d.hosts`` hosts shares its holdback_units out across them, at least one whole unit per host (a fraction of a unit
    protects no start)."""
    mine, out = priority.rank(workload), []
    for d in demand:
        if d.queued <= 0 or priority.rank(d.workload) >= mine or priority.holdback_units <= 0:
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
                host: Optional[str] = None, settle_s: float = DEFAULT_SETTLE_S,
                slice_mem: Optional[SliceMem] = None, now: Optional[float] = None) -> Verdict:
    """THE admission decision for any workload class on any host. ``limits`` supplies the host's own facts
    (mem_reserve_gb, unmeasurable axes); the CPU line is ``priority.line`` and the CPU / PSI cpu axes always refuse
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
            *, limits: Limits = Limits(), host: Optional[str] = None, settle_s: float = DEFAULT_SETTLE_S) -> int:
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
                  cpu_s: Optional[float] = None, wall_s: Optional[float] = None) -> dict:
    """Append one measured peak to the history ledger (jsonl). ``estimated`` is kept on the row so the FWA status page
    can show estimate-vs-actual per class (a bad estimate is visible, not silent). ``cpu_s`` / ``wall_s`` (optional:
    the run's cpu-seconds and wall seconds) feed work_estimate's cpu_s / wall_s; absent = not measured, never 0."""
    row = {"schema": SCHEMA, "class": job_class, "host": host, "cpus": round(float(cpus), 3),
           "ram_gb": round(float(ram_gb), 3), "gpu_mib": round(float(gpu_mib), 1), "at": float(at), "job_id": job_id}
    for k, v in (("cpu_s", cpu_s), ("wall_s", wall_s)):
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


# path -> [open binary file, bytes consumed, rows parsed so far, consumed bytes, head checkpoint, (mtime_ns, size)]
# (read_history_cached; t_c9fd9c5e). Checkpoints = every consumed byte, kept and compared exactly (t_48cb7ec2,
# t_990ca939) and the first CHECKPOINT_BYTES of them: re-read before reusing the rows, so a truncate + refill to the old size or past it, or an
# in-place rewrite of ANY consumed row (same inode), resets the cache instead of replaying the old generation. An append always grows the file, so the same size with a moved mtime
# is an in-place rewrite and resets too, whatever the checkpoints say (Prism e63812f5e349).
# The file stays OPEN while its rows are cached, so its inode cannot be recycled by an unlink + recreate (Prism e2ace455c12a).
_HISTORY_CACHE: dict = {}
_HISTORY_LOCK = threading.Lock()
CHECKPOINT_BYTES = 256


def _checkpoint_ok(fh, consumed: int, want) -> bool:
    """``want`` = EVERY consumed byte, kept (Prism 001b1324e2a1, t_48cb7ec2): a same-size in-place rewrite of a MIDDLE
    row that keeps the head + tail bytes, followed by an append (size moved, so the mtime arm is blind), still resets.
    t_990ca939: the re-read prefix is compared byte for byte with the kept bytes instead of re-hashed (21 MB: sha256
    ~12 ms, compare ~3 ms; 75 MB: 44 vs ~22 ms). Exact equality is at least the guarantee the digest gave; the cost is
    one copy of the consumed bytes in memory, beside the rows parsed from them. Parsing is ~11 ms/MiB, so the
    incremental read keeps its point."""
    if consumed <= 0:
        return True
    fh.seek(0)
    off = 0
    while off < consumed:
        b = fh.read(min(consumed - off, 1 << 20))
        if not b or b != want[off:off + len(b)]:
            return False
        off += len(b)
    return True


def _head_ok(fh, want: bytes) -> bool:
    if not want:
        return True
    fh.seek(0)
    return fh.read(len(want)) == want


def read_history_cached(path, *, since: Optional[float] = None) -> List[dict]:
    """read_history() for a long-lived reader of an APPEND-ONLY ledger: each call parses only the bytes appended since
    the previous call (t_c9fd9c5e). allocd ran read_history() on the whole 14-day class-usage.jsonl inside every
    utilization admit, i.e. under the reservation-ledger flock; at 100k rows that is ~0.7 s of flock per admit, so
    renews queued behind admits past alloc_client's 2 s timeout (allocd_unreachable) and the fallback then lost the
    flock race (allocd_wedged_lock). Same rows and filters as read_history(); an incomplete last line waits for its
    newline. A replaced (new inode) or shrunk file is re-read from byte 0. The cached descriptor is held open, so the
    inode it names cannot be reused while cached; each call compares stat(path) with fstat() of that descriptor, and
    a mismatch closes it and reads the path afresh from byte 0 (Prism e2ace455c12a). Reads always come from the held
    descriptor, so a rotation after the stat() returns the old file's rows once, never the old offset in a new file."""
    rows = _read_cached(path, frozen=False)
    if since is None:
        return rows
    out: List[dict] = []
    for r in rows:
        try:
            if float(r.get("at") or 0) < since:
                continue
        except (ValueError, TypeError):
            continue
        out.append(r)
    return out


def read_history_frozen(path) -> tuple:
    """Every row read_history_cached(path) returns, as a TUPLE of read-only copies (MappingProxyType over a private
    dict), validated exactly as read_history_cached validates. t_71ff933a: placement.history_snapshot() copied every
    row of the ledger on each call (77k rows: ~170 ms on the Studio's py3.9, twice per unified /admit, under
    STATE.lock). Each row is now copied once, beside the cached rows; while the ledger has not grown every call
    returns the SAME tuple object, so the identity memos downstream (placement.history_window, admit_context's class
    filter, work_estimate._class_rows) hit across requests. A cache reset (rewrite, shrink, new inode) re-copies."""
    return _read_cached(path, frozen=True)


def _read_cached(path, *, frozen: bool):
    p = Path(path)
    key = str(p)
    with _HISTORY_LOCK:
        hit = _HISTORY_CACHE.get(key)
        try:
            st = os.stat(p)
        except FileNotFoundError:
            st = None
        if hit is not None:
            held = os.fstat(hit[0].fileno())
            if st is None or (st.st_dev, st.st_ino) != (held.st_dev, held.st_ino):
                hit[0].close()
                _HISTORY_CACHE.pop(key, None)
                hit = None
            elif (held.st_size < hit[1] or (held.st_size == hit[5][1] and held.st_mtime_ns != hit[5][0])
                  or not _checkpoint_ok(hit[0], hit[1], hit[3]) or not _head_ok(hit[0], hit[4])):
                hit[1:5] = [0, [], bytearray(), b""]   # shrunk or rewritten in place: start over
        if hit is None:
            try:
                hit = [p.open("rb"), 0, [], bytearray(), b"", (None, None), None]
            except FileNotFoundError:
                return () if frozen else []
        fh = hit[0]
        fh.seek(hit[1])
        chunk = fh.read()
        end = chunk.rfind(b"\n") + 1               # only whole lines; a torn tail is read again next call
        # utf-8-sig strips a BOM at byte 0 only: a BOM-prefixed ledger keeps its first row (Prism 5799d4eb7009)
        text = chunk[:end].decode("utf-8-sig" if hit[1] == 0 else "utf-8", errors="replace")
        for ln in text.splitlines():
            r = _history_row(ln)
            if r is not None:
                hit[2].append(r)
        if end:
            hit[3] += chunk[:end]
            if len(hit[4]) < CHECKPOINT_BYTES:
                hit[4] = (hit[4] + chunk[:end])[:CHECKPOINT_BYTES]
        hit[1] += end
        after = os.fstat(fh.fileno())
        hit[5] = (after.st_mtime_ns, after.st_size)
        _HISTORY_CACHE[str(p)] = hit
        if not frozen:
            return list(hit[2])
        # hit[6] = (the rows list it copies, [copies], tuple of them): a reset replaces hit[2] with a new list
        fz = hit[6]
        if fz is None or fz[0] is not hit[2]:
            fz = hit[6] = (hit[2], [], ())
        copies = fz[1]
        if len(copies) < len(hit[2]):
            copies.extend(MappingProxyType(dict(r)) for r in hit[2][len(copies):])
            fz = hit[6] = (hit[2], copies, tuple(copies))
        return fz[2]
