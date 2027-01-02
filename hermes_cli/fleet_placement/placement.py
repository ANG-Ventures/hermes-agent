"""placement -- ONE placement scorer: balance by measured HEADROOM and reservations, never by rank.

Card t_499e107f (Ace 2026-10-12 16:34: "ace ai doesn't need to be last pick, we just need load balancing
instead"). PR #3925 made one host the last pick for remote test-gate runs and the allocation handoff
(plans/2026-10-12_fleet-work-allocation-handoff.md, mechanism 4) proposed a fixed order of three hosts.
Both were rank pins. This module replaces them for every consumer that places work (test-gate local +
remote, kanban dispatch, Prism router admission, babysit launch):

    import placement
    table = placement.load_hosts()                         # config/fleet-hosts.json, rank-free by construction
    samples = placement.samples_from_pressure(doc, now=time.time())   # var/fleet-pressure.json rows
    d = placement.choose(table, "test-gate", samples)      # Decision
    d.host, d.reason, d.lines()                            # "host-a", "" / "no_headroom", human rows

THE RULE (Ace 2026-10-12 17:08, via Apollo 17:10; supersedes the card body's "no ordinal preference
anywhere"): "load balancing AND priority are both important. Generally saturate the CI box first, but load
balance so we have our pick of which box to spawn on based on affinity, continuity of work, priority, or
wanting a faster core."

  1. HARD GATE = headroom: measured available minus the host's reservation minus the job's footprint, on
     memory and on cores. A host that fails it is never picked. Stale / absent / unmeasured sampler = closed.
  2. DEFAULT PREFERENCE among the eligible: the CI box FIRST, saturated up to its comfortable ceiling
     (`saturate_to` x physical cores of load; the big box is the cheap one), then the most headroom. The
     expensive / latency-sensitive boxes stay free by default, not by rank: nothing is "last pick".
  3. PER-JOB OVERRIDES that beat the default (Job): `affinity` (the work lives there: files, a running
     service, a GPU) and `continuity` (the previous run of this card ran there, its caches are warm) pin to
     that host when it is eligible; `priority` 0/1 claims the fastest eligible core class even if the CI box has
     room; `core_class` "fast" -> the highest single-core clock among eligible, "wide" -> the most threads.
  A host with resident services is gated by its RESERVATION for them and picked when headroom and the job's needs say so.
  Ace 18:1x (operative wording): "load balance but give priority to all the under-utilized workhorse resources on
  the ci box, unless something needs the faster cores or continuity/affinity of the other boxes in the fleet."
  The Mac Studio is NOT excluded: it is a host with `default_preference: low` (the coordination device) and a
  small operator-raisable ceiling; the headroom layer takes it only when no normal-preference host has
  headroom, while affinity / continuity / priority / core_class select it like any other host.

Per host the inputs are the sampler's MemAvailable, load (load1, and load5 when the caller has it: the
LARGER of the two counts, so a box clears only when its 5-minute queue has), PSI cpu/mem some10, %system,
PLUS the reservation table: memory and cores held back for the host's residents (voice and
ML services, the runner pool burst, a media stack). Headroom on each axis =
available - reserve - the job's declared footprint; the score is the BINDING axis as a fraction of the
host's capacity, so a 16-core and a 128-core box compare on the same scale. choose() applies the three
layers above with hysteresis (a previous pick is kept unless another host beats it by `margin`), refuses when
no host has headroom >= the footprint (the caller queues; it never spills), and treats an absent / stale /
unmeasured sample as CLOSED, never "ok". A host may be EXCLUDED (``eligible: false`` for the consumer, or a live fwa
hold on its lane; B5-P3 t_00664b58 retired the exclusions file). The ONLY ordinal in the table is `default_first`
(one host, the one to saturate); a table carrying a ladder / prio / order / rank / last key is refused.

Reservation at pick time (A3, t_08de4ba5 folded in here): twenty picks in one tick must see twenty different
headrooms, so a pick is followed by ``reserve(...)`` which records the footprint against the host for the job's
expected duration (``ttl_s``) in var/placement/headroom-reservations.json; ``live_reservations(now)`` is
subtracted from every host's available memory and cores by ``choose(..., reservations=...)``, and every pick
is appended to var/placement/admissions.jsonl (the per-host "what I admitted" ledger the 07:10 incident lacked).

The admissions ledger (allocation 2.3, t_08de4ba5): one JSON line per decision, ``{at, host, consumer, job_id,
footprint{ram_gb,threads,scratch_gb,gpu_mb}, band, decision, reason, ...}``. ``decision`` is ``admitted`` (a
reservation was written), ``deferred`` (admit() refused: no host fits; the caller queues), ``released`` (the
holder ended the lease) or ``expired`` (the TTL lapsed without renew/release: the reaper, like
task_runs.claim_expires). ``band`` is the chosen host's band at decision time WITH live reservations (ok = room
for one more, warm = room for this one only); each ``hosts.<h>`` row carries its own. A job waiting on the same
refusal writes one ``deferred`` line, then again only when the reason changes or every DEFERRED_REEMIT_S.
``admitted`` and ``deferred`` lines carry ``admission_mode`` (legacy | utilization: the mode that decided them;
None for a pin booked without a decision), so a readback reads the mode off the ledger (t_f73c65a8).

Footprint axes: ram_gb and threads gate every pick; scratch_gb gates when the sample measures
``scratch_free_gb`` (host-pressure.json does; a direct probe does not) and is otherwise only reserved; gpu_mb is
declared and reserved, never gated (no sampler publishes free GPU memory yet). A job overrides its class default
with ``Job(footprint={...})``; ``footprint_from_text()`` reads a card/body line ``footprint: ram_gb=8 threads=4``.

Notation (Ace 2026-10-12 08:21): every human-facing line prints the load as `N / Cc.Tt` (tasks over
physical cores and threads) and the headroom in GB.

Stdlib only; python3.9+.
"""
from __future__ import annotations

import bisect
import contextlib
import contextvars
import dataclasses
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Dict, Iterable, List, Mapping, Optional

if __package__:                      # hermes_cli.placement (the fork's vendored copy) / lib.placement
    from . import admission, work_estimate
else:                                # scripts/lib on sys.path (every hermes-home caller)
    import admission
    import work_estimate

SCHEMA = 1
TABLE_REL = Path("config") / "fleet-hosts.json"
CONSUMER_KIND = work_estimate.CONSUMER_KIND   # consumer -> work kind; re-exported for callers
RESERVATIONS_REL = Path("var") / "placement" / "headroom-reservations.json"
LEASES_REL = Path("var") / "placement" / "leases.json"     # who holds a named lock (allocd /lease); no capacity
ADMISSIONS_REL = Path("var") / "placement" / "admissions.jsonl"
# Utilization admission (t_dc960eab R2 / t_da6f84f7; Ace 2026-10-18 14:33 / 15:5x): the kill switch is config.yaml
# ``kanban.admission: utilization|legacy`` (read per call, mtime-cached); absent / unreadable / anything else = legacy,
# which is the pre-R2 path byte for byte. utilization = admission.admit() over the pushed sample + measured estimates.
CONFIG_REL = Path("config.yaml")
CLASS_USAGE_REL = work_estimate.CLASS_USAGE_REL
ADMISSION_MODES = ("legacy", "utilization")
CLASS_USAGE_WINDOW_S = work_estimate.CLASS_USAGE_WINDOW_S
# consumer -> the measured job class: owned by work_estimate (the ONE estimator, t_9e395789); re-exported for callers
CONSUMER_CLASS = work_estimate.CONSUMER_CLASS
RANK_KEYS = frozenset({"prio", "ladder", "order", "rank", "last", "last_pick", "preference", "preferred"})
DEFAULT_SATURATE_TO = 1.0   # the default-first host is "comfortable" while load <= saturate_to x physical cores
DEFAULT_STALE_AFTER_S = 60.0
# A reservation older than this is a RUNNING process, already inside the host's load1 (the 1-minute load average):
# its threads are not subtracted again on the cpu axis (t_bfb88c23: one host 16 - 4 reserve - 7.7 load - 5 reserved
# thr - 1 = -1.7 on a box with 8 idle cores). Memory keeps the full promise (MemAvailable lags allocation).
LOAD1_WINDOW_S = 60.0
DEFAULT_MARGIN = 0.10
DEFERRED_REEMIT_S = 900.0    # a job still deferred for the same reason is re-logged at most this often
FOOTPRINT_KEYS = ("ram_gb", "threads", "scratch_gb", "gpu_mb")
# A host whose sample trips any of these is CLOSED for the tick (the signals that predicted 10-12 07:20:
# %system 6 -> 33 with CPU 45 % idle; psi mem is the collapse itself).
# PSI cpu is no refusal in either admission mode (t_0b67f5cd / t_30bb4828, Ace 2026-12-08 23:59 "drop it"): the
# readings stay on the sample and the decision line, but no closed_when / require_axes entry for them is read, a
# table override or a caller's included.
DEFAULT_CLOSED_WHEN = {"psi_mem_some10": 10.0, "system_pct": 25.0}
PSI_CPU_AXES = ("psi_cpu_some10", "psi_cpu_some60")
# Axes a sample MUST carry to be eligible (an unmeasured safety axis is CLOSED, never "ok"). The sampler row
# (fleet-pressure.json) carries all of them; a direct probe that cannot read PSI passes a narrower set explicitly.
REQUIRED_AXES = ("mem_available_gb", "load1", "load5", "psi_mem_some10", "system_pct")
# ── scorer v2 (FWA R2c, t_f8a3b6c3; spec plans/2026-10-18_test-gate-onto-allocation-router-spec.md R2c) ──────────
# The kill switch is the table's top-level ``scorer: v1|v2`` (env PLACEMENT_SCORER beats it, for drills and the
# replay). v1 = the cpu axis as it was (physical cores - load - reserved threads, ``scorer_v1.cpu_saturable`` hosts
# penalised instead of refused). v2 = capacity cores x mt_yield, occupancy = runnable work, CLOSED on CPU stall (PSI),
# and speed enters the CHOICE (score = headroom_fraction x st_speed^alpha), never the gate. (PSI cpu no longer
# closes a host: t_30bb4828.)
SCORERS = ("v1", "v2")
DEFAULT_SCORER = "v1"
SPEED_REL = Path("var") / "placement" / "host-speed.json"     # written by R2b (host-speed-derive); read-only here
SEED_MT_YIELD_SMT2 = 1.3     # Ace 10-18 09:48: the CI box 166 = 128 x 1.3 until measured; SMT2 hosts only, else 1.0
# t_aeb2c1f8: the table's top-level ``ramp_by_sample_age`` (true|false, absent = false) prices a ramp-listed lease at
# its ramp for settle_s + the sample's age instead of settle_s of its own age (admission.Limits.ramp_by_sample_age).
RAMP_BY_SAMPLE_AGE_KEY = "ramp_by_sample_age"
# t_e25aa78b: the table's top-level ``ram_settle_s`` ({consumer: seconds}): a start of that consumer stops being charged
# its booked RAM once the host reading is this much newer than the start (admission.Limits.ram_settle). Absent = 90 s.
RAM_SETTLE_KEY = "ram_settle_s"
# Intermittent hosts (t_58366dea, a laptop; Apollo ruling 2026-11-06 09:15): ``hosts.<h>.power_policy: ac_only`` closes
# the host unless its CURRENT sample says it runs on AC and sleep is disabled. The sampler measures both (macOS IOKit
# power source + pmset SleepDisabled); unmeasured = closed, like every other safety axis.
POWER_POLICIES = ("ac_only",)
# Serving hosts (t_163921b8, DGX Sparks; Apollo ruling 2026-12-04 09:41): ``hosts.<h>.serving_policy:
# closed_while_serving`` closes the host for EVERY consumer while its CURRENT sample says a model is loaded (the
# sampler's ``serving``: a vLLM process is running). Unmeasured = closed. Admission only: a job already running on
# the host when serving starts is left alone, never drained.
SERVING_POLICIES = ("closed_while_serving",)
ALPHA_DEFAULT, ALPHA_FAST, ALPHA_WIDE = 0.5, 1.0, 0.0     # D2: P0/P1 or core_class fast = 1, wide = 0
# FWA E2E F5 (t_e3384bea): the P0/P1 / core_class fast leg under v2 with a measured st_speed. "speed" (default) takes
# the FASTEST eligible host (st_speed first, score as the tie-break), the docstring's rule; "score" is the kill switch
# back to the pre-F5 pick (max headroom_fraction x st_speed), which sent 49/199 fast picks to the slower host.
FAST_PICKS = ("speed", "score")
OCCUPANCY_TAU_S = 60.0       # the sampler's EWMA time constant for procs_running - 1
# ── the points score (t_b01ab307, Ace msgs 1573974283267350589 / 1573979972475949168) ─────────────────────────────
# Among the hosts the gate left open: used = cpu_busy + (lease threads + this job's threads) / host threads (CPU only,
# clamped 0..0.99); score = hosts.<h>.points + bonuses - 10 x used / (1 - used). Highest wins; tie -> more points ->
# host id (lexically first). The previous pick is kept unless another host beats it by keep_margin. The dials live
# in the table's top-level ``points_score`` block; a consumer not listed there as "points" keeps the old layers.
POINTS_TOGGLES = ("off", "points")
POINTS_CONTINUITY = ("bonus", "override")
POINTS_USED_MAX = 0.99
POINTS_COST_K = 10.0


@dataclasses.dataclass(frozen=True)
class PointsDials:
    """The ``points_score`` block: per-consumer toggle (off | points; absent = off), the two bonuses, the keep
    margin and the continuity mode (bonus = +bonus_continuity on the job's previous host; override = pin there when
    it is open, the old behaviour)."""
    consumers: Mapping[str, str] = dataclasses.field(default_factory=dict)
    bonus_continuity: float = 25.0
    bonus_fast_core: float = 60.0
    keep_margin: float = 5.0
    continuity: str = "bonus"

    def on(self, consumer: str) -> bool:
        return self.consumers.get(consumer) == "points"


class PlacementError(ValueError):
    """The host table is absent, unreadable, carries a rank, or fails validation."""


class LedgerError(PlacementError):
    """The reservation ledger exists but cannot be read or parsed: it is never overwritten (Prism P1 51e7cfc6)."""


def _allocation_home_env():
    """``ALLOCATION_HOME``, the fleet root override. The pre-rename ``PLACEMENT_HOME`` is no longer read (rename wave 3
    done, t_5931d620): a process that sets only the old name resolves as if neither were set."""
    return os.environ.get("ALLOCATION_HOME")


def fleet_root(root: Optional[Path] = None) -> Path:
    if __package__ == "fleet_admission":
        from .roots import resolve_root
        return resolve_root(root, source_file=__file__, package=__package__)
    if root is not None:
        return Path(root)
    env = _allocation_home_env()
    return Path(env) if env else _tree_root()


def _tree_root() -> Path:
    """The tree this file sits in; a release of the fleet home answers the home (t_5d7db1b6: during the 11-13 cut
    allocd's root became releases/<x>/, which holds no admission receipt, and it refused every request 503)."""
    here = Path(__file__).resolve().parents[2]
    try:
        from fleet_root import release_home
    except ImportError:   # a partial copy without the resolver is never a release
        return here
    return Path(release_home(here) or here)


def _num(v) -> bool:
    # an int too large for a float (10**400) is not a number here: float(v) would raise OverflowError later (F68 #3)
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


def _now(now) -> float:
    """The decision clock: ``time.time()`` when None, else a FINITE epoch. A NaN/inf ``now`` makes every
    ``until > now`` / ``now - at > stale`` compare false, so a release() would prune the WHOLE ledger and a stale
    sample or a live exclusion would read as absent (Prism 83b0c929b421): refused before any read or write."""
    now = time.time() if now is None else now
    if not _num(now):
        raise PlacementError(f"now must be a finite epoch number, not {now!r}")
    return float(now)


def _stale_after(v) -> Optional[float]:
    """``stale_after_s``: None (caller vouches) or a finite number >= 0; NaN would never close a stale sample."""
    if v is not None and (not _num(v) or v < 0):
        raise PlacementError(f"stale_after_s must be a finite number >= 0 or None, not {v!r}")
    return v


