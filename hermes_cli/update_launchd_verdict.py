"""``hermes update`` exits 0 on a launchd host only when every gateway that ran before runs on the new code.

Elsewhere an owed restart is a follow-up of a successful update (contract C3) and the next launch retries it. Under
launchd nothing retries a job that is not loaded, so a gateway that did not come back stayed down behind exit 0.
Lines recorded here end the run as ``partial``, exit 1; each names the gateway and the one command that repairs it.

A gateway that this update runs inside restarts only after the update exits: its pending restart is not a failure.
"""

from __future__ import annotations

from pathlib import Path

_LABEL = "ai.hermes.gateway"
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


def _judge_restart(restart, fleet_rows: list, plan, *, gateway_owed: bool) -> None:
    from hermes_cli import gateway
    from hermes_cli.update_cmd_posix_pause import already_restarted
    failed = [str(unit) for unit in restart.failed_or_stale_units]
    labels = [label for label in dict.fromkeys([*failed, *restart.restarted_services, *already_restarted()["labels"]])
              if str(label).startswith(_LABEL)]
    if not labels and not any(getattr(runtime, "kind", None) == "gateway" and getattr(runtime, "supervisor", None) == "launchd"
                              for runtime in getattr(plan, "runtimes", None) or ()):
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
    for pid in sorted(getattr(restart, "self_restart_pending_pids", None) or ()):
        if not gateway._is_pid_ancestor_of_current_process(pid):
            label = next((name for name in profiles if gateway._launchctl_supervised_pid(name) == pid), None)
            _add("gateway_restart", f"the gateway {label or f'PID {pid}'} is busy and still runs the old code; it restarts "
                 f"itself once idle. To stop its work and restart it now: `hermes update --force`.")
    if gateway_owed and not _lines:
        _add("gateway_restart", "a gateway that ran before the update is not confirmed on the new code. "
             "Restart it with `hermes gateway restart`.")


def settle_paused(token: dict | None) -> None:
    """After the last resume: a launchd job this update unloaded and could not start again is down."""
    owed = [job["label"] for job in (token or {}).get("posix_units") or [] if job.get("kind") == "launchd"]
    if owed:
        profiles = _profile_homes_by_label()
        for label in owed:
            if not _live_pid(label, profiles):
                _down(label, profiles)
