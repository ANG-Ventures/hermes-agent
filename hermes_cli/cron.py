"""Cron subcommand for hermes CLI."""

import contextlib
import importlib
import json
import math
import os
import re
import sqlite3
import sys
from datetime import timezone, UTC
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from hermes_cli._startup_fast import project_root_str

PROJECT_ROOT = Path(project_root_str())
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hermes_cli.colors import Colors, color


def _normalize_skills(single_skill=None, skills: Optional[Iterable[str]] = None) -> Optional[list[str]]:
    """Deduped, stripped skill names; None when neither argument was given."""
    if skills is None and single_skill is None:
        return None
    normalized: list[str] = []
    for item in list(skills) if skills is not None else [single_skill]:
        text = str(item or "").strip()
        if text and text not in normalized:
            normalized.append(text)
    return normalized


def _cron_api(**kwargs):
    from tools.cronjob_tools import cronjob as cronjob_tool
    return json.loads(cronjob_tool(**kwargs))


def _active_cron_provider_name() -> str:
    """Name of the scheduler this host runs ('builtin', 'chronos', …); 'builtin' on failure."""
    try:
        from cron.scheduler_provider import effective_cron_scheduler
        return effective_cron_scheduler().name or "builtin"
    except Exception:
        return "builtin"


def _builtin_gateway_liveness() -> Optional[bool]:
    """Tri-state readiness of a scheduler serving THIS home (None = probe failed).

    A gateway launched from this home proves itself by process liveness. Any other scheduler that
    ticks this home — the host multiplexer for a served profile, or the in-process ticker inside
    ``hermes serve`` / the Desktop backend (#121881) — proves itself only by the fresh heartbeat it
    writes into this home's store. External providers use their own machinery and are exempt.
    """
    try:
        if _active_cron_provider_name() != "builtin":
            return True
        # The runtime lock is held for exactly the gateway's lifetime — more reliable than PID
        # scanning (find_gateway_pids transiently misses the gateway right after a restart, and
        # inside the gateway it must never say "not running"). A crashing probe is "unknown".
        from gateway.run_sessions_only import owner_is_sessions_only, sessions_only_active
        from hermes_cli.gateway import find_gateway_pids, named_profile_served_by_running_multiplexer
        from hermes_constants import get_hermes_home
        # The dashboard relay's ``gateway run --sessions-only`` holds the lock but runs no ticker: only
        # a fresh heartbeat from a live writer (Desktop's in-process ticker) proves a scheduler beside it.
        # In that gateway's own process (the cronjob tool's turn) the process flag answers for every profile.
        sessions_only = sessions_only_active() or owner_is_sessions_only(get_hermes_home())
        if not sessions_only:
            with contextlib.suppress(Exception):
                from gateway.status import is_gateway_runtime_lock_active
                if is_gateway_runtime_lock_active():
                    return True
            if find_gateway_pids():
                return True
        from cron.jobs import get_ticker_heartbeat_age, ticker_heartbeat_writer_alive
        if not _ticker_age_is_fresh(get_ticker_heartbeat_age()):
            return False
        # A served named profile's heartbeat is the host multiplexer's, whose process the served
        # record already proves. Any other writer (the in-process ticker, a shared gateway whose
        # record omits this profile) must itself still be running: a killed ticker's last stamp
        # reads fresh for ~3 minutes and would queue manual runs nobody picks up.
        return (not sessions_only and named_profile_served_by_running_multiplexer()) or ticker_heartbeat_writer_alive()
    except Exception:
        return None


def _warn_if_gateway_not_running(result: Optional[dict[str, Any]] = None) -> None:
    """Warn at create/list time when the scheduler is not ready; stay silent on an unknown probe result.

    ``result`` is the cronjob tool's payload: when it already carries ``gateway_running`` (the tool
    ran the same probe), reuse it instead of scanning the process table a second time (t_e48a44b2).
    """
    if result is not None and "gateway_running" in result:
        liveness = result["gateway_running"]
    else:
        liveness = _builtin_gateway_liveness()
    if liveness is not False:
        return
    from hermes_cli.profiles import get_active_profile_name
    # Name the inspected profile: the shared gateway may well be running and ticking ANOTHER
    # profile's jobs, so a bare "not running" reads as a system claim it cannot make (#99579).
    print(color(f"  ⚠  Scheduler is not ready for profile '{get_active_profile_name()}': "
                "no gateway serves it and no fresh ticker heartbeat.", Colors.YELLOW))
    print(color("     If no gateway is running: hermes gateway install\n"
                "                    sudo hermes gateway install --system  # Linux servers\n"
                "     Check status:  hermes cron status", Colors.DIM))


def _format_lateness(seconds: float) -> str:
    """Render a lateness duration compactly: '31m', '2h 30m', '45s'."""
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        return "?"
    if seconds < 60:
        return f"{seconds}s"
    minutes, _ = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [(days, "d"), (hours, "h"), (minutes if not days else 0, "m")]
    return " ".join(f"{n}{unit}" for n, unit in parts if n) or "0m"


def _dispatch_kind_label(kind) -> Optional[str]:
    return {"catch_up": "catch-up after missed fire", "late": "late"}.get(kind)


def _next_run_overdue_seconds(next_run_at: Any) -> Optional[float]:
    """Seconds the stored ``next_run_at`` is already in the past (negative while still
    upcoming); None when it is not a parseable ISO timestamp.

    Parses through the scheduler's own ``_parse_aware`` so the CLI and the ticker agree on
    the instant (mixed UTC offsets, DST folds, legacy naive stamps read as system-local).
    """
    from cron.jobs import _parse_aware
    from hermes_time import now
    dt = _parse_aware(next_run_at)
    if dt is None:
        return None
    # Same-tzinfo subtraction is wall-clock arithmetic in Python; compare instants.
    return (now().astimezone(UTC) - dt.astimezone(UTC)).total_seconds()


def _effective_overdue_seconds(job: Optional[dict[str, Any]], next_run_at: Any) -> Optional[float]:
    """Seconds past the job's effective due instant (nominal ``next_run_at`` plus any deterministic
    spread offset), so a job intentionally held inside its jitter window is not flagged overdue."""
    overdue_s = _next_run_overdue_seconds(next_run_at)
    if overdue_s is None or job is None:
        return overdue_s
    from cron.occurrences import spread_offset_seconds

    return overdue_s - spread_offset_seconds(job, next_run_at)


def _not_fired_cause(job: Optional[dict[str, Any]]) -> str:
    """Why an overdue job has not fired: the hold this host has on it, else the question about the scheduler. A hold
    is the whole answer only while the ticker is known alive: with a dead one the job stays overdue after the hold.
    *job* is a stored record or a ``/cron`` list row, which carries ``job_id``."""
    from cron.agent_hold import hold_reason
    from cron.jobs import get_ticker_heartbeat_age, ticker_heartbeat_writer_alive

    job_id = (job.get("id") or job.get("job_id")) if job else None
    held = hold_reason(job_id) if job_id else None
    if not held:
        return "is the scheduler running?"
    if _ticker_age_is_fresh(get_ticker_heartbeat_age()) and ticker_heartbeat_writer_alive():
        return f"held on this host: {held}"
    return f"held on this host: {held}; and no live ticker heartbeat, is the scheduler running?"


def _next_run_row(job: dict[str, Any]) -> tuple[str, str]:
    """``("Next run" | "Overdue", value)`` for one job.

    A stamp parked past `cron doctor`'s grace on a job that is supposed to fire is the only
    user-visible trace of a dead scheduler; never present it as an upcoming run (#114309).
    """
    stamp = job.get("next_run_at", "?")
    overdue_s = _effective_overdue_seconds(job, stamp)
    if (overdue_s is None or overdue_s <= _OVERDUE_GRACE_SECONDS
            or not job.get("enabled", True) or job.get("state") in {"paused", "completed"}):
        return ("Next run", stamp)
    return ("Overdue", color(f"{stamp}  ({_format_lateness(overdue_s)} ago — the job has not fired; "
                                   f"{_not_fired_cause(job)})", Colors.YELLOW))


def _dispatch_display(dispatch: dict) -> Optional[str]:
    """One-line scheduled-vs-actual dispatch summary; None when the stamp is malformed.

    On-time dispatches render dim; late/catch-up dispatches render loudly so a run fired long
    after gateway downtime doesn't look like an ordinary success.

    See #99879.
    """
    if not isinstance(dispatch, dict):
        return None
    scheduled, actual, kind = (dispatch.get(k) for k in ("scheduled_at", "dispatched_at", "kind"))
    if not scheduled or not actual or not kind:
        return None
    lateness = _format_lateness(dispatch.get("lateness_seconds", 0))
    if kind == "on_time":
        return color(f"on time (scheduled {scheduled})", Colors.DIM)
    label = _dispatch_kind_label(kind) or "late"
    return (color(f"⚠ {label}: ", Colors.YELLOW) + f"scheduled {scheduled}, ran {actual} "
            + color(f"({lateness} late)", Colors.YELLOW))


def _print_banner(title: str) -> None:
    """Boxed cyan section header shared by ``cron list`` and ``cron incidents``."""
    print()
    rule = "─" * 73
    for line in (f"┌{rule}┐", "│" + " " * 25 + title.ljust(48) + "│", f"└{rule}┘"):
        print(color(line, Colors.CYAN))
    print()


def _unverified_targets(unverified) -> str:
    return ", ".join(map(str, unverified)) if isinstance(unverified, list) else str(unverified)


_STATE_BADGES = {"paused": ("[paused]", Colors.YELLOW), "completed": ("[completed]", Colors.BLUE)}