def _walk_rank_keys(node, path="") -> List[str]:
    hits = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and not k.startswith("_") and k.lower() in RANK_KEYS:
                hits.append(f"{path}.{k}" if path else k)
            hits.extend(_walk_rank_keys(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            hits.extend(_walk_rank_keys(v, f"{path}[{i}]"))
    return hits


# ── the table ────────────────────────────────────────────────────────────────────────────────────
@dataclasses.dataclass(frozen=True)
class Footprint:
    ram_gb: float
    threads: float
    scratch_gb: float = 0.0
    gpu_mb: float = 0.0

    def __post_init__(self):
        for k in FOOTPRINT_KEYS:
            v = getattr(self, k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise PlacementError(f"footprint.{k} must be a finite number >= 0, not {v!r}")

    @classmethod
    def of(cls, d: Mapping) -> "Footprint":
        return cls(*(float(d.get(k, 0.0)) for k in FOOTPRINT_KEYS))

    def plus(self, other: "Footprint") -> "Footprint":
        return Footprint(*(getattr(self, k) + getattr(other, k) for k in FOOTPRINT_KEYS))


EDIT_KEY = "video_edit"          # config/fleet-hosts.json: the top-level switch and the per-host share
EDIT_CLASS = "video-edit"        # the hold's consumer and job_class in the ledger
EDIT_TTL_S = 300.0               # a hold whose keeper went silent (host down, allocd unreachable) lapses after this
EDIT_MAX_S = 86400.0             # the longest time limit one hold may carry
_GPU_UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclasses.dataclass(frozen=True)
class EditShare:
    """What one host sets aside while video editing holds it (hosts.<id>.video_edit)."""
    gpu: str                     # the card's UUID (nvidia-smi -L)
    cpus: float                  # CPUs (threads), the unit admission.Estimate.cpus uses
    ram_gb: float


@dataclasses.dataclass(frozen=True)
class HostSpec:
    name: str
    cores: int
    threads: int
    mem_total_gb: float
    mem_reserve_gb: float
    cores_reserve: float
    ceilings: Mapping[str, int]
    aliases: tuple
    clock_mhz: float = 0.0           # max single-core clock (core_class "fast")
    default_preference: str = "normal"   # "low" = the headroom layer takes it only when no normal host has headroom
    yields_overrides: bool = False       # true = never wins by continuity / the fast pick while an unflagged host is eligible
    #                                      (old layers only: a consumer on the points score never reads it)
    points: float = 0.0                  # the points score's preference (hosts.<h>.points; absent = 0)
    fast_core: bool = False              # hosts.<h>.fast_core: core_class fast gets the bonus here, fast-only runs only here
    unmeasurable_axes: tuple = ()        # axes this host's OS cannot report (darwin: no PSI, no %system); never required
    cpu_saturable: bool = False          # v1 only: negative cpu headroom is a score penalty, not a refusal (t_bfb88c23)
    # scorer v2 (t_f8a3b6c3): the active scorer and the host's MEASURED speed (var/placement/host-speed.json, R2b),
    # or the seed when unmeasured (mt_yield 1.3 on SMT2, else 1.0; st_speed 1.0). ``speed_src`` / ``st_speed_src`` name which.
    scorer: str = DEFAULT_SCORER
    mt_yield: float = 1.0
    st_speed: float = 1.0
    speed_src: str = "seed"              # mt_yield: measured | seed
    st_speed_src: str = "seed"           # st_speed: measured | seed (Prism e0c016b8: tracked apart from mt_yield)
    # a guest on another host's box with no sampler of its own (t_59943ed5: the Studio's OrbStack Prism
    # member): admission reads THAT host's sample (sample_for), and v1 cpu_saturable is inherited from it
    pressure_from: Optional[str] = None
    machine: Optional[str] = None        # the other row this host runs on (machine_of); None = its own machine
    # a guest (``machine`` set) is DEFAULT-DENY (Prism ae77b59991cb, t_59943ed5 r7): eligible only for consumers its
    # row names with ``eligible: true``; every other consumer is closed for it: ``closed:guest-not-eligible`` when its
    # row says ``eligible: false`` (the owner's closure), ``closed:guest-not-enrolled`` when it has no such row
    enrolled: frozenset = frozenset()
    # {consumer: card id or ""} for every row that says ``eligible: false``; the id is the first one in _ceiling_reason
    not_eligible: Mapping[str, str] = dataclasses.field(default_factory=dict)
    # a pressure_from guest's OWN size in CPUs (its VM: the OrbStack one is 12 vCPU while it is judged on the
    # Studio's 24P/32T): a discovered hardware fact only. It is no longer a cap (t_31911eb0): the guest's measured use
    # is fleet use, bounded by hosts.<id>.fleet_cap inside admission.admit().
    vm_cpus: Optional[int] = None
    # t_58366dea: "ac_only" = closed unless the sample shows AC power and sleep disabled (power_refusal); None = no gate
    power_policy: Optional[str] = None
    # t_163921b8: "closed_while_serving" = closed while the sample says a model is loaded (serving_refusal); None = no gate
    serving_policy: Optional[str] = None
    # t_7566ba56: ((job_class, cpus), ...) from consumers.<c>.ramp_cpus: an unsettled lease of that class is charged its
    # measured first-90-s CPU (admission.Limits.ramp_cpus); () = full estimate. A malformed value is dropped, never fatal
    ramp_cpus: tuple = ()
    # t_aeb2c1f8: the table's top-level ramp_by_sample_age (admission.Limits.ramp_by_sample_age)
    ramp_by_sample_age: bool = False
    # t_31911eb0: ((axis, N | "P%"), ...) from hosts.<id>.fleet_cap, the host's ONE cap on fleet work
    # (admission.Limits.fleet_cap); () = no cap
    fleet_cap: tuple = ()
    # t_19259706: hosts.<id>.settle_s (admission.Limits.settle_s), the host sampler's cpu_busy window: a lease older
    # than it is in the sample. Absent / malformed = admission.DEFAULT_SETTLE_S (the rule before; deleting the key is
    # the kill switch)
    settle_s: float = admission.DEFAULT_SETTLE_S
    ram_settle: tuple = ()        # t_e25aa78b: the table's top-level ram_settle_s as ((base job class, seconds), ...)
    # t_6eb55df0: a managed-only row (_admitted_to_no_work) kept only because another row takes pressure from it: a
    # pressure source, never a placement target (policy_refusal ``closed:managed-only``, Prism 96cc3be46241)
    managed_only: bool = False
    # t_e8cdb5f4: hosts.<id>.video_edit while the top-level video_edit switch is on; None = no such reservation here
    video_edit: Optional["EditShare"] = None

    @property
    def cpu_capacity(self) -> float:
        """v2 cpu capacity in cores: physical cores x mt_yield - cores_reserve."""
        return self.cores * self.mt_yield - self.cores_reserve

    def ceiling_for(self, consumer: str) -> Optional[int]:
        s = self.ceilings.get(consumer)
        return None if s is None else int(s)


@dataclasses.dataclass(frozen=True)
class HostTable:
    hosts: Dict[str, HostSpec]
    footprints: Dict[str, Footprint]
    closed_when: Dict[str, float]
    path: Optional[Path]
    default_first: Optional[str] = None
    saturate_to: float = DEFAULT_SATURATE_TO
    # {consumer: {profile: Footprint}}: per-PROFILE classes (``footprints.<c>.profiles``, t_edc220cc); a profile not
    # listed keeps the consumer's own class
    profile_footprints: Mapping[str, Mapping[str, Footprint]] = dataclasses.field(default_factory=dict)
    scorer: str = DEFAULT_SCORER                 # the kill switch (v1|v2); active_scorer() applies PLACEMENT_SCORER
    fast_pick: str = "speed"                     # the F5 kill switch (speed|score), table key ``fast_pick``
    # {host id: (machine_of or None, aliases)} for EVERY row the table declares, the ones load_hosts() left out
    # included: resource-domain membership is the registry's, not candidate eligibility's, so a closed guest's live
    # leases and reservations still count on its source (Prism 7e9f3e2ed307 / c2f0087775e6 / 03f3bf40fe6b)
    declared: Mapping[str, tuple] = dataclasses.field(default_factory=dict)
    points: PointsDials = dataclasses.field(default_factory=PointsDials)   # the ``points_score`` block (t_b01ab307)

    def declared_id(self, name) -> Optional[str]:
        """Canonical id for ``name`` over the admitted hosts first, then every declared row (left-out ones too)."""
        hid = self.resolve(name)
        if hid is not None or not isinstance(name, str):
            return hid
        low = name.strip().lower()
        for d, (_src, aliases) in self.declared.items():
            if d.lower() == low or low in (a.lower() for a in aliases):
                return d
        return None

    def resolve(self, name: str) -> Optional[str]:
        """Canonical host id for ``name`` or one of its aliases (case-folded), else None."""
        if not isinstance(name, str):
            return None
        low = name.strip().lower()
        for hid, h in self.hosts.items():
            if hid.lower() == low or low in (a.lower() for a in h.aliases):
                return hid
        return None

    def footprint(self, consumer: str, override: Optional[Mapping] = None, profile: Optional[str] = None) -> Footprint:
        base = self.footprints.get(consumer)
        if base is None:
            raise PlacementError(f"no default footprint for consumer {consumer!r}")
        base = (self.profile_footprints.get(consumer) or {}).get(profile or "", base)
        if not override:
            return base
        bad = sorted(set(override) - set(FOOTPRINT_KEYS))
        vals = {k: override.get(k, getattr(base, k)) for k in FOOTPRINT_KEYS}
        if bad or not all(_num(v) for v in vals.values()):
            raise PlacementError(f"footprint override must be finite numbers for {list(FOOTPRINT_KEYS)}, not {override!r}")
        return Footprint(**{k: float(v) for k, v in vals.items()})


COORDINATION_HOST = "_fleet"   # where a /lease lock was a ledger row before LEASES_REL (D6-16): never a work admission
MAX_CEILING = 1000   # prism-portable R-2 (t_24b005e5), = prism_pool_members.SAFETY_STOP and the prism-router registry ceiling (#823): the router's upper bound; an eligible row without a ceiling


def _eligible_errors(hid, c, cv) -> List[str]:
    """``consumers.<c>`` = {eligible: bool, ceiling: 1..MAX_CEILING optional} XOR the legacy count key (prism-portable R-1;
    read until t_21a7ace3's deploy cycle ends, then refused);
    ``source`` lives only in the top-level ``consumers_<c>`` block, never in a host row (Q5(b))."""
    errs = []
    if "source" in cv:
        errs.append(f"hosts.{hid}.consumers.{c}.source: the source switch is top-level consumers_{c}.source only")
    if "eligible" in cv and LEGACY_COUNT_KEY in cv:
        errs.append(f"hosts.{hid}.consumers.{c}: eligible and {LEGACY_COUNT_KEY} are exclusive (one key per row)")
    if "eligible" in cv and not isinstance(cv["eligible"], bool):
        errs.append(f"hosts.{hid}.consumers.{c}.eligible must be true|false")
    if "ceiling" in cv:
        cl = cv["ceiling"]
        if "eligible" not in cv:
            errs.append(f"hosts.{hid}.consumers.{c}.ceiling needs eligible")
        if not isinstance(cl, int) or isinstance(cl, bool) or not 1 <= cl <= MAX_CEILING:
            errs.append(f"hosts.{hid}.consumers.{c}.ceiling must be an int 1..{MAX_CEILING}")
    if "allocd" in cv:
        # t_1b9b2980: the CI start door's per-host kill switch, read on the pool host by fleet-ops-scripts
        # ci-runner-pool.sh / ci-runner-start.py / ci-runner-allocator.py (host_arm). CI only; a typo must not arm.
        # t_d3a0df9d: the Prism per-review door reads the same switch from consumers.prism (prism-router#892,
        # fwa.prism_allocd_mode). Only these two consumers have a start door.
        if c not in ("ci", "prism"):
            errs.append(f"hosts.{hid}.consumers.{c}.allocd: only consumers.ci and consumers.prism carry the start-door "
                        f"switch")
        elif cv["allocd"] not in ("armed", "spawn-only"):
            errs.append(f"hosts.{hid}.consumers.{c}.allocd must be armed|spawn-only")
    return errs


def _closing_card(cv: Mapping) -> str:
    """The card id an ``eligible: false`` row names first in its ``_ceiling_reason``, or ""."""
    m = re.search(r"\bt_[0-9a-f]{8}\b", str(cv.get("_ceiling_reason") or ""))
    return m.group(0) if m else ""


LEGACY_COUNT_KEY = "slots"   # slots-vocab: allow dual reader for one deploy cycle (t_21a7ace3), then removed


def ceiling_of(cv: Mapping) -> Optional[int]:
    """The live-admission ceiling a consumer row means: ``eligible: false`` = 0 (excluded); ``eligible: true`` +
    ``ceiling`` = that ceiling; the legacy count key as written (dual reader); otherwise none (headroom alone)."""
    if LEGACY_COUNT_KEY in cv:
        return int(cv[LEGACY_COUNT_KEY])
    if cv.get("eligible") is False:
        return 0
    if cv.get("eligible") is True and "ceiling" in cv:
        return int(cv["ceiling"])
    return None


def _ramp_by_sample_age_errors(doc) -> List[str]:
    """The top-level ``ramp_by_sample_age`` switch (t_aeb2c1f8): absent, or exactly true|false."""
    v = doc.get(RAMP_BY_SAMPLE_AGE_KEY, False)
    return [] if isinstance(v, bool) else [f"{RAMP_BY_SAMPLE_AGE_KEY} must be true|false, not {v!r}"]


def _settle_s_ok(v) -> bool:
    """A positive finite number of seconds. An int too large for a float is malformed, never an OverflowError."""
    try:
        return _num(v) and v > 0
    except OverflowError:
        return False


def _settle_s_of(h) -> float:
    """hosts.<id>.settle_s at runtime: its value, or admission.DEFAULT_SETTLE_S when absent or malformed (t_30bb4828)."""
    v = h.get("settle_s")
    return float(v) if _settle_s_ok(v) else admission.DEFAULT_SETTLE_S


def _settle_s_errors(doc) -> List[str]:
    """hosts.<id>.settle_s (t_19259706): absent, or a positive number of seconds."""
    hosts = doc.get("hosts") if isinstance(doc.get("hosts"), dict) else {}
    return [f"hosts.{hid}.settle_s must be a positive number of seconds, not {h['settle_s']!r}"
            for hid, h in hosts.items() if isinstance(h, dict) and "settle_s" in h and not _settle_s_ok(h["settle_s"])]


def _ram_settle_errors(doc) -> List[str]:
    """The top-level ``ram_settle_s`` (t_e25aa78b): absent, or {known consumer: positive seconds}."""
    v = doc.get(RAM_SETTLE_KEY, {})
    if not isinstance(v, dict):
        return [f"{RAM_SETTLE_KEY} must be an object of consumer: seconds"]
    return [f"{RAM_SETTLE_KEY}.{c} must be a known consumer with a positive number of seconds, not {s!r}"
            for c, s in v.items() if c not in work_estimate.CONSUMER_CLASS or not _settle_s_ok(s)]


def _edit_errors(doc) -> Dict[str, str]:
    """The video-editing reservation's settings (t_e8cdb5f4): {"" (the top-level switch) | host id: what is wrong}."""
    out: Dict[str, str] = {}
    top = doc.get(EDIT_KEY, {"enabled": False})
    if not isinstance(top, dict) or not isinstance(top.get("enabled"), bool):
        out[""] = f"{EDIT_KEY} must be {{enabled: true|false}}"
    for hid, h in (doc.get("hosts") if isinstance(doc.get("hosts"), dict) else {}).items():
        if not isinstance(h, dict) or EDIT_KEY not in h:
            continue
        v = h[EDIT_KEY]
        if (not isinstance(v, dict) or {k for k in v if not k.startswith("_")} - {"gpu", "cpus", "ram_gb"}
                or not (isinstance(v.get("gpu"), str) and _GPU_UUID.fullmatch(v["gpu"]))
                or not all(_num(v.get(k)) and v[k] > 0 for k in ("cpus", "ram_gb"))):
            out[hid] = f"hosts.{hid}.{EDIT_KEY} must be {{gpu: \"GPU-<uuid>\" (nvidia-smi -L), cpus > 0, ram_gb > 0}}"
    return out


def _edit_share(doc, hid: str) -> Optional["EditShare"]:
    """hosts.<hid>.video_edit, or None while the switch is off or a setting is malformed."""
    v = doc["hosts"][hid].get(EDIT_KEY)
    bad = _edit_errors(doc)
    if v is None or "" in bad or hid in bad or (doc.get(EDIT_KEY) or {}).get("enabled") is not True:
        return None
    return EditShare(v["gpu"], float(v["cpus"]), float(v["ram_gb"]))


def machine_of(hid: str, row: Mapping) -> Optional[str]:
    """The row id of the machine that host ``hid`` runs on, or None when it is its own machine. ``box`` says it;
    ``pressure_from`` is read only for a row without ``box``. The ONE rule (placement-collector.py uses it too)."""
    src = row.get("box") or row.get("pressure_from")
    return src if src != hid else None


def _machine_errors(hid: str, h: Mapping, hosts: Mapping) -> List[str]:
    """A row names one machine, and that row is a machine itself (sample_for and domain_of look one level up)."""
    src, box = h.get("pressure_from"), h.get("box")
    if "pressure_from" in h and (not isinstance(src, str) or src == hid or src not in hosts
                                 or not isinstance(hosts[src], dict) or "pressure_from" in hosts[src]):
        return [f"hosts.{hid}.pressure_from must name another host in hosts that has its own sample"]
    if "box" in h and (not isinstance(box, str) or not box):
        return [f"hosts.{hid}.box must be a host id"]
    if src and box and box != hosts[src].get("box", src):              # as scripts/lints/fleet-roles-lint.py
        return [f"hosts.{hid}: box {box}, but its pressure_from host {src} is on box {hosts[src].get('box', src)}"]
    machine = machine_of(hid, h)
    if machine and machine not in hosts:
        return [f"hosts.{hid}: its machine {machine} is not a row of hosts"]
    if isinstance(hosts.get(machine), dict) and machine_of(machine, hosts[machine]):
        return [f"hosts.{hid}: its machine {machine} is itself a guest"]
    return []


def validate(doc) -> List[str]:
    if not isinstance(doc, dict):
        return ["top level must be an object"]
    errs = list(_edit_errors(doc).values())
    if doc.get("schema") != SCHEMA or isinstance(doc.get("schema"), bool):
        errs.append(f"schema must be {SCHEMA}, not {doc.get('schema')!r}")
    for hit in _walk_rank_keys(doc):
        errs.append(f"{hit}: a rank key; hosts are balanced by headroom, never ordered (t_499e107f)")
    fps = doc.get("footprints")
    if not isinstance(fps, dict) or not fps:
        errs.append("footprints must be a non-empty object")
    else:
        for c, fp in fps.items():
            if c.startswith("_"):
                continue
            if not isinstance(fp, dict) or not _num(fp.get("ram_gb")) or not _num(fp.get("threads")) \
                    or fp["ram_gb"] < 0 or fp["threads"] < 0:
                errs.append(f"footprints.{c} needs ram_gb >= 0 and threads >= 0")
            elif any(k in fp and (not _num(fp[k]) or fp[k] < 0) for k in ("scratch_gb", "gpu_mb")):
                errs.append(f"footprints.{c}: scratch_gb / gpu_mb must be numbers >= 0 when present")
            elif "profiles" in fp:
                profs = fp["profiles"]
                if not isinstance(profs, dict):
                    errs.append(f"footprints.{c}.profiles must map profile -> footprint")
                    continue
                for pn, pf in profs.items():
                    if pn.startswith("_"):
                        continue
                    if not isinstance(pf, dict) or not all(_num(pf.get(k)) and pf[k] >= 0 for k in FOOTPRINT_KEYS):
                        errs.append(f"footprints.{c}.profiles.{pn} needs all of {list(FOOTPRINT_KEYS)} as numbers >= 0")
    hosts = doc.get("hosts")
    if not isinstance(hosts, dict) or not hosts:
        errs.append("hosts must be a non-empty object")
        hosts = {}
    for hid, h in hosts.items():
        if not isinstance(h, dict):
            errs.append(f"hosts.{hid} must be an object")
            continue
        for k in ("cores", "threads"):
            # FWA R2a: cores/threads are DISCOVERED (var/placement/host-inventory.json); a table value is optional
            if k in h and (not isinstance(h.get(k), int) or isinstance(h.get(k), bool) or h[k] < 1):
                errs.append(f"hosts.{hid}.{k} must be an int >= 1")
        if h.get("count_cores", "physical") not in ("physical", "performance"):
            errs.append(f"hosts.{hid}.count_cores must be physical|performance")
        if isinstance(h.get("cores"), int) and isinstance(h.get("threads"), int) and h["threads"] < h["cores"]:
            errs.append(f"hosts.{hid}: threads {h['threads']} < cores {h['cores']}")
        for k in ("mem_total_gb", "mem_reserve_gb", "cores_reserve"):
            if not _num(h.get(k)) or h[k] < 0:
                errs.append(f"hosts.{hid}.{k} must be a number >= 0")
        if _num(h.get("mem_total_gb")) and _num(h.get("mem_reserve_gb")) and h["mem_reserve_gb"] >= h["mem_total_gb"]:
            errs.append(f"hosts.{hid}: mem_reserve_gb {h['mem_reserve_gb']} >= mem_total_gb {h['mem_total_gb']}")
        if _num(h.get("cores_reserve")) and isinstance(h.get("cores"), int) and h["cores_reserve"] >= h["cores"]:
            errs.append(f"hosts.{hid}: cores_reserve {h['cores_reserve']} >= cores {h['cores']}")
        cons = h.get("consumers")
        if not isinstance(cons, dict):
            errs.append(f"hosts.{hid}.consumers must be an object")
        else:
            for c, cv in cons.items():
                # the legacy count key is OPTIONAL and only ever a CEILING (Ace 2026-10-18 13:13, t_dc960eab): absent =
                # admission by measured headroom alone; 0 = excluded; N > 0 = never more than N live, still gated
                lk = LEGACY_COUNT_KEY
                if not isinstance(cv, dict) or (lk in cv and (not isinstance(cv[lk], int)
                                                              or isinstance(cv[lk], bool) or cv[lk] < 0)):
                    errs.append(f"hosts.{hid}.consumers.{c}.{lk} must be an int >= 0 when present (absent = no ceiling)")
                    continue
                errs.extend(_eligible_errors(hid, c, cv))
        al = h.get("aliases", [])
        if not isinstance(al, list) or not all(isinstance(a, str) and a for a in al):
            errs.append(f"hosts.{hid}.aliases must be a list of names")
    # every id and alias names exactly ONE host, case-folded: resolve() returns the first match, so a collision
    # would land samples and reservations on the wrong host (hermes-agent#1941 Prism 7ab54f13)
    owner: Dict[str, str] = {}
    for hid, h in hosts.items():
        al = h.get("aliases", []) if isinstance(h, dict) and isinstance(h.get("aliases", []), list) else []
        for name in {str(hid).strip().lower()} | {a.strip().lower() for a in al if isinstance(a, str) and a}:
            if name in owner and owner[name] != hid:
                errs.append(f"hosts.{hid}: name {name!r} also names hosts.{owner[name]} (ids and aliases must be unique)")
            owner.setdefault(name, hid)
    df = doc.get("default_first")
    cp = doc.get("consumers_prism")
    if cp is not None and (not isinstance(cp, dict) or cp.get("source") not in ("fwa", "legacy")
                           or set(k for k in cp if not k.startswith("_")) != {"source"}):
        errs.append("consumers_prism must be {source: fwa|legacy} (prism-portable D-5)")
    if df is not None and (not isinstance(df, str) or df not in hosts):
        errs.append(f"default_first {df!r} must name one host in hosts")
    st = doc.get("saturate_to", DEFAULT_SATURATE_TO)
    if not _num(st) or st <= 0:
        errs.append("saturate_to must be a number > 0 (fraction of physical cores)")
    for hid, h in hosts.items():
        if isinstance(h, dict) and "clock_mhz" in h and (not _num(h["clock_mhz"]) or h["clock_mhz"] <= 0):
            errs.append(f"hosts.{hid}.clock_mhz must be a number > 0")
        # a list of strings, nothing more (t_ad5a855d): no name check. A reader never asks for an axis it does not
        # know, and a mistyped name leaves the real axis required, so only that host reads unmeasured and closes.
        if isinstance(h, dict) and not (isinstance(h.get("unmeasurable_axes", []), list)
                                        and all(isinstance(a, str) for a in h.get("unmeasurable_axes", []))):
            errs.append(f"hosts.{hid}.unmeasurable_axes must be a list of strings")
        if isinstance(h, dict):
            errs.extend(_machine_errors(hid, h, hosts))
        if isinstance(h, dict) and "power_policy" in h and h["power_policy"] not in POWER_POLICIES:
            errs.append(f"hosts.{hid}.power_policy must be one of {list(POWER_POLICIES)} when present")
        if isinstance(h, dict) and "serving_policy" in h and h["serving_policy"] not in SERVING_POLICIES:
            errs.append(f"hosts.{hid}.serving_policy must be one of {list(SERVING_POLICIES)} when present")
        # t_a2c7feca: closed_while_serving reaches a CI runner only through the allocd door; spawn-only skips the door
        cons = h.get("consumers") if isinstance(h, dict) else None
        cci = cons.get("ci") if isinstance(cons, dict) else None
        if isinstance(cci, dict) and cci.get("allocd") == "spawn-only" and \
                h.get("serving_policy") == "closed_while_serving":
            errs.append(f"hosts.{hid}.consumers.ci.allocd spawn-only skips the start door, so serving_policy "
                        f"closed_while_serving would not hold CI runners: leave it unset or armed")
        if isinstance(h, dict) and h.get("default_preference", "normal") not in ("normal", "low"):
            errs.append(f"hosts.{hid}.default_preference must be normal|low (never an ordinal)")
        if isinstance(h, dict) and "yields_overrides" in h and not isinstance(h["yields_overrides"], bool):
            errs.append(f"hosts.{hid}.yields_overrides must be true|false")
        if isinstance(h, dict) and "points" in h and not _num(h["points"]):
            errs.append(f"hosts.{hid}.points must be a finite number")
        if isinstance(h, dict) and "fast_core" in h and not isinstance(h["fast_core"], bool):
            errs.append(f"hosts.{hid}.fast_core must be true|false")
        if isinstance(h, dict) and "fleet_cap" in h:     # the ONE per-host fleet-work cap (t_31911eb0)
            errs.extend(f"hosts.{hid}.{e}" for e in admission.fleet_cap_errors(h["fleet_cap"]))
        if isinstance(h, dict) and "cpu_saturable" in h:
            # LEGACY (pre-R2c tables): still read for v1 so a tree that has the new code but not yet the new table
            # keeps today's decisions; the shipped table carries scorer_v1.cpu_saturable instead
            if not isinstance(h["cpu_saturable"], bool):
                errs.append(f"hosts.{hid}.cpu_saturable must be true|false")
            elif h["cpu_saturable"] and _num(h.get("cores_reserve")) and h["cores_reserve"] > 0:
                errs.append(f"hosts.{hid}: cpu_saturable with cores_reserve {h['cores_reserve']} > 0 (a saturable cpu axis keeps no cores back)")
    errs.extend(_ramp_by_sample_age_errors(doc))
    errs.extend(_settle_s_errors(doc))
    errs.extend(_ram_settle_errors(doc))
    sc = doc.get("scorer", DEFAULT_SCORER)
    if sc not in SCORERS:
        errs.append(f"scorer must be one of {list(SCORERS)}, not {sc!r}")
    errs.extend(_points_errors(doc.get("points_score")))
    fp_mode = doc.get("fast_pick", "speed")
    if fp_mode not in FAST_PICKS:
        errs.append(f"fast_pick must be one of {list(FAST_PICKS)}, not {fp_mode!r}")
    v1 = doc.get("scorer_v1", {})
    if not isinstance(v1, dict):
        errs.append("scorer_v1 must be an object")
    else:
        sat = v1.get("cpu_saturable", [])
        if not isinstance(sat, list) or not all(isinstance(x, str) for x in sat):
            errs.append("scorer_v1.cpu_saturable must be a list of host ids")
        else:
            for x in sat:
                h = hosts.get(x)
                if not isinstance(h, dict):
                    errs.append(f"scorer_v1.cpu_saturable names {x!r}, not a host in hosts")
                elif _num(h.get("cores_reserve")) and h["cores_reserve"] > 0:
                    errs.append(f"hosts.{x}: cpu_saturable with cores_reserve {h['cores_reserve']} > 0 (a saturable cpu axis keeps no cores back)")
    cw = doc.get("closed_when", {})
    if not isinstance(cw, dict) or any(not _num(v) or v < 0 for k, v in cw.items() if not k.startswith("_")):
        errs.append("closed_when must map axis -> number >= 0")
    elif isinstance(cw, dict):
        # an axis the Sample never carries would be a threshold nothing enforces (Prism 8479b28f): refuse it
        # a psi_cpu key still validates (a rolling table keeps loading) and is never read (PSI_CPU_AXES)
        bad = [k for k in cw if not k.startswith("_") and k not in REQUIRED_AXES and k not in PSI_CPU_AXES]
        if bad:
            errs.append(f"closed_when names unsupported axis(es) {bad}; supported: {list(REQUIRED_AXES)}")
    return errs


def _points_errors(ps) -> List[str]:
    """The top-level ``points_score`` block (t_b01ab307); absent = every consumer off."""
    if ps is None:
        return []
    if not isinstance(ps, dict):
        return ["points_score must be an object"]
    errs = []
    cons = ps.get("consumers", {})
    if not isinstance(cons, dict) or any(not k.startswith("_") and v not in POINTS_TOGGLES for k, v in cons.items()):
        errs.append(f"points_score.consumers must map consumer -> one of {list(POINTS_TOGGLES)}")
    bonus = ps.get("bonus", {})
    if not isinstance(bonus, dict) or any(k in bonus and not _num(bonus[k]) for k in ("continuity", "fast_core")):
        errs.append("points_score.bonus must be {continuity: number, fast_core: number}")
    if "keep_margin" in ps and (not _num(ps["keep_margin"]) or ps["keep_margin"] < 0):
        errs.append("points_score.keep_margin must be a number >= 0")
    if ps.get("continuity", "bonus") not in POINTS_CONTINUITY:
        errs.append(f"points_score.continuity must be one of {list(POINTS_CONTINUITY)}")
    return errs


def _points_dials(ps) -> PointsDials:
    if not isinstance(ps, dict):
        return PointsDials()
    bonus = ps.get("bonus") or {}
    d = PointsDials()
    return PointsDials(consumers={k: v for k, v in (ps.get("consumers") or {}).items() if not k.startswith("_")},
                       bonus_continuity=float(bonus.get("continuity", d.bonus_continuity)),
                       bonus_fast_core=float(bonus.get("fast_core", d.bonus_fast_core)),
                       keep_margin=float(ps.get("keep_margin", d.keep_margin)),
                       continuity=str(ps.get("continuity", d.continuity)))


INVENTORY_REL = Path("var") / "placement" / "host-inventory.json"
# FWA R2a (t_e3f34b3e): HostSpec field -> discovered field. Discovered wins; the table is the fallback.
INVENTORY_FACTS = (("cores", "physical_cores"), ("threads", "threads"), ("clock_mhz", "max_mhz"))
_PRINTED_ONCE: set = set()


def _print_once(key, line: str) -> None:
    # PLACEMENT_QUIET_CLOSED=1: a caller that only READS the table (fleet-pause status/pause) does not repeat the
    # table's data-quality notices on every call; the placement verbs still print them (t_7dfac0ca D-2).
    if os.environ.get("PLACEMENT_QUIET_CLOSED") == "1":
        return
    if key not in _PRINTED_ONCE:
        _PRINTED_ONCE.add(key)
        print(line, file=sys.stderr)


def inventory_path(table_path) -> Optional[Path]:
    """The discovered inventory beside the table: <root>/var/placement/host-inventory.json for <root>/config/<table>.
    PLACEMENT_INVENTORY overrides it (an empty value = no inventory)."""
    env = os.environ.get("PLACEMENT_INVENTORY")
    if env is not None:
        return Path(env) if env else None
    p = Path(table_path)
    return p.parent.parent / INVENTORY_REL if p.parent.name == "config" else None


def read_inventory(path) -> Dict[str, dict]:
    """{host: discovered facts} from host-inventory.json (placement-collector), {} when missing or unreadable."""
    if path is None:
        return {}
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hosts = doc.get("hosts") if isinstance(doc, dict) else None
    return {h: r for h, r in hosts.items() if isinstance(r, dict)} if isinstance(hosts, dict) else {}


def _discovered(field: str, row: Mapping, h: Mapping):
    """One discovered value, or None. `count_cores: performance` (the Studio: macOS queues background QoS work on
    the E cores) makes `cores` the P-core count."""
    src = "p_cores" if field == "cores" and h.get("count_cores") == "performance" else dict(INVENTORY_FACTS)[field]
    v = row.get(src)
    if field == "clock_mhz":
        return float(v) if _num(v) and v > 0 else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else None


def host_facts(hid: str, h: Mapping, inv: Mapping) -> Dict[str, float]:
    """cores / threads / clock_mhz for one host: DISCOVERED first, the hand-typed table second (FWA R2a, Ace
    10-18 09:48). A discovered/table disagreement prints ONCE per process to stderr."""
    rows = [inv[n] for n in [hid, *(h.get("aliases") or [])] if isinstance(inv.get(n), dict)]
    # the NEWEST measured row wins (Prism P1 234ba6246f42): merged_inventory() keeps a stale canonical-id row
    # beside a fresh alias row after a collector rename; canonical first on a tie or with no `at`
    row = max(rows, key=lambda r: r["at"] if _num(r.get("at")) else float("-inf"), default=None)
    out = {}
    for field, _src in INVENTORY_FACTS:
        disc, typed = (_discovered(field, row, h) if row else None), h.get(field)
        if disc is not None and _num(typed) and float(disc) != float(typed):
            _print_once((hid, field, disc, typed), f"placement: {hid}.{field} discovered {disc:g} != table "
                                                   f"{typed:g}; discovered wins (var/placement/host-inventory.json)")
        val = disc if disc is not None else typed
        if val is not None:
            out[field] = val
    return out


def read_host_speed(path=None, *, root: Optional[Path] = None) -> Dict[str, dict]:
    """{host: {"st_speed": x, "mt_yield": y}} from var/placement/host-speed.json (R2b, t_ea50af1c), values > 0 only.

    Accepted shapes (the R2b contract is the first): ``{"hosts": {h: {"st_speed": 1.0, "mt_yield": 1.3, ...}}}``,
    or the same rows at top level; a value may also be ``{"value": x, ...}``. MISSING file = {} (every host on the
    seed); an unreadable / malformed file is ALSO {} plus one stderr line: speed only orders eligible hosts and the
    capacity seed is the ruled default, so a bad speed file must not close the fleet."""
    p = Path(path) if path is not None else fleet_root(root=root) / SPEED_REL
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"placement: {p}: unreadable ({type(exc).__name__}); every host on the speed seed\n")
        return {}
    rows = doc.get("hosts", doc) if isinstance(doc, dict) else None
    if not isinstance(rows, dict):
        return {}
    out: Dict[str, dict] = {}
    for hid, row in rows.items():
        if not isinstance(row, dict) or str(hid).startswith("_"):
            continue
        vals = {}
        for k in ("st_speed", "mt_yield"):
            v = row.get(k)
            v = v.get("value") if isinstance(v, dict) else v
            if _num(v) and v > 0:
                vals[k] = float(v)
        if vals:
            out[str(hid)] = vals
    return out


def active_scorer(doc_scorer=None) -> str:
    """PLACEMENT_SCORER (v1|v2) beats the table's ``scorer``; an unknown env value is refused, never guessed."""
    env = os.environ.get("PLACEMENT_SCORER", "").strip()
    if env:
        if env not in SCORERS:
            raise PlacementError(f"PLACEMENT_SCORER must be one of {list(SCORERS)}, not {env!r}")
        return env
    return doc_scorer or DEFAULT_SCORER


def _admitted_to_no_work(h: Mapping) -> bool:
    """A row registered for management only: lifecycle state ``prepared``, no lanes, no consumer eligible (the
    one such row: t_4122a76d). It takes no placement, so its missing cores/threads are not a table defect.
    Lanes alone are not the test: the operator host, its guest and the NAS carry lanes [] and are active candidates."""
    lc = h.get("lifecycle")
    if not isinstance(lc, dict) or lc.get("state") != "prepared" or lc.get("lanes"):
        return False
    return not any(isinstance(v, dict) and v.get("eligible") is True for v in (h.get("consumers") or {}).values())


def load_errors(doc) -> List[str]:
    """The validate() errors that make load_hosts() refuse the table: all of them but a malformed hosts.<id>.settle_s,
    which reads as admission.DEFAULT_SETTLE_S on that host (HostSpec.settle_s) and is printed once; validate() stays
    strict for the lint (t_30bb4828, F63). The table readers (scripts/lib/table_readers.py) ask this, not validate().
    By construction: it validates a copy of the document without each malformed settle_s, so a nested value that also
    trips another rule (a rank key inside it) never refuses the table (F68 #1)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("hosts"), dict):
        return validate(doc)
    # a malformed video_edit setting reads as off, never as a refused table (t_e8cdb5f4)
    for e in _edit_errors(doc).values():
        _print_once((EDIT_KEY, e), f"placement: {e}; read as off")
    doc = {**{k: v for k, v in doc.items() if k != EDIT_KEY},
           "hosts": {hid: {k: v for k, v in h.items() if k != EDIT_KEY} if isinstance(h, dict) else h
                     for hid, h in doc["hosts"].items()}}
    settle = _settle_s_errors(doc)
    for e in settle:
        _print_once(("settle_s", e), f"placement: {e}; read as {admission.DEFAULT_SETTLE_S:g} s")
    bad = {hid for hid, h in doc["hosts"].items()
           if isinstance(h, dict) and "settle_s" in h and not _settle_s_ok(h["settle_s"])}
    hosts = {hid: ({k: v for k, v in h.items() if k != "settle_s"} if hid in bad else h)
             for hid, h in doc["hosts"].items()}
    return validate({**doc, "hosts": hosts})


def load_hosts(path=None, inventory=None, *, speed_path=None, scorer: Optional[str] = None, root: Optional[Path] = None) -> HostTable:
    """The host table. Each host's cores / threads / clock come from ``inventory`` ({host: discovered row}; default
    read_inventory(inventory_path(table))) first, the table second (FWA R2a). A host with neither, or whose discovered
    facts contradict its policy (threads < cores, cores_reserve >= cores), is LEFT OUT (closed: never picked), printed
    once; it never fails the whole table. ``scorer`` (v1|v2) beats PLACEMENT_SCORER and the table's key (the replay
    compares both)."""
    p = Path(path) if path is not None else fleet_root(root=root) / TABLE_REL
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PlacementError(f"{p}: missing") from exc
    except (OSError, ValueError) as exc:
        raise PlacementError(f"{p}: unreadable: {type(exc).__name__}: {exc}") from exc
    errs = load_errors(doc)
    if errs:
        raise PlacementError(f"{p}: {len(errs)} error(s): " + "; ".join(errs))
    if scorer is not None and scorer not in SCORERS:
        raise PlacementError(f"scorer must be one of {list(SCORERS)}, not {scorer!r}")
    scorer = scorer or active_scorer(doc.get("scorer"))
    saturable = set((doc.get("scorer_v1") or {}).get("cpu_saturable", [])) \
        | {hid for hid, h in doc["hosts"].items() if h.get("cpu_saturable") is True}
    machines = {hid: machine_of(hid, h) for hid, h in doc["hosts"].items()}
    # a guest is judged on its machine's sample, so it inherits that host's v1 cpu_saturable (t_59943ed5)
    saturable |= {hid for hid, m in machines.items() if m in saturable}
    # the speed file sits next to the table's state root (var/placement/), so a test table in tmp_path never reads
    # the live fleet's measurements
    speed = read_host_speed(speed_path if speed_path is not None else p.parent.parent / SPEED_REL, root=root) \
        if scorer == "v2" else {}
    inv = read_inventory(inventory_path(p)) if inventory is None else inventory
    ram_settle = tuple(sorted((work_estimate.CONSUMER_CLASS[c], float(s)) for c, s in (doc.get(RAM_SETTLE_KEY) or {}).items()))
    hosts = {}
    # a managed-only row that is another row's machine stays: the guest check below would close the guest with
    # it (Prism be84387fc8d6, t_6eb55df0). It is kept as a pressure source only: policy_refusal closes it to every
    # consumer (managed_only).
    parents = set(machines.values())
    for hid, h in doc["hosts"].items():
        # the row that resolves as `local` stays too (t_388244df, Prism cae904cd9c93): the dispatcher's load gate
        # reads its kanban ceiling through that alias, so dropping it turns `eligible: false` into no ceiling at all
        local = "local" in {hid.lower(), *(str(a).lower() for a in h.get("aliases") or [])}
        if _admitted_to_no_work(h) and hid not in parents and not local:
            continue        # a managed-only host is no candidate: left out silently (t_3f0eaa24)
        f = host_facts(hid, h, inv)
        machine = machines[hid]
        vm_cpus = None
        if machine in doc["hosts"]:
            # the guest's own size: its own facts (a typed or discovered row of its own) when it has them, else the
            # VM size the collector discovered for it (vm_cpus, OrbStack machine config); never its host's
            own = [inv[n] for n in [hid, *(h.get("aliases") or [])] if isinstance(inv.get(n), dict)]
            vm = next((r["vm_cpus"] for r in own if isinstance(r.get("vm_cpus"), int)
                       and not isinstance(r.get("vm_cpus"), bool) and r["vm_cpus"] >= 1), None)
            # a measured vm_cpus bounds any thread fact the row carries (one inherited from the old hardware mirror
            # reads the host's 32): the VM's own measurement is authoritative (Prism c6575b98633e)
            own_thr = int(f["threads"]) if "cores" in f and "threads" in f else None
            vm_cpus = min(own_thr, vm) if own_thr is not None and vm is not None else (vm if vm is not None else own_thr)
        if machine in doc["hosts"]:
            # EVERY guest is sized from its host's DISCOVERED facts, resolved with the host's own row
            # (count_cores): it is judged on that host's sample, so its capacity is that host's too, like
            # sample_for() and the cpu_saturable inheritance. Its own facts only set vm_cpus above: a 16-vCPU VM on
            # an 8-thread box is never scored as 16 threads of capacity (Prism 8060dffe2210, t_b9ed3796).
            # Never a typed table fact (R2a); with no discovered host row the guest is left out like any host.
            own_f, f = f, host_facts(machine, doc["hosts"][machine], inv)
        else:
            own_f = f
        why = None
        if "cores" not in f or "threads" not in f:
            why = "cores/threads neither discovered (var/placement/host-inventory.json) nor in the table"
        elif f["threads"] < f["cores"]:
            why = f"threads {f['threads']} < cores {f['cores']}"
        elif "cores" in own_f and "threads" in own_f and own_f["threads"] < own_f["cores"]:
            # a guest's own row that contradicts itself is still bad data: closed (Prism c2f0087775e6)
            why = f"threads {own_f['threads']} < cores {own_f['cores']}"
        elif float(h["cores_reserve"]) >= f["cores"]:
            why = f"cores_reserve {h['cores_reserve']:g} >= cores {f['cores']}"
        if why and local and _admitted_to_no_work(h):
            # the managed-only local row keeps its zero kanban ceiling without hardware facts (Prism 260677bcef61):
            # 0c.0t = unknown, never measured; policy_refusal closes it to every consumer before any CPU arithmetic
            f = {"cores": 0, "threads": 0}
        elif why:
            _print_once((hid, why), f"placement: host {hid} left out of the table (closed): {why}")
            continue
        cores, threads = int(f["cores"]), int(f["threads"])
        meas = speed.get(hid) or {}
        hosts[hid] = HostSpec(
            name=hid, cores=cores, threads=threads, mem_total_gb=float(h["mem_total_gb"]),
            mem_reserve_gb=float(h["mem_reserve_gb"]), cores_reserve=float(h["cores_reserve"]),
            ceilings={c: ceiling_of(v) for c, v in h["consumers"].items() if ceiling_of(v) is not None},
            aliases=tuple(h.get("aliases", [])), clock_mhz=float(f.get("clock_mhz", 0.0)),
            default_preference=str(h.get("default_preference", "normal")),
            yields_overrides=h.get("yields_overrides") is True,
            points=float(h["points"]) if _num(h.get("points")) else 0.0, fast_core=h.get("fast_core") is True,
            unmeasurable_axes=tuple(h.get("unmeasurable_axes", [])),
            cpu_saturable=hid in saturable, scorer=scorer,
            mt_yield=meas.get("mt_yield", SEED_MT_YIELD_SMT2 if threads == 2 * cores else 1.0),
            st_speed=meas.get("st_speed", 1.0),
            speed_src="measured" if "mt_yield" in meas else "seed",
            st_speed_src="measured" if "st_speed" in meas else "seed",
            pressure_from=h.get("pressure_from"), machine=machine, vm_cpus=vm_cpus, power_policy=h.get("power_policy"),
            serving_policy=h.get("serving_policy"),
            enrolled=frozenset(c for c, v in h["consumers"].items()
                               if isinstance(v, dict) and v.get("eligible") is True),
            not_eligible={c: _closing_card(v) for c, v in h["consumers"].items()
                          if isinstance(v, dict) and v.get("eligible") is False},
            ramp_cpus=tuple((job_class_for(c), float(v["ramp_cpus"])) for c, v in h["consumers"].items()
                            if isinstance(v, dict) and _num(v.get("ramp_cpus")) and v["ramp_cpus"] >= 0),
            fleet_cap=tuple(sorted((h.get("fleet_cap") or {}).items())), managed_only=_admitted_to_no_work(h),
            settle_s=_settle_s_of(h), ram_settle=ram_settle,
            ramp_by_sample_age=doc.get(RAMP_BY_SAMPLE_AGE_KEY) is True, video_edit=_edit_share(doc, hid))
    for hid, s in list(hosts.items()):
        # a guest runs on its machine's power: the machine's power_policy binds it too, so another venue on the same
        # machine never bypasses the AC-only gate (Prism ed3ec771df33)
        src = doc["hosts"].get(s.machine) if s.machine else None
        if isinstance(src, dict):
            # A guest shares its parent's unsupported-axis contract, even when its own newer
            # Linux sample wins. This declares platform limits; it neither fabricates PSI nor changes freshness.
            hosts[hid] = dataclasses.replace(
                s, power_policy=s.power_policy if s.power_policy is not None else src.get("power_policy"),
                # the same for a serving source (t_163921b8): its guest shares the memory the model holds
                serving_policy=s.serving_policy if s.serving_policy is not None else src.get("serving_policy"),
                unmeasurable_axes=tuple(dict.fromkeys((*s.unmeasurable_axes, *src.get("unmeasurable_axes", [])))))
    for hid in [g for g, s in hosts.items() if s.machine and s.machine not in hosts]:
        # the guest is judged on its host's sample and in its host's resource domain: with that host closed it would
        # be its own root, blind to every lease and reservation on the box (Prism 54f435021b7d). Closed with it.
        _print_once((hid, "machine"), f"placement: host {hid} left out of the table (closed): its machine "
                                      f"{hosts[hid].machine} is left out")
        del hosts[hid]
    fps = {c: Footprint.of(fp) for c, fp in doc["footprints"].items() if not c.startswith("_")}
    pfps = {c: {pn: Footprint.of(pf) for pn, pf in fp["profiles"].items() if not pn.startswith("_")}
            for c, fp in doc["footprints"].items() if not c.startswith("_") and isinstance(fp.get("profiles"), dict)}
    cw = dict(DEFAULT_CLOSED_WHEN)
    cw.update({k: float(v) for k, v in (doc.get("closed_when") or {}).items() if not k.startswith("_")})
    declared = {hid: (machines[hid], tuple(h.get("aliases", []))) for hid, h in doc["hosts"].items()}
    return HostTable(hosts=hosts, footprints=fps, closed_when=cw, path=p, default_first=doc.get("default_first"),
                     saturate_to=float(doc.get("saturate_to", DEFAULT_SATURATE_TO)), profile_footprints=pfps,
                     scorer=scorer, declared=declared, fast_pick=doc.get("fast_pick", "speed"),
                     points=_points_dials(doc.get("points_score")))


class ExclusionsError(PlacementError):
    """The holds of a host cannot be read: admission fails CLOSED. Nothing here raises it; prism-router's dispatcher
    raises and catches it (it has this module from the fleet-admission wheel), and scripts/test-gate catches it."""


# ── samples ──────────────────────────────────────────────────────────────────────────────────────
@dataclasses.dataclass
class Sample:
    """One host's measured state. ``load`` = the larger of load1/load5 the caller had (hysteresis on clear)."""
    mem_available_gb: Optional[float] = None
    load1: Optional[float] = None
    load5: Optional[float] = None
    psi_cpu_some10: Optional[float] = None
    psi_mem_some10: Optional[float] = None
    system_pct: Optional[float] = None
    at: Optional[float] = None
    status: str = "fresh"          # fresh | absent | stale (anything but fresh = closed)
    note: str = ""
    scratch_free_gb: Optional[float] = None   # gates footprint.scratch_gb when measured
    d_threads: Optional[float] = None         # threads in D state at sample time (Linux sampler); None = not counted
    # scorer v2 inputs (Linux sampler, FWA R2a/R2c; absent = v2 falls back to ``load`` and says so on the line)
    runnable_ewma: Optional[float] = None     # EWMA (~60 s) of procs_running - 1: R-state only, so net of D-state
    procs_running: Optional[float] = None     # instantaneous /proc/stat procs_running (used when no EWMA)
    psi_cpu_some60: Optional[float] = None    # PSI cpu some avg60 (v2 closes at >= 25 when measured)
    psi_mem_some60: Optional[float] = None    # PSI mem some avg60: admission.admit leaves a memory stall on it (t_d6f4796f)

    @property
    def occupancy(self) -> tuple:
        """(cores of runnable work, source) for scorer v2: the sampler's EWMA of procs_running - 1, else the
        instantaneous procs_running - 1, else ``load`` (load1/load5 net of D-state; Mac and pre-R2a rows)."""
        if _num(self.runnable_ewma):
            return max(0.0, float(self.runnable_ewma)), "runnable_ewma"
        if _num(self.procs_running):
            return max(0.0, float(self.procs_running) - 1.0), "procs_running"
        return self.load, "load"
    # utilization axes (admission.admit, mode utilization): host-pressure.py / fleet-host busy --json row fields
    cpu_busy: Optional[float] = None          # 0..1 busy fraction of all CPUs (counter delta; never load1)
    ncpu: Optional[float] = None
    mem_total_gb: Optional[float] = None
    psi_io_some10: Optional[float] = None
    os: Optional[str] = None
    procs: Optional[float] = None
    maxproc: Optional[float] = None
    gpu_free_mib: Optional[float] = None
    slo_breach: Optional[bool] = None         # a latency-SLO guard (a voice service): True = saturated
    # t_58366dea: the darwin sampler's ``power`` block; read only for a ``power_policy`` host (power_refusal)
    power_source: Optional[str] = None        # "ac" | "battery" | "ups"; None = unmeasured
    sleep_disabled: Optional[bool] = None     # pmset SleepDisabled (clamshell stays awake); None = unmeasured
    # t_163921b8: the linux sampler's ``serving`` (a vLLM process is running); read only for a ``serving_policy`` host
    serving: Optional[bool] = None            # None = unmeasured
    # t_31911eb0: the sampler's ``fleet`` block, the MEASURED use of all fleet work on the host (fleet_cap's input)
    fleet_cpus: Optional[float] = None
    fleet_ram_gb: Optional[float] = None
    # t_89e21f3d: the member loop's ``operator_reach`` block, {ok, endpoint}: could the host itself open the operator's
    # control endpoint (join.studio_ssh) this tick. None = not measured (Linux push path, an older member bundle)
    operator_reach: Optional[bool] = None
    operator_endpoint: Optional[str] = None
    # t_3ba7e819: the linux sampler's swap fields, from the same /proc/meminfo read as mem_available_gb
    # (telemetry: no verdict charges them). Carried RAW from the pressure row
    swap_total_gb: Optional[float] = None
    swap_used_gb: Optional[float] = None
    swap_return_gb: Optional[float] = None

    @property
    def load(self) -> Optional[float]:
        """Runnable load: load1/load5 net of the D-state threads, which hold no CPU (t_e47d8d9a: 65 NFS-wedged
        threads read load1 65.9 on a 97 %-idle 32-thread box). Each term clamps at 0."""
        d = float(self.d_threads) if _num(self.d_threads) and self.d_threads > 0 else 0.0
        vals = [max(0.0, float(v) - d) for v in (self.load1, self.load5) if _num(v)]
        return max(vals) if vals else None


