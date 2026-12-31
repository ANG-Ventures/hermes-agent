"""Rewrite the launch files Hermes owns before ``hermes update`` starts any gateway.

A service manager starts a gateway from the definition it holds, so a unit, plist or task script
left from the previous release starts the new code under the old command line and environment.
The update therefore regenerates every profile's launch files once the inputs the generators read
are final (Python environment, published launchers, ``node_modules/.bin``) and before the first
gateway start or restart.

Only definitions this update owns are rewritten: a profile home outside the update's scope, or a
definition that launches another checkout (a worktree's update must not repoint the account's
live unit at the worktree), is left alone with a notice.

Each file is independent: a failure is reported as the ``launch_files`` follow-up and the rest
are still rewritten. A failure never keeps the source-update tail pending: every
``hermes gateway start``/``restart`` and every gateway boot regenerates its own file again.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from hermes_cli.gateway_service_file import not_updated

FOLLOWUP_STEP = "launch_files"
_RETRY = "the next `hermes update` or `hermes gateway restart` rewrites it"


# What became of the service of each definition in ``not_updated``, once the restart phase is over.
_RUNS = "its gateway runs on the old definition, so this does not fail the update"
_DOWN = "its gateway is not confirmed running on the old definition, so this update exits 1"
_outcome: dict[Path, str] = {}
_recorded: set[Path] = set()
_profiles: dict[Path, str] = {}


def _scope(path: Path) -> str:
    from hermes_cli.gateway import _SYSTEM_UNIT_DIR

    return "system" if path.parent == _SYSTEM_UNIT_DIR else "user"


def _definition_profiles() -> dict[Path, str]:
    """The profile each definition in ``not_updated`` starts."""
    from agent.runtime_scope import bind_state, scope_for_profile
    from hermes_cli import gateway
    from hermes_cli.update_receipt import _profile_homes

    found = {}
    for profile, home in _profile_homes():
        with bind_state(scope_for_profile(home), hydrate_secrets=False, terminal=False):
            names = {gateway.get_service_name(), gateway.get_launchd_label()}
        found.update((path, profile) for path in not_updated if path.stem in names)
    return found


def _restart_command(path: Path) -> str:
    profile = _profiles.get(path, "default")
    system = path.suffix == ".service" and _scope(path) == "system"
    return (f"{'sudo ' if system else ''}hermes {'' if profile == 'default' else f'-p {profile} '}gateway restart"
            f"{' --system' if system else ''}")


def _unit_state(path: Path) -> str:
    """``ActiveState`` of the unit in its own scope; ``""`` when systemd does not say."""
    from hermes_cli import update_cmd_fleet as fleet

    scope_cmd = next(cmd for scope, cmd in fleet._SYSTEMD_SCOPES if scope == _scope(path))
    try:
        shown = fleet._systemctl([*scope_cmd, "show", "-p", "LoadState,ActiveState", path.name], timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    props = {key: value for key, _, value in (line.partition("=") for line in (shown or "").splitlines())}
    return props.get("ActiveState", "") if props.get("LoadState") == "loaded" else ""


def _job_state(path: Path) -> str:
    """``active`` while launchd runs a process for the job, else ``inactive``; ``""`` where launchd cannot manage
    the gateway, which then runs detached."""
    from hermes_cli import gateway

    if gateway._launchctl_supervised_pid(path.stem) is not None:
        return "active"
    return "" if gateway._launchd_unsupported_marker_exists() else "inactive"


def _service_outcome(path: Path, restart, down_profiles) -> str | None:
    """``_RUNS``, ``_DOWN``, or None when the update left this service alone.

    The user and the system manager can each have a unit of one name, so a unit is judged by what the restart phase
    did in its own scope, then by what systemd (launchd for a job) says of it now: it can start and then exit, and a
    gateway that died at startup has no row in the fleet check. A ``down`` row names only the profile: it decides,
    except when the restart phase handled a unit of this name in both scopes and systemd says how this one is."""
    restarted = {name.removesuffix(".service") for name in restart.restarted_services}
    failed = {name.removesuffix(".service") for name in restart.failed_or_stale_units}
    down, twins = _profiles.get(path) in down_profiles, False
    ran, broke, state = path.stem in restarted, path.stem in failed, ""
    if path.suffix == ".service":
        key = f"{_scope(path)}/{path.stem}"
        ran_in = {unit.removesuffix(".service") for unit in restart.restarted_scoped_units}
        broke_in = {unit.removesuffix(".service") for unit in restart.failed_scoped_units}
        if handled := {unit for unit in ran_in | broke_in if unit.partition("/")[2] == path.stem}:
            twins = len(handled) > 1
            broke = broke and key in broke_in  # the fleet check takes a unit it proves current off ``failed``
            ran = key in ran_in or (key in broke_in and not broke)
            down = down and ran
        state = _unit_state(path) if ran else ""
        down = down and not (twins and state)
    elif ran and path.suffix == ".plist":
        state = _job_state(path)
    if ran and not broke and not down and state in ("", "active", "reloading"):
        return _RUNS
    return _DOWN if ran or broke or down or restart.phase_errors else None


def settle_not_updated(restart, fleet_rows=()) -> None:
    """Before the receipt closes: record a definition whose write failed in the restart phase (a loaded launchd job's
    plist is rewritten there) as owed, and one whose gateway did not come back as the user's to repair (exit 1)."""
    from hermes_cli.update_receipt import _current, record_followup, record_user_action

    if not not_updated:
        return
    down_profiles = {row.get("profile") for row in fleet_rows if row.get("state") == "down"}
    _profiles.update(_definition_profiles())
    for path, exc in not_updated.items():
        if path not in _recorded:
            record_followup(FOLLOWUP_STEP, f"{path.name}: {exc}", retry=_RETRY)
        if (outcome := _service_outcome(path, restart, down_profiles)) is None:
            continue
        _outcome[path] = outcome
        run = _current.get()
        if outcome == _DOWN and (run is None or not run.data.get("user_action")):  # one slot: parked local changes keep it
            record_user_action(FOLLOWUP_STEP, _not_updated_line(path))