def cron_list(show_all: bool = False, as_json: bool = False):
    """List all scheduled jobs.

    ``as_json`` emits the raw job records as a JSON array on stdout instead of
    the human table. Agents and scripts inspecting cron state previously had to
    scrape the box-drawing table (or read ``cron/jobs.json`` directly, coupling
    to the on-disk layout) because the CLI exposed table output only.
    """
    from cron.jobs import effective_job_state, list_jobs
    from hermes_cli.profiles import get_active_profile_name

    # Fork contract (tests/hermes_cli/test_cron_list_json.py): the default listing asks the store
    # for enabled jobs only (``include_disabled=show_all``) and ``--json`` is exactly that set.
    if as_json:  # stdout is the JSON array and nothing else: no unwritable-store warning line
        print(json.dumps(list_jobs(include_disabled=show_all), indent=2, ensure_ascii=False, default=str))
        return

    _store_report, jobs = _probe_then_list_jobs(include_disabled=show_all, brief=True)
    if jobs is None:
        return
    if not show_all:
        # Upstream (3f399c0bd4): a paused job stays visible in the human table so the operator
        # sees what is parked instead of "No scheduled jobs"; other disabled jobs need --all.
        seen = {job.get("id") for job in jobs}
        jobs += [
            job for job in list_jobs(include_disabled=True)
            if job.get("id") not in seen and effective_job_state(job) == "paused"
        ]

    if not jobs:
        print(color(f"No scheduled jobs in profile '{get_active_profile_name()}'.\n"
                    "Create one with 'hermes cron create ...' or the /cron command in chat.", Colors.DIM))
        return

    _print_banner(f"Scheduled Jobs (profile: {get_active_profile_name()})")

    for job in jobs:
        # effective_job_state honours the scheduler flag — never [paused] when enabled=true.
        badge = _STATE_BADGES.get(effective_job_state(job)) or (
            ("[active]", Colors.GREEN) if job.get("enabled", True) else ("[disabled]", Colors.RED))
        print(f"  {color(job.get('id', '?'), Colors.YELLOW)} {color(*badge)}")
        for label, value in _job_rows(job):
            print(f"    {label + ':':<11}{value}")
        for line in _job_warnings(job):
            print(f"    {line}")
        print()

    _warn_if_gateway_not_running()


def _last_run_display(job: dict[str, Any]) -> str:
    last_status = job["last_status"]
    if last_status == "ok":
        return color("ok", Colors.GREEN)
    if last_status == "unknown":
        # Outcome undetermined (scheduler restarted mid-run) — NOT a failure. Yellow so it
        # reads as "we don't know", not "it broke" (fork #532).
        return color(f"unknown: {job.get('last_error', 'outcome not recorded')}", Colors.YELLOW)
    if last_status == "delivery_queued":
        return color("finished; delivery is still in progress", Colors.YELLOW)
    if last_status == "delivery_failed":
        # Agent succeeded but the result never reached the user — not green; last_error is None.
        return color(f"ran, but the result was not delivered ({_short_reason(job.get('last_delivery_error'))}). "
                     f"{_delivery_fix_hint(job)}", Colors.YELLOW)
    if last_status == "deferred":
        # A run put off on purpose. The stored streak is of the failures before it, so it says nothing about this run.
        return color(f"deferred: {job.get('last_error', '?')}", Colors.YELLOW)
    display = color(f"{last_status}: {job.get('last_error', '?')}", Colors.RED)
    streak = int(job.get("failure_streak") or 0)
    if streak >= 2:
        display += color(f"  ({streak} failures in a row)", Colors.RED)
    return display


def _job_rows(job: dict[str, Any]) -> list[tuple[str, str]]:
    """``(label, value)`` detail rows for one job in ``cron list``."""
    # `repeat` / `deliver` may be present-but-null (dict-default only covers a missing key).
    repeat_info = job.get("repeat") or {}
    repeat_times = repeat_info.get("times")
    # `deliver` may be present-but-null in the job record (same pitfall as `repeat` above), so coalesce to
    # the default rather than relying on the dict-default, which only applies to a missing key. A null value
    # would otherwise reach `", ".join(None)` and crash the whole listing (#32896).
    deliver = job.get("deliver") or ["local"]
    skills = job.get("skills") or ([job["skill"]] if job.get("skill") else [])
    monitor_source = job.get("monitor_script") or job.get("monitor_url")
    mon_state = job.get("monitor_state") or {}
    latest_execution = job.get("latest_execution") or {}
    optional = [
        ("Skills", ", ".join(skills) if skills else ""),
        ("Script", job.get("script")),
        ("Monitor", f"{monitor_source} (agent runs only on output change)" if monitor_source
         else ""),
        ("Changed", mon_state.get("last_changed_at") if monitor_source else ""),
        ("Mode", color("no-agent", Colors.DIM) + " (script stdout delivered directly)"
         if job.get("no_agent") else ""),
        ("Timezone", job.get("timezone")),
        ("Grace", f"{job['grace_minutes']} min" if job.get("grace_minutes") is not None else ""),
        ("Jitter", f"up to {job['jitter_seconds']}s" if job.get("jitter_seconds") else ""),
        ("Workdir", job.get("workdir")),
        ("Python", job.get("interpreter")),
        ("Fallback", _fallback_display(job)),
        ("Last run", f"{job.get('last_run_at', '?')}  {_last_run_display(job)}"
         if job.get("last_status") else ""),
        ("Dispatch", _dispatch_display(job.get("last_dispatch"))),
        ("Execution", f"{latest_execution.get('status', '?')}  {latest_execution.get('id', '?')}"
         if latest_execution else "")]
    return [
        ("Name", job.get("name", "(unnamed)")),
        ("Schedule", job.get("schedule_display", job.get("schedule", {}).get("value", "?"))),
        ("Repeat", f"{repeat_info.get('completed', 0)}/{repeat_times}" if repeat_times else "∞"),
        _next_run_row(job),
        ("Deliver", deliver if isinstance(deliver, str) else ", ".join(deliver)),
    ] + [(label, value) for label, value in optional if value]


def _short_reason(text: Any, limit: int = 120) -> str:
    """First line of an adapter/error blob, whitespace-collapsed and capped, or 'no details'."""
    first = str(text or "").strip().splitlines()
    reason = " ".join(first[0].split()) if first else ""
    return (reason[: limit - 1] + "…") if len(reason) > limit else (reason or "no details")


def _delivery_fix_hint(job: dict[str, Any]) -> str:
    return (f"Check the target with `hermes cron status` or change it with "
            f"`hermes cron edit {job.get('id', '<id>')} --deliver <target>`.")


def _missed_fire_issue(job: dict[str, Any], fire_err: dict[str, Any]) -> str:
    return (f"missed scheduled fire at {fire_err.get('at', '?')}: {_short_reason(fire_err['detail'])}. "
            "The messaging gateway was unreachable. Run `hermes gateway restart`, then "
            f"`hermes cron run {job.get('id', '<id>')}` to run it now.")


def _job_warnings(job: dict[str, Any]) -> list[str]:
    """Delivery / fire warning lines for one job in ``cron list``."""
    lines = []
    if queued := job.get("last_delivery_queued"):
        lines.append(f"Delivery still in progress (the result was handed off but not confirmed yet): {queued}")
    if job.get("last_delivery_error"):
        lines.append(f"{color('⚠ The result was not delivered:', Colors.YELLOW)} "
                     f"{_short_reason(job['last_delivery_error'])}. {_delivery_fix_hint(job)}")
    # A live adapter acked the last send but returned no message_id / raw_response
    # (Slack/Matrix/Mattermost shape): accepted as delivered, but say so here.
    if unverified := job.get("last_delivery_unverified"):
        lines.append(f"{color('⚠ Delivery UNVERIFIED:', Colors.YELLOW)} adapter acked "
                     f"{_unverified_targets(unverified)} without message_id/raw_response")
    fire_err = job.get("last_fire_error")
    if isinstance(fire_err, dict) and fire_err.get("detail"):
        lines.append(color(f"⚠ {_missed_fire_issue(job, fire_err)}", Colors.RED))
    # Sticky last-failure stamp (#118354): survives a later success, so a job that
    # self-healed still shows that a run failed recently. While last_status itself
    # reports the failure this is redundant-but-consistent; after recovery it is the
    # only job-level trace left.
    last_failure = job.get("last_failure")
    if isinstance(last_failure, dict) and last_failure.get("detail"):
        recovered = str(job.get("last_status") or "") in {"ok", "delivery_queued"}
        lines.append(color(
            f"⚠ Last failure at {last_failure.get('at', '?')}: "
            f"{_short_reason(last_failure['detail'])}" + (" — recovered since" if recovered else ""),
            Colors.YELLOW if recovered else Colors.RED))
    return lines


def cron_tick(lane="all", named_rows_only=False):
    """Run due jobs once and exit (external-scheduler mode: a system crontab calls this).

    No gateway runs here by definition, and none is started: agent jobs are skipped with a logged
    reason until the gateway is up (headless surfaces refuse rather than spawn). ``lane``: see
    ``cron.scheduler_tick.tick``. ``named_rows_only``: this computer's scheduler runs beside the
    main one and takes only the jobs whose ``runs_on`` names it (cron/runs_on.py). A computer the
    host registry does not carry cannot be named by any job, so the tick is refused (exit 2)
    before the store or its locks are touched. That tick starts its jobs, gives the tick lock back and then waits
    for them: the next one, another process a minute later, must not wait for a slow job (t_087e291a). What keeps a
    job from running twice is its fire claim."""
    from cron.scheduler import CronTickYielded, _shutdown_parallel_pool, tick
    from hermes_cli.observability.shared_metrics_process import begin_process

    scope = {}
    if named_rows_only:
        from cron.runs_on import HOSTS_REL, registered_host

        if registered_host() is None:
            print(f"✗ cron tick --named-rows-only refused: this computer is not a host in {HOSTS_REL}; "
                  "no job was run", file=sys.stderr)
            return 2
        scope.update(named_rows_only=True, sync=False)
    begin_process("cron")
    try:
        tick(verbose=True, lane=lane, headless=True, **scope)
        if named_rows_only:
            _shutdown_parallel_pool()  # returns when every job started above has ended
    except CronTickYielded as exc:
        # Inert for a one-shot CLI (no boot fingerprint); report cleanly rather than traceback.
        print(color(f"✗ {exc}", Colors.YELLOW))
        print("  A fresher gateway process owns the runtime lock and will fire due jobs; this "
              "stale process yielded its tick.")
        return 1
    except OSError as exc:
        # Real lock-acquisition failures (EMFILE, EACCES) propagate; they are not contention.
        # For the one-shot CLI surface, report cleanly instead of dumping a traceback; the gateway ticker
        # loop handles its own retry. See #87644.
        print(color(f"✗ Cron tick failed: {exc}", Colors.RED))
        print("  Check `hermes cron status` and the gateway log for details.")
        return 1
    return 0