def sample_for(table: "HostTable", samples: Mapping[str, Optional[Sample]], hid: str) -> Optional[Sample]:
    """``hid``'s sample (any of its names). For a guest (``machine_of``; t_59943ed5: one such guest has no sampler and
    must be refused by the whole Studio's load like any worker) the source's sample, unless the guest's own (the
    mirror) is at least as new: a mirror is never fresher than the sample it copied, so an older mirror left by a
    failed write never masks newer source pressure (Prism 901e6ec92ac9 / f50e486852d3).
    A guest never measures power (t_e9258559, shape A): when its own sample wins, its power fields are the source's
    from a FRESH source sample, else unmeasured, so ac_only reads the box's charger whichever sample is newer."""
    own = next((v for k, v in samples.items() if table.resolve(k) == hid and v is not None), None)
    spec = table.hosts.get(hid)
    src = table.resolve(spec.machine) if spec is not None and spec.machine else None
    if not src or src == hid:
        return own
    up = sample_for(table, samples, src)
    if up is not None and not (own is not None and _num(own.at) and _num(up.at) and float(own.at) >= float(up.at)):
        return up
    if own is None:
        return None
    live = up is not None and up.status == "fresh"
    ps, sd = (up.power_source, up.sleep_disabled) if live else (None, None)
    if (own.power_source, own.sleep_disabled) == (ps, sd):
        return own
    return dataclasses.replace(own, power_source=ps, sleep_disabled=sd)


def domain_of(table: "HostTable", hid: str) -> set:
    """The resource domain ``hid`` is judged in: its root (``machine_of`` or itself) and every guest of that root.
    A guest borrows its host's MEASURED headroom, so a lease on any member is in-flight load on the same box
    (Prism cb27fe636cb4, t_59943ed5). Membership is read from the table's DECLARED rows (``table.declared``), so a
    member load_hosts() left out (closed: discovery missing or contradicting policy) stays in the domain: closing a
    venue never erases what was already promised on the box (Prism 7e9f3e2ed307 / c2f0087775e6 / 03f3bf40fe6b)."""
    rows = {h: s.machine for h, s in table.hosts.items()}
    rows.update({h: src for h, (src, _a) in table.declared.items() if h not in rows})

    def src(h):          # the validated source id even when the table has no row for it (Prism 54f435021b7d)
        s = rows.get(h)
        return (table.declared_id(s) or s) if s else None
    root = src(hid) or hid
    return {root} | {h for h in rows if src(h) == root}


def domain_resolve(table: "HostTable", hid: str) -> Callable[[str], Optional[str]]:
    """A name resolver (admission_demand.read_demand's ``resolve``) that names ``hid`` for every member of its resource
    domain: queued demand restricted to a sibling is load waiting for the same box (Prism d26743a7e1e6). A demand doc
    is one Demand whatever members it lists, so it is counted once. Outside a domain it is table.resolve."""
    dom = domain_of(table, hid)

    def resolve(name):
        got = table.declared_id(name) or (name if name in dom else None)
        return hid if got in dom else table.resolve(name)
    return resolve


def samples_from_pressure(doc: Mapping, *, now: float, stale_after_s: Optional[float] = None) -> Dict[str, Sample]:
    """Samples from a fleet-pressure.json document (placement-collector output). Every host row is a sample,
    the Studio included (Ace 2026-10-12 18:1x: low default preference, never excluded); whether a host is a
    candidate for a consumer is the table's consumer rows, not the sampler's `targets` flag."""
    now = _now(now)
    # an explicit 0 is "expire immediately", never "absent" (Prism 4102b9d1b28a): default only on missing / None
    stale = stale_after_s if stale_after_s is not None else doc.get("stale_after_s")
    if stale is None:
        stale = DEFAULT_STALE_AFTER_S
    if not _num(stale) or stale < 0:
        raise PlacementError(f"stale_after_s must be a finite number >= 0, not {stale!r}")
    stale = float(stale)
    # Clock normalization (Prism P1 6e15e2ae): row.at is the PRODUCER's clock; the collector computed age_s
    # against that same clock and stamped the document with its own. Age here = age_s + time elapsed since
    # the document was written, never (local now - a remote host's timestamp): a host clock two minutes
    # ahead would otherwise look fresh forever, one two minutes behind would look closed while healthy.
    doc_at = float(doc["at"]) if _num(doc.get("at")) else None
    elapsed = max(0.0, now - doc_at) if doc_at is not None else None
    out = {}
    for hid, row in (doc.get("hosts") or {}).items():
        if not isinstance(row, dict):
            continue
        s = Sample(
            mem_available_gb=row.get("mem_available_gb") if _num(row.get("mem_available_gb")) else None,
            load1=row.get("load1") if _num(row.get("load1")) else None,
            load5=row.get("load5") if _num(row.get("load5")) else None,
            psi_cpu_some10=row.get("psi_cpu_some10") if _num(row.get("psi_cpu_some10")) else None,
            psi_mem_some10=row.get("psi_mem_some10") if _num(row.get("psi_mem_some10")) else None,
            system_pct=row.get("system_pct") if _num(row.get("system_pct")) else None,
            at=float(row["at"]) if _num(row.get("at")) else None,
            scratch_free_gb=row.get("scratch_free_gb") if _num(row.get("scratch_free_gb")) else None,
            d_threads=row.get("d_threads") if _num(row.get("d_threads")) else None,
            runnable_ewma=row.get("runnable_ewma") if _num(row.get("runnable_ewma")) else None,
            procs_running=row.get("procs_running") if _num(row.get("procs_running")) else None,
            psi_cpu_some60=row.get("psi_cpu_some60") if _num(row.get("psi_cpu_some60")) else None,
            **{k: (row.get(k) if _num(row.get(k)) else None) for k in _UTIL_NUM_AXES},
            os=row.get("os") if isinstance(row.get("os"), str) else None,
            slo_breach=row.get("slo_breach") if isinstance(row.get("slo_breach"), bool) else None,
            **_power_fields(row.get("power")),
            serving=row.get("serving") if isinstance(row.get("serving"), bool) else None,
            **_fleet_fields(row.get("fleet")),
            **_reach_fields(row.get("operator_reach")),
            **{k: row.get(k) for k in SWAP_FIELDS},     # t_3ba7e819: raw
        )
        if row.get("status") not in (None, "fresh"):
            s.status, s.note = "absent", str(row.get("status"))
            if _num(row.get("age_s")) and elapsed is not None:
                # the caller's clock, as below: a down guest carries its machine's age_s, and sample_for keeps the
                # guest's ``absent`` over the machine's fresh sample only while the two times are equal
                s.at = now - (float(row["age_s"]) + elapsed)
        else:
            if _num(row.get("age_s")) and elapsed is not None:
                age = float(row["age_s"]) + elapsed          # collector-normalized (producer clock + our elapsed)
                s.at = now - age                             # re-stamp on the CALLER's clock: headroom()'s decision-time
                #                                              re-check (baba105e) and every later `now` compare to this
            elif s.at is not None and elapsed is None:
                age = now - s.at                              # no document clock: a raw sampler row, same clock assumed
            else:
                age = None                                    # a collector document whose row has no age_s: unmeasured
                s.at = None
            if age is None or age > stale:
                s.status, s.note = "stale", f"sample {'age unmeasured' if age is None else '%.0fs old' % age}"
        out[hid] = s
    return out


SWAP_FIELDS = ("swap_total_gb", "swap_used_gb", "swap_return_gb")   # t_3ba7e819
_UTIL_NUM_AXES = ("cpu_busy", "ncpu", "mem_total_gb", "psi_mem_some60", "psi_io_some10", "procs", "maxproc", "gpu_free_mib")


def _power_fields(p) -> dict:
    """Sample kwargs from a sampler row's ``power`` block ({source, sleep_disabled}); anything malformed = None."""
    p = p if isinstance(p, dict) else {}
    src = p.get("source")
    sd = p.get("sleep_disabled")
    return {"power_source": src if src in ("ac", "battery", "ups") else None,
            "sleep_disabled": sd if isinstance(sd, bool) else None}


def _fleet_fields(f) -> dict:
    """Sample kwargs from a sampler row's ``fleet`` block ({cpus, ram_gb}: the MEASURED use of all fleet work on the
    host, t_31911eb0); a missing or non-finite value is None (unmeasured: a host with a fleet_cap then refuses)."""
    f = f if isinstance(f, dict) else {}
    return {"fleet_cpus": float(f["cpus"]) if _num(f.get("cpus")) and f["cpus"] >= 0 else None,
            "fleet_ram_gb": float(f["ram_gb"]) if _num(f.get("ram_gb")) and f["ram_gb"] >= 0 else None}


def _reach_fields(r) -> dict:
    """Sample kwargs from a member row's ``operator_reach`` block ({ok, endpoint}); a non-bool ``ok`` is None."""
    r = r if isinstance(r, dict) else {}
    ok, ep = r.get("ok"), r.get("endpoint")
    return {"operator_reach": ok if isinstance(ok, bool) else None,
            "operator_endpoint": ep if isinstance(ep, str) else None}


#: consumers whose runs are fleet workers: they mint credentials and read state through the operator host (t_89e21f3d)
REACH_CONSUMERS = tuple(c for c, kind in CONSUMER_KIND.items() if kind == "kanban")


def reach_refusal(consumer: str, sample: Sample) -> Optional[str]:
    """A worker host that cannot reach the operator host is not admissible (t_89e21f3d). 2026-12-04 09:05-09:24 the
    laptop sat on another network that also uses the home LAN's subnet, its sample still arrived over Tailscale (fresh, band
    ok), and 17 worker runs placed there could not open the Studio's ssh (credential mint rc 255) and blocked. The
    member loop measures the host->operator direction each tick; ``ok: false`` closes the worker consumers until a
    tick reads it back. Not measured (None) = no gate: Linux hosts and older member bundles do not publish it."""
    if consumer not in REACH_CONSUMERS or sample.operator_reach is not False:
        return None
    return "closed:away (no reach to the operator host " + (sample.operator_endpoint or "unnamed") + ")"


def power_refusal(spec: HostSpec, sample: Sample) -> Optional[str]:
    """An intermittent host's power gate (t_58366dea). ``power_policy: ac_only`` -> closed unless the sample says AC
    and sleep disabled; an unmeasured value is closed, never assumed. headroom() and may_start() both call this after
    the freshness check, so a laptop that sleeps or leaves the network goes stale and closes on that path instead."""
    if spec.power_policy != "ac_only":
        return None
    if sample.power_source != "ac":
        return "closed:power " + (sample.power_source or "unmeasured") + " (power_policy ac_only)"
    if sample.sleep_disabled is not True:
        return "closed:sleep " + ("enabled" if sample.sleep_disabled is False else "unmeasured") \
            + " (power_policy ac_only needs SleepDisabled 1)"
    return None


def serving_refusal(spec: HostSpec, sample: Sample) -> Optional[str]:
    """A serving host's gate (t_163921b8). ``serving_policy: closed_while_serving`` -> closed for every consumer
    unless the sample says no model is loaded; an unmeasured value is closed, never assumed. Called beside
    power_refusal, after the freshness check, so a missing or stale sample has already closed the host. Admission
    only: work already running on the host when serving starts is left alone."""
    if spec.serving_policy != "closed_while_serving":
        return None
    if sample.serving is not False:
        return "closed:serving " + ("a model is loaded" if sample.serving is True else "unmeasured") \
            + " (serving_policy closed_while_serving)"
    return None


def sample_from_probe(load1: float, memavail_gb: Optional[float], *, load5: Optional[float] = None,
                      now: Optional[float] = None, swap_total_gb=None, swap_used_gb=None,
                      swap_return_gb=None) -> Sample:
    """A sample from a direct remote probe (test-gate's path): fresh by construction. Only load1 (and load5 when
    the probe carried it) and memory are measured; the PSI / %system axes are UNMEASURED and therefore CLOSE the
    host unless ``require_axes`` is relaxed at choose() time (test-gate passes the axes its probe reads).
    A non-finite reading (NaN, inf, a string) is UNMEASURED, never a number the gate compares against.
    t_3ba7e819: the swap fields, when the probe read them from the SAME /proc/meminfo read as memavail_gb, ride RAW
    (as _sample_row carries them)."""
    def fin(v):
        return float(v) if _num(v) else None
    # a probe sample is stamped NOW by default so the decision-time freshness check can vouch for it (Prism 6704368b)
    return Sample(mem_available_gb=fin(memavail_gb), load1=fin(load1), load5=fin(load5),
                  at=_now(now), swap_total_gb=swap_total_gb, swap_used_gb=swap_used_gb,
                  swap_return_gb=swap_return_gb)


# ── scoring ──────────────────────────────────────────────────────────────────────────────────────
@dataclasses.dataclass
class Headroom:
    host: str
    eligible: bool
    reason: str                       # "" when eligible, else why not (closed:<x> | excluded:<x> | no_headroom:<axis>)
    mem_gb: Optional[float] = None    # avail - reserve - footprint
    cores: Optional[float] = None     # cores - reserve - load - threads
    score: float = float("-inf")      # binding fraction of capacity
    binding: str = ""
    load: Optional[float] = None
    mem_available_gb: Optional[float] = None
    reserved_gb: float = 0.0          # live reservations already promised on the host
    reserved_threads: float = 0.0
    scratch_gb: Optional[float] = None   # scratch_free - reserved - footprint, when the sample measured scratch
    # scorer v2 only (None under v1, so v1 lines and rows are unchanged byte for byte)
    occupancy: Optional[float] = None    # cores of runnable work (Sample.occupancy)
    occupancy_src: str = ""
    capacity: Optional[float] = None     # cores x mt_yield - cores_reserve
    psi_cpu_some10: Optional[float] = None
    psi_cpu_some60: Optional[float] = None
    fraction: Optional[float] = None     # binding headroom fraction before speed
    alpha: Optional[float] = None        # the speed exponent choose() applied
    need: Optional["admission.Estimate"] = None   # utilization: this job's estimate on THIS host (reserved on a pick)
    cpu_busy: Optional[float] = None
    # the points score (t_b01ab307), set only on a host a points-mode choose() scored (None = not scored)
    used: Optional[float] = None
    cost: Optional[float] = None
    points: Optional[float] = None
    bonus: Optional[float] = None

    def line(self, spec: HostSpec) -> str:
        """`<host> load N / Cc.Tt, avail X GB, headroom Y GB / Z cores (binding axis), score S` or the refusal.
        Scorer v2: `<host> occupancy O / K (Cc.Tt, yield y), load N / Cc.Tt, PSI a/b, st_speed s, avail ..., headroom ...`."""
        if spec.scorer == "v2":
            return self._line_v2(spec)
        load = "?" if self.load is None else f"{self.load:g}"
        avail = "?" if self.mem_available_gb is None else f"{self.mem_available_gb:.1f}"
        res = f", reserved {self.reserved_gb:g} GB / {self.reserved_threads:g} thr" if (self.reserved_gb or self.reserved_threads) else ""
        head = ("" if self.mem_gb is None else
                f"{res}, headroom {self.mem_gb:.1f} GB / {self.cores:.1f} cores ({self.binding or '-'})")
        tail = f", score {self.score:.3f}" if self.eligible else f", {self.reason}"
        return f"{self.host} load {load} / {spec.cores}c.{spec.threads}t, avail {avail} GB{head}{tail}"

    def _line_v2(self, spec: HostSpec) -> str:
        def g(v, fmt="{:g}"):
            return "?" if v is None else fmt.format(v)
        cap = spec.cpu_capacity
        occ = g(None if self.occupancy is None else round(self.occupancy, 1))
        src = f" {self.occupancy_src}" if self.occupancy_src and self.occupancy_src != "runnable_ewma" else ""
        load = g(self.load)
        psi = f"{g(self.psi_cpu_some10)}/{g(self.psi_cpu_some60)}"
        avail = g(self.mem_available_gb, "{:.1f}")
        res = f", reserved {self.reserved_gb:g} GB / {self.reserved_threads:g} thr" if (self.reserved_gb or self.reserved_threads) else ""
        # a v2 closure (PSI avg60, unmeasured occupancy) returns after mem_gb is set but before cores (Prism 5c45efe6)
        head = ("" if self.mem_gb is None else
                f"{res}, headroom {self.mem_gb:.1f} GB / {g(self.cores, '{:.1f}')} cores ({self.binding or '-'})")
        tail = (f", score {self.score:.3f}" + (f" (frac {self.fraction:.3f} x st_speed^{self.alpha:g})"
                                              if self.fraction is not None and self.alpha is not None else "")
                if self.eligible else f", {self.reason}")
        return (f"{self.host} occupancy {occ}{src} / {cap:g} ({spec.cores}c.{spec.threads}t, yield {spec.mt_yield:g}"
                f"{'' if spec.speed_src == 'measured' else ' seed'}), load {load} / {spec.cores}c.{spec.threads}t, PSI {psi}, st_speed "
                f"{spec.st_speed:g}{'' if spec.st_speed_src == 'measured' else ' seed'}, avail {avail} GB{head}{tail}")


def policy_refusal(spec: HostSpec, consumer: str, excluded: Optional[str], admitted: float = 0.0) -> Optional[str]:
    """The OPERATOR controls every admission path applies before any measurement (t_e5124426 r3, Prism 26a9b46c6a7b):
    a live exclusion row for the host, a guest's (``machine_of``) consumer it is not enrolled for (default-deny:
    only ``consumers.<c>.eligible: true``), ``consumers.<c>.ceiling`` <= 0 (the consumer is not eligible there), or a
    positive ceiling already reached by ``admitted`` live admissions of this consumer (Prism 696cce63, f88f81bb2e24).
    -> the refusal reason, or None. headroom() (so choose()) and may_start() both call this; never copy the checks."""
    if excluded:
        return f"excluded:{excluded}"
    if spec.managed_only:
        return "closed:managed-only"
    if spec.machine and consumer not in spec.enrolled:
        if consumer in spec.not_eligible:
            return f"closed:guest-not-eligible {spec.not_eligible[consumer]}".rstrip()
        return "closed:guest-not-enrolled"
    ceiling = spec.ceiling_for(consumer)
    if ceiling is not None and ceiling <= 0:
        return f"excluded:{consumer} not eligible"
    if ceiling is not None and admitted >= ceiling:
        return f"at_ceiling:{consumer} {admitted:g}/{ceiling} in use"
    return None


def caller_exclusions(table: "HostTable", *, extra: Optional[Mapping[str, Optional[str]]] = None) -> Dict[str, str]:
    """{host id: reason} = a caller's ``extra`` map, keyed by table id; an empty reason still excludes (Prism 95afdab6).
    B5-P3 (t_00664b58, spec §9 P3): the operator rows of var/placement/exclusions.json are no longer read; an operator
    exclusion is an fwa hold (`fleet-work pause`), read by fwa_hold below."""
    excl: Dict[str, str] = {}
    for k, v in (extra or {}).items():
        excl.setdefault(table.resolve(k) or k, (str(v) if v is not None else "") or "excluded")
    return excl


def fwa_fence(host: str, *, now: float, root=None, memo=None) -> Optional[str]:
    """B4c (t_fec4e1a6, spec §14.1 a): the why of a live fleet-pause fence hold on ``host``, else None. Consumer-blind
    (F5: only a fence record, owner prefix `fleet-pause:` and drive false, gets this all-consumer arm; every other hold
    keeps its lane semantics in fwa_hold) and independent of FWA_READERS (F6). A copy installed without fwa (the
    remote /usr/local/lib/placement) has no hold files to read: None there. A hold directory that cannot be listed
    fails CLOSED, like the exclusions file, and so does an unreadable record in it (whatever its owner)."""
    try:
        from . import fwa  # noqa: PLC0415  (late: fwa-less remote copies)
    except ImportError:
        try:
            import fwa  # noqa: PLC0415
        except ImportError:
            return None
    r = fleet_root(root=root)
    try:
        key = fwa.canon(str(host), r)
        files = memo.get(key, r, lambda: fwa.read_dir(key, r)) if memo is not None else fwa.read_dir(key, r)
    except fwa.FwaError:
        return None
    except OSError as exc:
        return f"fwa:unreadable hold directory for {host}: {exc}"
    for h in files:
        if h.live(now) and fwa.is_fence(h.doc):
            return h.why()
        # c-9bbafb28c8e8f875: cannot prove it is not a fence (bounded at mtime + 24 h, unbounded when a stat failure's
        # first-failure marker cannot persist: fwa gate_read / covered_lanes hold on the same clause)
        if h.unreadable_holding(now) or (h.stat_failed and not h.marker_persisted):
            return f"fwa:unreadable hold {h.id} on {host}: {h.error}"
    return None


def fwa_hold(host: str, consumer: str, *, now: float, root=None, memo=None) -> Optional[str]:
    """FWA §5.3 (t_d759c539): the why of a live fwa hold on ``host`` covering ``consumer``'s lane, else None. The lane
    is the consumer's work kind (CONSUMER_KIND: athena and factory are kanban workers), else the consumer name itself (§5.1: the
    may_start consumer names ARE fwa lanes). Fails CLOSED on an unreadable hold file, like the exclusions file.
    Kill switch FWA_READERS=0 (scripts/lib/fwa_readers.py): None, the legacy reads alone decide. A copy installed
    WITHOUT fwa (fleet/placement/install.sh -> /usr/local/lib/placement on a pool host) is a REMOTE consumer
    (§5.3: it reads its projections, never a Studio hold file): None there too.
    B4c (t_fec4e1a6, spec §14.1 F5/F6): a fleet-pause FENCE hold closes the host to every consumer name, read first
    and independent of FWA_READERS (the exclusions row it replaces ignored the switch too)."""
    fence = fwa_fence(host, now=now, root=root, memo=memo)
    if fence:
        return fence
    try:
        from . import fwa_readers
    except ImportError:
        try:
            import fwa_readers
        except ImportError:
            return None
    return fwa_readers.holding(host, CONSUMER_KIND.get(consumer, consumer), now=now,
                               root=fleet_root(root=root), on_unreadable="hold", memo=memo)


def _fwa_memo():
    """A per-call fwa.Memo (I4: dropped with the call), None when the kill switch is off (fwa never imported)."""
    try:
        from . import fwa_readers
    except ImportError:
        try:
            import fwa_readers
        except ImportError:
            return None
    return fwa_readers.memo()


# ── FAB-X1 (t_ea5cc359): exclude for every computer, and the pin ─────────────────────────────────────────────────────
# `fleet-pause kind pause <host> --work agents` closes one computer to new agent work. For a pool host it writes an fwa
# hold on lane kanban (owner "agents-exclude:<host>:<epoch>"), which fwa_hold above already reads. For the Studio it writes
# the Studio agent pause file, which admission reads ONLY while the switch file exists (shipped absent: no read, the
# path before). Both are read per start, never cached.
AGENT_PAUSE_HOST = "mac-studio"
AGENT_PAUSE_REL = Path("state") / "studio-agent-pause.json"
AGENT_PAUSE_SWITCH_REL = Path("state") / "fleet-pause" / "allocator-reads-agent-pause"


def _exclude_until(until) -> str:
    return "resumed" if until is None else time.strftime("%m-%d %H:%M", time.localtime(float(until)))


def _agent_pause(base: Path, now: float):
    """The Studio agent pause on disk -> (live record or None, error or None). Absent or past its ``until`` = no
    pause; a file that cannot be read or parsed is an error (the caller closes the host: an exclude never fails open)."""
    p = base / AGENT_PAUSE_REL
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("not a JSON object")
        until = doc.get("until")
        if isinstance(until, str):
            import datetime  # noqa: PLC0415
            until = datetime.datetime.fromisoformat(until.strip().replace("Z", "+00:00")).timestamp()
        elif until is not None and not _num(until):
            raise ValueError(f"until is {until!r}")
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, f"{p.name} unreadable: {exc}"
    if until is not None and now >= float(until):
        return None, None
    return {"until": until, "reason": str(doc.get("reason") or ""), "by": doc.get("by")}, None


def agent_pause_exclusion(table: "HostTable", consumer: str, *, now: float, root: Optional[Path] = None) -> Dict[str, str]:
    """{Studio id: why} while the Studio agent pause closes ``consumer`` (a kanban-kind consumer: cards, delegated
    children and sessions lease as kanban), else {}. Switch AGENT_PAUSE_SWITCH_REL absent = {} without reading the
    pause file. An unreadable pause file closes the Studio (fail closed), and only the Studio."""
    if CONSUMER_KIND.get(consumer) != "kanban":
        return {}
    base = fleet_root(root=root)
    if not (base / AGENT_PAUSE_SWITCH_REL).exists():
        return {}
    hid = table.resolve(AGENT_PAUSE_HOST)
    if hid is None:
        return {}
    doc, err = _agent_pause(base, _now(now))
    if err:
        return {hid: f"agents:{err}"}
    if doc is None:
        return {}
    return {hid: f"agents:paused by {doc['by'] or '?'} until {_exclude_until(doc['until'])}: {doc['reason']}"}


def agent_exclude(table: "HostTable", host: str, consumer: str, *, now: float, root: Optional[Path] = None) -> Optional[dict]:
    """The operator exclude that closes ``host`` to ``consumer``, as {host, until, reason, by, line}, else None.
    ``until`` is the exclude's own end (the hold's ``exclude.until`` when fleet-pause wrote one: a pool-host hold is
    renewed every 24 h, its exclude may end later or never), None = until resumed. ``line`` is the sentence every
    refusal shows: "<host> is excluded until <time> (<reason>)". Same reads as the gate (fwa_hold, the agent pause)."""
    hid = table.resolve(host) or str(host)
    now = _now(now)
    base = fleet_root(root=root)
    why = fwa_hold(hid, consumer, now=now, root=root)
    out = None
    if why:
        out = {"host": hid, "until": None, "reason": why, "by": None, "known": False}
        try:
            try:
                from . import fwa  # noqa: PLC0415
            except ImportError:
                import fwa  # noqa: PLC0415
            lane = CONSUMER_KIND.get(consumer, consumer)
            for h in fwa.read_dir(fwa.canon(hid, base), base):
                if h.live(now) and (lane in h.lanes() or fwa.is_fence(h.doc)):
                    ex = h.doc.get("exclude") if isinstance(h.doc.get("exclude"), dict) else {}
                    until = ex["until"] if "until" in ex else fwa.effective_end(h.doc)
                    # of several holds the one that ends LAST (None = never): the host is closed until then
                    if not out["known"] or (out["until"] is not None and (until is None or until > out["until"])):
                        out.update(until=until, known=True, reason=str(h.doc.get("reason") or ""),
                                   by=h.doc.get("by") or h.doc.get("owner"))
        except Exception:  # noqa: BLE001 - the gate already closed the host; the detail is best effort
            pass
    else:
        why = agent_pause_exclusion(table, consumer, now=now, root=root).get(hid)
        if why:
            doc, _err = _agent_pause(base, now)
            out = {"host": hid, "until": (doc or {}).get("until"), "reason": (doc or {}).get("reason", why),
                   "by": (doc or {}).get("by"), "known": doc is not None}
    if out is None:
        return None
    until = _exclude_until(out["until"]) if out.pop("known") else "its record reads again"
    out["line"] = f"{hid} is excluded until {until} ({out['reason']})"
    return out


def _pin_scope(table: "HostTable", pin: Optional[str], names: List[str], job) -> tuple:
    """choose()'s pin, before any gate: (pin id, refusal, names). No pin = (None, None, names) unchanged. With one,
    names is the pinned host alone, and capability comes first: a pin the table does not know, one outside the
    request's candidates, or one against the job's affinity is a refusal."""
    if pin is None:
        return None, None, names
    pin_id, want = table.resolve(pin), table.resolve((job.affinity if job else None) or "")
    refusal = None
    if pin_id is None:
        refusal = f"pin_unknown_host: {pin} is not in config/fleet-hosts.json"
    elif pin_id not in {table.resolve(n) for n in names}:
        refusal = f"pin_not_capable: {pin_id} is not a candidate for this start"
    elif want and want != pin_id:
        refusal = f"pin_not_capable: this start needs {want} (affinity), the pin is {pin_id}"
    return pin_id, refusal, [pin_id or str(pin)]


def _pin_verdict(d: "Decision", table: "HostTable", pin_id, refusal, excluded: bool, now: float, root) -> "Decision":
    """choose()'s decision over the pinned host alone, as a pin verdict: capability first, then the pin (rule
    ``pin``), else why that one host cannot take it. Never another host."""
    if refusal:
        d.host, d.reason, d.rule = None, refusal, ""
    elif d.host:
        d.rule, d.kept_previous = "pin", False
    else:
        x = agent_exclude(table, pin_id, d.consumer, now=now, root=root) if excluded else None
        row = next((r for r in d.rows if not r.eligible), None)
        d.reason = f"{x['line']}. Pin not set." if x else f"pin_host_closed: {pin_id} {row.reason if row else d.reason}"
    return d


def headroom(spec: HostSpec, sample: Optional[Sample], fp: Footprint, *, consumer: str,
             closed_when: Mapping[str, float], excluded: Optional[str] = None,
             reserved: Optional[Footprint] = None, require_axes: Iterable[str] = REQUIRED_AXES,
             admitted: float = 0.0, now: Optional[float] = None, stale_after_s: Optional[float] = None,
             mode: str = "legacy", need: Optional["admission.Estimate"] = None,
             leases: Iterable["admission.Lease"] = (), root=None) -> Headroom:
    """``reserved`` = the sum of LIVE reservations on this host (promised, not yet in the sample).
    Its memory is subtracted in full; its threads should be only the reservations younger than LOAD1_WINDOW_S
    (``live_reservations(..., cpu_seen_after_s=LOAD1_WINDOW_S)``), because an older one is in load1 already.
    A ``cpu_saturable`` host is never refused on negative cpu headroom: the cpu fraction stays negative as a score
    PENALTY (it ranks below every host with cpu room), binding ``cpu-saturated``; memory and scratch still refuse.
    ``admitted`` = live reservations of THIS consumer on this host; a positive ``consumers.<c>.ceiling`` caps it.
    ``require_axes``: every named Sample field must be a finite number, else the host is closed (unmeasured).
    ``stale_after_s`` (with ``now``): re-check the sample's age at decision time; a sample marked fresh when it
    was read but older than this now is CLOSED (Prism baba105e: admit() can wait on the ledger lock).
    ``mode`` "utilization": after the exclusion / ceiling / freshness checks the host is admitted by admission.admit()
    over the sample's utilization axes, ``need`` (the job's estimate on this host) and ``leases`` (live reservations the
    sample cannot show yet); cores_reserve, load1 and closed_when are not read (t_da6f84f7)."""
    if now is not None:
        now = _now(now)
    stale_after_s = _stale_after(stale_after_s)
    h = Headroom(host=spec.name, eligible=False, reason="")
    refused = policy_refusal(spec, consumer, excluded, admitted)
    if refused:
        h.reason = refused
        return h
    if sample is None:
        h.reason = no_reading(spec.name, now, stale_after_s, root=root)
        return h
    h.load, h.mem_available_gb = sample.load, sample.mem_available_gb
    if sample.status != "fresh":
        h.reason = f"closed:{sample.status}" + (f" ({sample.note})" if sample.note else "")
        return h
    if stale_after_s is not None and now is not None:
        if not _num(sample.at):
            h.reason = "closed:stale (sample time missing)"
            return h
        if now - float(sample.at) > stale_after_s:
            h.reason = f"closed:stale (sample {now - float(sample.at):.0f}s old at decision time)"
            return h
    refused = power_refusal(spec, sample) or serving_refusal(spec, sample) or reach_refusal(consumer, sample)
    if refused:
        h.reason = refused
        return h
    if mode == "utilization":
        return _headroom_utilization(h, spec, sample, fp, need=need, leases=leases, reserved=reserved, now=now)
    if h.load is None or h.mem_available_gb is None:
        h.reason = "closed:unmeasured " + ("load" if h.load is None else "memory")
        return h
    if spec.scorer == "v2":
        # the denominators print on every v2 line, a closed host's included (doctrine rule 2)
        h.psi_cpu_some10, h.psi_cpu_some60 = sample.psi_cpu_some10, sample.psi_cpu_some60
        h.occupancy, h.occupancy_src = sample.occupancy
        h.capacity = spec.cpu_capacity
    require_axes = tuple(a for a in require_axes if a not in PSI_CPU_AXES)
    missing = [a for a in require_axes if a not in spec.unmeasurable_axes and not _num(getattr(sample, a, None))]
    if missing:
        h.reason = "closed:unmeasured " + ",".join(missing)
        return h
    required = set(require_axes) - set(spec.unmeasurable_axes)
    for axis, thr in closed_when.items():
        if axis in PSI_CPU_AXES:
            continue
        v = getattr(sample, axis, None)
        if not _num(v):
            if axis in required:
                h.reason = f"closed:unmeasured {axis}"
                return h
            continue          # the caller narrowed require_axes: this axis is declared unavailable, not ignored
        if float(v) >= thr:
            h.reason = f"closed:{axis} {v:g} >= {thr:g}"
            return h
    r_mem, r_thr = (reserved.ram_gb, reserved.threads) if reserved else (0.0, 0.0)
    h.reserved_gb, h.reserved_threads = r_mem, r_thr
    h.mem_gb = h.mem_available_gb - spec.mem_reserve_gb - r_mem - fp.ram_gb
    if spec.scorer == "v2":
        return _headroom_v2(h, spec, sample, fp, reserved)
    h.cores = spec.cores - spec.cores_reserve - h.load - r_thr - fp.threads
    if fp.scratch_gb > 0 and _num(sample.scratch_free_gb):
        h.scratch_gb = float(sample.scratch_free_gb) - (reserved.scratch_gb if reserved else 0.0) - fp.scratch_gb
    mem_frac = h.mem_gb / spec.mem_total_gb
    cpu_frac = h.cores / spec.cores
    h.score, h.binding = (mem_frac, "mem") if mem_frac <= cpu_frac else (cpu_frac, "cpu")
    if h.binding == "cpu" and h.cores < 0 and spec.cpu_saturable:
        # clamped at -1 (a full box of oversubscription): the penalty orders it below every host with room, and a
        # load spike cannot push it below a host that is merely thinner on memory
        h.score, h.binding = max(-1.0, cpu_frac), "cpu-saturated"
    if h.mem_gb < 0:
        h.reason = f"no_headroom:mem {h.mem_gb:.1f} GB"
        return h
    if h.cores < 0 and not spec.cpu_saturable:
        h.reason = f"no_headroom:cpu {h.cores:.1f} cores"
        return h
    if h.scratch_gb is not None and h.scratch_gb < 0:
        h.reason = f"no_headroom:scratch {h.scratch_gb:.1f} GB"
        return h
    h.eligible = True
    return h


