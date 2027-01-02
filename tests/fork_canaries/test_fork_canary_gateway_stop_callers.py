"""Fork canary: every place that can stop, restart or replace a running gateway is named here.

2026-12-23 (t_2f060952): a dashboard start stopped the default gateway through ``ensure``. The review then found the
same stop in ``hermes webapp`` and in Desktop's first attach. This scan closes the class: a function that calls a stop
helper, writes a planned-stop marker, signals a pid or runs ``gateway restart|stop`` must be in ``NAMED`` under the
reason it may. A new one is RED. Add it only if a person asked for that stop with the command or button that runs it;
a client that starts, attaches or saves a setting reports ``hermes gateway restart`` instead.

RED: call ``stop_profile_gateway()`` in any function of ``hermes_cli/webapp_launcher.py``.
"""

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("acp_adapter", "agent", "bots", "cron", "gateway", "hermes_cli", "plugins", "terminal_backends", "tools",
            "tui_gateway")
#: Raw ``os.kill`` is only read where gateway pids are handled; elsewhere it signals the caller's own children.
RAW_KILL_PACKAGES = ("gateway", "hermes_cli", "tui_gateway")

STOPS = frozenset("""
terminate_pid stop_profile_gateway kill_gateway_processes _reap_unsupervised_gateway_orphans _force_kill_survivors
_force_terminate_known_gateway_pids _escalate_wedged_gateway _graceful_restart_via_sigusr1 _wait_for_gateway_exit
_request_gateway_self_restart _stop_gateway_process _stop_profile_backends replace_incompatible_owner
retire_sessions_only_owner clear_host_for_all_start take_over_scoped_lock_holder _terminate_verified_owner
_start_gateway_replace_existing_instance write_planned_stop_marker mark_planned_stop _mark_planned_stop
_write_planned_stop _write_planned_stop_markers write_takeover_marker launchd_stop launchd_restart systemd_stop
systemd_restart _launchd_kickstart _bootout_drain_and_rebootstrap refresh_launchd_plist_if_needed _service_call
_setup_service_action _spawn_gateway_restart _restart_gateway_after _restart_gateway_after_whatsapp_onboarding
pause_gateway_for_update request_restart start_detached_replacement restart_externally_supervised_gateway
start_restart_replacement stop_stray_gateway gateway_verb _drain_manual_gateway quiescent_home
""".split())

