"""The start of one claimed card, and one tick's pool starts run host by host at once (t_d5adfc2f).

Measured 2026-12-29 on the Studio: one pool start takes a median of 4.5 s (97 ``kanban admit`` starts; 0.55 s
the ssh that makes the workspace, 3.5 s the identity probe: a 1.85 s child boot and a 1.6 s ssh terminal), and a
tick started its cards one after the other: 12.7 s median, 47 s p95 of a starting tick spent in the spawn step.

:func:`launch` is that step for one card, moved out of the dispatch loop unchanged in what it writes. It never
touches the tick's in-memory state: what it reads from the plan is read by the tick at the row's own take
(:class:`PlanRead`), and what the tick must book afterwards comes back as a :class:`Done`.

:class:`HostStarts` hands a pool start to its host's thread the moment the tick has claimed and booked it: one
thread per host with its own board connection, a host's starts in claim order, the hosts at once, while the tick
goes on to decide its next row. The tick waits for them once, after its last row. A start is claimed and holds
its reservation before it runs, as before; one that fails releases both through the same code; the tick thread
alone changes the plan and the result. A caller's own ``spawn_fn`` is never handed to a thread: nothing says it
may be called from one.

A start that fails on its host (unreachable, no board root, a refused host identity: ``_host_fault``) stops that
host for the tick: the rows queued behind it are not started there. Their claims go back uncharged, their
bookings are refunded, and the tick decides each of them once more, now against the host's back-off and the slot
and budget the failure gave back (:meth:`HostStarts.run`). A start that fails on its card stops nothing: the
next card starts on that host, as it did when starts ran one after the other.
"""

from __future__ import annotations

import contextlib
import contextvars
import queue
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping, Optional, cast

from hermes_cli import kanban_db_dispatch as _kbd
from hermes_cli import kanban_tick_steps as _kts
from hermes_cli.kanban_records import count_failure, one_card

@dataclass(frozen=True)
class Tick:
    """What every start of one tick shares. Nothing in it is written while starts run."""

    board: Optional[str]
    entry: str
    failure_limit: int
    spawn: Callable
    spawn_paused: Optional[str]
    spillover: Any
    tick_gate: dict
    row_rules: Mapping
    studio_why: Mapping
    prose_adv: dict
    caps: Any
    browser_joins: Mapping
    require_flagship_verdict: Callable


@dataclass(frozen=True)
class Row:
    """One claimed, routed card with its workspace resolved: everything its start reads."""

    claimed: Any
    workspace: str
    placed_host: Any
    rid: Optional[str]
    route: str
    route_arg: Any
    route_source: Any
    row: Any
    exempt: bool
    force_host: Optional[str]
    decision: Any
    take_refusal: Any
    admission_event: Optional[dict]
    pool: Optional[str]


@dataclass(frozen=True)
class PlanRead:
    """What a start reads from the tick's plan, read right after its own take: the plan a start made at once
    saw, whatever the rows decided after it took."""

    band: Any
    spill_reason: Any
    probe: Any
    via_alloc: bool
    record: dict


def read_plan(tick: Tick, row: Row) -> PlanRead:
    plan, host, tid = tick.spillover, row.placed_host, row.claimed.id
    return PlanRead(
        band=getattr(plan, "band", None), spill_reason=getattr(plan, "spill_reason", None),
        probe=plan.probe(host.name) if host is not None else None,
        via_alloc=bool(host is not None and row.rid and plan.reservation_via(row.rid)),
        record=_kbd._placement_payload(
            run_id=row.claimed.current_run_id, route=row.route, arg=row.route_arg,
            rule=tick.row_rules.get(tid), placed_host=host, plan=plan,
            entry=tick.entry, gate=tick.tick_gate, take_refusal=row.take_refusal,
            studio=tick.studio_why.get(tid),
            advisory=_kbd._khl.placed_advisories(tick.prose_adv, row.row, host, plan, tick.caps),
        ))