def cron_deliver_run(host):
    """Deliver the output of a run ``host`` made of a job of this store (JSON on stdin, t_087e291a). Says on stdout how
    many messages went out, also when some did not."""
    from cron.fork_ext.studio_delivery import deliver_here

    error, posted = deliver_here(json.load(sys.stdin), host)
    print(f"posted {posted}")
    if error:
        print(f"not delivered: {error}", file=sys.stderr)
        return 1
    return 0


def cron_carry_run():
    """Take over jobs' last runs from another computer: ``{job id: runtime fields}`` as JSON on stdin (t_087e291a)."""
    from cron.jobs import carry_run

    for job_id, runtime in json.load(sys.stdin).items():
        runs = f", {runtime['repeat.completed']} runs counted" if "repeat.completed" in runtime else ""
        print(f"{job_id}: {f'taken over{runs}' if carry_run(job_id, runtime) else 'kept: the run known here is newer'}")
    return 0


def _record_abandoned_cron_turns(signum: int) -> int:
    """Record the in-flight cron turns this process is about to die with.

    ``cron run --wait`` is usually wrapped in ``timeout(1)`` (digest-job-runner),
    whose SIGTERM used to kill the CLI with Python's default action: the turn's
    ``turn_api_calls`` rows stayed with no ``turns`` row (t_4e9dd8d5, x-feed-brief
    and morning-digest attempts at rc=124). Same provisional ``on_turn_abandoned``
    row the gateway writes at shutdown. Never raises.
    """
    try:
        from agent.turn_finalizer import emit_abandoned_session_ends
        from cron.scheduler import live_cron_agents

        agents = live_cron_agents()
        return emit_abandoned_session_ends(agents, f"signal_{int(signum)}") if agents else 0
    except Exception:
        return 0


# Slack past the hook budget for the record path's own work (ledger read, lock hand-off).
_ABANDON_RECORD_MARGIN_SECS = 5.0


def _abandon_record_wait_secs() -> float:
    """How long the signal handler waits for the abandoned-turn record before ``os._exit``.

    Derived from ``plugins.hook_callback_timeout`` (Prism 33a31a0e74cc): a literal 10 s killed a
    blackbox write the hook budget still allowed, leaving ``turn_api_calls`` with no ``turns`` row.
    ``<= 0`` (bounding disabled) falls back to the default budget so the exit stays bounded.
    Resolved at install time, never in the handler: the config read takes locks the interrupted
    main thread may hold. The only supervisor of ``cron run --wait`` is ``timeout(1)`` without
    ``-k`` (digest-job-runner), which never follows SIGTERM with SIGKILL, so this wait is not cut.
    """
    from hermes_cli.plugins import _resolve_hook_callback_timeout
    from hermes_cli.plugins_dispatch import _HOOK_CALLBACK_TIMEOUT_SECS

    try:
        budget = float(_resolve_hook_callback_timeout())
    except Exception:
        budget = _HOOK_CALLBACK_TIMEOUT_SECS
    # Non-finite too (Prism f094fa505f02): ``.nan`` passes the resolver's range checks, and
    # ``Thread.join(timeout=nan)`` raises in the handler before ``os._exit`` runs.
    if not math.isfinite(budget) or budget <= 0:
        budget = _HOOK_CALLBACK_TIMEOUT_SECS
    return budget + _ABANDON_RECORD_MARGIN_SECS


def _install_abandon_on_signal() -> dict[int, Any]:
    """SIGTERM/SIGHUP: record in-flight cron turns, then exit 128+signum.

    Only from the main thread (``signal.signal`` raises elsewhere); returns the
    handlers it replaced so the caller can restore them.
    """
    import os
    import signal
    import threading

    previous: dict[int, Any] = {}
    if threading.current_thread() is not threading.main_thread():
        return previous
    fired = threading.Event()
    record_wait = _abandon_record_wait_secs()
    # Load the record path's modules now, not in the handler (t_32c2a03c): imported after the
    # signal, agent.turn_finalizer pulled ~190 modules on the recorder thread and the handler's
    # bounded wait ran out on a loaded host. The job itself imports them anyway. A failure here
    # is left to the recorder, which swallows it.
    for module in ("agent.turn_finalizer", "cron.scheduler"):
        with contextlib.suppress(Exception):
            importlib.import_module(module)

    def _handler(signum, _frame):
        # One-shot: a second signal (SIGHUP after SIGTERM) must not record twice.
        if fired.is_set():
            return
        fired.set()
        # Record on a helper thread with a bounded wait: the interrupted main thread may hold a
        # non-reentrant lock the record path takes (``_live_cron_agents_lock`` at agent
        # registration), and the handler must exit regardless.
        recorder = threading.Thread(
            target=_record_abandoned_cron_turns, args=(signum,), name="cron-abandon-record",
            daemon=True)
        recorder.start()
        recorder.join(timeout=record_wait)
        with contextlib.suppress(Exception):
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(128 + int(signum))

    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            previous[signum] = signal.signal(signum, _handler)
        except (OSError, RuntimeError, ValueError):
            previous.pop(signum, None)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    import signal

    for signum, handler in previous.items():
        with contextlib.suppress(OSError, RuntimeError, ValueError, TypeError):
            signal.signal(signum, handler)


def cron_run_now(job_id: str) -> int:
    """Run a single job synchronously to completion and report the outcome.

    Backs `hermes cron run <id> --wait`. Runs the job right now (regardless of
    schedule) using the scheduler's full execute → save → deliver → mark
    pipeline, then prints success/failure with the delivered response.
    """
    from cron.scheduler import run_job_now

    print(color(f"Running job {job_id} now (synchronous, streaming to logs)…", Colors.CYAN))
    previous = _install_abandon_on_signal()
    try:
        result = run_job_now(job_id, verbose=True)
    finally:
        _restore_signal_handlers(previous)

    job_id = result.get("job_id", job_id)
    if result.get("deferred_to"):
        print(color(f"⏸ Job {job_id} not started: {result['error']}", Colors.YELLOW))
        return 1
    if result.get("success"):
        print(color(f"✓ Job {job_id} completed", Colors.GREEN))
        if result.get("output_file"):
            print(f"  Output: {result['output_file']}")
        if result.get("delivery_error"):
            print(color(f"  ⚠ Delivered with error: {result['delivery_error']}", Colors.YELLOW))
        final = (result.get("final_response") or "").strip()
        if final:
            preview = final if len(final) <= 800 else final[:800] + "…"
            print()
            print(preview)
        return 0

    print(color(f"✗ Job {job_id} failed: {result.get('error', 'unknown error')}", Colors.RED))
    return 1


# What happened to the run's message, as `cron runs` prints it.
_DELIVERY_OUTCOME_LABELS = {
    "delivered": ("delivered", Colors.GREEN),
    "failed": ("NOT delivered", Colors.RED),
    "unknown": ("unknown (may have arrived)", Colors.YELLOW),
    "unverified": ("failed or cut off (queue unreadable)", Colors.YELLOW),
    "queued": ("delivery pending", Colors.YELLOW),
    "not_configured": ("not delivered: no target", Colors.YELLOW),
    "suppressed": ("nothing sent", Colors.DIM),
    "suppressed_acked": ("notice withheld", Colors.DIM),
}


def _delivery_outcome_label(outcome: Optional[str]) -> str:
    if not outcome:
        return "-"
    label, label_color = _DELIVERY_OUTCOME_LABELS.get(outcome, (outcome, Colors.DIM))
    return color(label, label_color)


def cron_runs(job_id: Optional[str] = None, limit: int = 20):
    """Show indexed durable cron execution history, with what became of each run's message."""
    from cron.delivery_outcome import reported_outcomes
    from cron.executions import list_executions
    records = list_executions(job_id=job_id, limit=limit)
    if not records:
        print("No cron execution attempts recorded.")
        return
    outcomes = reported_outcomes(records)
    for record in records:
        print(f"{record.get('id', '?')}  {record.get('status', '?'):<9}  "
              f"delivery={_delivery_outcome_label(outcomes[record['id']])}  "
              f"job={record.get('job_id', '?')}  source={record.get('source', '?')}  "
              f"{record.get('claimed_at', '?')}")
        if record.get("error"):
            print(f"    {record['error']}")


_INCIDENT_STATE_COLORS = {"detected": Colors.RED, "alerted": Colors.YELLOW, "resolved": Colors.GREEN,
                          "closed": Colors.DIM}


def _close_removed_incidents(*, apply: bool) -> int:
    """End the open incidents of jobs that no longer exist (a job removed before removal did this, or by an edit of
    jobs.json). Counts only unless *apply*. No job at all, or one without an id, is a broken store: refused, because
    then an incident's job may exist all the same."""
    from cron.incidents import list_incidents, resolve_incidents_of_removed_jobs
    from cron.jobs import load_jobs
    existing = {str(job.get("id") or "") for job in load_jobs()}
    if not existing or "" in existing:
        print(color("✗ This profile's cron store lists no job, or a job without an id; nothing changed.", Colors.RED))
        return 1
    still_open = [inc for inc in list_incidents() if inc["state"] in {"detected", "alerted"}]
    orphans = [inc for inc in still_open if inc["job_id"] not in existing]
    for inc in orphans:
        print(f"  {inc['id']}  {inc['state']:<8}  job={inc['job_id']}  last seen {inc['last_seen_at']}")
    jobs = {inc["job_id"] for inc in orphans}
    print(f"{len(orphans)} of {len(still_open)} open incidents belong to {len(jobs)} jobs that no longer exist.")
    if not apply:
        print("Dry run: nothing changed. Add --apply to mark them resolved (kept as history, not acknowledged).")
        return 0
    print(color(f"✓ {resolve_incidents_of_removed_jobs(jobs)} incident(s) marked resolved.", Colors.GREEN))
    return 0


