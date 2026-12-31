"""``hermes update`` exits 1 on a launchd host when a gateway that ran before is down, or is on the old code for good.

Elsewhere an owed restart is a follow-up of a successful update (contract C3) and the next launch retries it. Under
launchd nothing retries a job that is not loaded, so a gateway that did not come back stayed down behind exit 0.
Lines recorded here end the run as ``partial``, exit 1; each names the gateway and the one command that repairs it.

A gateway that is still busy keeps its restart pending and takes it once idle, so it leaves nothing for anybody to
do: it gets one line and a follow-up in the receipt, and the update exits 0. That holds only while launchd starts the
job again after it exits: with ``KeepAlive`` edited away, nothing would. One that this update runs inside restarts
only after the update exits.
"""

from __future__ import annotations

import json
from pathlib import Path

_LABEL = "ai.hermes.gateway"
_RESPAWN_S = 15.0
_lines: list[str] = []


def _add(step: str, line: str) -> None:
    from hermes_cli.update_receipt import _current, record_user_action
    if line in _lines:
        return
    _lines.append(line)
    run = _current.get()
    if run is None or not run.data.get("user_action"):  # one slot: parked local changes keep it
        record_user_action(step, line)


def report() -> bool:
    """Print what keeps this update from exit 0; True when there is anything."""
    for line in _lines:
        print(f"✗ Update not finished: {line}", flush=True)
    return bool(_lines)


def _profile_homes_by_label() -> dict[str, tuple[str, Path]]:
    from agent.runtime_scope import bind_state, scope_for_profile
    from hermes_cli import gateway
    from hermes_cli.update_receipt import _profile_homes
    found = {}
    for profile, home in _profile_homes():
        with bind_state(scope_for_profile(home), hydrate_secrets=False, terminal=False):
            found[gateway.get_launchd_label()] = (profile, home)
        if profile == "default":  # the fleet restart's name for the root, also where its home is not ~/.hermes
            found.setdefault(_LABEL, (profile, home))
    return found


def _command(label: str, verb: str, profiles: dict[str, tuple[str, Path]]) -> str:
    if label not in profiles:  # a label from before the profile-name scheme: no profile command reaches it
        return (f"launchctl kickstart -k gui/$(id -u)/{label}" if verb == "restart" else
                f"launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/{label}.plist")
    profile = profiles[label][0]
    return f"hermes {'' if profile == 'default' else f'-p {profile} '}gateway {verb}"


def _down(label: str, profiles: dict[str, tuple[str, Path]]) -> None:
    _add("gateway_restart", f"the gateway {label} is down. Start it with `{_command(label, 'start', profiles)}`.")


def _live_pid(label: str, profiles: dict[str, tuple[str, Path]]) -> int | None:
    """The process launchd runs for *label* now, else the detached gateway of a host launchd cannot manage."""
    from gateway.status import live_gateway_pid_for_home
    from hermes_cli import gateway
    pid = gateway._launchctl_supervised_pid(label)
    return pid if pid or label not in profiles else live_gateway_pid_for_home(profiles[label][1])


def settle_restart(restart, fleet_rows: list, plan, *, gateway_owed: bool) -> None:
    """Before the receipt closes: judge every launchd gateway the restart phase handled by what launchd runs now."""
    try:
        _judge_restart(restart, fleet_rows, plan, gateway_owed=gateway_owed)
    except Exception as exc:  # health: allow BLE001 -- a check that did not finish proves no gateway
        _add("gateway_restart", f"the gateways could not be checked ({exc}). Check them with `hermes gateway status`.")


def settle_raised(plan, reason: str) -> None:
    """The restart phase or its check raised, so nothing says what the launchd gateways run."""
    if any(runtime.kind == "gateway" and runtime.supervisor == "launchd" for runtime in getattr(plan, "runtimes", None) or ()):
        _add("gateway_restart", f"the gateway restart failed ({reason}), so no gateway is confirmed on the new code. "
             "Restart it with `hermes gateway restart`.")


def _relaunched_after_exit(label: str) -> bool:
    """Does the definition launchd LOADED start *label* again after the exit of a pending restart (code 75)?
    ``launchctl print`` lists ``KeepAlive`` true as a property and ``SuccessfulExit`` false as a semaphore."""
    from hermes_cli import gateway
    domain, _pid = gateway._locate_launchd_gateway_service(label)
    shown = gateway._launchd_print_service_output(domain, label) if domain else None
    if not shown:
        return True  # not readable: no evidence against the definition Hermes writes
    lines = [line.strip() for line in shown.splitlines()]
    return "successful exit => 0" in lines or any(
        line.startswith("properties = ") and "keepalive" in line.removeprefix("properties = ").split(" | ") for line in lines)