@dataclass
class Done:
    """What one start asks the tick to book. ``refund``: nothing launched, the host's slot and reservation go back."""

    started: bool = False
    failed: bool = False
    auto_blocked: bool = False
    wait: Optional[str] = None
    refund: bool = False
    host_fault: bool = False        # the start failed on the host, not on the card (``_host_fault``)
    worker_route: Any = None
    steps: dict = field(default_factory=dict)

    def record(self, result, row: Row) -> None:
        """Write this start into the tick's result. Tick thread only."""
        tid = row.claimed.id
        if self.wait is not None:
            result.placement_waits[tid] = self.wait
        if self.failed:
            # Record EVERY spawn failure (not just breaker trips) so a
            # pre-circuit-breaker stall is visible to health telemetry.
            result.spawn_failed.append(tid)
        if self.auto_blocked:
            result.auto_blocked.append(tid)
        if not self.started:
            return
        result.spawned.append((tid, row.claimed.assignee or "", row.workspace))
        # placed is a subset of spawned: a placement the loop then aborted
        # never counts as one (the gateway books local spawns by id).
        if row.placed_host is not None:
            result.placed.append((tid, row.placed_host.name))
        result.spawn_routes[tid] = self.worker_route
        result.spawn_route_sources[tid] = row.route_source


def _join_browser(conn, tick: Tick, row: Row, join, kwargs: dict, done: Done) -> Optional[tuple]:
    """Take the s7 join's lease for this claim. None = no start (``done`` says what to book)."""
    claimed = row.claimed
    lease: tuple[Any, Any] = ((None, "BROWSER_JOIN_SPAWN_UNSUPPORTED") if not _kbd._accepts_kw(tick.spawn, "browser_env")
                              else _kbd._browser_join_lease(conn, claimed, join, row.placed_host))
    benv, btok = lease
    if btok is None and not _kbd._kb._claim_still_held(conn, claimed):
        # The relay can take minutes: a claim lost meanwhile is not ours to clean up (Prism 375e680b84c1).
        _kbd._browser_release_joined(conn, claimed, join, benv, "claim_lost")
        _kbd._kb._abort_lost_claim_spawn(conn, claimed, None)
        done.refund = row.placed_host is not None
        return None
    if btok is not None:
        done.refund = row.placed_host is not None  # nothing launched: refund
        sink = SimpleNamespace(placement_waits={})
        _kbd._browser_join_refused(conn, claimed, btok, sink, tick.failure_limit)
        done.wait = sink.placement_waits.get(claimed.id)
        return None
    kwargs["browser_env"] = benv
    return (join, benv)


def _placed(conn, tick: Tick, row: Row, read: PlanRead, pid) -> None:
    """The ``worker_placed`` event and log line of a pool start, written once the process exists."""
    claimed, host = row.claimed, row.placed_host
    if host is None:
        return
    band, spill_reason, probe = read.band, read.spill_reason, read.probe
    reason = "admission_override" if row.force_host is not None else (
        "pin" if row.route in ("pin", "origin") else (
            "band_paused" if band == "paused" else
            "band_spilling" if band == "spilling" else "overflow"))
    from hermes_cli import kanban_headroom as _kh_res
    from hermes_cli import kanban_studio_allowlist as _ksa_note
    # t_a94fafef: a --once Studio override this pool run does NOT use up; the line says it still waits.
    ovr_note = _ksa_note.unspent_override_note(conn, claimed.id)
    rid = row.rid
    # rid was written by take() under the ledger lock BEFORE launch.
    _kbd._kb._append_event(
        conn, claimed.id, _kbd._kb._kwh.PLACED_EVENT,
        {"host": host.name, "target": host.target,
         "workspace": row.workspace, "reason": reason,
         "band": band, "spill_reason": spill_reason, "probe": probe,
         "local_gate": str(tick.spawn_paused) if tick.spawn_paused else None,
         "pid": pid,
         # t_26acfaa2: the release finds the run's ssh master by user@host:port
         **({"ssh_port": host.ssh_port} if getattr(host, "ssh_port", 22) != 22 else {}),
         **({_kh_res.RESERVATION_KEY: rid} if rid else {}),
         **({_kh_res.RESERVATION_VIA_KEY: _kh_res.VIA_ALLOC_CLIENT}
            if read.via_alloc else {}),
         **({"rule": row.decision.rule} if rid and row.decision is not None else {}),
         **({"studio_override_unspent": ovr_note} if ovr_note else {})},
        run_id=claimed.current_run_id,
    )
    _kbd._kb._log.info(
        "kanban dispatch: placed %s (%s) on worker host %s pid=%s "
        "band=%s spill_reason=%s reason=%s probe=%s; local gate: %s%s",
        claimed.id, claimed.assignee, host.name, pid,
        band, spill_reason, reason, probe, tick.spawn_paused,
        f"; {ovr_note}, still waiting for a Studio run" if ovr_note else "",
    )