def _headroom_v2(h: Headroom, spec: HostSpec, sample: Sample, fp: Footprint,
                 reserved: Optional[Footprint]) -> Headroom:
    """Scorer v2 cpu axis (R2c). Capacity = cores x mt_yield - cores_reserve; occupancy = runnable work
    (Sample.occupancy: EWMA of procs_running - 1, net of D-state by construction; else load net of D-state);
    PSI cpu closes nothing (t_30bb4828), and load itself never closes a host. A negative
    cpu headroom REFUSES (headroom is the hard gate, 10-12 17:08): with SMT capacity and runnable-only occupancy the
    axis no longer reads a 59 %-busy 256-thread box as 'over', which is what cpu_saturable papered over. The score
    is the binding fraction; choose() multiplies it by st_speed^alpha among the eligible."""
    occ = h.occupancy
    if occ is None:
        h.reason = "closed:unmeasured occupancy"
        return h
    r_thr = reserved.threads if reserved else 0.0
    h.cores = h.capacity - occ - r_thr - fp.threads
    if fp.scratch_gb > 0 and _num(sample.scratch_free_gb):
        h.scratch_gb = float(sample.scratch_free_gb) - (reserved.scratch_gb if reserved else 0.0) - fp.scratch_gb
    mem_frac = h.mem_gb / spec.mem_total_gb
    cpu_frac = h.cores / h.capacity if h.capacity > 0 else float("-inf")
    h.score, h.binding = (mem_frac, "mem") if mem_frac <= cpu_frac else (cpu_frac, "cpu")
    h.fraction = h.score
    if h.mem_gb < 0:
        h.reason = f"no_headroom:mem {h.mem_gb:.1f} GB"
        return h
    if h.cores < 0:
        h.reason = f"no_headroom:cpu {h.cores:.1f} cores"
        return h
    if h.scratch_gb is not None and h.scratch_gb < 0:
        h.reason = f"no_headroom:scratch {h.scratch_gb:.1f} GB"
        return h
    h.eligible = True
    return h


def speed_alpha(job: Optional["Job"]) -> float:
    """D2: alpha 1 for priority <= 1 or core_class fast, 0 for core_class wide (batch), 0.5 otherwise."""
    if job is not None and job.core_class == "wide":
        return ALPHA_WIDE
    if job is not None and (job.core_class == "fast" or (job.priority is not None and job.priority <= 1)):
        return ALPHA_FAST
    return ALPHA_DEFAULT


def _sample_row(spec: HostSpec, sample: Sample) -> dict:
    row = {k: getattr(sample, k) for k in ("at", "os", "ncpu", "cpu_busy", "mem_available_gb", "mem_total_gb",
                                            "psi_cpu_some10", "psi_cpu_some60", "psi_mem_some10", "psi_mem_some60",
                                            "psi_io_some10", "procs", "maxproc", "gpu_free_mib", "slo_breach",
                                            "fleet_cpus", "fleet_ram_gb", *SWAP_FIELDS)}
    row["host"] = spec.name
    if row["mem_total_gb"] is None:
        row["mem_total_gb"] = spec.mem_total_gb
        row["mem_total_gb_from_spec"] = True    # not measured: a percent fleet_cap fails closed on it (t_31911eb0)
    return row


def _limits(spec: HostSpec) -> "admission.Limits":
    # cpu_saturable is scorer v1 ONLY (fleet-hosts.json scorer_v1._doc: "R2c retires it"): under v2 a saturated cpu
    # axis REFUSES (FWA F1, t_d456e9cd). scorer v1 restores it. PSI cpu is no admission axis (t_0b67f5cd).
    return admission.Limits(mem_reserve_gb=spec.mem_reserve_gb,
                            cpu_saturable=spec.cpu_saturable and spec.scorer == "v1", r2c=spec.scorer == "v2",
                            unmeasurable=tuple(a for a in spec.unmeasurable_axes if a.startswith("psi_")),
                            ramp_cpus=spec.ramp_cpus,
                            ramp_by_sample_age=spec.ramp_by_sample_age,
                            fleet_cap=spec.fleet_cap, settle_s=spec.settle_s, ram_settle=spec.ram_settle)


def need_of(fp: Footprint) -> "admission.Estimate":
    """A declared footprint as an admission estimate (threads = CPUs kept busy): the prior, or a card's own line."""
    return admission.Estimate(cpus=fp.threads, ram_gb=fp.ram_gb, gpu_mib=fp.gpu_mb, source="declared")


@dataclasses.dataclass(frozen=True)
class AdmitContext:
    """What utilization admission reads beyond the sample (t_f64c6d34 r2): the job's class, the class-usage history
    its estimate comes from, and the leases (ledger rows + held-back reserve) the sample cannot show yet. choose() and
    band() both build it with admit_context(), so the published band is the admitter's verdict, never a parallel one."""
    job_class: str
    seed: "admission.Estimate"
    history: tuple
    leases: tuple
    scratch: tuple = ()     # ((host, GB), ...): the ledger's live scratch, which admit() subtracts (Lease has none)
    reservations: tuple = ()    # ((host, Footprint), ...): a caller's booked reservations (choose()'s ``reservations``)
    start_cpus: tuple = ()  # ((host, cpus), ...): the class's measured first-90-s CPU there (consumers.<c>.ramp_cpus);
                            # need() never prices a start below it (t_19ad08c2). Keyed per host, never folded.

    # every field above that names a host: for_host() folds each of them over the resource domain, and
    # test_every_host_attributed_context_kind_is_folded_over_the_domain fails on a new one that is not listed here
    HOST_ATTRIBUTED = ("leases", "scratch", "reservations")

    def for_host(self, table: Optional["HostTable"], hid: str) -> "AdmitContext":
        """THE resource-domain fold (t_59943ed5 r5): a copy in which every lease, scratch GB and reservation booked on
        a member of domain_of(hid) is attributed to ``hid``. A pressure_from guest borrows its host's MEASURED
        headroom, so load promised to any member is in-flight load on the same box (Prism cb27fe636cb4, 07eb3f05ac19,
        faf2f501a1d4, 394aa1f12887). may_start(), choose() and bands_from_pressure() read only this copy; the ledger
        and decision rows keep their own host ids. A host with no guest gets ``self`` unchanged."""
        dom = domain_of(table, hid) if table is not None else {hid}
        if len(dom) == 1:
            return self

        def mine(h) -> bool:
            return h != hid and (table.declared_id(h) or h) in dom
        return dataclasses.replace(
            self,
            leases=tuple(dataclasses.replace(le, host=hid) if mine(le.host) else le for le in self.leases),
            scratch=tuple((hid if mine(h) else h, gb) for h, gb in self.scratch),
            reservations=tuple((hid if mine(h) else h, f) for h, f in self.reservations))

    def reserved_on(self, hid: str) -> Optional["Footprint"]:
        """The summed reservation booked on ``hid`` (after for_host(), on its whole domain); None when there is none."""
        tot = None
        for h, f in self.reservations:
            if h == hid:
                tot = tot.plus(f) if tot is not None else f
        return tot

    def scratch_for(self, names) -> float:
        """The ledger's reserved scratch on a host (any of its lower-case ``names``), as admit()'s
        live_reservations() sums it into ``reserved``."""
        return sum(gb for h, gb in self.scratch if h.lower() in names)

    def need(self, host: str) -> "admission.Estimate":
        """The shared estimate for admission and bands, its CPU never below the
        class's measured first-90-s CPU on ``host`` (t_19ad08c2: the CI allocator's per_runner floor 0.25 let 39 starts
        through on one host that used ~0.69 CPU each). A lease's CPU only counts while it is unsettled, so that is
        the number a start costs."""
        est = work_estimate.estimate(self.job_class, host, self.history, seed=self.seed)
        floor = dict(self.start_cpus).get(host)
        return dataclasses.replace(est, cpus=floor) if floor is not None and est.cpus < floor else est


def history_snapshot(root=None) -> tuple:
    """Estimator observations, NOT capacity authority. Acquire before any ledger/writer lock.

    History writers do not take the reservation lock, so that lock never guaranteed a newer
    observation. Copy rows to detach from the shared cache; one snapshot feeds verdict AND booking.
    Keep all timestamps here: the admission window is applied at the post-lock decision clock.
    ``root`` resolves exactly as admit_context(root=) does (default fleet_root(); Prism b57fa1f567bc).
    """
    path = class_usage_path(Path(root) / CLASS_USAGE_REL if root is not None else None, root=root)
    # t_30e2bf1f: only the rows an estimate can read (its newest WINDOW per class and host); the same tuple until it grows
    return admission.read_history_tail(path, work_estimate.WINDOW)


# t_71ff933a: per-snapshot memos, process-wide (allocd serves each request on a new thread, so the per-thread memo of
# t_990ca939 never carried over to the next /admit). t_f418e647: one helper, work_estimate.snap_memo.
_snap_memo = work_estimate.snap_memo


def _window_index(history: tuple):
    """(rows whose ``at`` reads as a float, those floats, non-decreasing?) in history order: history_window's input."""
    rows, ats = [], []
    for row in history:
        try:
            a = float(row.get("at") or 0)
        except (TypeError, ValueError):
            continue
        rows.append(row)
        ats.append(a)
    back = [j for j in range(1, len(ats)) if not ats[j - 1] <= ats[j]]
    if back:
        _log_unordered(len(back), len(ats), ats[back[0]], ats[back[0] - 1])
    return rows, ats, not back


# t_f418e647: an unordered snapshot is scanned per call and returns a fresh tuple, so the identity memos downstream
# miss. Logged once per snapshot (_window_index is memoized per snapshot), at most once per _UNORDERED_LOG_EVERY_S.
_UNORDERED_LOG_EVERY_S = 600.0
_unordered_logged_at: Optional[float] = None


def _log_unordered(n_back: int, n: int, at: float, prev: float) -> None:
    global _unordered_logged_at
    t = time.monotonic()
    if _unordered_logged_at is not None and t - _unordered_logged_at < _UNORDERED_LOG_EVERY_S:
        return
    _unordered_logged_at = t
    print(f"placement: class-usage snapshot has {n_back} of {n} rows out of order (first at={at:g} after "
          f"at={prev:g}); history_window scans it per call", file=sys.stderr)


def history_window(history: Iterable[Mapping], now: float) -> tuple:
    """The rows of ``history`` inside CLASS_USAGE_WINDOW_S of ``now``, in order. A snapshot tuple whose ``at`` values
    never decrease (the ledger is appended in time order) is cut with one bisect and the newest cut is memoized (one
    per snapshot, t_f418e647), so two calls that keep the same rows return the same tuple object (t_71ff933a); any
    other input is scanned (an unordered snapshot is logged, _log_unordered)."""
    if isinstance(history, tuple):
        rows, ats, ordered = _snap_memo(history, "window_index", lambda: _window_index(history))
        cutoff = now - CLASS_USAGE_WINDOW_S
        if ordered:
            i = bisect.bisect_left(ats, cutoff)
            return _snap_memo(history, "window", lambda: (i, tuple(rows[i:])), keep=lambda v: v[0] == i)[1]
        return tuple(r for r, a in zip(rows, ats) if not a < cutoff)
    rows = []
    for row in history:
        try:
            if float(row.get("at") or 0) < now - CLASS_USAGE_WINDOW_S:
                continue
        except (TypeError, ValueError):
            continue
        rows.append(row)
    return tuple(rows)


def resource_fit_refusal(job_class: str, consumer: str, rows: Iterable["Headroom"], table: "HostTable",
                         samples: Mapping[str, Optional["Sample"]]) -> Optional[str]:
    """The typed refusal for a class NO evaluated host can ever admit (Prism 1ea08e48d747, ruling t_d0c8e8f0 23:1x):
    each host's ceiling is admission.ceilings(), the same static check admit() refuses with (the host fully idle), and
    the need is the one that host booked, never lowered. Every candidate falls in one of three classes (ruling
    t_d0c8e8f0 05:5x, Prism c-8406618bb08f08fb):
      permanent-closed  not in the table, or the table policy closes it to ``consumer`` for good (policy_refusal with
                        no exclusion row and nothing admitted: consumer not eligible / ceiling 0, guest not enrolled):
                        ruled out, counts toward "every host ruled out" whatever its sample says;
      unknown           no sample, no need or no measured ceiling (a TTL'd exclusion or a paused kind is a sampled host
                        like any other): proves nothing, so the refusal stays transient (None, Prism 03e79438432e);
      measured          its ceiling holds the need (a wait, None) or does not (a fit failure).
    The refusal needs at least one measured fit failure: a fleet that is only permanent-closed stays all_closed."""
    best = None
    for r in rows:
        spec, sample = table.hosts.get(r.host), samples.get(r.host)
        if spec is None or policy_refusal(spec, consumer, None) is not None:
            continue
        if r.need is None or sample is None:
            return None
        c = admission.ceilings(_sample_row(spec, sample), _limits(spec))
        if not c:
            return None
        if all(getattr(r.need, ax) <= v for ax, v in c.items()):
            return None
        key = (c.get("ram_gb", math.inf), c.get("cpus", math.inf), r.host)
        if best is None or key > best[0]:
            best = (key, r, c)
    if best is None:
        return None
    _, r, c = best
    admits = " ".join(f"{ax}={c[ax]:g}" for ax in ("cpus", "ram_gb") if ax in c)
    return (f"unschedulable:resource-fit class {job_class} needs cpus={r.need.cpus:g} ram_gb={r.need.ram_gb:g}, "
            f"largest host admits {r.host} {admits}")


def admit_context(consumer: str, fp: Footprint, *, now: float, job: Optional["Job"] = None,
                  history: Optional[List[dict]] = None, leases: Optional[Iterable["admission.Lease"]] = None,
                  table: Optional["HostTable"] = None, held: Optional[Mapping[str, Footprint]] = None,
                  root=None, host: Optional[str] = None) -> AdmitContext:
    """The ONE builder of the utilization admission context: estimate history (default the class-usage ledger over
    CLASS_USAGE_WINDOW_S), leases (default the reservation ledger's live rows) plus ``held`` footprints as leases that
    never settle (allocd's extra_reserved, band()'s ``reserved``), and the ledger's live scratch per host (a Lease
    carries cpu/ram/gpu only; admit() subtracts the ledger's scratch through ``reserved``, t_f64c6d34 r3).
    ``root`` (default fleet_root()) is the state root the ledgers are read from (the collector's --home).
    ``host`` (with ``table``): the context comes back folded over that host's resource domain (AdmitContext.for_host)."""
    # Cache validation may re-hash the entire prefix; locked callers must supply a pre-acquired snapshot.
    hist = history if history is not None else history_window(history_snapshot(root), now)
    ledger = Path(root) / RESERVATIONS_REL if root is not None else None
    # caller-supplied leases are canonicalised like the ledger's: one booked under an alias counts on its host (c6568e9a9850)
    base = ([dataclasses.replace(le, host=table.resolve(le.host) or le.host) if table else le for le in leases]
            if leases is not None else ledger_leases(ledger, now=now, table=table, root=root))
    # caller-supplied leases (admit() under its lock, tests) bring their own ledger: scratch only on the default read
    scratch = () if leases is not None else tuple(
        (h, f.scratch_gb) for h, f in live_reservations(ledger, now=now, table=table, root=root).items() if f.scratch_gb > 0)
    klass = job_class_for(consumer, job)
    start = () if table is None else tuple((h, cpus) for h, spec in table.hosts.items()
                                           for k, cpus in spec.ramp_cpus if k == klass)
    # need() is the only reader of history and reads only klass or its base class: keep just those rows (t_990ca939)
    # t_71ff933a: memoized per snapshot tuple, so admit + _confirm_class and the next /admit filter it once
    rows = (_snap_memo(hist, ("class", klass), lambda: tuple(work_estimate.class_history(hist, klass)))
            if isinstance(hist, tuple) else tuple(work_estimate.class_history(hist, klass)))
    ctx = AdmitContext(klass, need_of(fp), rows,
                       tuple(base + held_leases(held or {}, table)), scratch,
                       start_cpus=start)
    return ctx.for_host(table, host) if host is not None else ctx


def _headroom_utilization(h: Headroom, spec: HostSpec, sample: Sample, fp: Footprint, *, need, leases,
                          reserved: Optional[Footprint], now: Optional[float] = None) -> Headroom:
    need = need or need_of(fp)
    row, lim = _sample_row(spec, sample), _limits(spec)
    leases = list(leases or ())
    if spec.scorer == "v2":
        # R2c denominators on every utilization line too, a closed host's included (doctrine rule 2; FWA F1)
        h.psi_cpu_some10, h.psi_cpu_some60 = sample.psi_cpu_some10, sample.psi_cpu_some60
        h.occupancy, h.occupancy_src = sample.occupancy
        h.capacity = spec.cpu_capacity
    v = admission.admit(row, need, leases, host=spec.name, limits=lim, now=now)
    h.need, h.cpu_busy, h.binding = need, sample.cpu_busy, v.binding
    if "mem_gb" in v.free and "cpu" in v.free and _num(sample.ncpu):
        h.mem_gb, h.cores = v.free["mem_gb"], v.free["cpu"] * float(sample.ncpu)    # cores = CPUs of room left
    # the leases admit() counted, at admit()'s price (Prism 8e3aa5ad12d5; ramp t_7566ba56)
    held = admission.live_leases(leases, spec.name, row.get("at"), ramp=dict(lim.ramp_cpus), now=now,
                                 by_sample_age=lim.ramp_by_sample_age, cpu_settle_s=lim.settle_s,
                                 ram_settle=dict(lim.ram_settle))
    h.reserved_gb, h.reserved_threads = held.ram_gb, held.cpus
    if fp.scratch_gb > 0 and _num(sample.scratch_free_gb):
        h.scratch_gb = float(sample.scratch_free_gb) - (reserved.scratch_gb if reserved else 0.0) - fp.scratch_gb
    if not v.ok and v.reason.startswith("saturated"):
        h.reason = f"no_headroom:{v.binding} ({v.reason})"
        return h
    # a measured scratch refusal is reported before an unmeasured axis can read unknown (Prism 62945eddba74)
    if h.scratch_gb is not None and h.scratch_gb < 0:
        h.reason = f"no_headroom:scratch {h.scratch_gb:.1f} GB"
        return h
    if not v.ok:
        h.reason = f"closed:{v.reason}"
        return h
    h.score = admission.score(row, need, leases, host=spec.name, limits=lim, now=now)
    if spec.scorer == "v2":
        h.fraction = h.score            # choose() multiplies it by st_speed^alpha among the eligible (R2c, D2)
    h.eligible = True
    return h


PRESSURE_REL = Path("var") / "fleet-pressure.json"
PUSHED_REL = Path("var") / "placement" / "pushed"       # placement-pressure-receive.py: <host>.json {recv_at, doc}
ROLES_REL = Path("fleet") / "fleet-roles.json"


def may_start(host: str, consumer: str, footprint: Optional[Mapping] = None, *, job: Optional["Job"] = None,
              samples: Optional[Mapping[str, Optional[Sample]]] = None, table: Optional[HostTable] = None,
              now: Optional[float] = None, root=None, leases: Optional[Iterable["admission.Lease"]] = None,
              history: Optional[List[dict]] = None, demand: Optional[Iterable["admission.Demand"]] = None,
              priority: Optional["admission.Priority"] = None, exclusions_path=None,
              admitted: Optional[float] = None, stale_after_s: float) -> tuple:
    """THE "may this work start on host H now" question, for EVERY workload class (t_e5124426): CI runner, Prism
    review, kanban worker, test-gate run, batch. -> (ok, why). One predicate (admission.admit_class) over the SAME
    measured inputs for every class: the host's pushed sample (cpu_busy, PSI cpu/mem/io, MemAvailable, procs), the
    class's MEASURED estimate on that host (work_estimate over the class-usage ledger; ``footprint`` / the table's
    class row is only the seed), the reservation ledger's live leases, the ONE host line (fleet/admission-priority.json
    ``line``, 0.90) and the queued demand of every class that outranks this one (var/placement/demand/*.json).
    Read-only: it reserves nothing (placement.admit / allocd /admit book the lease); a caller that only needs the verdict
    (Prism's gate, the CI allocator, test-gate's local wait) calls this. ``root`` = the fleet root the table, ledgers,
    pressure doc, priority, demand and the fwa holds are read from (default fleet_root()); ``exclusions_path`` is
    accepted and ignored (B5-P3 t_00664b58: exclusions.json is no longer read). ``admitted`` = this consumer's live
    admissions on the host (default: counted from the reservation ledger, as admit() counts them for choose()); a positive
    ``consumers.<c>.ceiling`` caps it (Prism f88f81bb2e24). Demand ``hosts`` restrictions resolve through the same
    HostTable, so a queue restricted to an alias holds work back on its host (Prism 364936434c3d).
    ``stale_after_s`` (REQUIRED, no default): the CALLER's freshness policy for the host sample, so may_start never
    refuses a sample its own caller's scorer calls fresh (Prism 5113510bdb9a: a hardcoded 60 s here dropped kanban
    hosts its 120 s policy admitted). Kanban passes allocation_policy.stale_after_s; CI, batch and test-gate pass theirs.
    It also overrides the pressure doc's own ``stale_after_s`` when the samples are read here."""
    try:                             # noqa: PLC0415  (imported like admission / work_estimate above)
        from . import admission_demand as dmd
    except ImportError:
        import admission_demand as dmd
    if _stale_after(stale_after_s) is None:
        raise PlacementError("may_start: stale_after_s is required (the caller's sample freshness policy)")
    stale_after_s = float(stale_after_s)
    now = _now(now)
    base = Path(root) if root is not None else fleet_root(root=root)
    table = table if table is not None else load_hosts(base / TABLE_REL, root=root)
    hid = table.resolve(host)
    if hid is None:
        return False, f"closed:{host} not in config/fleet-hosts.json"
    # operator controls first, through the SAME helper headroom()/choose() use (Prism 26a9b46c6a7b): a drained host or
    # an ineligible consumer is refused before any measurement
    held = fwa_hold(hid, consumer, now=now, root=base)   # FWA §5.3: the ONE hold record (B5-P3: no exclusions.json)
    if held:
        return False, f"closed:fwa {held}"
    excl = agent_pause_exclusion(table, consumer, now=now, root=root)   # FAB-X1: the Studio exclude
    if admitted is None:
        try:          # the count admit() hands choose() (live_admissions), so a full allocation refuses here too
            admitted = live_admissions(consumer, base / RESERVATIONS_REL, now=now, table=table, root=root).get(hid, 0)
        except LedgerError as exc:
            return False, f"closed:ledger unreadable ({exc})"
    refused = policy_refusal(table.hosts[hid], consumer, excl.get(hid), admitted)
    if refused:
        return False, refused
    if samples is None:
        try:
            doc = json.loads((base / PRESSURE_REL).read_text(encoding="utf-8"))
            samples = samples_from_pressure(doc, now=now, stale_after_s=stale_after_s) if isinstance(doc, dict) else {}
        except (OSError, ValueError, PlacementError):
            samples = {}
    sample = sample_for(table, samples, hid)
    refused = _sample_refusal(sample, now, stale_after_s, hid, base)
    if refused:
        return False, refused
    spec = table.hosts[hid]
    refused = power_refusal(spec, sample) or serving_refusal(spec, sample) or reach_refusal(consumer, sample)
    if refused:
        return False, refused
    fp = table.footprint(consumer, footprint if footprint is not None else (job.footprint if job else None),
                         profile=job.profile if job else None)
    raw = admit_context(consumer, fp, now=now, job=job, history=history, leases=leases, table=table, root=root)
    ctx = raw.for_host(table, hid)       # folded over hid's resource domain: leases AND scratch
    if fp.scratch_gb > 0 and _num(sample.scratch_free_gb):
        left = float(sample.scratch_free_gb) - ctx.scratch_for({hid.lower(), *(a.lower() for a in spec.aliases)}) \
            - fp.scratch_gb
        if left < 0:
            return False, f"saturated:scratch_gb {left:+.2f}"
    held = edit_gpu_refusal(table, hid, raw.leases, ctx.need(hid), fp, job)
    if held:
        return False, f"closed:{held}"
    # demand restricted to any member of hid's resource domain is queued load on this box (Prism d26743a7e1e6)
    demand = list(demand) if demand is not None else dmd.read_demand(hid, root=root, now=now,
                                                                     resolve=domain_resolve(table, hid))
    priority = priority if priority is not None else dmd.load_priority(root=root)
    v = admission.admit_class(_sample_row(spec, sample), dmd.workload_of(consumer), ctx.need(hid),
                              ctx.leases,
                              demand=demand, priority=priority, limits=_limits(spec), host=hid, now=now)
    return v.ok, (v.reason or f"ok (binding {v.binding})")


def _ago(s: float) -> str:
    s = max(0.0, s)
    return f"{s:.0f} s" if s < 120 else f"{s / 60:.0f} min" if s < 7200 else f"{s / 3600:.0f} h"