def cron_incidents(args) -> int:
    """List (``[--state <s>]``), ``ack <id>`` or ``close-removed`` durable cron failure incidents.

    Acking closes an incident so its failure ping stays silent until the error signature changes.
    """
    from cron.incidents import ack_incident, list_incidents
    action = getattr(args, "incident_action", "list")
    if action == "ack":
        incident_id = getattr(args, "incident_id", None)
        if not incident_id:
            print(color("✗ Incident ID required: hermes cron incidents ack <incident_id>", Colors.RED))
            return 1
        if ack_incident(incident_id):
            print(color(f"✓ Incident {incident_id} acknowledged (closed).", Colors.GREEN))
        else:
            print(color(f"Incident {incident_id} not found or already closed.", Colors.YELLOW))
        return 0

    if action == "close-removed":
        return _close_removed_incidents(apply=getattr(args, "apply", False))

    state = getattr(args, "state", None)
    incidents = list_incidents(state=state)
    if not incidents:
        print(color("No cron failure incidents recorded.", Colors.DIM))
        if state:
            print(color(f"  (filtered by state '{state}')", Colors.DIM))
        return 0

    _print_banner("Cron Failure Incidents")
    for inc in incidents:
        state_display = color(inc["state"], _INCIDENT_STATE_COLORS.get(inc["state"], Colors.DIM))
        error_text = re.sub(r"\s+", " ", inc.get("error") or "").strip()
        if len(error_text) > 160:
            error_text = error_text[:157].rstrip() + "..."
        rows = [("Job", inc["job_id"]), ("Type", inc.get("failure_type", "unknown")),
                ("First seen", inc.get("first_seen_at", "?")),
                ("Last seen", inc.get("last_seen_at", "?")), ("Error", error_text),
                ("Output", inc.get("output_file"))]
        print(f"  {color(inc['id'], Colors.YELLOW)}  {state_display}")
        for label, value in rows:
            if label != "Output" or value:
                print(f"    {label + ':':<12}{value}")
        print()
    print(color(f"  {len(incidents)} incident(s)  |  ack one with: hermes cron incidents ack <id>",
                Colors.DIM))
    return 0


_PERMISSION_HINT = ("  Hint: jobs.json may be owned by another user (e.g. rewritten by a root "
                    "`docker exec hermes hermes cron ...`). Fix ownership to match the gateway "
                    "user, and prefer `docker exec -u <uid>:<gid>`.")
_FD_EXHAUSTION_HINT = ("  Hint: the ticker hit file-descriptor exhaustion (EMFILE). The scheduler "
                       "now retries with backoff and attempts fd reclamation, but if the leak "
                       "persists, restart the gateway to recover scheduling.")


def _ticker_age_is_fresh(age: Optional[float]) -> bool:
    from cron.jobs import TICKER_INTERVAL_SECONDS
    return age is not None and age <= TICKER_INTERVAL_SECONDS * 3 + 20


def _estop_engaged() -> bool:
    try:
        from agent.estop import is_engaged
        return is_engaged()
    except Exception:
        return False


def _store_unwritable_report() -> Optional[dict]:
    """Probe the active cron store (never a marker inside it): ``None`` when it accepts writes.
    Runs before any job read: loading jobs re-secures the dir, which can mask a mode problem."""
    from cron.jobs import _current_cron_store
    from cron.store_health import probe_report
    return probe_report(_current_cron_store().cron_dir)


def _probe_then_list_jobs(*, include_disabled: bool, brief: bool = False):
    """``(store report or None, jobs or None)``. Probes and prints the unwritable-store warning
    BEFORE reading jobs: loading re-secures the dir mode (masking a mode problem), and on an
    unwritable store the read itself can fail (it creates cron/output). Jobs is ``None`` only
    when that read failed on a store already reported unwritable."""
    from cron.jobs import list_jobs
    if (report := _store_unwritable_report()) is not None:
        _print_store_unwritable(report, brief=brief)
    try:
        return report, list_jobs(include_disabled=include_disabled)
    except (OSError, sqlite3.Error):  # the runtime rows live in SQLite (cron/runtime_state.py)
        if report is None:
            raise
        return report, None


def _print_store_unwritable(report: dict, *, brief: bool = False) -> None:
    if brief:  # `cron list`: one line
        print(color(f"⚠ Cron store {report['store']} is NOT writable ({report['error']}) — scheduled jobs "
                    f"are being skipped; {report['fix']}. See `hermes cron status`.", Colors.RED))
        return
    print(color("⚠ Cron store is NOT writable — scheduled jobs are being skipped", Colors.RED))
    print(color(f"  {report['store']}: {report['error']} (last successful write {report['since']})", Colors.RED))
    print(color(f"  Fix: {report['fix']}. Each due job then fires once on the next tick.", Colors.YELLOW))


def _print_ticker_health(pids: list, restart_command: str = "hermes gateway restart") -> None:
    """Report builtin-ticker liveness for a gateway process known to be alive.

    The ticker THREAD can die silently or stay alive while every tick fails, so check both
    the liveness heartbeat and the last-successful-tick marker before saying "will fire".
    """
    # See #32612, #32895.
    from cron.jobs import (
        get_ticker_heartbeat_age, get_ticker_last_error, get_ticker_success_age)
    from cron.scheduler import _is_fd_exhaustion_text as _cron_is_fd_exhaustion_text
    from cron.scheduler import stale_code_yield_labels
    hb_age = get_ticker_heartbeat_age()
    ok_age = get_ticker_success_age()
    last_error = get_ticker_last_error()
    pid_line = f"  PID: {', '.join(map(str, pids))}" if pids else None

    def _warn(headline: str) -> None:
        print(color(headline, Colors.YELLOW))
        if pid_line:
            print(pid_line)

    if hb_age is None:
        # Ticker never started (non-cron profile, gateway just started, or a config issue).
        _warn("⚠ Gateway is running but the cron ticker has not reported a heartbeat.")
        print("  Cron jobs will NOT fire until the ticker writes its first heartbeat.\n"
              "  If the gateway just started, wait ~60s and re-run `hermes cron status`.\n"
              f"  If heartbeat never appears, restart: {restart_command}")
    elif not _ticker_age_is_fresh(hb_age):  # ticker thread is gone
        _warn("⚠ Gateway is running but the cron ticker looks STALLED — "
              f"no heartbeat for {int(hb_age)}s (expected every ~60s).")
        print(f"  Cron jobs may NOT be firing. Restart: {restart_command}")
    elif (skew := stale_code_yield_labels(last_error)) is not None:
        # `hermes update` moved the checkout under a running gateway: its ticker yields every
        # tick (heartbeat stays fresh, nothing dispatches) until the process is restarted (#117275).
        _warn("⚠ Gateway is running STALE code — its cron ticker yields every tick and "
              "fires NOTHING.")
        print(color(f"  Booted on {skew[0]}, checkout is now at {skew[1]} "
                    "(the code was updated under the running gateway).", Colors.RED))
        print(f"  Restart it onto the new code: {restart_command}")
    elif last_error and (ok_age is None or not _ticker_age_is_fresh(ok_age)):
        # Loop alive but every tick fails (or has never succeeded since boot).
        _warn("⚠ Gateway and cron ticker are running, but no tick has "
              f"succeeded {'in ' + str(int(ok_age)) + 's' if ok_age is not None else 'yet'} "
              "— ticks may be failing.")
        if last_error:
            # WHY ticks fail: root-rewritten jobs.json (PermissionError) or fd exhaustion.
            # Show WHY ticks fail — e.g. a root-rewritten jobs.json (PermissionError) that silently locked
            # out the ticker's uid for ~14h in the field (#68483), or fd exhaustion (EMFILE) that used to
            # stall the scheduler invisibly (#87644).
            print(color(f"  Last tick error: {last_error}", Colors.RED))
            if "Permission denied" in last_error:
                print(color(_PERMISSION_HINT, Colors.YELLOW))
            elif _cron_is_fd_exhaustion_text(last_error):
                print(color(_FD_EXHAUSTION_HINT, Colors.YELLOW))
        print("  Check the gateway log for 'Cron tick error'.")
    elif ok_age is None or not _ticker_age_is_fresh(ok_age):
        # Heartbeat fresh, no error, but no admitted tick recently (or ever): a busy tick lock, a
        # pause or a drain only beats. Progress is UNCONFIRMED, never healthy; not a failure either.
        since = f"in {int(ok_age)}s" if ok_age is not None else "yet"
        if _estop_engaged():
            _warn("⏸ Cron is PAUSED (`hermes pause`): the ticker is alive but no tick has "
                  f"dispatched {since}.")
            print("  No job will fire until `hermes resume`.")
        else:
            _warn("⚠ Gateway and cron ticker are running, but no tick has completed successfully "
                  f"{since} — progress UNCONFIRMED.")
            print("  No tick error is recorded: another process may hold this profile's cron tick "
                  "lock, or the gateway is draining.")
    else:
        print(color("✓ Gateway is running — cron jobs will fire automatically", Colors.GREEN))
        if pid_line:
            print(pid_line)
        if hb_age is not None:
            print(f"  Ticker heartbeat: {int(hb_age)}s ago")


def _record_label_outcome(record, label: str):
    if not isinstance(record, dict):
        return None
    entry = (record.get("cron_script_lane_last_outcome") or {}).get(label)
    return entry if isinstance(entry, dict) and entry.get("at") else None


def _serving_gateway_delegation(records) -> Optional[bool]:
    """``cron_script_lane_delegation == 1`` of the first record whose pid is alive; a live record
    without the field (pre-S3 code) reads False. None when no record names a live pid."""
    from gateway import status

    for rec in records:
        if not isinstance(rec, dict):
            continue
        try:
            alive = status._pid_exists(int(rec["pid"]))
        except Exception:
            continue
        if alive:
            return rec.get("cron_script_lane_delegation") == 1
    return None