def _settle_pending(pids: set[int], planned: dict[int, str], profiles: dict[str, tuple[str, Path]]) -> None:
    """Gateways left running with their restart pending: success while they live, a failure when one died instead."""
    from agent.deadline import poll_until
    from hermes_cli import gateway
    from hermes_cli.update_receipt import _record
    for pid in sorted(pids):
        if gateway._is_pid_ancestor_of_current_process(pid):
            continue
        running = [name for name in profiles if gateway._launchctl_supervised_pid(name) == pid]
        # It can have exited by now: KeepAlive starts the next one, on the new code.
        labels = running or [name for name, (profile, _home) in profiles.items() if profile == planned.get(pid)]
        label = labels[0] if labels else None
        now = poll_until(lambda: next(filter(None, (_live_pid(name, profiles) for name in labels)), None),
                         _RESPAWN_S, 0.5) if labels else pid
        if label and not now:
            _down(label, profiles)
        elif now == pid and running and not _relaunched_after_exit(running[0]):
            _add("gateway_restart", f"the gateway {label} is busy on the old code, and launchd will not start it again when "
                 f"it exits (KeepAlive is off). Once its work is done, run `{_command(running[0], 'restart', profiles)}`.")
        elif now == pid:
            line = (f"the gateway {label or f'PID {pid}'} is busy and still runs the old code; it restarts itself once "
                    "idle. To stop its work and restart it now: `hermes update --force`.")
            print(f"  ℹ {line}", flush=True)
            # Not record_followup: the Desktop hand-off reads its printed line as a step the user must finish.
            _record("followup", "pending gateway restart", "gateway_restart", line)


def _owed_profiles() -> set[str]:
    """The profiles the restart obligation names, also from an earlier update: one that is down has no row in this
    run's plan. ``""`` is a gateway that was stopped with no known profile."""
    from hermes_cli import update_cmd_fleet as fleet
    fields = fleet._obligation_fields() if fleet._fleet_restart_obligation_armed() else None
    owed = fleet._marker_owed_gateways(json.loads((fields or {}).get("inventory") or "null"))
    return {profile for _kind, profile in owed or ()}


def _judge_restart(restart, fleet_rows: list, plan, *, gateway_owed: bool) -> None:
    from hermes_cli.update_cmd_posix_pause import already_restarted
    failed = [str(unit) for unit in restart.failed_or_stale_units]
    labels = [label for label in dict.fromkeys([*failed, *restart.restarted_services, *already_restarted()["labels"]])
              if str(label).startswith(_LABEL)]
    planned = {runtime.pid: runtime.profile for runtime in getattr(plan, "runtimes", None) or ()
               if runtime.kind == "gateway" and runtime.supervisor == "launchd"}
    if not labels and not planned:
        return
    profiles = _profile_homes_by_label()
    old = {row.get("pid") for row in fleet_rows if row.get("state") == "stale"}
    for label in labels:
        pid = _live_pid(label, profiles)
        if not pid:
            _down(label, profiles)
        elif label in failed or pid in old:
            _add("gateway_restart", f"the gateway {label} (PID {pid}) is not confirmed on the new code. "
                 f"Restart it with `{_command(label, 'restart', profiles)}`.")
    pending = set(getattr(restart, "self_restart_pending_pids", None) or ())
    _settle_pending(pending, planned, profiles)
    if not gateway_owed:
        return
    # What is owed can be the pending restart alone. Any other gateway must then be on the new code.
    covered = {planned.get(pid) for pid in pending}
    current = set()
    for row in fleet_rows:
        if row.get("state") == "current" or row.get("pid") in pending:
            serves = {row.get("profile"), *(row.get("served_profiles") or [])}
            covered |= serves
            if row.get("state") == "current":
                current |= serves
    missing = _owed_profiles() - covered
    for name in sorted(missing - {profiles[label][0] for label in labels if label in profiles}):
        found = [label for label, (profile, _home) in profiles.items() if profile == name]
        if found and not any(_live_pid(label, profiles) for label in found):
            _down(found[0], profiles)
    # A gateway of its own needs its own evidence: that a busy one also serves its profile proves nothing.
    others = {profile for pid, profile in planned.items() if pid not in pending and (pid in old or profile not in current)}
    if not _lines and (missing or others or not pending):
        label = next((label for label, (profile, _home) in profiles.items() if profile in others), None)
        command = _command(label, "restart", profiles) if label else "hermes gateway restart"
        _add("gateway_restart", "a gateway that ran before the update is not confirmed on the new code. "
             f"Restart it with `{command}`.")


def settle_paused(token: dict | None) -> None:
    """After the last resume: a launchd job this update unloaded and could not start again is down."""
    owed = [job["label"] for job in (token or {}).get("posix_units") or [] if job.get("kind") == "launchd"]
    if owed:
        profiles = _profile_homes_by_label()
        for label in owed:
            if not _live_pid(label, profiles):
                _down(label, profiles)