NAMED = {
    "hermes gateway stop|restart|start|run|install and what they are made of": {
        "gateway/control_socket.py": "pause_gateway_for_update",
        "gateway/restart_launch.py": "spawn_windows_restart_watcher",
        "gateway/status.py": "terminate_pid",
        "gateway/status_taskkill.py": "taskkill_tree",
        "gateway/systemd_stop_mark.py": "main",
        "hermes_cli/gateway.py":
            "_cmd_restart _cmd_start _cmd_stop _cmd_uninstall _escalate_wedged_gateway "
            "_gateway_run_args_for_profile _graceful_restart_via_sigusr1 _reap_unsupervised_gateway_orphans "
            "_request_gateway_self_restart _restart_all_as_host _stop_host_multiplexer _stop_installed_service "
            "_systemd_graceful_restart_action _wait_for_gateway_exit kill_gateway_processes stop_profile_gateway "
            "systemd_restart systemd_stop",
        "hermes_cli/gateway_launchd.py":
            "_bootout_drain_and_rebootstrap _gateway_run_command _launchctl_bootstrap "
            "_launchctl_kickstart_current _launchd_kickstart launchd_install launchd_restart launchd_start "
            "launchd_stop launchd_uninstall refresh_launchd_plist_if_needed",
        "hermes_cli/gateway_profile_lifecycle.py": "clear_host_for_all_start mark_planned_stop",
        "hermes_cli/gateway_runtime_replace.py": "replace_incompatible_owner retire_sessions_only_owner",
        "hermes_cli/gateway_supervised_restart.py": "restart_externally_supervised_gateway start_restart_replacement",
        "hermes_cli/gateway_windows.py":
            "_drain_gateway_pid _force_terminate_known_gateway_pids _start_or_report_running restart start stop",
        "hermes_cli/service_manager.py": "S6ServiceManager.stop",
    },
    "a gateway ends itself, or `run --replace` takes over": {
        "gateway/host_rendezvous.py": "_handle_terminating_signal",
        "gateway/platforms/base.py": "BasePlatformAdapter._acquire_platform_lock",
        "gateway/restart_when_idle.py": "force_restart request_service_restart",
        "gateway/run.py":
            "GatewayRunner._schedule_armed_deferred_restart _host_attach_or_none "
            "_start_gateway_make_restart_signal_handler",
        "gateway/run_bootstrap.py": "_start_gateway_replace_existing_instance _start_gateway_runtime",
        "gateway/run_shutdown.py": "GatewayShutdownMixin.request_restart",
        "gateway/slash_commands.py": "GatewaySlashCommandsMixin._handle_restart_command",
        "gateway/status.py": "_terminate_verified_owner take_over_scoped_lock_holder",
    },
    "another command a person runs to stop or move it (update, migrate, uninstall, delete, restore)": {
        "hermes_cli/backup_keep_host/policy.py": "gateway_paused",
        "hermes_cli/bundle_migration/service_handoff.py": "_remove_launchd_service _stop_source_gateway_pids",
        "hermes_cli/cli_snapshot.py": "_pause_owner",
        "hermes_cli/data_cleanup_holders.py": "_drain_manual_gateway quiescent_home",
        "hermes_cli/gateway_migrate.py":
            "_remove_secondary_gateways _restart_default _service_op_unguarded _stop_gateway_process",
        "hermes_cli/gateway_migrate_backends_apply.py":
            "_apply_steps _ensure_gateway_service _stop_stray_gateway _undo",
        "hermes_cli/gateway_migrate_backends_detach.py": "detached_flags",
        "hermes_cli/gateway_migrate_backends_host.py":
            "SystemHost._terminate_same_process SystemHost.gateway_verb SystemHost.stop_stray_gateway",
        "hermes_cli/gateway_migrate_backends_plan.py":
            "_launchd_manual_stop _restart_hint launchd_manual_rollback_step",
        "hermes_cli/profiles.py":
            "_stop_gateway_process _stop_profile_backends _wait_then_force_kill delete_profile rename_profile",
        "hermes_cli/uninstall.py":
            "_remove_launchd_gateway remove_dashboard_launchd_jobs run_data_uninstall uninstall_gateway_service",
        "hermes_cli/update_cmd_fleet.py":
            "_drain_or_signal_gateway_for_update _force_kill_stuck_gateways _restart_launchd_gateway_after_update "
            "_restart_macos_launchd_gateways _restart_manual_gateways",
        "hermes_cli/update_cmd_force_stop.py": "_ask_force_stop _kill _signal_stop",
        "hermes_cli/update_cmd_posix_pause.py":
            "_ask_to_drain _leave_running _start_job _stop_at_once _stop_gateways _stop_job",
        "hermes_cli/update_cmd_windows.py": "_request_socket_pauses _stop_windows_gateways",
        "hermes_cli/update_restart_recovery.py": "_run_profile_restart",
        "hermes_cli/web_routers/update_wait.py": "escalate_running_update_force",
        "hermes_cli/windows_package_update_gateways.py": "_pause_gateway",
    },
    "a button that says restart or stop, or a setup question whose unanswered default is no": {
        "hermes_cli/gateway_setup_service.py": "_wizard_install_service",
        "hermes_cli/gateway_setup_wizard.py":
            "_setup_service_action _wizard_install_service _wizard_offer_service_action",
        "hermes_cli/setup_platforms.py": "_restart_running_gateway",
        "hermes_cli/web_routers/actions.py": "gateway_migrate restart_gateway",
        "hermes_cli/web_routers/backend_migration.py": "<module> _apply_argv",
        "hermes_cli/web_routers/messaging.py": "apply_telegram_onboarding apply_whatsapp_onboarding",
        "hermes_cli/web_routers/ops.py": "stop_gateway",
        "hermes_cli/web_server.py": "_spawn_gateway_restart",
        "hermes_cli/web_server_gateway.py": "_restart_gateway_after",
        "hermes_cli/web_server_messaging.py": "_restart_gateway_after_whatsapp_onboarding",
    },
    "Web Access Start/Stop/Restart in Desktop: Start and Stop also restart it, as their docs say": {
        "hermes_cli/web_routers/webapp_access.py": "_restart",
    },
    "off for every client (`replace_existing` defaults to False, see test_fork_canary_client_never_stops_gateway)": {
        "hermes_cli/gateway_runtime.py": "_observe_replacing_stale _upgrade_sessions_only ensure_gateway_runtime",
    },
    "never a gateway: its own child, worker, dashboard backend or sidecar": {
        "gateway/cgroup_cleanup.py": "reap_cgroup",
        "gateway/kanban_wake_pool.py": "_answer",  # the card-event helper it started, past that helper's own time limit
        "gateway/run_inbound_hooks.py": "_stop_exec_tree",
        "gateway/session_detached_workers.py": "kill_recorded",
        "gateway/session_managed_worker.py": "ManagedWorker._signal_group",
        "hermes_cli/_subprocess_compat.py": "_legacy_kill_process_tree kill_process_tree",
        "hermes_cli/cli_tui_mixin.py": "CLITuiMixin._tui_handle_ctrl_z",
        "hermes_cli/dashboard_procs.py": "_kill_pids_posix _reap_orphaned_desktop_local_serves",
        "hermes_cli/gateway_chat_view.py": "GatewayChatView._stop_turn_on_kill",  # a killed `chat -q` ends itself
        "hermes_cli/gateway_runtime_service.py": "_launchd",
        "hermes_cli/goal_judge_chain.py": "_stop",
        "hermes_cli/kanban_db.py": "_reap_run_env_escapees _reap_worker_session",
        "hermes_cli/kanban_db_dispatch.py": "_stop_own_spawn",
        "hermes_cli/kanban_helper_stub.py": "_run_on",  # the helper ends itself at its time limit
        "hermes_cli/kanban_linear_watch.py": "Sync.kill",  # the linear-sync child it started, at its time limit
        # a pool host's own run: the processes in its cgroup, that carry its name, or below its supervisor
        "hermes_cli/kanban_loop_attach.py": "_kill_descendants end_run reap supervise",
        "hermes_cli/kanban_loop_remote.py": "end_process_group",
        "hermes_cli/kanban_loop_stub.py": "_die",  # the stub ends itself by the signal the dispatcher sent it
        "hermes_cli/kanban_survivor.py": "_kill_group",
        "hermes_cli/kanban_worktree_add.py": "_kill_group",
        "hermes_cli/main_dashboard.py": "_restart_launchd_job",
        "hermes_cli/process_identity.py": "stop_owned_group_survivors",
        "hermes_cli/pty_bridge.py": "PtyBridge.close",
        "hermes_cli/update_completion.py": "run_completion",
        "hermes_cli/update_custody.py": "_kill_tree",
        "hermes_cli/web_server_gateway.py": "gateway_restart_failure",
        "plugins/platforms/telegram/adapter.py": "TelegramAdapter.ensure_dm_topic",
        "terminal_backends/local.py": "_kill_process_windows",
        "tui_gateway/host_supervisor.py": "_signal_pid",
        "tui_gateway/session_reaper.py": "_handle_exit_flush_signal",
        "tui_gateway/slash_worker_client.py": "_stop_worker_group",
    },
}