def _failed(conn, tick: Tick, row: Row, exc: Exception, state, joined, done: Done) -> None:
    """A start that raised: refund what was booked, close the run, hand the card back."""
    claimed, host = row.claimed, row.placed_host
    if host is not None and not state.launched:
        from hermes_cli.kanban_priority_door import reservation_owned
        if not reservation_owned(conn, claimed.id, claimed.current_run_id):
            done.refund = True  # door owns any upgraded row
    if joined is not None and not state.launched:
        _kbd._browser_release_joined(conn, claimed, *joined, "spawn_failed")  # Prism d598b2a71104
    # A host that cannot place the worker (no restart-safe scope,
    # eb28bc1bf7; no board mount on a pool host, t_9fb4d477) is not
    # the card's failure: the run is closed with ``infrastructure:
    # true`` and the breaker is never charged.
    host_fault = _kbd._host_fault(exc)
    infrastructure = done.host_fault = host_fault is not None
    if infrastructure:
        _kbd._kb._log.warning(
            "kanban dispatcher: spawn of %s deferred, host cannot place the worker: %s",
            claimed.id, exc,
        )
    refused = isinstance(exc, _kbd._AliasPinRefused)
    auto = count_failure(
        conn, claimed.id, str(exc),
        outcome="spawn_failed", release_claim=True, end_run=True,
        force_trip=refused,
        block_kind="needs_input" if refused else None,
        failure_limit=tick.failure_limit, infrastructure=infrastructure,
        run_metadata_extra=host_fault or None,
        restore_origin=_kbd._origin_restore(host_fault, claimed),
        expected_run_id=claimed.current_run_id,
    )
    if auto is None:    # a successor run owns the card now (t_f60f502f, Prism 09fab0fa405f)
        _kbd._kb._abort_lost_claim_spawn(conn, claimed, state.pid if state.launched else None)
    else:
        done.failed, done.auto_blocked = True, bool(auto)


def launch(conn, tick: Tick, row: Row, read: Optional[PlanRead] = None, done: Optional[Done] = None) -> Done:
    """Start one claimed card's worker on ``conn``. Every write is fenced to the claimed run. ``read``: the plan
    as read when the row was set to wait; None reads it now. ``done``: the caller's own record, so that a start
    which raises (its failure could not be written) still says whether its booking goes back."""
    from hermes_cli.kanban_priority_door import DoorHeld, defer
    claimed, host = row.claimed, row.placed_host
    done = done if done is not None else Done()
    state = _kbd._LaunchState()  # .launched: a worker process exists (refund guard)
    joined = None  # (join, lease env) once the s7 join took a lease for this claim
    try:
        read = read or read_plan(tick, row)
        kwargs = _kbd._start_kwargs(tick.spawn, tick.board, host, row.exempt)
        join = tick.browser_joins.get(claimed.id)
        if join is not None:
            joined = _join_browser(conn, tick, row, join, kwargs, done)
            if joined is None:
                return done
        tick.require_flagship_verdict(claimed)
        if row.admission_event is not None:
            with _kbd._kbc.write_txn(conn):
                _kbd._kb._append_event(conn, claimed.id, _kbd.ADMISSION_EVENT,
                                       _kbd.admission_record(row.admission_event, host, row.rid),
                                       run_id=claimed.current_run_id)
        outcome = _kbd._launch_claimed(
            conn, claimed, row.workspace, board=tick.board, spawn=tick.spawn,
            spawn_kwargs=kwargs, host=host.name if host else None,
            pool=row.pool, state=state,
            after_launch=lambda pid: _placed(conn, tick, row, read, pid), reservation_id=row.rid,
            placement_record=lambda: read.record,
        )
        if outcome == _kbd._LAUNCH_NOT_OWNED:
            # The run no longer owns the card: nothing launched, refund.
            if joined is not None:
                _kbd._browser_release_joined(conn, claimed, *joined, "claim_lost")
            done.refund = host is not None
            return done
        if outcome == _kbd._LAUNCH_CLAIM_LOST:
            if joined is not None:
                _kbd._browser_release_joined(conn, claimed, *joined, "claim_lost_after_spawn")
            return done
        # NOTE: we intentionally do NOT reset consecutive_failures
        # here. A successful spawn proves the worker can start but
        # doesn't prove the run will succeed. Under unified
        # failure counting, resetting on spawn would let a task
        # that keeps timing out after spawn loop forever. The
        # counter is cleared only on successful completion (see
        # complete_task).
        done.worker_route = _kbd._kb.effective_worker_route(claimed)
        if row.pool is not None and claimed.current_run_id is not None:
            _kbd._kb._stamp_run_pool(conn, int(claimed.current_run_id), row.pool)
        done.started = True
    except DoorHeld as exc:
        with one_card(conn, claimed.id, "held start"):
            defer(conn, claimed, exc)
        done.refund = host is not None
        if joined is not None:
            _kbd._browser_release_joined(conn, claimed, *joined, "door_held")
        done.wait = str(exc)
    except Exception as exc:  # health: allow BLE001 -- whatever stopped the start is the run's spawn_failed record (_failed)
        _failed(conn, tick, row, exc, state, joined, done)
    return done