def script_lane_owner_line(home=None, *, now=None) -> str:
    """Who ticks ``home``'s cron script lane (spec §5.3), as one ``script lane: ...`` line. Never
    names the gateway while the gateway's last tick for the home found the lane lock-skipped."""
    from cron import lanes, script_runner
    from hermes_constants import get_default_hermes_root, get_hermes_home

    home = Path(home) if home is not None else Path(get_hermes_home())
    now = now if now is not None else lanes._now()
    label = lanes.home_label(home)
    hb = lanes.read_runner_heartbeat(home)

    def age(stamp) -> Optional[int]:
        try:
            return int(round(lanes._age_s(stamp, now)))
        except (TypeError, ValueError):
            return None

    def record(path: Path):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
        return None

    # The gateway's own report of its last tick for this home: the home's own gateway record, or
    # the host gateway's (root) record that multiplexes it. The newest entry wins.
    own_record = record(home / "gateway_state.json")
    entries = [e for e in (_record_label_outcome(own_record, label),
                           _record_label_outcome(record(get_default_hermes_root() / "gateway_state.json"), label))
               if e is not None]
    last = max(entries, key=lambda e: str(e.get("at"))) if entries else None
    if last is not None and last.get("outcome") == lanes.TickOutcome.LOCK_BUSY.value:
        skipped = age(last.get("at"))
        if skipped is not None and skipped <= 3 * lanes.RUNNER_CYCLE_S:
            holder = (f"runner pid {hb.get('pid')}" if isinstance(hb, dict) and hb.get("tick_started_at")
                      else "unknown")
            return f"script lane: LOCK-SKIPPED by {holder} (gateway did not tick it, last {skipped} s)"
    # The knob that decides delegation is the SERVING gateway's (its process home), not this CLI
    # process home's: read the live gateway's published cron_script_lane_delegation (the home's
    # own gateway first, then the root gateway that multiplexes it); the process-home knob only
    # when no live gateway record exists.
    knob_on = _serving_gateway_delegation(
        (own_record, record(get_default_hermes_root() / "gateway_state.json")))
    if knob_on is None:
        knob_on = lanes.knob_enabled()
    if not knob_on:
        return "script lane: gateway (cron.script_runner.enabled=false)"
    marker = script_runner.trip_marker_path()
    if marker.exists():
        trip = record(marker) or {}
        return (f"script lane: gateway (runner standby: watchdog tripped {trip.get('at', '?')} on "
                f"{trip.get('home', '?')}; run 'hermes cron runner rearm')")
    if not isinstance(hb, dict):
        return "script lane: gateway (no runner heartbeat)"
    if lanes.runner_progressing(home):
        return f"script lane: runner pid {hb.get('pid')} (active, ok {age(hb.get('last_ok_at'))} s ago)"
    if lanes.runner_handing_over(home):
        return (f"script lane: waiting for the next runner (pid {hb.get('pid')} draining "
                f"{age(hb.get('draining_since'))} s; gateway takes it at {lanes.RUNNER_HANDOVER_MAX_S} s)")
    reason = hb.get("standby_reason") if hb.get("state") == "standby" else None
    if reason == "host_precondition":
        failing = []
        with contextlib.suppress(Exception):
            failing = [e for e in lanes.host_gateways() if not lanes.code_contains_s1(e.code_sha)]
        names = "; ".join(f"{lanes.home_label(e.home)} pid {e.pid} on {(e.code_sha or 'none')[:12]}"
                          for e in failing) or "a gateway on pre-S1 code"
        return f"script lane: runner standby (host precondition: {names})"
    if reason == "home_gateway_not_delegating":
        pid = (own_record or {}).get("pid", "?")
        return f"script lane: profile gateway pid {pid} (runner standby: home gateway does not delegate)"
    ok = age(hb.get("last_ok_at"))
    if ok is not None:
        return f"script lane: gateway (runner last ok {ok} s ago)"
    state = hb.get("state") or "unknown"
    return f"script lane: gateway (runner {state}{': ' + reason if reason else ''}, never ok)"


def cron_status():
    """Show cron execution status."""
    from hermes_cli.gateway import find_gateway_pids, named_profile_served_by_running_multiplexer
    from hermes_cli.profiles import get_active_profile_name
    print()

    store_report, active_jobs = _probe_then_list_jobs(include_disabled=False)
    if active_jobs is None:
        print(color("  Jobs could not be read from the unwritable store.", Colors.RED))
    elif store_report is not None:
        overdue = sum(1 for j in active_jobs if (_next_run_overdue_seconds(j.get("next_run_at")) or 0) > 0)
        print(color(f"  {overdue} due run(s) not fired", Colors.RED))
    if store_report is not None:
        print()
    provider = _active_cron_provider_name()
    if provider != "builtin":
        # External providers fire via webhook: no ticker thread / heartbeat file by design, so
        # the liveness heuristics would always say "stalled".
        print(color(f"✓ Cron provider: {provider} — jobs fire via the managed scheduler, "
                    "not the in-process ticker.", Colors.GREEN))
        print(color("  (No ticker heartbeat is expected for an external provider; "
                    "due jobs are delivered by an authenticated webhook.)", Colors.DIM))
    else:
        from gateway.host_topology import host_gateway_serving
        active = get_active_profile_name()
        # FIRST question under multiplex-only: is the HOST gateway alive and does it tick THIS
        # profile? Starting from find_gateway_pids() (argv `-p <name>`) made every served profile
        # report "not running" and told the user to start a SECOND host process.
        host = None
        with contextlib.suppress(Exception):
            host = host_gateway_serving(active)
        pids = [] if host is not None else find_gateway_pids()
        gateway_alive_via_lock = False
        served_by_multiplexer = False
        in_process_ticker = False
        if host is None and not pids:
            # The pid scan transiently misses a live gateway right after a restart; the runtime
            # lock proves the process is alive. Declare "not running" only when both agree.
            with contextlib.suppress(Exception):
                # Same false-alarm class the cronjob tool fixed (#95947): the pid scan can transiently miss
                # a live gateway (just after a restart) while the runtime lock — held for exactly the
                # gateway's lifetime — proves the ticker's process is alive.
                from gateway.status import get_running_pid, is_gateway_runtime_lock_active
                gateway_alive_via_lock = is_gateway_runtime_lock_active()
                lock_pid = get_running_pid() if gateway_alive_via_lock else None
                pids = [lock_pid] if lock_pid else pids
            # Multiplexer identity does not establish the active profile's ticker health.
            if not gateway_alive_via_lock:
                served_by_multiplexer = named_profile_served_by_running_multiplexer()
            if not gateway_alive_via_lock and not served_by_multiplexer:
                # `hermes serve` / the Desktop backend ticks every local profile in-process: no
                # gateway argv, lock or host record — only the heartbeat it writes here (#121881).
                with contextlib.suppress(Exception):
                    from cron.jobs import get_ticker_heartbeat_age, ticker_heartbeat_writer_alive
                    in_process_ticker = (_ticker_age_is_fresh(get_ticker_heartbeat_age())
                                         and ticker_heartbeat_writer_alive())
        if host is not None:
            print(f"  Scheduler host: {host.describe()}")
            # `hermes gateway restart` exits 78 for a served NAMED profile
            # (_guard_named_profile_under_multiplexer): name the profile that LAUNCHED the host
            # process. On a standalone fleet that is this profile itself, not default (#120871).
            owner = None
            with contextlib.suppress(Exception):
                from hermes_cli.gateway import host_multiplexer_serving
                owner = host_multiplexer_serving(active)
            host_profile = owner.profile_label if owner is not None else "default"
            _print_ticker_health([host.pid], restart_command=f"hermes --profile {host_profile} gateway restart")
        elif pids or gateway_alive_via_lock or served_by_multiplexer or in_process_ticker:
            if served_by_multiplexer:
                print("  Scheduler host: the host gateway (multiplexing this profile)")
                _print_ticker_health([], restart_command="hermes --profile default gateway restart")
            elif in_process_ticker:
                print(f"  Scheduler host: an in-process ticker (hermes serve / Desktop backend) ticking profile '{active}'")
                _print_ticker_health([], restart_command="restart the Hermes Desktop app (or its serve backend)")
            else:
                _print_ticker_health(pids)
        else:
            # Only THIS profile's scheduler is knowable from here: a gateway may be alive on the
            # host ticking other profiles, so never assert a host-wide negative (#99579).
            print(color(f"✗ No scheduler is serving profile '{active}' — its cron jobs will NOT fire", Colors.RED))
            # When scheduling last worked before the host went away: without this, a
            # 7h-overdue job still reads as a normal upcoming "Next run" (#114309).
            with contextlib.suppress(Exception):
                from cron.jobs import TICKER_INTERVAL_SECONDS, get_ticker_heartbeat_age
                hb_age = get_ticker_heartbeat_age()
                if hb_age is not None and hb_age > TICKER_INTERVAL_SECONDS * 3 + 20:
                    print(color("  Scheduler last ticked "
                                f"{_format_lateness(hb_age)} ago — jobs that came due "
                                "since then have not fired.", Colors.YELLOW))
            print("\n  Start the ONE host gateway (it multiplexes every profile, this one included):\n"
                  "    hermes --profile default gateway install   # user service\n"
                  "    sudo hermes --profile default gateway install --system  # Linux servers: boot-time service\n"
                  "    hermes --profile default gateway run       # Or run in foreground")
            if active not in ("default", "custom"):
                print("\n  It serves this profile automatically. If a per-profile service or gateway\n"
                      "  from an older release is still installed, fold it in (preflight + dry run):\n"
                      "      hermes --profile default gateway migrate --multiplex --dry-run\n"
                      "      hermes --profile default gateway migrate --multiplex\n"
                      "  Check: hermes cron status from this profile should show its ticker heartbeat.\n")
        with contextlib.suppress(Exception):
            print(f"  {script_lane_owner_line()}")

    print()
    _print_active_jobs_summary(active_jobs)
    print()


