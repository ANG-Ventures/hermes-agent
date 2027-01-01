"""The gateway dispatcher's per-tick gate contract (KWLB v0.1, PRD 5.2.3).

ONE ``GateTick`` per gateway tick, computed before the board loop and passed
to every board: the Studio band, the LOCAL allowance (an int whenever the
gate is enabled, 0 when paused or ``load1`` is unreadable) and ONE shared
``SpilloverPlan`` (or None). The Studio cost model sees LOCAL workers only
(PRD 5.2.4): ``observe(running_local)`` here, ``record_spawns(local)`` after
the board loop.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import dataclasses
import logging
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Mapping, Optional, Sequence, Tuple

from hermes_cli import kanban_records, record_switch
from hermes_cli import kanban_tick_steps as kts
from hermes_cli import kanban_load_gate as klg
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli import placement_ledger as pledger
from hermes_cli import allocation_policy as ppolicy
from hermes_cli.kanban_priority_faults import door_config_present, say_absent

logger = logging.getLogger("gateway.kanban_watchers")

WARN_INTERVAL_SECONDS = 300
_REMOTE_PIN_SQL = (
    "SELECT body FROM tasks WHERE status = 'ready' AND claim_lock IS NULL "
    "AND body LIKE '%host:%'"
)
_ORIGIN_SQL = ("SELECT 1 FROM tasks WHERE origin_host IS NOT NULL "
               "AND status IN ('ready','running','review') LIMIT 1")
_ORIGIN_PATHS_SQL = ("SELECT DISTINCT origin_host, workspace_path FROM tasks "
                     "WHERE origin_host IS NOT NULL AND status NOT IN ('done','archived')")
_READY_SQL = "SELECT 1 FROM tasks WHERE status = 'ready' AND claim_lock IS NULL LIMIT 1"
# Demand = cards a worker would actually be spawned for. no_worker=1 (operator-only) cards are dropped before spawn
# (Prism 8d48747ae751), and so are unassigned and human-lane cards (``human`` / ``human:<name>``, any case/space):
# the same rule as kanban_db.is_worker_assignee. t_365e5753 (2026-10-30): 135 ready human:apollo review cards were
# published as kanban demand 163 and held ~110 CI runners back on a CI host while 146 workflow runs queued.
_READY_COUNT_SQL = ("SELECT COUNT(*) FROM tasks WHERE status = 'ready' AND claim_lock IS NULL"
                    " AND COALESCE(no_worker, 0) = 0"
                    " AND TRIM(COALESCE(assignee, '')) <> ''"
                    " AND LOWER(TRIM(assignee)) <> 'human'"
                    " AND LOWER(TRIM(assignee)) NOT LIKE 'human:%'")
# Cards dispatch_once itself makes ready this tick, before its ready loop: a
# timed wake that is due (wake_due_scheduled) and a todo card whose blocks
# parents are all terminal (recompute_ready). An open ``after-merge`` parent
# counts as waking on purpose: the same tick may release it (PR merged), and
# an extra plan costs less than a released child placed with none.
_WAKING_SQL = (
    "SELECT 1 FROM tasks t WHERE (t.status = 'scheduled' AND t.next_eligible_at IS NOT NULL "
    "AND t.next_eligible_at <= CAST(strftime('%s','now') AS INTEGER)) "
    "OR (t.status = 'todo' AND NOT EXISTS (SELECT 1 FROM task_links l JOIN tasks p "
    "ON p.id = l.parent_id WHERE l.child_id = t.id AND COALESCE(l.kind,'blocks') = 'blocks' "
    "AND p.status NOT IN ('done','archived'))) LIMIT 1"
)


# Idle ticks (no plan needed) re-read the pool for health at most this often.
POOL_HEALTH_IDLE_S = 60.0


def pool_health(root, pool, last: Optional[bool] = None) -> Optional[bool]:
    """Page once (episode_pager, #logs) when the derived pool has ZERO usable
    hosts or a refused pool file; clear on recovery (t_c1c6eb0f).

    ``last`` is the state this process last delivered (True = paged bad, False =
    cleared healthy, None = unknown). A tick whose state equals ``last`` spawns
    nothing; a change, the first tick, or a failed send runs the pager. Returns
    the new ``last``. The home pager owns durable de-duplication across restarts.
    Non-fleet installs without the pager are a no-op.
    """
    bad = pool.refused is not None or not pool.pool_hosts
    if last is bad:
        return last
    script = root / "scripts" / "lib" / "episode_pager.py"
    if not script.is_file():
        if say_absent(script):
            logger.warning("kanban pool health: episode_pager.py missing at %s", script)
        return last
    args = ["page" if bad else "clear", "--producer", "kanban-pool-health",
            "--key", "pool-unavailable", "--via", "fleet-alert", "--severity", "notice",
            "--subsystem", "kanban-pool"]
    if bad:
        why = f"refused {pool.refused} file" if pool.refused is not None else "0 usable hosts"
        detail = "; ".join(pool.warnings) or "no host carries the kanban-worker role"
        args += ["--text", f"Kanban pool unavailable ({why}): nothing spills. {detail}"[:1800],
                 "--remind-h", "inf"]
    else:
        args += ["--resolve-text", f"Kanban pool recovered: {len(pool.pool_hosts)} usable hosts."]
    try:
        result = subprocess.run([sys.executable, str(script), *args],
                                stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace",
                                timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        logger.warning("kanban pool health pager unavailable", exc_info=True)
        return None
    if result.returncode:
        logger.warning("kanban pool health pager failed rc=%s: %s",
                       result.returncode, result.stderr[:300])
        return None
    return bad


def admitting_overflow(pool_cfg) -> bool:
    """``kanban.worker_pool.overflow`` (default true, t_7b1eca07): in the
    ``admitting`` band a portable card that finds no local slot goes to the
    pool. False = remote pins only while admitting (PRD 5.2.5, before)."""
    return not (isinstance(pool_cfg, dict) and pool_cfg.get("overflow", True) is False)


@dataclass(frozen=True)
class GateTick:
    band: str
    spill_reason: Optional[str]
    local_allowance: Optional[int]   # None ONLY when the gate is disabled
    spawn_paused: Optional[str]
    remote_plan: Optional[kwp.SpilloverPlan]


class _Every5Min:
    """One log line per message per 5 minutes."""

    def __init__(self) -> None:
        self._at: Dict[str, float] = {}

    def __call__(self, level: Callable, msg: str) -> None:
        now = time.monotonic()
        last = self._at.get(msg)
        if last is None or now - last >= WARN_INTERVAL_SECONDS:
            self._at[msg] = now
            level("%s", msg)


def running_split(ledger: Dict[str, Tuple[int, Dict[str, int]]]
                  ) -> Tuple[Optional[int], Dict[str, int]]:
    """``(running_local, running_remote_by_host)`` from ONE ledger pass.

    ``running_local = max(0, total - remote)``; None when no board was read
    (the gate then keeps plain floor(), as with an unknown count).
    """
    by_host: Dict[str, int] = {}
    for _t, hosts in (ledger or {}).values():
        for h, n in hosts.items():
            by_host[h] = by_host.get(h, 0) + int(n)
    if not ledger or any(t is None for t, _ in ledger.values()):
        # No board read, or ANY board unreadable: the local count is unknown
        # and the gate keeps its floor (never over-admit on an undercount).
        # Remote counts are still SUMMED across boards (Prism r10 :60).
        return None, by_host
    total = sum(t for t, _ in ledger.values())
    local = total - sum(by_host.values())
    if local < 0:
        logger.info("kanban load gate: running_local clamped (%d, %d)", total, sum(by_host.values()))
        local = 0
    return local, by_host


def read_signal_enabled(kanban_cfg) -> bool:
    """``kanban.placement.read_signal`` (default true): false = KWLB v0.1."""
    pl = kanban_cfg.get("placement") if isinstance(kanban_cfg, dict) else None
    return not (isinstance(pl, dict) and pl.get("read_signal", True) is False)


def any_origin(boards, connect) -> bool:
    """A live (ready, running, review) card on any board carries an
    ``origin_host`` (t_8bfdcc07)."""
    return _any_board(boards, connect,
                      lambda conn: conn.execute(_ORIGIN_SQL).fetchone() is not None)


def any_remote_pin(boards, connect, known_hosts=(), aliases=None) -> bool:
    """A ready card on any board pins a KNOWN pool host (``host:<id>`` or a
    registry alias of one, t_cb2b888d)."""
    if record_switch.mode("placement") != "on":
        return _any_board(boards, connect, lambda conn: any(
            (pin := kwp.resolve_pin(body, known_hosts, aliases)[0]) is not None
            and pin not in (kwp.PIN_ANY, kwp.PIN_STUDIO)
            for (body,) in conn.execute(_REMOTE_PIN_SQL).fetchall()))

    def pinned(conn):
        pins = (kwp.effective_pin(None, known_hosts, aliases, requirements=req)[0]
                for req in kanban_records.ready_requirements(conn).values())
        return any(pin not in (None, kwp.PIN_ANY, kwp.PIN_STUDIO) for pin in pins)

    return _any_board(boards, connect, pinned)


def origin_workspaces(boards, connect) -> Dict[str, list]:
    """host -> workspace paths of every live card holding continuation state
    on it, across boards (t_8bfdcc07). The pool probe reads their state."""
    out: Dict[str, list] = {}

    def collect(conn) -> bool:
        for host, path in conn.execute(_ORIGIN_PATHS_SQL).fetchall():
            if host and path and path not in out.setdefault(host, []):
                out[host].append(path)
        return False

    _any_board(boards, connect, collect)
    return out


def any_ready(boards, connect) -> bool:
    """A ready, unclaimed card on any board: overflow candidates exist."""
    return _any_board(boards, connect,
                      lambda conn: conn.execute(_READY_SQL).fetchone() is not None)


def any_waking(boards, connect) -> bool:
    """A card dispatch_once will make ready this tick (a due timed wake or a
    promotable todo) on any board: under ``placement.default: remote`` it
    needs the plan, or it is placed local-first with no plan."""
    return _any_board(boards, connect,
                      lambda conn: conn.execute(_WAKING_SQL).fetchone() is not None)


def _any_board(boards, connect, test) -> bool:
    for b in boards:
        slug = (b.get("slug") if isinstance(b, dict) else None) or "default"
        conn = None
        try:
            conn = connect(board=slug)
            if test(conn):
                return True
        except Exception:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return False


_OUT_OF_TICK_SQL = (
    "SELECT r.id, r.started_at, r.claim_lock FROM task_runs r WHERE r.started_at >= ? "
    f"AND {kwp.RUN_HOST_SQL} = ?")


def out_of_tick_local_starts(boards, connect, since: float, own_claimer: str) -> list:
    """``[(key, started_at)]`` of every LOCAL run (``RUN_HOST_SQL``)
    started at/after ``since`` on any board that THIS process did not claim
    (``task_runs.claim_lock`` != ``own_claimer``): a ``kanban admit``, a
    one-shot ``kanban dispatch`` or another dispatcher's spawn (t_32e8796a).
    The same rows ``kanban_ops._recent_local_starts`` books for the CLI path,
    minus this process's own spawns, which ``finish_tick`` already booked.
    ``key`` is ``(db path, run id)``. An unreadable board contributes nothing."""
    from hermes_cli import kanban_db as _kb

    out, seen = [], set()
    for b in boards or ():
        slug = (b.get("slug") if isinstance(b, dict) else None) or "default"
        conn = None
        try:
            path = str(_kb.kanban_db_path(slug).expanduser().resolve())
            if path in seen:
                continue
            seen.add(path)
            conn = connect(board=slug)
            for rid, started, lock in conn.execute(
                    _OUT_OF_TICK_SQL, (int(since), kwp.PIN_STUDIO)).fetchall():
                if lock != own_claimer:
                    out.append(((path, int(rid)), float(started)))
        except Exception:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return out


# How long a tick waits for the pool's probes: the muxed probe's own timeout, so a host that answers on its first
# try is read this tick exactly as before. Measured on the Studio 2026-12-29 (t_d8da4bc1): the 17 hosts asked one
# after the other cost 20.3 s, 14.1 s of it the one host that was off the network; asked at once the 16 that
# answered were done in 0.64 s.
PROBE_WAIT_S = float(kwp.PROBE_TIMEOUT_SECONDS)


class ProbeFanout:
    """The pool's ssh probes, one thread per host, so a host that is slow or gone does not hold the others'
    cards (t_d8da4bc1). The builder keeps one for the life of the process.

    :meth:`tick` starts a probe for every host the plan may ask and waits up to ``wait_s`` for the hosts whose
    last probe answered. A host whose last probe FAILED is not waited for: its probe runs on, and the tick reads
    what :func:`kwp.probe_host`'s memory holds. A host still unanswered when the tick moves on is never asked a
    second time while that probe runs, and reads this tick as a failed probe did: its last sample (load and
    pressure only) inside the grace ``kwp.PROBE_GRACE_FAILS`` / ``PROBE_GRACE_SECONDS``, else unreachable. Its
    answer, when it comes, is in the memory, and the next tick reads it once if that tick's own probe is
    unanswered too: a host that always answers after the wait is placed on one tick late, not never, and a host
    key that changed is still raised to the plan. An answer is late whenever its probe was started by an earlier
    tick, also when it ends while this tick waits. A late sample carries load and pressure and proves the paths it
    read were reached; only this tick's own probe may say a path is ``empty`` (that clears a card's origin). A late
    ``nonempty`` stands when the probe was started by the tick before (the worker's own start checks the
    workspace again); every other late state reads ``unknown``.
    Every unanswered host is logged."""

    def __init__(self, wait_s: float = PROBE_WAIT_S) -> None:
        self._wait_s = wait_s
        self._flights: Dict[str, concurrent.futures.Future] = {}
        self._tick = 0
        self._started: Dict[str, int] = {}         # host -> the tick that started its current flight
        self._read: set = set()                    # hosts whose current flight the plan has read
        # host -> (flight that ended after its tick moved on, the tick that started it), kept one tick
        self._late: Dict[str, Tuple[concurrent.futures.Future, int]] = {}

    @staticmethod
    def _fly(fut: concurrent.futures.Future, probe: Callable, host, kw: dict) -> None:
        try:
            fut.set_result(probe(host, **kw))
        # health: allow BLE001 -- the future carries it to the tick, raised where the plan asks (HostKeyChanged)
        except BaseException as exc:
            fut.set_exception(exc)

    def tick(self, probe: Callable, hosts: Sequence, workspace_paths: Optional[Mapping[str, Sequence[str]]]
             ) -> Callable:
        """Start this tick's probes and return the ``probe`` :func:`kwp.plan` calls."""
        paths = workspace_paths or {}
        waited = []
        self._tick = now = self._tick + 1
        self._late = {}
        for h in hosts:
            held = tuple(paths.get(h.name, ()))
            if not ((h.enabled and h.state == "active") or held):
                self._flights.pop(h.name, None)    # the plan does not ask a host that takes no work
                continue
            fut = self._flights.get(h.name)
            if fut is None or fut.done():
                if fut is not None and h.name not in self._read:
                    # it answered after its tick moved on: read once, below
                    self._late[h.name] = (fut, self._started[h.name])
                self._read.discard(h.name)
                fut = self._flights[h.name] = concurrent.futures.Future()
                self._started[h.name] = now
                kw = {"workspace_paths": held} if held else {}
                threading.Thread(target=contextvars.copy_context().run, args=(self._fly, fut, probe, h, kw),
                                 name=f"kanban-probe-{h.name}", daemon=True).start()
            rec = kwp._PROBE_MEMORY.get(h)
            if rec is None or rec.fails == 0:
                waited.append(fut)
        concurrent.futures.wait(waited, timeout=self._wait_s)
        live = {h.name for h in hosts}
        for name in [n for n in self._flights if n not in live]:
            del self._flights[name]
            self._started.pop(name, None)

        def asked(h, **kw):
            fut = self._flights.get(h.name)
            if fut is None:
                return probe(h, **kw)
            if fut.done():
                self._read.add(h.name)
                self._late.pop(h.name, None)
                if self._started[h.name] == now:
                    return fut.result()
                # An earlier tick's probe that ended while this tick waited: no probe of this tick's own ran.
                return self._answered_late(h, fut, now - self._started[h.name],
                                           "was not asked again: an earlier one ended during this wait")
            late = self._late.pop(h.name, None)
            if late is not None:
                return self._answered_late(h, late[0], now - late[1], "has not answered, still running")
            return self._unanswered(h)

        return asked

    def _answered_late(self, h, late: concurrent.futures.Future, ticks_old: int, own: str):
        got = late.result()                        # raises what the probe raised (HostKeyChanged)
        if isinstance(got, kwp.HostSample) and got.workspace_states is not None:
            # The paths it read prove the host was reached (HOST_LOST counts a path with no state as a failed
            # check). An old "empty" never clears an origin; a "nonempty" one tick old sends the continuation to
            # where its files were just seen. The rest reads "unknown", which routes like no answer.
            got = dataclasses.replace(got, workspace_states={
                p: s if s == "nonempty" and ticks_old <= 1 else "unknown"
                for p, s in got.workspace_states.items() if s in kwp.WORKSPACE_STATES})
        logger.warning(
            "kanban pool: ssh probe %s %s; this tick reads %s", h.target, own,
            f"the answer of the probe started {ticks_old} tick(s) before" if got is not None
            else "it unreachable, as that probe ended")
        return got

    def _unanswered(self, h):
        rec = kwp._PROBE_MEMORY.get(h)
        last = None
        # One more failure than the memory has counted: this tick's, which the running probe has yet to book.
        if (rec is not None and rec.last_sample is not None and rec.last_ok_at is not None
                and getattr(h, "absence", None) != "optional" and rec.fails < kwp.PROBE_GRACE_FAILS
                and time.time() - rec.last_ok_at <= kwp.PROBE_GRACE_SECONDS):
            last = rec.last_sample
            if isinstance(last, kwp.HostSample) and last.workspace_states is not None:
                last = dataclasses.replace(last, workspace_states=None)
        logger.warning(
            "kanban pool: ssh probe %s has not answered, still running; this tick reads %s (%s)", h.target,
            "its last sample" if last is not None else "it unreachable",
            kwp.probe_note(h) or f"no failed probe on record, waited {self._wait_s:.0f}s")
        return last