#: Desktop and web files that run or request a gateway stop or restart, and what the user pressed.
NAMED_TS = {
    "apps/desktop/electron/local-gateway.ts": "runGatewayOwnerRestart, for the Models page",
    "apps/desktop/electron/main.ts": "the Models page's Restart Hermes",
    "apps/desktop/electron/gateway-stop-before-update.ts": "an update the user started",
    "apps/desktop/electron/connection-config.ts": "the list of routes that need a local gateway",
    "apps/desktop/src/api/system.ts": "restart buttons",
    "apps/desktop/src/app/command-palette/index.tsx": "search keywords",
    "web/src/lib/api.ts": "restart and stop buttons",
}
_TS_STOP = re.compile(r"'gateway',\s*'(?:restart|stop)'|/api/gateway/(?:restart|stop)|runGatewayOwnerRestart\(")


#: Text every shape in ``_stop_in`` needs, in the order of its branches. A file without any is not parsed.
_STOP_TEXT = ("'gateway'", '"gateway"', "launchctl", *STOPS, "_gateway_subcommand", "_via_service_manager_if_s6",
              "pause-for-update", "gateway_windows", "RESTART", "gateway restart", "gateway stop", "replace_existing",
              ".kill", ".pidfd_send_signal")


def _stop_in(node, raw_kill):
    """What *node* itself does to a gateway, or None."""
    if isinstance(node, (ast.List, ast.Tuple)):
        words = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
        if "gateway" in words and words & {"restart", "stop", "--replace", "migrate"}:
            return "runs hermes gateway " + "/".join(sorted(words & {"restart", "stop", "--replace", "migrate"}))
        if "launchctl" in words and words & {"kickstart", "bootout", "unload", "kill", "stop", "remove"}:
            return "runs launchctl"
        return None
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    owner = ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    constants = {a.value for a in node.args if isinstance(a, ast.Constant)}
    if name in STOPS:
        return name
    if name in {"_gateway_subcommand", "_dispatch_via_service_manager_if_s6", "_dispatch_all_via_service_manager_if_s6"}:
        return name if constants & {"stop", "restart"} else None
    if name == "to_thread" and node.args and getattr(node.args[0], "id", None) in STOPS:
        return node.args[0].id
    if "pause-for-update" in constants:
        return "pause-for-update"
    if name in {"stop", "restart"} and owner.split(".")[-1] == "gateway_windows":
        return f"gateway_windows.{name}"
    if name == "split" and re.search(r"RESTART|gateway (?:restart|stop)", owner):
        return f"runs {owner}"  # RESTART_COMMAND.split(), as hermes webapp did
    if any(k.arg == "replace_existing" and getattr(k.value, "value", None) is not False for k in node.keywords):
        return "replace_existing"
    if raw_kill and name in {"kill", "killpg", "pidfd_send_signal"} and owner in {"os", "_os", "signal", "_signal"}:
        probe = len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value == 0
        return None if probe else f"os.{name}"
    return None