def _board_file(conn) -> Optional[str]:
    """The file behind ``conn`` (None for an in-memory board: nothing a second connection could open)."""
    return next((r[2] for r in conn.execute("PRAGMA database_list").fetchall() if r[1] == "main"), "") or None


class _Lane:
    """One host's starts, in claim order, on one thread with its own board connection. The first start that
    fails on the host (not on its card) stops the host: the rows behind it are not started here and go back to
    the tick (``back``), which decides them again. A row that came back once (``again``) is started whatever
    happened before it."""

    def __init__(self, tick: Tick, host: str, board_file: Path, again: frozenset) -> None:
        self.rows: queue.SimpleQueue = queue.SimpleQueue()
        self.done: dict[int, Done] = {}
        self.errors: dict[int, BaseException] = {}
        self.back: list[Row] = []
        self._again = again
        self.thread = threading.Thread(target=contextvars.copy_context().run, args=(self._work, tick, board_file),
                                       name=f"kanban-start-{host}", daemon=True)
        self.thread.start()

    def _work(self, tick: Tick, board_file: Path) -> None:
        try:
            conn = _kbd._kb.connect(board_file)
        except Exception:  # health: allow BLE001 -- logged with its traceback; the tick starts this host's cards itself
            _kbd._kb._log.warning("kanban start: a start thread could not open the board; the tick starts its "
                                  "cards itself", exc_info=True)
            return
        stopped = False
        try:
            while (item := self.rows.get()) is not None:
                row, read = item
                if stopped and row.claimed.id not in self._again:
                    self.back.append(row)
                    continue
                got = self.done[id(row)] = Done()
                try:
                    with _kts.scope() as steps:
                        launch(conn, tick, row, read, got)
                    got.steps = dict(steps)
                except BaseException as exc:  # health: allow BLE001 -- carried to the tick thread, raised by run()
                    self.errors[id(row)] = exc      # the other hosts' cards still start
                stopped = stopped or got.host_fault or id(row) in self.errors
        finally:
            conn.close()