def _print_active_jobs_summary(jobs) -> None:
    """Print the '<N> active job(s)' + next-run line shared by every status path."""
    if not jobs:
        print("  No active jobs")
        _print_vanished_job_warning()
        return
    from cron.jobs import _parse_aware

    # Stored stamps carry mixed UTC offsets (an interval job keeps last_run_at's offset, a cron
    # job its configured zone), so order by instant, never by ISO text; display the stored stamp.
    # `_parse_aware` hands back one shared ZoneInfo, and Python compares same-tzinfo datetimes
    # by wall clock (wrong across a DST fold) — normalise to UTC before ordering.
    from datetime import timedelta
    from cron.occurrences import spread_offset_seconds

    next_runs = [
        (parsed.astimezone(UTC) + timedelta(seconds=spread_offset_seconds(j, j["next_run_at"])),
         j["next_run_at"], j)
        for j in jobs
        if (parsed := _parse_aware(j.get("next_run_at"))) is not None
    ]
    print(f"  {len(jobs)} active job(s)")
    if next_runs:
        _, earliest, earliest_job = min(next_runs, key=lambda run: run[0])
        overdue_by = _effective_overdue_seconds(earliest_job, earliest)
        if overdue_by is not None and overdue_by > _OVERDUE_GRACE_SECONDS:
            # #114309: a dead scheduler leaves next_run_at stranded in the past; presenting it
            # as an upcoming "Next run" hides the outage. Same 15m grace as `cron doctor`
            # (_OVERDUE_GRACE_SECONDS) so a job a few minutes behind the ticker's own
            # cadence doesn't flash OVERDUE here while doctor still calls it healthy.
            print(color(f"  ⚠ Next run {earliest} is OVERDUE — passed "
                        f"{_format_lateness(overdue_by)} ago but the job has not fired "
                        f"({_not_fired_cause(earliest_job)})", Colors.YELLOW))
        else:
            print(f"  Next run: {earliest}")
    # Post-downtime late fires show at status level, not just per-job in `cron list`.
    late = [j for j in jobs if isinstance(j.get("last_dispatch"), dict)
            and j["last_dispatch"].get("kind") in ("late", "catch_up")]
    if late:
        print()
        print(color(f"  ⚠ {len(late)} job(s) last fired late:", Colors.YELLOW))
        for j in late:
            d = j["last_dispatch"]
            late_by = _format_lateness(d.get("lateness_seconds", 0))
            print(f"    {j.get('id', '?')}  {j.get('name', '(unnamed)')}: {_dispatch_kind_label(d.get('kind'))}, "
                  f"scheduled {d.get('scheduled_at', '?')}, ran {d.get('dispatched_at', '?')} "
                  + color(f"({late_by} late)", Colors.YELLOW))
    # Fork: the vanished-job guard rides every status path (built-in ticker AND external provider).
    _print_vanished_job_warning()


def _scripts_dir_for_cron() -> Path:
    """Scripts dir for cron jobs — via ``CRON_DIR`` so monkeypatched cron storage is honoured."""
    from cron.jobs import CRON_DIR
    return CRON_DIR.parent / "scripts"


def _script_health_issue(script: str) -> Optional[str]:
    """Human-readable script issue, or ``None`` when the path is OK."""
    scripts_dir = _scripts_dir_for_cron().resolve()
    raw = Path(script).expanduser()
    path = raw.resolve() if raw.is_absolute() else (scripts_dir / raw).resolve()
    try:
        path.relative_to(scripts_dir)
    except ValueError:
        return f"script resolves outside {scripts_dir}: {script!r}"
    if not path.exists():
        return f"script not found: {path}"
    if not path.is_file():
        return f"script path is not a file: {path}"
    return None


# A busy tick can push dispatch a few minutes late; only a next_run_at parked well in the past
# means the job is silently not firing (ticker dead, gateway down, wedged fire-claim).
# `cron status`'s OVERDUE line shares this grace so status, list, and doctor tell one
# consistent story about when a job counts as overdue.
_OVERDUE_GRACE_SECONDS = 15 * 60