# What failed lease renewals may cost before dispatch. Of 1,199 long holds of the ledger lock the Studio logged
# to 2026-12-29, 19 lasted over 3 s (longest 14.6 s); the tick's end tries again.
PRE_DISPATCH_GIVE_UP_S = 3.0


class GateTickBuilder:
    """Builds the tick's ``GateTick``. Boards tick sequentially in ONE thread
    after this (PRD I-12): the shared plan's ledger is unlocked."""

    def __init__(self, load_gate, *, fleet_dir: Callable, kanban_cfg: Callable,
                 ledger: Callable, connect: Callable, probe: Optional[Callable] = None,
                 skip_board: Optional[Callable[[str], bool]] = None) -> None:
        self.gate = load_gate
        self._fleet_dir = fleet_dir
        self._kanban_cfg = kanban_cfg
        self._ledger = ledger
        self._connect = connect
        self._probe = probe
        self._skip_board = skip_board              # the dispatcher's corrupt-board quarantine
        self._unopenable: set = set()              # boards whose connect raised earlier this tick
        self._log = _Every5Min()
        self._remote_by_host: Dict[str, int] = {}
        self.running_local: Optional[int] = None   # last build()'s local count
        self._signal: Optional[kwp.TargetSignal] = None
        self._boards = None                        # last build()'s boards (renewal)
        self._renewed_at: float = 0.0
        self._reaped_at: float = 0.0
        self._seeded: Dict[tuple, float] = {}      # out-of-tick local runs already booked
        self._pool_bad: Optional[bool] = None      # pool_health's last delivered state
        self._pool_checked_at: float = float("-inf")  # monotonic, last pool_health read
        self._fanout = ProbeFanout()

    def _root(self):
        return self._fleet_dir().parent

    def target_signal(self, cfg) -> Optional[kwp.TargetSignal]:
        """The Phase 1b pressure reader, or None (read_signal false)."""
        if not read_signal_enabled(cfg):
            return None
        root = self._root()
        cost = getattr(self.gate, "cost", None)
        from hermes_cli import kanban_headroom as kh
        from hermes_cli.fleet_placement import placement

        return kwp.TargetSignal(
            policy=ppolicy.load(self._fleet_dir()),
            ledger_dir=pledger.ledger_dir(root),
            cpu_est=float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
            # ONE root for the table and the ledger it is checked against: the fleet root (Prism c17555de1567).
            placement_table=kh.load_table(kh.ledger_root()),
            placement_reservations=kh.ledger_root() / placement.RESERVATIONS_REL,
            allocd=kh.allocd_mode(cfg),
        )

    def build(self, boards) -> GateTick:
        gate = self.gate
        running_local, remote_by_host = running_split(self._ledger(boards))
        self._remote_by_host = dict(remote_by_host)
        self._boards = boards
        self.running_local = running_local
        self._unopenable = set()
        self.seed_out_of_tick(boards)
        self.publish_demand(boards)
        allowance, paused = gate.admit_now(running=running_local if gate.enabled else None)
        if gate.enabled and allowance is None and klg.loadavg_supported():
            # Enabled gate, load1 unreadable on a host that has the sampler:
            # fail CLOSED locally (RC-5c). No sampler at all (Windows): the
            # gate has no signal, admission stays unrestricted as before.
            allowance, paused = 0, "gate_unreadable"
        plan = self.plan_pool(boards, remote_by_host)
        return GateTick(band=gate.band, spill_reason=gate.spill_reason,
                        local_allowance=allowance, spawn_paused=paused, remote_plan=plan)

    def open_tick(self, boards) -> GateTick:
        """The lease renewal, then the gateway's :meth:`build`: before the pool's ssh probes and the boards' dispatch,
        because the first tick after a restart can outlast the leases. Bounded, so a stuck ledger lock cannot hold up
        dispatch. Not in build(): one-shot CLI dispatches call that too."""
        self._boards = boards
        self.renew_reservations(give_up_s=PRE_DISPATCH_GIVE_UP_S)
        return self.build(boards)

    def _tick_connect(self, board=None):
        """``self._connect`` that remembers a board whose open raised, so the demand read does not re-open it."""
        try:
            return self._connect(board=board)
        except Exception:
            self._unopenable.add(board or "default")
            raise

    def _demand_skips(self, slug: str) -> bool:
        if slug in self._unopenable:
            return True
        try:
            return bool(self._skip_board and self._skip_board(slug))
        except Exception:
            return False

    def publish_demand(self, boards) -> Optional[int]:
        """Kanban's queue for the ONE admission rule (t_3694ab3c): the ready, unclaimed cards on every board ->
        <root>/var/placement/demand/kanban.json, so a lower class (ci, test-gate, batch) leaves kanban room while
        it waits. Off under KANBAN_UNIFIED_ADMIT=0. Returns the count published, or None (off, or the write failed:
        logged, and the next tick publishes again; Prism 8397e82995e1). A board that is quarantined as corrupt, or
        failed to open earlier this tick, counts as zero demand and is not re-opened (corrupt-board guard)."""
        from hermes_cli.kanban_priority_door import enabled as door_enabled
        if door_enabled():
            return None  # per-board routed publisher owns demand in door modes
        if not klg.unified_admit():
            return None
        n, read = 0, 0
        for b in boards:
            slug = (b.get("slug") if isinstance(b, dict) else None) or "default"
            if self._demand_skips(slug):
                logger.debug("kanban demand: board %s quarantined/unopenable this tick, counted as 0", slug)
                continue
            conn = None
            try:
                conn = self._tick_connect(board=slug)
                n += int(conn.execute(_READY_COUNT_SQL).fetchone()[0] or 0)
                read += 1
            except Exception as exc:
                self._log(logger.warning, f"kanban demand: board {slug} unreadable, its ready cards not counted: "
                                          f"{type(exc).__name__}")
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        if boards and not read:
            return None                            # no board readable: publish nothing, the last doc ages out
        if not door_config_present():
            table = self._root() / "config" / kwp.FLEET_HOSTS_FILE
            if say_absent(table):
                logger.warning("kanban demand: no host table at %s; a single machine publishes no demand", table)
            return None
        err = klg.publish_ready_demand(n, root=self._root())
        if err:
            self._log(logger.warning, f"kanban demand: publish of {n} ready card(s) failed, retried next tick: {err}")
            return None
        return n

    def seed_out_of_tick(self, boards, *, now_wall: Optional[float] = None,
                         now_mono: Optional[float] = None) -> int:
        """Book every LOCAL run started inside ``admission.DEFAULT_SETTLE_S``
        that this process did not spawn into the gate's ramp, once each, aged
        by its ``started_at`` (as the CLI path does, kanban_ops
        ``_cli_utilization_gate``). Without it a ``kanban admit`` on this host
        is invisible to the next tick until its CPU shows (t_32e8796a)."""
        gate = self.gate
        if not getattr(gate, "enabled", False):
            return 0
        from hermes_cli.fleet_placement import admission as _ad
        from hermes_cli import kanban_db as _kb

        now_wall = time.time() if now_wall is None else now_wall
        now_mono = time.monotonic() if now_mono is None else now_mono
        horizon = now_wall - _ad.DEFAULT_SETTLE_S
        self._seeded = {k: t for k, t in self._seeded.items() if t >= horizon}
        try:
            rows = out_of_tick_local_starts(boards, self._tick_connect, horizon, _kb._claimer_id())
        except Exception:
            return 0
        n = 0
        for key, started in rows:
            if key in self._seeded:
                continue
            self._seeded[key] = started
            gate.record_spawns(1, now=now_mono - max(0.0, now_wall - started))
            n += 1
        return n

    def plan_pool(self, boards, remote_by_host: Dict[str, int]) -> Optional[kwp.SpilloverPlan]:
        """The ONE pool plan for this tick, or None. Runs iff
        ``kanban.worker_pool.enabled`` AND ``remote_allowed`` AND (band in
        {spilling, paused} OR a ready card carries a remote pin OR, with
        ``worker_pool.overflow`` on, any card is ready: the pool is the
        overflow for portable cards past the local allowance)."""
        gate = self.gate
        cfg = self._kanban_cfg() or {}
        pool_cfg = cfg.get("worker_pool")
        pool_cfg = pool_cfg if isinstance(pool_cfg, dict) else {}
        if self.pool_switch_refusal(cfg) is not None:
            return None
        # kanban.placement.default (spec v0.3 §3.1), read per tick: remote
        # offers every portable row to the pool first, so pins_only is off.
        default_remote = kwp.placement_default(cfg) == kwp.PLACEMENT_DEFAULT_REMOTE
        pins_only = (gate.band not in ("spilling", "paused") and not default_remote
                     and not admitting_overflow(pool_cfg))
        from hermes_cli import kanban_continuation as kc
        # Live continuation origins (ready, running, review) need the plan's
        # probe whatever else is ready: HOST_LOST and origin waits read it.
        if gate.band not in ("spilling", "paused") and not (
                (kc.mode(cfg) == "enforce" and any_origin(boards, self._connect)) or (
                    (any_ready(boards, self._connect)
                     or (default_remote and any_waking(boards, self._connect)))
                    if not pins_only else
                    any_remote_pin(boards, self._connect, kwp.known_host_ids(self._fleet_dir()),
                                   kwp.pin_aliases(self._fleet_dir())))):
            gate.pool = {"planned": False, "reason": "not_needed"}
            # A quiet board must still learn the pool is empty (t_c1c6eb0f):
            # health-only read, throttled, since no plan reads the files this tick.
            now = time.monotonic()
            if now - self._pool_checked_at >= POOL_HEALTH_IDLE_S:
                self._pool_checked_at = now
                self._pool_bad = pool_health(
                    self._root(), kwp.read_pool(self._fleet_dir(), kanban_cfg=cfg), self._pool_bad)
            return None
        plan = self.build_pool_plan(boards, remote_by_host, cfg)
        if plan is not None:
            plan.band, plan.spill_reason, plan.pins_only = gate.band, gate.spill_reason, pins_only
            gate.pool = plan.snapshot()
        return plan

    def pool_switch_refusal(self, cfg: dict) -> Optional[str]:
        """The operator's pool off-switches, the ONE place they live: ``config_disabled``
        (``kanban.worker_pool.enabled: false``) or ``proc_paused`` (the gate's
        ``remote_allowed`` is off), recorded on ``gate.pool``; None when the pool may
        plan. :meth:`plan_pool` and :meth:`build_pool_plan` both apply it, so a direct
        ``build_pool_plan`` caller (``kanban admit``) honours them too (Prism ddce35a5f884)."""
        gate = self.gate
        pool_cfg = (cfg or {}).get("worker_pool")
        pool_cfg = pool_cfg if isinstance(pool_cfg, dict) else {}
        if pool_cfg.get("enabled", True) is False:
            gate.pool = {"planned": False, "reason": "config_disabled"}
            self._log(logger.info, "kanban pool: disabled by config")
            return "config_disabled"
        if not gate.remote_allowed:
            gate.pool = {"planned": False, "reason": "proc_paused"}
            return "proc_paused"
        return None

    def build_pool_plan(self, boards, remote_by_host: Dict[str, int],
                        cfg: Optional[dict] = None) -> Optional[kwp.SpilloverPlan]:
        """The plan itself (pool files, signal, the real probe with
        ``kanban.workspaces_root``, continuation paths), None when the pool
        refuses or has no hosts. :meth:`plan_pool` calls it once it decided a
        plan is needed this tick; ``kanban admit`` calls it directly, since that
        decision reads the Studio band, which is host admission (t_32e8796a)."""
        gate = self.gate
        cfg = (self._kanban_cfg() or {}) if cfg is None else cfg
        if self.pool_switch_refusal(cfg) is not None:
            return None
        default_remote = kwp.placement_default(cfg) == kwp.PLACEMENT_DEFAULT_REMOTE
        from hermes_cli import kanban_continuation as kc
        pool = kwp.read_pool(self._fleet_dir(), kanban_cfg=cfg)
        self._pool_checked_at = time.monotonic()
        self._pool_bad = pool_health(self._root(), pool, self._pool_bad)
        for warning in pool.warnings:
            self._log(logger.warning, warning)
        if pool.refused is not None:
            # A refused pool places nothing; remote pins wait pool_unavailable.
            gate.pool = {"planned": False, "reason": f"refused:{pool.refused}",
                         "warnings": list(pool.warnings)}
            return None
        if not pool.pool_hosts and not pool.disabled:
            gate.pool = {"planned": False, "reason": "no_hosts"}
            return None
        signal = self.target_signal(cfg)
        probe = self._probe or kwp.probe_host
        if probe is kwp.probe_host:
            kw = {}
            if signal is not None:
                kw["pressure_path"] = signal.policy.pressure_path
            # The same round-trip lists the boards each host can host
            # (t_9fb4d477); without a configured root nothing is filtered.
            root = cfg.get("workspaces_root")
            if isinstance(root, str) and root.startswith("/"):
                kw["workspaces_root"] = root
            def probe(h, _kw=kw, **extra):
                return kwp.probe_host(h, **_kw, **extra)
        # Continuation state (t_8bfdcc07) rides this same round-trip.
        paths = (origin_workspaces(boards, self._connect)
                 if kc.mode(cfg) != "off" else None)
        ask = probe
        if self._probe is None:                    # an injected probe is asked host by host, as the plan orders
            with kts.step("gate_build/pool_probe"):
                ask = self._fanout.tick(probe, pool.pool_hosts, paths)
        plan = kwp.plan(list(pool.pool_hosts), remote_by_host, probe=ask,
                        disabled=pool.disabled, config=pool, signal=signal,
                        workspace_paths=paths)
        plan.default_remote = default_remote
        if signal is not None:
            # WARNING (one per message per 5 min): a host with no sampler reads
            # UNKNOWN and takes nothing; that must be visible, not info noise.
            for name, d in plan.detail.items():
                if d.get("pressure"):
                    self._log(logger.warning, f"kanban pool: {name} refused: {d['pressure']}")
            if plan.budget <= 0:
                self._log(logger.warning, f"kanban pool: {plan.full_reason()}")
        return plan

    def record_placements(self, placed) -> None:
        """Write kanban's reservations (running remote + this tick's placements)
        to ``host-reservations.kanban.json``, TTL from the policy (I-4). Runs every
        tick with read_signal on, so a live gateway keeps its key fresh."""
        cfg = self._kanban_cfg() or {}
        if not read_signal_enabled(cfg):
            return
        try:
            root = self._root()
            policy = ppolicy.load(self._fleet_dir())
            fresh: Dict[str, int] = {}
            for _task, host in placed or ():
                fresh[host] = fresh.get(host, 0) + 1
            # remote_by_host was counted BEFORE this tick's spawns.
            cost = getattr(self.gate, "cost", None)
            cpu = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0 \
                else float(policy.consumer("kanban", "cpu_est_prior") or 0.0)
            ramp = float(policy.consumer("kanban", "ramp_s") or 0.0)
            ttl = float(policy.consumer("kanban", "ttl_s") or 180.0)
            now = time.time()

            def write(old):
                return {"at": now, "ttl_s": ttl,
                        "hosts": pledger.kanban_rows(old, self._remote_by_host, fresh,
                                                     cpu_est=cpu, ramp_s=ramp, now=now)}

            pledger.update(pledger.ledger_dir(root), "kanban", write)
        except Exception as exc:
            self._log(logger.warning, f"kanban pool: ledger_write_failed: {exc}")
        self.renew_reservations()

    def renew_reservations(self, *, now: Optional[float] = None,
                           give_up_s: Optional[float] = None) -> Optional[Dict[str, int]]:
        """Keep every live pool run's headroom reservation from lapsing
        (Prism 6c6c0c765a1a): at most every ``RENEW_EVERY_S``, over the boards
        the last ``open_tick()``/``build()`` was given. A lapsed row of a live run is
        logged as a leak. None = not due / nothing to renew (no boards yet, no table).
        With ``give_up_s`` (before dispatch) a stuck ledger lock skips the pass, which stays due for the tick's end,
        and nothing is reaped: ``placement.reap`` waits for that lock without a limit."""
        from hermes_cli import kanban_headroom as kh
        from hermes_cli.fleet_placement import placement

        now = time.time() if now is None else now
        renew_due = now - self._renewed_at >= kh.RENEW_EVERY_S
        reap_due = give_up_s is None and now - self._reaped_at >= kh.RENEW_EVERY_S
        if self._boards is None or not (renew_due or reap_due):
            return None
        # The fleet root, never the board home (Prism 87f95a7e001f / baca55317404): the table gate, the renewal and
        # the reaper all read the ledger booking writes (``kh.ledger_root()``).
        fleet = kh.ledger_root()
        if not kh.table_path(fleet).is_file():
            return None
        got = {"renewed": 0, "lapsed": 0}
        if renew_due:
            last, self._renewed_at = self._renewed_at, now
            try:
                got = kh.renew_running(self._boards, self._connect, fleet / placement.RESERVATIONS_REL, now=now,
                                       give_up_s=give_up_s)
            except kh.RenewalGaveUp as exc:
                self._renewed_at = last
                logger.warning("kanban pool: reservation renewal before dispatch skipped, still due: %s", exc)
                return None
            except Exception as exc:
                self._log(logger.warning, f"kanban pool: reservation renewal failed: {exc}")
                return None
            if got["lapsed"]:
                logger.warning("kanban pool: %d live run reservation(s) had lapsed before renewal", got["lapsed"])
        if not reap_due:
            return got
        self._reaped_at = now
        # The reaper (allocation 2.3): rows whose holder died without a release
        # lapse at TTL, like claim_expires; each is ledgered as ``expired``.
        try:
            got["reaped"] = placement.reap(path=fleet / placement.RESERVATIONS_REL, now=now)
        except placement.PlacementError as exc:
            self._log(logger.warning, f"kanban pool: reservation reap failed: {exc}")
        return got