def _not_updated_line(path: Path) -> str:
    exc, outcome = not_updated[path], _outcome.get(path)
    return (f"The service definition {path} was NOT updated ({exc.reason}); "
            f"{outcome or 'its service keeps the old definition, which does not fail the update'}. "
            f"{exc.advice}, then run `{_restart_command(path)}`.")


def report_not_updated() -> bool:
    """The update's last lines, one per definition it could not write. True: such a gateway may be down."""
    for path in not_updated:
        print(f"⚠ {_not_updated_line(path)}", flush=True)
    return any(_outcome.get(path) == _DOWN for path in not_updated)


def refresh_launch_files() -> None:
    """Regenerate every profile's launch file that differs from what this checkout generates."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.update_fleet_scope import update_scope_homes
    from hermes_cli.update_receipt import _profile_homes, record_followup
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    try:
        refreshers = _refreshers()
        scope = update_scope_homes() if refreshers else set()
        homes = [(p, h) for p, h in _profile_homes() if h.resolve() in scope] if refreshers else []
    except Exception as exc:  # health: allow BLE001 -- reported as a follow-up, never fails the update
        record_followup(FOLLOWUP_STEP, f"{type(exc).__name__}: {exc}", retry=_RETRY)
        return
    for profile, home in homes:
        for kind, refresh in refreshers:
            token = set_hermes_home_override(home)
            try:
                if _owned_by_this_checkout(kind):
                    refresh()
            except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- one file never blocks the others
                record_followup(FOLLOWUP_STEP, f"{kind} for profile {profile}: {exc}", retry=_RETRY)
            finally:
                reset_hermes_home_override(token)
    if any(kind == "systemd user unit" for kind, _ in refreshers) and os.geteuid() == 0:  # windows-footgun: ok — systemd hosts only
        try:
            _refresh_systemd_system_unit()
        except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- reported as a follow-up, never fails the update
            record_followup(FOLLOWUP_STEP, f"systemd system unit: {exc}", retry=_RETRY)
    _recorded.update(not_updated)


def _owned_by_this_checkout(kind: str) -> bool:
    """False (with the left-alone notice) when the active home's definition launches another checkout."""
    from hermes_cli import gateway
    from hermes_cli.update_fleet_scope import announce_skipped_runtime, definition_foreign_checkout

    paths = {"systemd user unit": lambda: gateway.get_systemd_unit_path(system=False),
             "systemd system unit": lambda: gateway.get_systemd_unit_path(system=True),
             "launchd plist": gateway.get_launchd_plist_path}
    if kind not in paths:
        return True
    path = paths[kind]()
    if (foreign := definition_foreign_checkout(path)) is None:
        return True
    announce_skipped_runtime(kind, path.name, None, checkout=foreign)
    return False


def _refresh_systemd_system_unit() -> None:
    """The invoking home's system unit; the refresh adopts the unit's ``HERMES_HOME`` into the
    environment, which the rest of the update must not inherit."""
    from hermes_cli.gateway import refresh_systemd_unit_if_needed

    if not _owned_by_this_checkout("systemd system unit"):
        return
    launch_home = os.environ.get("HERMES_HOME")
    try:
        _require_written(refresh_systemd_unit_if_needed(system=True))
    finally:
        if launch_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = launch_home


def _refreshers():
    if sys.platform == "win32":
        return [("Windows gateway launcher", _refresh_windows_launcher_scripts)]
    if sys.platform == "darwin":
        return [("launchd plist", _refresh_unloaded_launchd_plist)]
    from hermes_cli.gateway import supports_systemd_services

    if supports_systemd_services():
        return [("systemd user unit", _refresh_systemd_user_unit)]
    return []


def _refresh_systemd_user_unit() -> None:
    from hermes_cli.gateway import refresh_systemd_unit_if_needed

    # rewrites only a stale unit, then daemon-reloads
    _require_written(refresh_systemd_unit_if_needed(system=False))


def _require_written(refreshed: bool | None) -> None:
    if refreshed is None:  # reported by the refresh; the caller records it as owed
        raise RuntimeError("the unit file could not be written (reason above)")


def _refresh_unloaded_launchd_plist() -> None:
    from hermes_cli.gateway_launchd import refresh_unloaded_launchd_plist

    refresh_unloaded_launchd_plist()


def _refresh_windows_launcher_scripts() -> None:
    from hermes_cli import gateway_windows

    if gateway_windows.is_installed() and gateway_windows.launcher_script_drift():
        script = gateway_windows._write_task_script()
        print(f"  ↻ Updated the {script.stem} gateway launcher scripts")