def _next_run_overdue_issue(next_run: str, job: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Issue string when ``next_run_at`` is parked in the past."""
    overdue_s = _effective_overdue_seconds(job, next_run)
    if overdue_s is None:
        return f"next_run_at is not a valid timestamp: {next_run!r}"
    if overdue_s <= _OVERDUE_GRACE_SECONDS:
        return None
    amount = f"{overdue_s / 3600:.1f}h" if overdue_s >= 3600 else f"{overdue_s / 60:.0f}m"
    return f"next_run_at is {amount} overdue — job is not firing ({_not_fired_cause(job)})"


def _cron_doctor_issues_for_job(job: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    last_status = str(job.get("last_status") or "").strip().lower()
    # "delivery_failed" = the agent run succeeded; the delivery issue below reports it.
    if last_status and last_status not in {"ok", "delivery_failed", "delivery_queued"}:
        issues.append(f"last run failed: {str(job.get('last_error') or 'unknown error').strip()}")
    if delivery_err := str(job.get("last_delivery_error") or "").strip():
        issues.append(f"last run finished but the result was not delivered ({_short_reason(delivery_err)}). "
                      f"{_delivery_fix_hint(job)}")
    if unverified := job.get("last_delivery_unverified"):
        issues.append("last delivery unverified (adapter acked without evidence): "
                      + _unverified_targets(unverified))
    # Dispatch records measure lateness, not whether the scheduler process was running.
    if isinstance(dispatch := job.get("last_dispatch"), dict):
        if label := _dispatch_kind_label(dispatch.get("kind")):
            issues.append(f"last fire was {label} (scheduled {dispatch.get('scheduled_at', '?')}, "
                          f"{_format_lateness(dispatch.get('lateness_seconds', 0))} late). "
                          "This warning clears at the next on-time fire.")
    if isinstance(fire_err := job.get("last_fire_error"), dict) and fire_err.get("detail"):
        # The handoff error survives next_run_at advancing beyond the failed dispatch.
        issues.append(_missed_fire_issue(job, fire_err))
    if job.get("enabled", True) and job.get("state") not in {"paused", "completed"}:
        next_run = str(job.get("next_run_at") or "").strip()
        issue = _next_run_overdue_issue(next_run, job=job) if next_run else "active job has no next_run_at"
        if issue:
            issues.append(issue)
    script = str(job.get("script") or "").strip()
    if job.get("no_agent") and not script:
        issues.append("no-agent job has no script")
    if script and (script_issue := _script_health_issue(script)):
        issues.append(script_issue)
    workdir = str(job.get("workdir") or "").strip()
    if workdir and not Path(workdir).expanduser().exists():
        issues.append(f"workdir not found: {workdir}")
    if job.get("timezone"):
        from cron.jobs_time import zone_for_job
        if zone_for_job(job) is None:
            issues.append(f"timezone {job['timezone']!r} is not a valid IANA zone; "
                          "the job falls back to the profile timezone")
    if job.get("grace_minutes") is not None:
        from cron.jobs_time import normalize_grace_minutes
        try:
            normalize_grace_minutes(job.get("grace_minutes"))
        except ValueError as exc:
            issues.append(f"grace_minutes is unusable ({exc})")
        else:
            if (job.get("schedule") or {}).get("kind") != "cron":
                issues.append("grace_minutes has no effect on a non-cron schedule")
    return issues


def cron_doctor() -> int:
    """Run read-only cron health checks and return a shell-friendly status."""
    from cron.jobs import list_jobs
    jobs = list_jobs(include_disabled=False)
    findings = [(job, issues) for job in jobs if (issues := _cron_doctor_issues_for_job(job))]
    if not findings:
        print(color("✓ Cron doctor found no issues", Colors.GREEN))
        note = f"  Checked {len(jobs)} active job(s)." if jobs else "  No active jobs configured."
        print(color(note, Colors.DIM))
        return 0
    issue_count = sum(len(issues) for _, issues in findings)
    print(color(f"Cron doctor found {issue_count} issue(s) across {len(findings)} job(s):", Colors.YELLOW))
    print()
    for job, issues in findings:
        print(f"  {color(job.get('id', '?'), Colors.YELLOW)} {job.get('name', '(unnamed)')}")
        for issue in issues:
            print(f"    - {issue}")
    print()
    print(color("Review the findings above, then run `hermes cron doctor` again.", Colors.DIM))
    return 1


_JOB_ARG_FIELDS = (("name", "name"), ("deliver", "deliver"), ("failure_deliver", "failure_deliver"),
                   ("repeat", "repeat"), ("script", "script"), ("workdir", "workdir"),
                   ("model", "model"), ("provider", "model_provider"), ("pinned", "pinned"),
                   ("monitor_script", "monitor_script"), ("monitor_url", "monitor_url"),
                   ("continuity", "continuity"), ("reasoning_effort", "reasoning_effort"),
                   ("interpreter", "interpreter"), ("force_model", "force_model"),
                   ("pin_sub_reason", "pin_sub"),
                   ("timezone", "timezone"), ("grace_minutes", "grace_minutes"),
                   ("jitter_seconds", "jitter_seconds"), ("catch_up", "catch_up"),
                   ("wrap_response", "wrap_response"))


def _job_api_kwargs(args) -> dict[str, Any]:
    """Collect the create/update kwargs shared by ``cron create`` and ``cron edit``."""
    return {api_key: getattr(args, attr, None) for api_key, attr in _JOB_ARG_FIELDS}


_JOB_DETAIL_LINES = (
    ("script", "  Script: {}"),
    ("monitor_script", "  Monitor: {} (agent runs only on output change)"),
    ("monitor_url", "  Monitor: {} (agent runs only on output change)"),
    ("no_agent", "  Mode: no-agent (script stdout delivered directly)"),
    ("continuity", "  Continuity: on (each run sees the previous run's output)"),
    ("timezone", "  Timezone: {} (schedule runs on this zone's wall clock)"),
    ("workdir", "  Workdir: {}"),
    ("interpreter", "  Python: {}"),
    ("fallback_alert_deliver", "  Fallback alert: {}"))


def _print_job_details(job_data: dict[str, Any]) -> None:
    """Print the optional Script/Monitor/Mode/Continuity/Workdir lines of a job record."""
    for key, template in _JOB_DETAIL_LINES:
        if job_data.get(key):
            print(template.format(job_data[key]))

def _print_vanished_job_warning() -> None:
    """Surface jobs that were created, never removed, and are gone anyway.

    The store cannot answer this by itself — a lost job leaves no trace in
    ``jobs.json``, only an absence. The lifecycle journal records intent, so
    reconciling the two turns a silent loss into a visible one. Best effort:
    a guard failure must never break `hermes cron status`.
    """
    try:
        from cron.lifecycle_journal import STATUS_OK, check_vanished_jobs

        report = check_vanished_jobs()
        if report.status == STATUS_OK:
            print(color(f"  {report.summary()}", Colors.DIM))
            return
        print()
        print(color(f"  ⚠️  {report.summary()}", Colors.RED))
        for entry in report.vanished:
            print(color(
                f"     - {entry['job_id']} ({entry.get('name') or 'unnamed'}) "
                f"created {entry.get('created_at')} by {entry.get('actor')}",
                Colors.DIM,
            ))
    except Exception:
        # This module has no logger and the guard is advisory — a failure
        # here must never break `hermes cron status`.
        pass


def cron_create(args):
    # The gateway-lifecycle guard lives in cron.jobs.create_job (every creation path); a block
    # surfaces as result["error"].
    result = _cron_api(
        action="create", schedule=args.schedule, prompt=args.prompt,
        skill=getattr(args, "skill", None),
        skills=_normalize_skills(getattr(args, "skill", None), getattr(args, "skills", None)),
        no_agent=getattr(args, "no_agent", False) or None,
        **({"paused": args.paused, "paused_reason": getattr(args, "paused_reason", None)}
           if getattr(args, "paused", False) or getattr(args, "paused_reason", None) is not None else {}),
        **_job_api_kwargs(args))
    if not result.get("success"):
        print(color(f"Failed to create job: {result.get('error', 'unknown error')}", Colors.RED))
        return 1
    print(color(f"Created job: {result['job_id']}", Colors.GREEN))
    print(f"  Name: {result['name']}\n  Schedule: {result['schedule']}")
    if result.get("skills"):
        print(f"  Skills: {', '.join(result['skills'])}")
    _print_job_details(result.get("job", {}))
    if result.get("model_canonicalised"):  # t_efde9d1a
        print(f"  Model {result['model_canonicalised']}")
    if not result.get("job", {}).get("enabled", True):
        print("  Created PAUSED — resume to schedule, or explicitly run now.")
    else:
        print(f"  Next run: {result['next_run_at']}")
    _warn_if_gateway_not_running(result)
    return 0


def cron_edit(args):
    from cron.jobs import AmbiguousJobReference, resolve_job_ref
    try:
        job = resolve_job_ref(args.job_id)
    except AmbiguousJobReference as exc:
        print(color(str(exc), Colors.RED))
        for m in exc.matches:
            print(f"  {m['id']}  (name: {m.get('name')!r})")
        return 1
    if not job:
        print(color(f"Job not found: {args.job_id}", Colors.RED))
        return 1
    existing_skills = list(job.get("skills") or ([job["skill"]] if job.get("skill") else []))
    replacement_skills = _normalize_skills(getattr(args, "skill", None), getattr(args, "skills", None))
    add_skills = _normalize_skills(None, getattr(args, "add_skills", None)) or []
    remove_skills = set(_normalize_skills(None, getattr(args, "remove_skills", None)) or [])

    final_skills = None
    if getattr(args, "clear_skills", False):
        final_skills = []
    elif replacement_skills is not None:
        final_skills = replacement_skills
    elif add_skills or remove_skills:
        final_skills = [skill for skill in existing_skills if skill not in remove_skills]
        final_skills += [skill for skill in add_skills if skill not in final_skills]
    result = _cron_api(action="update", job_id=args.job_id,
                       schedule=getattr(args, "schedule", None),
                       prompt=getattr(args, "prompt", None), skills=final_skills,
                       no_agent=getattr(args, "no_agent", None),
                       fallback_alert_deliver=getattr(args, "fallback_alert_deliver", None),
                       fallback=getattr(args, "fallback", None),
                       allow_cross_provider_fallback=getattr(args, "allow_cross_provider_fallback", None),
                       **_job_api_kwargs(args))
    if not result.get("success"):
        print(color(f"Failed to update job: {result.get('error', 'unknown error')}", Colors.RED))
        return 1
    updated = result["job"]
    print(color(f"Updated job: {updated['job_id']}", Colors.GREEN))
    print(f"  Name: {updated['name']}\n  Schedule: {updated['schedule']}")
    print(f"  Skills: {', '.join(updated['skills'])}" if updated.get("skills") else
          "  Skills: none")
    _print_job_details(updated)
    if result.get("model_canonicalised"):  # t_efde9d1a
        print(f"  Model {result['model_canonicalised']}")
    if getattr(args, "reasoning_effort", None) is not None:
        from cron.jobs import get_job

        after = get_job(job["id"]) or {}
        print(f"  Reasoning effort: {after.get('reasoning_effort') or 'config default (pin cleared)'}")
        for line in _fallback_effort_lines(job, after):
            print(line)
    if getattr(args, "fallback", None) is not None or getattr(args, "allow_cross_provider_fallback", None) is not None:
        from cron.jobs import get_job

        print(f"  Fallback: {_fallback_display(get_job(job['id']) or {}) or 'none of its own'}")
    _warn_skipped_fallback(job["id"])
    return 0


def _fallback_chain(job: dict) -> list:
    """The job's own ``fallback`` as a list; the scheduler also accepts a single dict."""
    fb = job.get("fallback")
    return [fb] if isinstance(fb, dict) else (fb if isinstance(fb, list) else [])


def _warn_skipped_fallback(job_id: str) -> None:
    """Name each saved step the scheduler's own filter drops for this job. It compares provider names as written,
    so another spelling of the pinned provider is dropped too."""
    from cron.jobs import get_job
    from cron.scheduler import _filter_fallback_chain_for_pinned_job

    job = get_job(job_id) or {}
    chain = _fallback_chain(job)
    kept = _filter_fallback_chain_for_pinned_job(job, chain, job_id) or []
    for step in (e for e in chain if isinstance(e, dict) and e not in kept):
        print(color(
            f"  Warning: fallback {_fallback_display({'fallback': step})} will be skipped on every run: its provider "
            f"is not written as this job's pinned provider, {job['provider']}. Use {job['provider']}:<model>, or add "
            "--allow-cross-provider-fallback.", Colors.YELLOW))


def _fallback_display(job: dict) -> str:
    """Both fallback fields in the words of the ``cron edit`` flags that set them; "" when neither is set."""
    steps = ", ".join(
        f"{e.get('provider') or '?'}:{e.get('model') or '?'}" for e in _fallback_chain(job) if isinstance(e, dict))
    switch = job.get("allow_cross_provider_fallback")
    return f"{steps} (allow-cross-provider-fallback: {switch})".lstrip() if switch is not None else steps


def _fallback_effort_lines(before: dict, after: dict) -> list:
    """One line per job-level fallback entry saying what the effort edit did.

    An entry with its own ``reasoning_effort`` overrides the job pin on the
    fallback turn, so an edit that leaves one behind must say so (t_ef1ba08b).
    """
    prev_chain, lines = _fallback_chain(before), []
    for i, entry in enumerate(_fallback_chain(after)):
        if not isinstance(entry, dict):
            continue
        label = f"{entry.get('provider') or '?'}/{entry.get('model') or '?'}"
        prev_entry = prev_chain[i] if i < len(prev_chain) and isinstance(prev_chain[i], dict) else {}
        prev, cur = prev_entry.get("reasoning_effort"), entry.get("reasoning_effort")
        if not str(cur or "").strip():
            lines.append(f"  Fallback[{i}] {label}: inherits the job effort")
        elif prev != cur:
            lines.append(f"  Fallback[{i}] {label}: reasoning_effort {prev} -> {cur}")
        elif cur == after.get("reasoning_effort"):
            lines.append(f"  Fallback[{i}] {label}: reasoning_effort {cur} (unchanged)")
        else:
            lines.append(
                f"  Fallback[{i}] {label}: NOT touched, keeps its own reasoning_effort {cur!r}"
            )
    return lines


def _job_action(action: str, job_id: str, success_verb: str, **extra) -> int:
    _stateless_token = None
    if action == "run":
        # One-shot CLI: a background-dispatched run (daemon thread, triggered when the CLI
        # inherits HERMES_SESSION_KEY) would be orphaned mid-LLM-call, leaving the execution row
        # stuck 'claimed'. Declaring the channel stateless forces a synchronous run; scoped to
        # this call so in-process callers (tests, embedding apps) are not tainted.
        with contextlib.suppress(Exception):
            # The background path in ``_try_dispatch_background_run`` triggers when the CLI inherits a
            # gateway/desktop session env (HERMES_SESSION_KEY); declare the channel stateless so
            # ``async_delivery_supported()`` gates it off and the run executes synchronously to completion
            # instead. See #86721.
            from gateway.session_context import _SESSION_ASYNC_DELIVERY
            _stateless_token = _SESSION_ASYNC_DELIVERY.set(False)
    try:
        result = _cron_api(action=action, job_id=job_id, **extra)
    finally:
        if _stateless_token is not None:
            _SESSION_ASYNC_DELIVERY.reset(_stateless_token)
    if not result.get("success"):
        print(color(f"Failed to {action} job: {result.get('error', 'unknown error')}", Colors.RED))
        return 1
    job = result.get("job") or result.get("removed_job") or {}
    print(color(f"{success_verb} job: {job.get('name', job_id)} ({job_id})", Colors.GREEN))
    if action in {"resume", "run"} and result.get("job", {}).get("next_run_at"):
        print(f"  Next run: {result['job']['next_run_at']}")
    if action == "run":
        print(f"  {_run_outcome(result.get('job', {}))}")
        if (job.get('executed') and job.get('execution_success') is False
                and job.get('last_status') != 'cancelled'
                and not job.get('delegation_id') and job.get('execution_mode') != 'background'):
            return 1
    return 0


def _run_outcome(job: dict[str, Any]) -> str:
    """One-line verdict for a manual run.

    A background-dispatched run (execution_mode="background" / delegation_id) keeps running
    after this CLI exits, so report the dispatch rather than a success/failure verdict.
    """
    if job.get("delegation_id"):
        return f"Running in background (delegation {job['delegation_id']})."
    if job.get("execution_mode") == "background":
        return "Running in background."
    if job.get("executed"):
        if not job.get("execution_success") and job.get("last_status") == "cancelled":
            return "Ran now: cancelled."
        return f"Ran now: {'succeeded' if job.get('execution_success') else 'failed'}."
    return job.get("execution_skipped") or "It will run on the next scheduler tick."


def cron_resume(args) -> int:
    """Resume a paused job or explicitly re-arm a completed one-shot."""
    run_at = getattr(args, "run_at", None)
    run_now = getattr(args, "run_now", False)
    if run_at and run_now:
        print(color("Use exactly one of --at or --run-now.", Colors.RED))
        return 1
    if not run_at and not run_now:
        return _job_action("resume", args.job_id, "Resumed")
    from cron.jobs import AmbiguousJobReference, _hermes_now, rearm_oneshot
    try:
        job = rearm_oneshot(args.job_id, _hermes_now().isoformat() if run_now else run_at)
    except (AmbiguousJobReference, ValueError) as exc:
        print(color(f"Failed to re-arm job: {exc}", Colors.RED))
        return 1
    if not job:
        print(color(f"Job not found: {args.job_id}", Colors.RED))
        return 1
    print(color(f"Re-armed job: {job.get('name', args.job_id)} ({args.job_id})", Colors.GREEN)
          + f"\n  Next run: {job.get('next_run_at')}")
    return 0


def cron_notepad(args) -> int:
    """Handle ``hermes cron notepad <job_id> [get|set|delete|list]`` (per-job durable KV).

    A running cron agent updates its own notepad via its terminal tool; the scheduler injects
    non-empty notepads into the job prompt on each run.
    """
    from cron import notepad
    job_id = str(getattr(args, "job_id", "") or "")
    action = getattr(args, "notepad_action", None) or "list"
    key = getattr(args, "key", None)
    value = getattr(args, "value", None)
    if not job_id:
        print(color("A job ID is required.", Colors.RED))
        return 1
    try:
        if action not in ("set", "get", "delete"):  # list (default)
            notes = notepad.list_notes(job_id)
            if not notes:
                print(color(f"Notepad for job {job_id} is empty.", Colors.DIM))
            for note in notes:
                print(f"  {color(note['key'], Colors.YELLOW)} = {note['value']}\n"
                      f"    {color('updated: ' + str(note['updated_at']), Colors.DIM)}")
            return 0
        usage_args = "set <key> <value>" if action == "set" else f"{action} <key>"
        if key is None or (action == "set" and value is None):
            print(color(f"Usage: hermes cron notepad <job_id> {usage_args}", Colors.RED))
            return 1
        if action == "set":
            notepad.set_note(job_id, key, value)
            print(color(f"Set notepad key '{key}' for job {job_id}.", Colors.GREEN))
            return 0
        if action == "get":
            stored = notepad.get_note(job_id, key)
            if stored is not None:
                print(stored)
                return 0
        elif notepad.delete_note(job_id, key):
            print(color(f"Deleted notepad key '{key}' for job {job_id}.", Colors.GREEN))
            return 0
        print(color(f"No notepad key '{key}' for job {job_id}.", Colors.YELLOW))
        return 1
    except ValueError as exc:
        print(color(f"Notepad error: {exc}", Colors.RED))
        return 1


def cron_runtime_export(args) -> int:
    """``hermes cron runtime-export --to-json [--retire [--drop-orphans]]`` (t_94e91559): fold
    runtime_state.db back into jobs.json; ``--retire`` also removes the database (kill switch) and
    refuses (rc 2) while rows without a definition exist unless ``--drop-orphans``, and whenever the
    jobs lock is degraded. Orphan row ids are listed; without ``--retire`` they stay in the
    database. Idempotent (no db = 0 jobs)."""
    from cron import store_pair
    from cron.jobs import CronLockDegraded, RuntimeExportNotWritten, RuntimeRetireRefused

    retire = bool(getattr(args, "retire", False))
    try:
        # I4 (t_82c613d9): the fold (and --retire's db drop) is one pair operation.
        count = store_pair.export_to_json(
            retire=retire, drop_orphans=bool(getattr(args, "drop_orphans", False)))
    except RuntimeRetireRefused as exc:  # orphans, or a degraded jobs lock
        print(color(f"runtime-export refused: {exc}", Colors.RED))
        return 2
    except RuntimeExportNotWritten as exc:  # degraded lock without --retire: print, write nothing
        print(color(f"runtime-export: {exc}", Colors.RED))
        print(json.dumps({"jobs": exc.jobs}, indent=2, ensure_ascii=False))
        return 2
    except CronLockDegraded as exc:  # R4: any other write under a degraded lock
        print(color(f"runtime-export: lock degraded: not written ({exc})", Colors.RED))
        return 2
    except Exception as exc:
        print(color(f"runtime-export failed: {exc}", Colors.RED))
        return 1
    print(f"runtime-export: wrote runtime fields of {count} job(s) back into jobs.json"
          + ("; removed runtime_state.db" if retire else ""))
    return 0


def cron_view(job_id: Optional[str] = None) -> int:
    """``hermes cron view --json [--job ID]``: the whole store in one read (cron/job_view.py). rc 3, and nothing
    on stdout, when it cannot be read; a job that does not exist is an empty list."""
    from hermes_constants import get_hermes_home
    from cron.job_view import StoreUnavailable, view

    try:
        found = view(get_hermes_home())
    except StoreUnavailable as exc:
        print(f"cron store cannot be read: {exc}", file=sys.stderr)
        return 3
    jobs = [job for job in found.jobs if job_id is None or str(job.get("id")) == job_id]
    # ASCII: a prompt can hold what the caller's stdout encoding cannot.
    print(json.dumps({"v": 1, "complete": True, "orphan_rows": found.orphan_rows, "jobs": jobs}))
    return 0


def cron_runner(args) -> int:
    """``hermes cron runner [rearm|install|uninstall|lint]`` (cron/script_runner.py,
    hermes_cli/cron_runner_plist.py)."""
    action = getattr(args, "runner_action", None)
    if action in ("install", "uninstall", "lint"):
        # Imported before (and without) cron/*: uninstall must work ahead of an S1 revert (§12).
        from hermes_cli import cron_runner_plist
        if action == "install":
            return cron_runner_plist.install(dry_run=bool(getattr(args, "runner_dry_run", False)))
        return getattr(cron_runner_plist, action)()
    from hermes_cli import cron_runner_parent

    if action is None and cron_runner_parent.LINK_ENV not in os.environ and cron_runner_parent.enabled():
        return cron_runner_parent.main()
    from cron import script_runner

    if action == "rearm":
        return script_runner.rearm()
    return script_runner.main([])


def cron_cancel(args) -> int:
    """Stop a job's live run. The schedule is untouched — the next fire still happens."""
    result = _cron_api(action="cancel", job_id=args.job_id,
                       reason=getattr(args, "reason", None))
    if not result.get("success"):
        print(color(f"Failed to cancel run: {result.get('error', 'unknown error')}", Colors.RED))
        return 1
    job = result.get("job") or {}
    label = f"{job.get('name', args.job_id)} ({args.job_id})"
    if not result.get("cancelled"):
        print(color(f"Nothing to cancel for {label}", Colors.YELLOW))
        return 0
    print(color(f"Cancel requested for {label}", Colors.GREEN))
    print(f"  Execution: {result['execution_id']} (pid {result.get('pid')})")
    print(f"  {result.get('detail', '')}")
    return 0


# Late-bound lambdas keep module-level monkeypatching working; list/status/runs return None -> 0.
_CRON_SUBCOMMANDS = {
    "list": lambda a: cron_list(getattr(a, "all", False), as_json=getattr(a, "json", False)) or 0,
    "view": lambda a: cron_view(getattr(a, "job", None)),
    "status": lambda a: cron_status() or 0,
    "doctor": lambda a: cron_doctor(),
    "runtime-export": lambda a: cron_runtime_export(a),
    "tick": lambda a: cron_tick(getattr(a, "lane", "all"), getattr(a, "named_rows_only", False)),
    "deliver-run": lambda a: cron_deliver_run(a.host),
    "carry-run": lambda a: cron_carry_run(),
    "runner": lambda a: cron_runner(a),
    "runs": lambda a: cron_runs(getattr(a, "job_id", None), getattr(a, "limit", 20)) or 0,
    "incidents": lambda a: cron_incidents(a),
    "notepad": lambda a: cron_notepad(a),
    "create": lambda a: cron_create(a),
    "edit": lambda a: cron_edit(a),
    "pause": lambda a: _job_action("pause", a.job_id, "Paused", reason=getattr(a, "paused_reason", None)),
    "resume": lambda a: cron_resume(a),
    # `run --wait` runs synchronously now (fork); otherwise mark due for the next tick.
    "run": lambda a: (cron_run_now(a.job_id) if getattr(a, "wait", False)
                      else _job_action("run", a.job_id, "Triggered")),
    "cancel": lambda a: cron_cancel(a),
    "remove": lambda a: _job_action("remove", a.job_id, "Removed"),
}
_CRON_SUBCOMMANDS["history"] = _CRON_SUBCOMMANDS["runs"]
_CRON_SUBCOMMANDS["add"] = _CRON_SUBCOMMANDS["create"]
_CRON_SUBCOMMANDS["rm"] = _CRON_SUBCOMMANDS["delete"] = _CRON_SUBCOMMANDS["remove"]


def cron_command(args):
    """Handle cron subcommands."""
    subcmd = getattr(args, 'cron_command', None)
    handler = _CRON_SUBCOMMANDS.get("list" if subcmd is None else subcmd)
    if handler is not None:
        return handler(args)
    print(f"Unknown cron command: {subcmd}\n"
          "Usage: hermes cron [list|create|edit|pause|resume|run|cancel|remove|status|runs|doctor|tick]")
    sys.exit(1)