def standalone_builder(load_gate, kanban_cfg: Callable) -> GateTickBuilder:
    """The gateway's tick path for the standalone daemon and one-shot CLI
    dispatch: same pool files, ledger and plan as ``kanban_watchers``."""
    from hermes_cli import kanban_db as _kb

    return GateTickBuilder(
        load_gate,
        fleet_dir=lambda: _kb.kanban_home() / "fleet",
        kanban_cfg=kanban_cfg,
        ledger=lambda boards: _kb.count_running_by_placement(boards),
        connect=lambda board=None: _kb.connect(board=board),
    )


def live_boards() -> list:
    from hermes_cli import kanban_db as _kb

    return _kb.sweep_boards()


def format_tick_line(gate, tick: GateTick, local: int, placed: list) -> str:
    """``kanban load gate: <band> (<spill_reason>: cpu <x>, load <y>) local=<n> remote=<m> -> <hosts>``."""
    cpu = "?" if gate.cpu_busy is None else f"{gate.cpu_busy:.2f}"
    load = "?" if gate.load1 is None else f"{gate.load1:.1f}"
    hosts = ",".join(sorted({h for _t, h in placed})) or "-"
    return (f"kanban load gate: {tick.band} ({tick.spill_reason or '-'}: cpu {cpu}, load {load}) "
            f"local={local} remote={len(placed)} -> {hosts}")