def _functions_that_stop(source, raw_kill=True):
    """{function: {what it calls}}; a nested function counts as the outermost one (Class.method)."""
    found = {}
    if not any(text in source for text in _STOP_TEXT):
        return found

    def walk(node, where, in_function):
        for child in ast.iter_child_nodes(node):
            inner, inside = where, in_function
            if not in_function and isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = f"{where}.{child.name}" if where else child.name
                inside = not isinstance(child, ast.ClassDef)
            if (what := _stop_in(child, raw_kill)) is not None:
                found.setdefault(inner or "<module>", set()).add(what)
            walk(child, inner, inside)

    walk(ast.parse(source), "", False)
    return found


def test_every_python_caller_that_can_stop_a_gateway_is_named():
    named = {(path, function) for group in NAMED.values() for path, functions in group.items()
             for function in functions.split()}
    found = {}
    for package in PACKAGES:
        for file in (REPO_ROOT / package).rglob("*.py"):
            path = file.relative_to(REPO_ROOT).as_posix()
            if "/tests/" in path or "node_modules" in path:
                continue
            for function, calls in _functions_that_stop(file.read_text(encoding="utf-8"), package in RAW_KILL_PACKAGES).items():
                found[path, function] = calls
    unnamed = {f"{path}::{function}": sorted(found[path, function]) for path, function in sorted(set(found) - named)}
    assert not unnamed, "can stop a running gateway and is not named in NAMED"
    assert not sorted(named - set(found)), "named in NAMED but no longer stops anything: remove it"


def test_every_desktop_and_web_file_that_can_stop_a_gateway_is_named():
    found = set()
    for root in ("apps/desktop/electron", "apps/desktop/src", "apps/shared/src", "web/src", "ui-tui/src"):
        for file in (REPO_ROOT / root).rglob("*.ts*"):
            if ".test." not in file.name and _TS_STOP.search(file.read_text(encoding="utf-8", errors="replace")):
                found.add(file.relative_to(REPO_ROOT).as_posix())
    assert found == set(NAMED_TS)


def test_the_scan_sees_the_three_stops_that_started_it():
    source = (
        "def webapp():\n    runtime_command(root, [*RESTART_COMMAND.split()[1:], '--detach'])\n"
        "async def lifespan():\n    _reap_unsupervised_gateway_orphans(min_age_s=1)\n"
        "def attach():\n    ensure_gateway_runtime(home, replace_existing=True)\n"
        "def fine():\n    ensure_gateway_runtime(home, replace_existing=False)\n    os.kill(pid, 0)\n")
    assert set(_functions_that_stop(source)) == {"webapp", "lifespan", "attach"}


@pytest.mark.parametrize("stop", [
    "run(['hermes', 'gateway', 'restart'])", "run(('gateway', 'run', '--replace'))", "run(['launchctl', 'bootout', job])",
    *(f"{name}()" for name in sorted(STOPS)), "asyncio.to_thread(terminate_pid, pid)",
    "_gateway_subcommand('stop')", "_dispatch_via_service_manager_if_s6('restart')",
    "_dispatch_all_via_service_manager_if_s6('stop')", "ask('pause-for-update')",
    "gateway_windows.stop()", "hermes_cli.gateway_windows.restart()",
    "RESTART_COMMAND.split()", "'hermes gateway stop'.split()", "ensure(home, replace_existing=flag)",
    "os.kill(pid, 15)", "_os.killpg(pid, 9)", "signal.pidfd_send_signal(fd, 15)",
])
def test_the_scan_sees_every_shape_alone(stop):
    assert set(_functions_that_stop(f"def f():\n    {stop}\n")) == {"f"}
