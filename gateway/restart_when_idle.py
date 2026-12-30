"""A requested graceful restart: refuse new turns, let the running ones finish, then stop.

SIGUSR1, ``/restart``, ``hermes gateway restart`` and the updater's ``pause-for-update`` all come here.

Fork contract (slice 1 ruling 5, slice 3 lane 12). Upstream keeps admission open and waits for idle with
no time limit; on a gateway that is never idle that restart never happens. Here:

- admission closes at the request (``_draining``). A message that arrives meanwhile is queued, spooled and
  answered once after the restart (``gateway/fork_ext/restart_followups.py``);
- the wait is capped by ``agent.restart_after_turn_timeout``, and a ``busy_policy=interrupt`` restart intent
  shortens it. At the cap ``stop()`` runs its normal drain;
- a delegation the next boot recovers does not hold the restart (``_active_async_delegation_count``);
- a restart that dies before ``stop()`` reopens admission (t_889c49cd).

Upstream's force, update-pause adoption and cancel, launch-failure recovery and transport settle are kept.
``_restart_committed`` says what upstream reads from ``_draining``: the wait is over, too late to cancel.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from contextvars import Context

from hermes_constants import get_hermes_home

logger = logging.getLogger("gateway.run")

# How often the wait re-checks for idleness and refreshes the published ``active_work``.
_POLL_S = 0.1
_STATUS_EVERY_S = 30.0
# Most the transport settle may add to a restart, and the pause after a failed try.
_SETTLE_CAP_S = 20.0
_BARRIER_RETRY_S = 5.0


def delegation_units(now: float) -> list[dict]:
    """One unit per live background delegation, with the parent session it reports back to."""
    from agent.subagents.background import _LIVE_STATES, list_async_delegations
    units = []
    for record in list_async_delegations():
        if record.get("status") not in _LIVE_STATES:
            continue
        unit = {"kind": "delegation", "delegation_id": record.get("delegation_id"),
                "goal": str(record.get("goal") or "")[:80], "pid": os.getpid(),
                "session": record.get("parent_session_id") or record.get("session_key") or None}
        if record.get("parent_session_id"):
            unit["parent_session_id"] = record["parent_session_id"]
        if record.get("session_key"):
            unit["route"] = record["session_key"]
        if record.get("profile_home"):
            unit["profile_home"] = record["profile_home"]
        if record.get("dispatched_at"):
            unit["elapsed_s"] = round(now - float(record["dispatched_at"]), 1)
        units.append(unit)
    return units


def process_units(runner, now: float) -> list[dict]:
    """Background processes whose completion will start a new turn: a live notify watcher
    (``_run_process_watcher``) is still waiting on each."""
    from terminal_backends.process_registry import process_registry
    units = []
    for proc_id in sorted(getattr(runner, "_live_process_watchers", ()) or ()):
        session = process_registry.get(proc_id)
        unit = {"kind": "process", "process_id": proc_id}
        if session is not None:
            unit.update(pid=session.pid, command=str(session.command or "")[:80],
                        session=session.session_key or None, exited=bool(session.exited))
            if session.started_at:
                unit["elapsed_s"] = round(now - session.started_at, 1)
        units.append(unit)
    return units


def queued_notice_units(runner) -> list[dict]:
    """Completion notices queued for delivery, or dequeued by the watcher and not yet admitted
    (``_async_notices_in_delivery``): their turn has not started, but it will. One the watcher found
    no transport for here (``_no_transport``: a disabled or unavailable platform) is not counted: it
    would hold the restart forever, and its ledger row replays it after the restart."""
    from terminal_backends.process_registry import process_registry
    queue = process_registry.completion_queue
    with queue.mutex:
        events = list(queue.queue)
    events += list(getattr(runner, "_async_notices_in_delivery", ()) or ())
    return [{"kind": "notice", "type": "async_delegation",
             "id": evt.get("delegation_id") or evt.get("session_id"),
             "session": evt.get("parent_session_id") or evt.get("session_key") or None,
             **({"parent_session_id": evt["parent_session_id"]} if evt.get("parent_session_id") else {}),
             **({"route": evt["session_key"]} if evt.get("session_key") else {})}
            # Only delegation completions: process completion events are re-queued by the shared
            # watcher until their own per-process watcher (counted above) consumes them.
            for evt in events if isinstance(evt, dict) and evt.get("type") == "async_delegation"
            and not evt.get("_no_transport")]


def background_units(runner) -> list[dict]:
    now = time.time()
    return delegation_units(now) + process_units(runner, now) + queued_notice_units(runner)


def _log_view(units: list[dict]) -> str:
    """Units for INFO/WARNING logs: kind, id and session only; goals and commands are user content."""
    keys = ("session", "delegation_id", "process_id", "id", "job_id", "pid")
    return "; ".join(f"{u.get('kind')}(" + ", ".join(f"{k}={u[k]}" for k in keys if u.get(k)) + ")"
                     for u in units if isinstance(u, dict)) or "nothing"


def _idle(runner) -> bool:
    """No work the restart must wait for. Queued notices and watched processes do not count: admission is
    closed, so neither can deliver a turn now, and both are replayed after the restart."""
    return runner._awaitable_work_count() <= 0


def _restart_ingress_adapters(runner) -> list:
    groups = [(None, getattr(runner, "adapters", {})), *getattr(runner, "_profile_adapters", {}).items()]
    return [(profile, adapter) for profile, group in groups for adapter in group.values()
            if getattr(type(adapter), "settle_inbound_for_restart", None) is not None]


def _ingress_recovering(runner) -> bool:
    # A connecting Telegram adapter polls before it is published in the adapter map. Only a
    # connect in flight holds the restart: a platform queued for retry during an outage must not.
    from gateway.run_idle_exit import _profile_start_busy

    connecting = getattr(runner, "_adapters_connecting", None) or ()
    return bool(any(getattr(type(adapter), "settle_inbound_for_restart", None) is not None
                    for adapter in list(connecting)) or _profile_start_busy(runner))


async def _run_in_adapter_scope(runner, profile, method):
    if profile is None:
        return await method()
    from gateway.run import _profile_runtime_scope

    with runner._scope_or_null(_profile_runtime_scope, runner._routed_profile_home(profile)):
        return await method()


def _admitted_turn_keys(runner) -> set:
    """Session keys whose turn the runner has admitted: ``_awaitable_work_count`` judges those
    (a wedged one does not hold the restart), so the barrier must not count them again."""
    from gateway.session_authorities import all_authorities
    from gateway.session_runtime_workers import executing_sessions

    keys = set(getattr(runner, "_running_agents", None) or ())
    keys.update(live.route for authority in all_authorities(runner) for _, live, _ in executing_sessions(authority))
    return keys


def _adapter_dispatch_busy(adapters, admitted: set) -> bool:
    # Base-platform tasks own the reply after the runner has finished: don't stop polling while one is
    # live outside an admitted turn. ``_pending_messages`` is not read: nothing runs those while
    # admission is closed, and ``stop()`` spools them.
    return any(key not in admitted for _, adapter in adapters for key in adapter._active_sessions)


async def _settle_unless_forced(runner, profile, adapter) -> bool:
    """One adapter's settle, raced against a force: a force cancels the settle (the adapter undoes its
    own poll stop) and returns False, so the restart loop proceeds to the forced stop at once."""
    settle = asyncio.ensure_future(_run_in_adapter_scope(runner, profile, adapter.settle_inbound_for_restart))
    forced = asyncio.ensure_future(runner._restart_force_event.wait())
    try:
        await asyncio.wait({settle, forced}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        forced.cancel()
        if not settle.done():
            settle.cancel()
            await asyncio.gather(settle, return_exceptions=True)
    return not settle.cancelled() and settle.result()


async def _try_idle_cutover(runner) -> list | None:
    """Settle the adapters' fetched input, then commit the restart on a fresh idle verdict.

    Returns the adapters whose inbound was settled when the cutover commits (empty when none held
    inbound), None when it did not: the caller resumes exactly those after a failed launch.
    """
    adapters = _restart_ingress_adapters(runner)
    if _ingress_recovering(runner) or _adapter_dispatch_busy(adapters, _admitted_turn_keys(runner)):
        return None
    settled = []
    committed = False
    try:
        for profile, adapter in adapters:
            if not await _settle_unless_forced(runner, profile, adapter):
                return None
            settled.append((profile, adapter))
        # A reconnect may have replaced an adapter while the barrier awaited.
        if (getattr(runner, "_stop_task", None) is not None or runner._restart_force_event.is_set()
                or _ingress_recovering(runner) or adapters != _restart_ingress_adapters(runner)
                or not _idle(runner)):
            return None
        runner._restart_committed = committed = True
        return settled
    finally:
        if not committed and settled and getattr(runner, "_stop_task", None) is None:
            await _resume_settled(runner, settled)


async def _resume_settled(runner, settled) -> None:
    """Undo a settled adapter's poll stop, in its profile's scope; a failure reaches the caller."""
    results = await asyncio.gather(*(_run_in_adapter_scope(runner, profile, adapter.resume_inbound_after_restart)
                                     for profile, adapter in settled), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


async def await_idle(runner) -> bool:
    """Wait for the running work: True when it finished, False on a force or when the cap elapsed.

    Wedged chat turns (no activity past ``agent.gateway_timeout``) and restart-safe external cron runs
    never hold it. A ``busy_policy=interrupt`` intent is re-read every second, because it usually lands
    MID-wait (2026-09-23: wait began 03:59, intent 04:05, restart only at the 1800 s cap, 04:29).
    """
    force = getattr(runner, "_restart_force_event", None)
    if force is None:
        force = runner._restart_force_event = asyncio.Event()
    if _idle(runner) or force.is_set():
        return not force.is_set()
    cap = float(getattr(runner, "_restart_after_turn_timeout", 0.0) or 0.0)
    if cap <= 0:
        logger.info("Restart requested with %d active work unit(s); restart_after_turn_timeout=0, entering "
                    "stop()/drain immediately: %s", runner._awaitable_work_count(),
                    _log_view(runner._describe_active_work()))
        return False
    # Fork: the fleet's resume-latency tool reads "with N active" and "cap=Ns" here.
    logger.info("Restart requested with %d active work unit(s); deferring stop() until in-flight work finishes "
                "(cap=%.0fs) so its turns are not amputated (#77184): %s", runner._awaitable_work_count(), cap,
                _log_view(runner._describe_active_work()))
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + cap
    last_status = float("-inf")  # loop.time() is monotonic (origin = boot); 0.0 is not "never"
    intent_cap_fn = getattr(runner, "_interrupt_restart_intent_cap", None)
    next_intent_check = 0.0
    interrupt_capped = False
    while not _idle(runner):
        now = loop.time()
        if not interrupt_capped and now >= next_intent_check and callable(intent_cap_fn):
            next_intent_check = now + 1.0
            intent_cap = await intent_cap_fn()
            if intent_cap is not None:
                interrupt_capped = True
                deadline = min(deadline, now + intent_cap)
        if now >= deadline:
            logger.warning(
                "Restart after-turn wait timed out after %.0fs; proceeding to stop()/drain, which may "
                "interrupt remaining work (#77184)%s: %s", now - started,
                " [busy_policy=interrupt]" if interrupt_capped else "", _log_view(runner._describe_active_work()))
            return False
        if now - last_status >= _STATUS_EVERY_S:
            logger.info("Restart deferred, %.0fs remaining before the drain: %s", deadline - now,
                        _log_view(runner._describe_active_work()))
            runner._scale_to_zero_status("draining", "restart wait: status mark failed")
            last_status = now
        try:
            await asyncio.wait_for(force.wait(), timeout=_POLL_S)
        except TimeoutError:
            continue
        logger.warning("Forced restart: stopping now and interrupting: %s", _log_view(runner._describe_active_work()))
        return False
    logger.info("Restart wait complete after %.1fs: in-flight work finished; proceeding to stop()",
                loop.time() - started)
    return True


async def _settle_and_commit(runner) -> list:
    """Commit the restart, settling adapter input first when that works within ``_SETTLE_CAP_S``.
    Returns the settled adapters (a failed relaunch resumes them)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SETTLE_CAP_S
    while loop.time() < deadline and not runner._restart_force_event.is_set():
        if getattr(runner, "_stop_task", None) is not None:
            break
        delay = _POLL_S
        try:
            settled = await asyncio.wait_for(_try_idle_cutover(runner), max(0.0, deadline - loop.time()))
            if settled is not None:
                return settled
        except Exception as exc:
            # A transport that cannot settle now must not drop the request; the cap bounds the retries.
            delay = _BARRIER_RETRY_S
            logger.warning("Restart transport settle failed (%s); retrying", type(exc).__name__)
            logger.debug("Restart transport settle failure", exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(runner._restart_force_event.wait(), timeout=min(delay, _SETTLE_CAP_S))
    runner._restart_committed = True
    return []


def _reopen_after_restart(runner, what: str) -> None:
    """Undo a restart that ends before its stop: accept turns, and drop every flag and plan of it."""
    runner._draining = runner._restart_committed = False
    runner._restart_task_started = runner._restart_requested = False
    # Drop the plan too: a later plain stop would otherwise exit 75 and be relaunched.
    runner._restart_detached = runner._restart_via_service = False
    runner._restart_force_event = None
    runner.__dict__.pop("_adopted_restart_plan", None)
    budgets = runner.__dict__.pop("_budgets_before_force", None)
    if budgets is not None:  # the force expected a stop that never came: drain as before it
        runner._restart_drain_timeout, runner._cron_drain_timeout = budgets
    from gateway.drain_control import RESTART_WAIT_REASON
    descriptor = getattr(runner, "session_runtime_descriptor", None)
    if isinstance(descriptor, dict) and descriptor.get("drain_reason") == RESTART_WAIT_REASON:
        descriptor.pop("drain_reason")
    if not getattr(runner, "_external_drain_active", False):  # an operator's drain still holds
        runner._scale_to_zero_status(runner._serving_state(), f"{what}: status restore failed")
        from gateway.session_ingress import resume_paused_drains
        resume_paused_drains(runner)  # under an operator's drain they would be refused, not answered
        from gateway.drain_notice import replay_carried
        replay_carried(runner)


def request_restart(runner, *, detached: bool, via_service: bool, requester: str = "unknown") -> bool:
    """Refuse new turns and schedule the restart task (idempotent). ``requester`` names the caller."""
    if runner._restart_task_started:
        logger.info("Restart request from %s ignored: a restart is already in progress", requester)
        return False
    session_key = ""
    with contextlib.suppress(Exception):
        from gateway.session_context import get_session_env
        session_key = get_session_env("HERMES_SESSION_KEY", "")
        if session_key:
            runner._session_initiated_restart[session_key] = True
    # Snapshot before yielding: even a cancellation in the same second must
    # not change the accepted request. Only publish after successful drain.
    try:
        from gateway.fork_ext.unclean_restart_notice import in_band_restart_id
        restart_id = in_band_restart_id(requester)
    except Exception:
        logger.debug("restart identity lookup failed", exc_info=True)
        import uuid
        restart_id = uuid.uuid4().hex
    runner._restart_requester = requester
    with contextlib.suppress(Exception):
        logger.warning(
            "PHASE=restart_requested requester=%s detached=%s via_service=%s session=%s active_work=%d",
            requester, detached, via_service, session_key or "-", runner._active_work_count())
    runner._restart_requested = True
    runner._restart_detached = detached
    runner._restart_via_service = via_service
    runner._restart_task_started = True
    runner._restart_committed = False
    # Refuse new turns; ``_running`` stays True so the active turn can still deliver its final response.
    runner._draining = True
    from gateway.drain_control import open_restart_wait
    open_restart_wait(runner)  # clients may still answer a turn parked on approval/clarify (#139041)
    # Pollers of GET /v1/runs/{id} see the boundary from the moment new turns are refused (#115133).
    mark_api_runs = getattr(runner, "_mark_api_runs_shutdown_requested", None)
    if callable(mark_api_runs):
        mark_api_runs()
    if getattr(runner, "_restart_force_event", None) is None:
        runner._restart_force_event = asyncio.Event()

    async def _run_restart() -> None:
        wait = getattr(runner, "_await_active_work_before_restart", None)
        idle = await (wait() if callable(wait) else await_idle(runner))
        if getattr(runner, "_stop_task", None) is not None:
            return
        settled: list = await _settle_and_commit(runner) if idle else []
        runner._restart_committed = True
        if runner._restart_force_event is not None and runner._restart_force_event.is_set():
            force_stop_budgets(runner)
        # Read the plan now, not at request time: a forced update pause replaces a /restart's relaunch.
        detached, via_service = runner._restart_detached, runner._restart_via_service
        # Detached helper only AFTER the wait, or its drain_timeout+5 deadline fires mid-turn.
        if detached:
            try:
                launched = await runner._launch_detached_restart_command()
            except Exception:
                logger.error("Failed to launch detached gateway restart helper", exc_info=True)
                launched = False
            if launched is False:
                # No helper will outlive this process: stopping now would stop the gateway for good.
                # Resume the settled adapters (Telegram's settle stops its updater) and raise:
                # ``_on_restart_done`` reopens admission and the gateway keeps serving.
                if settled and getattr(runner, "_stop_task", None) is None:
                    await _resume_settled(runner, settled)
                raise RuntimeError("detached restart helper could not be started")
        # Only commit the restart once the wait and detached launch have succeeded.
        try:
            from gateway.fork_ext.unclean_restart_notice import record_in_band_restart
            await asyncio.to_thread(
                record_in_band_restart, requester, restart_id=restart_id,
                detail=f"detached={detached} via_service={via_service}")
        except Exception:
            logger.debug("in-band restart ledger row failed", exc_info=True)
        await asyncio.sleep(0.05)
        await runner.stop(restart=True, detached_restart=detached, service_restart=via_service)

    def _stop_owns_shutdown() -> bool:
        return getattr(runner, "_stop_task", None) is not None or not getattr(runner, "_running", True)

    def _on_restart_done(task: asyncio.Task) -> None:
        # A task that ends before stop() (raised, or cancelled even before its first step) must not leave
        # the gateway refusing every turn and every further restart for the life of the process.
        exc = None if task.cancelled() else task.exception()
        if _stop_owns_shutdown():
            if exc is None:
                return
            if getattr(runner, "_stop_guard_entered", False):
                return  # stop()'s own guard logged it and its watchdog ends the process
            logger.error("Restart task failed while the gateway was already stopping, before the stop's "
                         "teardown guard: it may need an external restart", exc_info=exc)
            return
        if exc is None and not task.cancelled():
            return
        # One loop step LATER, with a re-check: a signal handler's create_task(runner.stop()) queued before
        # this callback has run its first step by then, and stop() assigns _stop_task with no await before it.
        task.get_loop().call_soon(_reset_after_early_end, task, exc, context=Context())

    def _reset_after_early_end(task: asyncio.Task, exc: BaseException | None) -> None:
        # ``cancel_update_pause`` undid this one itself, and a new restart may already be under way.
        if _stop_owns_shutdown() or runner._restart_task is not task:
            return
        logger.error(
            "Restart task ended before stop() (%s), before the gateway began stopping; clearing drain so new "
            "turns are accepted, and the next restart request will run; follow-ups spooled during the drain "
            "replay at the next boot", "cancelled" if task.cancelled() else type(exc).__name__, exc_info=exc)
        if getattr(runner, "_detached_restart_helper_started", False):
            logger.warning("The detached restart helper launched for this restart still runs and will "
                           "restart the gateway; this process launches no second helper, so if that "
                           "restart fails, a later detached /restart stops the gateway without relaunching it")
        chat_restart = getattr(runner, "_restart_command_source", None) is not None
        runner._restart_command_source = None  # a /restart's requester: the next restart is not theirs
        _reopen_after_restart(runner, "restart rollback")
        if chat_restart:  # nor is its notice; best-effort, after the recovery (a read-only home)
            try:
                (get_hermes_home() / ".restart_notify.json").unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove the failed /restart's notice", exc_info=True)

    # NOT in _background_tasks (``_stop_impl`` cancels those, #12875); strong ref on the runner.
    # Empty Context: a copied one would run the HOST restart as the requesting profile.
    runner._restart_task = Context().run(lambda: asyncio.create_task(_run_restart()))
    runner._restart_task.add_done_callback(_on_restart_done, context=Context())
    return True


def force_stop_budgets(runner) -> None:
    """A forced restart does not drain: ``stop()`` interrupts turns, delegations and processes."""
    runner.__dict__.setdefault("_budgets_before_force", (runner._restart_drain_timeout, runner._cron_drain_timeout))
    runner._restart_drain_timeout = 0.0
    runner._cron_drain_timeout = 0.0


def request_service_restart(runner) -> bool:
    """An ordinary update pause: restart when idle and exit for the service (exit 75). A restart
    already waiting (a ``/restart`` that captured a detached helper) is adopted: its plan becomes
    the pause's, so the waiting gateway does not launch that helper mid-update and the updater
    hears ``pausing`` instead of stopping a gateway that is still doing work. False only once the
    restart is committed (``_run_restart`` reads the plan then)."""
    if request_restart(runner, detached=False, via_service=True, requester="update-pause"):
        runner.__dict__.pop("_adopted_restart_plan", None)
        return True
    if getattr(runner, "_stop_task", None) is not None or getattr(runner, "_restart_committed", False):
        return False
    # Preserve the prior restart's relaunch plan so cancelling an update pause restores it intact.
    runner.__dict__.setdefault(
        "_adopted_restart_plan",
        (bool(getattr(runner, "_restart_detached", False)), bool(getattr(runner, "_restart_via_service", False))),
    )
    runner._restart_detached, runner._restart_via_service = False, True
    return True


def force_restart(runner, *, detached: bool = False, via_service: bool = True) -> bool:
    """Start a restart (or escalate a waiting one) that stops live work now. True when this call
    started or escalated it; False when ``stop()`` had already begun."""
    if getattr(runner, "_stop_task", None) is not None:
        return False
    if getattr(runner, "_restart_force_event", None) is None:
        runner._restart_force_event = asyncio.Event()
    runner._restart_force_event.set()
    force_stop_budgets(runner)
    if not request_restart(runner, detached=detached, via_service=via_service, requester="forced"):
        # A restart is already waiting: the force's relaunch plan replaces the one it captured
        # (an update pause must not launch a /restart's detached helper mid-update).
        runner._restart_detached, runner._restart_via_service = detached, via_service
    return True


def cancel_update_pause(runner) -> dict[str, bool]:
    """Cancel a pending update-pause wait or restore an adopted user ``/restart`` plan.

    Returns ``{"cancelled": bool, "plan_restored": bool}``:
    - ``cancelled=True``: an update-owned restart wait was cleared; gateway continues serving.
    - ``plan_restored=True``: an adopted pre-existing ``/restart`` had its original
      ``(detached, via_service)`` plan restored and stays pending.
    - Both ``False``: no wait was pending, or teardown/cutover has already begun (too late
      to cancel or restore).
    """
    if not getattr(runner, "_restart_requested", False):
        return {"cancelled": False, "plan_restored": False}
    if getattr(runner, "_stop_task", None) is not None or getattr(runner, "_restart_committed", False):
        return {"cancelled": False, "plan_restored": False}
    prior_plan = runner.__dict__.pop("_adopted_restart_plan", None)
    if prior_plan is not None:
        runner._restart_detached, runner._restart_via_service = prior_plan
        logger.info("Restored prior pending restart plan after update-pause cancel")
        return {"cancelled": False, "plan_restored": True}
    task = getattr(runner, "_restart_task", None)
    if task is not None and not task.done():
        task.cancel()
    runner._restart_task = None
    _reopen_after_restart(runner, "restart cancel")
    logger.info("Cancelled the pending restart; the gateway accepts turns again")
    return {"cancelled": True, "plan_restored": False}