def no_reading(host: str, now: Optional[float], stale_after_s: Optional[float], *, root=None) -> str:
    """The refusal for a host the caller holds NO sample of (t_115ef1bc; it was "closed:no sample", 397 times for a
    drained laptop that pushed every 15 s). It names the reading wanted, the host's last push and why that push did
    not count. Diagnosis only: the push is never admitted on here, and an unreadable file is said, never raised."""
    base = Path(root) if root is not None else fleet_root()
    now = _now(now)
    wanted = _stale_after(stale_after_s)
    wanted = DEFAULT_STALE_AFTER_S if wanted is None else wanted
    head = f"closed:no load reading from {host} newer than {wanted:g} s: the caller read none; "
    try:
        age = now - float(json.loads((base / PUSHED_REL / f"{host}.json").read_text(encoding="utf-8"))["recv_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return head + f"no readable {PUSHED_REL}/{host}.json either"
    if age > wanted:
        return head + f"the last pushed file is {_ago(age)} old too"
    why = "it is not among the readings this caller was given"
    try:
        try:
            from . import roles_runtime  # noqa: PLC0415
        except ImportError:
            import roles_runtime  # noqa: PLC0415
        row = roles_runtime.load(base / ROLES_REL)["hosts"][host]
        if row.get("state", "active") != "active":
            lc = row.get("last_change") or {}
            why = (f"the host is {row['state']} in {ROLES_REL} since {lc.get('at') or '?'} (card "
                   f"{lc.get('card') or 'none'}) and the kanban dispatcher does not probe such a host")
    except (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return head + f"pushed file {_ago(age)} old not accepted because {why}"


def _sample_refusal(sample: Optional[Sample], now: float, stale_after_s: float, host: str, root=None) -> Optional[str]:
    """may_start()'s missing / not-fresh / stale refusal for one host sample; None = the sample may be read."""
    if sample is None:
        return no_reading(host, now, stale_after_s, root=root)
    if sample.status != "fresh":
        return f"closed:{sample.status}" + (f" ({sample.note})" if sample.note else "")
    if not _num(sample.at) or now - float(sample.at) > stale_after_s:
        return "closed:stale (sample time missing or older than %gs)" % stale_after_s
    return None


def serving_gate(host: str, *, stale_after_s: float, now: Optional[float] = None,
                 table: Optional[HostTable] = None, samples: Optional[Mapping[str, Optional[Sample]]] = None,
                 root=None) -> Optional[str]:
    """The serving rule for a caller that admits WITHOUT may_start()/headroom(): the local Kanban load gate calls
    admission.admit()/admit_class() on its own psutil sample, which carries no ``serving`` (Prism 35c7e9960b5e,
    t_b8d5a12b). -> None (no serving policy on ``host``, or the sample says no model is loaded) or the refusal
    may_start() gives the same host: closed:no load reading ... | closed:<status> | closed:stale | closed:serving ...
    A host with no ``serving_policy`` (or not in the table) is not read at all, so every other host is unchanged.
    Admission only, like serving_refusal(): it never stops work already running."""
    if _stale_after(stale_after_s) is None:
        raise PlacementError("serving_gate: stale_after_s is required (the caller's sample freshness policy)")
    stale_after_s = float(stale_after_s)
    now = _now(now)
    base = Path(root) if root is not None else fleet_root(root=root)
    table = table if table is not None else load_hosts(base / TABLE_REL, root=root)
    hid = table.resolve(host)
    if hid is None or table.hosts[hid].serving_policy is None:
        return None
    if samples is None:
        try:
            doc = json.loads((base / PRESSURE_REL).read_text(encoding="utf-8"))
            samples = samples_from_pressure(doc, now=now, stale_after_s=stale_after_s) if isinstance(doc, dict) else {}
        except (OSError, ValueError, PlacementError):
            samples = {}
    sample = sample_for(table, samples, hid)
    return _sample_refusal(sample, now, stale_after_s, hid, base) or serving_refusal(table.hosts[hid], sample)


# ── bands: a NAME for the admission vector, never a second scorer (allocation §2.2, t_260e8379) ──────
BAND_ORDER = (None, "ok", "warm", "hot")    # None = UNKNOWN (stale / absent / unmeasured, nothing measured is hot)


def band(spec: HostSpec, sample: Optional[Sample], fp: Footprint, *, consumer: str,
         closed_when: Mapping[str, float], reserved: Optional[Footprint] = None,
         require_axes: Iterable[str] = REQUIRED_AXES, mode: Optional[str] = None, now: Optional[float] = None,
         ctx: Optional[AdmitContext] = None, root=None,
         stale_after_s: Optional[float] = DEFAULT_STALE_AFTER_S, table: Optional["HostTable"] = None) -> tuple:
    """_band_pressure() (the domain's pressure band, below). A guest's own VM size is no longer a separate cap
    (t_31911eb0): the guest's measured use is its fleet use, bounded by hosts.<id>.fleet_cap inside admit()."""
    util = sample is not None and sample.status == "fresh" and band_basis(mode, root=root) == "utilization"
    if util and ctx is None:
        ctx = admit_context(consumer, fp, now=_now(now), held={spec.name: reserved} if reserved else None,
                            root=root, table=table)
    return _band_pressure(spec, sample, fp, consumer=consumer, closed_when=closed_when, reserved=reserved,
                          require_axes=require_axes, mode="utilization" if util else "legacy", now=now, ctx=ctx,
                          root=root, stale_after_s=stale_after_s, table=table)


def _band_pressure(spec: HostSpec, sample: Optional[Sample], fp: Footprint, *, consumer: str,
                   closed_when: Mapping[str, float], reserved: Optional[Footprint] = None,
                   require_axes: Iterable[str] = REQUIRED_AXES, mode: Optional[str] = None,
                   now: Optional[float] = None, ctx: Optional[AdmitContext] = None, root=None,
                   stale_after_s: Optional[float] = DEFAULT_STALE_AFTER_S,
                   table: Optional["HostTable"] = None) -> tuple:
    """(band, reasons) DERIVED from headroom(): hot = headroom() refuses the footprint, warm = it admits this one
    footprint but not a second, ok = room for two, None = the sample cannot be read (absent/stale/unmeasured) and
    no measured axis already refuses. ``reasons`` names EVERY axis that fails, not only the first headroom()
    returns (10-12 07:10:18 tripped psi_mem, %system and memory at once). The load axis is headroom()'s
    max(load1, load5): enter on load1, clear only when load5 has (the 07:19:26 false ok, load5 154 on 16c).
    Exclusions and ceilings are admission state, not host pressure, and are not part of the band.
    Utilization basis: ``ctx`` (default admit_context() at ``now``) is the admitter's own context: the learned
    estimate, the ledger's live leases and ``reserved`` as a held lease (t_f64c6d34 r2). ``root`` (default
    fleet_root()) is the state root whose config.yaml, kill switch and ledgers decide (t_f64c6d34 r3).
    ``stale_after_s`` (with ``now``): the utilization band re-checks the sample's age at ``now`` as may_start() does,
    so a sample read fresh but older than this names no verdict: unknown, never hot/ok (Prism 0006db333fc1)."""
    if sample is None or sample.status != "fresh":
        return None, ["no sample" if sample is None else f"{sample.status}" + (f" ({sample.note})" if sample.note else "")]
    # pressure only: ceilings / exclusions are admission policy, not host pressure (Prism bfc9d97abdd5)
    spec = dataclasses.replace(spec, ceilings={}, enrolled=frozenset(), machine=None)
    if band_basis(mode, root=root) == "utilization":
        stale_after_s = _stale_after(stale_after_s)
        if stale_after_s is not None and now is not None and (
                not _num(sample.at) or _now(now) - float(sample.at) > stale_after_s):
            return None, ["closed:stale (sample time missing or older than %gs)" % stale_after_s]
        if ctx is None:
            ctx = admit_context(consumer, fp, now=_now(now), held={spec.name: reserved} if reserved else None,
                                root=root, table=table)
        if table is not None:
            # the SAME resource-domain fold may_start() reads (idempotent on an already-folded ctx), so a lease on a
            # parent / sibling counts here too (Prism 326e66e95630 / 10037992878c / eb5c7206c4c2)
            ctx = ctx.for_host(table, spec.name)
        return _band_utilization(spec, sample, fp, consumer=consumer, closed_when=closed_when, ctx=ctx,
                                 reserved=reserved, now=_now(now), root=root, table=table)
    req = tuple(a for a in require_axes if a not in spec.unmeasurable_axes and a not in PSI_CPU_AXES)
    measured = tuple(a for a in req if _num(getattr(sample, a, None)))
    missing = [f"{a} unmeasured" for a in req if a not in measured]
    tripped = [f"{a} {float(getattr(sample, a)):g} >= {thr:g}" for a, thr in closed_when.items()
               if a not in PSI_CPU_AXES and _num(getattr(sample, a, None)) and float(getattr(sample, a)) >= thr]
    if sample.load is None or sample.mem_available_gb is None:
        # a measured refusal stays hot even with load/memory missing (Prism b30ecb4466e4)
        return ("hot", tripped + missing) if tripped else (None, missing or ["load/memory unmeasured"])
    # the scorer itself, over what was measured: an unmeasured axis is declared unavailable, never read as 0
    h = headroom(spec, sample, fp, consumer=consumer, closed_when=closed_when, reserved=reserved,
                 require_axes=measured)
    # headroom on both axes even when a closed_when axis already refused (reasons list every failing axis)
    room = h if h.mem_gb is not None else headroom(spec, sample, fp, consumer=consumer, closed_when={},
                                                   reserved=reserved, require_axes=measured)
    if room.mem_gb is not None and room.mem_gb < 0:
        tripped.append(f"headroom mem {room.mem_gb:.1f} GB < 0 (avail {sample.mem_available_gb:g} - reserve "
                       f"{spec.mem_reserve_gb:g} - {consumer} {fp.ram_gb:g})")
    if room.cores is not None and room.cores < 0:
        tripped.append(f"headroom cpu {room.cores:.1f} cores < 0 (at {fmt_load(sample.load, spec.cores, spec.threads)})")
    if not h.eligible:
        return "hot", (tripped + missing) or [h.reason]
    if missing:
        return None, missing
    if h.mem_gb is None or h.cores is None:            # unreachable: an eligible Headroom carries both
        return None, ["headroom unmeasured"]
    # scratch too, the same test as band_of() (Prism e4e9359966e3): a second job that fits RAM/CPU but not scratch
    # does not fit, so the published band must not say ok where the admission ledger says warm
    if h.mem_gb < fp.ram_gb or h.cores < fp.threads or (h.scratch_gb is not None and h.scratch_gb < fp.scratch_gb):
        scr = "" if h.scratch_gb is None else f" / {h.scratch_gb:.1f} GB scratch"
        scr_fp = "" if h.scratch_gb is None else f" / {fp.scratch_gb:g} GB scratch"
        return "warm", [f"room for one {consumer} job: headroom {h.mem_gb:.1f} GB / {h.cores:.1f} cores{scr} "
                        f"< 2 x {fp.ram_gb:g} GB / {fp.threads:g} threads{scr_fp}"]
    return "ok", [f"headroom {h.mem_gb:.1f} GB / {h.cores:.1f} cores"]


BAND_BASIS_READER, BAND_BASIS_ENV = "admission-band", "PLACEMENT_BAND_BASIS"


def band_basis(mode: Optional[str] = None, root=None) -> str:
    """Which formula names the published band (t_f64c6d34): "utilization" = the SAME admission.admit() the admitter
    runs (measured cpu_busy + the job's estimate + leases still inside their settle window; cores_reserve and
    procs_running are not read), "legacy" = the scorer's cores axis (cores x yield - cores_reserve - occupancy -
    reserved threads). ``mode`` (tests) decides outright. Else utilization only while config.yaml kanban.admission is
    utilization (the band names what the admitter does) AND the busy_basis kill switch for reader ``admission-band``
    (env PLACEMENT_BAND_BASIS, else fleet/allocation-policy.json busy_basis.admission-band) is cpu_busy (its default);
    ``load1`` there restores the legacy band. ``root`` reads that root's config.yaml and fleet/allocation-policy.json."""
    if mode is not None:
        return "utilization" if mode == "utilization" else "legacy"
    if admission_mode(Path(root) / CONFIG_REL if root is not None else None, root=root) != "utilization":
        return "legacy"
    try:
        if __package__:
            from . import busy_basis
        else:
            import busy_basis  # noqa: PLC0415
        # root omitted: BUSY_BASIS_POLICY, else fleet_root()'s (ALLOCATION_HOME) policy, never busy_basis's own
        # checkout (Prism a922d9125c6e); an explicit root reads that root's file, as before
        pol = (Path(root) / "fleet" / "allocation-policy.json" if root is not None else
               os.environ.get("BUSY_BASIS_POLICY") or fleet_root(root=root) / "fleet" / "allocation-policy.json")
        basis = busy_basis.basis(BAND_BASIS_READER, BAND_BASIS_ENV, pol)
    except ImportError:
        basis = os.environ.get(BAND_BASIS_ENV) or "cpu_busy"
    return "legacy" if basis == "load1" else "utilization"


def _band_class_rule(spec: HostSpec, sample: Sample, consumer: str, leases, *, now: Optional[float], root=None,
                     table: Optional["HostTable"] = None):
    """The check may_start() runs for ``consumer`` on this host, as a function of the job's estimate, or None while
    the class's kill switch (``<WORKLOAD>_UNIFIED_ADMIT=0``) keeps its old rule (admit(), which headroom() runs).
    Same sample row, limits, leases, ``root`` demand and priority as may_start() (Prism b22e585970ce).
    The switch is the ADMITTER's, as it published it under ``root`` (demand file ``unified``), never this process's
    env: the band runs in the placement collector, the admitter elsewhere (Prism 59574d3a240b). No fresh published
    mode = the switch's default (the one rule), the same answer unified() gives an admitter with the switch unset."""
    try:                             # noqa: PLC0415  (imported as may_start() does)
        from . import admission_demand as dmd
    except ImportError:
        import admission_demand as dmd
    workload = dmd.workload_of(consumer)
    if dmd.published_unified(workload, root=root, now=_now(now)) is False:
        return None
    names = {spec.name.lower(), *(a.lower() for a in spec.aliases)}
    # may_start() resolves demand ``hosts`` over the resource domain (domain_resolve); with the table this is the same
    # match, without it this host's own aliases are (Prism d26743a7e1e6)
    demand = dmd.read_demand(spec.name, root=root, now=_now(now),
                             resolve=domain_resolve(table, spec.name) if table is not None and spec.name in table.hosts
                             else (lambda h: spec.name if str(h).lower() in names else h))
    priority = dmd.load_priority(root=root)
    row, lim = _sample_row(spec, sample), _limits(spec)

    def verdict(need):
        return admission.admit_class(row, workload, need, leases, demand=demand, priority=priority, limits=lim,
                                     host=spec.name, now=_now(now))
    return verdict


def _band_utilization(spec: HostSpec, sample: Sample, fp: Footprint, *, consumer: str,
                      closed_when: Mapping[str, float], ctx: AdmitContext,
                      reserved: Optional[Footprint] = None, now: Optional[float] = None, root=None,
                      table: Optional["HostTable"] = None) -> tuple:
    """The band over the admitter's own verdict on the admitter's context: hot = it refuses one job of this class,
    warm = one fits but not two (the estimate AND the footprint doubled, so scratch is checked for two), ok = two fit.
    A measured refusal is hot even when another axis is unmeasured (admit() reports saturation before unmeasured).
    The 10-25 Studio read hot ("headroom cpu -12.0 cores", 24 runnable threads vs 24 - 10 reserve) at cpu_busy
    0.47 while the admitter, on this formula, admitted (t_f64c6d34). While the class runs the ONE rule
    (``<WORKLOAD>_UNIFIED_ADMIT`` not 0) the admitter is may_start(): admission.admit_class() with the fleet line and
    the queued demand of every higher class (read from ``root``), so a host held back for Prism reads hot, not ok
    (Prism b22e585970ce)."""
    names = {spec.name.lower(), *(a.lower() for a in spec.aliases)}
    leases = [le if le.host == spec.name or le.host.lower() not in names else dataclasses.replace(le, host=spec.name)
              for le in ctx.leases]          # a ledger row booked under an alias is this host's (as table.resolve)
    need = ctx.need(spec.name)
    # the ledger's scratch, as admit() passes it in ``reserved`` (utilization headroom reads only scratch from it;
    # cpu/ram ride as leases, so they are never booked twice; Prism c52539c7304c)
    held_scr = ctx.scratch_for(names)
    if held_scr > 0:
        reserved = (dataclasses.replace(reserved, scratch_gb=reserved.scratch_gb + held_scr) if reserved
                    else Footprint(ram_gb=0.0, threads=0.0, scratch_gb=held_scr))
    busy = f"cpu_busy {sample.cpu_busy:g}" if _num(sample.cpu_busy) else "cpu_busy ?"
    one = headroom(spec, sample, fp, consumer=consumer, closed_when=closed_when, mode="utilization", need=need,
                   leases=leases, reserved=reserved, now=_now(now))
    rule = _band_class_rule(spec, sample, consumer, leases, now=now, root=root, table=table)
    v1 = rule(need) if rule else None
    if v1 is not None and not v1.ok and not v1.reason.startswith("unmeasured"):
        return "hot", [f"{v1.reason} ({busy}, utilization, admit_class)"]
    if not one.eligible:
        if one.reason.startswith("closed:unmeasured") or one.reason.startswith("closed:stale"):
            return None, [one.reason]
        return "hot", [f"{one.reason} ({busy}, utilization)"]
    two = headroom(spec, sample, fp.plus(fp), consumer=consumer, closed_when=closed_when, mode="utilization",
                   need=need.plus(need), leases=leases, reserved=reserved, now=_now(now))
    room = f"headroom {one.mem_gb:.1f} GB / {one.cores:.1f} cpus after one job ({busy}, utilization)"
    if v1 is not None and not v1.ok:                 # the class rule cannot measure an axis: unknown, as headroom()
        return None, [f"closed:{v1.reason}"]
    v2 = rule(need.plus(need)) if rule else None
    if v2 is not None and not v2.ok:
        return "warm", [f"room for one {consumer} job, not two: {v2.reason} ({busy}, utilization, admit_class)"]
    if not two.eligible:
        return "warm", [f"room for one {consumer} job: {room}"]
    return "ok", [room]


def bands_from_pressure(table: HostTable, doc: Mapping, *, now: float,
                        consumers: Optional[Iterable[str]] = None, home=None, root: Optional[Path] = None) -> Dict[str, dict]:
    """{host: {"band": {consumer: band}, "reason": {consumer: "a; b"}}} for every host row of a fleet-pressure.json
    document that the table knows, over the table's footprints (or ``consumers``). Same sample read and the same
    staleness rule as choose(), so a published band can never say ok where choose() would refuse. ``home`` (default
    fleet_root()) is the collection's root: its mode, kill switch and ledgers name the band (Prism 241f9c71263b)."""
    if root is not None:
        if home is not None and Path(home) != Path(root):
            raise PlacementError("home and root disagree")
        home = root
    samples = samples_from_pressure(doc, now=now)
    stale = float(doc["stale_after_s"]) if _num(doc.get("stale_after_s")) else DEFAULT_STALE_AFTER_S
    names = [c for c in (consumers or table.footprints) if c in table.footprints]
    out: Dict[str, dict] = {}
    # the admitter's context once per consumer (one ledger + history read per document, not per host)
    ctxs = ({c: admit_context(c, table.footprint(c), now=now, table=table, root=home) for c in names}
            if band_basis(root=home) == "utilization" else {})
    for key, s in samples.items():
        hid = table.resolve(key)
        if hid is None:
            continue
        spec, row = table.hosts[hid], {"band": {}, "reason": {}}
        s = sample_for(table, samples, hid) if spec.machine else s   # never an older mirror (901e6ec92ac9)
        for c in names:
            # unfolded: band() folds it over hid's domain itself and reads it raw for the guest's VM cap (0b6cf97fb659)
            ctx = ctxs.get(c)
            b, why = band(spec, s, table.footprint(c), consumer=c, closed_when=table.closed_when, now=now,
                          ctx=ctx, root=home, stale_after_s=stale, table=table)
            row["band"][c], row["reason"][c] = b, "; ".join(why)
        out[key] = row
    return out


@dataclasses.dataclass(frozen=True)
class Job:
    """Per-job overrides (layer 3). Every field optional; an override naming a host that is not eligible is
    ignored (the gate always wins) and the fallthrough is recorded in Decision.rule."""
    affinity: Optional[str] = None      # the work lives there (files, running service, GPU)
    continuity: Optional[str] = None    # the previous run of this card ran there (warm workspace/caches)
    priority: Optional[int] = None      # 0/1 = may claim the fastest eligible core class
    core_class: Optional[str] = None    # "fast" (highest single-core clock) | "wide" (most threads) | None
    footprint: Optional[Mapping] = None  # overrides the class default (card/body ``footprint:`` line)
    profile: Optional[str] = None        # picks the consumer's per-profile class when the table has one (t_edc220cc)
    job_class: Optional[str] = None      # utilization: the measured class (e.g. kanban-worker-pytest-heavy)
    gpu: Optional[str] = None            # the UUID of the card the job will use (edit_gpu_refusal, t_e8cdb5f4)


_FOOTPRINT_LINE = re.compile(r"^[ \t>*-]*footprint\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def footprint_from_text(text: Optional[str]) -> Optional[Dict[str, object]]:
    """The ``footprint: ram_gb=8 threads=4 scratch_gb=20 gpu_mb=0`` line of a card/body, or None. Values that are
    not numbers are kept as given so ``HostTable.footprint()`` REFUSES them (a typo never silently means the
    default); an unknown key is refused the same way."""
    if not isinstance(text, str):
        return None
    m = _FOOTPRINT_LINE.search(text)
    if not m:
        return None
    out: Dict[str, object] = {}
    for tok in m.group(1).replace(",", " ").split():
        k, sep, v = tok.partition("=")
        if not sep:
            out[tok] = None
            continue
        try:
            out[k.strip().lower()] = float(v)
        except ValueError:
            out[k.strip().lower()] = v
    return out or None


def band_of(row: "Headroom", fp: Footprint) -> Optional[str]:
    """A decision row's band, the same names as band(): hot = measured and refused (no headroom, or a closed_when
    axis tripped), warm = admits this footprint only, ok = room for one more, None = unknown / not a pressure
    verdict (stale, absent, unmeasured, excluded, at ceiling)."""
    if not row.eligible:
        r = row.reason or ""
        return "hot" if r.startswith("no_headroom") or (r.startswith("closed:") and " >= " in r) else None
    if row.mem_gb is None or row.cores is None:
        return None
    roomy = row.mem_gb >= fp.ram_gb and row.cores >= fp.threads \
        and (row.scratch_gb is None or row.scratch_gb >= fp.scratch_gb)
    return "ok" if roomy else "warm"


@dataclasses.dataclass
class Decision:
    host: Optional[str]
    reason: str                              # "" on a pick; all_closed | no_headroom | no_candidates
    rows: List[Headroom]
    consumer: str
    footprint: Footprint
    kept_previous: bool = False
    rule: str = ""                           # which layer picked: affinity | continuity | priority | core_class:<c> | default_first | headroom
    scorer: str = DEFAULT_SCORER             # which scorer produced it (v2 adds denominators to as_row)
    mode: str = ""                           # admission mode that decided it (legacy | utilization; t_f73c65a8)
    # t_ec66068c, under admission_rule shadow: the same decision by the phase rule, computed when called (allocd's record)
    phase_twin: Optional[Callable] = dataclasses.field(default=None, repr=False, compare=False)

    def lines(self, table: HostTable) -> List[str]:
        # a candidate that is not in the table (rows reason `closed:not in config/fleet-hosts.json`) has no spec: name
        # it, never KeyError (t_e2d546db: test-gate on a pool host crashed here on 'ci' with a table lacking it)
        return [r.line(table.hosts[r.host]) if r.host in table.hosts else f"{r.host} {r.reason or 'not in the table'}"
                for r in self.rows]

    def summary(self, table: HostTable) -> str:
        head = (f"pick {self.host} by {self.rule}" + (" (kept, within margin)" if self.kept_previous else "")) \
            if self.host else f"refuse: {self.reason}"
        return f"{head} for {self.consumer} footprint {self.footprint.ram_gb:g} GB / {self.footprint.threads:g} threads; " \
               + "; ".join(self.lines(table))

    def as_row(self) -> dict:
        row = {"picked": self.host, "why": self.reason or None, "rule": self.rule or None, "kept_previous": self.kept_previous,
               "consumer": self.consumer, "footprint": dataclasses.asdict(self.footprint),
               "hosts": {r.host: {"eligible": r.eligible, "reason": r.reason or None, "load": r.load,
                                  "band": band_of(r, self.footprint),
                                  "memavail_gb": r.mem_available_gb,
                                  "reserved_gb": r.reserved_gb, "reserved_threads": r.reserved_threads,
                                  "headroom_gb": None if r.mem_gb is None else round(r.mem_gb, 1),
                                  "headroom_cores": None if r.cores is None else round(r.cores, 1),
                                  "score": None if not r.eligible else round(r.score, 4), "binding": r.binding or None}
                         for r in self.rows}}
        for r in self.rows:
            # utilization mode: the cpu_busy the PSI busy-floor exemption read, so a grader can prove it (t_5a9f9e88)
            if r.cpu_busy is not None:
                row["hosts"][r.host]["cpu_busy"] = r.cpu_busy
            # the points score's terms on every host it scored (t_b01ab307); score above is then the points score
            if r.used is not None:
                row["hosts"][r.host].update({"used": round(r.used, 4), "cost": round(r.cost, 4),
                                             "points": r.points, "bonus": r.bonus})
        if self.scorer == "v2":
            # v2 denominators on every host row (doctrine rule 2); a v1 row stays byte for byte what it was
            row["scorer"] = "v2"
            for r in self.rows:
                row["hosts"][r.host].update({
                    "occupancy": None if r.occupancy is None else round(r.occupancy, 2),
                    "occupancy_src": r.occupancy_src or None,
                    "capacity": None if r.capacity is None else round(r.capacity, 2),
                    "psi_cpu_some10": r.psi_cpu_some10, "psi_cpu_some60": r.psi_cpu_some60,
                    "fraction": None if r.fraction is None else round(r.fraction, 4), "alpha": r.alpha})
        return row


def _phase_twin(leases: Iterable["admission.Lease"], decide: Callable) -> Optional[Callable]:
    """``decide`` over ``leases`` by the phase rule, to be called later; None when that rule charges them no differently."""
    if not any(le.phase_from is not None and not le.by_phase for le in leases):
        return None
    return lambda: decide(admission.phase_leases(leases))


def choose(table: HostTable, consumer: str, samples: Mapping[str, Optional[Sample]], *,
           candidates: Optional[Iterable[str]] = None, footprint: Optional[Mapping] = None,
           previous: Optional[str] = None, margin: float = DEFAULT_MARGIN,
           exclusions: Optional[Mapping[str, str]] = None, job: Optional[Job] = None,
           reservations: Optional[Mapping[str, Footprint]] = None,
           require_axes: Iterable[str] = REQUIRED_AXES, exclusions_path=None, now: Optional[float] = None,
           admitted: Optional[Mapping[str, float]] = None, stale_after_s: Optional[float] = DEFAULT_STALE_AFTER_S,
           mode: Optional[str] = None, leases: Optional[Iterable["admission.Lease"]] = None,
           history: Optional[List[dict]] = None,
           root: Optional[Path] = None, pin: Optional[str] = None) -> Decision:
    """The three layers over ``candidates`` (default: every host in the table).

    ``pin`` (FAB-X1, t_ea5cc359; None = the path before): that host or nothing, in the order capability, pin,
    previous, free choice. A pin outside ``candidates``, or against the job's ``affinity``, is refused
    (``pin_not_capable``); a pinned host an operator excluded is refused with "<host> is excluded until <time>
    (<reason>). Pin not set."; a pinned host closed for any other reason is ``pin_host_closed`` (the caller waits).
    A pin never falls back to another host.

    1. gate: a candidate with no sample, a stale/absent one, an unmeasured axis, a tripped closed_when axis,
       not eligible, a positive ceiling already reached by ``admitted`` live admissions of this consumer,
       an exclusion row, or headroom < 0 on either axis is NOT eligible. No eligible host = REFUSE
       (host None): the caller queues, never spills.
    2. default: ``job`` overrides first (affinity, continuity, priority, core_class; only an ELIGIBLE host
       is ever taken, so the gate always wins); else ``table.default_first`` while its load is at or under
       ``saturate_to`` x physical cores; else the most headroom. ``previous`` (the last pick) is kept while
       the best other host does not beat it by ``margin`` of capacity (hysteresis; headroom layer only).
    ``stale_after_s`` (default 60 s) re-checks every sample's age against ``now`` at decision time (Prism fda1ea43);
    pass None only when the caller has just produced the samples itself and vouches for their freshness.
    ``mode`` (default: config.yaml ``kanban.admission``, legacy when unset) "utilization" gates every host with
    admission.admit(): the job's estimate is work_estimate.estimate() for its class on that host (p90 of the last
    runs in ``history``, default the class-usage ledger; the declared footprint is the seed), and ``leases``
    (default: the reservation ledger's live rows) stand in for counts until the sample shows them.
    """
    stale_after_s = _stale_after(stale_after_s)
    fp = table.footprint(consumer, footprint if footprint is not None else (job.footprint if job else None),
                         profile=job.profile if job else None)
    candidates = list(candidates) if candidates is not None else None
    names = candidates if candidates is not None else list(table.hosts)
    pin_id, pin_refusal, names = _pin_scope(table, pin, names, job)
    folded: Dict[str, Optional[Sample]] = {}
    for k, v in samples.items():
        hid = table.resolve(k)
        if hid is not None and (hid not in folded or folded[hid] is None):
            folded[hid] = v
    for hid in table.hosts:                       # a guest reads its machine's sample (t_59943ed5), its
        if table.hosts[hid].machine:              # mirror only when as new (sample_for; Prism 901e6ec92ac9)
            folded[hid] = sample_for(table, samples, hid)
    now = _now(now)
    mode = admission_mode(root=root) if mode is None else mode     # after the input checks: a refused call reads nothing
    require_axes = tuple(require_axes)   # a generator would be exhausted by the first candidate (Prism P1 16d4270a)
    # the caller's map (an empty reason still excludes, Prism 95afdab6); B5-P3 (t_00664b58): exclusions_path is
    # ignored, an operator exclusion is an fwa hold (read below)
    excl = caller_exclusions(table, extra=exclusions)
    memo = _fwa_memo()                            # FWA §5.3: an fwa hold closes the host (I4)
    for hid in table.hosts:
        held = fwa_hold(hid, consumer, now=now, root=root, memo=memo)
        if held:
            excl.setdefault(hid, f"fwa {held}")
    excl = {**agent_pause_exclusion(table, consumer, now=now, root=root), **excl}   # FAB-X1: the Studio exclude
    resv: Dict[str, Footprint] = {}
    for k, v in (reservations or {}).items():      # aliases of one host SUM, never overwrite (Prism P1 8b7fd838)
        hid = table.resolve(k) or k
        prev = resv.get(hid)
        resv[hid] = prev.plus(v) if prev else v
    used: Dict[str, float] = {}
    for k, v in (admitted or {}).items():             # per-consumer live admissions, aliases summed likewise
        hid = table.resolve(k) or k
        used[hid] = used.get(hid, 0.0) + float(v)
    util = mode == "utilization"
    # leases replace ``reservations`` for cpu/ram on the utilization path (a lease ages out of the count once the
    # sample shows its job); both paths read every host-attributed input through ONE per-host fold (for_host)
    ctx = (admit_context(consumer, fp, now=now, job=job, history=history, leases=leases, table=table, root=root) if util
           else AdmitContext("", need_of(fp), (), _legacy_leases(leases, None, table, now, root)))
    ctx = dataclasses.replace(ctx, reservations=tuple(resv.items()))
    rows: List[Headroom] = []
    seen = set()
    for n in names:
        hid = table.resolve(n)
        if hid is None:
            rows.append(Headroom(host=str(n), eligible=False, reason="closed:not in config/fleet-hosts.json"))
            continue
        if hid in seen:
            continue
        seen.add(hid)
        hc = ctx.for_host(table, hid)
        need = hc.need(hid) if util else ctx.seed
        shut = excl.get(hid) or edit_gpu_refusal(table, hid, ctx.leases, need, fp, job)
        if util:
            rows.append(headroom(table.hosts[hid], folded.get(hid), fp, consumer=consumer,
                                 closed_when=table.closed_when, excluded=shut, reserved=hc.reserved_on(hid),
                                 require_axes=require_axes, admitted=used.get(hid, 0.0), now=now,
                                 stale_after_s=stale_after_s, mode="utilization",
                                 need=need,
                                 leases=hc.leases, root=root))
        else:
            rows.append(headroom(table.hosts[hid], folded.get(hid), fp, consumer=consumer,
                                 closed_when=table.closed_when, excluded=shut,
                                 reserved=_with_edit_hold(hc.reserved_on(hid), hc.leases, hid, folded.get(hid)),
                                 require_axes=require_axes, admitted=used.get(hid, 0.0),
                                 now=now, stale_after_s=stale_after_s, root=root))
    eligible = [r for r in rows if r.eligible]
    # speed enters the CHOICE on both paths (R2c, D2; FWA F1 t_d456e9cd): under utilization the fraction is
    # admission.score()'s binding fraction, under legacy the v2 headroom fraction
    v2 = table.scorer == "v2"

    def done(d: Decision) -> Decision:
        d.scorer, d.mode = table.scorer, mode
        d.phase_twin = _phase_twin(ctx.leases if util else (), lambda leases: choose(
            table, consumer, samples, candidates=candidates, footprint=footprint, previous=previous, margin=margin,
            exclusions=exclusions, job=job, reservations=reservations, require_axes=require_axes, now=now,
            admitted=admitted, stale_after_s=stale_after_s, mode=mode, leases=leases, history=history, root=root, pin=pin))
        return d if pin is None else _pin_verdict(d, table, pin_id, pin_refusal, pin_id in excl, now, root)
    if not rows:
        return done(Decision(None, "no_candidates", rows, consumer, fp))
    if not eligible:
        why = "no_headroom" if any(r.reason.startswith("no_headroom") for r in rows) else "all_closed"
        if util:    # no host can EVER admit this need: say so by name, never a bare all_closed (Prism 1ea08e48d747)
            why = resource_fit_refusal(ctx.job_class, consumer, rows, table, folded) or why
        return done(Decision(None, why, rows, consumer, fp))
    by_id = {r.host: r for r in eligible}
    job = job or Job()
    if v2:
        # speed enters the CHOICE, never the gate: score = headroom_fraction x st_speed^alpha (R2c, D2)
        alpha = speed_alpha(job)
        for r in eligible:
            r.alpha = alpha
            r.score = r.fraction * (table.hosts[r.host].st_speed ** alpha)

    def pick(row: Headroom, rule: str, kept: bool = False) -> Decision:
        return done(Decision(row.host, "", rows, consumer, fp, kept_previous=kept, rule=rule))

    if table.points.on(consumer):
        # the points score replaces layers 3-5 for this consumer (t_b01ab307); affinity and core_class wide stay
        # overrides, continuity is one only under ``continuity: override``. yields_overrides is not consulted.
        return _choose_points(table, eligible, by_id, job, fp, previous, pick,
                              lambda why: done(Decision(None, why, rows, consumer, fp)))

    # layer 3: per-job overrides (an ineligible target falls through; the gate always wins). A yields_overrides host
    # (a laptop) never wins by continuity or the fast pick while an unflagged host is eligible (Ace msg
    # 1573943702118998158, t_6388e879: lower the MacBook's priority); affinity still wins anywhere
    unflagged = [r for r in eligible if not table.hosts[r.host].yields_overrides]
    for field in ("affinity", "continuity"):
        want = table.resolve(getattr(job, field) or "")
        if want and want in by_id and not (field == "continuity" and unflagged
                                           and table.hosts[want].yields_overrides):
            return pick(by_id[want], field)
    core_class = job.core_class or ("fast" if job.priority is not None and job.priority <= 1 else None)
    if core_class == "fast":
        rule = "priority" if job.core_class is None else "core_class:fast"
        fast = unflagged or eligible
        if v2 and any(table.hosts[r.host].st_speed_src == "measured" for r in fast):
            # measured st_speed replaces the lscpu clock as the FIRST key (F5); until R2b measures, the clock rule stands
            speed = (lambda r: table.hosts[r.host].st_speed) if table.fast_pick == "speed" else (lambda r: 0.0)
            return pick(max(fast, key=lambda r: (speed(r), r.score, table.hosts[r.host].clock_mhz, r.host)), rule)
        best = max(fast, key=lambda r: (table.hosts[r.host].clock_mhz, r.score, r.host))
        return pick(best, rule)
    if core_class == "wide":
        best = max(eligible, key=lambda r: (table.hosts[r.host].threads, r.score, r.host))
        return pick(best, "core_class:wide")
    # layer 2: saturate the default-first host while it is comfortable
    df = table.default_first
    if df and df in by_id:
        spec, row = table.hosts[df], by_id[df]
        # pending admissions count against the ceiling (Prism prism-router#511 838b2eb6); v2 measures the ceiling in
        # runnable work against cores x mt_yield, v1 in load against physical cores
        if util:
            # utilization: "comfortable" = measured busy CPUs + leases + this job <= saturate_to x physical cores
            smp = folded.get(df)
            busy = float(smp.cpu_busy) * float(smp.ncpu) if smp and _num(smp.cpu_busy) and _num(smp.ncpu) else None
            if busy is not None and busy + row.reserved_threads + (row.need.cpus if row.need else fp.threads) \
                    <= table.saturate_to * spec.cores:
                return pick(row, "default_first")
        elif v2:
            if row.occupancy is not None and row.occupancy + row.reserved_threads + fp.threads \
                    <= table.saturate_to * spec.cpu_capacity:
                return pick(row, "default_first")
        elif row.load is not None and row.load + row.reserved_threads + fp.threads <= table.saturate_to * spec.cores:
            return pick(row, "default_first")
    # then the most headroom among normal-preference hosts; a low-preference host (the Studio) only when none
    # of them has headroom (Ace 18:1x: "prioritize them lower unless there's a good reason")
    normal = [r for r in eligible if table.hosts[r.host].default_preference != "low"]
    pool = normal or eligible
    best = max(pool, key=lambda r: (r.score, r.host))
    prev_id = table.resolve(previous) if previous else None
    if prev_id and prev_id != best.host and prev_id in by_id and best.score - by_id[prev_id].score < margin \
            and table.hosts[prev_id].default_preference == table.hosts[best.host].default_preference:
        return pick(by_id[prev_id], "headroom", kept=True)
    return pick(best, "headroom" if normal else "headroom:low-preference")


def points_used(r: Headroom, spec: HostSpec, fp: Footprint) -> float:
    """The points score's ``used`` for one open host: cpu_busy + (lease threads + this job's threads) / host threads,
    clamped to 0..POINTS_USED_MAX. CPU only. cpu_busy is the sample's (utilization mode); a legacy-mode row has none,
    so the gate's load (the larger of load1 and load5) / threads stands in, the same figure the legacy gate reads.
    This job's threads: its estimate on this host (utilization), else the footprint. An unmeasured host (no
    cpu_busy AND no load) is never read as idle: it returns POINTS_USED_MAX, so the score
    does not depend on the gate having closed it."""
    thr = float(spec.threads) if spec.threads else 1.0
    if not _num(r.cpu_busy) and not _num(r.load):
        return POINTS_USED_MAX
    busy = r.cpu_busy if _num(r.cpu_busy) else float(r.load) / thr
    mine = float(r.need.cpus) if r.need is not None else float(fp.threads)
    return min(max(busy + (float(r.reserved_threads or 0.0) + mine) / thr, 0.0), POINTS_USED_MAX)


def _choose_points(table: HostTable, eligible: List[Headroom], by_id: Dict[str, Headroom], job: "Job",
                   fp: Footprint, previous: Optional[str], pick, refuse) -> Decision:
    """Layers 3-5 under the points score (t_b01ab307). ``eligible`` = the hosts the gate left open."""
    dials = table.points
    pool = eligible
    if job.core_class == "fast-only":
        # the restriction binds every target, overrides included: a non-fast affinity/continuity host falls through
        pool = [r for r in eligible if table.hosts[r.host].fast_core]
        if not pool:
            return refuse("no_fast_core: core_class fast-only and no fast_core host is open")
    in_pool = {r.host: r for r in pool}
    want = table.resolve(job.affinity or "")
    if want and want in in_pool:
        return pick(in_pool[want], "affinity")
    cont = table.resolve(job.continuity or "")
    if dials.continuity == "override" and cont and cont in in_pool:
        return pick(in_pool[cont], "continuity")
    if job.core_class == "wide":
        return pick(max(eligible, key=lambda r: (table.hosts[r.host].threads, r.score, r.host)), "core_class:wide")
    bonus: Dict[str, tuple] = {}
    for r in pool:
        spec = table.hosts[r.host]
        bc = dials.bonus_continuity if dials.continuity == "bonus" and r.host == cont else 0.0
        bf = dials.bonus_fast_core if job.core_class == "fast" and spec.fast_core else 0.0
        u = points_used(r, spec, fp)
        r.used, r.cost, r.points, r.bonus = u, POINTS_COST_K * u / (1.0 - u), spec.points, bc + bf
        r.score, r.alpha = spec.points + bc + bf - r.cost, None
        bonus[r.host] = (bc, bf)

    def best(minus: int = -1) -> Headroom:
        # highest score; a tie goes to more points, then the host id (lexically first)
        return min(pool, key=lambda r: (-(r.score - (bonus[r.host][minus] if minus >= 0 else 0.0)),
                                        -table.hosts[r.host].points, r.host))
    win = best()
    prev_id = table.resolve(previous) if previous else None
    if prev_id and prev_id != win.host and prev_id in bonus and win.score - by_id[prev_id].score < dials.keep_margin:
        return pick(by_id[prev_id], "points", kept=True)
    rule = "points:continuity" if best(0).host != win.host else "points:fast" if best(1).host != win.host else "points"
    return pick(win, rule)



# ── utilization admission: kill switch, classes, leases, measured usage (t_da6f84f7) ─────────────
_MODE_CACHE: Dict[str, tuple] = {}
_ADMISSION_LINE = re.compile(r"^([ \t]+)admission:[ \t]*['\"]?([A-Za-z_-]*)['\"]?[ \t]*(?:#.*)?$")
_KEY_LINE = re.compile(r"^([ \t]+)[^ \t#]")
_FLOW_KANBAN = re.compile(r"^kanban:[ \t]*\{(.*)\}[ \t]*(?:#.*)?$")
_FLOW_ADMISSION = re.compile(r"(?:^|,)[ \t]*admission:[ \t]*['\"]?([A-Za-z_-]*)['\"]?[ \t]*(?:,|$)")


def _parse_admission(text: str, source: str = "config.yaml") -> str:
    """``kanban.admission`` from config.yaml text. PyYAML when importable (the same parse the other config readers
    do); else a stdlib reader of the top-level ``kanban:`` mapping's DIRECT child at whatever indent the mapping uses,
    and of the flow form ``kanban: {admission: x}`` (Prism 7ca95688be5a / 39c7eb0a3015). A file that does not parse
    reads legacy and says so on stderr (once per file version: admission_mode caches the verdict)."""
    try:
        import yaml  # noqa: PLC0415  (optional: launchd hooks run /usr/bin/python3 without it)
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            sys.stderr.write(f"placement: kanban.admission reads legacy: {source} does not parse ({first})\n")
            return "legacy"
        kb = doc.get("kanban") if isinstance(doc, dict) else None
        v = kb.get("admission") if isinstance(kb, dict) else None
        return v if isinstance(v, str) and v in ADMISSION_MODES else "legacy"
    inside, child = False, None
    for ln in text.splitlines():
        if ln and not ln[0].isspace() and not ln.startswith("#"):
            fm = _FLOW_KANBAN.match(ln)
            if fm:
                am = _FLOW_ADMISSION.search(fm.group(1))
                return am.group(1) if am and am.group(1) in ADMISSION_MODES else "legacy"
            inside, child = ln.split("#", 1)[0].rstrip() == "kanban:", None
            continue
        if not inside:
            continue
        km = _KEY_LINE.match(ln)
        if not km:
            continue
        if child is None:
            child = km.group(1)           # the first key fixes the mapping's direct-child indent
        m = _ADMISSION_LINE.match(ln)
        if m and m.group(1) == child:
            return m.group(2) if m.group(2) in ADMISSION_MODES else "legacy"
    return "legacy"


def admission_mode(path=None, *, root: Optional[Path] = None) -> str:
    """``kanban.admission`` of config.yaml: "utilization" or "legacy" (the default; absent, unreadable or any other
    value = legacy, so the kill switch fails to today's path). Read per call, cached on (mtime, size)."""
    p = Path(path) if path is not None else fleet_root(root=root) / CONFIG_REL
    try:
        st = p.stat()
    except OSError:
        return "legacy"
    key, sig = str(p), (st.st_mtime_ns, st.st_size)
    hit = _MODE_CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        mode = _parse_admission(p.read_text(encoding="utf-8"), str(p))
    except ValueError as exc:   # undecodable bytes: a parse failure, as loud as a YAMLError (t_bc197d33)
        sys.stderr.write(f"placement: kanban.admission reads legacy: {p} does not parse ({exc})\n")
        mode = "legacy"
    except OSError:
        mode = "legacy"
    _MODE_CACHE[key] = (sig, mode)
    return mode


# ── which rule charges a booked job the sample cannot show yet (t_ec66068c, ontology D6-19) ───────────────────────
# fleet/allocation-policy.json `admission_rule`, read per call. age: by the time since it was booked. phase: by what it
# has done (admission.counted_from). shadow: age decides, and allocd records where phase would have answered differently.
ADMISSION_RULE_KEY = "admission_rule"
ADMISSION_RULES = ("age", "shadow", "phase")
#: Leaving age moves where every worker, CI job and review runs, with no restart, and is the operator's decision on this
#: card. A policy that names another rule without ``_admission_rule_set_by: "<rule>: <card> ..."`` is an error: read as age.
ADMISSION_RULE_CARD = "t_8da20276"
#: What a card's own ask names: ``<card>`` or ``<card>#<nonce>`` (hermes-agent kanban_headroom.admission_key).
CARD_ASK = re.compile(r"(t_[0-9a-f]+)(?:#[0-9a-f]{12})?")
#: The launchers that call /started: {consumer: the job ids of their capacity rows}. Every other row keeps the age rule,
#: or it would be charged in full for as long as it lives. Today: the kanban dispatcher (hermes-agent
#: kanban_headroom.report_started). Delegated children (``delegate:<id>#<nonce>``) and the Studio's scheduled jobs book as
#: ``kanban`` too and never report: t_8da20276 counted 309 and 1,755 such rows in 12 h, none of them started.
STARTS_REPORTED = {"kanban": CARD_ASK}
#: t_ed30bf76: a row booked longer ago than this whose start was never reported is charged nothing by the phase rule,
#: however long a settle window is (t_a1126831). Its asker died or its report was lost (15 such rows in 32 h); the
#: slowest start seen took 38 s.
NOT_STARTED_MAX_S = 300.0
_RULE_CACHE: Dict[str, tuple] = {}


def admission_rule_errors(policy: Mapping) -> List[str]:
    v = policy.get(ADMISSION_RULE_KEY, "age")
    if v not in ADMISSION_RULES:
        return [f"{ADMISSION_RULE_KEY} must be one of {', '.join(ADMISSION_RULES)}, not {v!r}"]
    signed = f"{v}: {ADMISSION_RULE_CARD}"
    if v == "age" or str(policy.get("_admission_rule_set_by", "")).startswith(signed):
        return []
    return [f"{ADMISSION_RULE_KEY} {v!r} is the operator's step on {ADMISSION_RULE_CARD}: it needs "
            f'"_admission_rule_set_by": "{signed} <who, when>" beside it']


def admission_rule(*, root: Optional[Path] = None) -> str:
    """The rule in force: "age" for a policy that is absent, unreadable or names no known rule (said once per file
    version), or one that nobody signed. Cached on (mtime, size)."""
    try:
        p = fleet_root(root=root) / "fleet" / "allocation-policy.json"
        st = p.stat()
    except (OSError, RuntimeError):      # RuntimeError: roots.RootRequired, an installed copy that was given no root
        return "age"
    key, sig = str(p), (st.st_mtime_ns, st.st_size)
    hit = _RULE_CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        errs = admission_rule_errors(doc) if isinstance(doc, dict) else ["not an object"]
    except (OSError, ValueError) as exc:
        errs = [f"unreadable: {exc}"]
    rule = "age" if errs else doc.get(ADMISSION_RULE_KEY, "age")
    if errs:
        sys.stderr.write(f"placement: {p}: {errs[0]}; read as age\n")
    _RULE_CACHE[key] = (sig, rule)
    return rule


def reports_starts(row: Mapping) -> bool:
    """The launcher of this ledger row (or of its journal line) says when its job starts. The start door is asked only by
    the dispatcher, under the unit's name, so a ``start`` row needs no job id. ``consumer`` may be a door identity
    (``<workload>@<host>``)."""
    asks, kind = STARTS_REPORTED.get(row["consumer"].split("@", 1)[0]), row_kind(row)
    return asks is not None and (kind == "start" or kind == "capacity" and bool(asks.fullmatch(str(row.get("job_id")))))


def _phase_from(row: Mapping, now: float) -> Optional[float]:
    """admission.Lease.phase_from of a capacity or start row. A row that names no phase (written by an older copy) or
    whose launcher reports no starts: None. One that has waited NOT_STARTED_MAX_S for a start: -inf, long settled."""
    if "phase" not in row or not reports_starts(row):
        return None
    if row["phase"] != "started":
        return -math.inf if _num(row.get("at")) and now - row["at"] > NOT_STARTED_MAX_S else math.inf
    return float(row["phase_at"]) if _num(row.get("phase_at")) else None


def class_usage_path(path=None, *, root: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else fleet_root(root=root) / CLASS_USAGE_REL


def job_class_for(consumer: str, job: Optional["Job"] = None) -> str:
    """The measured class a job's estimate is keyed on (work_estimate.job_class): Job.job_class, else the consumer's
    class, per profile for a kanban-family job that names one."""
    return work_estimate.job_class(consumer, explicit=job.job_class if job is not None else None,
                                   profile=job.profile if job is not None else None)


def held_leases(extra: Mapping[str, Footprint], table: Optional[HostTable] = None) -> List["admission.Lease"]:
    """A caller's held-back footprints (allocd's P0 reserve) as leases that never settle into the sample."""
    return [admission.Lease(host=(table.resolve(k) or k) if table else k, job_class="_held", need=need_of(v),
                            at=float("inf")) for k, v in (extra or {}).items()]


def ledger_leases(path=None, *, now: Optional[float] = None, table: Optional[HostTable] = None, root: Optional[Path] = None) -> List["admission.Lease"]:
    """Every LIVE reservation row as an admission.Lease (host canonical with ``table``): admission.admit() counts
    only those younger than the sample (``live_leases``), so a running job is never booked twice."""
    now = _now(now)
    out, rule = [], admission_rule(root=root)
    for row in _read_ledger(reservations_path(path, root=root))["rows"]:
        if not _row_live(row, now):
            continue
        host = (table.resolve(row["host"]) or row["host"]) if table else row["host"]
        if _is_edit_row(row):
            out.append(_edit_lease(row, host, table))
            continue
        need = admission.Estimate(cpus=float(row["threads"]), ram_gb=float(row["ram_gb"]),
                                  gpu_mib=float(row.get("gpu_mb") or 0.0), source="lease")
        out.append(admission.Lease(host=host, job_class=str(row.get("job_class") or job_class_for(row["consumer"])), need=need,
                                   at=float(row["at"]) if _num(row.get("at")) else float("inf"),
                                   job_id=row.get("job_id"), consumer=row["consumer"], unit_id=row_unit_id(row),
                                   phase_from=None if rule == "age" else _phase_from(row, now), by_phase=rule == "phase",
                                   **_commit_fields(row),
                                   **_growth_fields(row)))
    return out


# ── the video-editing reservation (t_e8cdb5f4; owner ruling 2026-12-23, Discord 1585298650634920148) ───────────────
# While someone edits on a GPU box, a share of it (hosts.<id>.video_edit) is held as ONE row of this same ledger. It is
# a lease that never settles (at = inf, as held_leases) and is charged what editing is NOT using yet: Resolve's own CPU
# and memory are already in the host's sample. RAM nets through admission.commit_balance, as a VM commitment's does.
# So every door that reads the ledger places new work against the rest of the host; running jobs are never touched.
# The row ends by /release, by its time limit, or EDIT_TTL_S after its keeper (scripts/video-edit-hold.py) goes silent.
def _is_edit_row(row: Mapping) -> bool:
    return row.get("consumer") == EDIT_CLASS and row.get("job_class") == EDIT_CLASS and _num(row.get("limit"))


def edit_lease(host: str, cpus: float, ram_gb: float, *, used=(), holder=None) -> "admission.Lease":
    """``used`` = [[at, cpus, ram_gb], ...], the keeper's readings, credited against each sample by admission."""
    return admission.Lease(host=host, job_class=EDIT_CLASS, at=float("inf"), job_id=holder, consumer=EDIT_CLASS,
                           need=admission.Estimate(cpus=cpus, ram_gb=ram_gb, source="reservation"),
                           commit_gb=ram_gb, resident=tuple((at, gb) for at, _, gb in used),
                           cpu_seen=tuple((at, c) for at, c, _ in used))


def _edit_lease(row: Mapping, host: str, table: Optional[HostTable]) -> "admission.Lease":
    """A live row's lease. Switched off, it still answers one lease (callers pair leases with rows), holding nothing."""
    spec = table.hosts.get(host) if table else None
    if table is not None and (spec is None or spec.video_edit is None):
        return admission.Lease(host=host, job_class=EDIT_CLASS, need=admission.Estimate(), at=float(row["at"]),
                               job_id=row.get("job_id"), consumer=EDIT_CLASS)
    return edit_lease(host, float(row["threads"]), float(row["ram_gb"]), used=row.get("used") or (),
                      holder=row.get("job_id"))


def _legacy_leases(leases, path, table: HostTable, now: float, root) -> tuple:
    """choose()'s legacy mode reads leases for one thing, the video-editing holds: the caller's, else the ledger's.
    No ledger read while no host has a share."""
    if leases is None and any(s.video_edit for s in table.hosts.values()):
        leases = ledger_leases(path, now=now, table=table, root=root)
    return tuple(leases or ())


def _with_edit_hold(reserved: Optional[Footprint], leases, hid: str, sample: Optional[Sample]) -> Optional[Footprint]:
    """Legacy mode's ``reserved`` plus ``hid``'s video-editing hold, less what this sample already shows editing using."""
    holds = [le for le in leases if le.consumer == EDIT_CLASS and le.host == hid]
    if not holds or sample is None:
        return reserved
    left = admission.live_leases(holds, hid, sample.at)
    fp = Footprint(ram_gb=left.ram_gb, threads=left.cpus)
    return reserved.plus(fp) if reserved else fp


def edit_gpu_refusal(table: HostTable, hid: str, leases, need: "admission.Estimate", fp: Footprint,
                     job: Optional["Job"]) -> Optional[str]:
    """Why a GPU job may not start on ``hid``: editing holds the card it names, or holds one and the job names none.
    Else None. ``leases`` keep their own host ids: a hold on any venue of the same machine counts (domain_of).
    A GPU job is one that names a card, declares gpu_mb (``fp``) or measured GPU use (``need``): a class whose recorded
    runs used none has a measured 0 that replaces the declaration in ``need`` (t_b14bed57)."""
    gpu = job.gpu if job else None
    if gpu is None and need.gpu_mib <= 0 and fp.gpu_mb <= 0:
        return None
    dom = domain_of(table, hid)
    held = [table.hosts[le.host].video_edit.gpu for le in leases if le.consumer == EDIT_CLASS and le.host in dom
            and le.host in table.hosts and table.hosts[le.host].video_edit]
    if not held:
        return None
    if isinstance(gpu, str) and _GPU_UUID.fullmatch(gpu):
        return f"video-edit holds {gpu}" if gpu.lower() in map(str.lower, held) else None
    return f"video-edit holds {', '.join(held)} and the job does not name its card by UUID"


def edit_holds(*, now: Optional[float] = None, table: Optional[HostTable] = None, path=None,
               root: Optional[Path] = None) -> List[dict]:
    """The live holds: {reservation_id, host, holder, cpus, ram_gb, at, until, limit, used (latest reading | None)}."""
    now = _now(now)
    return [{"reservation_id": r["id"], "host": (table.resolve(r["host"]) or r["host"]) if table else r["host"],
             "holder": r.get("job_id"), "cpus": r["threads"], "ram_gb": r["ram_gb"], "at": r["at"], "until": r["until"],
             "limit": r["limit"], "used": (r.get("used") or [None])[-1]}
            for r in _read_ledger(reservations_path(path, root=root))["rows"] if _row_live(r, now) and _is_edit_row(r)]


def edit_hold(host: str, holder: str, *, for_s: float, now: Optional[float] = None, table: Optional[HostTable] = None,
              path=None, root: Optional[Path] = None) -> tuple:
    """Take ``host``'s video-editing share for at most ``for_s`` seconds. -> (hold | None, why). One hold per host; the
    same holder asking again gets its own hold back. A busy host still grants it: nothing running is stopped, the
    share fills as jobs end."""
    if not (_num(for_s) and 0 < for_s <= EDIT_MAX_S):
        raise PlacementError(f"for_s must be a number in (0, {EDIT_MAX_S:g}], not {for_s!r}")
    table = table if table is not None else load_hosts(root=root)
    hid = table.resolve(host)
    share = table.hosts[hid].video_edit if hid else None
    if share is None:
        return None, f"closed:no video-editing share on {host} ({EDIT_KEY} in config/fleet-hosts.json is off or unset)"
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)

        def mine():
            return next((h for h in edit_holds(now=now, table=table, path=p) if h["host"] == hid), None)
        have = mine()
        if have is None:
            _reserve_unlocked(p, hid, EDIT_CLASS, Footprint(ram_gb=share.ram_gb, threads=share.cpus),
                              ttl_s=min(EDIT_TTL_S, for_s), job_id=holder, now=now, admissions_path=None, decision=None,
                              job_class=EDIT_CLASS, root=root, extra={**row_fields("edit-hold", EDIT_CLASS, now=now),
                                                                      "limit": now + float(for_s), "used": []})
            return mine(), "taken"
        if have["holder"] != holder:
            return None, f"held:{have['holder']} holds {hid}"
        return have, "already held"


def edit_update(reservation_id: str, *, owner: str, used=None, for_s: Optional[float] = None,
                now: Optional[float] = None, path=None, root: Optional[Path] = None) -> Optional[dict]:
    """The keeper's beat: keep the hold alive, never past its limit; ``used`` = (cpus, ram_gb) editing uses now;
    ``for_s`` moves the limit out to now + for_s. None = the hold is over, or the switch went off."""
    if for_s is not None and not (_num(for_s) and 0 < for_s <= EDIT_MAX_S):
        raise PlacementError(f"for_s must be a number in (0, {EDIT_MAX_S:g}], not {for_s!r}")
    if used is not None and not (len(used) == 2 and all(_num(v) and v >= 0 for v in used)):
        raise PlacementError(f"used must be (cpus, ram_gb), two numbers >= 0, not {used!r}")
    table = load_hosts(root=root)
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        _check_owner(doc["rows"], reservation_id, owner)
        row = next((r for r in doc["rows"] if r["id"] == reservation_id and _row_live(r, now) and _is_edit_row(r)), None)
        if row is None:
            return None
        spec = table.hosts.get(table.resolve(row["host"]) or "")
        if spec is None or spec.video_edit is None:
            # end it here: the keeper stops at this answer, and the switch may be on again before the row would lapse
            row["until"] = now
            _write_ledger(p, {"schema": doc.get("schema", SCHEMA), "rows": doc["rows"]}, root=root)
            return None
        if for_s is not None:
            row["limit"] = max(row["limit"], now + float(for_s))
        if used is not None:
            # stamped on this clock, like a commitment's readings (commit_observe)
            row["used"] = [u for u in row["used"] if u[0] >= now - COMMIT_KEEP_S] + [[now, *map(float, used)]]
        row["until"] = min(row["limit"], now + EDIT_TTL_S)
        _write_ledger(p, {"schema": doc.get("schema", SCHEMA), "rows": doc["rows"]}, root=root)
        return next(h for h in edit_holds(now=now, table=table, path=p) if h["reservation_id"] == reservation_id)


# ── delayed VM memory commitments (t_1e926b86, CI 256 GB trial) ─────────────────────────────────
# A VM start that becomes resident minutes after it is admitted (a lab cell's job VM + target clone) is ONE row of
# this same ledger, written under its flock by commit_claim(): job_class COMMIT_CLASS, ram_gb = commit_gb = the
# declared GiB, threads 0, plus ``resident`` [[at, gib], ...], the producer's readings (commit_observe()).
# admission.live_leases charges such a row commit_gb minus the latest reading taken at or before the sample, at any
# age (an ordinary row's RAM drops out after settle_s). It ends like any row: /release (materialized, failed launch,
# cancelled) or its TTL (the producer stopped renewing). Only hosts listed in placement-policy ``vm_commit.hosts``
# accept a NEW claim (trial: one host); a claim already booked stays counted wherever it is.
#
# A reading is credited only while it is fresh: taken in [sample_at - admission.SAMPLE_STALE_AFTER_S, sample_at] (the
# host-sample freshness bound, 60 s). A stale, future or absent reading credits nothing: the full claim is charged.
#
# Producer protocol (the lab-mode starter, t_88d6d88b; the obligations a live delayed start must keep so it can
# never outlive its claim unnoticed):
#   1. POST /commit {consumer, host, job_id, commit_gb, ttl_s} BEFORE any memory-intensive start. 409 = do not start.
#      ttl_s covers the expected time to materialize plus margin (<= 7200).
#   2. While any committed guest is not fully resident: POST /commit/observe {reservation_id, resident_gb, at} at
#      least every sampler_period_s (30 s; it must be well inside the 60 s freshness bound, or the claim is charged
#      in full again), and AT ONCE on any drop (guest restart, balloon, crash). resident_gb = the committed guests'
#      summed RSS at ``at`` (virsh dommemstat rss). The answer carries ``until`` (the claim's deadline).
#   3. POST /renew {reservation_id, ttl_s} before ``until`` (at the latest at until - 2 x sampler_period_s).
#   4. A 410 from /renew or /release, or a 400 "no live commitment" from /commit/observe, means the claim has EXPIRED
#      or been released. The producer must then CANCEL the start: stop and destroy every committed guest it had not
#      released. There is no balance-only re-claim (Prism 91983b550547): readings are the guests' total RSS, so a
#      replacement claim sized to the unresident balance would be credited the resident part a second time. A new
#      start, after the cancel, claims its full commit_gb under a new job_id. There is no silent extension.
#   5. POST /release on: failed launch, cancellation, and materialization (a reading with resident_gb >= commit_gb).
#   6. Guest gone (destroyed, crashed and not restarting): /release at once.
# Lifecycle, every transition under the ledger flock (Prism 85307b793499 / 2bd1949db477 / ec5a8054242a / b665991a6b67):
# ``commit_until`` is the producer's deadline (renew, observe and release act only before it and before a release);
# ``until`` is the row's ACCOUNTING end, never earlier than commit_until and at least the newest positive reading +
# SAMPLE_STALE_AFTER_S. So a claim that is released, or lapses, after its guests were seen resident stays charged
# to every sample older than that reading until no fresh sample can predate it, and is refused every mutation
# meanwhile. A release journals ONE ``released`` line (tail or deletion, chosen in the same lock section); a tail's
# end journals nothing more, and a lapsed claim journals one ``expired`` line when its accounting ends.
# Readings are stamped with allocd's receive time (its clock = the normalized sample clock); the producer's ``at``
# is sanity-checked and orders the readings: one not newer than the last accepted is refused (t_1e5701d1). GET /demand carries the answer's ``at`` so a reader on another clock can shift them
# (admission_demand.commitment_leases(now=)).
# allocd never releases a live row on a reading (no orphan release); a row ends only by /release or its TTL.
COMMIT_CLASS = "vm-commit"
COMMIT_READINGS = 128        # cap on readings kept per row: a 1 s observe cadence still spans COMMIT_KEEP_S
COMMIT_KEEP_S = 2 * admission.SAMPLE_STALE_AFTER_S   # readings older than this can credit no fresh sample
COMMIT_CLOCK_SKEW_S = 5.0    # a reading stamped further in the future than this is refused


def _commit_fields(row: Mapping) -> dict:
    if row.get("job_class") != COMMIT_CLASS or not _num(row.get("commit_gb")):
        return {}
    res = tuple((float(a), float(g)) for a, g in (row.get("resident") or ()) if _num(a) and _num(g))
    return {"commit_gb": float(row["commit_gb"]), "resident": res}


def vm_commit_hosts(*, root: Optional[Path] = None, path=None) -> frozenset:
    """Host ids (canonical, lowercase) that accept a new commitment: fleet/placement-policy.json vm_commit.hosts.
    Absent / unreadable / malformed = none (a new claim is refused; nothing already booked is dropped)."""
    p = Path(path) if path is not None else fleet_root(root=root) / "fleet" / "placement-policy.json"
    try:
        hosts = json.loads(p.read_text(encoding="utf-8")).get("vm_commit", {}).get("hosts")
    except (OSError, ValueError, AttributeError):
        return frozenset()
    if not isinstance(hosts, list) or not all(isinstance(h, str) and h for h in hosts):
        return frozenset()
    return frozenset(h.lower() for h in hosts)


def commit_claim(host: str, consumer: str, job_id: str, commit_gb: float, *, ttl_s: float, now: Optional[float] = None,
                 stale_after_s: float = None, root: Optional[Path] = None, table: Optional[HostTable] = None,
                 samples: Optional[Mapping[str, Optional[Sample]]] = None, path=None) -> tuple:
    """Claim ``commit_gb`` GiB of ``host``'s RAM for a VM start that is not resident yet. -> (reservation_id | None,
    why). Under the ledger flock: the host's fresh pushed sample, minus its reserve, minus EVERY live row of this ledger
    (ordinary leases inside settle_s, other commitments at their unresident balance) must hold this claim; then the
    row is written in the same lock section, so a competing claim or admit sees it. Fails closed: no fresh sample,
    an fwa hold, a host not in vm_commit.hosts or an unreadable ledger refuse."""
    if not (_num(commit_gb) and commit_gb > 0):
        raise PlacementError(f"commit_gb must be a finite number > 0, not {commit_gb!r}")
    # server freshness (Prism f35626ac9054): a host-wide claim every consumer honours is admitted on a sample no
    # older than DEFAULT_STALE_AFTER_S; a caller may tighten the bound, never loosen it
    stale_after_s = DEFAULT_STALE_AFTER_S if stale_after_s is None else min(float(stale_after_s), DEFAULT_STALE_AFTER_S)
    base = Path(root) if root is not None else fleet_root(root=root)
    table = table if table is not None else load_hosts(base / TABLE_REL, root=root)
    hid = table.resolve(host)
    if hid is None:
        return None, f"closed:{host} not in config/fleet-hosts.json"
    if hid.lower() not in vm_commit_hosts(root=base):
        return None, f"closed:vm_commit not enabled on {hid} (fleet/placement-policy.json vm_commit.hosts)"
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        held = fwa_hold(hid, consumer, now=now, root=base)
        if held:
            return None, f"closed:fwa {held}"
        if samples is None:
            try:
                doc = json.loads((base / PRESSURE_REL).read_text(encoding="utf-8"))
                samples = samples_from_pressure(doc, now=now, stale_after_s=stale_after_s) if isinstance(doc, dict) else {}
            except (OSError, ValueError, PlacementError):
                samples = {}
        sample = sample_for(table, samples, hid)
        refused = _sample_refusal(sample, now, stale_after_s, hid, base)
        if refused:
            return None, refused
        spec = table.hosts[hid]
        try:
            leases = ledger_leases(p, now=now, table=table, root=root)
        except LedgerError as exc:
            return None, f"closed:ledger unreadable ({exc})"
        # t_1e5701d1 (68de586b3ca2): a lease on a pressure_from guest is load on this box; fold the resource domain
        # onto hid exactly as AdmitContext.for_host does, so admit(host=hid) charges it
        if hid.lower() in ci_growth_hosts(root=base):
            # t_ffdc1bd8: on a CI growth host a claim is judged only against a FRESH CI publication that predates
            # the sample (same flock as every CI door start and every publication); missing / stale refuses the
            # claim, never a running job. Judged BEFORE the domain fold: a guest's publication is not hid's (Prism
            # 17b1d1a87664).
            refused = ci_growth_refusal(leases, hid, sample.at if sample is not None else None, now)
            if refused:
                return None, refused
        dom = domain_of(table, hid)
        leases = [dataclasses.replace(le, host=hid) if le.host != hid and (table.declared_id(le.host) or le.host) in dom
                  else le for le in leases]
        v = admission.admit(_sample_row(spec, sample), admission.Estimate(ram_gb=float(commit_gb), source=COMMIT_CLASS),
                            leases, host=hid, limits=_limits(spec), now=now)
        if not v.ok:
            return None, v.reason
        rid = _reserve_unlocked(p, hid, consumer, Footprint(ram_gb=float(commit_gb), threads=0.0), ttl_s=ttl_s,
                                job_id=job_id, now=now, admissions_path=None, decision=None,
                                job_class=COMMIT_CLASS, root=root,
                                extra={**row_fields("vm-commit", consumer, now=now),
                                       "commit_gb": float(commit_gb), "resident": [],
                                       "commit_until": now + float(ttl_s)})
        return rid, f"ok (binding {v.binding}, free mem_gb {v.free.get('mem_gb', float('nan')):+.2f})"


def commit_observe(reservation_id: str, resident_gb: float, at: float, *, owner: str, now: Optional[float] = None,
                   path=None, root: Optional[Path] = None) -> dict:
    """Record a reading of the committed guests' resident RAM (GiB) taken at ``at``. -> {balance_gb, readings}.
    Refused (PlacementError / OwnerMismatch) for a row that is not live, not a commitment, booked by another consumer,
    released or past its deadline, or a reading that is not finite, negative or from the future. Readings never
    release the row or move its deadline; a positive one keeps its accounting until reading + the freshness bound."""
    if not (_num(resident_gb) and resident_gb >= 0 and _num(at)):
        raise PlacementError(f"resident_gb >= 0 and a finite at required, not {resident_gb!r} @ {at!r}")
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        if float(at) > now + COMMIT_CLOCK_SKEW_S:
            raise PlacementError(f"reading at {at} is in the future (now {now:.0f})")
        doc = _read_ledger(p)
        row = next((r for r in doc["rows"] if r.get("id") == reservation_id), None)
        if row is None or not _row_live(row, now) or row.get("job_class") != COMMIT_CLASS:
            raise PlacementError(f"{reservation_id}: no live commitment")
        if row.get("consumer") != owner:
            raise OwnerMismatch(f"{reservation_id}: booked by {row.get('consumer')}, not {owner}")
        if row.get("released_at") is not None:
            raise PlacementError(f"{reservation_id}: no live commitment (released, materialization tail)")
        if _commit_until(row) <= now:
            raise PlacementError(f"{reservation_id}: no live commitment (expired at {_commit_until(row):.0f}: cancel "
                                 "the start)")
        # t_1e5701d1 (e217a810e2a9): readings are ordered on the PRODUCER's clock, so a delayed or retried older
        # reading never supersedes a newer one it crossed (it would be stamped later on this clock)
        if _num(row.get("observed_at")) and float(at) <= float(row["observed_at"]):
            raise PlacementError(f"{reservation_id}: reading at {float(at):.3f} is not newer than the stored one "
                                 f"at {float(row['observed_at']):.3f} (superseded)")
        row["observed_at"] = float(at)
        # Stamped on THIS clock (Prism 9836c8f8c212): the producer's ``at`` is the guest host's clock, while every
        # sample allocd admits on is normalized onto this one (samples_from_pressure). The receive time is never
        # earlier than the measurement, so a reading is never credited against a sample taken before it.
        readings = sorted([list(x) for x in row.get("resident") or []] + [[float(now), float(resident_gb)]])
        row["resident"] = [r for r in readings if r[0] >= now - COMMIT_KEEP_S][-COMMIT_READINGS:]
        row["commit_until"] = _commit_until(row)
        if resident_gb > 0:
            row["until"] = max(float(row["until"]), now + admission.SAMPLE_STALE_AFTER_S)
        _write_ledger(p, {"schema": doc.get("schema", SCHEMA), "rows": doc["rows"]}, root=root)
        return {"balance_gb": max(0.0, float(row["commit_gb"]) - float(resident_gb)), "readings": row["resident"],
                "until": row["commit_until"]}


def _commit_until(row: Mapping) -> float:
    """A commitment row's deadline for renew / observe / release (``until`` for a row written before the field)."""
    return float(row["commit_until"]) if _num(row.get("commit_until")) else float(row["until"])


def _commit_open(row: Mapping, now: float) -> bool:
    """A commitment its producer may still renew, observe or release: not released, before its deadline."""
    return row.get("released_at") is None and _commit_until(row) > now and _row_live(row, now)


def _commit_tail_end(row: Mapping) -> Optional[float]:
    """The newest positive reading + SAMPLE_STALE_AFTER_S: until then a sample may predate the guests' residency."""
    seen = [float(a) for a, g in (row.get("resident") or ()) if _num(a) and _num(g) and g > 0]
    return max(seen) + admission.SAMPLE_STALE_AFTER_S if seen else None


def live_commitments(host: str, *, now: Optional[float] = None, table: Optional[HostTable] = None, path=None,
                     root: Optional[Path] = None) -> List[dict]:
    """Every live commitment row on ``host`` (any of its names) as the wire shape GET /demand/<host> publishes and
    admission_demand.commitment_leases() reads: {reservation_id, consumer, job_id, commit_gb, resident, at, until}."""
    now = _now(now)
    hid = (table.resolve(host) or host) if table else host
    out = []
    for r in _read_ledger(reservations_path(path, root=root))["rows"]:
        if not _row_live(r, now) or not _commit_fields(r):
            continue
        if ((table.resolve(r["host"]) or r["host"]) if table else r["host"]) != hid:
            continue
        out.append({"reservation_id": r["id"], "consumer": r["consumer"], "job_id": r.get("job_id"),
                    "commit_gb": float(r["commit_gb"]), "resident": [list(x) for x in r.get("resident") or []],
                    "at": r.get("at"), "until": r["until"]})
    return out


# ── CI growth obligations (t_ffdc1bd8, CI 256 GB trial; board 689267 / 689296) ─────────────────────────────────────
# The CI runner allocator on a growth host holds room locally that no ledger row showed: pending creates, the ramp
# floor of young runners, busy runners' growth to the measured peak, held lanes, reserved pools (its mem_holds). A
# delayed VM claim admitted against MemAvailable alone could take that room (board 689267, interleavings 1 and 2).
# The allocator now publishes them every tick: POST /demand/growth with its start-door pair token (ci@<host>), stored
# under the ledger flock as ONE row per host, job_class GROWTH_CLASS, consumer = that identity, replaced in place.
# Every ledger reader charges it through admission.growth_balance (at any age; netting only an itemized unit against
# that unit's own door row, never a door row of another unit or owner; fresh starts at the allocator's per-runner
# price). commit_claim on a host in placement-policy ci_growth.hosts refuses when the row is missing, its newest
# report is older than GROWTH_MAX_AGE_S, or no kept report predates the claim's sample. Running jobs are never touched;
# a publisher that stops leaves its last obligations charged until GROWTH_TTL_S, then the row lapses like any row.
# The row is not a CI start: it counts against no consumer ceiling (live_admissions, the door's admitted count) and is
# never in GET /demand commitments (the CI reader never reads its own hold back).
# OFF until the paired rollout: no ci_growth block = /demand/growth refuses (409) and commit_claim is unchanged.
GROWTH_CLASS = "ci-growth"
GROWTH_TTL_S = 300.0
GROWTH_MAX_AGE_S = admission.SAMPLE_STALE_AFTER_S        # a claim needs a report read within the sample bound
GROWTH_KEEP_S = 2 * admission.SAMPLE_STALE_AFTER_S       # a sample up to the bound old still finds a report before it
GROWTH_KEEP_N = 16
GROWTH_ITEMS_KEEP = 3        # only the newest reports keep their items (an older one nets nothing: charged in full)
GROWTH_MAX_ITEMS = 256
GROWTH_READ_AGE_S = 30.0     # a report whose MemAvailable read is older than this when sent is refused (stale)


class GrowthRefused(PlacementError):
    """A growth publication the ledger refuses (disabled host, superseded, stale, malformed); .reason is the enum."""

    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


def ci_growth_hosts(*, root: Optional[Path] = None, path=None) -> frozenset:
    """Host ids (canonical, lowercase) whose CI allocator publishes growth and whose VM claims require it:
    fleet/placement-policy.json ci_growth.hosts. Absent / unreadable / malformed = none (the rule before)."""
    p = Path(path) if path is not None else fleet_root(root=root) / "fleet" / "placement-policy.json"
    try:
        hosts = json.loads(p.read_text(encoding="utf-8")).get("ci_growth", {}).get("hosts")
    except (OSError, ValueError, AttributeError):
        return frozenset()
    if not isinstance(hosts, list) or not all(isinstance(h, str) and h for h in hosts):
        return frozenset()
    return frozenset(h.lower() for h in hosts)


def _growth_error(row: Mapping) -> str:
    reps = row.get("growth")
    if not isinstance(reps, list) or not reps:
        return "growth must be a non-empty list of reports"
    for r in reps:
        if not (isinstance(r, list) and len(r) == 8 and all(_num(x) for x in r[:6]) and all(x >= 0 for x in r[3:6])
                and r[0] <= r[1] and isinstance(r[6], list) and _num(r[7])):
            return f"growth report malformed: {r!r:.120}"
        for it in r[6]:
            if not (isinstance(it, list) and len(it) == 2 and isinstance(it[0], str) and 0 < len(it[0]) <= 256
                    and _num(it[1]) and it[1] >= 0):
                return f"growth item malformed: {it!r:.120}"
    return ""


def _growth_fields(row: Mapping) -> dict:
    """{growth, growth_owner} of a GROWTH_CLASS row for admission.Lease (rows are validated on read)."""
    if row.get("job_class") != GROWTH_CLASS or not isinstance(row.get("growth"), list):
        return {}
    reps = tuple(admission.GrowthReport(a_lo=float(r[0]), a_hi=float(r[1]), total_gb=float(r[3]),
                                        credited_gb=float(r[4]), per_start_gb=float(r[5]),
                                        items=tuple((str(u), float(g)) for u, g in r[6]))
                 for r in row["growth"])
    return {"growth": reps, "growth_owner": str(row["consumer"])}


def _counts_as_admission(row: Mapping) -> bool:
    """A growth row is a statement about running work, not a start: no consumer ceiling counts it."""
    return row_kind(row) != "ci-growth"


def ci_growth_publish(host: str, owner: str, report: Mapping, *, recv_at: float, now: Optional[float] = None,
                      root: Optional[Path] = None, table: Optional[HostTable] = None, path=None) -> dict:
    """Store one CI growth report for ``host`` from the AUTHENTICATED door identity ``owner`` (``ci@<host>``).
    ``report`` {sent_now, avail_at, prev_recv_at|null, total_gb, credited_gb, per_start_gb, items: [[unit, gb]..]} on
    the publisher's clock except prev_recv_at (a recv_at this ledger answered it before). ``recv_at`` = allocd's clock
    when the request arrived. Under the ledger flock: the host's growth row is created or its reports extended in
    place (TTL GROWTH_TTL_S from recv_at). -> {reservation_id, recv_at, a_lo, a_hi, reports, total_gb}.
    GrowthRefused: not_enabled | stale | superseded | invalid."""
    base = Path(root) if root is not None else fleet_root(root=root)
    table = table if table is not None else load_hosts(base / TABLE_REL, root=root)
    hid = table.resolve(host)
    if hid is None or owner != f"ci@{hid}":
        raise GrowthRefused("invalid", f"owner {owner!r} is not the CI door identity of {host!r}")
    if hid.lower() not in ci_growth_hosts(root=base):
        raise GrowthRefused("not_enabled", f"ci_growth not enabled on {hid} (fleet/placement-policy.json ci_growth.hosts)")
    try:
        sent, avail_at = float(report["sent_now"]), float(report["avail_at"])
        total, credited, per_start = (float(report[k]) for k in ("total_gb", "credited_gb", "per_start_gb"))
        items = [(str(u), float(g)) for u, g in report.get("items") or []]
        prev = report.get("prev_recv_at")
        prev = None if prev is None else float(prev)
    except (KeyError, TypeError, ValueError) as exc:
        raise GrowthRefused("invalid", f"report malformed ({type(exc).__name__})") from None
    if not (all(_num(x) for x in (sent, avail_at, total, credited, per_start, recv_at))
            and min(total, credited, per_start) >= 0 and len(items) <= GROWTH_MAX_ITEMS
            and all(0 < len(u) <= 256 and _num(g) and g >= 0 for u, g in items)
            and len({u for u, _ in items}) == len(items) and sum(g for _, g in items) <= total + 1e-6
            and (prev is None or _num(prev))):
        raise GrowthRefused("invalid", "report fields out of range (finite >= 0, items unique and within total)")
    if not -1.0 <= sent - avail_at <= GROWTH_READ_AGE_S:
        raise GrowthRefused("stale", f"MemAvailable read {sent - avail_at:.1f}s before send (max {GROWTH_READ_AGE_S:g}s)")
    a_hi = avail_at + (float(recv_at) - sent)
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        live, lines = _prune(doc["rows"], now, admissions_path_for(p, None), root=root)
        row = next((r for r in live if r.get("job_class") == GROWTH_CLASS and r.get("consumer") == owner
                    and ((table.resolve(r["host"]) or r["host"]) == hid)), None)
        reps = [list(x) for x in (row or {}).get("growth") or []]
        # superseded on the PUBLISHER's clock (its avail_at), so a delayed retry or a replay of the same read never
        # lands as newer; a_hi (shifted by this request's own transit) is never compared across requests
        if reps and avail_at <= max(float(x[7]) for x in reps):
            raise GrowthRefused("superseded", f"a report read at {avail_at:.3f} is not newer than the stored one")
        # a_lo: the recv_at of an earlier publication this ledger stored (the allocator was answered before it read),
        # else the clock assumption (cold start, or a prev the ledger no longer keeps)
        a_lo = prev if prev is not None and any(float(x[2]) == prev for x in reps) and prev <= a_hi \
            else a_hi - admission.GROWTH_SKEW_S
        reps.append([a_lo, a_hi, float(recv_at), total, credited, per_start, [[u, g] for u, g in items], avail_at])
        reps.sort(key=lambda x: float(x[1]))
        newest = reps[-1]
        reps = [x for x in reps if float(x[1]) >= now - GROWTH_KEEP_S or x is newest][-GROWTH_KEEP_N:]
        for x in reps[:-GROWTH_ITEMS_KEEP]:
            x[6] = []
        fields = {"ram_gb": total, "threads": 0.0, "scratch_gb": 0.0, "gpu_mb": 0.0, "at": a_hi,
                  "until": float(recv_at) + GROWTH_TTL_S, "growth": reps}
        if row is None:
            row = {"id": uuid.uuid4().hex[:12], "host": hid, "consumer": owner,
                   "job_id": json.dumps(["growth", owner], separators=(",", ":")), "job_class": GROWTH_CLASS}
            live.append(row)
        # a row booked before t_bc0b70f2 is replaced in place and never lapses, so it gets the fields it LACKS here;
        # a start that started() already recorded on it stays
        for k, v in row_fields("ci-growth", owner, now=now).items():
            row.setdefault(k, v)
        row.update(fields)
        bad = _ledger_row_error(row)
        if bad:
            raise GrowthRefused("invalid", bad)
        _write_ledger(p, {"schema": doc.get("schema", SCHEMA), "rows": live}, root=root)
        _append_admissions(admissions_path_for(p, None), lines, root=root)
        return {"reservation_id": row["id"], "recv_at": float(recv_at), "a_lo": a_lo, "a_hi": a_hi,
                "reports": len(reps), "total_gb": total}


def growth_start_price(leases, hid: str, owner: str) -> float:
    """The per-runner price in ``owner``'s newest growth report on ``hid`` (0.0 = no growth row): the floor allocd's
    start door books that owner's next start at (t_ffdc1bd8)."""
    reps = [r for le in leases if le.host == hid and le.growth and le.growth_owner == owner for r in le.growth]
    return float(max(reps, key=lambda r: r.a_hi).per_start_gb) if reps else 0.0


def ci_growth_refusal(leases, hid: str, sample_at: Optional[float], now: float) -> Optional[str]:
    """Why a VM claim on CI growth host ``hid`` may not be judged (None = it may): the host's growth lease is
    missing, its newest report older than GROWTH_MAX_AGE_S, no kept report predates the sample, or the report
    growth_balance charges (the newest at or before the sample) is older than GROWTH_MAX_AGE_S."""
    reps = [r for le in leases if le.host == hid and le.growth for r in le.growth]
    if not reps:
        return f"closed:ci_growth missing (no live CI growth publication for {hid})"
    newest = max(r.a_hi for r in reps)
    if newest < now - GROWTH_MAX_AGE_S:
        return f"closed:ci_growth stale (newest report read {now - newest:.0f}s ago, max {GROWTH_MAX_AGE_S:g}s)"
    prior = [r.a_hi for r in reps if sample_at is not None and r.a_hi <= float(sample_at)]
    if not prior:
        return f"closed:ci_growth no report predates the sample (sample at {sample_at}, oldest report {min(r.a_hi for r in reps):.0f})"
    # t_91cedcc8: growth_balance charges the newest report at or before the sample, so THAT report must be fresh
    if max(prior) < now - GROWTH_MAX_AGE_S:
        return f"closed:ci_growth stale (report charged read {now - max(prior):.0f}s ago, max {GROWTH_MAX_AGE_S:g}s)"
    return None


# ── reservation ledger (A3): promises the sample cannot see yet ─────────────────────────────────
class OwnerMismatch(PlacementError):
    """renew()/release() with ``owner`` found the row booked by another consumer (checked under the ledger lock)."""


class LockTimeout(PlacementError):
    """The ledger flock was not acquired within ``lock_timeout_s`` (a wedged holder; Router Core t_552773f1)."""


class StartRefConflict(PlacementError):
    """started() with another ``start_ref`` than the one the row was already reported started under."""


# ── what a row is, and how far its job got (t_bc0b70f2, ontology D6-15) ───────────────────────────────────────────
# Every new row carries kind, unit_id, ordered, work_kind, phase, phase_at and start_ref (row_fields). They are written
# beside the old text (job_id, job_class). A row without them (written before this, or by an older copy of this module)
# is read by the old rule, _untyped_row(), and has phase "booked".
# ADDING A KIND OR A PHASE: a value a reader does not know is a LedgerError, and ONE such row stops the whole ledger
# (every admit, renew and release). So a new value may be WRITTEN only after EVERY reader runs a module that knows it:
# allocd, hermes-agent's vendored copy and the installed fleet_admission package.
ROW_KINDS = ("capacity", "start", "vm-commit", "ci-growth", "edit-hold")
ROW_PHASES = ("booked", "authorized", "started")   # room held | the start door let this unit start | started() was told


def row_fields(kind: str, consumer: str, *, now: float, unit_id: Optional[str] = None, ordered: bool = False,
               phase: str = "booked") -> dict:
    """The typed fields of a NEW row. ``consumer`` may be a door identity (``<workload>@<host>``)."""
    base = consumer.split("@", 1)[0]
    return {"kind": kind, "unit_id": unit_id, "ordered": ordered, "work_kind": CONSUMER_KIND.get(base, base),
            "phase": phase, "phase_at": now, "start_ref": None}


def row_kind(row: Mapping) -> str:
    return row["kind"] if "kind" in row else _untyped_row(row)[0]


def row_unit_id(row: Mapping) -> Optional[str]:
    """The door unit a ``start`` row let start, else None."""
    return row.get("unit_id") if "kind" in row else _untyped_row(row)[1]


def start_row(rows: Iterable[Mapping], consumer: str, unit_id: str, now: float) -> Optional[Mapping]:
    """The live row under which the start door let ``consumer``'s unit start, else None."""
    return next((r for r in rows if r.get("consumer") == consumer and row_kind(r) == "start"
                 and row_unit_id(r) == unit_id and _row_live(r, now)), None)


def row_phase(row: Mapping) -> str:
    return row.get("phase", "booked")


_LEDGER_DIRS = contextvars.ContextVar("placement_ledger_directories", default={})


def _durability():
    try:
        from . import admission_demand
    except ImportError:
        import admission_demand
    return admission_demand


@contextlib.contextmanager
def _ledger_directory(path, *, root=None):
    path = Path(path).absolute()
    current = _LEDGER_DIRS.get().get(str(path.parent))
    if current is not None:
        yield current
        return
    root = fleet_root(root=root).absolute()
    with _durability().root_directory(root, path.parent.relative_to(root)) as directory:
        token = _LEDGER_DIRS.set({**_LEDGER_DIRS.get(), str(path.parent): directory})
        try:
            yield directory
        finally:
            _LEDGER_DIRS.reset(token)


#: FAB-A4 (t_18383832): allocd sets this to its role fence. It runs with the ledger lock held, before the caller's
#: write, and again in _write_ledger immediately before the file is replaced, and raises to refuse it. None in every
#: other program.
LOCKED_CHECK = None
#: t_ec66068c: allocd sets this to a function given the journal lines of each append, under the ledger lock: it learns
#: which rows ended, and how far each got, in the one place every end passes. It must be quick and must not raise.
JOURNALED = None
#: allocd sets this to a callable that is true while it holds the role: release() then takes the ledger lock before it
#: writes a CI start's record. None, or false: the record is written first, with the ledger lock not held, as before
#: (a durable write under the ledger lock would queue every renewal behind it: t_2f30f5b5).
LEDGER_FIRST = None


@contextlib.contextmanager
def _locked(path: Path, timeout_s: Optional[float] = None, *, root=None):
    """LOCK_EX on <path>.lock. ``timeout_s`` None = block (every existing caller); a number = LOCK_NB polled until
    the deadline, then LockTimeout (alloc_client's fallback must answer, never hang behind a wedged allocd)."""
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover
        raise LedgerError("durable allocation storage requires flock") from exc
    with _ledger_directory(path, root=root) as directory, (directory / (path.name + ".lock")).open("a+") as fh:
        t_wait = time.monotonic()
        with _durability()._stage("ledger_flock_wait"):   # t_2f30f5b5: only the wait; the caller keeps its label
            if timeout_s is None:
                fcntl.flock(fh, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + max(0.0, float(timeout_s))
                while True:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise LockTimeout(f"{path}.lock: held past {timeout_s:.2f}s") from None
                        time.sleep(0.02)
        t_held = time.monotonic()
        try:
            if LOCKED_CHECK is not None:
                LOCKED_CHECK()
            yield
            directory.validate()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
            # t_1d801469: name the holder (route, consumer, caller, pid) of every long hold, in any process
            _durability()._note_hold("lease_flock" if path.name == LEASES_REL.name else "ledger_flock",
                                     Path(path).absolute().parent / "flock-holds.jsonl",
                                     t_held - t_wait, time.monotonic() - t_held)


def _read_ledger(path: Path, row_error=None) -> dict:
    """The ledger document. A MISSING file is an empty ledger; anything else that fails is LedgerError (a
    reserve()/release() must never replace a ledger it could not read: that drops live reservations)."""
    try:
        bound = _LEDGER_DIRS.get().get(str(Path(path).absolute().parent))
        text = (bound / path.name).read_text() if bound is not None else path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema": SCHEMA, "rows": []}
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f"{path}: unreadable: {exc}") from exc
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise LedgerError(f"{path}: unparseable: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("rows"), list):
        raise LedgerError(f"{path}: not a ledger document")
    for i, row in enumerate(doc["rows"]):
        bad = (row_error or _ledger_row_error)(row)
        if bad:
            # a malformed row is never read as expired: that would drop it on the next write (Prism 61a946fa)
            raise LedgerError(f"{path}: rows[{i}]: {bad}")
    return doc


def _ledger_row_error(row) -> str:
    if not isinstance(row, dict):
        return f"must be an object, not {type(row).__name__}"
    if not isinstance(row.get("id"), str) or not row["id"]:
        return f"id must be a non-empty string, not {row.get('id')!r}"
    if not isinstance(row.get("host"), str) or not row["host"]:
        return f"host must be a non-empty string, not {row.get('host')!r}"
    if not isinstance(row.get("consumer"), str) or not row["consumer"]:
        return f"consumer must be a non-empty string, not {row.get('consumer')!r}"
    for k in ("ram_gb", "threads"):
        if not _num(row.get(k)) or row[k] < 0:
            return f"{k} must be a finite number >= 0, not {row.get(k)!r}"
    for k in ("scratch_gb", "gpu_mb"):       # optional: rows written before 2.3 carry neither
        if k in row and (not _num(row[k]) or row[k] < 0):
            return f"{k} must be a finite number >= 0, not {row[k]!r}"
    if not _num(row.get("until")):
        return f"until must be a finite epoch number, not {row.get('until')!r}"
    if "at" in row and row["at"] is not None and not _num(row["at"]):
        return f"at must be a finite epoch number, not {row['at']!r}"
    if "released" in row and not isinstance(row["released"], bool):
        return f"released must be a bool, not {row['released']!r}"
    if "release_line" in row and not _valid_release_line(row):
        return "invalid release journal entry for reservation"
    for k, known in (("kind", ROW_KINDS), ("phase", ROW_PHASES)):
        if k in row and row[k] not in known:
            return f"{k} must be one of {', '.join(known)}, not {row[k]!r}"
    if row.get("job_class") == GROWTH_CLASS:
        return _growth_error(row)       # t_ffdc1bd8: a growth row is charged from its reports, so they must parse
    return ""


def _untyped_row(row: Mapping) -> tuple:
    """(kind, unit_id) of a row written without ``kind``: the one place that still tells rows apart by their text."""
    if row.get("job_class") == COMMIT_CLASS:
        return "vm-commit", None
    if row.get("job_class") == GROWTH_CLASS:
        return "ci-growth", None
    if _is_edit_row(row):
        return "edit-hold", None
    job = str(row.get("job_id") or "")
    if not job.startswith('["door",'):
        return "capacity", None
    try:
        v = json.loads(job)
    except ValueError:
        return "start", None
    # the text alone is not trusted (t_1e5701d1, 598bc0706042): the row's consumer must be the owner it names
    return "start", v[2] if len(v) == 3 and v[1] == row.get("consumer") and isinstance(v[2], str) else None


# ── named locks (D6-16): who may act as the one router. LEASES_REL, one row per (consumer, name) {id, consumer, name,
# holder, until}, written by allocd only, under its own flock and as durably as the ledger.
ROUTER_ACTIVE = "router-active"      # the one lock name; in the ledger it was the row's job_class


def leases_path() -> Path:
    return fleet_root() / LEASES_REL


def _lock_row_error(row) -> str:
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k]
                                            for k in ("id", "consumer", "name", "holder")):
        return "id, consumer, name and holder must be non-empty strings"
    return "" if _num(row.get("until")) else f"until must be a finite epoch number, not {row.get('until')!r}"


def lock_rows(now: Optional[float]) -> List[dict]:
    """Every live lock (``now`` None: the lapsed ones too). No file = none taken yet; a file that cannot be read is
    LedgerError, never "free"."""
    return [r for r in _read_ledger(leases_path(), _lock_row_error)["rows"] if now is None or _row_live(r, now)]


def ledger_lock_rows(now: float) -> List[dict]:
    """Every live lock still kept as a ``_fleet`` row of the ledger (before D6-16, or after its undo), as lock_rows().
    An /admit booking may name that host and class too: a row that holds room is work, a lock held none."""
    return [{"id": r["id"], "consumer": r["consumer"], "name": r.get("job_class"), "holder": r.get("job_id"),
             "until": r["until"]} for r in _read_ledger(reservations_path())["rows"]
            if r["host"] == COORDINATION_HOST and r.get("job_class") == ROUTER_ACTIVE and _row_live(r, now)
            and not any(r.get(k) for k in FOOTPRINT_KEYS)]


def _write_ledger(path: Path, doc: dict, *, root=None) -> None:
    """Atomic AND durable: the temp file is fsync'd before the rename and the directory after it, so a power
    loss right after a remote job launched cannot forget the reservation it was launched on (Prism 9da46cee)."""
    with _ledger_directory(path, root=root) as directory:
        with _durability()._stage("store_serialize"):
            data = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        if LOCKED_CHECK is not None:
            LOCKED_CHECK()
        directory.replace(path.name, data)


def _row_live(row: Mapping, now: float) -> bool:
    return _num(row.get("until")) and float(row["until"]) > now and not row.get("released")


def reservations_path(path=None, *, root: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else fleet_root(root=root) / RESERVATIONS_REL


def admissions_path_for(ledger: Path, admissions_path=None) -> Path:
    """The admissions ledger: as given, else next to the reservation ledger (the default ledger's sibling is
    var/placement/admissions.jsonl), so a reservation and its ledger lines share one state root."""
    return Path(admissions_path) if admissions_path is not None else Path(ledger).parent / ADMISSIONS_REL.name


def _row_footprint(row: Mapping) -> Footprint:
    return Footprint(*(float(row.get(k) or 0.0) for k in FOOTPRINT_KEYS))


#: t_bdaf6926: admissions.jsonl moves to admissions.jsonl.1 when the line being written is this much newer than its first
#: line. The longest live reader looks back 24 h (fleet-allocation-weekly, allocate-ace-render); 7 d is ~0.7 GB, twice.
ADMISSIONS_GEN_S = 7 * 86400.0
ADMISSIONS_LOCK_WAIT_S = 1.0


def _first_at(f) -> Optional[float]:
    """`at` of the journal's first stamped line, or None (missing, unreadable, or no stamp in its first 100 lines: a
    torn first line must not stop the rotation for ever)."""
    try:
        with f.open("r", encoding="utf-8") as fh:
            for _, line in zip(range(100), fh.buffer):
                try:
                    at = json.loads(line).get("at")
                except (ValueError, AttributeError):
                    continue
                if _num(at):
                    return float(at)
    except OSError:
        pass
    return None


@contextlib.contextmanager
def _journal_locked(directory, name: str):
    """Yields True under LOCK_EX on <journal>.lock, False when it cannot be had within ADMISSIONS_LOCK_WAIT_S. A lock of
    its own: allocd journals a refusal without the reservation flock (t_c9fd9c5e). Always the innermost lock."""
    import fcntl
    try:
        fh = (directory / (name + ".lock")).open("a+")
    except OSError:
        yield False
        return
    with fh:
        deadline, got = time.monotonic() + ADMISSIONS_LOCK_WAIT_S, False
        while not got:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # process-helper: ok -- hermes-agent and the hosts get this file without file_lock.py
                got = True
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.005)
        yield got


def _rotate_journal(directory, name: str, lines: List[dict]) -> None:
    """Move a journal whose first line is ADMISSIONS_GEN_S older than the newest of ``lines`` to ``<name>.1``. The caller
    holds _journal_locked. The rename keeps the inode, so a writer that already opened the file loses nothing. A failed
    rename leaves the journal as it is."""
    first = _first_at(directory / name)
    newest = max((float(x["at"]) for x in lines if _num(x.get("at"))), default=None)
    if first is not None and newest is not None and newest - first > ADMISSIONS_GEN_S:
        with contextlib.suppress(OSError):
            os.replace(name, name + ".1", src_dir_fd=directory.fd, dst_dir_fd=directory.fd)


def _append_admissions(ap: Path, lines: List[dict], *, root=None) -> bool:
    """Append lifecycle lines DURABLY (fsync, Prism d91b204660f6) right after the fsync'd ledger write they describe.
    A failure is reported on stderr, never raised: the reservation change it describes already committed, and the
    reservation ledger (not this audit journal) is what admission accounting reads. -> True when every line is
    journaled (nothing to write counts), False when the append failed (t_1e5701d1: a tail keeps its row on False).
    Append and rotation share the journal's lock; an append that could not take it writes and never rotates."""
    if not lines:
        return True
    if JOURNALED is not None:
        JOURNALED(lines)
    try:
        stage = _durability()._stage
        with _ledger_directory(ap, root=root) as directory, contextlib.ExitStack() as opened:
            with _journal_locked(directory, ap.name) as held:
                if held:
                    _rotate_journal(directory, ap.name, lines)
                fh = opened.enter_context((directory / ap.name).open("a"))
                lines = _not_yet_journaled(directory / ap.name, lines, directory / (ap.name + ".1"))
                # t_1e5701d1 (5f10fec47e05): a torn earlier append left a line with no newline; start a new line rather
                # than glue this record onto the fragment
                lead = "" if _ends_in_newline(directory / ap.name, fh) else "\n"
                # Even a duplicate may be a flushed but unsynced line. Retry both fsyncs.
                # t_2f30f5b5: the append and its fsyncs are their own stages
                with stage("admissions_write"):
                    fh.write(lead + "".join(json.dumps(x, sort_keys=True) + "\n" for x in lines))
                    fh.flush()
            with stage("admissions_fsync"):
                os.fsync(fh.fileno())
                os.fsync(directory.fd)
        return True
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"placement: admissions journal {ap} not written ({len(lines)} line(s) lost): {exc}\n")
        return False


def _ends_in_newline(f, writer) -> bool:
    """True when the journal is empty or its last byte is a newline, or it cannot be read (a write-only journal
    appends as before rather than lose the record; Prism c4e4c6980558). False when ``f`` is no longer the file
    ``writer`` has open: a rotation ran between the two opens (an append without the journal lock), so its end is
    unknown and a blank line is the safe answer."""
    try:
        with f.open("r", encoding="utf-8") as fh:    # a RootFile opens "r"/"a" only; read the bytes via .buffer
            if os.fstat(fh.fileno()).st_ino != os.fstat(writer.fileno()).st_ino:
                return False
            if fh.buffer.seek(0, os.SEEK_END) == 0:
                return True
            fh.buffer.seek(-1, os.SEEK_END)
            return fh.buffer.read(1) == b"\n"
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _valid_release_line(row):
    line = row["release_line"]
    return (isinstance(line, dict) and type(line.get("_from")) is int
            and 0 <= line["_from"] <= sys.maxsize and line.get("decision") == "released"
            and line.get("reservation") == row["id"] and line.get("line_id") == row["id"] + ":released"
            and row.get("released_at") is not None and row.get("job_class") == COMMIT_CLASS)


def _journal_mark(ap: Path, *, root=None) -> dict:
    """{_from: the journal's size, _gen: its inode} now: where a line first appended after this moment can start."""
    try:
        with _ledger_directory(ap, root=root) as directory:
            st = (directory / ap.name).stat()
            return {"_from": int(st.st_size), "_gen": int(st.st_ino)}
    except OSError:
        # Audit availability must never prevent the reservation release itself.
        return {"_from": 0}


def _spans(f, older, lines: List[dict]) -> List[tuple]:
    """[(journal file, byte to scan from)] that can hold a line marked by _journal_mark. The mark names the generation
    it was taken in: when that one is now ``older`` (.1), the line is in its rest or anywhere in the current file. A
    mark with no _gen (booked before t_bdaf6926) is read as before: a file shorter than _from was rotated."""
    start = min(int(x["_from"]) for x in lines)
    st, gens = f.stat(), {x.get("_gen") for x in lines}
    if gens == {st.st_ino} or (gens == {None} and st.st_size >= start):
        return [(f, start if st.st_size >= start else 0)]
    try:
        size = older.stat().st_size if older is not None else None
    except OSError:
        size = None
    return ([] if size is None else [(older, start if size >= start else 0)]) + [(f, 0)]


def _not_yet_journaled(f, lines: List[dict], older=None) -> List[dict]:
    """18d0f53d4c8f: a line carrying ``_from`` (a released tail's ``released`` line, kept in its durable row) is
    re-emitted by every retry and by the tail's prune; it is written only when no line with its ``line_id`` follows
    byte ``_from`` (the journal size before its first append), so a lost OR a landed-but-unacknowledged append ends as
    exactly one line. Callers hold the ledger flock, so the check and the append are one step.
    A line counts only when it parses and its ``line_id`` IS the key (t_1e5701d1, 5f10fec47e05): a torn or glued
    line that merely contains the key does not. A whole record missing only its final newline (the last line of
    the journal) counts too: the caller's append writes that newline (0d2d170029bf, t_ffe5afaf).
    ``older`` = the generation before ``f``: a rotation since the mark can have moved the line there (_spans)."""
    once = [x for x in lines if "_from" in x]
    if not once:
        return lines
    missing = {x["line_id"] for x in once}
    for part, start in _spans(f, older, once):
        with part.open("r", encoding="utf-8") as fh:
            fh.buffer.seek(start)
            for line in fh.buffer:
                if any(json.dumps(k).encode() in line for k in missing):
                    try:
                        got = json.loads(line)
                    except ValueError:
                        got = None
                    if isinstance(got, dict) and isinstance(got.get("line_id"), str):
                        missing.discard(got["line_id"])
                if not missing:
                    break
    return [{k: v for k, v in x.items() if k not in ("_from", "_gen")} for x in lines
            if "_from" not in x or x["line_id"] in missing]


def _ledger_line(*, at: float, host, consumer: str, job_id, fp: Footprint, decision: str, reason: Optional[str],
                 band: Optional[str] = None, reservation: Optional[str] = None, **extra) -> dict:
    """ONE admissions.jsonl row (allocation 2.3): at, host, consumer, job id, footprint, band at admission,
    decision, reason. ``ram_gb`` / ``threads`` stay top-level for rows read before 2.3."""
    return {"at": at, "host": host, "consumer": consumer, "job_id": job_id, "footprint": dataclasses.asdict(fp),
            "ram_gb": fp.ram_gb, "threads": fp.threads, "band": band, "decision": decision, "reason": reason,
            "reservation": reservation, **extra}


def _prune(rows: List[dict], now: float, ap: Optional[Path] = None, *, root=None) -> tuple:
    """(live rows, ``expired`` ledger lines for rows whose TTL lapsed unreleased): the reaper, like claim_expires.
    A released row was already logged by release(); a released commitment tail (t_1e926b86) re-offers its own
    ``released`` line, written only if its first append never landed (18d0f53d4c8f), never an ``expired`` one.
    With ``ap`` (the admissions journal; the caller holds the ledger flock) an ended tail's line is appended HERE,
    and the row is dropped only when that append reports success; otherwise it is kept, not live, for the next
    prune (t_1e5701d1, 15c84ebfe150). The release it describes committed in an earlier ledger write."""
    live, gone, tails = [], [], []
    for r in rows:
        if _row_live(r, now):
            live.append(r)
        elif isinstance(r.get("release_line"), dict):
            if ap is None:
                gone.append(dict(r["release_line"]))
            else:
                tails.append(r)
        elif not r.get("released") and r.get("released_at") is None:
            lapsed = _commit_until(r) if r.get("job_class") == COMMIT_CLASS else float(r["until"])
            gone.append(_ledger_line(at=now, host=r["host"], consumer=r["consumer"], job_id=r.get("job_id"),
                                     fp=_row_footprint(r), decision="expired", reservation=r["id"], phase=row_phase(r),
                                     kind=row_kind(r),
                                     reason=f"ttl lapsed at {lapsed:.0f} without renew/release"))
    if tails and not _append_admissions(ap, [dict(r["release_line"]) for r in tails], root=root):
        live.extend(tails)
    return live, gone


def live_reservations(path=None, *, now: Optional[float] = None, table: Optional[HostTable] = None,
                      cpu_seen_after_s: Optional[float] = None, root: Optional[Path] = None) -> Dict[str, Footprint]:
    """{host: summed Footprint} of every reservation whose TTL has not expired and that was not released.
    With ``table`` the keys are canonical host ids (aliases summed). Raises LedgerError on a corrupt ledger.
    ``cpu_seen_after_s`` (the scorer passes LOAD1_WINDOW_S): a row booked at least that long ago contributes
    0 threads, because its process is in the sampled load1 already (t_bfb88c23); a row with no ``at`` keeps
    its threads. Memory, scratch and gpu are never aged. None = every live row in full (the promise).
    A video-editing hold is left out: its charge depends on the host's sample, so choose() adds it (_with_edit_hold)."""
    now = _now(now)
    doc = _read_ledger(reservations_path(path, root=root))
    out: Dict[str, Footprint] = {}
    for row in doc["rows"]:          # every row validated by _read_ledger
        if _row_live(row, now) and not _is_edit_row(row):
            key = (table.resolve(row["host"]) or row["host"]) if table else row["host"]
            fp = _row_footprint(row)
            if cpu_seen_after_s is not None and _num(row.get("at")) and now - float(row["at"]) >= cpu_seen_after_s:
                fp = dataclasses.replace(fp, threads=0.0)
            prev = out.get(key)
            out[key] = prev.plus(fp) if prev else fp
    return out


def live_admissions(consumer: str, path=None, *, now: Optional[float] = None,
                    table: Optional[HostTable] = None, root: Optional[Path] = None) -> Dict[str, int]:
    """{host: number of LIVE reservations held by ``consumer``}: what a positive ``consumers.<c>.ceiling`` caps
    (Prism 696cce63). Same liveness and alias rules as live_reservations(); a row with no consumer is not counted."""
    now = _now(now)
    doc = _read_ledger(reservations_path(path, root=root))
    out: Dict[str, int] = {}
    for row in doc["rows"]:
        if _row_live(row, now) and row.get("consumer") == consumer and _counts_as_admission(row):
            key = (table.resolve(row["host"]) or row["host"]) if table else row["host"]
            out[key] = out.get(key, 0) + 1
    return out


def reserve(host: str, consumer: str, fp: Footprint, *, ttl_s: float, job_id: Optional[str] = None,
            path=None, now: Optional[float] = None, admissions_path=None, decision: Optional[Decision] = None, root: Optional[Path] = None) -> str:
    """Record ``fp`` against ``host`` for ``ttl_s`` seconds; returns the reservation id. Expired and released
    rows are pruned on every write. The pick is also appended to the admissions ledger (one line per pick).
    The default ``now`` is taken AFTER the lock is held: a lock wait longer than ``ttl_s`` must not write an
    already-expired row (Prism fe666f92). An explicit ``now`` is kept as given."""
    if not _num(ttl_s) or ttl_s <= 0:
        raise PlacementError(f"ttl_s must be a finite number > 0, not {ttl_s!r}")
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        return _reserve_unlocked(p, host, consumer, fp, ttl_s=ttl_s, job_id=job_id, now=now,
                                 admissions_path=admissions_path, decision=decision, root=root)


def _reserve_unlocked(p: Path, host: str, consumer: str, fp: Footprint, *, ttl_s: float, job_id, now: float,
                      admissions_path, decision: Optional[Decision], job_class: Optional[str] = None,
                      reservation_id: Optional[str] = None, root=None, hosts: Optional[dict] = None,
                      extra: Optional[dict] = None) -> str:
    if not _num(ttl_s) or ttl_s <= 0:
        raise PlacementError(f"ttl_s must be a finite number > 0, not {ttl_s!r}")
    if not isinstance(fp, Footprint):
        raise PlacementError("fp must be a Footprint")
    rid = reservation_id or uuid.uuid4().hex[:12]
    doc = _read_ledger(p)
    rows, expired = _prune(doc["rows"], now, admissions_path_for(p, admissions_path), root=root)
    row = {"id": rid, "host": host, "consumer": consumer, "job_id": job_id, "ram_gb": fp.ram_gb,
           "threads": fp.threads, "scratch_gb": fp.scratch_gb, "gpu_mb": fp.gpu_mb, "at": now, "until": now + float(ttl_s),
           **row_fields("capacity", consumer, now=now)}
    if job_class:
        row["job_class"] = job_class
    if extra:
        row.update(extra)           # commit_claim's commit_gb / resident (t_1e926b86); another kind's row_fields
    bad = _ledger_row_error(row)
    if bad:
        # never write a row the reader would reject: that would wedge every later admit/renew/release (Prism 0824b4b2)
        raise PlacementError(f"invalid reservation ({bad}); ledger left unchanged")
    rows.append(row)
    _write_ledger(p, {"schema": SCHEMA, "rows": rows}, root=root)
    chosen = next((r for r in decision.rows if r.host == host), None) if decision else None
    # admission_mode on every decision line, so a readback reads the mode off the ledger (t_f73c65a8); a pin booked
    # without a decision carries None (no mode decided it)
    extra = {"rule": decision.rule, "hosts": decision.as_row()["hosts"]} if decision else {}
    if hosts is not None and not decision:
        extra["hosts"] = hosts       # a pin's own reading (allocd door start, t_f8d7c0c2); a decision writes its own
    extra["admission_mode"] = (decision.mode or None) if decision else None
    _append_admissions(admissions_path_for(p, admissions_path), expired + [_ledger_line(
        at=now, host=host, consumer=consumer, job_id=job_id, fp=fp, decision="admitted", reservation=rid,
        band=band_of(chosen, fp) if chosen else None, ttl_s=float(ttl_s),
        reason=(f"{decision.rule}: fits with live reservations" if decision else "booked without a decision (pin)"),
        **extra)], root=root)
    return rid


# job -> (reason signature, at) of its last ``deferred`` line, per admissions file (one dispatcher = one process)
_DEFERRED_SEEN: Dict[tuple, tuple] = {}


def _deferred_line(ap: Path, d: Decision, *, job_id, now: float) -> List[dict]:
    """The ``deferred`` line for a refusal, or [] when this job already logged the same refusal within
    DEFERRED_REEMIT_S (a card waiting through 60 ticks is one line, not 60)."""
    why = "; ".join(f"{r.host} {r.reason}" for r in d.rows if not r.eligible)
    reason = f"{d.reason}: {why}" if why else d.reason
    # the signature is the refusal CLASS, not its magnitude: "no_headroom:cpu -2.0 cores" and "-12.0 cores" are the
    # same reason, or a storm re-logs every retry as the live load moves (t_39c8a948, drill D5)
    key, sig = (str(ap), d.consumer, job_id), re.sub(r"-?\d+(?:\.\d+)?", "#", reason)
    seen = _DEFERRED_SEEN.get(key)
    if job_id is not None and seen and seen[0] == sig and now - seen[1] < DEFERRED_REEMIT_S:
        return []
    if len(_DEFERRED_SEEN) > 4096:       # bounded: a long-lived dispatcher forgets, at worst re-logs once
        _DEFERRED_SEEN.clear()
    _DEFERRED_SEEN[key] = (sig, now)
    return [_ledger_line(at=now, host=None, consumer=d.consumer, job_id=job_id, fp=d.footprint, decision="deferred",
                         reason=reason, hosts=d.as_row()["hosts"], admission_mode=d.mode or None)]


def admit(table: HostTable, consumer: str, samples: Mapping[str, Optional[Sample]], *, ttl_s: float,
          job_id: Optional[str] = None, path=None, admissions_path=None, now: Optional[float] = None,
          root: Optional[Path] = None, **choose_kw):
    """ONE locked transaction: read the live ledger, choose(), reserve() (Prism P1 02405b39 / b7233dbf).
    Two dispatchers admitting concurrently serialize on the ledger lock, so the second sees the first's
    reservation. Returns (Decision, reservation id or None). ``choose_kw`` = choose()'s keyword arguments.
    The default ``now`` is resolved AFTER the lock is held (Prism fe666f92), and every sample's age is re-checked
    against it (``stale_after_s``, default 60 s; Prism baba105e): a sample that went stale while this admit waited
    on the lock closes its host instead of admitting on outdated capacity."""
    if not _num(ttl_s) or ttl_s <= 0:
        raise PlacementError(f"ttl_s must be a finite number > 0, not {ttl_s!r}")
    stale_after_s = choose_kw.pop("stale_after_s", DEFAULT_STALE_AFTER_S)
    # Router Core (t_552773f1), both opt-in, default off = unchanged for every existing caller:
    # reuse_job: a live row of this (consumer, job_id) is returned as is (an admit whose reply was lost, asked again
    #   by allocd or by alloc_client's fallback on the same ledger, never books the job twice).
    # extra_reserved: {host: Footprint} held back for THIS decision only, never written (allocd's P0 reserve).
    # lock_timeout_s: bounded flock wait (LockTimeout on expiry) for alloc_client's fallback; None = block.
    reuse_job = bool(choose_kw.pop("reuse_job", False))
    extra_reserved = choose_kw.pop("extra_reserved", None) or {}
    lock_timeout_s = choose_kw.pop("lock_timeout_s", None)
    mode = choose_kw.pop("mode", None) or admission_mode(root=root)
    snapshot = history_snapshot(root=root) if mode == "utilization" and choose_kw.get("history") is None else None
    p = reservations_path(path, root=root)
    with _locked(p, lock_timeout_s, root=root):
        now = _now(now)
        if snapshot is not None:
            choose_kw["history"] = history_window(snapshot, now)
        if reuse_job and job_id is not None:
            for row in _read_ledger(p)["rows"]:
                # a coordination row (allocd /lease, host _fleet) is never work: a /admit whose job_id equals a fence
                # holder must not get the fence back (Prism b6542bbfc43b on #5643)
                if _row_live(row, now) and row["consumer"] == consumer and row.get("job_id") == job_id \
                        and row["host"] != COORDINATION_HOST:
                    pin = choose_kw.get("pin")              # FAB-X1: a pin is that host or nothing, a held row included
                    if pin is not None and (table.resolve(pin) or pin) != (table.resolve(row["host"]) or row["host"]):
                        return Decision(None, f"pin_job_live_elsewhere: this job holds a live row on {row['host']}, "
                                              f"the pin is {pin}", [], consumer, _row_footprint(row)), None
                    return Decision(row["host"], "", [], consumer, _row_footprint(row), rule="reuse"), row["id"]
        resv = live_reservations(p, now=now, table=table, cpu_seen_after_s=LOAD1_WINDOW_S, root=root)
        for k, v in extra_reserved.items():
            hid = table.resolve(k) or k
            resv[hid] = resv[hid].plus(v) if hid in resv else v
        used = live_admissions(consumer, p, now=now, table=table, root=root)    # positive ceilings count live admissions (696cce63)
        if mode == "utilization":
            # the held-back reserve is a lease whether or not the caller supplied its own (Prism 8d9b939dcb9f)
            base = choose_kw.get("leases")
            choose_kw["leases"] = (list(base) if base is not None else ledger_leases(p, now=now, table=table, root=root)) \
                + held_leases(extra_reserved, table)
        else:
            choose_kw["leases"] = _legacy_leases(choose_kw.get("leases"), p, table, now, root)     # this ledger's
        d = choose(table, consumer, samples, reservations=resv, admitted=used, now=now,
                   stale_after_s=stale_after_s, mode=mode, **choose_kw, root=root)
        if not d.host:
            ap = admissions_path_for(p, admissions_path)
            _append_admissions(ap, _deferred_line(ap, d, job_id=job_id, now=now), root=root)
            return d, None
        fp_res, jclass = d.footprint, None
        row = next((r for r in d.rows if r.host == d.host), None)
        if mode == "utilization" and row is not None and row.need is not None:
            # the lease is the ESTIMATE for this class on this host, not the declared default (Ace 15:5x point 2)
            fp_res = Footprint(ram_gb=row.need.ram_gb, threads=row.need.cpus, scratch_gb=d.footprint.scratch_gb,
                               gpu_mb=row.need.gpu_mib)
            jclass = job_class_for(consumer, choose_kw.get("job"))
        rid = _reserve_unlocked(p, d.host, consumer, fp_res, ttl_s=ttl_s, job_id=job_id, now=now,
                                admissions_path=admissions_path, decision=d, job_class=jclass, root=root)
    return d, rid


def _check_owner(rows: List[dict], reservation_id: str, owner: Optional[str]) -> None:
    """``owner`` given: the row must be that consumer's, verified under the same lock as the mutation (Prism
    dc3cb6019576: an ownership read that failed earlier must never let alloc_client's fallback touch another
    consumer's row). An absent row is not a mismatch (the caller sees False)."""
    if owner is None:
        return
    for r in rows:
        if r.get("id") == reservation_id and r.get("consumer") != owner:
            raise OwnerMismatch(f"reservation {reservation_id} belongs to {r.get('consumer')!r}, not {owner!r}")


def restore_existing_unlocked(path: Path, authorized: Mapping, *, ttl_s: float, now: float,
                              sample=None, table=None, root=None):
    """Caller holds demand writer THEN ledger lock and validates durable authority.

    Existing use is accounted even with zero new-start headroom. Preserve original
    at (settled CPU age), exact footprint, owner and RID; never mint a new charge ID.
    """
    if _ledger_row_error(authorized) or not _num(ttl_s) or not 1 <= ttl_s <= 1800:
        raise PlacementError('invalid existing-work authority')
    doc = _read_ledger(path)
    rows, expired = _prune(doc['rows'], now, admissions_path_for(path), root=root)
    # a tail kept past its end (its release line not journaled yet, t_1e5701d1) is neither a match nor booked
    # (Prism a9577c0dc758)
    matches = [r for r in rows if _row_live(r, now) and (r['id'] == authorized['id'] or (
               r['consumer'] == authorized['consumer'] and row_kind(r) == 'start'
               and row_unit_id(r) == row_unit_id(authorized)))]
    if len(matches) > 1 or (matches and any(matches[0].get(k) != authorized.get(k)
            for k in ('id', 'host', 'consumer', 'job_id', 'threads', 'ram_gb', 'gpu_mb', 'scratch_gb'))):
        raise PlacementError('existing-work ledger identity conflict')
    row = matches[0] if matches else dict(authorized)
    if not matches:
        rows.append(row)
    row['until'] = max(float(row['until']), now + float(ttl_s))
    _write_ledger(path, {'schema': SCHEMA, 'rows': rows}, root=root)
    deficit = {}
    if sample is not None and table is not None:
        domain = domain_of(table, row['host'])
        booked = [r for r in rows if _row_live(r, now) and table.declared_id(r['host']) in domain]
        if _num(sample.mem_available_gb):
            deficit['ram_gb'] = max(0.0, sum(r['ram_gb'] for r in booked) - sample.mem_available_gb)
        if _num(sample.scratch_free_gb):
            deficit['scratch_gb'] = max(0.0, sum(r.get('scratch_gb', 0) for r in booked) - sample.scratch_free_gb)
        if _num(sample.cpu_busy) and _num(sample.ncpu):
            deficit['cpus'] = max(0.0, (sample.cpu_busy - admission.HOST_LINE) * sample.ncpu)
    _append_admissions(admissions_path_for(path), expired + [_ledger_line(
        at=now, host=row['host'], consumer=row['consumer'], job_id=row.get('job_id'),
        fp=_row_footprint(row), decision='reconciled', reservation=row['id'],
        reason='existing-work accounting restored from durable authorization',
        restored=not bool(matches), deficit=deficit or None)], root=root)
    return row, bool(matches)


def renew(reservation_id: str, *, ttl_s: float, path=None, now: Optional[float] = None, admissions_path=None,
          lock_timeout_s: Optional[float] = None, owner: Optional[str] = None, root: Optional[Path] = None) -> bool:
    """Extend a LIVE reservation to ``now + ttl_s`` (a lease the holder keeps renewing while its job runs, so a
    run longer than any fixed TTL stays counted; a holder that dies stops renewing and the row lapses; Prism
    796aae4f). False when the row is gone, expired or released (it is never resurrected)."""
    if not _num(ttl_s) or ttl_s <= 0:
        raise PlacementError(f"ttl_s must be a finite number > 0, not {ttl_s!r}")
    p = reservations_path(path, root=root)
    with _locked(p, lock_timeout_s, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        _check_owner(doc["rows"], reservation_id, owner)
        rows, expired = _prune(doc["rows"], now, admissions_path_for(p, admissions_path), root=root)
        hit = False
        for r in rows:
            if r["id"] == reservation_id:
                hit = _renew_row(r, now, ttl_s)
        if hit or expired:
            _write_ledger(p, {"schema": SCHEMA, "rows": rows}, root=root)
            _append_admissions(admissions_path_for(p, admissions_path), expired, root=root)
    return hit


def _renew_row(r: dict, now: float, ttl_s: float) -> bool:
    """Extend one live row to now + ttl_s. A commitment only while its producer may (Prism b665991a6b67): a released
    tail or a lapsed claim's accounting tail is never renewed, and its deadline moves with its accounting end."""
    if r.get("job_class") == COMMIT_CLASS:
        if not _commit_open(r, now):
            return False
        r["commit_until"] = max(_commit_until(r), now + float(ttl_s))
    r["until"] = max(float(r["until"]), now + float(ttl_s))
    if _is_edit_row(r):
        r["until"] = min(r["until"], float(r["limit"]), now + EDIT_TTL_S)
    return True


@contextlib.contextmanager
def _ci_start_record(reservation_id: str, p: Path, root: Optional[Path]):
    """The durable record a CI start is restored from (/demand/recover-existing), held under the demand writer lock,
    which comes before the ledger lock. Yields (accounting row, save), or (None, None) for another consumer's row,
    which takes no writer lock. An absent row takes it: a recovery may be restoring it now."""
    if p.resolve() != reservations_path(root=root).resolve() or any(
            r["id"] == reservation_id and str(r["consumer"]).split("@", 1)[0] != "ci" for r in _read_ledger(p)["rows"]):
        yield None, None
        return
    try:
        from . import admission_demand as dm
    except ImportError:
        import admission_demand as dm
    base = fleet_root(root=root)
    if not (base / dm.DEMAND_REL / "ci.json").exists():
        yield None, None
        return
    with dm._writer(base) as directory:
        stored = dm._existing(directory / "ci.json", "ci", base)
        records = dm.consumed_units(stored)
        kept = next((v["accounting"] for v in records.values() if v.get("reservation_id") == reservation_id
                     and isinstance(v.get("accounting"), dict)), None)

        def save():
            stored["consumed"] = records
            dm._replace(directory / "ci.json", stored)
        yield kept, save


def started(reservation_id: str, start_ref: str, *, owner: Optional[str] = None, now: Optional[float] = None,
            path=None, root: Optional[Path] = None) -> Optional[dict]:
    """The holder says its job runs, as ``start_ref`` (container id, unit name or run id). -> {phase, phase_at}, or None
    when the row is gone (renew()'s rule). Said again it changes nothing; another ref is StartRefConflict. It moves no
    deadline and no charge. A CI start is written to its durable record first and judged by it, so a lapsed row that is
    restored still says it started, and a half-written start is finished as first told (Prism 9afa4528623e,
    dccb20d2db1a)."""
    p = reservations_path(path, root=root)
    with _ci_start_record(reservation_id, p, root) as (kept, save), _locked(p, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        _check_owner(doc["rows"], reservation_id, owner)
        row = next((r for r in doc["rows"] if r["id"] == reservation_id and _row_live(r, now)), None)
        if row is None or (row.get("job_class") == COMMIT_CLASS and not _commit_open(row, now)):
            return None
        # the durable record goes first: when the ledger write after it failed, only the record knows the start
        known = kept if kept is not None and row_phase(kept) == "started" else row
        if row_phase(known) != "started":
            known = {"phase": "started", "phase_at": now, "start_ref": start_ref}
            if kept is not None:
                kept.update(known)
                save()
        elif known.get("start_ref") != start_ref:
            raise StartRefConflict(f"{reservation_id}: already started as {known.get('start_ref')!r}, not {start_ref!r}")
        told = {k: known[k] for k in ("phase", "phase_at", "start_ref")}
        if any(row.get(k) != v for k, v in told.items()):
            row.update(told)
            _write_ledger(p, {"schema": doc.get("schema", SCHEMA), "rows": doc["rows"]}, root=root)
        return {"phase": row["phase"], "phase_at": row["phase_at"]}


def renew_many(items: List[tuple], *, path=None, now: Optional[float] = None, admissions_path=None,
               root: Optional[Path] = None) -> list:
    """t_2b90a362: renew() for a BATCH of ``(reservation_id, ttl_s, owner)`` under ONE ledger flock: one read, one
    durable (fsync'd) ledger write and one admissions append for the whole batch, so N concurrent renewals hold the
    flock once instead of N times. Each item gets exactly what renew() would have answered for it: True / False, or
    the exception it raised (an OwnerMismatch or a bad ttl_s is that item's alone and changes nothing for it). A
    ledger fault (LedgerError, OSError) raises for the whole batch, before anything is written."""
    out: list = [None] * len(items)
    todo = []
    for i, (rid, ttl_s, owner) in enumerate(items):
        if not _num(ttl_s) or ttl_s <= 0:
            out[i] = PlacementError(f"ttl_s must be a finite number > 0, not {ttl_s!r}")
        else:
            todo.append(i)
    if not todo:
        return out
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        rows, expired = _prune(doc["rows"], now, admissions_path_for(p, admissions_path), root=root)
        hit = False
        for i in todo:
            rid, ttl_s, owner = items[i]
            try:
                _check_owner(doc["rows"], rid, owner)
            except OwnerMismatch as exc:
                out[i] = exc
                continue
            out[i] = False
            for r in rows:
                if r["id"] == rid and _renew_row(r, now, ttl_s):
                    out[i] = hit = True
        if hit or expired:
            _write_ledger(p, {"schema": SCHEMA, "rows": rows}, root=root)
            _append_admissions(admissions_path_for(p, admissions_path), expired, root=root)
    return out


#: FWA instrumentation spec I-9 (plans/2026-10-19_fwa-instrumentation-SPEC.md, D-10): the (consumer, actual_source)
#: pairs whose producer measures the LEASE host. Anything else is refused: a Studio-side kanban measurement would
#: poison class-usage.jsonl for a pool-host lease (Momus CB-1). t_d0c8e8f0 (FWA gap 4) adds one producer per
#: consumer, each measured ON the host it ran on: kanban/athena = the worker's cgroup scope or its process-tree sum
#: sampled there (Q4-A), ci = the runner container's docker stats at exit, prism = the review arm's container.
ACTUAL_SOURCES = frozenset({("test-gate", "cgroup"),
                            ("kanban", "cgroup"), ("kanban", "pidtree"), ("athena", "cgroup"), ("athena", "pidtree"),
                            ("ci", "docker"), ("prism", "docker"),
                            ("worker-heavy", "pidtree")})     # t_c882e071: scripts/worker_heavy.py, on the lease host
#: The t_d0c8e8f0 producers run off the lease's own process (CB-1's shape), so their actual must NAME the host it was
#: measured on (``actual["host"]``) and that host must be the lease's: a measurement of another box is refused. The
#: test-gate cgroup producer is the remote agent inside the lease's own scope (I-9 v0.1) and keeps its contract.
HOST_BOUND_SOURCES = ACTUAL_SOURCES - {("test-gate", "cgroup")}
#: t_c882e071: any pool worker may book as worker-heavy, so its measurement counts only for a class of its own
#: namespace, never for one another consumer is priced by.
WORKER_HEAVY_CLASS_PREFIX = "worker-heavy:"


class ActualRefused(PlacementError):
    """release(actual=) with an actual_source the I-9 allow-list does not accept for the row's consumer."""


def _same_host(measured, lease_host) -> bool:
    """A host-bound actual names the host it was measured on; it must be the lease's host id (case-insensitive:
    a Linux hostname can read HOST-A for the table's host-a). Absent / not a string = refused."""
    return isinstance(measured, str) and bool(measured) and measured.strip().lower() == str(lease_host or "").lower()


def release(reservation_id: str, *, root: Optional[Path] = None, **kwargs) -> bool:
    """Fence recoverable CI work before deleting its charge, even after ledger pruning.

    All release callers (HTTP and local fallback) use demand-writer -> ledger order.
    Fence-first failure leaves a conservative charge; a retry completes deletion.
    """
    import inspect
    inspect.signature(_release_ledger).bind(reservation_id, **kwargs)
    if kwargs.get('now') is not None:
        _now(kwargs['now'])  # reject invalid clocks before persisting retirement
    try:
        from . import admission_demand as dm
    except ImportError:
        import admission_demand as dm
    canonical = reservations_path(root=root).resolve()
    if kwargs.get('path') is not None and reservations_path(kwargs['path'], root=root).resolve() != canonical:
        return _release_ledger(reservation_id, **kwargs, root=root)
    kwargs['path'] = canonical
    if not (fleet_root(root=root) / dm.DEMAND_REL / 'ci.json').exists():
        return _release_ledger(reservation_id, **kwargs, root=root)
    with dm._writer(fleet_root(root=root), timeout_s=kwargs.get('lock_timeout_s')) as directory:
        p = directory / 'ci.json'
        stored = dm._existing(p, 'ci', fleet_root(root=root))
        records = dm.consumed_units(stored)
        hit = next((v for v in records.values() if v.get('reservation_id') == reservation_id
                    and isinstance(v.get('accounting'), dict)), None)
        if hit is not None:
            if kwargs.get('owner') != hit['accounting']['consumer']:
                raise OwnerMismatch('existing-work release requires original owner')
            if kwargs.get('actual') is not None:
                consumer = str(hit['accounting']['consumer']).split('@', 1)[0]
                source = kwargs.get('actual_source') or 'none'
                pair = (consumer, source)
                lease_host = hit['accounting'].get('host')
                if pair not in ACTUAL_SOURCES or (pair in HOST_BOUND_SOURCES
                                                  and not _same_host(kwargs['actual'].get('host'), lease_host)):
                    raise ActualRefused(f'actual_source {source} cannot measure host {lease_host} '
                                        f'for consumer {consumer}')
            hit['released'] = True
            stored['consumed'] = records
            if LEDGER_FIRST is not None and LEDGER_FIRST():
                # allocd as the role holder (t_18383832, reader F3): its fence is asked at each lock, and a refusal
                # at the second one must not leave the record written. So the ledger lock is taken BEFORE the write
                with _locked(canonical, kwargs.get('lock_timeout_s'), root=root):
                    dm._replace(p, stored)
                    return _release_ledger(reservation_id, **kwargs, root=root, _held=True)
            dm._replace(p, stored)
        return _release_ledger(reservation_id, **kwargs, root=root)


def _release_ledger(reservation_id: str, *, path=None, now: Optional[float] = None, admissions_path=None,
            lock_timeout_s: Optional[float] = None, owner: Optional[str] = None, actual: Optional[Mapping] = None,
            usage_path=None, actual_source: Optional[str] = None, root: Optional[Path] = None,
            commit_tail: Optional[dict] = None, _held: bool = False) -> bool:
    """End a reservation (the job ended); True when it was live. Logged as a ``released`` ledger line.
    ``_held``: release() already holds this ledger's lock.
    A commitment (t_1e926b86) whose guests were seen resident within SAMPLE_STALE_AFTER_S stays as a released tail
    until that reading + SAMPLE_STALE_AFTER_S (``commit_tail`` gets {tail_until}); the tail-or-delete choice and its
    one ``released`` line are made here, under the flock. A repeated release of a tail is True with no second line;
    a commitment past its deadline is False and keeps its accounting tail.
    ``owner``: refuse (OwnerMismatch) a row booked by another consumer, checked under the lock.
    ``actual`` {cpus, ram_gb, gpu_mib}: the job's MEASURED peak (cgroup / pid tree), appended to the class-usage
    ledger next to the lease's estimate, so the next estimate() for (class, host) moves (Ace 15:5x point 4).
    ``actual_source``: who measured it; (row consumer, source) must be in ACTUAL_SOURCES (I-9), None = "none".
    A refused actual raises ActualRefused before anything is written (callers that must end the lease anyway
    release again without ``actual``: allocd and alloc_client do)."""
    p = reservations_path(path, root=root)
    with contextlib.nullcontext() if _held else _locked(p, lock_timeout_s, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        _check_owner(doc["rows"], reservation_id, owner)
        if actual is not None:
            src = actual_source or "none"
            for r in doc["rows"]:
                if r.get("id") != reservation_id:
                    continue
                pair = (str(r.get("consumer", "")).split("@", 1)[0], src)
                if pair not in ACTUAL_SOURCES or (pair in HOST_BOUND_SOURCES
                                                  and not _same_host(actual.get("host"), r.get("host"))):
                    raise ActualRefused(f"actual_source {src} cannot measure host {r.get('host')} "
                                        f"for consumer {r.get('consumer')}"
                                        + (f" (measured on {actual.get('host')!r})" if pair in ACTUAL_SOURCES else ""))
                if pair[0] == "worker-heavy" and not str(r.get("job_class")).startswith(WORKER_HEAVY_CLASS_PREFIX):
                    raise ActualRefused(f"worker-heavy cannot measure class {r.get('job_class')}")
        live, lines = _prune(doc["rows"], now, admissions_path_for(p, admissions_path), root=root)
        rows, done, ok = [], [], False
        for r in live:
            if r.get("id") != reservation_id:
                rows.append(r)
                continue
            tail = None
            if r.get("job_class") == COMMIT_CLASS:
                if r.get("released_at") is not None or not _commit_open(r, now):
                    rows.append(r)                    # a tail already released, or a lapsed claim's accounting
                    ok = r.get("released_at") is not None
                    if isinstance(r.get("release_line"), dict):
                        lines.append(dict(r["release_line"]))     # journaled once, whichever retry lands it
                    if ok and commit_tail is not None:
                        commit_tail["tail_until"] = float(r["until"])
                    continue
                tail = _commit_tail_end(r)
                tail = tail if tail is not None and tail > now else None
            lines.append(_ledger_line(at=now, host=r["host"], consumer=r["consumer"], job_id=r.get("job_id"),
                                      fp=_row_footprint(r), decision="released", reservation=r["id"], phase=row_phase(r),
                                      kind=row_kind(r),
                                      reason=f"held {now - float(r.get('at') or now):.0f}s"))
            done.append(r)
            ok = True
            if tail is not None:
                # the tail's line rides in its durable row until the row ends (18d0f53d4c8f)
                lines[-1] = r["release_line"] = {**lines[-1], "line_id": f"{r['id']}:released",
                                                 **_journal_mark(admissions_path_for(p, admissions_path), root=root)}
                r["until"], r["released_at"] = tail, now
                rows.append(r)
                if commit_tail is not None:
                    commit_tail["tail_until"] = tail
        _write_ledger(p, {"schema": SCHEMA, "rows": rows}, root=root)
        _append_admissions(admissions_path_for(p, admissions_path), lines, root=root)
        # the measurement only after the release committed: a failed ledger write must not leave a usage row
        # that a retried release() appends again (Prism ca81355a9fd0 / f5f4e1fe5c62)
        for r in done:
            if actual:
                record_usage(r, actual, now=now, path=usage_path, root=root)
    return ok


def record_usage(row: Mapping, actual: Mapping, *, now: float, path=None, root: Optional[Path] = None) -> Optional[dict]:
    """One measured peak for a ledger row's (class, host), with the row's lease as the estimate. A malformed
    ``actual`` is reported on stderr and skipped: the release it rides on already committed."""
    try:
        est = admission.Estimate(cpus=float(row.get("threads") or 0), ram_gb=float(row.get("ram_gb") or 0),
                                 gpu_mib=float(row.get("gpu_mb") or 0), source="lease")
        # every axis the lease estimates must be measured: an unmeasured axis is never recorded as 0 (Prism
        # dd0cbea04139); gpu_mib absent = no GPU only when the lease estimated none (t_bc197d33)
        missing = [k for k in ("cpus", "ram_gb") + (("gpu_mib",) if est.gpu_mib > 0 else ()) if actual.get(k) is None]
        if missing:
            raise ValueError(f"actual is missing {','.join(missing)}: {dict(actual)!r}")
        vals = {k: actual[k] for k in ("cpus", "ram_gb")}
        vals["gpu_mib"] = 0.0 if actual.get("gpu_mib") is None else actual["gpu_mib"]
        # numbers only: float() would take JSON true as 1.0 and "2.5" as 2.5 (t_53e2d32c)
        if not all(_num(v) and v >= 0 for v in vals.values()):
            raise ValueError(f"actual must be finite numbers >= 0, not {dict(actual)!r}")
        vals = {k: float(v) for k, v in vals.items()}
        # the run's cpu-seconds / wall seconds (work_estimate's cpu_s / wall_s axes; a Prism review sends both,
        # t_e3260e9f) and a kanban run's raw memory peak: finite numbers >= 0 only, absent or malformed = not measured
        runs = {k: float(actual[k]) for k in ("cpu_s", "wall_s", "ram_peak_gb")
                if _num(actual.get(k)) and float(actual[k]) >= 0}
        # a door row's consumer is the pair identity <workload>@<host>: its class is the workload's (t_d0c8e8f0)
        klass = str(row.get("job_class") or job_class_for(str(row["consumer"]).split("@", 1)[0]))
        return admission.record_actual(class_usage_path(path, root=root), job_class=klass,
                                       host=row["host"], at=now, job_id=row.get("job_id"), estimated=est, **vals, **runs)
    except (OSError, ValueError, TypeError) as exc:
        sys.stderr.write(f"placement: class usage not recorded for {row.get('id')}: {exc}\n")
        return None


def reap(*, path=None, now: Optional[float] = None, admissions_path=None, root: Optional[Path] = None) -> int:
    """Drop every reservation whose TTL lapsed (its holder died without release) and log each as ``expired``;
    the number reaped. Idle ledgers are reaped by the holder's tick, not only by the next admit."""
    p = reservations_path(path, root=root)
    with _locked(p, root=root):
        now = _now(now)
        doc = _read_ledger(p)
        rows, expired = _prune(doc["rows"], now, admissions_path_for(p, admissions_path), root=root)
        if len(rows) != len(doc["rows"]):
            _write_ledger(p, {"schema": SCHEMA, "rows": rows}, root=root)
            _append_admissions(admissions_path_for(p, admissions_path), expired, root=root)
    return sum(1 for x in expired if x["decision"] == "expired")       # a tail's re-offered release is not a reap


def fmt_load(load: Optional[float], cores: int, threads: int) -> str:
    """Ace's notation: `N / Cc.Tt`."""
    return f"{'?' if load is None else '%g' % load} / {cores}c.{threads}t"