class HostStarts:
    """One tick's pool starts: each begins on its host's thread as soon as it is claimed and booked."""

    tick: Tick      # set by :meth:`open`, before the first row is offered

    def __init__(self) -> None:
        self.enabled = False
        self.waiting: list[Row] = []
        self._reads: dict[int, PlanRead] = {}
        self._lanes: dict[str, _Lane] = {}
        self._board_file: Optional[Path] = None
        self._again: set[str] = set()       # cards a stopped host gave back in this tick: never given back twice

    @contextlib.contextmanager
    def kept(self, conn) -> Iterator["HostStarts"]:
        """While open, starts may run beside the tick. A tick that raises is still waited for here: every start
        it handed out ends before the raise leaves, and one that failed gets its slot and reservation back."""
        file = _board_file(conn)
        self._board_file = Path(file) if file else None
        try:
            yield self
        finally:
            self._board_file = None
            if self.waiting:
                self.run(conn, self.refund)     # what a stopped host gives back is ready for the next tick

    def now(self, conn, row: Row) -> Done:
        """Start ``row`` on this thread. A start that raises still gives back what it booked."""
        done = Done()
        try:
            return launch(conn, self.tick, row, done=done)
        except BaseException:
            self.refund(row, done)
            raise

    def open(self, tick: Tick, *, enabled: bool) -> None:
        self.tick, self.enabled = tick, enabled and self._board_file is not None

    def refund(self, row: Row, done: Done) -> None:
        if done.refund:
            self.tick.spillover.release(row.placed_host, row.rid)  # nothing launched: refund

    def defers(self, row: Row) -> bool:
        """Hand ``row`` to its host's thread. False = the caller starts it now, on its own thread: a local start
        (no host to wait on), a browser join (its relay result is the tick's to book), a caller's spawn_fn, a
        board with no file a second connection could open."""
        if not self.enabled or row.placed_host is None or self.tick.browser_joins.get(row.claimed.id) is not None:
            return False
        try:
            read = read_plan(self.tick, row)
        except Exception:  # health: allow BLE001 -- started now instead: launch() meets the fault and records it
            return False
        host = row.placed_host.name
        if host not in self._lanes:
            self._lanes[host] = _Lane(self.tick, host, cast(Path, self._board_file), frozenset(self._again))
        self._reads[id(row)] = read
        self.waiting.append(row)
        self._lanes[host].rows.put((row, read))
        return True

    def run(self, conn, settle: Callable[[Row, Done], None]) -> list[Row]:
        """Wait for every start handed out, then ``settle(row, done)`` each on this thread in claim order. A
        start whose failure could not be written is raised after the others are settled, so their refunds are
        not lost with it; its own booking goes back too. Returns the rows a stopped host did not start: their
        claims are handed back uncharged and their bookings refunded, so the caller may decide them again. A
        hand-back the board refused is made once more after the other rows; one refused twice is raised."""
        rows, self.waiting = self.waiting, []
        reads, self._reads = self._reads, {}
        lanes, self._lanes = self._lanes, {}
        done: dict[int, Done] = {}
        errors: dict[int, BaseException] = {}
        back: dict[int, Row] = {}
        for lane in lanes.values():
            lane.rows.put(None)
        for lane in lanes.values():
            lane.thread.join()
            done.update(lane.done)
            errors.update(lane.errors)
            back.update((id(row), row) for row in lane.back)
        for d in done.values():
            for name, ms in d.steps.items():
                _kts.add(name, ms)
        for row in rows:    # its thread could not open the board
            if id(row) not in done and id(row) not in back:
                done[id(row)] = Done()
                try:
                    launch(conn, self.tick, row, reads[id(row)], done[id(row)])
                except BaseException as exc:  # health: allow BLE001 -- raised below, after the others are settled
                    errors[id(row)] = exc
        unwritten: list[Row] = []
        for row in rows:
            if id(row) in errors:
                self.refund(row, done[id(row)])
            elif id(row) in done:
                settle(row, done[id(row)])
            else:
                try:
                    self._give_back(conn, row)
                except Exception:  # health: allow BLE001 -- tried once more below, when the rows behind it are settled
                    unwritten.append(row)
        for row in unwritten:   # e.g. the board stayed locked: left claimed, the card would wait the claim TTL
            try:
                self._give_back(conn, row)
            except Exception as exc:  # health: allow BLE001 -- raised below, after the others are handed back
                errors[id(row)] = exc
        if errors:
            raise next(iter(errors.values()))
        return list(back.values())

    def _give_back(self, conn, row: Row) -> None:
        """A row its host's thread did not start: the claim returns as a held start does (no failure, the run
        closed ``door_held``), and the slot and reservation it booked go back."""
        from hermes_cli.kanban_priority_door import DoorHeld, defer
        self._again.add(row.claimed.id)
        defer(conn, row.claimed, DoorHeld(
            f"not started on {row.placed_host.name}: an earlier start of this tick failed there"))
        self.tick.spillover.release(row.placed_host, row.rid)
