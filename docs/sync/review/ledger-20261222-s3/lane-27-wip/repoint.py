import re,sys,subprocess
MAP=[("from tools import process_registry as pr\n","from terminal_backends import process_registry as pr\n"),
("from tools import process_registry\n","from terminal_backends import process_registry\n")]
files="""tests/cron/test_lifecycle_guard_budget_refusal_text.py tests/cron/test_lifecycle_guard_command_position.py tests/gateway/test_async_delegation_restart_recovery.py tests/gateway/test_async_delegation_session_binding.py tests/gateway/test_clean_shutdown_marker.py tests/gateway/test_completion_silence_hint.py tests/gateway/test_restart_durable_background_process.py tests/gateway/test_watch_notification_queue_pressure.py tests/terminal_backends/test_local_shell_init.py tests/tools/test_async_delegation_ack_no_boot_replay.py tests/tools/test_builtin_browser_orphan_reaper.py tests/tools/test_delegate_control_actions.py tests/tools/test_gateway_nofork_lint.py tests/tools/test_launchctl_guard_diagnostic.py tests/tools/test_macos_spawn.py tests/tools/test_notify_on_complete.py tests/tools/test_poll_drain_bounded.py tests/tools/test_process_reader_exit.py tests/tools/test_process_wait_executor_deadline.py tests/tools/test_terminal_background_real_local.py tests/tools/test_terminal_executor_deadline.py tests/tools/test_terminal_guard_local_script_read.py tests/tools/test_terminal_guard_spillover_json_read.py tests/tools/test_terminal_home_deletion_guard.py tests/tools/test_terminal_watcher_arming.py""".split()
for f in files:
    s=o=open(f).read()
    for a,b in MAP: s=s.replace(a,b)
    s=re.sub(r"\btools\.process_registry\b","terminal_backends.process_registry",s)
    s=s.replace('"tools/process_registry.py"','"terminal_backends/process_registry.py"')
    print(f, s!=o); open(f,'w').write(s)
    stale=re.findall(r".*\btools\.(?:environments|terminal_scope|process_registry_\w+|approval|async_delegation\b|delegate_tool\b|interrupt)[\w.]*.*",s)
    for x in stale: print('    STALE',x.strip()[:150])
